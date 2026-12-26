"""Comprehensive API tests for Phase 2A: Candidate List, Detail, Evidence & Summary."""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from backend.database import get_db
from backend.models.access_control import Permission, Role, RolePermission, User, UserRole
from backend.models.intake import (
    ImportBatch,
    MatchingRun,
    SourceRecord,
    SourceRecordVersion,
    SourceSystem,
)
from backend.models.matching import (
    CandidateBlockingPath,
    CandidatePair,
    CandidatePairEvidence,
)
from backend.models.review import PairDecisionConstraint, ReviewDecision, ReviewTask
from backend.review.security import create_access_token, get_password_hash
from main import app


@pytest.fixture
def auth_users(db_session):
    steward_role = Role(role_code="DATA_STEWARD", role_name="Data Steward")
    auditor_role = Role(role_code="AUDITOR", role_name="Auditor")
    guest_role = Role(role_code="EXTERNAL_GUEST", role_name="External Guest")
    perm_view = Permission(permission_code="RECORD_VIEW", module="intake")
    db_session.add_all([steward_role, auditor_role, guest_role, perm_view])
    db_session.flush()
    db_session.add_all([
        RolePermission(role_id=steward_role.id, permission_id=perm_view.id),
        RolePermission(role_id=auditor_role.id, permission_id=perm_view.id),
    ])

    steward = User(
        username="p2a_steward",
        email="p2a_steward@example.com",
        full_name="Phase 2A Steward",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    auditor = User(
        username="p2a_auditor",
        email="p2a_auditor@example.com",
        full_name="Phase 2A Auditor",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    revoked = User(
        username="p2a_revoked",
        email="p2a_revoked@example.com",
        full_name="Revoked User",
        password_hash=get_password_hash("pw"),
        status="REVOKED",
        is_active=False,
    )
    no_perm_user = User(
        username="p2a_guest",
        email="p2a_guest@example.com",
        full_name="Guest User",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    approver = User(
        username="p2a_approver",
        email="p2a_approver@example.com",
        full_name="Approver User",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    db_session.add_all([steward, auditor, revoked, no_perm_user, approver])
    db_session.flush()

    db_session.add_all([
        UserRole(user_id=steward.id, role_id=steward_role.id),
        UserRole(user_id=auditor.id, role_id=auditor_role.id),
        UserRole(user_id=revoked.id, role_id=steward_role.id),
        UserRole(user_id=no_perm_user.id, role_id=guest_role.id),
    ])
    db_session.commit()

    def headers(u, roles):
        tok = create_access_token(user_id=u.id, username=u.username, roles=roles)
        return {"Authorization": f"Bearer {tok}"}

    return {
        "steward_id": steward.id,
        "approver_id": approver.id,
        "steward_headers": headers(steward, ["DATA_STEWARD"]),
        "auditor_headers": headers(auditor, ["AUDITOR"]),
        "revoked_headers": headers(revoked, ["DATA_STEWARD"]),
        "guest_headers": headers(no_perm_user, ["EXTERNAL_GUEST"]),
        "missing_user_headers": {
            "Authorization": f"Bearer {create_access_token(user_id=uuid4(), username='ghost', roles=['DATA_STEWARD'])}"
        },
    }


@pytest.fixture
def phase2a_dataset(db_session, auth_users):
    sys_a = SourceSystem(
        source_code="CRM_A",
        source_name="Northern CRM A",
        system_type="CRM",
        entity_type="ACCOUNT",
    )
    sys_b = SourceSystem(
        source_code="CRM_B",
        source_name="Southern CRM B",
        system_type="CRM",
        entity_type="ACCOUNT",
    )
    sys_c = SourceSystem(
        source_code="CRM_C",
        source_name="Portal Contact C",
        system_type="PORTAL",
        entity_type="CONTACT",
    )
    db_session.add_all([sys_a, sys_b, sys_c])
    db_session.flush()

    def make_batch(sys_obj, code):
        b = ImportBatch(
            batch_code=code,
            source_system_id=sys_obj.id,
            batch_type="FULL",
            file_name=f"{code}.csv",
            file_checksum=uuid4().hex,
            file_size_bytes=256,
            status="COMPLETED",
        )
        db_session.add(b)
        db_session.flush()
        return b

    batch_a = make_batch(sys_a, "B-A")
    batch_b = make_batch(sys_b, "B-B")
    batch_c = make_batch(sys_c, "B-C")

    # Trùng source_key "ACC-001" giữa CRM_A và CRM_B để kiểm tra map theo source_record_id
    id_a1, id_b1 = sorted([uuid4(), uuid4()])
    rec_a1 = SourceRecord(
        id=id_a1,
        source_system_id=sys_a.id,
        entity_type="ACCOUNT",
        source_key="ACC-001",
        import_batch_id=batch_a.id,
        entity_subtype="COMPANY",
        entity_level="HEADQUARTER",
        status="ACTIVE",
        record_payload={"legal_name": "Cong ty A1", "tax_code": "0101010101"},
    )
    rec_b1 = SourceRecord(
        id=id_b1,
        source_system_id=sys_b.id,
        entity_type="ACCOUNT",
        source_key="ACC-001",
        import_batch_id=batch_b.id,
        entity_subtype="BRANCH",
        entity_level="BRANCH",
        status="ACTIVE",
        record_payload={"legal_name": "Chi nhanh B1", "tax_code": "0101010101-001"},
    )

    id_c1, id_c2 = sorted([uuid4(), uuid4()])
    rec_c1 = SourceRecord(
        id=id_c1,
        source_system_id=sys_c.id,
        entity_type="CONTACT",
        source_key="CON-001",
        import_batch_id=batch_c.id,
        entity_subtype="PERSON",
        status="ACTIVE",
        record_payload={"full_name": "Nguyen Van A", "phone": "0901112222"},
    )
    rec_c2 = SourceRecord(
        id=id_c2,
        source_system_id=sys_c.id,
        entity_type="CONTACT",
        source_key="CON-002",
        import_batch_id=batch_c.id,
        entity_subtype="PERSON",
        status="ACTIVE",
        record_payload={"full_name": "Nguyen Van A", "phone": "0901112222"},
    )
    db_session.add_all([rec_a1, rec_b1, rec_c1, rec_c2])
    db_session.flush()

    ver_a1 = SourceRecordVersion(
        source_record_id=rec_a1.id,
        version_number=1,
        import_batch_id=batch_a.id,
        row_anchor_hash="anchor-a1",
        raw_payload=rec_a1.record_payload,
        checksum="chk-a1-v1",
        is_current=True,
    )
    ver_b1 = SourceRecordVersion(
        source_record_id=rec_b1.id,
        version_number=2,
        import_batch_id=batch_b.id,
        row_anchor_hash="anchor-b1",
        raw_payload=rec_b1.record_payload,
        checksum="chk-b1-v2",
        is_current=True,
    )
    db_session.add_all([ver_a1, ver_b1])
    db_session.flush()

    run_time = datetime.now(timezone.utc)
    run_acc_1 = MatchingRun(
        run_code="RUN-ACC-1",
        entity_pool="ACCOUNT",
        status="COMPLETED",
        total_candidates=2,
        created_at=run_time - timedelta(seconds=1),
    )
    run_acc_2 = MatchingRun(
        run_code="RUN-ACC-2",
        entity_pool="ACCOUNT",
        status="COMPLETED",
        total_candidates=1,
        created_at=run_time,
    )
    run_con = MatchingRun(
        run_code="RUN-CON-1",
        entity_pool="CONTACT",
        status="COMPLETED",
        total_candidates=1,
    )
    db_session.add_all([run_acc_1, run_acc_2, run_con])
    db_session.flush()

    # Pair 1: Account pair blocked + conflict + ESCALATED review task + active constraint
    pair_acc_blocked = CandidatePair(
        matching_run_id=run_acc_1.id,
        left_source_record_id=rec_a1.id,
        right_source_record_id=rec_b1.id,
        entity_type="ACCOUNT",
        total_score=85.5,
        decision_tier="CONFLICT_HELD",
        proposed_category="RELATED_BUT_DISTINCT",
        version=3,
        same_entity_blocked=True,
        weak_evidence_only=False,
    )
    # Pair 2: Same two source records appearing in a second MatchingRun (multi-run row vs unique pair)
    pair_acc_run2 = CandidatePair(
        matching_run_id=run_acc_2.id,
        left_source_record_id=rec_a1.id,
        right_source_record_id=rec_b1.id,
        entity_type="ACCOUNT",
        total_score=None,  # Nullable score
        decision_tier="MANUAL_REVIEW",
        proposed_category="REVIEW",
        version=1,
        same_entity_blocked=False,
        weak_evidence_only=True,
    )
    # Pair 3: Contact pair without review task (UNREVIEWED)
    pair_con = CandidatePair(
        matching_run_id=run_con.id,
        left_source_record_id=rec_c1.id,
        right_source_record_id=rec_c2.id,
        entity_type="CONTACT",
        total_score=72.0,
        decision_tier="SUSPECTED",
        proposed_category="REVIEW",
        version=1,
        same_entity_blocked=False,
        weak_evidence_only=True,
    )
    db_session.add_all([pair_acc_blocked, pair_acc_run2, pair_con])
    db_session.flush()

    ev_tax = CandidatePairEvidence(
        candidate_pair_id=pair_acc_blocked.id,
        rule_name="RULE_TAX_ID",
        field_name="tax_id",
        left_raw_value="0101010101",
        right_raw_value="0101010101-001",
        left_normalized_value="0101010101",
        right_normalized_value="0101010101",
        similarity_score=100.0,
        evidence_direction="POSITIVE",
        evidence_weight=0.35,
        method="exact_tax_root",
        sharing=None,
        blocks_same_entity=False,
        sufficient_alone=False,
        explanation="Same 10-digit tax root, different branch suffix.",
        explanation_source="rule_template",
        provenance="PIPELINE_CALCULATED",
        policy_version="1.0-EXPERIMENTAL",
    )
    ev_conflict = CandidatePairEvidence(
        candidate_pair_id=pair_acc_blocked.id,
        rule_name="RULE_CONFLICT_DETECTION",
        field_name="entity_level_mismatch",
        similarity_score=0.0,
        evidence_direction="NEGATIVE",
        evidence_weight=0.0,
        blocks_same_entity=True,
        sufficient_alone=False,
        explanation="HEADQUARTER vs BRANCH conflict.",
        explanation_source="rule_template",
        provenance="PIPELINE_CALCULATED",
        policy_version="1.0-EXPERIMENTAL",
    )
    ev_con = CandidatePairEvidence(
        candidate_pair_id=pair_con.id,
        rule_name="RULE_PHONE",
        field_name="phone",
        similarity_score=None,
        evidence_direction=None,
        evidence_weight=0.25,
        explanation=None,
        provenance="PIPELINE_CALCULATED",
        policy_version=None,
    )
    db_session.add_all([ev_tax, ev_conflict, ev_con])

    bp_tax = CandidateBlockingPath(
        candidate_pair_id=pair_acc_blocked.id,
        blocking_key_name="TAX_ROOT",
        blocking_value="0101010101",
    )
    db_session.add(bp_tax)

    task_escalated = ReviewTask(
        task_code="TSK-P2A-001",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair_acc_blocked.id,
        status="ESCALATED",
        priority="HIGH",
    )
    task_open = ReviewTask(
        task_code="TSK-P2A-002",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair_acc_run2.id,
        status="OPEN",
        priority="MEDIUM",
    )
    db_session.add_all([task_escalated, task_open])
    db_session.flush()

    dec = ReviewDecision(
        review_task_id=task_escalated.id,
        decision_type="DISTINCT",
        proposed_by=auth_users["steward_id"],
        approved_by=auth_users["approver_id"],
        proposed_at=datetime.now(timezone.utc),
        approved_at=datetime.now(timezone.utc),
        status="APPROVED",
        decision_rationale="Confirmed HQ vs branch",
    )
    db_session.add(dec)
    db_session.flush()

    constraint = PairDecisionConstraint(
        source_record_a_id=rec_a1.id,
        source_record_b_id=rec_b1.id,
        constraint_type="MUST_NOT_MERGE",
        review_decision_id=dec.id,
        is_active=True,
    )
    db_session.add(constraint)
    db_session.commit()

    return {
        "pair_acc_blocked_id": str(pair_acc_blocked.id),
        "pair_acc_run2_id": str(pair_acc_run2.id),
        "pair_con_id": str(pair_con.id),
        "run_acc_1_id": str(run_acc_1.id),
        "run_acc_2_id": str(run_acc_2.id),
        "run_con_id": str(run_con.id),
        "rec_a1_id": str(rec_a1.id),
        "rec_b1_id": str(rec_b1.id),
    }


def test_candidate_detail_success_and_same_source_key_disambiguation(
    client, phase2a_dataset, auth_users
):
    pair_id = phase2a_dataset["pair_acc_blocked_id"]
    res = client.get(f"/api/candidates/{pair_id}", headers=auth_users["steward_headers"])
    assert res.status_code == 200, res.text
    body = res.json()

    assert body["data_source"] == "DATABASE"
    assert body["id"] == pair_id
    assert body["matching_run_id"] == phase2a_dataset["run_acc_1_id"]
    assert body["matching_run"]["run_code"] == "RUN-ACC-1"
    assert body["version"] == 3
    assert body["same_entity_blocked"] is True
    assert body["weak_evidence_only"] is False
    assert body["review_state"] == "ESCALATED"

    # Cả hai bản ghi cùng source_key ACC-001 nhưng phân biệt rạch ròi theo id, source_system_code, entity_subtype, entity_level
    left = body["left_record"]
    right = body["right_record"]
    assert left["id"] == phase2a_dataset["rec_a1_id"]
    assert right["id"] == phase2a_dataset["rec_b1_id"]
    assert left["source_key"] == "ACC-001"
    assert right["source_key"] == "ACC-001"
    assert left["source_system_code"] == "CRM_A"
    assert right["source_system_code"] == "CRM_B"
    assert left["entity_type"] == "ACCOUNT"
    assert right["entity_type"] == "ACCOUNT"
    assert left["entity_subtype"] == "COMPANY"
    assert right["entity_subtype"] == "BRANCH"
    assert left["entity_level"] == "HEADQUARTER"
    assert right["entity_level"] == "BRANCH"
    assert left["latest_version"]["version_number"] == 1
    assert right["latest_version"]["version_number"] == 2

    assert len(body["blocking_paths"]) == 1
    assert body["blocking_paths"][0]["blocking_key_name"] == "TAX_ROOT"
    assert len(body["evidence"]) == 2
    assert len(body["conflicts"]) == 1
    assert body["conflicts"][0]["blocks_same_entity"] is True
    assert len(body["active_constraints"]) == 1
    assert body["active_constraints"][0]["constraint_type"] == "MUST_NOT_MERGE"
    assert body["provenance"]["matching_run_code"] == "RUN-ACC-1"


def test_candidate_detail_and_evidence_not_found_and_invalid_uuid(client, auth_users):
    missing_id = "00000000-0000-4000-8000-000000000999"
    for path in (
        f"/api/candidates/{missing_id}",
        f"/api/candidates/{missing_id}/evidence",
    ):
        r404 = client.get(path, headers=auth_users["steward_headers"])
        assert r404.status_code == 404
        assert r404.json()["detail"]["code"] == "CANDIDATE_NOT_FOUND"

    for bad_path in (
        "/api/candidates/not-a-uuid",
        "/api/candidates/not-a-uuid/evidence",
    ):
        r422 = client.get(bad_path, headers=auth_users["steward_headers"])
        assert r422.status_code == 422


def test_candidate_evidence_uses_matching_versions_and_lists_deferred_tasks(
    client, db_session, phase2a_dataset, auth_users,
):
    pair_id = phase2a_dataset["pair_acc_blocked_id"]
    pair = db_session.get(CandidatePair, UUID(pair_id))
    latest_right = db_session.query(SourceRecordVersion).filter_by(
        source_record_id=pair.right_source_record_id, version_number=2,
    ).one()
    matched_right = SourceRecordVersion(
        source_record_id=latest_right.source_record_id,
        import_batch_id=latest_right.import_batch_id,
        version_number=1,
        row_anchor_hash="anchor-b1-v1",
        checksum="chk-b1-v1",
        raw_payload={"legal_name": "Previous branch name"},
        is_current=False,
    )
    db_session.add(matched_right)
    db_session.flush()
    pair.right_source_record_version_id = matched_right.id
    task = db_session.query(ReviewTask).filter_by(candidate_pair_id=pair.id).one()
    task.status = "DEFERRED"
    db_session.commit()

    headers = auth_users["steward_headers"]
    detail = client.get(f"/api/candidates/{pair_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["right_record"]["latest_version"]["version_number"] == 2
    assert detail.json()["provenance"]["right_version_id"] == str(matched_right.id)
    evidence = client.get(f"/api/candidates/{pair_id}/evidence", headers=headers)
    assert evidence.status_code == 200
    assert evidence.json()["right_source_record_version"]["id"] == str(matched_right.id)
    assert evidence.json()["left_source_record_version"] is None

    params = {"review_state": "DEFERRED"}
    current = client.get("/api/candidates", params=params, headers=headers)
    assert current.status_code == 200 and current.json()["total_candidates"] == 0
    params["matching_run_id"] = phase2a_dataset["run_acc_1_id"]
    listing = client.get("/api/candidates", params=params, headers=headers)
    summary = client.get("/api/candidates/summary", params=params, headers=headers)
    assert listing.status_code == summary.status_code == 200
    assert listing.json()["total_candidates"] == summary.json()["by_review_state"]["DEFERRED"] == 1


def test_candidate_evidence_strictly_scoped_and_preserves_nullable_fields(
    client, phase2a_dataset, auth_users
):
    pair_blocked_id = phase2a_dataset["pair_acc_blocked_id"]
    pair_con_id = phase2a_dataset["pair_con_id"]

    res1 = client.get(
        f"/api/candidates/{pair_blocked_id}/evidence",
        headers=auth_users["auditor_headers"],
    )
    assert res1.status_code == 200, res1.text
    b1 = res1.json()
    assert b1["candidate_pair_id"] == pair_blocked_id
    assert b1["candidate_version"] == 3
    assert b1["evidence_count"] == 2
    assert b1["conflicts_count"] == 1
    assert b1["policy_versions"] == ["1.0-EXPERIMENTAL"]
    assert {ev["rule_name"] for ev in b1["evidence"]} == {
        "RULE_TAX_ID",
        "RULE_CONFLICT_DETECTION",
    }
    tax_item = [ev for ev in b1["evidence"] if ev["rule_name"] == "RULE_TAX_ID"][0]
    assert tax_item["method"] == "exact_tax_root"
    assert tax_item["explanation_source"] == "rule_template"
    assert tax_item["left_raw_value"] == "0101010101"

    # Kiểm tra pair khác không bị lẫn evidence và hỗ trợ trường nullable
    res2 = client.get(
        f"/api/candidates/{pair_con_id}/evidence",
        headers=auth_users["auditor_headers"],
    )
    assert res2.status_code == 200, res2.text
    b2 = res2.json()
    assert b2["evidence_count"] == 1
    assert b2["conflicts_count"] == 0
    assert b2["policy_versions"] == []
    assert b2["evidence"][0]["rule_name"] == "RULE_PHONE"
    assert b2["evidence"][0]["similarity_score"] is None
    assert b2["evidence"][0]["evidence_direction"] is None
    assert b2["evidence"][0]["explanation"] is None


def test_candidate_list_nullable_score_and_filters(client, phase2a_dataset, auth_users):
    # Nullable score pair (pair_acc_run2) được trả về nguyên trạng, không bị suy diễn
    res_run2 = client.get(
        f"/api/candidates?matching_run_id={phase2a_dataset['run_acc_2_id']}"
    )
    assert res_run2.status_code == 200, res_run2.text
    b_run2 = res_run2.json()
    assert b_run2["total_candidates"] == 1
    assert b_run2["candidates"][0]["similarity_score"] is None
    assert b_run2["candidates"][0]["weak_evidence_only"] is True
    assert b_run2["candidates"][0]["review_state"] == "OPEN"

    # Filter review_state=UNREVIEWED chỉ trả contact pair chưa có review task
    res_unrev = client.get("/api/candidates?review_state=UNREVIEWED")
    assert res_unrev.status_code == 200
    assert res_unrev.json()["total_candidates"] == 1
    assert res_unrev.json()["candidates"][0]["id"] == phase2a_dataset["pair_con_id"]

    # Invalid review_state -> 422
    assert client.get("/api/candidates?review_state=BOGUS").status_code == 422
    assert client.get("/api/candidates/summary?review_state=BOGUS", headers=auth_users["steward_headers"]).status_code == 422


@pytest.mark.parametrize(
    "query",
    [
        "",
        "include_history=true",
        "entity_type=ACCOUNT",
        "entity_type=CONTACT",
        "review_state=ESCALATED",
        "review_state=OPEN",
        "review_state=UNREVIEWED",
        "same_entity_blocked=true",
        "has_conflicts=true",
        "entity_type=ACCOUNT&has_conflicts=false",
    ],
)
def test_summary_and_list_consistent_across_filters_and_pagination(
    client, phase2a_dataset, auth_users, query
):
    sep = f"?{query}" if query else ""
    page_sep = f"?{query}&limit=1&offset=0" if query else "?limit=1&offset=0"

    list_res = client.get(f"/api/candidates{page_sep}")
    sum_res = client.get(
        f"/api/candidates/summary{sep}",
        headers=auth_users["steward_headers"],
    )
    assert list_res.status_code == 200, list_res.text
    assert sum_res.status_code == 200, sum_res.text

    list_body = list_res.json()
    sum_body = sum_res.json()

    # Summary và List phải khớp total_candidates ngay cả khi List phân trang limit=1
    assert sum_body["total_candidates"] == list_body["total_candidates"]

    if query == "":
        assert sum_body["total_candidates"] == 2
        assert sum_body["unique_source_record_pairs"] == 2
        assert sum_body["distinct_matching_runs"] == 2
        assert sum_body["by_entity_pool"] == {"ACCOUNT": 1, "CONTACT": 1}
        assert sum_body["by_review_state"]["ESCALATED"] == 0
        assert sum_body["by_review_state"]["OPEN"] == 1
        assert sum_body["held_and_conflict_counts"]["same_entity_blocked_count"] == 0
        assert sum_body["held_and_conflict_counts"]["with_conflicts_count"] == 1
        assert sum_body["scope"]["includes_all_runs_by_default"] is False
    if query == "include_history=true":
        # 3 candidate rows across 3 runs, nhưng chỉ 2 cặp source_records duy nhất
        assert sum_body["total_candidates"] == 3
        assert sum_body["unique_source_record_pairs"] == 2
        assert sum_body["distinct_matching_runs"] == 3
        assert sum_body["by_entity_pool"] == {"ACCOUNT": 2, "CONTACT": 1}
        assert sum_body["by_review_state"]["ESCALATED"] == 1
        assert sum_body["by_review_state"]["OPEN"] == 1
        assert sum_body["by_review_state"]["UNREVIEWED"] == 1
        assert sum_body["held_and_conflict_counts"]["same_entity_blocked_count"] == 1
        assert sum_body["held_and_conflict_counts"]["with_conflicts_count"] == 2
        assert sum_body["held_and_conflict_counts"]["escalated_review_count"] == 1


def test_summary_empty_database(client, auth_users):
    res = client.get("/api/candidates/summary", headers=auth_users["steward_headers"])
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["total_candidates"] == 0
    assert body["unique_source_record_pairs"] == 0
    assert body["by_entity_pool"] == {"ACCOUNT": 0, "CONTACT": 0}


def test_new_candidate_endpoints_database_error_returns_500(
    client, db_session, auth_users, monkeypatch
):
    # Lưu ý: tạo token header trước khi monkeypatch db_session.query
    headers = auth_users["steward_headers"]

    def raise_db_err(*args, **kwargs):
        raise SQLAlchemyError("Simulated DB error")

    monkeypatch.setattr(db_session, "query", raise_db_err)

    with TestClient(app, raise_server_exceptions=False) as err_client:
        for path in (
            "/api/candidates/summary",
            "/api/candidates/00000000-0000-4000-8000-000000000001",
            "/api/candidates/00000000-0000-4000-8000-000000000001/evidence",
        ):
            r = err_client.get(path, headers=headers)
            assert r.status_code == 500


def test_new_candidate_endpoints_access_control(client, phase2a_dataset, auth_users):
    pair_id = phase2a_dataset["pair_acc_blocked_id"]
    protected_paths = (
        "/api/candidates/summary",
        f"/api/candidates/{pair_id}",
        f"/api/candidates/{pair_id}/evidence",
    )

    for path in protected_paths:
        # Không token -> 401
        assert client.get(path).status_code == 401
        # User bị revoke -> 403
        assert client.get(path, headers=auth_users["revoked_headers"]).status_code == 403
        # User không có role/permission RECORD_VIEW -> 403
        assert client.get(path, headers=auth_users["guest_headers"]).status_code == 403
        # User không tồn tại trong DB -> 403
        assert client.get(path, headers=auth_users["missing_user_headers"]).status_code == 403
        # DATA_STEWARD và AUDITOR active -> 200
        assert client.get(path, headers=auth_users["steward_headers"]).status_code == 200
        assert client.get(path, headers=auth_users["auditor_headers"]).status_code == 200


def test_phase2a_candidate_endpoints_are_strictly_read_only(
    client, db_session, phase2a_dataset, auth_users
):
    tables = [
        "source_records",
        "candidate_pairs",
        "candidate_pair_evidence",
        "review_tasks",
        "review_decisions",
        "canonical_entities",
        "canonical_memberships",
    ]
    before = {
        t: db_session.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
        for t in tables
    }

    pair_id = phase2a_dataset["pair_acc_blocked_id"]
    assert client.get("/api/candidates").status_code == 200
    assert client.get("/api/candidates/summary", headers=auth_users["steward_headers"]).status_code == 200
    assert client.get(f"/api/candidates/{pair_id}", headers=auth_users["steward_headers"]).status_code == 200
    assert client.get(f"/api/candidates/{pair_id}/evidence", headers=auth_users["steward_headers"]).status_code == 200

    after = {
        t: db_session.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar()
        for t in tables
    }
    assert before == after
    assert after["canonical_entities"] == 0
    assert after["canonical_memberships"] == 0


def test_phase2a_endpoints_against_alembic_migrated_sqlite_schema(tmp_path):
    """Kiểm thử API trực tiếp trên Database khởi tạo bằng alembic upgrade head (0001 -> 0010)."""
    import logging

    db_path = tmp_path / "alembic_phase2a.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "head")
    # alembic/env.py gọi fileConfig(..., disable_existing_loggers=True); bật lại loggers cho các test sau
    for lg in logging.Logger.manager.loggerDict.values():
        if isinstance(lg, logging.Logger):
            lg.disabled = False

    eng = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(eng, "connect")
    def enable_fk(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    Session = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    session = Session()

    try:
        # Sử dụng chính role DATA_STEWARD được seed bởi migration 0009
        steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").one()
        user = User(
            username="alembic_steward",
            email="alembic_steward@example.com",
            full_name="Alembic Steward",
            password_hash=get_password_hash("pw"),
            status="ACTIVE",
            is_active=True,
        )
        session.add(user)
        session.flush()
        session.add(UserRole(user_id=user.id, role_id=steward_role.id))
        session.commit()

        token = create_access_token(
            user_id=user.id,
            username=user.username,
            roles=["DATA_STEWARD"],
        )
        headers = {"Authorization": f"Bearer {token}"}

        def override_db():
            yield session

        app.dependency_overrides[get_db] = override_db
        with TestClient(app) as alembic_client:
            list_res = alembic_client.get("/api/candidates")
            sum_res = alembic_client.get("/api/candidates/summary", headers=headers)
            assert list_res.status_code == 200, list_res.text
            assert sum_res.status_code == 200, sum_res.text
            assert list_res.json()["total_candidates"] == sum_res.json()["total_candidates"]
    finally:
        app.dependency_overrides.pop(get_db, None)
        session.close()
        eng.dispose()
