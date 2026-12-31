"""Secure CLI bootstrap script to create a Main Platform Administrator (RFP SEC 01-05).

Usage:
    python scripts/create_platform_admin.py
    python scripts/create_platform_admin.py --username superadmin --email admin@songnhat.vn --full-name "Admin Chinh"
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import getpass
from pathlib import Path
import re
import sys
import uuid

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from sqlalchemy import select

from backend.api.auth_routes import _append_audit
from backend.database import SessionLocal
from backend.models.access_control import (
    Role,
    Tenant,
    TenantMembership,
    User,
    UserRole,
    UserSecurityState,
)
from backend.review.security import get_password_hash


def _validate_password(password: str) -> str | None:
    if len(password) < 10:
        return "Mật khẩu phải có tối thiểu 10 ký tự."
    if not re.search(r"[A-Z]", password):
        return "Mật khẩu phải có ít nhất 1 chữ HOA (A-Z)."
    if not re.search(r"[a-z]", password):
        return "Mật khẩu phải có ít nhất 1 chữ thường (a-z)."
    if not re.search(r"[0-9]", password):
        return "Mật khẩu phải có ít nhất 1 chữ số (0-9)."
    return None


def main() -> int:
    parser = argparse.ArgumentParser(description="Tạo tài khoản Admin Chính (Platform Administrator) an toàn.")
    parser.add_argument("--username", help="Tên đăng nhập Admin Chính")
    parser.add_argument("--email", help="Email Admin Chính")
    parser.add_argument("--full-name", help="Họ tên hiển thị")
    parser.add_argument(
        "--must-change-password",
        action="store_true",
        help="Bắt buộc đổi mật khẩu ngay lần đăng nhập đầu tiên",
    )
    args = parser.parse_args()

    print("=== TẠO TÀI KHOẢN ADMIN CHÍNH (SONGNAT CRM) ===")
    username = (args.username or input("Tên đăng nhập (vd: superadmin): ")).strip()
    email = (args.email or input("Email (vd: admin@songnhat.vn): ")).strip()
    full_name = (args.full_name or input("Họ tên hiển thị (vd: Quản trị viên Chính): ")).strip()

    if not username or not email or not full_name:
        print("[LỖI] Tên đăng nhập, Email và Họ tên không được để trống.")
        return 1

    while True:
        password = getpass.getpass("Nhập mật khẩu (>= 10 ký tự, HOA, thường, số): ")
        err = _validate_password(password)
        if err:
            print(f"[LỖI] {err}")
            continue
        confirm = getpass.getpass("Nhập lại mật khẩu để xác nhận: ")
        if password != confirm:
            print("[LỖI] Mật khẩu xác nhận không khớp. Vui lòng nhập lại.")
            continue
        break

    now = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        existing = db.execute(
            select(User).where((User.username == username) | (User.email == email))
        ).scalar_one_or_none()
        if existing is not None:
            print(f"[LỖI] Username '{username}' hoặc Email '{email}' đã tồn tại trong hệ thống.")
            return 1

        admin_role = db.execute(select(Role).where(Role.role_code == "ADMINISTRATOR")).scalar_one_or_none()
        if admin_role is None:
            print("[LỖI] Chưa có role ADMINISTRATOR. Hãy chạy 'python -m alembic upgrade head' trước.")
            return 1

        platform_tenant = db.execute(select(Tenant).where(Tenant.tenant_code == "PLATFORM")).scalar_one_or_none()
        if platform_tenant is None:
            platform_tenant = Tenant(
                id=uuid.uuid4(),
                tenant_code="PLATFORM",
                tenant_name="SongNhat Platform (System Root)",
                status="ACTIVE",
                created_at=now,
                updated_at=now,
            )
            db.add(platform_tenant)
            db.flush()

        user = User(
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
        db.add(user)
        db.flush()

        db.add(UserRole(user_id=user.id, role_id=admin_role.id, assigned_by=user.id))
        db.add(
            UserSecurityState(
                user_id=user.id,
                token_version=1,
                revoked_at=None,
                updated_at=now,
            )
        )
        db.add(
            TenantMembership(
                tenant_id=platform_tenant.id,
                user_id=user.id,
                is_platform_admin=True,
                must_change_password=bool(args.must_change_password),
                password_changed_at=None if args.must_change_password else now,
                provisioned_by=user.id,
                created_at=now,
                updated_at=now,
            )
        )
        _append_audit(
            db,
            event_type="PLATFORM_ADMIN_BOOTSTRAP",
            actor_id=user.id,
            actor_username=user.username,
            target_type="User",
            target_id=str(user.id),
            action="CREATE",
            details={"tenant_code": "PLATFORM", "is_platform_admin": True},
        )
        db.commit()

        print("\n[THÀNH CÔNG] Đã tạo tài khoản Admin Chính:")
        print(f"  - Username : {username}")
        print(f"  - Email    : {email}")
        print(f"  - Role     : ADMINISTRATOR (Main Platform Admin)")
        print(f"  - Đăng nhập tại: http://127.0.0.1:8000/login")
        return 0
    except Exception as exc:
        db.rollback()
        print(f"[LỖI] Không thể tạo Admin Chính: {exc}")
        return 1
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
