"""RFP-compliant Administrator Governance APIs (SEC 01, SEC 02, SEC 05, SEC 06, SEC 07, DAT 08, MAT 08).

All endpoints enforce:
- Live JWT verification + instant revocation check (SEC 02).
- ADMINISTRATOR role required, strictly separated from CRM business data writes (SEC 01).
- Tenant boundary scoping for Sub-Admins (SEC 03).
- Append-only SHA-256 hash-chained AuditEvent logging on every governance mutation (SEC 05).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Literal, Optional
import uuid
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from backend.api.auth_routes import (
    _append_audit,
    _ensure_sec_state,
    _generate_temp_password,
    _verify_live_user,
)
from backend.database import get_db
from backend.models.access_control import (
    Tenant,
    TenantMembership,
    TenantSourceBinding,
    User,
    UserAccessScope,
)
from backend.models.governance import (
    AuditEvent,
    DeletionErasureMetadata,
    DeletionLedger,
    ExportJob,
    LegalHold,
    RetentionPolicy,
)
from backend.models.intake import ImportBatch, MatchingRun, SourceSystem
from backend.models.matching import NormalizationPolicy
from backend.review.security import UserContext, get_current_user, get_password_hash

router = APIRouter(prefix="/api/admin/governance", tags=["Admin Governance (RFP SEC 01-07)"])


def _require_admin(db: Session, ctx: UserContext):
    actor, sec, tm, tenant, roles, perms = _verify_live_user(db, ctx)
    if "ADMINISTRATOR" not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "ADMIN_ROLE_REQUIRED", "message": "Chỉ ADMINISTRATOR mới được phép truy cập cổng quản trị."},
        )
    return actor, sec, tm, tenant, roles, perms


def _iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.isoformat()


# ---------------------------------------------------------------------------
# 1. Reactivate Revoked User (SEC 02 Lifecycle)
# ---------------------------------------------------------------------------

class ReactivateUserRequest(BaseModel):
    reason: str = Field(min_length=5, max_length=300)


@router.post("/users/{user_id}/reactivate")
def reactivate_user(
    user_id: UUID,
    payload: ReactivateUserRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, tenant, _, _ = _require_admin(db, ctx)

    target = db.get(User, user_id)
    target_tm = db.get(TenantMembership, user_id) if target is not None else None
    if target is None or target_tm is None:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "message": "Không tìm thấy người dùng."})
    if not tm.is_platform_admin and target_tm.tenant_id != tenant.id:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "message": "Không tìm thấy người dùng."})

    now = datetime.now(timezone.utc)
    temp_pw = _generate_temp_password()
    target.status = "ACTIVE"
    target.is_active = True
    target.password_hash = get_password_hash(temp_pw)
    target.updated_at = now

    target_tm.must_change_password = True
    target_tm.updated_at = now

    sec = _ensure_sec_state(db, target.id)
    sec.revoked_at = None
    sec.revocation_reason = None
    sec.token_version += 1
    sec.updated_at = now

    # Re-enable previously revoked tenant scopes for this user
    scopes = db.execute(select(UserAccessScope).where(UserAccessScope.user_id == target.id)).scalars().all()
    for sc in scopes:
        sc.is_active = True
        sc.revoked_at = None

    _append_audit(
        db,
        event_type="ADMIN_USER_REACTIVATED",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="User",
        target_id=str(target.id),
        action="UPDATE",
        details={"reason": payload.reason.strip(), "new_token_version": sec.token_version},
    )
    db.commit()
    return {
        "user_id": str(target.id),
        "username": target.username,
        "status": "ACTIVE",
        "must_change_password": True,
        "temporary_password": temp_pw,
    }


# ---------------------------------------------------------------------------
# 2. Immutable Audit Trail Viewer (SEC 05, AT 06)
# ---------------------------------------------------------------------------

@router.get("/audit-events")
def list_audit_events(
    action: Optional[str] = Query(default=None),
    q: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    _, _, tm, tenant, _, _ = _require_admin(db, ctx)

    stmt = select(AuditEvent).order_by(desc(AuditEvent.created_at), desc(AuditEvent.id))
    count_stmt = select(func.count(AuditEvent.id))

    # SEC 03: Sub-Admin only sees audit events produced by users in their own Tenant
    if not tm.is_platform_admin:
        tenant_user_ids = list(
            db.execute(
                select(TenantMembership.user_id).where(TenantMembership.tenant_id == tenant.id)
            ).scalars().all()
        )
        stmt = stmt.where(AuditEvent.actor_id.in_(tenant_user_ids))
        count_stmt = count_stmt.where(AuditEvent.actor_id.in_(tenant_user_ids))

    if action and action.strip() and action.upper() != "ALL":
        stmt = stmt.where(AuditEvent.action == action.strip().upper())

    rows = db.execute(stmt.limit(limit * 2 if q else limit)).scalars().all()
    if q and q.strip():
        needle = q.strip().lower()
        rows = [
            r
            for r in rows
            if needle in (r.actor_username or "").lower()
            or needle in (r.event_type or "").lower()
            or needle in (r.target_entity_type or "").lower()
            or needle in (r.target_entity_id or "").lower()
        ][:limit]

    total_count = db.execute(count_stmt).scalar() or 0

    # Verify adjacent hash links in the returned window (for full platform scope)
    chain_ok = True
    if tm.is_platform_admin and len(rows) > 1 and not action and not q:
        for idx in range(len(rows) - 1):
            newer = rows[idx]
            older = rows[idx + 1]
            if newer.previous_event_hash and newer.previous_event_hash != older.event_hash:
                chain_ok = False
                break

    return {
        "total_events_in_db": int(total_count),
        "hash_chain_verified": chain_ok,
        "scope": "PLATFORM" if tm.is_platform_admin else tenant.tenant_code,
        "items": [
            {
                "id": str(r.id),
                "event_type": r.event_type,
                "action": r.action,
                "actor_username": r.actor_username,
                "target_entity_type": r.target_entity_type,
                "target_entity_id": r.target_entity_id,
                "details_payload": r.details_payload,
                "event_hash": r.event_hash,
                "previous_event_hash": r.previous_event_hash,
                "created_at": _iso(r.created_at),
            }
            for r in rows
        ],
    }


# ---------------------------------------------------------------------------
# 3. Retention Policies (SEC 06 & Annex C)
# ---------------------------------------------------------------------------

class UpdateRetentionRequest(BaseModel):
    retention_days: int = Field(ge=1, le=3650)
    action_on_expiry: Literal["SOFT_DELETE", "HARD_DELETE", "ARCHIVE", "ANONYMIZE"] = "SOFT_DELETE"
    is_active: bool = True
    reason: str = Field(min_length=5, max_length=300)


@router.get("/retention-policies")
def list_retention_policies(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    _require_admin(db, ctx)
    rows = db.execute(select(RetentionPolicy).order_by(RetentionPolicy.target_table.asc())).scalars().all()
    return [
        {
            "id": str(r.id),
            "policy_name": r.policy_name,
            "target_table": r.target_table,
            "entity_type": r.entity_type,
            "retention_days": r.retention_days,
            "action_on_expiry": r.action_on_expiry,
            "is_active": bool(r.is_active),
            "created_at": _iso(r.created_at),
        }
        for r in rows
    ]


@router.put("/retention-policies/{policy_id}")
def update_retention_policy(
    policy_id: UUID,
    payload: UpdateRetentionRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, _, _, _ = _require_admin(db, ctx)
    if not tm.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "PLATFORM_ADMIN_REQUIRED", "message": "Chỉ Admin Chính mới được thay đổi chính sách lưu trữ hệ thống (SEC 06)."},
        )
    policy = db.get(RetentionPolicy, policy_id)
    if policy is None:
        raise HTTPException(status_code=404, detail={"code": "POLICY_NOT_FOUND", "message": "Không tìm thấy chính sách lưu trữ."})

    old_days = policy.retention_days
    policy.retention_days = payload.retention_days
    policy.action_on_expiry = payload.action_on_expiry
    policy.is_active = payload.is_active

    _append_audit(
        db,
        event_type="RETENTION_POLICY_UPDATED",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="RetentionPolicy",
        target_id=str(policy.id),
        action="UPDATE",
        details={
            "target_table": policy.target_table,
            "old_retention_days": old_days,
            "new_retention_days": payload.retention_days,
            "action_on_expiry": payload.action_on_expiry,
            "is_active": payload.is_active,
            "reason": payload.reason.strip(),
        },
    )
    db.commit()
    return {
        "id": str(policy.id),
        "policy_name": policy.policy_name,
        "target_table": policy.target_table,
        "retention_days": policy.retention_days,
        "action_on_expiry": policy.action_on_expiry,
        "is_active": bool(policy.is_active),
    }


# ---------------------------------------------------------------------------
# 4. Legal Holds (SEC 06 & Annex C: named owner + review_date required)
# ---------------------------------------------------------------------------

class CreateLegalHoldRequest(BaseModel):
    hold_code: str = Field(min_length=3, max_length=80)
    target_table: str = Field(min_length=2, max_length=80)
    target_record_id: str = Field(min_length=1, max_length=100)
    hold_reason: str = Field(min_length=5, max_length=500)
    review_date: str = Field(description="ISO date YYYY-MM-DD or ISO datetime")


class ReleaseLegalHoldRequest(BaseModel):
    reason: str = Field(min_length=5, max_length=300)


@router.get("/legal-holds")
def list_legal_holds(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    _, _, tm, tenant, _, _ = _require_admin(db, ctx)
    stmt = (
        select(LegalHold, User.username, User.full_name)
        .join(User, User.id == LegalHold.hold_owner_id)
        .order_by(desc(LegalHold.created_at))
    )
    if not tm.is_platform_admin:
        tenant_user_ids = list(
            db.execute(
                select(TenantMembership.user_id).where(TenantMembership.tenant_id == tenant.id)
            ).scalars().all()
        )
        stmt = stmt.where(LegalHold.hold_owner_id.in_(tenant_user_ids))

    rows = db.execute(stmt).all()
    return [
        {
            "id": str(h.id),
            "hold_code": h.hold_code,
            "target_table": h.target_table,
            "target_record_id": h.target_record_id,
            "hold_owner_id": str(h.hold_owner_id),
            "hold_owner_username": uname,
            "hold_owner_name": fname,
            "hold_reason": h.hold_reason,
            "review_date": _iso(h.review_date),
            "status": h.status,
            "released_at": _iso(h.released_at),
            "created_at": _iso(h.created_at),
        }
        for h, uname, fname in rows
    ]


@router.post("/legal-holds", status_code=status.HTTP_201_CREATED)
def create_legal_hold(
    payload: CreateLegalHoldRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, _, _, _ = _require_admin(db, ctx)
    if tm.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "SUB_ADMIN_REQUIRED",
                "message": "Admin Chính chỉ quản trị cấp nền tảng. Legal Hold do Admin phụ của từng công ty tạo cho dữ liệu công ty mình (SEC 01/03).",
            },
        )

    code = payload.hold_code.strip().upper()
    if db.execute(select(LegalHold.id).where(LegalHold.hold_code == code)).scalar_one_or_none():
        raise HTTPException(status_code=409, detail={"code": "HOLD_CODE_EXISTS", "message": f"Mã Legal Hold '{code}' đã tồn tại."})

    try:
        raw_dt = payload.review_date.strip()
        if len(raw_dt) == 10:
            review_dt = datetime.fromisoformat(raw_dt).replace(tzinfo=timezone.utc)
        else:
            review_dt = datetime.fromisoformat(raw_dt.replace("Z", "+00:00"))
            if review_dt.tzinfo is None:
                review_dt = review_dt.replace(tzinfo=timezone.utc)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail={"code": "INVALID_REVIEW_DATE", "message": "Ngày rà soát (review_date) không hợp lệ."}) from exc

    now = datetime.now(timezone.utc)
    hold = LegalHold(
        id=uuid.uuid4(),
        hold_code=code,
        target_table=payload.target_table.strip(),
        target_record_id=payload.target_record_id.strip(),
        hold_owner_id=actor.id,
        hold_reason=payload.hold_reason.strip(),
        review_date=review_dt,
        status="ACTIVE",
        created_at=now,
    )
    db.add(hold)
    db.flush()

    _append_audit(
        db,
        event_type="LEGAL_HOLD_CREATED",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="LegalHold",
        target_id=str(hold.id),
        action="HOLD",
        details={
            "hold_code": code,
            "target_table": hold.target_table,
            "target_record_id": hold.target_record_id,
            "review_date": _iso(review_dt),
            "reason": hold.hold_reason,
        },
    )
    db.commit()
    return {
        "id": str(hold.id),
        "hold_code": hold.hold_code,
        "status": hold.status,
        "review_date": _iso(hold.review_date),
    }


@router.post("/legal-holds/{hold_id}/release")
def release_legal_hold(
    hold_id: UUID,
    payload: ReleaseLegalHoldRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, tenant, _, _ = _require_admin(db, ctx)
    if tm.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "SUB_ADMIN_REQUIRED", "message": "Admin Chính không giải phóng Legal Hold thay cho Admin phụ của công ty."},
        )
    hold = db.get(LegalHold, hold_id)
    if hold is None:
        raise HTTPException(status_code=404, detail={"code": "HOLD_NOT_FOUND", "message": "Không tìm thấy Legal Hold."})
    tenant_user_ids = set(
        db.execute(select(TenantMembership.user_id).where(TenantMembership.tenant_id == tenant.id)).scalars().all()
    )
    if hold.hold_owner_id not in tenant_user_ids:
        raise HTTPException(status_code=404, detail={"code": "HOLD_NOT_FOUND", "message": "Không tìm thấy Legal Hold."})
    if hold.status != "ACTIVE":
        raise HTTPException(status_code=409, detail={"code": "HOLD_NOT_ACTIVE", "message": "Legal Hold này không còn ở trạng thái ACTIVE."})

    now = datetime.now(timezone.utc)
    hold.status = "RELEASED"
    hold.released_at = now
    hold.released_by = actor.id

    _append_audit(
        db,
        event_type="LEGAL_HOLD_RELEASED",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="LegalHold",
        target_id=str(hold.id),
        action="UPDATE",
        details={"hold_code": hold.hold_code, "reason": payload.reason.strip()},
    )
    db.commit()
    return {"id": str(hold.id), "hold_code": hold.hold_code, "status": "RELEASED", "released_at": _iso(now)}


# ---------------------------------------------------------------------------
# 5. Deletion Ledger & Restore Reapplication (SEC 06, VN PDPL 91/2025/QH15)
# ---------------------------------------------------------------------------

class CreateDeletionEntryRequest(BaseModel):
    target_table: str = Field(min_length=2, max_length=80)
    original_record_id: str = Field(min_length=1, max_length=100)
    requested_by: str = Field(min_length=2, max_length=100)
    erasure_category: Literal["CORRECTION", "LEGAL_ERASURE", "BUSINESS_DECISION"] = "LEGAL_ERASURE"
    compliance_regulation: str = Field(default="VN_PDPL_91_2025_QH15", min_length=3, max_length=100)
    deletion_reason: str = Field(min_length=5, max_length=500)


@router.get("/deletion-ledger")
def list_deletion_ledger(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    _, _, tm, tenant, _, _ = _require_admin(db, ctx)
    stmt = (
        select(DeletionLedger, DeletionErasureMetadata, User.username)
        .outerjoin(DeletionErasureMetadata, DeletionErasureMetadata.deletion_ledger_id == DeletionLedger.id)
        .join(User, User.id == DeletionLedger.authorized_by)
        .order_by(desc(DeletionLedger.deleted_at))
    )
    if not tm.is_platform_admin:
        tenant_user_ids = list(
            db.execute(
                select(TenantMembership.user_id).where(TenantMembership.tenant_id == tenant.id)
            ).scalars().all()
        )
        stmt = stmt.where(DeletionLedger.authorized_by.in_(tenant_user_ids))

    rows = db.execute(stmt).all()
    return [
        {
            "id": str(dl.id),
            "target_table": dl.target_table,
            "original_record_id": dl.original_record_id,
            "deletion_reason": dl.deletion_reason,
            "requested_by": dl.requested_by,
            "authorized_by_username": uname,
            "erasure_category": meta.erasure_category if meta else "LEGAL_ERASURE",
            "compliance_regulation": meta.compliance_regulation if meta else dl.compliance_regulation,
            "reapplied_at": _iso(meta.reapplied_at) if meta else None,
            "deleted_at": _iso(dl.deleted_at),
        }
        for dl, meta, uname in rows
    ]


@router.post("/deletion-ledger", status_code=status.HTTP_201_CREATED)
def create_deletion_entry(
    payload: CreateDeletionEntryRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, _, _, _ = _require_admin(db, ctx)
    if tm.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "SUB_ADMIN_REQUIRED",
                "message": "Admin Chính chỉ quản trị cấp nền tảng. Sổ cái Xóa do Admin phụ của từng công ty ghi nhận cho công ty mình (SEC 01/03).",
            },
        )

    # Check active legal hold blocking erasure (SEC 06 & Annex C)
    active_hold = db.execute(
        select(LegalHold).where(
            LegalHold.target_table == payload.target_table.strip(),
            LegalHold.target_record_id == payload.original_record_id.strip(),
            LegalHold.status == "ACTIVE",
        )
    ).scalar_one_or_none()
    if active_hold is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "BLOCKED_BY_LEGAL_HOLD",
                "message": f"Bản ghi đang bị khóa bởi Legal Hold '{active_hold.hold_code}'. Không thể đưa vào Deletion Ledger cho đến khi giải phóng hold.",
            },
        )

    dup = db.execute(
        select(DeletionLedger.id).where(
            DeletionLedger.target_table == payload.target_table.strip(),
            DeletionLedger.original_record_id == payload.original_record_id.strip(),
        )
    ).scalar_one_or_none()
    if dup is not None:
        raise HTTPException(status_code=409, detail={"code": "DELETION_ENTRY_EXISTS", "message": "Bản ghi này đã tồn tại trong Deletion Ledger."})

    now = datetime.now(timezone.utc)
    entry = DeletionLedger(
        id=uuid.uuid4(),
        target_table=payload.target_table.strip(),
        original_record_id=payload.original_record_id.strip(),
        deletion_reason=payload.deletion_reason.strip(),
        authorized_by=actor.id,
        requested_by=payload.requested_by.strip(),
        compliance_regulation=payload.compliance_regulation.strip(),
        deleted_at=now,
    )
    db.add(entry)
    db.flush()

    db.add(
        DeletionErasureMetadata(
            deletion_ledger_id=entry.id,
            erasure_category=payload.erasure_category,
            compliance_regulation=payload.compliance_regulation.strip(),
            reapplied_at=None,
            created_at=now,
        )
    )

    _append_audit(
        db,
        event_type="DELETION_LEDGER_RECORDED",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="DeletionLedger",
        target_id=str(entry.id),
        action="DELETE",
        details={
            "target_table": entry.target_table,
            "original_record_id": entry.original_record_id,
            "erasure_category": payload.erasure_category,
            "compliance_regulation": payload.compliance_regulation.strip(),
        },
    )
    db.commit()
    return {"id": str(entry.id), "status": "RECORDED", "deleted_at": _iso(now)}


@router.post("/deletion-ledger/{entry_id}/reapply")
def mark_deletion_reapplied(
    entry_id: UUID,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, tenant, _, _ = _require_admin(db, ctx)
    if tm.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "SUB_ADMIN_REQUIRED", "message": "Chỉ Admin phụ của công ty mới thao tác trên Deletion Ledger công ty mình."},
        )
    entry = db.get(DeletionLedger, entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail={"code": "DELETION_ENTRY_NOT_FOUND", "message": "Không tìm thấy mục Deletion Ledger."})
    tenant_user_ids = set(
        db.execute(select(TenantMembership.user_id).where(TenantMembership.tenant_id == tenant.id)).scalars().all()
    )
    if entry.authorized_by not in tenant_user_ids:
        raise HTTPException(status_code=404, detail={"code": "DELETION_ENTRY_NOT_FOUND", "message": "Không tìm thấy mục Deletion Ledger."})

    now = datetime.now(timezone.utc)
    meta = db.get(DeletionErasureMetadata, entry.id)
    if meta is None:
        meta = DeletionErasureMetadata(
            deletion_ledger_id=entry.id,
            erasure_category="LEGAL_ERASURE",
            compliance_regulation=entry.compliance_regulation or "VN_PDPL_91_2025_QH15",
            reapplied_at=now,
            created_at=now,
        )
        db.add(meta)
    else:
        meta.reapplied_at = now

    _append_audit(
        db,
        event_type="DELETION_LEDGER_REAPPLIED_ON_RESTORE",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="DeletionLedger",
        target_id=str(entry.id),
        action="UPDATE",
        details={"reapplied_at": _iso(now), "original_record_id": entry.original_record_id},
    )
    db.commit()
    return {"id": str(entry.id), "reapplied_at": _iso(now)}


# ---------------------------------------------------------------------------
# 6. Operations, Policy Versions & Source Freshness (SEC 07, DAT 08, MAT 08)
# ---------------------------------------------------------------------------

@router.get("/operations")
def get_operations_overview(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    _, _, tm, tenant, _, _ = _require_admin(db, ctx)
    now = datetime.now(timezone.utc)
    stale_cutoff = now - timedelta(days=2)

    # 1. Source systems & freshness (DAT 08) — scoped by tenant for Sub-Admin
    src_stmt = select(SourceSystem).order_by(SourceSystem.source_code.asc())
    if not tm.is_platform_admin:
        bound_ids = list(
            db.execute(
                select(TenantSourceBinding.source_system_id).where(TenantSourceBinding.tenant_id == tenant.id)
            ).scalars().all()
        )
        src_stmt = src_stmt.where(SourceSystem.id.in_(bound_ids))
    sources = db.execute(src_stmt).scalars().all()

    source_items = []
    for s in sources:
        latest_batch = db.execute(
            select(ImportBatch)
            .where(ImportBatch.source_system_id == s.id)
            .order_by(desc(ImportBatch.imported_at))
            .limit(1)
        ).scalar_one_or_none()

        freshness = "NO_BATCH"
        ext_dt = None
        if latest_batch is not None:
            ext_dt = latest_batch.extraction_at or latest_batch.imported_at
            if ext_dt is not None:
                if ext_dt.tzinfo is None:
                    ext_dt = ext_dt.replace(tzinfo=timezone.utc)
                freshness = "STALE" if ext_dt < stale_cutoff else "FRESH"
            else:
                freshness = "UNKNOWN"

        source_items.append(
            {
                "id": str(s.id),
                "source_code": s.source_code,
                "source_name": s.source_name,
                "entity_type": s.entity_type,
                "is_active": bool(s.is_active),
                "freshness_status": freshness,
                "latest_batch_code": latest_batch.batch_code if latest_batch else None,
                "latest_extraction_at": _iso(ext_dt),
                "rows_valid": latest_batch.total_rows_valid if latest_batch else 0,
                "rows_quarantined": latest_batch.total_rows_quarantined if latest_batch else 0,
            }
        )

    # 2. Matching runs & ceiling breach telemetry (MAT 08)
    runs = db.execute(select(MatchingRun).order_by(desc(MatchingRun.created_at)).limit(15)).scalars().all()
    run_items = [
        {
            "id": str(r.id),
            "run_code": r.run_code,
            "entity_pool": r.entity_pool,
            "status": r.status,
            "ceiling_breached": bool(r.ceiling_breached),
            "total_pairs_generated": int(getattr(r, "total_pairs_generated", 0) or 0),
            "created_at": _iso(r.created_at),
        }
        for r in runs
    ]

    # 3. Normalization policy versions (SEC 07 Change Control)
    policies = db.execute(
        select(NormalizationPolicy).order_by(desc(NormalizationPolicy.version_number))
    ).scalars().all()
    policy_items = [
        {
            "id": str(p.id),
            "policy_name": p.policy_name,
            "version_number": p.version_number,
            "status": p.status,
            "effective_from": _iso(p.effective_from),
        }
        for p in policies
    ]

    # 4. Export jobs metadata oversight (REV 07 — metadata only, no PII)
    exports = db.execute(select(ExportJob).order_by(desc(ExportJob.created_at)).limit(10)).scalars().all()
    export_items = [
        {
            "id": str(e.id),
            "job_code": e.job_code,
            "export_type": e.export_type,
            "status": e.status,
            "total_items_exported": e.total_items_exported,
            "permitted_audience": e.permitted_audience,
            "created_at": _iso(e.created_at),
        }
        for e in exports
    ]

    return {
        "sources": source_items,
        "matching_runs": run_items,
        "normalization_policies": policy_items,
        "export_jobs": export_items,
    }
