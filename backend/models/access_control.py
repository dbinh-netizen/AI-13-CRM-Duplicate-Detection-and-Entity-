import uuid
from datetime import datetime, timezone
from sqlalchemy import Index, text, false, true, Column, Integer, String, Boolean, Text, ForeignKey, CheckConstraint, UniqueConstraint, PrimaryKeyConstraint
from backend.models.base import Base, GUIDType, ISOUtcDateTime

class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE', 'REVOKED', 'SUSPENDED')", name="chk_user_status"),
    )

    id = Column(GUIDType, primary_key=True, default=uuid.uuid4)
    username = Column(String(100), unique=True, nullable=False, index=True)
    email = Column(String(255), unique=True, nullable=False, index=True)
    password_hash = Column(String(255), nullable=False)
    full_name = Column(String(255), nullable=False)
    status = Column(String(50), nullable=False, default="ACTIVE")
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))

class Role(Base):
    __tablename__ = "roles"

    id = Column(GUIDType, primary_key=True, default=uuid.uuid4)
    role_code = Column(String(50), unique=True, nullable=False, index=True)
    role_name = Column(String(100), nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

class Permission(Base):
    __tablename__ = "permissions"

    id = Column(GUIDType, primary_key=True, default=uuid.uuid4)
    permission_code = Column(String(100), unique=True, nullable=False, index=True)
    module = Column(String(50), nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))

class UserRole(Base):
    __tablename__ = "user_roles"
    __table_args__ = (
        PrimaryKeyConstraint("user_id", "role_id", name="pk_user_roles"),
        UniqueConstraint("user_id", "role_id", name="uq_user_roles_composite"),
    )

    user_id = Column(GUIDType, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    role_id = Column(GUIDType, ForeignKey("roles.id", ondelete="CASCADE"), nullable=False, index=True)
    assigned_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    assigned_by = Column(GUIDType, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

class RolePermission(Base):
    __tablename__ = "role_permissions"
    __table_args__ = (
        PrimaryKeyConstraint("role_id", "permission_id", name="pk_role_permissions"),
        UniqueConstraint("role_id", "permission_id", name="uq_role_permissions_composite"),
    )

    role_id = Column(GUIDType, ForeignKey("roles.id", ondelete="CASCADE"), nullable=False, index=True)
    permission_id = Column(GUIDType, ForeignKey("permissions.id", ondelete="CASCADE"), nullable=False, index=True)
    granted_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))


def _nullable_scope_indexes():
    # The original UNIQUE constraint covers the fully populated key.
    dims = ("source_system_id", "entity_type", "access_label")
    for mask in range(1, 8):
        missing = {name for bit, name in enumerate(dims) if mask & (1 << bit)}
        keys = [name for name in dims if name not in missing]
        predicate = text(" AND ".join(
            f"{name} IS NULL" if name in missing else f"{name} IS NOT NULL" for name in dims
        ))
        yield Index(f"uq_scope_null_mask_{mask}", "user_id", *keys, unique=True,
                    sqlite_where=predicate, postgresql_where=predicate)


class UserAccessScope(Base):
    """SEC 01 & SEC 03: Scopes user visibility by source system, entity type, and access_label."""
    __tablename__ = "user_access_scopes"
    __table_args__ = (
        UniqueConstraint(
            "user_id", "source_system_id", "entity_type", "access_label",
            name="uq_user_access_scope",
        ),
        *_nullable_scope_indexes(),
        CheckConstraint(
            "entity_type IS NULL OR entity_type IN ('ACCOUNT', 'CONTACT')",
            name="chk_user_scope_entity_type",
        ),
    )

    id = Column(GUIDType, primary_key=True, default=uuid.uuid4)
    user_id = Column(GUIDType, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    source_system_id = Column(GUIDType, ForeignKey("source_systems.id", ondelete="CASCADE"), nullable=True, index=True)
    entity_type = Column(String(50), nullable=True, index=True)
    access_label = Column(String(100), nullable=True, index=True)
    can_export = Column(Boolean, nullable=False, default=False)
    granted_by = Column(GUIDType, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    granted_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    revoked_at = Column(ISOUtcDateTime, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, index=True)


class UserSecurityState(Base):
    """SEC 02: Immediate JWT/session revocation state separated 1:1 from users profile."""
    __tablename__ = "user_security_states"
    __table_args__ = (
        CheckConstraint("token_version >= 1", name="chk_user_sec_token_version_positive"),
    )

    user_id = Column(GUIDType, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    token_version = Column(Integer, nullable=False, default=1, server_default="1")
    revoked_at = Column(ISOUtcDateTime, nullable=True)
    revocation_reason = Column(Text, nullable=True)
    updated_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class Tenant(Base):
    """Company/organization isolation root managed by Platform Main Admin."""
    __tablename__ = "tenants"
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE', 'SUSPENDED', 'ARCHIVED')", name="chk_tenant_status"),
    )

    id = Column(GUIDType, primary_key=True, default=uuid.uuid4)
    tenant_code = Column(String(50), unique=True, nullable=False, index=True)
    tenant_name = Column(String(255), nullable=False)
    status = Column(String(50), nullable=False, default="ACTIVE", index=True)
    created_by = Column(GUIDType, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class TenantMembership(Base):
    """1:1 binding of a User to strictly one Tenant, distinguishing Main Admin vs Company Sub-Admin."""
    __tablename__ = "tenant_memberships"

    user_id = Column(GUIDType, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    tenant_id = Column(GUIDType, ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False, index=True)
    is_platform_admin = Column(Boolean, nullable=False, default=False, server_default=false())
    must_change_password = Column(Boolean, nullable=False, default=True, server_default=true())
    password_changed_at = Column(ISOUtcDateTime, nullable=True)
    provisioned_by = Column(GUIDType, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
    updated_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))


class TenantSourceBinding(Base):
    """Binds each SourceSystem exclusively to one Tenant."""
    __tablename__ = "tenant_source_bindings"
    __table_args__ = (
        UniqueConstraint("source_system_id", name="uq_tenant_source_system_exclusive"),
    )

    id = Column(GUIDType, primary_key=True, default=uuid.uuid4)
    tenant_id = Column(GUIDType, ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False, index=True)
    source_system_id = Column(GUIDType, ForeignKey("source_systems.id", ondelete="RESTRICT"), nullable=False, unique=True, index=True)
    created_by = Column(GUIDType, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = Column(ISOUtcDateTime, nullable=False, default=lambda: datetime.now(timezone.utc))
