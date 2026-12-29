"""Multi-Tenant Admin Hierarchy (Main Admin -> Sub-Admin -> Steward/Approver).

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-27
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from backend.models.base import GUIDType, ISOUtcDateTime


revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "tenants",
        sa.Column("id", GUIDType, primary_key=True, nullable=False),
        sa.Column("tenant_code", sa.String(50), nullable=False, unique=True),
        sa.Column("tenant_name", sa.String(255), nullable=False),
        sa.Column("status", sa.String(50), nullable=False, server_default="ACTIVE"),
        sa.Column("created_by", GUIDType, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", ISOUtcDateTime, nullable=False),
        sa.Column("updated_at", ISOUtcDateTime, nullable=False),
        sa.CheckConstraint("status IN ('ACTIVE', 'SUSPENDED', 'ARCHIVED')", name="chk_tenant_status"),
    )
    op.create_index("ix_tenants_tenant_code", "tenants", ["tenant_code"], unique=True)
    op.create_index("ix_tenants_status", "tenants", ["status"])

    op.create_table(
        "tenant_memberships",
        sa.Column("user_id", GUIDType, sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True, nullable=False),
        sa.Column("tenant_id", GUIDType, sa.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("is_platform_admin", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("must_change_password", sa.Boolean, nullable=False, server_default=sa.true()),
        sa.Column("password_changed_at", ISOUtcDateTime, nullable=True),
        sa.Column("provisioned_by", GUIDType, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", ISOUtcDateTime, nullable=False),
        sa.Column("updated_at", ISOUtcDateTime, nullable=False),
    )
    op.create_index("ix_tenant_memberships_tenant_id", "tenant_memberships", ["tenant_id"])

    op.create_table(
        "tenant_source_bindings",
        sa.Column("id", GUIDType, primary_key=True, nullable=False),
        sa.Column("tenant_id", GUIDType, sa.ForeignKey("tenants.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("source_system_id", GUIDType, sa.ForeignKey("source_systems.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("created_by", GUIDType, sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", ISOUtcDateTime, nullable=False),
        sa.UniqueConstraint("source_system_id", name="uq_tenant_source_system_exclusive"),
    )
    op.create_index("ix_tenant_source_bindings_tenant_id", "tenant_source_bindings", ["tenant_id"])
    op.create_index(
        "ix_tenant_source_bindings_source_system_id",
        "tenant_source_bindings",
        ["source_system_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("ix_tenant_source_bindings_source_system_id", table_name="tenant_source_bindings")
    op.drop_index("ix_tenant_source_bindings_tenant_id", table_name="tenant_source_bindings")
    op.drop_table("tenant_source_bindings")

    op.drop_index("ix_tenant_memberships_tenant_id", table_name="tenant_memberships")
    op.drop_table("tenant_memberships")

    op.drop_index("ix_tenants_status", table_name="tenants")
    op.drop_index("ix_tenants_tenant_code", table_name="tenants")
    op.drop_table("tenants")
