"""CLI utility to provision W10 test accounts (Steward, Approver, Auditor) without hardcoded passwords.

Usage:
    python scripts/seed_w10_test_accounts.py --tenant DEMO_W10
    python scripts/seed_w10_test_accounts.py --tenant DEMO_W10 --skip-force-change

Passwords are generated cryptographically at runtime via `secrets` (never hardcoded in source).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import os
import secrets
import string
import sys
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlalchemy import select

from backend.api.auth_routes import _append_audit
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
from backend.models.intake import SourceSystem
from backend.review.security import get_password_hash


def _gen_strong_password(length: int = 16) -> str:
    alphabet = string.ascii_letters + string.digits + "!@#$%^&*"
    while True:
        pw = "".join(secrets.choice(alphabet) for _ in range(length))
        if (
            any(c.isupper() for c in pw)
            and any(c.islower() for c in pw)
            and any(c.isdigit() for c in pw)
            and any(c in "!@#$%^&*" for c in pw)
        ):
            return pw


def seed_w10_accounts(tenant_code: str, tenant_name: str, skip_force_change: bool) -> None:
    t_code = tenant_code.strip().upper()
    now = datetime.now(timezone.utc)

    with SessionLocal() as db:
        tenant = db.execute(select(Tenant).where(Tenant.tenant_code == t_code)).scalar_one_or_none()
        if tenant is None:
            tenant = Tenant(
                id=uuid.uuid4(),
                tenant_code=t_code,
                tenant_name=tenant_name,
                status="ACTIVE",
                created_at=now,
                updated_at=now,
            )
            db.add(tenant)
            db.flush()

            for suffix, sname, etype in (
                ("CRM_A", "CRM Source A", "ACCOUNT"),
                ("CRM_B", "CRM Source B", "ACCOUNT"),
                ("CRM_C", "CRM Contacts C", "CONTACT"),
            ):
                scode = f"{t_code}_{suffix}"
                src = db.execute(select(SourceSystem).where(SourceSystem.source_code == scode)).scalar_one_or_none()
                if src is None:
                    src = SourceSystem(
                        id=uuid.uuid4(),
                        source_code=scode,
                        source_name=f"{tenant_name} — {sname}",
                        system_type="CRM",
                        entity_type=etype,
                        is_active=True,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(src)
                    db.flush()
                exists_bind = db.execute(
                    select(TenantSourceBinding).where(TenantSourceBinding.source_system_id == src.id)
                ).scalar_one_or_none()
                if exists_bind is None:
                    db.add(
                        TenantSourceBinding(
                            id=uuid.uuid4(),
                            tenant_id=tenant.id,
                            source_system_id=src.id,
                            created_at=now,
                        )
                    )

        src_ids = list(
            db.execute(
                select(TenantSourceBinding.source_system_id).where(TenantSourceBinding.tenant_id == tenant.id)
            ).scalars().all()
        )

        specs = [
            ("DATA_STEWARD", f"steward_{t_code.lower()}", f"steward.{t_code.lower()}@demo.local", f"Data Steward ({t_code})", False),
            ("APPROVER", f"approver_{t_code.lower()}", f"approver.{t_code.lower()}@demo.local", f"Approver ({t_code})", True),
            ("AUDITOR", f"auditor_{t_code.lower()}", f"auditor.{t_code.lower()}@demo.local", f"Auditor ({t_code})", False),
        ]

        print(f"=== W10 TEST ACCOUNTS PROVISIONING ({t_code}) ===")
        for role_code, uname, email, full_name, can_export in specs:
            existing = db.execute(select(User).where(User.username == uname)).scalar_one_or_none()
            if existing is not None:
                print(f"[EXISTS] {role_code:<13} | username={uname} (giữ nguyên mật khẩu hiện tại)")
                continue

            raw_pw = _gen_strong_password()
            role = db.execute(select(Role).where(Role.role_code == role_code)).scalar_one_or_none()
            if role is None:
                role = Role(id=uuid.uuid4(), role_code=role_code, role_name=role_code, created_at=now)
                db.add(role)
                db.flush()
            u = User(
                id=uuid.uuid4(),
                username=uname,
                email=email,
                password_hash=get_password_hash(raw_pw),
                full_name=full_name,
                status="ACTIVE",
                is_active=True,
                created_at=now,
                updated_at=now,
            )
            db.add(u)
            db.flush()

            db.add(UserRole(user_id=u.id, role_id=role.id, assigned_at=now))
            db.add(UserSecurityState(user_id=u.id, token_version=1, updated_at=now))
            db.add(
                TenantMembership(
                    user_id=u.id,
                    tenant_id=tenant.id,
                    is_platform_admin=False,
                    must_change_password=not skip_force_change,
                    created_at=now,
                    updated_at=now,
                )
            )
            for sid in src_ids:
                db.add(
                    UserAccessScope(
                        id=uuid.uuid4(),
                        user_id=u.id,
                        source_system_id=sid,
                        entity_type=None,
                        access_label=None,
                        can_export=can_export,
                        is_active=True,
                        granted_at=now,
                    )
                )
            _append_audit(
                db,
                event_type="W10_TEST_ACCOUNT_PROVISIONED",
                actor_id=None,
                actor_username="cli_seeder",
                target_type="User",
                target_id=str(u.id),
                action="CREATE",
                details={"tenant_code": t_code, "username": uname, "role_code": role_code, "can_export": can_export},
            )
            print(f"[CREATED] {role_code:<12} | username={uname:<22} | password={raw_pw}")

        db.commit()
    print("=== Hoàn tất (mật khẩu sinh ngẫu nhiên chỉ hiển thị 1 lần, không lưu plaintext trong repo) ===")


def main() -> None:
    parser = argparse.ArgumentParser(description="Provision W10 test accounts with random passwords.")
    parser.add_argument("--tenant", default="DEMO_W10", help="Tenant code (default: DEMO_W10)")
    parser.add_argument("--name", default="SongNhat Demo W10", help="Tenant display name")
    parser.add_argument(
        "--skip-force-change",
        action="store_true",
        help="Set must_change_password=False for immediate demo login",
    )
    args = parser.parse_args()
    seed_w10_accounts(args.tenant, args.name, args.skip_force_change)


if __name__ == "__main__":
    main()
