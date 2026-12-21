# W08 Temporal Reversal Contract

**Module:** `backend/canonical/reversal_persistence.py`<br>
**Schema Revision:** `0016` (`changed_mapping_manifests` + 14 SQLite / 9 PostgreSQL Lifecycle & History Triggers)

## 1. Bất biến nghiệp vụ & dữ liệu (Invariants)
1. **Không xóa vật lý lịch sử (`NO_PHYSICAL_DELETE`):** Mọi bản ghi `canonical_memberships`, `canonical_entities` và `entity_relationships` bị khóa `BEFORE DELETE` ở tầng CSDL. Correction luôn đóng `valid_to = effective_at`, chuyển `status` sang `SUPERSEDED`/`HELD`/`TERMINATED` và tạo bản ghi mới (nếu có).
2. **Khoảng thời gian nửa mở (`[valid_from, valid_to)`):** Mọi `effective_at` phải thỏa `effective_at > old_membership.valid_from`. Bản ghi mới bắt đầu đúng tại `valid_from = effective_at, valid_to = NULL`, đảm bảo liền kề không chồng lấn.
3. **Maker-Checker & Emergency Hold (`REV 03`, `REV 06`, Annex A Figure 3):**
   - `SPLIT`, `UNLINK`, `SUPERSEDE` **bắt buộc** có `ReviewDecision` ở trạng thái `APPROVED`, `approved_by IS NOT NULL`, `proposed_by <> approved_by`, và người thực thi `actor_user_id <> decision.proposed_by`.
   - Riêng `HOLD` khẩn cấp (khi dữ liệu nguồn thay đổi trọng yếu, tombstone hoặc yêu cầu xóa PDPL) cho phép `review_decision_id = None` để đóng băng ngay lập tức trước khi chuyển về hàng đợi review.
4. **Phân quyền RBAC, Thu hồi tức thì & Nhãn truy cập toàn cụm (`SEC 01`, `SEC 02`, `SEC 03`):**
   - Kiểm tra `users.status == 'ACTIVE'`, `user_security_states.revoked_at IS NULL`, và quyền ghi thực tế trong DB (`CANONICAL_SPLIT`/`CANONICAL_MERGE`; `ADMINISTRATOR` không có quyền ghi).
   - Kiểm tra `access_label` và `user_access_scopes` trên **toàn bộ bản ghi thành viên đang active** của cả thực thể cũ và thực thể đích (fail-closed với mọi nhãn ngoài `internal_sales` nếu chưa được cấp scope tường minh).
5. **Không tự ý chọn Canonical ID sống sót & Kiểm tra xung đột cụm đích (`REV 05`, `MAT 05–07`):**
   - Với `SPLIT`/`SUPERSEDE`, caller **bắt buộc** truyền tường minh `target_canonical_entity_id` (đang `ACTIVE` cùng pool) HOẶC `create_new_canonical_code`.
   - Khi chuyển vào `target_canonical_entity_id` sẵn có, tầng DB tự động kiểm tra chéo với toàn bộ thành viên hiện hữu của cụm đích: từ chối nếu tồn tại `PairDecisionConstraint` (`MUST_NOT_MERGE` đang active) hoặc `CandidatePair` có xung đột định danh (`same_entity_blocked` / `blocks_same_entity`).
   - Hỗ trợ `persist_must_not_merge=True` khi `SPLIT`/`UNLINK` để tự động lưu ràng buộc `MUST_NOT_MERGE` với các thành viên còn lại của cụm cũ.
6. **Vô hiệu hóa `CanonicalField` theo Provenance & Đóng thực thể rỗng (`REV 04`, `REV 05`, `Annex C`):**
   - Mọi `CanonicalField` (`is_current = TRUE`) trên thực thể cũ có nguồn gốc (`CanonicalFieldProvenance`) từ bản ghi vừa rời cụm được tự động chuyển `is_current = FALSE, valid_to = effective_at` (vẫn giữ nguyên lịch sử field).
   - Nếu thực thể cũ không còn thành viên `USABLE` nào sau `SPLIT`/`UNLINK`/`SUPERSEDE`, thực thể đó tự động chuyển sang `SPLIT` hoặc `RETIRED` để mã Canonical ID không bao giờ bị tái sử dụng ngầm.
7. **Chống kích hoạt trùng lặp (Idempotency) & Vô hiệu hóa Export phụ thuộc (`REV 07`):**
   - Gọi lại cùng lệnh correction trả về `idempotent_replay=True` không sinh dữ liệu trùng.
   - Tự động đánh dấu `ExportManifestItem.is_superseded = TRUE`, `ExportJob.status = 'SUPERSEDED'` và ghi `ChangedMappingManifest` + `AuditEvent` hash-chained.

## 2. Cấu trúc Command & Result

### `TemporalCorrectionCommand`
| Trường | Kiểu | Bắt buộc | Mô tả |
|---|---|---|---|
| `source_record_id` | `UUID \| str` | Có | Bản ghi nguồn cần đảo ngược/điều chỉnh |
| `expected_active_membership_id` | `UUID \| str` | Có | Khóa lạc quan chống stale mapping |
| `change_type` | `str` | Có | `SPLIT`, `UNLINK`, `HOLD`, `SUPERSEDE` |
| `reason` | `str` | Có | Lý do nghiệp vụ |
| `actor_user_id`, `actor_username` | `UUID \| str`, `str` | Có | Người thực thi được kiểm tra RBAC/revocation/scope |
| `review_decision_id` | `UUID \| str \| None` | Bắt buộc trừ `HOLD` | Quyết định `APPROVED` (Maker-Checker) |
| `effective_at` | `datetime \| None` | Không | Mặc định `UTC now()`, phải `> old.valid_from` |
| `expected_source_record_version_id` | `UUID \| str \| None` | Khuyến nghị | Khóa chống stale source version |
| `target_canonical_entity_id` | `UUID \| str \| None` | Khi `SPLIT`/`SUPERSEDE` | ID thực thể đích `ACTIVE` đã được duyệt |
| `create_new_canonical_code` | `str \| None` | Khi `SPLIT`/`SUPERSEDE` | Mã thực thể mới khi tách cụm |
| `persist_must_not_merge` | `bool` | Không (`False`) | Tạo `PairDecisionConstraint(MUST_NOT_MERGE)` với thành viên còn lại khi `SPLIT`/`UNLINK` |

## 3. Hợp đồng Quan hệ & Truy vấn lịch sử
- `reverse_entity_relationship(session, *, relationship_id, change_type, reason, actor_user_id, actor_username, review_decision_id=None, effective_at=None) -> RelationshipReversalResult`: Đóng hiệu lực `EntityRelationship` (`HOLD` → `HELD`, `UNLINK` → `TERMINATED`, `SUPERSEDE` → `SUPERSEDED`) không xóa vật lý.
- `set_canonical_redirect(session, *, source_canonical_entity_id, target_canonical_entity_id, retirement_reason, actor_user_id, actor_username, retire_status='RETIRED') -> CanonicalRedirectResult`: Chỉ cho phép redirect khi thực thể nguồn không còn thành viên `USABLE` đang mở và không tạo vòng lặp.
- `query_membership_as_of(session, source_record_id, as_of, *, usable_only=True) -> HistoricalSnapshot`: Tra cứu đúng thời điểm `as_of`; mặc định `usable_only=True` loại trừ các liên kết `RETRACTED` hoặc đang mở ở trạng thái `HELD` theo đúng `Annex C`.
- `query_entity_history(session, canonical_entity_id) -> dict`: Trả về đầy đủ `canonical_entity`, `memberships`, `canonical_fields`, `entity_relationships`, `changed_mapping_manifests`, `audit_events`.

## Ràng buộc quyết định và thử lại

- Dùng quyết định APPROVED mới nhất của task PAIR_REVIEW đã RESOLVED, đúng hành động và cặp nguồn. Không dùng lại quyết định ban đầu của membership. Nội dung `correction` phải khớp ví dụ trong hướng dẫn Backend và phiên bản hiện hành. Nếu cặp đã ghim phiên bản thì phải khớp cả phiên bản đó.
- Với quan hệ, `correction` gồm `relationship_id`, `effective_at`, `from_source_record_id`, `to_source_record_id`, `from_canonical_id`, `to_canonical_id`. Các ID dùng chuỗi hoặc null. Khi có quyết định, các nguồn liên quan phải xác định được và thuộc cặp đã duyệt. Trường hợp không chứng minh được phạm vi trả về `DECISION_SCOPE_MISMATCH`. HOLD khẩn cấp vẫn hỗ trợ thiếu quyết định.
- Kiểm tra lại quyền khi thử lại. Chỉ trả kết quả cũ khi yêu cầu trùng với nội dung lưu trong audit của thao tác. Thay đổi đích, phiên bản yêu cầu, thời điểm, người thực hiện, lý do hoặc cờ chống ghép lại sẽ bị từ chối với `REPLAY_MISMATCH`. Thiếu bằng chứng cũng từ chối.
