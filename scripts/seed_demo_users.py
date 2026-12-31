"""Seed Main Admin + 2 Companies (COMP_A & COMP_B) with Sub-Admins, Stewards, Approvers, and isolated records."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import sys
import uuid

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import select

from backend.database import SessionLocal
from backend.models.access_control import (
    Role,
    Tenant,
    TenantMembership,
    TenantSourceBinding,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)
from backend.models.intake import ImportBatch, SourceRecord, SourceRecordVersion, SourceSystem
from backend.review.security import get_password_hash


def _upsert_tenant(db, code: str, name: str, created_by=None) -> Tenant:
    t = db.execute(select(Tenant).where(Tenant.tenant_code == code)).scalar_one_or_none()
    if t is None:
        now = datetime.now(timezone.utc)
        t = Tenant(
            id=uuid.uuid4(),
            tenant_code=code,
            tenant_name=name,
            status="ACTIVE",
            created_by=created_by,
            created_at=now,
            updated_at=now,
        )
        db.add(t)
        db.flush()
    return t


def _ensure_sources_for_tenant(db, tenant: Tenant, created_by) -> list[SourceSystem]:
    now = datetime.now(timezone.utc)
    sources = []
    for suffix, label, pool in (
        ("CRM_A", "Account CRM A", "ACCOUNT"),
        ("CRM_B", "Account CRM B", "ACCOUNT"),
        ("CRM_C", "Contact CRM C", "CONTACT"),
    ):
        scode = f"{tenant.tenant_code}_{suffix}"
        src = db.execute(select(SourceSystem).where(SourceSystem.source_code == scode)).scalar_one_or_none()
        if src is None:
            src = SourceSystem(
                id=uuid.uuid4(),
                source_code=scode,
                source_name=f"{tenant.tenant_name} - {label}",
                system_type="CSV_EXPORT",
                entity_type=pool,
                is_active=True,
                created_by=created_by,
            )
            db.add(src)
            db.flush()
        binding = db.execute(
            select(TenantSourceBinding).where(TenantSourceBinding.source_system_id == src.id)
        ).scalar_one_or_none()
        if binding is None:
            db.add(
                TenantSourceBinding(
                    id=uuid.uuid4(),
                    tenant_id=tenant.id,
                    source_system_id=src.id,
                    created_by=created_by,
                    created_at=now,
                )
            )
        sources.append(src)
    db.flush()
    return sources


def _upsert_user(
    db,
    *,
    username: str,
    email: str,
    full_name: str,
    password: str,
    role_code: str,
    tenant: Tenant,
    is_platform_admin: bool = False,
    must_change_password: bool = False,
    provisioned_by=None,
    sources: list[SourceSystem] | None = None,
) -> User:
    now = datetime.now(timezone.utc)
    role = db.execute(select(Role).where(Role.role_code == role_code)).scalar_one()
    u = db.execute(select(User).where(User.username == username)).scalar_one_or_none()
    if u is None:
        u = User(
            id=uuid.uuid4(),
            username=username,
            email=email,
            password_hash=get_password_hash(password),
            full_name=full_name,
            status="ACTIVE",
            is_active=True,
            created_at=now,
            updated_at=now,
        )
        db.add(u)
        db.flush()
        db.add(UserRole(user_id=u.id, role_id=role.id, assigned_by=provisioned_by))
    else:
        u.password_hash = get_password_hash(password)
        u.status = "ACTIVE"
        u.is_active = True

    sec = db.get(UserSecurityState, u.id)
    if sec is None:
        db.add(UserSecurityState(user_id=u.id, token_version=1))
    else:
        sec.revoked_at = None

    tm = db.get(TenantMembership, u.id)
    if tm is None:
        db.add(
            TenantMembership(
                user_id=u.id,
                tenant_id=tenant.id,
                is_platform_admin=is_platform_admin,
                must_change_password=must_change_password,
                password_changed_at=None if must_change_password else now,
                provisioned_by=provisioned_by,
                created_at=now,
                updated_at=now,
            )
        )
    else:
        tm.tenant_id = tenant.id
        tm.is_platform_admin = is_platform_admin
        tm.must_change_password = must_change_password

    if sources and role_code in {"DATA_STEWARD", "APPROVER", "AUDITOR"}:
        for src in sources:
            ex = db.execute(
                select(UserAccessScope).where(
                    UserAccessScope.user_id == u.id,
                    UserAccessScope.source_system_id == src.id,
                    UserAccessScope.access_label == "internal_sales",
                )
            ).scalar_one_or_none()
            if ex is None:
                db.add(
                    UserAccessScope(
                        id=uuid.uuid4(),
                        user_id=u.id,
                        source_system_id=src.id,
                        entity_type=src.entity_type,
                        access_label="internal_sales",
                        can_export=(role_code == "APPROVER"),
                        granted_by=provisioned_by,
                        granted_at=now,
                        is_active=True,
                    )
                )
    db.flush()
    return u


def _seed_records(db, tenant: Tenant, sources: list[SourceSystem], items: list[tuple[str, str, str]]) -> None:
    now = datetime.now(timezone.utc)
    by_code = {s.source_code: s for s in sources}
    for suffix, skey, legal_name in items:
        src = by_code[f"{tenant.tenant_code}_{suffix}"]
        ex = db.execute(
            select(SourceRecord.id).where(
                SourceRecord.source_system_id == src.id,
                SourceRecord.entity_type == "ACCOUNT",
                SourceRecord.source_key == skey,
            )
        ).scalar_one_or_none()
        if ex is not None:
            continue
        bcode = f"DEMO-{tenant.tenant_code}-{suffix}"
        batch = db.execute(select(ImportBatch).where(ImportBatch.batch_code == bcode)).scalar_one_or_none()
        if batch is None:
            batch = ImportBatch(
                id=uuid.uuid4(),
                batch_code=bcode,
                source_system_id=src.id,
                batch_type="FULL",
                file_name=f"{bcode.lower()}.csv",
                file_checksum=f"chk-{bcode.lower()}",
                file_size_bytes=256,
                total_rows_received=1,
                total_rows_valid=1,
                status="COMPLETED",
                extraction_at=now,
                imported_at=now,
            )
            db.add(batch)
            db.flush()
        rec = SourceRecord(
            id=uuid.uuid4(),
            source_system_id=src.id,
            entity_type="ACCOUNT",
            source_key=skey,
            import_batch_id=batch.id,
            entity_level="company",
            access_label="internal_sales",
            status="ACTIVE",
            record_payload={"legal_name": legal_name},
        )
        db.add(rec)
        db.flush()
        db.add(
            SourceRecordVersion(
                id=uuid.uuid4(),
                source_record_id=rec.id,
                version_number=1,
                import_batch_id=batch.id,
                row_anchor_hash=f"anc-{skey.lower()}",
                raw_payload=dict(rec.record_payload),
                checksum=f"sum-{skey.lower()}",
                effective_from=now,
                is_current=True,
            )
        )


def main() -> None:
    with SessionLocal() as db:
        t_root = _upsert_tenant(db, "PLATFORM", "SongNhat Platform")
        main_admin = _upsert_user(
            db,
            username="platform_admin",
            email="platform_admin@songnhat.vn",
            full_name="Admin Chính Hệ Thống",
            password="PlatformAdmin#2026",
            role_code="ADMINISTRATOR",
            tenant=t_root,
            is_platform_admin=True,
        )

        for code, name, adm_u, adm_p, stw_u, stw_p, app_u, app_p, recs in (
            (
                "COMP_A", "Công ty A",
                "admin_a", "AdminCompA#2026",
                "steward_a", "StewardCompA#2026",
                "approver_a", "ApproverCompA#2026",
                [("CRM_A", "COMPA-001", "Khách hàng riêng Công ty A #1"), ("CRM_B", "COMPA-002", "Khách hàng riêng Công ty A #2")],
            ),
            (
                "COMP_B", "Công ty B",
                "admin_b", "AdminCompB#2026",
                "steward_b", "StewardCompB#2026",
                "approver_b", "ApproverCompB#2026",
                [("CRM_A", "COMPB-001", "Khách hàng riêng Công ty B #1"), ("CRM_B", "COMPB-002", "Khách hàng riêng Công ty B #2")],
            ),
        ):
            t = _upsert_tenant(db, code, name, created_by=main_admin.id)
            srcs = _ensure_sources_for_tenant(db, t, created_by=main_admin.id)
            sub_adm = _upsert_user(
                db, username=adm_u, email=f"{adm_u}@songnhat.vn", full_name=f"Admin Phụ ({name})",
                password=adm_p, role_code="ADMINISTRATOR", tenant=t, is_platform_admin=False, provisioned_by=main_admin.id,
            )
            _upsert_user(
                db, username=stw_u, email=f"{stw_u}@songnhat.vn", full_name=f"Data Steward ({name})",
                password=stw_p, role_code="DATA_STEWARD", tenant=t,
                must_change_password=(stw_u == "steward_a"),
                provisioned_by=sub_adm.id, sources=srcs,
            )
            _upsert_user(
                db, username=app_u, email=f"{app_u}@songnhat.vn", full_name=f"Approver ({name})",
                password=app_p, role_code="APPROVER", tenant=t, provisioned_by=sub_adm.id, sources=srcs,
            )
            _seed_records(db, t, srcs, recs)

        db.commit()
    print("Seeded Main Admin + COMP_A + COMP_B cleanly!")


if __name__ == "__main__":
    main()
