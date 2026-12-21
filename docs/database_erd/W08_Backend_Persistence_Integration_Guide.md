# W08 Backend Persistence Integration Guide

**Đối tượng:** Đội Backend phát triển API Split, Unlink, Hold, Relationship Reversal, Correction và Historical Lookup.<br>
**Interface chính:** `backend.canonical.reversal_persistence.TemporalReversalPersistence`

## 1. Quy ước Transaction Boundary & Locking
- **Caller sở hữu Transaction ngoài (`session.commit()` / `session.rollback()`):** `TemporalReversalPersistence` tự bọc thao tác bên trong bằng `session.begin_nested()` (SAVEPOINT). Nếu có bất kỳ lỗi nào giữa chừng, toàn bộ thay đổi trong lệnh sẽ tự động rollback mà không để lại orphan rows.
- **Locking tự động theo DB engine:**
  - **PostgreSQL 15:** Tự gọi `pg_advisory_xact_lock(hash64(id))` theo thứ tự sắp xếp UUID cho toàn bộ `SourceRecord` và `CanonicalEntity` liên quan trong cụm + `SELECT ... FOR UPDATE` để chống deadlock và race condition khi 2 yêu cầu correction chạy song song.
  - **SQLite:** Tự gọi `reserve_sqlite_writer(session)` (`BEGIN IMMEDIATE`) để tuần tự hóa ghi đồng thời.
- **Khóa lạc quan (Optimistic Version Check):** Backend **bắt buộc** truyền `expected_active_membership_id` (lấy từ phiên xem hiện tại) và khuyến nghị truyền thêm `expected_source_record_version_id`. Nếu trạng thái DB đã đổi trước khi commit, tầng DB sẽ ném `ReversalStaleMappingError`.

## 2. Ánh xạ Exception → HTTP Status khuyến nghị cho Backend API

| Persistence Exception | Mã lỗi (`exc.code`) tiêu biểu | HTTP Status khuyến nghị |
|---|---|---|
| `ReversalAuthorizationError` | `ACTOR_INACTIVE`, `ACTOR_REVOKED`, `INSUFFICIENT_PERMISSION`, `SELF_EXECUTION_BLOCKED`, `RESTRICTED_ACCESS_LABEL` | `403 Forbidden` (`401` cho `ACTOR_REVOKED` / `ACTOR_INACTIVE`) |
| `ReversalNotFoundError` | `DECISION_NOT_FOUND`, `SOURCE_RECORD_NOT_FOUND`, `TARGET_CANONICAL_NOT_FOUND`, `RELATIONSHIP_NOT_FOUND` | `404 Not Found` |
| `ReversalValidationError` | `DECISION_REQUIRED`, `DECISION_NOT_APPROVED`, `SELF_APPROVAL_BLOCKED`, `EXPLICIT_CANONICAL_TARGET_REQUIRED`, `INVALID_TEMPORAL_BOUNDARY`, `ENTITY_POOL_MISMATCH` | `422 Unprocessable Entity` |
| `ReversalStaleMappingError` | `STALE_ACTIVE_MEMBERSHIP`, `STALE_SOURCE_VERSION` | `409 Conflict` |
| `ReversalConflictError` | `DISTINCTNESS_CONSTRAINT_VIOLATION`, `CONFLICTING_IDENTIFIER_BLOCKED`, `SOURCE_CANONICAL_HAS_ACTIVE_MEMBERS`, `CANONICAL_REDIRECT_CYCLE`, `TARGET_CANONICAL_NOT_ACTIVE`, `SELF_REDIRECT_BLOCKED`, `DB_INTEGRITY_OR_LOCK_CONFLICT` | `409 Conflict` |

## 3. Ví dụ tích hợp chuẩn trong Backend Service

```python
from backend.canonical.reversal_persistence import (
    TemporalCorrectionCommand,
    TemporalReversalPersistence,
)

persistence = TemporalReversalPersistence()

# 1. Thực thi SPLIT sau khi Approver độc lập đã phê duyệt ReviewDecision
result = persistence.apply_temporal_correction(
    db,
    TemporalCorrectionCommand(
        source_record_id=record_id,
        review_decision_id=approved_decision_id,
        expected_active_membership_id=current_membership_id,
        expected_source_record_version_id=current_version_id,
        change_type="SPLIT",
        reason="Tách chi nhánh khỏi công ty mẹ theo quyết định duyệt",
        actor_user_id=approver.user_id,
        actor_username=approver.username,
        create_new_canonical_code="CAN-ACC-NEW-001",  # hoặc target_canonical_entity_id=...
        persist_must_not_merge=True,  # MAT 07: ngăn ghép lại tự động ở các run sau
    ),
)
db.commit()

# 2. Thực thi HOLD khẩn cấp khi batch mới phát hiện thay đổi trọng yếu / tombstone (REV 06)
hold_result = persistence.apply_temporal_correction(
    db,
    TemporalCorrectionCommand(
        source_record_id=record_id,
        expected_active_membership_id=current_membership_id,
        change_type="HOLD",
        reason="Phát hiện xung đột MST ở phiên bản bản ghi mới; tạm giữ chờ Steward review",
        actor_user_id=steward.user_id,
        actor_username=steward.username,
        review_decision_id=None,
    ),
)
db.commit()
```

## 4. Đảo ngược Quan hệ, Redirect & Truy vấn lịch sử
- **Đảo ngược / tạm giữ quan hệ Contact–Account hoặc Account hierarchy (`REV 02`):** `persistence.reverse_entity_relationship(db, relationship_id=..., change_type="HOLD" | "UNLINK" | "SUPERSEDE", reason=..., actor_user_id=..., actor_username=..., review_decision_id=...)`
- **Tra cứu theo mốc thời gian (`as_of`):** `persistence.query_membership_as_of(db, source_record_id, as_of_dt, usable_only=True)`
- **Tra cứu toàn bộ lịch sử thực thể (memberships, canonical fields, relationships, changed manifests, audit events):** `persistence.query_entity_history(db, canonical_entity_id)`
- **Chuyển hướng & retire Canonical ID (sau khi đã chuyển hết thành viên `USABLE`):** `persistence.set_canonical_redirect(db, source_canonical_entity_id=..., target_canonical_entity_id=..., retirement_reason=..., actor_user_id=..., actor_username=...)`

## Dữ liệu phê duyệt cần có trước khi gọi persistence

Backend phải lưu phạm vi trong `ReviewDecision.evidence_snapshot["correction"]` ngay khi lập đề xuất để Checker duyệt cùng bằng chứng. Không tự bổ sung từ request thực thi hoặc sửa quyết định lịch sử. Ví dụ cho lệnh SPLIT ở trên, dùng UUID dạng chuỗi và thời điểm UTC ISO 8601.

```python
correction = {
    "source_record_id": str(record_id), "version_id": str(current_version_id),
    "membership_id": str(current_membership_id), "target_id": None,
    "new_code": "CAN-ACC-NEW-001", "effective_at": None,
    "persist_must_not_merge": True,
}
```

`effective_at=None` áp dụng khi lệnh không chỉ định thời điểm. Với đích có sẵn, dùng `target_id` và đặt `new_code=None`. Đối với UNLINK, cả hai trường đích đều rỗng. Đây là giao diện lưu trữ nội bộ. Việc tạo đề xuất qua API và nghiệm thu luồng người dùng cần được kiểm chứng riêng.
