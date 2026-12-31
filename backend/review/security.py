"""Cryptographic Security, Token Engine & RBAC Enforcement for SongNhat CRM Review Workflow.

Sub-milestone: P2.4.7 / Security Foundation
Module: backend.review.security

Key Capabilities:
1. Salted Cryptographic Password Hashing via PBKDF2-HMAC-SHA256 (100,000 iterations).
2. Standard HMAC-SHA256 JWT Token Issuance & Verification (Zero external dependencies).
3. Maker-Checker Dual Control Enforcement (`proposer <> approver`).
4. Role-Based Access Control (RBAC) Permission Resolution.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import datetime, timezone, timedelta
from typing import Any, Dict, List, Optional, Set, Union
from uuid import UUID

from fastapi import Depends, HTTPException, Header, Security, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from backend.database import get_db

# Secret key for JWT signing (can be overridden via environment variable)
JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY", "songnhat-crm-maker-checker-dual-control-secret-key-2026")
JWT_ALGORITHM = "HS256"
JWT_EXPIRATION_HOURS = 8
PBKDF2_ITERATIONS = 100_000


class UserContext(BaseModel):
    """Authenticated user context containing identity, tenant, assigned roles and permissions."""

    user_id: str
    username: str
    full_name: Optional[str] = None
    email: Optional[str] = None
    tenant_id: Optional[str] = None
    tenant_code: Optional[str] = None
    is_platform_admin: bool = False
    must_change_password: bool = False
    token_version: Optional[int] = None
    roles: List[str] = Field(default_factory=list)
    permissions: List[str] = Field(default_factory=list)

    def has_role(self, role: str) -> bool:
        return role.upper() in [r.upper() for r in self.roles]

    def has_permission(self, permission: str) -> bool:
        if self.has_role("ADMINISTRATOR") or "ADMIN_ALL" in self.permissions:
            return True
        return permission.upper() in [p.upper() for p in self.permissions]


# ---------------------------------------------------------------------------
# 1. Cryptographic Password Hashing (PBKDF2-HMAC-SHA256)
# ---------------------------------------------------------------------------

def get_password_hash(password: str) -> str:
    """Hash password using salted PBKDF2-HMAC-SHA256 with 100,000 iterations."""
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        PBKDF2_ITERATIONS,
    )
    salt_hex = salt.hex()
    hash_hex = dk.hex()
    return f"pbkdf2_sha256${PBKDF2_ITERATIONS}${salt_hex}${hash_hex}"


def verify_password(plain_password: str, hashed_password: str) -> bool:
    """Verify plain password against PBKDF2-HMAC-SHA256 hash in constant time."""
    try:
        parts = hashed_password.split("$")
        if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
            return False
        iterations = int(parts[1])
        salt = bytes.fromhex(parts[2])
        expected_hash = bytes.fromhex(parts[3])

        computed_hash = hashlib.pbkdf2_hmac(
            "sha256",
            plain_password.encode("utf-8"),
            salt,
            iterations,
        )
        return hmac.compare_digest(computed_hash, expected_hash)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 2. Standard HMAC-SHA256 JWT Token Implementation
# ---------------------------------------------------------------------------

def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("utf-8").rstrip("=")


def _b64url_decode(s: str) -> bytes:
    padding = "=" * (4 - (len(s) % 4)) if len(s) % 4 != 0 else ""
    return base64.urlsafe_b64decode(s + padding)


def create_access_token(
    user_id: Union[str, UUID],
    username: str,
    roles: Optional[List[str]] = None,
    permissions: Optional[List[str]] = None,
    expires_in_hours: int = JWT_EXPIRATION_HOURS,
    *,
    tenant_id: Optional[Union[str, UUID]] = None,
    tenant_code: Optional[str] = None,
    is_platform_admin: bool = False,
    must_change_password: bool = False,
    token_version: Optional[int] = None,
) -> str:
    """Generate cryptographically signed JWT token with identity, tenant, roles, and permissions."""
    header = {"alg": JWT_ALGORITHM, "typ": "JWT"}
    now_ts = int(time.time())
    exp_ts = now_ts + (expires_in_hours * 3600)

    payload: Dict[str, Any] = {
        "sub": str(user_id),
        "username": username,
        "roles": roles or [],
        "permissions": permissions or [],
        "iat": now_ts,
        "exp": exp_ts,
    }
    if tenant_id is not None:
        payload["tenant_id"] = str(tenant_id)
    if tenant_code is not None:
        payload["tenant_code"] = tenant_code
    if is_platform_admin:
        payload["is_platform_admin"] = True
    if must_change_password:
        payload["must_change_password"] = True
    if token_version is not None:
        payload["token_version"] = int(token_version)

    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("utf-8")

    sig = hmac.new(JWT_SECRET_KEY.encode("utf-8"), signing_input, hashlib.sha256).digest()
    sig_b64 = _b64url_encode(sig)

    return f"{header_b64}.{payload_b64}.{sig_b64}"


def decode_access_token(token: str) -> Dict[str, Any]:
    """Verify JWT token signature and expiration, returning decoded payload."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Invalid JWT token format.")

    header_b64, payload_b64, sig_b64 = parts
    signing_input = f"{header_b64}.{payload_b64}".encode("utf-8")

    expected_sig = hmac.new(JWT_SECRET_KEY.encode("utf-8"), signing_input, hashlib.sha256).digest()
    actual_sig = _b64url_decode(sig_b64)

    if not hmac.compare_digest(expected_sig, actual_sig):
        raise ValueError("JWT token signature verification failed.")

    payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    exp = payload.get("exp")
    if exp and int(time.time()) > exp:
        raise ValueError("JWT token has expired.")

    return payload


# ---------------------------------------------------------------------------
# 3. Dual Control (Maker-Checker) Enforcement Guardrail
# ---------------------------------------------------------------------------

def verify_independent_approver(proposer_id: Union[str, UUID], approver_id: Union[str, UUID]) -> bool:
    """
    Enforce Maker-Checker Dual Control constraint (REV 03 / BR-10 / SEC 01).
    Proposer and Approver MUST be strictly different identities.
    Returns True if valid (independent); False if self-approval attempt or invalid.
    """
    if not proposer_id or not approver_id:
        return False

    str_proposer = str(proposer_id).strip().lower()
    str_approver = str(approver_id).strip().lower()

    if not str_proposer or not str_approver:
        return False

    return str_proposer != str_approver


# ---------------------------------------------------------------------------
# 4. FastAPI Dependency Injections for Authentication & RBAC
# ---------------------------------------------------------------------------

bearer_scheme = HTTPBearer(
    auto_error=False,
    scheme_name="BearerAuth",
    description="JWT Bearer token (HMAC-SHA256). Required for Review, Approval, Candidate Detail/Summary/Evidence, and Canonical endpoints.",
)


def get_current_user(
    bearer_creds: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
    authorization: Optional[str] = Header(None, include_in_schema=False),
    db: Session = Depends(get_db),
) -> UserContext:
    """Extract and validate authenticated UserContext from Authorization Bearer header.

    Enforces server-side token revocation (SEC 02 / W10):
    - Rejects expired, malformed, or tampered JWTs with 401.
    - Cross-checks UserSecurityState.token_version, revoked_at, and live User active status
      against the database so logged-out or revoked tokens are immediately invalidated
      across ALL protected endpoints.
    """
    raw_auth = authorization
    if not raw_auth and bearer_creds is not None:
        raw_auth = f"{bearer_creds.scheme} {bearer_creds.credentials}"

    if not raw_auth:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization header.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    scheme, _, token = raw_auth.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid authorization scheme. Bearer token required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        payload = decode_access_token(token)
    except ValueError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token validation failed: {e}",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token_ver = payload.get("token_version")
    live_roles = payload.get("roles", [])
    live_perms = payload.get("permissions", [])
    try:
        uid = UUID(str(payload["sub"]))
    except (ValueError, KeyError):
        uid = None

    if uid is not None and db is not None:
        from sqlalchemy.exc import OperationalError, ProgrammingError
        from backend.models.access_control import Permission, Role, RolePermission, User, UserRole, UserSecurityState

        db_user = db.get(User, uid)
        try:
            sec = db.get(UserSecurityState, uid)
        except (OperationalError, ProgrammingError):
            # Pre-0015 legacy schema compatibility (user_security_states created in migration 0015)
            sec = None

        # Tokens issued by /api/auth/login carry token_version -> enforce live account status + token_version
        if token_ver is not None:
            if db_user is None or not db_user.is_active or db_user.status != "ACTIVE":
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Account is inactive or revoked.",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if sec is not None:
                if sec.revoked_at is not None:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Account access has been revoked.",
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                if int(token_ver) != int(sec.token_version):
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Token has been revoked or logged out.",
                        headers={"WWW-Authenticate": "Bearer"},
                    )
            # Refresh live roles/permissions from DB so revoked roles take effect immediately
            if db_user is not None:
                role_rows = (
                    db.query(Role.role_code)
                    .join(UserRole, UserRole.role_id == Role.id)
                    .filter(UserRole.user_id == uid)
                    .all()
                )
                live_roles = sorted({r[0] for r in role_rows})
                perm_rows = (
                    db.query(Permission.permission_code)
                    .join(RolePermission, RolePermission.permission_id == Permission.id)
                    .join(UserRole, UserRole.role_id == RolePermission.role_id)
                    .filter(UserRole.user_id == uid)
                    .all()
                )
                live_perms = sorted({p[0] for p in perm_rows})
        elif sec is not None and (sec.revoked_at is not None or int(sec.token_version) > 1):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token has been revoked or logged out.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    return UserContext(
        user_id=payload["sub"],
        username=payload["username"],
        tenant_id=payload.get("tenant_id"),
        tenant_code=payload.get("tenant_code"),
        is_platform_admin=bool(payload.get("is_platform_admin", False)),
        must_change_password=bool(payload.get("must_change_password", False)),
        token_version=token_ver,
        roles=live_roles,
        permissions=live_perms,
    )


def require_role(role_name: str):
    """FastAPI dependency factory enforcing that current user possesses specified role."""
    def dependency(user: UserContext = Depends(get_current_user)) -> UserContext:
        if not user.has_role(role_name):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: Required role '{role_name}' is missing.",
            )
        return user
    return dependency


def require_permission(permission_code: str):
    """FastAPI dependency factory enforcing that current user possesses specified permission."""
    def dependency(user: UserContext = Depends(get_current_user)) -> UserContext:
        if not user.has_permission(permission_code):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Access denied: Required permission '{permission_code}' is missing.",
            )
        return user
    return dependency
