# W08 BA FINAL BUSINESS RULES — REVERSIBLE ENTITY RESOLUTION & BATCH SPLIT

- **Tài liệu:** `docs/backend/W08_BA_FINAL_BUSINESS_RULES.md`
- **Repository:** `dbinh-netizen/AI-13-CRM-Duplicate-Detection-and-Entity-`
- **Branch tài liệu:** `feat/backend-w08-reversible-resolution`
- **Baseline đối chiếu:** `752d8ba7568f4318da52d7d0de3dac1bec009a87` (DB W08 `origin/feat/w08-db-temporal-reversal-persistence` @ `752d8ba`, Matching W08 `origin/feat/w08-incremental-matching-safety` @ `111945e`, FE W08 `origin/feature/KAN-86-w08-fe-correction-history` @ `c020432`, Data W08 `origin/feature/KAN-83-reversible-resolution-dataset` @ `5685a44`)
- **Thẩm quyền BA:** User & Nhóm DB (kiêm vai trò BA theo phân công của trưởng nhóm)
- **Trạng thái tài liệu:**
  - **BA Business Rules (`BA-DEC-01..06`, `BA-OPEN-01..02`):** **FINALIZED (BA CONFIRMED)**
  - **Technical Implementation & Cross-Team Code Sync:** **PENDING TECHNICAL DEPENDENCIES** *(KHÔNG đánh dấu nhóm kỹ thuật là `APPROVED`; KHÔNG tuyên bố Gate 1 đã mở)*

---

## 1. Business Scope (Phạm vi nghiệp vụ W08 v1)

1. **Trong phạm vi (In-Scope W08 API v1):**
   - Quy trình **Maker–Checker** cho hai thao tác đảo ngược/chỉnh sửa thực thể chuẩn đã kích hoạt: **`SPLIT`** (hỗ trợ cả tách 1 bản ghi và Batch Split nhiều bản ghi sang 1 `CanonicalEntity` mới) và **`UNLINK`** (gỡ liên kết một hoặc nhiều `SourceRecord` khỏi `CanonicalEntity` hiện tại mà không xóa dữ liệu nguồn hay lịch sử).
   - Cơ chế bảo vệ dữ liệu theo thời gian thực (**Temporal SCD2 `[valid_from, valid_to)`**), chống stale mapping/version (`expected_active_membership_id`, `expected_source_record_version_id`, `snapshot_fingerprint`), bảo vệ idempotency, và lưu ràng buộc `MUST_NOT_MERGE` sau `SPLIT` / `UNLINK`.
   - Truy vấn lịch sử chỉnh sửa thực thể qua API W08 `GET /api/canonical/entities/{canonical_id}/history` tuân thủ xác thực, thu hồi phiên tức thì (`revoked_at`), kiểm tra phạm vi nhãn truy cập (`UserAccessScope`), và bảo vệ PII (`metadata_only`).
2. **Ngoài phạm vi W08 API v1 (Explicitly Excluded / Fail-Closed):**
   - **`HOLD` và `SUPERSEDE` qua HTTP API v1:** Không mở qua API v1; mọi request tạo/duyệt `HOLD` hoặc `SUPERSEDE` qua API v1 bắt buộc bị từ chối rõ ràng (`HTTP 422`/`400`).
   - **Tự động kích hoạt singleton (`activate-singletons`) và tính lại Golden Record tự động (`recalculate`):** Giữ nguyên fail-closed trong W08 v1.
   - **Xóa vật lý** `SourceRecord`, `CanonicalMembership`, `CanonicalEntity`, `EntityRelationship`, `ReviewDecision`, hoặc `AuditEvent`: Tuyệt đối cấm.
   - **Ghi ngược dữ liệu về hệ thống CRM nguồn:** Không thực hiện.

---

## 2. 8 Quyết định BA đã chốt (`BA-DEC-01..06`, `BA-OPEN-01..02`)

### `BA-DEC-01` — Partial Split vs Full Split và quy tắc thực thể còn lại / Singleton
- **Mã quyết định:** `BA-DEC-01`
- **Trạng thái BA:** **FINALIZED (BA CONFIRMED — Option 1B)**
- **Quy tắc cuối cùng:**
  1. **Phân biệt Partial Split với Full Split và giới hạn bắt buộc `1 <= k < n`, `n >= 2`:**
     - **Partial Split (Duy nhất được hỗ trợ cho lệnh `SPLIT` ở W08 API v1):** Chỉ áp dụng cho `CanonicalEntity` đang `ACTIVE` có $n \ge 2$ `USABLE` memberships và tập bản ghi tách $k$ phải thỏa chặt **`1 <= k < n`**. Tập $k$ bản ghi tách được chuyển sang **một** `CanonicalEntity` mới (`ACTIVE`), đồng thời thực thể gốc **bắt buộc còn lại ít nhất 1 `USABLE` membership (`n - k >= 1`)**.
     - **Entity rỗng không phải kết quả hợp lệ của Partial Split:** Mọi yêu cầu `SPLIT` chọn $k = n$ (hoặc làm số `USABLE` membership còn lại của thực thể gốc giảm về $0$) bị **từ chối ngay tại validation (`HTTP 422`)**.
     - **Full Split** (tách toàn bộ $n$ thành viên sang $m$ thực thể mới hoặc giải thể hoàn toàn cụm cũ): Nằm ngoài phạm vi lệnh `SPLIT` một bước của W08 v1. Trường hợp cần làm rỗng hoàn toàn thực thể gốc ở lần thao tác cuối cùng (giải thể thực thể) phải dùng thao tác **`UNLINK`** và xử lý theo quy tắc của `BA-DEC-03` (chuyển thực thể gốc sang **`RETIRED`**).
  2. **Trường hợp thực thể gốc còn đúng 1 `USABLE` membership (`n - k = 1`, ví dụ tách `k = 1` từ cụm `n = 2`):**
     - Thực thể gốc vẫn giữ nguyên **`status = 'ACTIVE'`** và giữ nguyên **`canonical_code`** gốc (vì liên kết còn lại này đã từng được Approver kích hoạt hợp lệ, tránh gãy tham chiếu hạ nguồn).
     - Bản ghi hoặc nhóm $k$ bản ghi được tách sang `CanonicalEntity` mới chỉ có trạng thái `ACTIVE` sau khi vượt qua đầy đủ quy trình **Maker–Checker `SPLIT`** và lệnh `ACTIVATE` tường minh.
  3. **Cấm thực thể `ACTIVE` không còn membership & Cấm tự động kích hoạt singleton:**
     - Tuyệt đối không cho phép tồn tại `CanonicalEntity` ở trạng thái `ACTIVE` khi còn $0$ `USABLE` memberships.
     - Trạng thái rỗng (`0` `USABLE` memberships) chỉ có thể phát sinh khi thực hiện `UNLINK` phần tử cuối cùng theo `BA-DEC-03` và bắt buộc chuyển thực thể gốc sang **`RETIRED`**.
     - Không tự động kích hoạt singleton mới từ `SourceRecord` đơn lẻ; `POST /api/canonical/activate-singletons` tiếp tục fail-closed (`HTTP 403`).
- **Lý do nghiệp vụ:** Khóa chặt bất biến của Partial Split (`1 <= k < n`, `n >= 2`) giúp tách rạch ròi giữa thao tác tách một nhóm con sang thực thể mới (`SPLIT`, luôn giữ thực thể gốc `ACTIVE`) và thao tác gỡ bỏ thành viên cuối cùng khỏi thực thể (`UNLINK` -> chuyển `RETIRED`), không tạo trạng thái mơ hồ hoặc để người triển khai tự chọn giữa `SPLIT` và `RETIRED` khi entity rỗng. Đồng thời bảo toàn `canonical_code` gốc khi tách 1 bản ghi sai từ cụm 2 bản ghi.
- **Bằng chứng file/branch:**
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/canonical/reversal_persistence.py#L829-L854` (khi `len(remaining_peer_ids) == 0`, hàm đơn lẻ hiện tại tự set `old_entity.status` thành `SPLIT` nếu `change_type == "SPLIT"` hoặc `RETIRED` nếu `UNLINK`/`SUPERSEDE`) và `backend/alembic/versions/0016_w08_reversible_resolution_and_integrity.py#L187-L196` (`trg_prevent_inactive_with_open_membership` cấm chuyển sang non-`ACTIVE` khi còn mở `USABLE` membership).
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/api/canonical_routes.py#L421-L447` (`POST /api/canonical/activate-singletons` trả `HTTP 403` fail-closed).
  - `[FACT]` `origin/feature/KAN-86-w08-fe-correction-history` (`c020432`): `frontend/index.html#L5791-L5808` (`COR-W08-SPLIT-001` giữ thực thể gốc và tách phần tử sai sang thực thể mới).
  - `[FACT]` `origin/feat/w08-incremental-matching-safety` (`111945e`): `backend/review/cluster_service.py#L290-L325` (chặn tự động tái tạo cụm `CandidateCluster` từ các record thuộc cụm đã `SPLIT`).
- **Acceptance Criteria:** `AC-W08-01`, `AC-W08-02`.
- **Technical dependencies:**
  - **DB:** Bổ sung `apply_temporal_correction_batch` xử lý $k$ items trong 1 transaction và tính `remaining_peer_ids` ngoài tập đang tách (hiện `reversal_persistence.py` chỉ xử lý 1 bản ghi/command).
  - **Review/Backend:** Bảng/API `CorrectionProposal` + `CorrectionProposalItem` validate chặt **`1 <= k < n` với `n >= 2`** cho `SPLIT` (từ chối `k = n` bằng `HTTP 422`), bảo đảm không để `CanonicalEntity` `ACTIVE` trống, khóa chọn action kích hoạt singleton tự động.
  - **FE:** Hỗ trợ hiển thị danh sách nhiều bản ghi tách trong `before_state` / `after_preview` khi $k \ge 2$ và chặn người dùng chọn toàn bộ $n$ thành viên khi gửi `SPLIT`.

---

### `BA-DEC-02` — Hành vi khi `REJECT` đề xuất `SPLIT` / `UNLINK`
- **Mã quyết định:** `BA-DEC-02`
- **Trạng thái BA:** **FINALIZED (BA CONFIRMED)**
- **Quy tắc cuối cùng:**
  - Khi Approver chọn **`REJECT`** đối với đề xuất `SPLIT` hoặc `UNLINK`:
    1. Đề xuất chuyển sang trạng thái terminal **`REJECTED`**, bắt buộc lưu `rejection_reason` và `AuditEvent`.
    2. **Giữ nguyên toàn bộ `CanonicalEntity` và `CanonicalMembership` `USABLE` hiện hành** (không mở/đóng membership, không thay đổi `CanonicalField`).
    3. **TUYỆT ĐỐI KHÔNG tự động ghi `PairDecisionConstraint(constraint_type="MUST_NOT_MERGE")`**.
- **Lý do nghiệp vụ:** Bác bỏ đề xuất tách/gỡ liên kết có nghĩa là Approver cho rằng liên kết gộp hiện tại vẫn đúng hoặc đề xuất tách chưa đủ bằng chứng. Nếu dùng lại logic W06 `REJECT` (vốn tự động ghi `MUST_NOT_MERGE`) sẽ tạo nghịch lý dữ liệu: hai bản ghi đang chung `CanonicalEntity` `USABLE` nhưng lại mang cờ cấm hợp nhất.
- **Bằng chứng file/branch:**
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/review/approval_service.py#L515-L582` (`ApprovalService` W06 đang tự động ghi `MUST_NOT_MERGE` vào `PairDecisionConstraint` tại `L553-L582` khi `REJECT` task có `candidate_pair_id`).
  - `[FACT]` `origin/feat/w08-incremental-matching-safety` (`111945e`): `backend/matching/matching_run_service.py#L494-L550` (Matching đọc mọi `PairDecisionConstraint.is_active == True` để ép `HOLD_CONFLICT`).
  - `[FACT]` `origin/feature/KAN-86-w08-fe-correction-history` (`c020432`): `frontend/index.html#L6554`, `#L6646` (FE bắt buộc `rejection_reason` khi chọn `REJECT`).
- **Acceptance Criteria:** `AC-W08-03`.
- **Technical dependencies:**
  - **Backend / Review:** Tách hoàn toàn luồng `POST /api/review/corrections/{proposal_id}/adjudicate` khỏi nhánh `L553-L582` của `ApprovalService` W06 để `REJECT` correction proposal không ghi `PairDecisionConstraint`.

---

### `BA-DEC-03` — Phạm vi HTTP API v1 (`SPLIT` / `UNLINK`), trạng thái membership & `mapping_status` sau `UNLINK`
- **Mã quyết định:** `BA-DEC-03`
- **Trạng thái BA:** **FINALIZED (BA CONFIRMED)**
- **Quy tắc cuối cùng:**
  1. **Phạm vi API v1:** Chỉ cho phép tạo, duyệt và kích hoạt **`SPLIT`** và **`UNLINK`** trên các **`SourceRecord` đang có `status == 'ACTIVE'`** (kiểm tra ở Backend vì DB layer hiện chưa kiểm tra điều kiện này). Mọi yêu cầu gửi `HOLD` hoặc `SUPERSEDE` (hoặc bất kỳ `change_type` nào ngoài `SPLIT`, `UNLINK`) qua API v1 phải bị **từ chối rõ ràng (`HTTP 422`)**.
  2. **Chốt duy nhất trạng thái membership cho `UNLINK` và phân biệt rành mạch với `SPLIT`:**
     - **Đối với `UNLINK` (1 trạng thái duy nhất):** Mọi `CanonicalMembership` bị gỡ liên kết bằng `UNLINK` **bắt buộc phải đóng với `valid_to = batch_effective_at` và `status = 'RETRACTED'`** (không xóa vật lý, không tạo membership mới). **Tuyệt đối không dùng đồng thời `RETRACTED` và `SUPERSEDED` cho cùng nghiệp vụ `UNLINK`.**
     - **Đối với `SPLIT` (khác hoàn toàn `UNLINK`):** `CanonicalMembership` cũ của các bản ghi được tách đóng với `valid_to = batch_effective_at` và **`status = 'SUPERSEDED'`**, đồng thời tạo `CanonicalMembership` mới với `status = 'USABLE'`, `valid_from = batch_effective_at`, `valid_to = NULL` trên `CanonicalEntity` mới. **Không tự áp dụng quy tắc đóng của `UNLINK` (`RETRACTED`) sang cho `SPLIT` và ngược lại.**
     - **`SourceRecord.status`:** Giữ nguyên **`'ACTIVE'`** (không ghi đè, không xóa, không vô hiệu hóa bản ghi nguồn).
     - **`CanonicalEntity` gốc sau `UNLINK`:** Nếu còn $\ge 1$ `USABLE` membership -> giữ `ACTIVE`; nếu `UNLINK` làm entity gốc không còn `USABLE` membership đang mở (`remaining_open == 0`), entity gốc **bắt buộc chuyển sang `RETIRED`** (`retired_at = batch_effective_at`, `retirement_reason`). Không tự động sinh singleton `CanonicalEntity` mới cho bản ghi vừa `UNLINK`.
     - **`mapping_status` (phân biệt rõ với `CanonicalMembership.status`):** `CanonicalMembership.status` là trạng thái của từng dòng liên kết `[valid_from, valid_to)` (`USABLE`, `HELD`, `SUPERSEDED`, `RETRACTED`); còn `mapping_status` (`ACTIVE_MAPPED` | `HISTORICAL_ONLY` | `UNMAPPED`) là trạng thái tổng hợp hiện thời của `SourceRecord` do `CanonicalRegistryService` tính toán (`registry_service.py#L427-L432`). Khi `UNLINK` đóng hết mọi `USABLE` membership đang mở, `mapping_status` trên `/api/canonical/mappings` hiển thị **`HISTORICAL_ONLY`**.
  3. **Kiểm chứng Schema vs Technical Deviation hiện hữu trong code DB:**
     - **Schema & Enum hỗ trợ đầy đủ `RETRACTED`:** `backend/models/canonical.py#L47` (`chk_membership_status`), `0006#L53`, `backend/canonical/constants.py#L19-L23` (`MembershipStatus`, lưu ý repo không có `backend/constants.py`), và `backend/api/canonical_schemas.py#L20` đều định nghĩa đủ 4 giá trị `'USABLE'`, `'HELD'`, `'SUPERSEDED'`, `'RETRACTED'`. Migration `0016` không sửa `chk_membership_status`.
     - **`[TECHNICAL DEVIATION — CẦN SỬA]` trên `reversal_persistence.py#L762-L767`:** Code DB hiện hành đang gán `old_mem.status = MembershipStatus.SUPERSEDED.value` cho **tất cả** `change_type != "HOLD"` (bao gồm cả `UNLINK`), thay vì `'RETRACTED'` cho `UNLINK`. **Đây là `technical deviation` bắt buộc phải sửa ở lớp DB/Batch persistence khi triển khai W08, KHÔNG phải một lựa chọn BA thay thế.**
     - **Lưu ý đối chiếu `query_membership_as_of` (`reversal_persistence.py#L1218-L1242`):** Hàm `query_membership_as_of(..., usable_only=True)` chủ đích lọc bỏ `status != 'RETRACTED'` để loại các liên kết đã bị rút lại (`RETRACTED`) khỏi kết quả resolution history thông thường (trong khi vẫn trả khoảng lịch sử `[valid_from, valid_to)` của `SUPERSEDED` từ `SPLIT` tại $t < \text{valid\_to}$, và vẫn đọc đầy đủ `RETRACTED` khi `usable_only=False` hoặc qua `/history`). Điều này hoàn toàn nhất quán với việc phân biệt `UNLINK -> RETRACTED` và `SPLIT -> SUPERSEDED`.
  4. **`HOLD` nội bộ:** Giữ ở tầng DB service (`TemporalReversalPersistence`) cho kịch bản khẩn cấp nội bộ; chưa mở API HTTP ở W08 v1 vì thiếu quy tắc kiểm tra tự động về source change/tombstone/PDPL và Matching W08 chưa lọc `CanonicalMembership.status == 'HELD'`.
- **Lý do nghiệp vụ:** Phân tách rạch ròi về ngữ nghĩa giữa "điều chuyển/thay thế sang thực thể hợp lệ khác" (`SPLIT -> SUPERSEDED`, vẫn tra cứu được quá khứ chuyển đổi theo điểm thời gian `usable_only=True`) và "gỡ bỏ liên kết sai mà không có thực thể thay thế" (`UNLINK -> RETRACTED`, rút khỏi resolution history), đồng thời dùng đúng enum đã tồn tại trong `chk_membership_status` và giữ `SourceRecord.status = 'ACTIVE'`.
- **Bằng chứng file/branch:**
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/models/canonical.py#L47`, `backend/canonical/constants.py#L19-L23`, `backend/api/canonical_schemas.py#L20`, `backend/alembic/versions/0006_create_canonical_resolution.py#L53` (`chk_membership_status IN ('USABLE', 'HELD', 'SUPERSEDED', 'RETRACTED')`).
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/alembic/versions/0016_w08_reversible_resolution_and_integrity.py` (không sửa `chk_membership_status`; thêm `changed_mapping_manifests` với `UNLINK` tại `#L145` và trigger chống xóa/tái kích hoạt).
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/canonical/reversal_persistence.py#L553-L558` (`HOLD` cho phép `review_decision_id=None`), `#L607` (chưa kiểm tra `SourceRecord.status == 'ACTIVE'`), `#L762-L767` (technical deviation: gán `SUPERSEDED` cho cả `UNLINK`), `#L1218-L1242` (`query_membership_as_of` với `usable_only=True` loại `RETRACTED`).
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/canonical/registry_service.py#L427-L432`, `backend/api/canonical_schemas.py#L194` (`mapping_status = "HISTORICAL_ONLY"` khi `active_memberships` rỗng và còn `all_memberships`).
  - `[FACT]` `origin/feat/w08-incremental-matching-safety` (`111945e`): `backend/matching/` và `docs/test_plans/W08_Matching_Safety_Report.md` (chưa lọc `CanonicalMembership.status == "HELD"`).
- **Acceptance Criteria:** `AC-W08-04`, `AC-W08-05`, `AC-W08-06`.
- **Technical dependencies:**
  - **DB:** Bắt buộc sửa technical deviation tại `reversal_persistence.py#L762-L767` / `apply_temporal_correction_batch` để `UNLINK` luôn ghi `status = 'RETRACTED'` (và giữ `'SUPERSEDED'` riêng cho `SPLIT`). Kiểm tra lại tất cả test DB/Backend nào đang kỳ vọng `SUPERSEDED` cho `UNLINK`.
  - **Backend:** Enforce `SourceRecord.status == 'ACTIVE'` trước khi tạo Proposal và trước khi `ACTIVATE`; reject `422` với `HOLD`/`SUPERSEDE` trên API v1.
  - **FE:** Cập nhật UI/Adapter không cho gửi tạo `HOLD`/`SUPERSEDE` qua Live API v1; hiển thị `RETRACTED` cho các membership bị `UNLINK` và `SUPERSEDED` cho `SPLIT`.
  - **Matching (ngoài v1 cho HOLD):** Nếu mở `HOLD` ở giai đoạn sau, Matching bắt buộc phải đọc `CanonicalMembership.status == 'HELD'`.

---

### `BA-DEC-04` — Thời điểm sinh `canonical_code` & Chuẩn định danh (Option 4B)
- **Mã quyết định:** `BA-DEC-04`
- **Trạng thái BA:** **FINALIZED (BA CONFIRMED — Option 4B)**
- **Quy tắc cuối cùng:**
  1. **Chuẩn định dạng & bất biến:** `canonical_code` là mã opaque không mang ý nghĩa nghiệp vụ, **tuyệt đối không chứa PII** (tên, mã số thuế, email, số điện thoại), và **bất biến vĩnh viễn** sau khi INSERT vào `canonical_entities`.
  2. **Thời điểm sinh (Option 4B):** **Chỉ sinh `canonical_code` thật tại thời điểm `ACTIVATE`** (trong transaction tạo `CanonicalEntity` mới của `SPLIT`). Ở bước tạo Proposal và bước `APPROVE`, thực thể đích mới chỉ mang **trạng thái logic** (`target_mode = "CREATE_NEW"`, hiển thị placeholder `PENDING_ASSIGNMENT` và cờ `is_active = false`).
- **Lý do nghiệp vụ:** Tránh tạo mã `canonical_code` rác/treo khi Proposal bị `REJECT`, `REQUEST_MORE_EVIDENCE`, `SUPERSEDED` hoặc hết hạn stale; đồng thời giữ đúng ranh giới thiết kế hiện có của FE `KAN-86` (FE không tự cấp Canonical ID ở bước Preview).
- **Bằng chứng file/branch:**
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/alembic/versions/0016_w08_reversible_resolution_and_integrity.py` & `docs/database_erd/W08_DB_PR24_PR28_Gap_Analysis.md#L11` (`trg_prevent_canonical_id_mutation` khóa bất biến `canonical_code`).
  - `[FACT]` `origin/feature/KAN-86-w08-fe-correction-history` (`c020432`): `docs/frontend/W08_FE_API_Contract_Mapping.md#L22`, `docs/frontend/W08_Correction_Approval_Queue.md#L24-L25` (FE gắn nhãn `PREVIEW — Chưa kích hoạt (is_active = false)` và không tự sinh Canonical ID).
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/canonical/reversal_persistence.py#L503-L520` (`_check_binding` đơn lẻ hiện bắt buộc khớp `target_id`).
- **Acceptance Criteria:** `AC-W08-07`.
- **Technical dependencies:**
  - **DB:** `apply_temporal_correction_batch` phải hỗ trợ nhận chế độ tạo thực thể mới (`target_mode = "CREATE_NEW"`) cho toàn batch và sinh/nhận 1 `canonical_code` duy nhất tại lúc `ACTIVATE` (xử lý đụng độ `uq_canonical_code` an toàn).
  - **Backend:** Cập nhật `evidence_snapshot["correction"]` để bind theo logical target (`"target_mode": "CREATE_NEW"`) thay vì UUID chưa tồn tại lúc Proposal.

---

### `BA-DEC-05` — Thời điểm hiệu lực `batch_effective_at`
- **Mã quyết định:** `BA-DEC-05`
- **Trạng thái BA:** **FINALIZED (BA CONFIRMED)**
- **Quy tắc cuối cùng:**
  1. Toàn bộ các `CanonicalMembership` bị đóng, các `CanonicalMembership` mới được mở, các `CanonicalField` bị vô hiệu hóa, `ChangedMappingManifest`, `AuditEvent` và trạng thái `CanonicalEntity` (`SPLIT`/`RETIRED`) trong cùng một lệnh `ACTIVATE` Batch **bắt buộc dùng CHUNG một giá trị `batch_effective_at` (UTC) do server (Backend/DB) chốt tại thời điểm thực thi `ACTIVATE`**.
  2. Client (Steward/Approver/FE) **không được phép** truyền `effective_at` tùy ý qua API tạo Proposal, Adjudicate hoặc Activate; nếu gửi sẽ bị từ chối (`HTTP 422`).
  3. Tại bước tạo Proposal và bước `APPROVE`, `evidence_snapshot["correction"]["effective_at"]` được ghim là **`null`** (biểu thị `assign-on-activate`).
  4. Server phải bảo đảm `batch_effective_at > max(old_membership.valid_from)` và `batch_effective_at > max(affected_field.valid_from)` (hoặc chặn bằng `INVALID_TEMPORAL_BOUNDARY` nếu phát hiện bất thường đồng hồ).
- **Lý do nghiệp vụ:** Khoảng thời gian giữa lúc Proposal và lúc Activate có thể kéo dài nhiều giờ hoặc nhiều ngày; gán 1 mốc UTC server duy nhất lúc `ACTIVATE` bảo đảm mọi bản ghi trong batch cắt lát đồng bộ tại đúng một thời điểm (`old.valid_to == new.valid_from == batch_effective_at`), không tạo khoảng hở hoặc chồng lấn SCD2, và khớp cơ chế `effective_at = None` mà DB Guide đã chuẩn bị.
- **Bằng chứng file/branch:**
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `docs/database_erd/W08_Backend_Persistence_Integration_Guide.md#L86` (`details_payload["effective_at"] = None` được hỗ trợ khi bind) và `backend/canonical/reversal_persistence.py#L947`.
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/models/canonical.py#L46-L61` (`chk_temporal_validity`, `excl_canonical_membership_no_overlap`).
- **Acceptance Criteria:** `AC-W08-08`.
- **Technical dependencies:**
  - **DB:** `apply_temporal_correction_batch` áp dụng 1 `batch_effective_at` UTC nhất quán cho mọi items, fields, entity retirement, manifest và audit trong cùng transaction.
  - **Backend:** Strip/từ chối input `effective_at` từ client và tạo 1 `datetime.now(timezone.utc)` (hoặc truyền `None` để DB chốt 1 mốc chung) lúc `ACTIVATE`.

---

### `BA-DEC-06` — Mặc định `persist_must_not_merge`
- **Mã quyết định:** `BA-DEC-06`
- **Trạng thái BA:** **FINALIZED (BA CONFIRMED — Option 6A, Fail-Closed)**
- **Quy tắc cuối cùng:**
  1. **Mặc định bắt buộc (`fail-closed`):** Trong W08 v1, **`persist_must_not_merge` luôn được cưỡng chế bằng `true`** cho cả `SPLIT` và `UNLINK`. **Không cho phép** client gửi `persist_must_not_merge = false` (trả lỗi `HTTP 422` nếu cố tình truyền `false`).
  2. **Quy tắc sinh cặp `MUST_NOT_MERGE` cho Batch Split / Unlink:**
     - Gọi `moving_set` là tập các `SourceRecord` bị tách/gỡ trong proposal, và `staying_peers` là tập các `SourceRecord` có `CanonicalMembership` đang mở (`status = 'USABLE'`, `valid_to IS NULL`) còn ở lại trên `CanonicalEntity` gốc **sau khi loại bỏ toàn bộ `moving_set`**.
     - **Tạo `PairDecisionConstraint(constraint_type="MUST_NOT_MERGE", is_active=True)` cho TẤT CẢ các cặp $(m, s)$ với $m \in \text{moving\_set}$ và $s \in \text{staying\_peers}$** (sắp xếp thứ tự `(source_record_a_id, source_record_b_id)` theo chuẩn DB).
     - **TUYỆT ĐỐI KHÔNG** tạo `MUST_NOT_MERGE` giữa các bản ghi cùng nằm trong `moving_set` với nhau (để nhóm `{B, C}` tách cùng nhau vẫn hợp lệ trong `CanonicalEntity` mới).
  3. **Enforce đồng bộ:** Mọi luồng Matching, Proposal, Approval và Canonical Activation phải tôn trọng `PairDecisionConstraint(is_active=True)`.
- **Lý do nghiệp vụ:** Khắc phục rủi ro nghiêm trọng nhất của entity resolution có thể đảo ngược: vừa tách xong thì đợt matching kế tiếp lại gom về cụm cũ. Đồng thời tránh lỗi chí mạng nếu chạy tuần tự lệnh 1-bản-ghi của DB hiện tại (khi tách `B` ra khỏi `{A, B, C}`, `C` vẫn đang nằm ở cụm cũ nên lệnh 1 sẽ ghi `MUST_NOT_MERGE(B, C)` và làm lệnh 2 tách `C` vào cụm `B` thất bại).
- **Bằng chứng file/branch:**
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/canonical/reversal_persistence.py#L132` (`persist_must_not_merge: bool = False`), `#L829-L885` (tính `remaining_peer_ids` sau khi đóng 1 bản ghi), `#L364-L440` (`_verify_target_cluster_compatibility` chặn gộp khi có `MUST_NOT_MERGE`).
  - `[FACT]` `origin/feat/w08-incremental-matching-safety` (`111945e`): `backend/matching/matching_run_service.py#L494-L550` và `tests/test_w08_matching_safety.py#L340-L370` (Matching gắn `HOLD_CONFLICT` dựa trên `PairDecisionConstraint.is_active == True`).
- **Acceptance Criteria:** `AC-W08-09`, `AC-W08-10`.
- **Technical dependencies:**
  - **DB:** `apply_temporal_correction_batch` phải tính `staying_peers` dựa trên toàn bộ `moving_set` trước khi ghi `PairDecisionConstraint`.
  - **Backend:** Ép `persist_must_not_merge=True` ở service và reject `422` nếu request payload truyền `false`.
  - **Matching / Review:** Hợp nhất nhánh `111945e` vào `main` và kiểm tra cả `activation_service` cũng chặn khi có `MUST_NOT_MERGE`.

---

### `BA-OPEN-01` — Xử lý Golden Record / `CanonicalField` sau `SPLIT` / `UNLINK`
- **Mã quyết định:** `BA-OPEN-01`
- **Trạng thái BA:** **FINALIZED (BA CONFIRMED — Invalidate Only + Flag Recalculation)**
- **Quy tắc cuối cùng:**
  1. Tại transaction `ACTIVATE` của `SPLIT` hoặc `UNLINK`, thực hiện **vô hiệu hóa (`is_current = False`, `valid_to = batch_effective_at`)** mọi `CanonicalField` hiện hành trên `CanonicalEntity` gốc có liên kết `CanonicalFieldProvenance` trỏ tới bất kỳ `SourceRecord` nào thuộc `moving_set` (vẫn giữ nguyên các bản ghi lịch sử `CanonicalField` và `CanonicalFieldProvenance`).
  2. **KHÔNG tự động tính lại (recalculate) hoặc ghi mới Golden Record (`CanonicalField` mới)** bên trong transaction `SPLIT` / `UNLINK` của W08 v1.
  3. Hệ thống phải trả cờ đánh dấu thực thể gốc (và thực thể mới được tách) đang ở trạng thái **cần tính lại Golden Record (`golden_record_recalculation_required = true`)** kèm danh sách `invalidated_canonical_field_ids` để hiển thị cảnh báo rõ ràng cho người dùng và cho quy trình Golden Record survivorship riêng về sau.
- **Lý do nghiệp vụ:** Chính sách survivorship ưu tiên chọn giá trị thắng (`winning_source_key`, `precedence_rule`) cho Golden Record sau tách cụm chưa có quy tắc hoàn chỉnh (Data team `KAN-83` gắn `DATA-W08-09` là `PENDING_BUSINESS_RULE`) và endpoint tạo Golden Record hiện vẫn fail-closed (`403`). Đóng các field mất provenance bảo đảm không giữ giá trị sai nguồn mà không suy đoán bừa giá trị thay thế.
- **Bằng chứng file/branch:**
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/canonical/reversal_persistence.py#L770-L795` (chỉ đóng `CanonicalField` theo `CanonicalFieldProvenance`, không tính lại field mới).
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/api/canonical_routes.py#L480-L505` (endpoint tạo Golden Record trả `HTTP 403` fail-closed).
  - `[FACT]` `origin/feature/KAN-83-reversible-resolution-dataset` (`5685a44`): `docs/database_erd/W08_Source_Provenance_Report.md#L28` (`DATA-W08-09` ở trạng thái `PENDING_BUSINESS_RULE`).
- **Acceptance Criteria:** `AC-W08-11`.
- **Technical dependencies:**
  - **DB:** Giữ nguyên hành vi đóng `CanonicalField` theo provenance trong hàm batch cho tất cả `SourceRecord` thuộc `moving_set`.
  - **Backend:** Bổ sung `invalidated_canonical_field_ids` và `golden_record_recalculation_required` vào response của `ACTIVATE` và detail entity (không trả `field_value`).
  - **FE:** Hiển thị cảnh báo cần tính lại Golden Record khi có field bị vô hiệu hóa; không tự hiển thị giá trị Golden dự đoán.

---

### `BA-OPEN-02` — Khả năng hiển thị trong History & Bảo vệ PII
- **Mã quyết định:** `BA-OPEN-02`
- **Trạng thái BA:** **FINALIZED (BA CONFIRMED)**
- **Quy tắc cuối cùng:**
  1. **Chỉ trả `decision_reason` trong History v1 (`GET /api/canonical/entities/{canonical_id}/history`):**
     - Chỉ trả trường **`decision_reason`** (lý do quyết định chính thức gắn với `ChangedMappingManifest.reason` / lý do phê duyệt của `ReviewDecision` tương ứng trên từng mốc lịch sử).
     - **KHÔNG trả `decision_rationale`** trong History API v1 cho đến khi có chính sách phân tách & kiểm duyệt riêng đối với giải trình nội bộ của Steward.
  2. **Redact hoàn toàn dữ liệu nhạy cảm / PII (`metadata_only = true`):**
     - Tuyệt đối **redact / không trả** trong API response của History v1 và Correction Queue: `field_value`, `raw_payload`, `record_payload`, `competing_values`, `evidence_snapshot` thô và raw `AuditEvent.details_payload`. Chỉ trả `field_name`, `precedence_rule`, `is_current`, `valid_from`, `valid_to`, metadata định danh (`source_system`, `source_key`, `version_number`), trạng thái membership, `review_decision_id`, `approved_by`, và `decision_reason`.
  3. **Kiểm soát truy cập 3 lớp bắt buộc trên History API v1:**
     - Endpoint `GET /api/canonical/entities/{canonical_id}/history` **không được mở public**: mọi request bắt buộc vượt qua đồng thời:
       1. **Auth:** JWT hợp lệ + `verify_active_db_user` (`User.is_active == True` và `User.status == 'ACTIVE'`).
       2. **Thu hồi tức thì (`revoked_at`):** `UserSecurityState.revoked_at IS NULL` (nếu không thỏa -> `HTTP 401`).
       3. **Phạm vi nhãn truy cập (`UserAccessScope`):** Kiểm tra `UserAccessScope` từ DB đối chiếu với `access_label` của toàn bộ `SourceRecord` thuộc thực thể và lịch sử provenance của thực thể đó; thiếu quyền đọc hoặc thiếu bất kỳ scope nào -> fail-closed **`HTTP 403`**. Không áp dụng bypass mặc định `TEMPORARY_PERMITTED_ACCESS_LABELS` trên endpoint W08.
- **Lý do nghiệp vụ:** Đáp ứng bảng lịch sử 9 cột (có cột `Decision Reason`) của FE `KAN-86` để kiểm toán lý do tách/gỡ liên kết, đồng thời khóa chặt lỗ hổng rò rỉ PII nếu trả trực tiếp `field_value` từ `query_entity_history` (`L1368`) hoặc `decision_rationale` chưa có quy chuẩn chống lộ PII.
- **Bằng chứng file/branch:**
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/canonical/reversal_persistence.py#L1289-L1415` (`query_entity_history` trả `"field_value"` tại `L1368` và không tự check Auth/`revoked_at`/`UserAccessScope`).
  - `[FACT]` `feat/backend-w08-reversible-resolution` (`752d8ba`): `backend/review/evidence_snapshot.py#L29-L100` (`verify_active_db_user` chưa check `UserSecurityState.revoked_at`) và `backend/canonical/registry_service.py#L58` (`TEMPORARY_PERMITTED_ACCESS_LABELS = {"internal_sales"}`).
  - `[FACT]` `origin/feature/KAN-86-w08-fe-correction-history` (`c020432`): `docs/frontend/W08_Canonical_History_UI.md#L15-L32` (bảng 9 cột yêu cầu `Decision Reason` theo quyền truy cập, cấm `raw_payload`, `field_value`, `competing_values`, `evidence_snapshot` chưa redact).
- **Acceptance Criteria:** `AC-W08-12`, `AC-W08-13`.
- **Technical dependencies:**
  - **Backend:** Xây dựng route `GET /api/canonical/entities/{canonical_id}/history` bọc đầy đủ Auth + `revoked_at` + `UserAccessScope`, map `decision_reason` từ manifest/decision và **strip hoàn toàn `field_value`**, không map `decision_rationale`.
  - **FE:** Chỉ đọc `decision_reason` trên `/history` (bỏ fallback sang `decision_rationale` trên bảng History v1 để đồng nhất chính sách).

---

## 3. Business Invariants (Các bất biến nghiệp vụ bắt buộc)

1. **Zero Physical Delete & Zero Raw Overwrite:** Không xóa vật lý `SourceRecord`, `SourceRecordVersion`, `CanonicalEntity`, `CanonicalMembership`, `CanonicalField`, `EntityRelationship`, `ReviewDecision`, `ChangedMappingManifest`, hoặc `AuditEvent`. `SourceRecord.raw_payload` và `SourceRecord.status = 'ACTIVE'` bất biến qua mọi thao tác `SPLIT`/`UNLINK`.
2. **Temporal SCD2 Half-Open Continuity (`[valid_from, valid_to)`):** Với mọi `SourceRecord`, tại bất kỳ thời điểm $t$ nào có tối đa **1** `CanonicalMembership` thỏa `status = 'USABLE'` và `valid_from <= t < COALESCE(valid_to, 'infinity')`. Khi cắt chuyển ở `batch_effective_at`, luôn thỏa `old.valid_to == new.valid_from == batch_effective_at > old.valid_from`.
3. **No Empty ACTIVE Canonical Entity & No ID Reuse:** Không có `CanonicalEntity` nào mang `status = 'ACTIVE'` với $0$ `USABLE` memberships sau Correction; Partial Split luôn giữ $n - k \ge 1$ `USABLE` membership (`ACTIVE`) trên thực thể gốc; chỉ thao tác `UNLINK` cuối cùng mới được phép làm thực thể gốc hết thành viên và chuyển thực thể gốc sang `RETIRED`; `canonical_code` và `entity_type` bất biến; `CanonicalEntity` đã `SPLIT` hoặc `RETIRED` không bao giờ được tái kích hoạt thành `ACTIVE` hoặc nhận membership `USABLE` mới.
4. **No Singleton Auto-Activation:** Không tự động tạo hoặc kích hoạt `CanonicalEntity` từ 1 `SourceRecord` nếu chưa có quyết định Maker–Checker độc lập được phê duyệt và kích hoạt tường minh.
5. **Mandatory Maker–Checker & RBAC Separation (W08 API v1):** Mọi thao tác `SPLIT` và `UNLINK` qua API v1 phải có đề xuất từ Maker (`DATA_STEWARD`) và phê duyệt từ Checker độc lập (`APPROVER`, `Checker != Maker`), tài khoản active và không bị thu hồi (`UserSecurityState.revoked_at IS NULL`), có đủ `UserAccessScope` cho toàn bộ thực thể gốc (và đích nếu có). `ADMINISTRATOR` không có quyền tạo, duyệt hoặc kích hoạt Canonical write.
6. **Security Before Replay & Stale Protection:** Kiểm tra xác thực, quyền, `revoked_at` và `UserAccessScope` **trước** khi kiểm tra idempotent replay; bảo vệ stale ở cả `APPROVE` và `ACTIVATE` thông qua `expected_active_membership_id`, `expected_source_record_version_id` và `snapshot_fingerprint`.
7. **Atomic Batch Consistency:** Trong Batch Split nhiều bản ghi, toàn bộ nhóm thành công hoặc toàn bộ rollback qua savepoint/transaction; không tồn tại trạng thái tách dở dang một phần hoặc tự chặn giữa các bản ghi cùng tách sang thực thể mới.
8. **Fail-Closed PII Exposure:** Không API W08 nào trả `field_value`, `raw_payload`, `competing_values`, `evidence_snapshot` thô hoặc `decision_rationale` trong History v1.

---

## 4. State Transitions cho `SPLIT` và `UNLINK`

### 4.1. Luồng trạng thái `CorrectionProposal`
- `PENDING_APPROVAL` $\xrightarrow{\text{Checker APPROVE}}$ `APPROVED` (tạo `ReviewDecision` với `is_active = False`) $\xrightarrow{\text{ACTIVATE thành công}}$ `EXECUTED` (`ReviewDecision.is_active` vẫn giữ nguyên theo trigger append-only `0010` — tham chiếu thực thi qua `ChangedMappingManifest` & trạng thái `EXECUTED`).
- `PENDING_APPROVAL` $\xrightarrow{\text{Checker REJECT}}$ `REJECTED` (terminal; bắt buộc `rejection_reason`; **không** tạo `MUST_NOT_MERGE`).
- `PENDING_APPROVAL` $\xrightarrow{\text{Checker REQUEST\_MORE\_EVIDENCE}}$ `REQUEST_MORE_EVIDENCE` (không tạo `ReviewDecision`, không kích hoạt; yêu cầu tạo proposal mới hoặc bổ sung bằng chứng trước khi đưa lại luồng duyệt).
- `PENDING_APPROVAL` / `APPROVED` $\xrightarrow{\text{Dữ liệu nguồn hoặc membership thay đổi}}$ `STALE` (chặn `APPROVE` và `ACTIVATE` với `HTTP 409`).
- `APPROVED` $\xrightarrow{\text{Lỗi persistence lúc ACTIVATE}}$ rollback toàn bộ DB mutation của bước Activate; đề xuất chuyển `FAILED` (hoặc giữ nguyên trạng thái trước đó tùy thiết kế retry/lỗi nghiệp vụ, không để mutated một phần).

### 4.2. Chuyển đổi dữ liệu DB khi `ACTIVATE` thành công tại `T = batch_effective_at`

| Đối tượng | Trước `ACTIVATE` | Sau **`SPLIT`** (Partial Split $1 \le k < n$, $n \ge 2$ sang thực thể mới) | Sau **`UNLINK`** (gỡ $k$ bản ghi khỏi cụm gốc) |
|---|---|---|---|
| **`SourceRecord` (thuộc `moving_set`)** | `status = 'ACTIVE'` | Giữ nguyên `status = 'ACTIVE'`, giữ nguyên `raw_payload` | Giữ nguyên `status = 'ACTIVE'`, giữ nguyên `raw_payload` |
| **`CanonicalMembership` cũ (của `moving_set`)** | `status = 'USABLE'`, `valid_to = NULL` | Đóng `valid_to = T`, **`status = 'SUPERSEDED'`** (bảo toàn lịch sử) | Đóng `valid_to = T`, **`status = 'RETRACTED'`** *(khớp `chk_membership_status`; DB `reversal_persistence.py#L766` đang có deviation ghi `'SUPERSEDED'`, cần sửa)* |
| **`CanonicalMembership` mới (của `moving_set`)** | Chưa có | Mở $k$ dòng mới trỏ về `CanonicalEntity` mới: `status = 'USABLE'`, `valid_from = T`, `valid_to = NULL`, gắn `pinned_version_id` & `review_decision_id` | **Không tạo** membership mới |
| **`CanonicalMembership` của `staying_peers` ($n - k$)** | `status = 'USABLE'`, `valid_to = NULL` | Giữ nguyên mở (`status = 'USABLE'`, `valid_to = NULL`; bắt buộc $n - k \ge 1$) | Giữ nguyên mở nếu $n - k \ge 1$ (`status = 'USABLE'`, `valid_to = NULL`) |
| **`CanonicalEntity` gốc** | `status = 'ACTIVE'` | **Luôn giữ `ACTIVE`** và giữ nguyên `canonical_code` gốc (vì $1 \le k < n \implies n - k \ge 1$; chọn $k = n$ bị chặn `422`) | Nếu $n - k \ge 1$: giữ `ACTIVE`; Nếu $n - k = 0$: **bắt buộc chuyển `RETIRED`**, `retired_at = T` |
| **`CanonicalEntity` mới** | Chưa tồn tại (`PENDING_ASSIGNMENT`) | Tạo mới lúc `ACTIVATE` với 1 `canonical_code` opaque duy nhất, `status = 'ACTIVE'` | Không tạo |
| **`mapping_status` của `moving_set`** | `ACTIVE_MAPPED` | `ACTIVE_MAPPED` (trỏ sang `CanonicalEntity` mới) | **`HISTORICAL_ONLY`** (không có membership mở, còn lịch sử đóng `RETRACTED`) |
| **`CanonicalField` (provenance từ `moving_set`)** | `is_current = True`, `valid_to = NULL` | `is_current = False`, `valid_to = T` (chờ tính lại Golden Record) | `is_current = False`, `valid_to = T` (chờ tính lại Golden Record) |
| **`PairDecisionConstraint`** | Chưa có | Tạo `MUST_NOT_MERGE` (`is_active = True`) cho mọi cặp `moving_set × staying_peers` | Tạo `MUST_NOT_MERGE` (`is_active = True`) cho mọi cặp `moving_set × staying_peers` |
| **`ExportManifestItem` / `ExportJob`** | Đang hiệu lực | `ExportManifestItem.is_superseded = True`, `ExportJob.status = 'SUPERSEDED'` | `ExportManifestItem.is_superseded = True`, `ExportJob.status = 'SUPERSEDED'` |
| **`ChangedMappingManifest` & `AuditEvent`** | Chưa có | Ghi đủ $k$ (hoặc theo export job) manifest (`change_type='SPLIT'`) + AuditEvent với `T` | Ghi manifest (`change_type='UNLINK'`) + AuditEvent với `T` |

---

## 5. Quy tắc Maker–Checker (W08 API v1)

1. **Phân tách vai trò bắt buộc:**
   - **Maker (`DATA_STEWARD` có quyền đề xuất + `UserAccessScope`):** Tạo `CorrectionProposal` với `decision_rationale` (lý do đề xuất), chọn rõ `change_type in {"SPLIT", "UNLINK"}` và danh sách `SourceRecord` cần tách/gỡ. Backend tự truy vấn và ghim `expected_active_membership_id`, `expected_source_record_version_id`, `before_state`, `after_preview`, `snapshot_fingerprint` từ DB — không tin tưởng các ID trạng thái hiện tại do client tự gửi mà không đối chiếu DB.
   - **Checker (`APPROVER` có quyền phê duyệt + `UserAccessScope`):** Kiểm tra `before_state`, `after_preview`, cờ stale, nhập bắt buộc `decision_reason` (và `rejection_reason` nếu `REJECT`). Bắt buộc **`checker_user_id != maker_user_id`**.
   - **Activator (`APPROVER` hoặc actor có quyền `CANONICAL_SPLIT` / `CANONICAL_MERGE` + `UserAccessScope`):** Gọi endpoint `ACTIVATE` sau khi proposal đã được duyệt; bắt buộc **`activator_user_id != maker_user_id`** (`actor_user_id != decision.proposed_by`).
   - **`ADMINISTRATOR`:** Bị từ chối (`HTTP 403`) đối với mọi thao tác ghi/duyệt/kích hoạt Canonical (`SEC 01`).
2. **Bảo vệ vòng đời quyết định:**
   - `ReviewDecision` tuân thủ trigger append-only (`0010`: cấm `UPDATE`/`DELETE`).
   - Không tái sử dụng `ReviewDecision` cũ từ bước hợp nhất ban đầu để làm bằng chứng kích hoạt `SPLIT`/`UNLINK`.
   - `APPROVE` luôn chỉ tạo quyết định được duyệt (`is_active = False`), **không tự động ghi vào `canonical_memberships`** cho đến khi `ACTIVATE` chạy thành công và vượt qua stale validation lần 2.
   - **Chống race condition & Stale tại 2 cổng:** Bắt buộc kiểm tra `expected_active_membership_id`, `expected_source_record_version_id` và `snapshot_fingerprint` cả ở bước `APPROVE` và trong transaction locked của bước `ACTIVATE`.

---

## 6. Quy tắc `MUST_NOT_MERGE`

1. **Bắt buộc bật (`persist_must_not_merge = true`):** W08 v1 mặc định và cưỡng chế `persist_must_not_merge = true` cho cả `SPLIT` và `UNLINK`; từ chối `HTTP 422` nếu request cố đặt `false`.
2. **Phạm vi sinh cặp cho `SPLIT` & `UNLINK`:**
   - Sinh `PairDecisionConstraint(constraint_type="MUST_NOT_MERGE", is_active=True, review_decision_id=dec_id)` cho tích Đề-các **`moving_set × staying_peers`**.
   - Trong Batch Split (`len(moving_set) >= 2`), **không** sinh `MUST_NOT_MERGE` nội bộ giữa các bản ghi cùng nằm trong `moving_set` để cho phép chúng cùng thuộc `CanonicalEntity` mới.
3. **Ngoại lệ khi `REJECT`:** `REJECT` đề xuất `SPLIT` / `UNLINK` **không** được sinh `MUST_NOT_MERGE`.
4. **Cưỡng chế đa tầng:**
   - **Matching:** Mọi cặp có `PairDecisionConstraint(is_active=True)` bị gắn `same_entity_blocked=True`, `proposed_category="HOLD_CONFLICT"` và không được gộp thành `CandidateCluster`.
   - **Review & Activation:** Mọi đề xuất hợp nhất hoặc kích hoạt vào thực thể có chứa thành viên vi phạm `MUST_NOT_MERGE` đều phải bị chặn (`fail-closed`).

---

## 7. `canonical_code` và `batch_effective_at`

1. **`canonical_code` (`BA-DEC-04` — Option 4B):**
   - Opaque (`CAN-<POOL>-<GENERATED_SUFFIX>`), **0% PII**, bất biến sau khi INSERT (`trg_prevent_canonical_id_mutation`).
   - Proposal & Approve chỉ mang mô tả logic (`target_mode = "CREATE_NEW"`, `target_canonical_code = "PENDING_ASSIGNMENT"`).
   - Chỉ khi `ACTIVATE` thành công trong DB transaction, thực thể mới mới được cấp 1 `canonical_code` thật duy nhất cho toàn batch.
2. **`batch_effective_at` (`BA-DEC-05`):**
   - Client bị cấm gửi `effective_at`; `evidence_snapshot["correction"]["effective_at"] = null`.
   - Backend/DB cấp **1 timestamp UTC duy nhất** lúc `ACTIVATE` (`batch_effective_at > max(valid_from)` của mọi membership/field bị đóng).
   - Mọi membership đóng (`valid_to`), membership mở (`valid_from`), `CanonicalField` đóng (`valid_to`), `CanonicalEntity.retired_at` (khi `UNLINK` làm entity gốc không còn `USABLE` membership và chuyển `RETIRED`), và `AuditEvent` trong cùng batch dùng chung đúng giá trị `batch_effective_at` này.

---

## 8. Golden Record Invalidation (`BA-OPEN-01`)

1. Tại lúc `ACTIVATE` của `SPLIT`/`UNLINK`, mọi `CanonicalField` có `is_current = True` trên `CanonicalEntity` gốc mà bảng `CanonicalFieldProvenance` có liên kết tới ít nhất một `source_record_id` thuộc `moving_set` bắt buộc chuyển thành `is_current = False` và `valid_to = batch_effective_at` (trừ khi `batch_effective_at <= cfield.valid_from` thì bảo vệ theo boundary constraint).
2. Toàn bộ các `CanonicalField` cũ và `CanonicalFieldProvenance` được **giữ lại 100%** để truy vết lịch sử thời điểm (SCD2).
3. **Không tự động tính lại `CanonicalField` mới** cho `CanonicalEntity` gốc hoặc `CanonicalEntity` mới trong W08 v1. Hệ thống đánh dấu trạng thái cần tính lại Golden Record (`golden_record_recalculation_required = true`) trong response `ACTIVATE` và chi tiết thực thể khi có field bị vô hiệu hóa.

---

## 9. History Visibility và PII Protection (`BA-OPEN-02`)

1. **Endpoint áp dụng:** `GET /api/canonical/entities/{canonical_id}/history`.
2. **Kiểm soát truy cập 3 bước trước khi trả dữ liệu (Fail-Closed):**
   - **Bước 1 — Auth:** Bắt buộc Bearer JWT hợp lệ; gọi `verify_active_db_user` xác nhận `User.is_active == True` và `User.status == 'ACTIVE'` (thiếu/sai -> `HTTP 401`).
   - **Bước 2 — Revocation:** Xác nhận `UserSecurityState.revoked_at IS NULL` ngay trong DB (đã bị thu hồi -> `HTTP 401`).
   - **Bước 3 — Scope:** Kiểm tra `UserAccessScope` của user trong DB bao phủ toàn bộ `access_label` của mọi `SourceRecord` hiện hành, lịch sử membership, và `CanonicalFieldProvenance` gắn với `canonical_id` (thiếu bất kỳ scope nào hoặc thiếu quyền đọc -> `HTTP 403`).
3. **Chính sách trường dữ liệu trả về (`metadata_only = true`):**
   - **Cho phép trả:** Metadata bảng 9 cột (`canonical_code`, `source_system`, `source_key`, `version_number`, `valid_from`, `valid_to`, `decision_time`, **`decision_reason`**, `membership_status`, `approval_reference`), cộng metadata cấu trúc trường (`field_name`, `precedence_rule`, `is_current`, `valid_from`, `valid_to`), `entity_relationships` (metadata ID/status/dates), `changed_mapping_manifests` (`change_type`, `reason`, IDs), `audit_events` (`event_type`, `action`, `actor_username`, `created_at`, `event_hash` — không trả raw `details_payload` chứa PII), `redirect_info`, và `consistency_warnings`.
   - **BẮT BUỘC ẨN / REDACT VĨNH VIỄN trong v1:**
     - `decision_rationale` (không trả trong History v1 cho tới khi có chính sách kiểm duyệt riêng).
     - `field_value` (bắt buộc redact từ output của `query_entity_history`).
     - `raw_payload`, `record_payload`, `competing_values`, `evidence_snapshot` thô.

---

## 10. Danh sách Technical Dependencies liên nhóm (Chưa triển khai / Chưa được `APPROVED`)

> **Lưu ý quan trọng:** Bảng dưới đây ghi nhận các phụ thuộc kỹ thuật thực tế cần triển khai hoặc đồng bộ trong mã nguồn. Tài liệu BA này **không** tự đánh dấu bất kỳ team nào là `APPROVED` và **không** mở Gate 1.

| Nhóm | Hạng mục Technical Dependency | Trạng thái hiện tại (`[FACT]`) | Yêu cầu kỹ thuật cần hoàn tất |
|---|---|---|---|
| **DB Team** | `apply_temporal_correction_batch` (`TECH-01`) | `reversal_persistence.py` mới chỉ có `apply_temporal_correction` cho 1 `SourceRecord`. Nếu chạy lặp sẽ ghi nhầm `MUST_NOT_MERGE` giữa các bản ghi cùng tách và fail ở `#L364-440`. | Cung cấp hàm batch nhận danh sách items trong 1 transaction: hỗ trợ `target_mode = "CREATE_NEW"` sinh 1 `CanonicalEntity` (`BA-DEC-04`), áp chung 1 `batch_effective_at` (`BA-DEC-05`), tính `staying_peers` ngoài `moving_set` cho `MUST_NOT_MERGE` (`BA-DEC-06`), hỗ trợ `replay` toàn batch. |
| **DB Team** | Trạng thái membership cho `UNLINK` (`BA-DEC-03` — Technical Deviation) | Schema `0006#L53` & `canonical.py#L47` có sẵn `'RETRACTED'` nhưng `reversal_persistence.py#L762-L767` đang ghi `'SUPERSEDED'` cho cả `UNLINK`. | Bắt buộc sửa `reversal_persistence.py#L762-L767` và `apply_temporal_correction_batch` để **`UNLINK` luôn ghi `status = 'RETRACTED'`** (trong khi `SPLIT` vẫn ghi `'SUPERSEDED'`), đảm bảo tách biệt hai nghiệp vụ. |
| **DB + Review** | Model & Migration liên kết Batch Correction (`TECH-02`, `0017`) | `ReviewTask` có `chk_task_target_exclusivity` (`pair XOR cluster`, `review.py#L51-54`); `ReviewDecision` có trigger append-only `0010` và `ProposalDecisionType` chưa có `SPLIT`/`UNLINK`. | Thiết kế & migrate `correction_proposals` + `correction_proposal_items` + cơ chế `ReviewDecision` cho Batch Correction không phá `0010`, không ép 1 `CandidatePair` duy nhất, không dùng composite FK vào cột thiếu `UNIQUE` ở `canonical_memberships`/`source_record_versions`. |
| **Review Team** | Nhánh `REJECT` & `REQUEST_MORE_EVIDENCE` cho Correction (`BA-DEC-02`) | `approval_service.py#L553-582` ghi `MUST_NOT_MERGE` khi `REJECT`. | Tách luồng Correction adjudication hoặc không để nhánh `REJECT` W08 ghi `PairDecisionConstraint`. |
| **Backend Team** | Security SEC-01/02/03 & Validation v1 (`TECH-04`, `TECH-05`) | `verify_active_db_user` chưa check `revoked_at`; `registry_service.py#L58` còn `internal_sales` fallback; `CanonicalActivationApiService` còn cho `ADMINISTRATOR`. | Bọc `revoked_at IS NULL`, `UserAccessScope` thật, cấm `ADMINISTRATOR` ở W08; check `SourceRecord.status == 'ACTIVE'`; ép `persist_must_not_merge=True`; reject `HOLD`/`SUPERSEDE` (`422`); redact `field_value` & bỏ `decision_rationale` trên `/history`; khóa legacy `split_cluster`/`unlink_pair` bypass. |
| **Matching Team** | Tương thích W08 & giữ an toàn kích hoạt (`TECH-07`) | Nhánh `111945e` đã đọc `PairDecisionConstraint` (`HOLD_CONFLICT`) và chặn `SPLIT` cluster, nhưng nới `"Unverifiable evidence "` ở `proposal_service`/`approval_service` và chưa đọc `HELD` membership. | Merge an toàn vào `main` và bảo đảm không nới lỏng điều kiện stale/activation; ghi nhận `HELD` check là bắt buộc nếu sau này mở API `HOLD`. |
| **FE Team (`KAN-86`)** | Đồng bộ endpoints & payload W08 (`TECH-06`) | `frontend/index.html#L5965, L6642-6663` đang gọi W06 (`/proposals/pending`, `/tasks/{id}/adjudicate`), chưa gọi `/corrections/...` hay `/activate`, chưa gửi `expected_active_membership_id`, và nhóm nhãn `HOLD`/`SUPERSEDE` dưới `CORRECTION`. | Chuyển sang API W08 mới khi Backend mở OpenAPI, truyền `expected_active_membership_id`, gửi `decision_reason`, chỉ mở tạo/duyệt `SPLIT`/`UNLINK` ở v1, ẩn `decision_rationale` trên History v1. |

---

## 11. Acceptance Criteria (Given / When / Then — Dùng trực tiếp cho viết Test)

### `AC-W08-01` — Partial Split nhiều bản ghi & chặn chọn hết $k = n$ (`BA-DEC-01`)
- **Given:** Một `CanonicalEntity` `E1` (`ACTIVE`) có 3 `USABLE` memberships `[A, B, C]` cùng thuộc `SourceRecord.status = 'ACTIVE'`.
- **When:**
  1. Maker tạo Proposal `SPLIT` chọn toàn bộ `{A, B, C}` (`k = n`).
  2. Maker tạo Proposal `SPLIT` tách `{B, C}` (`1 <= k < n`) khỏi `E1`, Approver độc lập `APPROVE` với `decision_reason`, và thực hiện `ACTIVATE` hợp lệ.
- **Then:**
  1. Trường hợp `k = n` bị từ chối `HTTP 422` (entity rỗng không phải kết quả hợp lệ của Partial Split v1).
  2. `E1` giữ nguyên trạng thái `ACTIVE` và `canonical_code` gốc với `A` vẫn `USABLE` (`valid_to = NULL`).
  3. Hệ thống tạo mới đúng **1** `CanonicalEntity` `E2` (`ACTIVE`) với 1 `canonical_code` opaque mới, gắn 2 `USABLE` memberships cho `B` và `C` (`valid_from = batch_effective_at`, `valid_to = NULL`).
  4. Memberships cũ của `B` và `C` tại `E1` không bị xóa, được đóng `valid_to = batch_effective_at`, **`status = 'SUPERSEDED'`**.
  5. Tạo `MUST_NOT_MERGE` cho `(A, B)` và `(A, C)`, **không** tạo `MUST_NOT_MERGE` cho `(B, C)`.

### `AC-W08-02` — Giữ `ACTIVE` khi còn 1 thành viên, `UNLINK` cuối cùng chuyển `RETIRED` & Chặn Singleton tự động (`BA-DEC-01`, `BA-DEC-03`)
- **Given:** Một `CanonicalEntity` `E1` (`ACTIVE`) có 2 `USABLE` memberships `[A, B]`.
- **When:**
  1. Thực hiện Partial Split tách `B` (`k = 1`, `n = 2`) khỏi `E1`; kiểm tra `E1` (còn đúng 1 thành viên `A`).
  2. Tiếp tục thực hiện `UNLINK` thành viên cuối cùng `A` khỏi `E1` khiến `E1` không còn `USABLE` membership nào.
  3. Gọi `POST /api/canonical/activate-singletons`.
- **Then:**
  1. Sau bước 1: `E1` còn đúng 1 `USABLE` membership (`A`), vẫn giữ **`status = 'ACTIVE'`** và giữ nguyên **`canonical_code`** gốc; `E2` (`ACTIVE`) chỉ được tạo do quyết định `SPLIT` Maker–Checker đã duyệt, không tự động kích hoạt singleton.
  2. Sau bước 2 (`UNLINK` phần tử cuối cùng): `E1` không còn `USABLE` membership nào -> **bắt buộc chuyển sang `RETIRED`** với `retired_at = batch_effective_at` và không thể tái kích hoạt; không bao giờ tồn tại `CanonicalEntity` `ACTIVE` với `0` `USABLE` memberships.
  3. `POST /api/canonical/activate-singletons` trả `HTTP 403` (fail-closed).

### `AC-W08-03` — `REJECT` không tạo `MUST_NOT_MERGE` (`BA-DEC-02`)
- **Given:** Một `CorrectionProposal` (`SPLIT` hoặc `UNLINK`) cho `[A, B]` đang ở `PENDING_APPROVAL`.
- **When:** Approver độc lập gọi adjudicate với `action = "REJECT"` và `rejection_reason` hợp lệ.
- **Then:**
  - Proposal chuyển sang `REJECTED`.
  - Không thay đổi `CanonicalEntity` hay `CanonicalMembership` nào.
  - Bảng `pair_decision_constraints` **không** phát sinh dòng `MUST_NOT_MERGE` mới cho các cặp liên quan.

### `AC-W08-04` — `UNLINK` bảo toàn `SourceRecord`, đóng `RETRACTED` & chuyển `mapping_status` (`BA-DEC-03`)
- **Given:** `SourceRecord` `B` (`status = 'ACTIVE'`) đang liên kết `USABLE` vào `CanonicalEntity` `E1` (`[A, B]`).
- **When:** Hoàn tất Maker–Checker & `ACTIVATE` lệnh `UNLINK` đối với `B`.
- **Then:**
  - `SourceRecord` `B` giữ nguyên `status = 'ACTIVE'` và `raw_payload` không thay đổi.
  - `CanonicalMembership` của `B` tại `E1` không bị xóa, có `valid_to = batch_effective_at`, và **`status = 'RETRACTED'`** (không ghi `'SUPERSEDED'` và không còn thuộc `USABLE`).
  - Không tạo `CanonicalEntity` singleton mới cho `B`.
  - Gọi `GET /api/canonical/mappings` cho `B` trả về **`mapping_status = "HISTORICAL_ONLY"`**.

### `AC-W08-05` — Từ chối `HOLD` / `SUPERSEDE` trên API v1 (`BA-DEC-03`)
- **Given:** User có role `DATA_STEWARD` hoặc `APPROVER` hợp lệ.
- **When:** Gửi request tạo hoặc duyệt proposal với `change_type` (hoặc `action`) là `"HOLD"` hoặc `"SUPERSEDE"` qua API W08 v1.
- **Then:** Backend từ chối ngay với `HTTP 422` (không ghi DB, không bypass sang `TemporalReversalPersistence`).

### `AC-W08-06` — Chặn thao tác trên `SourceRecord` không phải `ACTIVE` (`BA-DEC-03`)
- **Given:** Một `SourceRecord` có `status != 'ACTIVE'` (ví dụ `INACTIVE` hoặc `DELETED` nếu có) hoặc không còn `USABLE` membership đang mở.
- **When:** Maker tạo Proposal `SPLIT` / `UNLINK` hoặc cố `ACTIVATE` trên bản ghi đó.
- **Then:** Backend từ chối (`HTTP 422` hoặc `HTTP 409`) và giữ nguyên DB.

### `AC-W08-07` — Sinh `canonical_code` tại `ACTIVATE`, không PII (`BA-DEC-04`)
- **Given:** Proposal `SPLIT` sang thực thể mới.
- **When:**
  1. Maker tạo Proposal và Approver `APPROVE`.
  2. Thực hiện `ACTIVATE`.
- **Then:**
  1. Ở bước Proposal và `APPROVE`, chưa có `CanonicalEntity` mới nào được INSERT vào DB; response Preview trả `target_canonical_code = "PENDING_ASSIGNMENT"` (hoặc `null`) và `is_active = false`.
  2. Chỉ tại `ACTIVATE`, DB mới INSERT 1 `CanonicalEntity` mới với `canonical_code` opaque không chứa PII (không có tên/MST/email/SĐT); mã này bất biến trước mọi lệnh UPDATE sau đó.

### `AC-W08-08` — Một mốc `batch_effective_at` UTC chung từ Server (`BA-DEC-05`)
- **Given:** Proposal `SPLIT` gồm nhiều records `{B, C}` có `valid_from` khác nhau.
- **When:**
  1. Client cố gửi trường `effective_at` trong payload tạo Proposal hoặc `ACTIVATE`.
  2. Gửi payload hợp lệ (không có `effective_at`) và thực hiện `ACTIVATE`.
- **Then:**
  1. Nếu client tự truyền `effective_at`, Backend từ chối `HTTP 422`.
  2. Trong `evidence_snapshot["correction"]` trước `ACTIVATE`, `effective_at` là `null`.
  3. Sau `ACTIVATE`, mọi membership đóng (`valid_to`), membership mở (`valid_from`), `CanonicalField` đóng (`valid_to`), và `AuditEvent` của `{B, C}` dùng chung **đúng 1 timestamp UTC duy nhất** (`old.valid_to == new.valid_from == batch_effective_at > max(old.valid_from)`).

### `AC-W08-09` — Bắt buộc `persist_must_not_merge = true` (`BA-DEC-06`)
- **Given:** Proposal `SPLIT` hoặc `UNLINK`.
- **When:** Client gửi `persist_must_not_merge = false` hoặc bỏ trống khi tạo Proposal / `ACTIVATE`.
- **Then:**
  - Nếu truyền `false`: Backend từ chối `HTTP 422`.
  - Khi thực thi thành công: luôn tạo `PairDecisionConstraint(constraint_type="MUST_NOT_MERGE", is_active=True)` cho các cặp `moving_set × staying_peers`.

### `AC-W08-10` — Matching giữ `HOLD_CONFLICT` sau `SPLIT` / `UNLINK` (`BA-DEC-06`)
- **Given:** Hai bản ghi `A` và `B` vừa bị tách/gỡ liên kết bằng `SPLIT` hoặc `UNLINK` và đã lưu `MUST_NOT_MERGE(A, B)`.
- **When:** Chạy đợt matching (FULL hoặc INCREMENTAL) tiếp theo trên `{A, B}` dù có điểm tương đồng cao.
- **Then:** Cặp `(A, B)` bị đánh dấu `same_entity_blocked = True`, `proposed_category = "HOLD_CONFLICT"`, và `ClusterService` không được gộp `{A, B}` vào `CandidateCluster`.

### `AC-W08-11` — Golden Record chỉ invalidate, không auto-recompute (`BA-OPEN-01`)
- **Given:** `CanonicalEntity` `E1` có `CanonicalField` `legal_name` (`is_current = True`) có `CanonicalFieldProvenance` trỏ tới `SourceRecord` `B`.
- **When:** Thực hiện `ACTIVATE` lệnh `SPLIT` hoặc `UNLINK` tách `B` khỏi `E1`.
- **Then:**
  - `CanonicalField` `legal_name` trên `E1` chuyển `is_current = False`, `valid_to = batch_effective_at` (không bị xóa).
  - Không tự động INSERT dòng `CanonicalField` mới cho `E1` hay `E2` trong transaction này.
  - Response trả `golden_record_recalculation_required = true` và liệt kê `invalidated_canonical_field_ids`.

### `AC-W08-12` — History API trả `decision_reason`, ẩn `decision_rationale` và redact PII (`BA-OPEN-02`)
- **Given:** Thực thể `E1` đã trải qua `SPLIT`/`UNLINK` có `CanonicalField.field_value = "Secret Corp"`, `SourceRecordVersion.raw_payload`, `CanonicalField.competing_values`, `evidence_snapshot`, `decision_reason` và `decision_rationale`.
- **When:** User có đủ quyền và `UserAccessScope` gọi `GET /api/canonical/entities/{id}/history`.
- **Then:**
  - Response `HTTP 200`, `metadata_only = true`, trả trường `decision_reason` ở các dòng lịch sử.
  - Response **không chứa** bất kỳ key/giá trị nào của `decision_rationale`, `field_value`, `raw_payload`, `record_payload`, `competing_values`, hoặc `evidence_snapshot` thô.

### `AC-W08-13` — History API & Correction Write kiểm tra Auth, `revoked_at`, `UserAccessScope` & Stale (`BA-OPEN-02`, SEC-01/02/03)
- **Given:** Lịch sử thực thể `E1` (chứa bản ghi có `access_label = "vip_enterprise"`) hoặc `CorrectionProposal` đang `APPROVED`.
- **When:**
  1. Gọi `/history` không có token, token sai, hoặc user có `UserSecurityState.revoked_at IS NOT NULL`.
  2. Gọi `/history` hoặc `ACTIVATE` với user active nhưng thiếu `UserAccessScope` cho `"vip_enterprise"`, hoặc user có role `ADMINISTRATOR` gọi `ACTIVATE` / `APPROVE` / `CREATE`.
  3. Giữa lúc `APPROVE` và `ACTIVATE`, `SourceRecord` nâng version mới hoặc `CanonicalMembership` bị đổi bởi giao dịch khác, sau đó Approver gọi `ACTIVATE`.
  4. User hợp lệ gọi `ACTIVATE` lặp lại lần 2 với cùng tham số y hệt; hoặc gọi lại với tham số/target khác; hoặc user bị thu hồi quyền gọi lại lần 2.
- **Then:**
  1. Trả `HTTP 401`.
  2. Trả `HTTP 403` (fail-closed).
  3. `ACTIVATE` bị từ chối `HTTP 409` (stale guard), rollback nguyên vẹn 100%, không sửa DB.
  4. Replay hợp lệ của user còn đủ quyền & scope trả `idempotent_replay = true` không tạo bản ghi trùng; replay đổi tham số trả `HTTP 409` (`REPLAY_MISMATCH`); replay khi user đã bị thu hồi quyền bị chặn `HTTP 401`/`403` **trước** khi kiểm tra replay.
