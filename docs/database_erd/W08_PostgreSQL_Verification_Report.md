# W08 PostgreSQL Runtime Verification Report (0015 & 0016)

**Target Engine:** PostgreSQL 15 (`postgres:15-alpine`, ephemeral CI container trong job `postgres-w06-governance`)<br>
**Verification Suite:** `.github/verification/test_postgresql_w06.py` & `.github/verification/verify_postgresql_w06.py`

## 1. Bằng chứng kiểm chứng Migration 0015 trên PostgreSQL 15 (PR #28 / `main`)
- Job CI **`W05 Integration & Test CI / postgres-w06-governance`** trên PR #28 (`66cb290`) đã chạy PASS trên `postgres:15-alpine`:
  - `PG28-01`..`PG28-05` (`test_pg28_upgrade_and_guard`, `test_pg28_duplicate_preflight`, `test_pg28_scope_defaults_and_history`, `test_pg28_registry_activation`, `test_pg28_non_admin_roundtrip`): kiểm chứng `0014 -> 0015 -> 0014 -> 0015`, bảo toàn `trg_source_record_versions_immutable_raw`, `excl_canonical_membership_no_overlap` (`btree_gist`), và dữ liệu `retention_policies`.
  - Xác nhận role `ADMINISTRATOR` không còn quyền ghi dữ liệu nghiệp vụ và bị từ chối `HTTP 403` khi cố kích hoạt Canonical Entity.
  - Các bài test `test_pg28_*` đã được pin tường minh tại revision `"0015"` để không bị ảnh hưởng khi HEAD tiến lên `"0016"`.

## 2. Bổ sung kiểm chứng Migration 0016 trên PostgreSQL 15 (`PG-W08-01` & `PG-W08-02`)
Đã bổ sung và đăng ký vào `PLAN` trong `.github/verification/verify_postgresql_w06.py` hai bài test PostgreSQL 15 chuyên biệt:
1. **`PG-W08-01` (`test_w08_postgresql_0016_reversal_and_lifecycle_triggers`):**
   - Kiểm chứng upgrade `0016` và clean roundtrip `0016 -> 0015 -> 0016` trên PostgreSQL 15.
   - Kiểm chứng 7 trigger PL/pgSQL:
     - `trg_prevent_canonical_redirect_cycle` (kèm `pg_advisory_xact_lock(7080016)` chống race cycle ở `READ COMMITTED`) → chặn vòng lặp `CANONICAL_REDIRECT_CYCLE`.
     - `trg_prevent_canonical_id_reactivation` → chặn `RETIRED -> ACTIVE` (`CANONICAL_ID_NON_REUSE`).
     - `trg_prevent_canonical_id_mutation` → chặn sửa `canonical_code` (`CANONICAL_ID_IMMUTABLE`).
     - `trg_prevent_canonical_entity_delete` → chặn xóa vật lý `canonical_entities` (`CANONICAL_ID_NON_REUSE`).
     - `trg_prevent_usable_membership_on_inactive_canonical` → chặn gắn `USABLE` membership vào thực thể `RETIRED` (`CANONICAL_ID_NON_REUSE`).
     - `trg_prevent_relationship_physical_delete` → chặn xóa vật lý `entity_relationships` (`TEMPORAL_HISTORY_PROTECTED`).
     - `trg_prevent_incomplete_run_complete` → chặn `COMPLETED` trên `matching_runs` khi `run_sources.is_complete = FALSE` (`INCOMPLETE_RUN_VIOLATION`).
2. **`PG-W08-02` (`test_w08_postgresql_0016_temporal_reversal_and_downgrade_guard`):**
   - Thực thi `TemporalReversalPersistence.apply_temporal_correction` (`SPLIT` với `pg_advisory_xact_lock` + `SELECT ... FOR UPDATE`, vô hiệu hóa `CanonicalField` theo provenance, chuyển thực thể rỗng sang `SPLIT`, chặn xóa vật lý `canonical_memberships`).
   - Kiểm chứng `_preflight_downgrade` từ chối `downgrade 0015` khi `changed_mapping_manifests` đang có dữ liệu lịch sử (bảo toàn 100% dữ liệu).

## 3. Kiểm tra Part 1C trong postgres-w06-governance

| Case | Điều kiện |
|---|---|
| PG-W08-03 | Từ chối quyết định sai bản ghi, phiên bản, hành động hoặc đích |
| PG-W08-04 | Thử lại cùng lệnh và từ chối đổi đích |
| PG-W08-05 | Chặn RETIRED khi còn membership mở |
| PG-W08-06 | Duyệt chuỗi 35 nút và từ chối vòng ở service, INSERT và UPDATE |
| PG-W08-07 | Từ chối nâng cấp từ 0015 nếu có vòng dài |
| PG-W08-08 | Giao dịch gắn membership và giao dịch đổi trạng thái cùng thực thể |

PLAN gồm 72 lựa chọn và 93 case ID. `--check-plan` chỉ xác nhận thu thập. Cần đối chiếu kết quả runtime trên GitHub Actions theo SHA sau khi gửi bản sửa. Kết quả CI của 6b37f72 chỉ áp dụng cho phiên bản trước Part 1C.


## 4. PR #33 Part 1C.4 verification at revision 0017

PostgreSQL runtime for PR #33 is **PENDING CI**. The earlier PostgreSQL runs in this report apply to their recorded revisions. The local machine had no isolated PostgreSQL instance.

The fresh-database test now verifies a single Alembic head at `0017`, its parent `0016`, and the existing migration chain and integrity constraints. The active W07 and PG28 registry API fixtures use `0017`. PG28 still uses the actual seeded grants and checks that Administrator lacks `CANONICAL_MERGE` and receives HTTP 403. Historical 0013?0016 migration tests keep their pinned revisions. PG27-06 records the audit callback after two memberships have been flushed and checks that the entire transaction rolls back.

The 93 baseline selections and 108 existing case IDs retain identical mappings. The expanded inventory has 110 selections and 126 case IDs. `--check-plan` exited 0 and verified collection.

| Added case IDs | Assertions |
|---|---|
| `PG33-01-MIGRATION` | Preserve populated 0016 history and triggers through upgrade, clean downgrade, and re-upgrade. Reject invalid decision binding, physical deletion, and downgrade with correction data. |
| `PG33-03-ADJUDICATION-FIRST`, `PG33-03-ACTIVATION-FIRST` | Separate sessions contend for the same approved proposal in both orders. Observe SQLSTATE `55P03`, HTTP 409, no writes by the losing request, and the expected outcome after the lock is released. |
| `PG33-03-DEADLOCK-ROLLBACK` | Inject PostgreSQL SQLSTATE `40P01` after correction rows and audit are flushed. Verify whole-operation rollback and a successful retry. |
| `PG33-04-BINDING-{TASK,PROPOSAL,ENTITY,ACTION,MEMBERSHIP,VERSION}`, `PG33-05-STALE-MEMBERS` | Reject direct persistence when approval binding differs or when a staying member is replaced at the same count. Compare all correction-related rows before and after denial. |
| `PG33-06-{SPLIT,UNLINK}-AUTH`, `PG33-06-SPLIT-FIRST`, `PG33-06-ACTIVATION-FIRST` | Check revocation, inactive users, DB grants, and scope. Confirm valid candidate-only Split and hold enforcement. Race legacy Split with W07 activation in both orders. |
| `PG33-07-{SPLIT,UNLINK}-MATCHING` | Match the PR32 dataset in full and incrementally. Check cross-group Holds, same-destination matching, unrelated third-record matching, temporal lookup, and review task eligibility. |
| `PG33-09-MANIFEST-REPLAY` | Verify initial and replay manifest IDs in `(created_at, id)` order and check that replay adds no audit, membership, or manifest writes. |

The existing W07 concurrency cases now observe PostgreSQL row locks before sending the second request. Same-decision activation must block and return `ACTIVATED` and `REUSED`. The overlapping-record case must receive `55P03` on the contested source row, then succeed after the first request completes.

### PR #33 findings and approved policy

PM approved `PM-33-01` through `PM-33-24` for Part 1C. The implemented behavior below follows the [final W08 BA rules](../backend/W08_BA_FINAL_BUSINESS_RULES.md).

| Finding | Resolution |
|---|---|
| BE33-01 | Update the PostgreSQL verification baseline, preserve historical schema coverage, and require proof that PG27-06 reached the injected error. |
| BE33-02 | Dispatch W07 to blocking decision serialization and retain PR31 pair-advisory-before-task ordering. |
| BE33-03 | W08 adjudication and activation lock the proposal before the task. Retryable PostgreSQL lock errors return HTTP 409 after rollback. |
| BE33-04 | The write boundary validates the approved task, proposal, decision, entity, action, and exact membership and source-version pins. Persistence and the transition to `EXECUTED` are atomic. |
| BE33-05 | The immutable fingerprint includes the full usable membership identity set. A same-count replacement fails stale-state validation under write locks. |
| BE33-06 | Legacy candidate-only Split checks revocation, active user, DB grants, and scope for all affected records. Direct Unlink and Split of canonically mapped records require an approved workflow. Independent W06 DISTINCT approval remains valid. |
| BE33-07 | Verified members moved together by the same approved SPLIT avoid inferred separation Holds. Explicit, cross-group, legacy, and unverifiable-lineage protections remain in force. |
| BE33-08 | **Frontend Integration Pending.** Live UI adapters and endpoint wiring require end-to-end verification. |
| BE33-09 | Activation replay returns the same manifest IDs and order, with one set of correction writes. |
| BE33-10 | The correction task FK stays available in Core metadata while the ORM mapping can read historical schemas on SQLAlchemy 2.0.35. |

### Current W08 API behavior

Use `POST /api/review/corrections` for Maker submission, `GET /api/review/corrections/pending` for the Checker queue, and `POST /api/review/corrections/{proposal_id}/adjudicate` for adjudication. An independent Checker activates an approved decision through `POST /api/canonical/decisions/{decision_id}/activate`. W08 checks DB revocation and full-entity scope before replay. A rejected proposal leaves memberships and pair constraints intact.

Partial SPLIT closes moved memberships as `SUPERSEDED`, opens their new memberships at the same effective time, and keeps the source entity active. UNLINK closes memberships as `RETRACTED` and retires the source if its last usable membership is removed. Unlinked records remain available as `HISTORICAL_ONLY` until remapped. Full lookup and the scoped, metadata-only `GET /api/canonical/entities/{canonical_id}/history` endpoint retain the historical intervals. The default usable-only lookup excludes retracted intervals. The separate 0016 legacy SPLIT test still asserts its historical lifecycle and deletion protections.


### Local test evidence

| Run | Result | Exit code |
|---|---|---|
| Focused W07/W08 activation, batch persistence, and lock/fault probes on SQLite | 41 passed | 0 |
| Focused SQLite migration, legacy authorization, temporal history, PR32 data, and matching checks | 44 passed | 0 |
| Portable harness assertions run with a disposable SQLite adapter | 6 passed | 0 |
| PostgreSQL inventory collection | 110 selections and 126 case IDs | 0 |

Local tests used SQLAlchemy 2.0.35 and disposable SQLite databases. The six adapter probes covered PG27-06, the PG28 seeded-role API case, populated migration with downgrade protection, 0016 temporal history, and both legacy route authorization cases. PostgreSQL row locks, SQLSTATE handling by the PostgreSQL driver, PostgreSQL migration DDL, and matching queries on PostgreSQL remain **PENDING CI**.
