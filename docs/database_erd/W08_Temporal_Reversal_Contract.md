# W08 Temporal Reversal Contract

**Module:** `backend/canonical/reversal_persistence.py`  
**Schema Revision:** `0016` (`changed_mapping_manifests` + Lifecycle/History Triggers)

## 1. Bất biến nghiệp vụ & dữ liệu (Invariants)
1. **Không xóa vật lý lịch sử (`NO_PHYSICAL_DELETE`):** Mọi bản ghi `canonical_memberships` và `canonical_entities` bị khóa `BEFORE DELETE` ở tầng CSDL. Correction luôn đóng `valid_to = effective_at`, chuyển `status` sang `SUPERSEDED` (hoặc `HELD`) và chèn bản ghi mới (nếu có).
2. **Khoảng thời gian nửa mở (`[valid_from, valid_to)`):** Mọi `effective_at` phải thỏa `effective_at > old_membership.valid_from`. Bản ghi mới bắt đầu đúng tại `valid_from = effective_at, valid_to = NULL`, đảm bảo liền kề không chồng lấn.
3. **Bắt buộc quyết định đã phê duyệt độc lập (`REV 03`):** `ReviewDecision.status == 'APPROVED'`, `approved_by IS NOT NULL`, `proposed_by <> approved_by`.
4. **Không tự ý chọn Canonical ID sống sót:** Với `SPLIT`/`SUPERSEDE`, caller **bắt buộc** truyền tường minh `target_canonical_entity_id` (đang `ACTIVE` cùng pool) HOẶC `create_new_canonical_code`. Nếu bỏ trống cả hai hoặc truyền cả hai → `ReversalValidationError`.
5. **Chống kích hoạt trùng lặp (Idempotency):** Gọi lại cùng `(source_record_id, review_decision_id, change_type)` trả về `TemporalCorrectionResult(idempotent_replay=True)` mà không tạo thêm membership, manifest hay audit event mới.
6. **Vô hiệu hóa Export phụ thuộc (`REV 07`):** Mọi `ExportManifestItem` tham chiếu `old_membership_id` được đánh dấu `is_superseded = TRUE`, `ExportJob.status` chuyển sang `SUPERSEDED`, và sinh dòng `ChangedMappingManifest`.
7. **Bảo toàn Audit & Provenance:** Mỗi correction ghi 1 `AuditEvent` append-only có hash chain (`previous_event_hash` → `event_hash`) lưu đầy đủ `review_decision_id`, `review_task_id`, `proposed_by`, `approved_by`, `decision_rationale`, `source_record_version_id`, `old/new_canonical_entity_id`, `old/new_membership_id`.

## 2. Cấu trúc Command & Result

### `TemporalCorrectionCommand`
| Trường | Kiểu | Bắt buộc | Mô tả |
|---|---|---|---|
| `source_record_id` | `UUID \| str` | Có | Bản ghi nguồn cần đảo ngược/điều chỉnh |
| `review_decision_id` | `UUID \| str` | Có | Quyết định `APPROVED` (Maker-Checker) |
| `expected_active_membership_id` | `UUID \| str` | Có | Khóa lạc quan chống stale mapping |
| `change_type` | `str` | Có | `SPLIT`, `UNLINK`, `HOLD`, `SUPERSEDE` |
| `reason` | `str` | Có | Lý do nghiệp vụ |
| `actor_user_id`, `actor_username` | `UUID \| str`, `str` | Có | Người thực thi ghi vào `audit_events` |
| `effective_at` | `datetime \| None` | Không | Mặc định `UTC now()`, phải `> old.valid_from` |
| `expected_source_record_version_id` | `UUID \| str \| None` | Khuyến nghị | Khóa chống stale source version |
| `target_canonical_entity_id` | `UUID \| str \| None` | Khi `SPLIT`/`SUPERSEDE` | ID thực thể đích đã được duyệt |
| `create_new_canonical_code` | `str \| None` | Khi `SPLIT`/`SUPERSEDE` | Mã thực thể mới khi tách cụm |

### `TemporalCorrectionResult`
Trả về `source_record_id`, `change_type`, `old_canonical_entity_id`, `new_canonical_entity_id`, `old_membership_id`, `new_membership_id`, `manifest_ids`, `superseded_export_job_ids`, `audit_event_id`, `idempotent_replay`.

## 3. Hợp đồng truy vấn lịch sử
- `query_membership_as_of(session, source_record_id, as_of) -> HistoricalSnapshot`: Trả về liên kết hợp lệ tại thời điểm `as_of` theo điều kiện `valid_from <= as_of AND (valid_to IS NULL OR as_of < valid_to)`.
- `query_entity_history(session, canonical_entity_id) -> dict`: Trả về đầy đủ `canonical_entity`, `memberships`, `canonical_fields`, `changed_mapping_manifests`, `audit_events`.
