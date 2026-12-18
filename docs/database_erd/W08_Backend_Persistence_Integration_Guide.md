# W08 Backend Persistence Integration Guide

**Đối tượng:** Đội Backend phát triển API Split, Unlink, Hold, Correction và Historical Lookup.  
**Interface chính:** `backend.canonical.reversal_persistence.TemporalReversalPersistence`

## 1. Quy ước Transaction Boundary & Locking
- **Caller sở hữu Transaction ngoài (`session.commit()` / `session.rollback()`):** `TemporalReversalPersistence` tự bọc thao tác bên trong bằng `session.begin_nested()` (SAVEPOINT). Nếu có bất kỳ lỗi nào giữa chừng, toàn bộ thay đổi trong lệnh sẽ tự động rollback mà không để lại orphan rows.
- **Locking tự động theo DB engine:**
  - **PostgreSQL 15:** Tự gọi `pg_advisory_xact_lock(hash64(source_record_id))` theo thứ tự sắp xếp `source_record_id` + `SELECT ... FOR UPDATE` để chống deadlock và race condition khi 2 yêu cầu correction chạy song song.
  - **SQLite:** Tự gọi `reserve_sqlite_writer(session)` (`BEGIN IMMEDIATE`) để tuần tự hóa ghi đồng thời.
- **Khóa lạc quan (Optimistic Version Check):** Backend **bắt buộc** truyền `expected_active_membership_id` (lấy từ phiên xem hiện tại của Approver) và khuyến nghị truyền thêm `expected_source_record_version_id`. Nếu trạng thái DB đã đổi trước khi commit, tầng DB sẽ ném `ReversalStaleMappingError`.

## 2. Ánh xạ Exception → HTTP Status khuyến nghị cho Backend API

| Persistence Exception | Mã lỗi (`exc.code`) tiêu biểu | HTTP Status khuyến nghị |
|---|---|---|
| `ReversalNotFoundError` | `DECISION_NOT_FOUND`, `SOURCE_RECORD_NOT_FOUND`, `TARGET_CANONICAL_NOT_FOUND` | `404 Not Found` |
| `ReversalValidationError` | `DECISION_NOT_APPROVED`, `SELF_APPROVAL_BLOCKED`, `EXPLICIT_CANONICAL_TARGET_REQUIRED`, `INVALID_TEMPORAL_BOUNDARY`, `ENTITY_POOL_MISMATCH` | `422 Unprocessable Entity` (hoặc `403` cho `SELF_APPROVAL_BLOCKED`) |
| `ReversalStaleMappingError` | `STALE_ACTIVE_MEMBERSHIP`, `STALE_SOURCE_VERSION` | `409 Conflict` |
| `ReversalConflictError` | `CANONICAL_REDIRECT_CYCLE`, `TARGET_CANONICAL_NOT_ACTIVE`, `SELF_REDIRECT_BLOCKED`, `DB_INTEGRITY_OR_LOCK_CONFLICT` | `409 Conflict` |

## 3. Ví dụ tích hợp chuẩn trong Backend Service

```python
from backend.canonical.reversal_persistence import (
    TemporalCorrectionCommand,
    TemporalReversalPersistence,
)

persistence = TemporalReversalPersistence()

# Ví dụ: Thực thi SPLIT sau khi Approver đã phê duyệt ReviewDecision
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
    ),
)
db.commit()
```

## 4. Truy vấn lịch sử cho Lookup & QA
- **Tra cứu theo mốc thời gian (`as_of`):** `persistence.query_membership_as_of(db, source_record_id, as_of_dt)`
- **Tra cứu toàn bộ lịch sử thực thể (memberships, canonical fields, changed manifests, audit events):** `persistence.query_entity_history(db, canonical_entity_id)`
- **Chuyển hướng & retire Canonical ID:** `persistence.set_canonical_redirect(db, source_canonical_entity_id=..., target_canonical_entity_id=..., retirement_reason=..., actor_user_id=..., actor_username=...)`
