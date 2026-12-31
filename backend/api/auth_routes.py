"""RFP-Compliant Role-Based Authentication & Multi-Tenant Admin Hierarchy API.

Implements SongNhat RFP SEC 01, SEC 02, SEC 03, SEC 05, REV 03:
- Main Admin (`is_platform_admin=True`): creates isolated companies (`Tenant`) + 3 dedicated
  `SourceSystem`s + initial company Sub-Admin (`ADMINISTRATOR`, `must_change_password=True`).
- Company Sub-Admin (`ADMINISTRATOR`, `is_platform_admin=False`): provisions, lists, resets,
  and revokes `DATA_STEWARD`, `APPROVER`, and `AUDITOR` strictly inside their own company.
- Forced first-login password change (`must_change_password=True`): blocks all operational &
  admin routes with `403 PASSWORD_CHANGE_REQUIRED` until changed; password change increments
  `user_security_states.token_version` to immediately invalidate the temporary JWT.
- Immediate revocation & logout via `user_security_states.token_version` & `revoked_at`.
- Hash-chained append-only `audit_events` for login success/failure, password change,
  tenant onboarding, user provisioning, password reset, and revocation.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import secrets
import string
from typing import Any, Dict, List, Literal, Optional
import uuid
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, desc, func, or_, select
from sqlalchemy.orm import Session

from backend.database import get_db
from backend.models.access_control import (
    Permission,
    Role,
    RolePermission,
    Tenant,
    TenantMembership,
    TenantSourceBinding,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)
from backend.models.governance import AuditEvent
from backend.models.intake import SourceSystem
from backend.review.security import (
    JWT_EXPIRATION_HOURS,
    UserContext,
    create_access_token,
    decode_access_token,
    get_current_user,
    get_password_hash,
    verify_password,
)


router = APIRouter(tags=["Authentication & Admin Hierarchy (RFP SEC 01-05)"])
TENANT_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,39}$")


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username_or_email: str = Field(min_length=1, max_length=255)
    password: str = Field(min_length=1, max_length=255)


class ChangePasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    current_password: str = Field(min_length=1, max_length=255)
    new_password: str = Field(min_length=10, max_length=255)


class CreateSubAdminTenantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tenant_code: str = Field(min_length=2, max_length=40)
    tenant_name: str = Field(min_length=2, max_length=255)
    admin_username: str = Field(min_length=3, max_length=100)
    admin_email: str = Field(min_length=5, max_length=255)
    admin_full_name: str = Field(min_length=2, max_length=255)
    admin_password: Optional[str] = Field(default=None, min_length=10, max_length=255)


class SubAdminCreateUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=3, max_length=100)
    email: str = Field(min_length=5, max_length=255)
    full_name: str = Field(min_length=2, max_length=255)
    password: Optional[str] = Field(default=None, min_length=10, max_length=255)
    role_code: Literal["DATA_STEWARD", "APPROVER", "AUDITOR"]
    access_labels: List[str] = Field(default_factory=lambda: ["internal_sales"])
    can_export: Optional[bool] = None


class ResetPasswordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    temporary_password: Optional[str] = Field(default=None, min_length=10, max_length=255)


class RevokeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="Revoked by Administrator", min_length=3, max_length=500)


def _generate_temp_password(length: int = 16) -> str:
    upper = string.ascii_uppercase
    lower = string.ascii_lowercase
    digits = string.digits
    symbols = "@#$%&*!"
    alphabet = upper + lower + digits + symbols
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(symbols),
        *[secrets.choice(alphabet) for _ in range(max(length - 4, 8))],
    ]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def _validate_password_strength(pw: str) -> None:
    if (
        not pw
        or len(pw) < 10
        or not any(c.isupper() for c in pw)
        or not any(c.islower() for c in pw)
        or not any(c.isdigit() for c in pw)
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={
                "code": "WEAK_PASSWORD",
                "message": "Mật khẩu phải dài tối thiểu 10 ký tự, gồm chữ Hoa, chữ thường và chữ số.",
            },
        )


def _home_url_for_roles(roles: List[str]) -> str:
    upper = {r.upper() for r in roles}
    if "ADMINISTRATOR" in upper:
        return "/admin"
    if "APPROVER" in upper:
        return "/?screen=approver"
    if "DATA_STEWARD" in upper:
        return "/?screen=records"
    return "/?screen=overview"


def _load_roles_perms(db: Session, user_id: UUID) -> tuple[List[str], List[str]]:
    roles = sorted(
        {
            r[0].upper()
            for r in db.execute(
                select(Role.role_code)
                .join(UserRole, UserRole.role_id == Role.id)
                .where(UserRole.user_id == user_id)
            ).all()
            if r[0]
        }
    )
    perms = sorted(
        {
            p[0].upper()
            for p in db.execute(
                select(Permission.permission_code)
                .join(RolePermission, RolePermission.permission_id == Permission.id)
                .join(UserRole, UserRole.role_id == RolePermission.role_id)
                .where(UserRole.user_id == user_id)
            ).all()
            if p[0]
        }
    )
    return roles, perms


def _ensure_sec_state(db: Session, user_id: UUID) -> UserSecurityState:
    sec = db.get(UserSecurityState, user_id)
    if sec is None:
        sec = UserSecurityState(user_id=user_id, token_version=1)
        db.add(sec)
        db.flush()
    return sec


def _append_audit(
    db: Session,
    *,
    event_type: str,
    actor_id: UUID | None,
    actor_username: str,
    target_type: str,
    target_id: str,
    action: str,
    details: Dict[str, Any],
) -> None:
    latest = db.execute(
        select(AuditEvent.event_hash)
        .order_by(desc(AuditEvent.created_at), desc(AuditEvent.id))
        .limit(1)
    ).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    payload = json.dumps(
        {
            "event_type": event_type,
            "actor_id": str(actor_id) if actor_id else None,
            "target_entity_type": target_type,
            "target_entity_id": target_id,
            "action": action,
            "details_payload": details,
            "previous_event_hash": latest,
            "created_at": now.isoformat(),
        },
        sort_keys=True,
        default=str,
    )
    db.add(
        AuditEvent(
            id=uuid.uuid4(),
            event_type=event_type,
            actor_id=actor_id,
            actor_username=actor_username,
            target_entity_type=target_type,
            target_entity_id=target_id,
            action=action,
            details_payload=details,
            previous_event_hash=latest,
            event_hash=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
            created_at=now,
        )
    )


def _verify_live_user(db: Session, ctx: UserContext, *, allow_temp_pw: bool = False):
    try:
        uid = UUID(ctx.user_id)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_TOKEN", "message": "Token không hợp lệ."},
        ) from exc

    user = db.get(User, uid)
    if user is None or not user.is_active or user.status != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "ACCOUNT_INACTIVE", "message": "Tài khoản không tồn tại hoặc đã bị khóa."},
        )

    sec = _ensure_sec_state(db, user.id)
    if sec.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "ACCOUNT_REVOKED", "message": "Tài khoản đã bị thu hồi quyền (SEC 02)."},
        )
    if ctx.token_version is not None and int(ctx.token_version) != int(sec.token_version):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "TOKEN_VERSION_REVOKED", "message": "Phiên đăng nhập đã hết hiệu lực (SEC 02)."},
        )

    tm = db.get(TenantMembership, user.id)
    tenant = db.get(Tenant, tm.tenant_id) if tm is not None else None
    if tm is None or tenant is None or tenant.status != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "TENANT_INACTIVE", "message": "Tài khoản chưa thuộc công ty hợp lệ."},
        )

    if not allow_temp_pw and tm.must_change_password:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "PASSWORD_CHANGE_REQUIRED",
                "message": "Bạn phải đổi mật khẩu tạm lần đầu trước khi sử dụng hệ thống.",
            },
        )

    roles, perms = _load_roles_perms(db, user.id)
    return user, sec, tm, tenant, roles, perms


def resolve_optional_tenant_source_ids(
    db: Session,
    authorization: str | None,
) -> Optional[List[UUID]]:
    """Shared tenant & RFP security guard for CRM operational endpoints (source-records, candidates).

    Returns:
      - None when no Bearer JWT is supplied (backward compatibility with unauthenticated legacy tests)
        or when token belongs to a legacy non-tenant test user.
      - List[UUID] of SourceSystem IDs exclusively bound to the authenticated user's Tenant.
    Raises:
      - 401 if token is revoked or user is inactive.
      - 403 if user has `must_change_password=True` or holds `ADMINISTRATOR` role (SEC 01).
    """
    if not authorization:
        return None
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    try:
        payload = decode_access_token(token)
    except ValueError:
        return None

    try:
        uid = UUID(str(payload.get("sub")))
    except ValueError:
        return None

    tm = db.get(TenantMembership, uid)
    if tm is None:
        return None

    ctx = UserContext(
        user_id=str(uid),
        username=str(payload.get("username", "")),
        tenant_id=payload.get("tenant_id"),
        tenant_code=payload.get("tenant_code"),
        is_platform_admin=bool(payload.get("is_platform_admin", False)),
        must_change_password=bool(payload.get("must_change_password", False)),
        token_version=payload.get("token_version"),
        roles=payload.get("roles", []),
        permissions=payload.get("permissions", []),
    )
    _, _, live_tm, live_tenant, roles, _ = _verify_live_user(db, ctx, allow_temp_pw=False)
    if "ADMINISTRATOR" in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "code": "ADMINISTRATOR_DATA_ACCESS_FORBIDDEN",
                "message": "SEC 01: ADMINISTRATOR không được phép truy cập dữ liệu khách hàng CRM.",
            },
        )

    return list(
        db.execute(
            select(TenantSourceBinding.source_system_id).where(
                TenantSourceBinding.tenant_id == live_tenant.id
            )
        ).scalars().all()
    )


def _issue_jwt(user: User, sec: UserSecurityState, tm: TenantMembership, tenant: Tenant, roles: List[str], perms: List[str]) -> str:
    return create_access_token(
        user_id=user.id,
        username=user.username,
        roles=roles,
        permissions=perms,
        expires_in_hours=JWT_EXPIRATION_HOURS,
        tenant_id=tenant.id,
        tenant_code=tenant.tenant_code,
        is_platform_admin=bool(tm.is_platform_admin),
        must_change_password=bool(tm.must_change_password),
        token_version=sec.token_version,
    )


LOGIN_MAX_CONSECUTIVE_FAILURES = 5
LOGIN_LOCKOUT_MINUTES = 15


def _get_last_login_at(db: Optional[Session], user_id: UUID) -> Optional[str]:
    if db is None:
        return None
    ts = db.execute(
        select(AuditEvent.created_at)
        .where(
            AuditEvent.event_type == "AUTH_LOGIN_SUCCESS",
            AuditEvent.actor_id == user_id,
        )
        .order_by(desc(AuditEvent.created_at))
        .limit(1)
    ).scalar_one_or_none()
    return ts.isoformat() if ts is not None else None


def _count_consecutive_failed_logins(db: Session, ident: str, user_id: Optional[UUID]) -> int:
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=LOGIN_LOCKOUT_MINUTES)
    match_cond = (
        or_(AuditEvent.actor_id == user_id, AuditEvent.target_entity_id == str(user_id), AuditEvent.target_entity_id == ident[:100])
        if user_id is not None
        else (AuditEvent.target_entity_id == ident[:100])
    )
    recent_events = db.execute(
        select(AuditEvent.event_type)
        .where(
            AuditEvent.event_type.in_(["AUTH_LOGIN_FAILED", "AUTH_LOGIN_SUCCESS"]),
            AuditEvent.created_at >= cutoff,
            match_cond,
        )
        .order_by(desc(AuditEvent.created_at))
        .limit(LOGIN_MAX_CONSECUTIVE_FAILURES + 2)
    ).scalars().all()
    count = 0
    for ev_type in recent_events:
        if ev_type == "AUTH_LOGIN_SUCCESS":
            break
        if ev_type == "AUTH_LOGIN_FAILED":
            count += 1
    return count


def _user_dict(
    user: User,
    sec: UserSecurityState,
    tm: TenantMembership,
    tenant: Tenant,
    roles: List[str],
    perms: List[str],
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    return {
        "user_id": str(user.id),
        "username": user.username,
        "email": user.email,
        "full_name": user.full_name,
        "status": user.status,
        "is_active": bool(user.is_active),
        "tenant_id": str(tenant.id),
        "tenant_code": tenant.tenant_code,
        "tenant_name": tenant.tenant_name,
        "is_platform_admin": bool(tm.is_platform_admin),
        "must_change_password": bool(tm.must_change_password),
        "roles": roles,
        "permissions": perms,
        "token_version": sec.token_version,
        "last_login_at": _get_last_login_at(db, user.id),
        "home_url": _home_url_for_roles(roles),
    }


@router.post("/api/auth/login")
def login(payload: LoginRequest, db: Session = Depends(get_db)) -> Dict[str, Any]:
    ident = payload.username_or_email.strip().lower()
    user = db.execute(
        select(User).where(
            or_(func.lower(User.username) == ident, func.lower(User.email) == ident)
        )
    ).scalar_one_or_none()

    # W10 Section 3.1: Consecutive failed login control (brute-force protection)
    recent_failures = _count_consecutive_failed_logins(db, ident, user.id if user else None)
    if recent_failures >= LOGIN_MAX_CONSECUTIVE_FAILURES:
        _append_audit(
            db,
            event_type="AUTH_LOGIN_LOCKED",
            actor_id=user.id if user else None,
            actor_username=user.username if user else ident[:100],
            target_type="User",
            target_id=str(user.id) if user else ident[:100],
            action="LOGIN",
            details={"reason": "TOO_MANY_FAILED_ATTEMPTS", "consecutive_failures": recent_failures},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail={
                "code": "LOGIN_RATE_LIMITED",
                "message": f"Đăng nhập sai quá {LOGIN_MAX_CONSECUTIVE_FAILURES} lần liên tiếp. Vui lòng thử lại sau {LOGIN_LOCKOUT_MINUTES} phút.",
            },
        )

    if user is None or not verify_password(payload.password, user.password_hash):
        _append_audit(
            db,
            event_type="AUTH_LOGIN_FAILED",
            actor_id=user.id if user else None,
            actor_username=user.username if user else ident[:100],
            target_type="User",
            target_id=str(user.id) if user else ident[:100],
            action="LOGIN",
            details={"reason": "INVALID_CREDENTIALS"},
        )
        db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_CREDENTIALS", "message": "Sai tên đăng nhập hoặc mật khẩu."},
        )

    if not user.is_active or user.status != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "ACCOUNT_INACTIVE", "message": "Tài khoản đã bị khóa hoặc thu hồi."},
        )

    sec = _ensure_sec_state(db, user.id)
    if sec.revoked_at is not None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "ACCOUNT_REVOKED", "message": "Tài khoản đã bị thu hồi quyền (SEC 02)."},
        )

    tm = db.get(TenantMembership, user.id)
    tenant = db.get(Tenant, tm.tenant_id) if tm is not None else None
    if tm is None or tenant is None or tenant.status != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "TENANT_INACTIVE", "message": "Tài khoản chưa thuộc công ty hợp lệ."},
        )

    roles, perms = _load_roles_perms(db, user.id)
    token = _issue_jwt(user, sec, tm, tenant, roles, perms)
    _append_audit(
        db,
        event_type="AUTH_LOGIN_SUCCESS",
        actor_id=user.id,
        actor_username=user.username,
        target_type="User",
        target_id=str(user.id),
        action="LOGIN",
        details={
            "tenant_id": str(tenant.id),
            "tenant_code": tenant.tenant_code,
            "roles": roles,
            "is_platform_admin": bool(tm.is_platform_admin),
            "must_change_password": bool(tm.must_change_password),
        },
    )
    db.commit()

    return {
        "access_token": token,
        "token_type": "bearer",
        "must_change_password": bool(tm.must_change_password),
        "user": _user_dict(user, sec, tm, tenant, roles, perms, db=db),
    }


@router.post("/api/auth/change-password")
def change_password(
    payload: ChangePasswordRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    user, sec, tm, tenant, roles, perms = _verify_live_user(db, ctx, allow_temp_pw=True)
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "INVALID_CURRENT_PASSWORD", "message": "Mật khẩu hiện tại không đúng."},
        )
    if payload.current_password == payload.new_password:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "PASSWORD_REUSE_FORBIDDEN", "message": "Mật khẩu mới phải khác mật khẩu hiện tại."},
        )
    _validate_password_strength(payload.new_password)

    now = datetime.now(timezone.utc)
    user.password_hash = get_password_hash(payload.new_password)
    user.updated_at = now
    tm.must_change_password = False
    tm.password_changed_at = now
    tm.updated_at = now
    sec.token_version += 1
    sec.updated_at = now

    _append_audit(
        db,
        event_type="AUTH_PASSWORD_CHANGED",
        actor_id=user.id,
        actor_username=user.username,
        target_type="User",
        target_id=str(user.id),
        action="UPDATE",
        details={"tenant_code": tenant.tenant_code, "new_token_version": sec.token_version},
    )
    db.commit()

    fresh_token = _issue_jwt(user, sec, tm, tenant, roles, perms)
    return {
        "access_token": fresh_token,
        "token_type": "bearer",
        "must_change_password": False,
        "user": _user_dict(user, sec, tm, tenant, roles, perms, db=db),
    }


@router.get("/api/auth/me")
def get_me(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    user, sec, tm, tenant, roles, perms = _verify_live_user(db, ctx, allow_temp_pw=True)
    return _user_dict(user, sec, tm, tenant, roles, perms, db=db)


@router.post("/api/auth/logout")
def logout(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    user, sec, _, tenant, _, _ = _verify_live_user(db, ctx, allow_temp_pw=True)
    sec.token_version += 1
    sec.updated_at = datetime.now(timezone.utc)
    _append_audit(
        db,
        event_type="AUTH_LOGOUT",
        actor_id=user.id,
        actor_username=user.username,
        target_type="User",
        target_id=str(user.id),
        action="REVOKE",
        details={"tenant_code": tenant.tenant_code, "new_token_version": sec.token_version},
    )
    db.commit()
    return {"status": "LOGGED_OUT"}


# ---------------------------------------------------------------------------
# MAIN ADMIN (Platform Admin): Create & List Companies + Sub-Admins
# ---------------------------------------------------------------------------

@router.get("/api/admin/tenants")
def list_tenants_and_sub_admins(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    _, _, tm, _, roles, _ = _verify_live_user(db, ctx)
    if "ADMINISTRATOR" not in roles or not tm.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "PLATFORM_ADMIN_REQUIRED", "message": "Chỉ Admin chính mới được quản lý công ty & Admin phụ."},
        )

    tenants = db.execute(
        select(Tenant).where(Tenant.tenant_code != "PLATFORM").order_by(Tenant.created_at.asc())
    ).scalars().all()

    out: List[Dict[str, Any]] = []
    for t in tenants:
        members = db.execute(
            select(User, TenantMembership)
            .join(TenantMembership, TenantMembership.user_id == User.id)
            .where(TenantMembership.tenant_id == t.id)
            .order_by(User.created_at.asc())
        ).all()
        sources = db.execute(
            select(SourceSystem.source_code)
            .join(TenantSourceBinding, TenantSourceBinding.source_system_id == SourceSystem.id)
            .where(TenantSourceBinding.tenant_id == t.id)
            .order_by(SourceSystem.source_code)
        ).scalars().all()
        sub_admins = []
        for u, utm in members:
            u_roles, _ = _load_roles_perms(db, u.id)
            if "ADMINISTRATOR" in u_roles:
                sec = db.get(UserSecurityState, u.id)
                sub_admins.append(
                    {
                        "user_id": str(u.id),
                        "username": u.username,
                        "email": u.email,
                        "full_name": u.full_name,
                        "status": u.status,
                        "must_change_password": bool(utm.must_change_password),
                        "is_revoked": bool(sec is not None and sec.revoked_at is not None),
                    }
                )
        out.append(
            {
                "tenant_id": str(t.id),
                "tenant_code": t.tenant_code,
                "tenant_name": t.tenant_name,
                "status": t.status,
                "total_users": len(members),
                "source_systems": list(sources),
                "sub_admins": sub_admins,
            }
        )
    return out


@router.post("/api/admin/tenants", status_code=status.HTTP_201_CREATED)
def create_tenant_and_sub_admin(
    payload: CreateSubAdminTenantRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, _, roles, _ = _verify_live_user(db, ctx)
    if "ADMINISTRATOR" not in roles or not tm.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "PLATFORM_ADMIN_REQUIRED", "message": "Chỉ Admin chính mới được tạo công ty & Admin phụ."},
        )

    code = payload.tenant_code.strip().upper()
    if not TENANT_CODE_RE.match(code) or code == "PLATFORM":
        raise HTTPException(status_code=422, detail={"code": "INVALID_TENANT_CODE", "message": "Mã công ty chỉ gồm A-Z, 0-9, _ hoặc - (2-40 ký tự)."})
    if db.execute(select(Tenant.id).where(Tenant.tenant_code == code)).scalar_one_or_none():
        raise HTTPException(status_code=409, detail={"code": "TENANT_EXISTS", "message": f"Mã công ty '{code}' đã tồn tại."})

    uname = payload.admin_username.strip()
    email = payload.admin_email.strip().lower()
    if db.execute(select(User.id).where(or_(func.lower(User.username) == uname.lower(), func.lower(User.email) == email))).scalar_one_or_none():
        raise HTTPException(status_code=409, detail={"code": "USER_EXISTS", "message": "Username hoặc email Admin phụ đã tồn tại."})

    temp_pw = payload.admin_password if payload.admin_password else _generate_temp_password()
    _validate_password_strength(temp_pw)

    admin_role = db.execute(select(Role).where(Role.role_code == "ADMINISTRATOR")).scalar_one()
    now = datetime.now(timezone.utc)

    tenant = Tenant(
        id=uuid.uuid4(),
        tenant_code=code,
        tenant_name=payload.tenant_name.strip(),
        status="ACTIVE",
        created_by=actor.id,
        created_at=now,
        updated_at=now,
    )
    db.add(tenant)
    db.flush()

    bound_codes = []
    for suffix, label, pool in (
        ("CRM_A", "Account CRM A", "ACCOUNT"),
        ("CRM_B", "Account CRM B", "ACCOUNT"),
        ("CRM_C", "Contact CRM C", "CONTACT"),
    ):
        src = SourceSystem(
            id=uuid.uuid4(),
            source_code=f"{code}_{suffix}",
            source_name=f"{tenant.tenant_name} - {label}",
            system_type="CSV_EXPORT",
            entity_type=pool,
            is_active=True,
            created_by=actor.id,
        )
        db.add(src)
        db.flush()
        db.add(
            TenantSourceBinding(
                id=uuid.uuid4(),
                tenant_id=tenant.id,
                source_system_id=src.id,
                created_by=actor.id,
                created_at=now,
            )
        )
        bound_codes.append(src.source_code)

    sub_admin = User(
        id=uuid.uuid4(),
        username=uname,
        email=email,
        password_hash=get_password_hash(temp_pw),
        full_name=payload.admin_full_name.strip(),
        status="ACTIVE",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    db.add(sub_admin)
    db.flush()
    db.add(UserRole(user_id=sub_admin.id, role_id=admin_role.id, assigned_by=actor.id))
    db.add(UserSecurityState(user_id=sub_admin.id, token_version=1))
    db.add(
        TenantMembership(
            user_id=sub_admin.id,
            tenant_id=tenant.id,
            is_platform_admin=False,
            must_change_password=True,
            provisioned_by=actor.id,
            created_at=now,
            updated_at=now,
        )
    )
    _append_audit(
        db,
        event_type="MAIN_ADMIN_CREATED_SUB_ADMIN",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="Tenant",
        target_id=str(tenant.id),
        action="CREATE",
        details={"tenant_code": code, "sub_admin_username": uname, "sources": bound_codes},
    )
    db.commit()
    return {
        "tenant_id": str(tenant.id),
        "tenant_code": tenant.tenant_code,
        "tenant_name": tenant.tenant_name,
        "source_systems": bound_codes,
        "sub_admin": {
            "user_id": str(sub_admin.id),
            "username": sub_admin.username,
            "email": sub_admin.email,
            "full_name": sub_admin.full_name,
            "must_change_password": True,
            "temporary_password": temp_pw,
        },
    }


# ---------------------------------------------------------------------------
# SUB-ADMIN (Company Admin): Provision, List, Reset PW & Revoke in Own Company
# ---------------------------------------------------------------------------

@router.get("/api/admin/users")
def list_company_users(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    _, _, _, tenant, roles, _ = _verify_live_user(db, ctx)
    if "ADMINISTRATOR" not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "ADMIN_ROLE_REQUIRED", "message": "Chỉ ADMINISTRATOR mới được quản lý tài khoản."},
        )

    rows = db.execute(
        select(User, TenantMembership)
        .join(TenantMembership, TenantMembership.user_id == User.id)
        .where(TenantMembership.tenant_id == tenant.id)
        .order_by(User.created_at.asc(), User.username.asc())
    ).all()

    out: List[Dict[str, Any]] = []
    for u, utm in rows:
        u_roles, _ = _load_roles_perms(db, u.id)
        sec = db.get(UserSecurityState, u.id)
        out.append(
            {
                "user_id": str(u.id),
                "username": u.username,
                "email": u.email,
                "full_name": u.full_name,
                "tenant_code": tenant.tenant_code,
                "roles": u_roles,
                "status": u.status,
                "must_change_password": bool(utm.must_change_password),
                "is_revoked": bool(sec is not None and sec.revoked_at is not None),
            }
        )
    return out


@router.post("/api/admin/users", status_code=status.HTTP_201_CREATED)
def sub_admin_create_user(
    payload: SubAdminCreateUserRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, tenant, roles, _ = _verify_live_user(db, ctx)
    if "ADMINISTRATOR" not in roles or tm.is_platform_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "SUB_ADMIN_REQUIRED", "message": "Chỉ Admin phụ của công ty mới tạo tài khoản Steward/Approver cho công ty mình."},
        )

    uname = payload.username.strip()
    email = payload.email.strip().lower()
    if db.execute(select(User.id).where(or_(func.lower(User.username) == uname.lower(), func.lower(User.email) == email))).scalar_one_or_none():
        raise HTTPException(status_code=409, detail={"code": "USER_EXISTS", "message": "Username hoặc email đã tồn tại."})

    temp_pw = payload.password if payload.password else _generate_temp_password()
    _validate_password_strength(temp_pw)

    role = db.execute(select(Role).where(Role.role_code == payload.role_code)).scalar_one()
    now = datetime.now(timezone.utc)

    new_user = User(
        id=uuid.uuid4(),
        username=uname,
        email=email,
        password_hash=get_password_hash(temp_pw),
        full_name=payload.full_name.strip(),
        status="ACTIVE",
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    db.add(new_user)
    db.flush()
    db.add(UserRole(user_id=new_user.id, role_id=role.id, assigned_by=actor.id))
    db.add(UserSecurityState(user_id=new_user.id, token_version=1))
    db.add(
        TenantMembership(
            user_id=new_user.id,
            tenant_id=tenant.id,
            is_platform_admin=False,
            must_change_password=True,
            provisioned_by=actor.id,
            created_at=now,
            updated_at=now,
        )
    )

    labels = [l.strip() for l in (payload.access_labels or ["internal_sales"]) if l and l.strip()] or ["internal_sales"]
    allow_export = payload.can_export if payload.can_export is not None else (payload.role_code == "APPROVER")
    bound_sources = db.execute(
        select(SourceSystem)
        .join(TenantSourceBinding, TenantSourceBinding.source_system_id == SourceSystem.id)
        .where(TenantSourceBinding.tenant_id == tenant.id)
    ).scalars().all()
    for src in bound_sources:
        for lbl in labels:
            db.add(
                UserAccessScope(
                    id=uuid.uuid4(),
                    user_id=new_user.id,
                    source_system_id=src.id,
                    entity_type=src.entity_type,
                    access_label=lbl,
                    can_export=bool(allow_export),
                    granted_by=actor.id,
                    granted_at=now,
                    is_active=True,
                )
            )

    _append_audit(
        db,
        event_type="SUB_ADMIN_CREATED_USER",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="User",
        target_id=str(new_user.id),
        action="CREATE",
        details={"tenant_code": tenant.tenant_code, "username": uname, "role_code": payload.role_code, "labels": labels},
    )
    db.commit()
    return {
        "user_id": str(new_user.id),
        "username": new_user.username,
        "email": new_user.email,
        "full_name": new_user.full_name,
        "tenant_code": tenant.tenant_code,
        "roles": [payload.role_code],
        "status": new_user.status,
        "must_change_password": True,
        "temporary_password": temp_pw,
    }


@router.post("/api/admin/users/{user_id}/reset-password")
def reset_user_password(
    user_id: UUID,
    payload: ResetPasswordRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, tenant, roles, _ = _verify_live_user(db, ctx)
    if "ADMINISTRATOR" not in roles:
        raise HTTPException(status_code=403, detail={"code": "ADMIN_ROLE_REQUIRED", "message": "Chỉ ADMINISTRATOR mới được đặt lại mật khẩu."})

    target = db.get(User, user_id)
    target_tm = db.get(TenantMembership, user_id) if target is not None else None
    if target is None or target_tm is None:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "message": "Không tìm thấy người dùng."})
    if not tm.is_platform_admin and target_tm.tenant_id != tenant.id:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "message": "Không tìm thấy người dùng."})

    temp_pw = payload.temporary_password if payload.temporary_password else _generate_temp_password()
    _validate_password_strength(temp_pw)

    now = datetime.now(timezone.utc)
    target.password_hash = get_password_hash(temp_pw)
    target.updated_at = now
    target_tm.must_change_password = True
    target_tm.updated_at = now
    sec = _ensure_sec_state(db, target.id)
    sec.token_version += 1
    sec.updated_at = now

    _append_audit(
        db,
        event_type="ADMIN_PASSWORD_RESET",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="User",
        target_id=str(target.id),
        action="UPDATE",
        details={"new_token_version": sec.token_version},
    )
    db.commit()
    return {
        "user_id": str(target.id),
        "username": target.username,
        "must_change_password": True,
        "temporary_password": temp_pw,
    }


@router.post("/api/admin/users/{user_id}/revoke")
def revoke_user(
    user_id: UUID,
    payload: RevokeRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, tm, tenant, roles, _ = _verify_live_user(db, ctx)
    if "ADMINISTRATOR" not in roles:
        raise HTTPException(status_code=403, detail={"code": "ADMIN_ROLE_REQUIRED", "message": "Chỉ ADMINISTRATOR mới được thu hồi tài khoản."})
    if actor.id == user_id:
        raise HTTPException(status_code=422, detail={"code": "SELF_REVOKE_FORBIDDEN", "message": "Không thể tự thu hồi chính mình."})

    target = db.get(User, user_id)
    target_tm = db.get(TenantMembership, user_id) if target is not None else None
    if target is None or target_tm is None:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "message": "Không tìm thấy người dùng."})
    if not tm.is_platform_admin and target_tm.tenant_id != tenant.id:
        raise HTTPException(status_code=404, detail={"code": "USER_NOT_FOUND", "message": "Không tìm thấy người dùng."})

    now = datetime.now(timezone.utc)
    target.status = "REVOKED"
    target.is_active = False
    sec = _ensure_sec_state(db, target.id)
    sec.revoked_at = now
    sec.revocation_reason = payload.reason.strip()
    sec.token_version += 1

    scopes = db.execute(
        select(UserAccessScope).where(and_(UserAccessScope.user_id == target.id, UserAccessScope.is_active.is_(True)))
    ).scalars().all()
    for sc in scopes:
        sc.is_active = False
        sc.revoked_at = now

    _append_audit(
        db,
        event_type="ADMIN_USER_REVOKED",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="User",
        target_id=str(target.id),
        action="REVOKE",
        details={"reason": payload.reason.strip(), "new_token_version": sec.token_version},
    )
    db.commit()
    return {"user_id": str(target.id), "status": "REVOKED"}
