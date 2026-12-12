# W07 ENTITY REGISTRY ERD & SCHEMA MAPPING
## SongNhat CRM Duplicate Detection & Entity Resolution System

**Milestone:** `[W07][DB]` Canonical Entity Registry & Temporal Entity Link
**Phiên bản Schema chính thức:** Alembic Revision **`0014 (head)`**
**Ngày cập nhật:** 10/12/2026

---

## 1. Kiến trúc Canonical Entity Registry (Domain 5)

Toàn bộ Canonical Entity Registry sử dụng cấu trúc **5 bảng nghiệp vụ cốt lõi** (nằm trong kiến trúc chuẩn 33 bảng nghiệp vụ + 3 bảng `legacy_*` + `alembic_version` = 37 bảng), bảo đảm:
- **Canonical ID bất biến & ổn định:** Sử dụng khóa chính `UUID` (`canonical_entities.id`) và mã định danh đục (`canonical_code` dạng `CAN-ACC-XXXXXXXX` / `CAN-CON-XXXXXXXX`), **không phụ thuộc vào bất kỳ thuộc tính có thể thay đổi nào** (`legal_name`, `phone`, `email`, `address`).
- **Tách pool tuyệt đối (`ACCOUNT` vs `CONTACT`):** Khóa ngoại ghép (`Composite FK`) trên `(id, entity_type)` giữa `canonical_entities`, `source_records`, và `canonical_memberships`.
- **Single-Active Entity Link ở tầng DB (`0014`):** Partial Unique Index `uq_active_canonical_membership` trên `canonical_memberships(source_record_id)` với điều kiện `WHERE status = 'USABLE' AND valid_to IS NULL` bảo đảm mỗi `source_record` tại một thời điểm chỉ có tối đa 1 liên kết Canonical hiệu lực.
- **Temporal membership integrity (`0014`):** `USABLE` intervals for a source record may not overlap; adjacent half-open intervals are allowed. PostgreSQL uses `excl_canonical_membership_no_overlap`; SQLite uses insert/update triggers.
- **Lịch sử thời gian (SCD Type 2) & Truy vết quyết định:** Mọi liên kết lưu đầy đủ `source_record_id`, `source_record_version_id`, `review_decision_id`, `valid_from`, `valid_to`, `status` (`USABLE` | `HELD` | `SUPERSEDED` | `RETRACTED`).

---

## 2. Sơ đồ ERD – Canonical Entity Registry & Lineage

```mermaid
erDiagram
    source_records {
        uuid id PK
        uuid source_system_id FK
        varchar source_key
        varchar entity_type "ACCOUNT | CONTACT"
        varchar entity_subtype
        varchar entity_level
        jsonb record_payload "IMMUTABLE (Trigger)"
        varchar status
    }

    source_record_versions {
        uuid id PK
        uuid source_record_id FK
        integer version_number
        uuid import_batch_id FK
        jsonb raw_payload "IMMUTABLE (Trigger 0013)"
        varchar checksum
        boolean is_current
        timestamp effective_from
        timestamp effective_to
    }

    review_decisions {
        uuid id PK
        uuid review_task_id FK
        varchar decision_type "DUPLICATE | MERGE | DISTINCT | RELATED"
        uuid proposed_by FK
        uuid approved_by FK "proposed_by <> approved_by"
        varchar status "APPROVED | REJECTED | DEFERRED"
        jsonb evidence_snapshot
        timestamp proposed_at
        timestamp approved_at
    }

    pair_decision_constraints {
        uuid id PK
        uuid source_record_a_id FK
        uuid source_record_b_id FK
        varchar constraint_type "MUST_NOT_MERGE"
        uuid review_decision_id FK
        boolean is_active
    }

    canonical_entities {
        uuid id PK "Stable opaque UUID"
        varchar canonical_code UK "CAN-ACC-... | CAN-CON-..."
        varchar entity_type "ACCOUNT | CONTACT"
        varchar status "ACTIVE | MERGED | SPLIT | ARCHIVED | RETIRED"
        uuid redirect_to_canonical_id FK "chk_canonical_no_self_redirect (0014)"
        timestamp retired_at
        text retirement_reason
        uuid created_by FK
        timestamp created_at
        timestamp updated_at
    }

    canonical_memberships {
        uuid id PK
        uuid canonical_entity_id FK "Composite FK (id, entity_type)"
        uuid source_record_id FK "Composite FK + uq_active_canonical_membership (0014)"
        uuid source_record_version_id FK "Pinned version at activation"
        varchar entity_type "ACCOUNT | CONTACT"
        timestamp valid_from
        timestamp valid_to "valid_to IS NULL OR valid_to > valid_from"
        varchar status "USABLE | HELD | SUPERSEDED | RETRACTED"
        uuid review_decision_id FK "Decision that authorized link"
        timestamp created_at
    }

    canonical_fields {
        uuid id PK
        uuid canonical_entity_id FK
        varchar field_name
        text field_value
        varchar precedence_rule
        uuid review_decision_id FK
        jsonb competing_values
        timestamp valid_from
        timestamp valid_to
        boolean is_current
    }

    canonical_field_provenance {
        uuid id PK
        uuid canonical_field_id FK
        uuid source_record_id FK
        uuid source_record_version_id FK
        varchar source_field_name
        varchar provenance_type
    }

    entity_relationships {
        uuid id PK
        uuid from_canonical_id FK
        uuid to_canonical_id FK
        uuid from_source_record_id FK
        uuid to_source_record_id FK
        varchar relationship_type
        varchar status "ACTIVE | HELD | SUPERSEDED | TERMINATED | DISPUTED"
        timestamp valid_from
        timestamp valid_to
        uuid review_decision_id FK
    }

    source_records ||--o{ source_record_versions : "versioned into"
    canonical_entities ||--o{ canonical_memberships : "unifies (id, entity_type)"
    canonical_entities ||--o| canonical_entities : "redirects to (REV 05)"
    source_records ||--o{ canonical_memberships : "linked via (id, entity_type)"
    source_record_versions ||--o{ canonical_memberships : "version pinned"
    review_decisions ||--o{ canonical_memberships : "authorizes"
    review_decisions ||--o{ pair_decision_constraints : "establishes"
    canonical_entities ||--o{ canonical_fields : "golden attributes"
    canonical_fields ||--o{ canonical_field_provenance : "field lineage"
    canonical_entities ||--o{ entity_relationships : "from / to"
```

---

## 3. Ánh xạ Schema (Schema Mapping theo Contract W07)

| Yêu cầu Contract W07 | Bảng / Cột DB | Ràng buộc toàn vẹn thực thi ở DB / Service |
| :--- | :--- | :--- |
| **Canonical Entity & Stable Canonical ID** | `canonical_entities.id` (UUID), `canonical_code` (`UNIQUE`), `entity_type`, `status`, `redirect_to_canonical_id`, `retired_at` | `uq_canonical_code`, `uq_canonical_id_pool`, `chk_canonical_pool`, `chk_canonical_status`, `chk_canonical_no_self_redirect` (`0014`). |
| **Entity Link (Source $\leftrightarrow$ Canonical)** | `canonical_memberships` (`canonical_entity_id`, `source_record_id`, `source_record_version_id`, `entity_type`) | `fk_canon_mem_entity` `(id, entity_type)`, `fk_canon_mem_record` `(id, entity_type)`, `uq_active_canonical_membership` (`WHERE status='USABLE' AND valid_to IS NULL`, `0014`). |
| **Trạng thái & Thời gian hiệu lực** | `canonical_memberships.status`, `valid_from`, `valid_to` | `chk_membership_status` (`USABLE`, `HELD`, `SUPERSEDED`, `RETRACTED`), `chk_temporal_validity` (`valid_to IS NULL OR valid_to > valid_from`). |
| **Provenance & Quyết định tạo liên kết** | `canonical_memberships.source_record_version_id`, `review_decision_id`; `audit_events` | FK tới `source_record_versions.id` & `review_decisions.id`; `approved_snapshot()` đối chiếu version từ `DECISION_APPROVED` audit log. |
| **Distinctness & Conflicting Identifiers** | `pair_decision_constraints` (`MUST_NOT_MERGE`), `candidate_pairs.same_entity_blocked`, `candidate_pair_evidence.blocks_same_entity` | `CanonicalActivationService._enforce_no_merge_blockers()` chặn `DUPLICATE`/`MERGE` activation ở cả cấp Pair lẫn Cluster. |
| **Bất biến dữ liệu nguồn** | `source_records.record_payload`, `source_record_versions.raw_payload` | SQL Triggers `trg_source_records_immutable_raw` (`0010`) & `trg_source_record_versions_immutable_raw` (`0013`) trên cả SQLite & PostgreSQL. |
