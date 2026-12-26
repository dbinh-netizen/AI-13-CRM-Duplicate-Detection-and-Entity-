"""W06 Phase 2B Approval Safety & Security Regression Tests.

Xác nhận toàn bộ 6 lỗ hổng Approval Safety phát hiện ở Giai đoạn 1 đã được khắc phục hoàn toàn
và không tự động kích hoạt CanonicalEntity / CanonicalMembership.
"""

from __future__ import annotations

from datetime import datetime, timezone
from uuid import UUID

import pytest
from sqlalchemy import select

from backend.matching.matching_run_service import generate_event_hash
from backend.models.access_control import (
    Permission, Role, RolePermission, User, UserAccessScope, UserRole, UserSecurityState,
)
from backend.models.canonical import CanonicalEntity, CanonicalMembership
from backend.models.governance import AuditEvent, ChangedMappingManifest
from backend.models.intake import SourceRecord
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import (
    CandidateCluster, CandidateClusterMember, PairDecisionConstraint, ReviewDecision, ReviewTask,
)
from backend.review.security import create_access_token, get_password_hash
from test_candidate_api import candidate_data


@pytest.fixture
def safety_actors(db_session, candidate_data):
    steward_role = Role(role_code="DATA_STEWARD", role_name="Data Steward")
    approver_role = Role(role_code="APPROVER", role_name="Approver")
    auditor_role = Role(role_code="AUDITOR", role_name="Auditor")
    db_session.add_all([steward_role, approver_role, auditor_role])
    db_session.flush()

    perm_objs = {}
    for p_code, mod in (
        ("RECORD_VIEW", "intake"),
        ("TASK_REVIEW", "review"),
        ("DECISION_PROPOSE", "review"),
        ("DECISION_APPROVE", "review"),
        ("CANONICAL_MERGE", "canonical"),
        ("CANONICAL_SPLIT", "canonical"),
        ("AUDIT_VIEW", "governance"),
    ):
        p = Permission(permission_code=p_code, module=mod)
        db_session.add(p)
        db_session.flush()
        perm_objs[p_code] = p

    for role_obj, codes in (
        (steward_role, ("RECORD_VIEW", "TASK_REVIEW", "DECISION_PROPOSE")),
        (approver_role, ("RECORD_VIEW", "TASK_REVIEW", "DECISION_APPROVE", "CANONICAL_MERGE", "CANONICAL_SPLIT")),
        (auditor_role, ("RECORD_VIEW", "AUDIT_VIEW")),
    ):
        for code in codes:
            db_session.add(RolePermission(role_id=role_obj.id, permission_id=perm_objs[code].id))
    db_session.flush()

    steward = User(
        username="audit_steward",
        email="audit_steward@example.com",
        full_name="Audit Steward",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    approver = User(
        username="audit_approver",
        email="audit_approver@example.com",
        full_name="Audit Approver",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    revoked_approver = User(
        username="revoked_approver",
        email="revoked_approver@example.com",
        full_name="Revoked Approver",
        password_hash=get_password_hash("pw"),
        status="REVOKED",
        is_active=False,
    )
    auditor = User(
        username="audit_viewer",
        email="audit_viewer@example.com",
        full_name="Audit Viewer",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    db_session.add_all([steward, approver, revoked_approver, auditor])
    db_session.flush()

    db_session.add_all([
        UserRole(user_id=steward.id, role_id=steward_role.id),
        UserRole(user_id=approver.id, role_id=approver_role.id),
        UserRole(user_id=revoked_approver.id, role_id=approver_role.id),
        UserRole(user_id=auditor.id, role_id=auditor_role.id),
    ])
    db_session.commit()

    task = db_session.query(ReviewTask).filter_by(task_code="TEST-REVIEW-001").one()
    pair = db_session.query(CandidatePair).filter_by(id=task.candidate_pair_id).one()

    def headers_for(user, roles):
        tok = create_access_token(user_id=user.id, username=user.username, roles=roles)
        return {"Authorization": f"Bearer {tok}"}

    return {
        "task_id": str(task.id),
        "pair_id": str(pair.id),
        "left_record_id": str(pair.left_source_record_id),
        "right_record_id": str(pair.right_source_record_id),
        "steward_id": str(steward.id),
        "approver_id": str(approver.id),
        "steward_headers": headers_for(steward, ["DATA_STEWARD"]),
        "approver_headers": headers_for(approver, ["APPROVER"]),
        "revoked_approver_headers": headers_for(revoked_approver, ["APPROVER"]),
        "auditor_headers": headers_for(auditor, ["AUDITOR"]),
    }


def _assert_no_identity_activation(db_session):
    assert db_session.query(CanonicalEntity).count() == 0
    assert db_session.query(CanonicalMembership).count() == 0


def test_legacy_approve_endpoint_disabled_returns_410(client, db_session):
    """Fix 1: Legacy POST /api/approve bị vô hiệu hóa hoàn toàn (410 Gone), không ghi DB."""
    res = client.post(
        "/api/approve",
        json={
            "left_source_key": "ACC-1",
            "right_source_key": "ACC-2",
            "decision_category": "DUPLICATE",
            "steward_user": "user_a",
            "approver_user": "user_b",
            "reason": "",
        },
    )
    assert res.status_code == 410, res.text
    assert "LEGACY_APPROVE_DISABLED" in res.text
    assert db_session.query(ReviewDecision).count() == 0
    _assert_no_identity_activation(db_session)


def test_self_approval_blocked_403(client, db_session, safety_actors):
    """Fix Dual Control: Maker không được tự approve proposal của chính mình (403)."""
    task_id = safety_actors["task_id"]
    p_res = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=safety_actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Valid steward rationale for pair.",
        },
    )
    assert p_res.status_code == 200, p_res.text

    a_res = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=safety_actors["steward_headers"],
        json={"task_id": task_id, "action": "APPROVE"},
    )
    assert a_res.status_code == 403
    assert db_session.query(ReviewDecision).count() == 0
    _assert_no_identity_activation(db_session)


def test_assign_and_release_enforce_caller_rbac_and_ownership(client, db_session, safety_actors):
    """Fix 2: assign/release kiểm tra caller DB role và release chỉ cho assignee/ADMINISTRATOR."""
    task_id = safety_actors["task_id"]
    steward_id = safety_actors["steward_id"]

    # AUDITOR không có quyền assign -> 403
    bad_assign = client.post(
        f"/api/review/tasks/{task_id}/assign?user_id={steward_id}",
        headers=safety_actors["auditor_headers"],
    )
    assert bad_assign.status_code == 403, bad_assign.text

    # DATA_STEWARD tự gán task -> 200
    ok_assign = client.post(
        f"/api/review/tasks/{task_id}/assign?user_id={steward_id}",
        headers=safety_actors["steward_headers"],
    )
    assert ok_assign.status_code == 200, ok_assign.text

    # AUDITOR không được release -> 403
    bad_release_auditor = client.post(
        f"/api/review/tasks/{task_id}/release",
        headers=safety_actors["auditor_headers"],
    )
    assert bad_release_auditor.status_code == 403, bad_release_auditor.text

    # APPROVER khác không phải assignee -> 403
    bad_release_other = client.post(
        f"/api/review/tasks/{task_id}/release",
        headers=safety_actors["approver_headers"],
    )
    assert bad_release_other.status_code == 403, bad_release_other.text

    # Chính DATA_STEWARD đã nhận task release thành công -> 200
    ok_release = client.post(
        f"/api/review/tasks/{task_id}/release",
        headers=safety_actors["steward_headers"],
    )
    assert ok_release.status_code == 200, ok_release.text
    assert ok_release.json()["task_status"] == "OPEN"
    _assert_no_identity_activation(db_session)


def test_unlink_pair_enforces_approver_rbac(client, db_session, safety_actors):
    """Fix 3: unlink_pair bắt buộc user active có role APPROVER hoặc ADMINISTRATOR trong DB."""
    bad_res = client.post(
        "/api/review/pairs/unlink",
        headers=safety_actors["steward_headers"],
        json={
            "source_record_a_id": safety_actors["left_record_id"],
            "source_record_b_id": safety_actors["right_record_id"],
            "unlink_reason": "Audit test unlink without approver role",
        },
    )
    assert bad_res.status_code == 403, bad_res.text
    assert db_session.query(PairDecisionConstraint).count() == 0

    task_id = safety_actors["task_id"]
    proposal = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=safety_actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DISTINCT",
            "decision_rationale": "Steward independently verified distinct identities.",
        },
    )
    assert proposal.status_code == 200, proposal.text
    approval = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=safety_actors["approver_headers"],
        json={"task_id": task_id, "action": "APPROVE"},
    )
    assert approval.status_code == 200, approval.text
    decision = db_session.query(ReviewDecision).one()
    assert (str(decision.proposed_by), str(decision.approved_by)) == (
        safety_actors["steward_id"], safety_actors["approver_id"],
    )
    assert decision.status == "APPROVED" and decision.decision_type == "DISTINCT"
    constraint = db_session.query(PairDecisionConstraint).one()
    assert constraint.review_decision_id == decision.id and constraint.is_active
    audit = db_session.query(AuditEvent).filter_by(event_type="DECISION_APPROVED").one()
    assert (audit.target_entity_type, audit.target_entity_id) == ("review_decisions", str(decision.id))
    db_session.add(UserAccessScope(
        user_id=decision.approved_by, entity_type="ACCOUNT", access_label="internal_sales",
    ))
    db_session.commit()
    watched = (PairDecisionConstraint, ReviewDecision, ReviewTask, AuditEvent)
    before = [db_session.execute(select(model.__table__).order_by(model.id)).all() for model in watched]
    denied = client.post(
        "/api/review/pairs/unlink",
        headers=safety_actors["approver_headers"],
        json={
            "source_record_a_id": safety_actors["left_record_id"],
            "source_record_b_id": safety_actors["right_record_id"],
            "unlink_reason": "Request direct unlink of an already protected pair.",
        },
    )
    assert denied.status_code == 409, denied.text
    assert [db_session.execute(select(model.__table__).order_by(model.id)).all() for model in watched] == before
    _assert_no_identity_activation(db_session)


@pytest.mark.parametrize("operation", ["split", "unlink"])
@pytest.mark.parametrize("gate", ["revoked", "inactive", "missing_grant", "scope", "canonical", "allowed"])
def test_legacy_resolution_mutation_guards(client, db_session, safety_actors, operation, gate):
    approver = db_session.get(User, UUID(safety_actors["approver_id"]))
    pair = db_session.get(CandidatePair, UUID(safety_actors["pair_id"]))
    records = [pair.left_source_record_id, pair.right_source_record_id]
    db_session.get(SourceRecord, records[0]).access_label = "internal_sales"
    db_session.get(SourceRecord, records[1]).access_label = "restricted" if gate == "scope" else "internal_sales"
    db_session.add(UserAccessScope(
        user_id=approver.id, entity_type="ACCOUNT", access_label="internal_sales",
    ))
    cluster = CandidateCluster(
        cluster_code="LEGACY-SECURITY", matching_run_id=pair.matching_run_id,
        entity_pool="ACCOUNT", status="PROPOSED", suggested_action="REVIEW",
    )
    db_session.add(cluster)
    db_session.flush()
    db_session.add_all([
        CandidateClusterMember(candidate_cluster_id=cluster.id, source_record_id=record)
        for record in records
    ])

    needed = "CANONICAL_SPLIT" if operation == "split" else "DECISION_APPROVE"
    headers = {"Authorization": "Bearer " + create_access_token(
        approver.id, approver.username, ["APPROVER"], [needed],
    )}
    if gate == "revoked":
        db_session.add(UserSecurityState(user_id=approver.id, revoked_at=datetime.now(timezone.utc)))
    elif gate == "inactive":
        approver.is_active = False
    elif gate == "missing_grant":
        grant = db_session.query(RolePermission).join(Permission).join(Role).filter(
            Role.role_code == "APPROVER", Permission.permission_code == needed,
        ).one()
        db_session.delete(grant)
    elif gate == "canonical":
        identity = CanonicalEntity(canonical_code="CAN-LEGACY-SECURITY", entity_type="ACCOUNT", status="ACTIVE")
        db_session.add(identity)
        db_session.flush()
        db_session.add_all([
            CanonicalMembership(canonical_entity_id=identity.id, source_record_id=record, entity_type="ACCOUNT")
            for record in records
        ])
    db_session.commit()

    tables = (
        CandidateCluster, CandidateClusterMember, CandidatePair, CandidatePairEvidence, SourceRecord,
        CanonicalEntity, CanonicalMembership, ChangedMappingManifest, PairDecisionConstraint,
        ReviewDecision, ReviewTask, AuditEvent,
    )
    def state():
        return {
            model: db_session.execute(select(model.__table__).order_by(model.id)).all()
            for model in tables
        }

    before = state()
    if operation == "split":
        result = client.post(
            f"/api/review/clusters/{cluster.id}/split", headers=headers,
            json={
                "cluster_id": str(cluster.id), "split_rationale": "Separate reviewed candidates.",
                "groups": [
                    {"group_label": str(i), "source_record_ids": [str(record)]}
                    for i, record in enumerate(records)
                ],
            },
        )
    else:
        result = client.post(
            "/api/review/pairs/unlink", headers=headers,
            json={
                "source_record_a_id": str(records[0]), "source_record_b_id": str(records[1]),
                "unlink_reason": "Request direct unlink in legacy review.",
            },
        )

    expected = {"revoked": 401, "inactive": 403, "missing_grant": 403, "scope": 403, "canonical": 409}
    assert result.status_code == expected.get(gate, 200 if operation == "split" else 409), result.text
    after = state()
    if result.status_code != 200:
        assert after == before
        if result.status_code == 401:
            assert result.headers["WWW-Authenticate"] == "Bearer"
        return

    assert result.json()["status"] == "SPLIT"
    assert {model for model in tables if after[model] != before[model]} == {
        CandidateCluster, CandidateClusterMember, AuditEvent,
    }
    members = db_session.query(CandidateClusterMember).filter_by(candidate_cluster_id=cluster.id).all()
    assert {member.source_record_id for member in members if member.status == "REMOVED"} == set(records)
    audit = db_session.query(AuditEvent).filter_by(event_type="CLUSTER_SPLIT").one()
    assert (audit.target_entity_type, audit.target_entity_id) == ("candidate_clusters", str(cluster.id))
    assert audit.actor_id == approver.id
    assert audit.event_hash == generate_event_hash(
        audit.previous_event_hash, audit.event_type, audit.action, audit.target_entity_type,
        audit.target_entity_id, audit.created_at.isoformat(), audit.details_payload,
    )


def test_revoked_inactive_approver_rejected_403(client, db_session, safety_actors):
    """Fix 4: User có status=REVOKED, is_active=False bị từ chối 403 dù cầm JWT hợp lệ."""
    task_id = safety_actors["task_id"]
    p_res = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=safety_actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Proposal before revoked approver test.",
        },
    )
    assert p_res.status_code == 200, p_res.text

    a_res = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=safety_actors["revoked_approver_headers"],
        json={"task_id": task_id, "action": "APPROVE"},
    )
    assert a_res.status_code == 403, a_res.text
    assert db_session.query(ReviewDecision).count() == 0
    _assert_no_identity_activation(db_session)


def test_blocked_conflict_blocks_duplicate_and_stale_evidence_blocked_409(
    client, db_session, safety_actors
):
    """Fix 5 & 6: Pair có same_entity_blocked / blocks_same_entity chặn DUPLICATE (409) và chặn stale evidence (409)."""
    task_id = safety_actors["task_id"]
    pair = db_session.query(CandidatePair).filter_by(id=safety_actors["pair_id"]).one()
    pair.same_entity_blocked = True
    pair.version = 1
    db_session.add(
        CandidatePairEvidence(
            candidate_pair_id=pair.id,
            rule_name="RULE_CONFLICT_DETECTION",
            field_name="parent_branch_relationship",
            similarity_score=0.0,
            evidence_direction="NEGATIVE",
            evidence_weight=0.0,
            blocks_same_entity=True,
            explanation="Company vs Branch conflict",
        )
    )
    db_session.commit()

    # Fix 5: Không cho phép proposal DUPLICATE trên pair có conflict chặn gộp
    blocked_prop = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=safety_actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Proposing duplicate despite blocked conflict.",
        },
    )
    assert blocked_prop.status_code == 409, blocked_prop.text

    # Fix 6: Trên pair không bị block, nếu candidate/evidence thay đổi sau proposal -> adjudicate phải trả 409
    pair.same_entity_blocked = False
    ev_row = (
        db_session.query(CandidatePairEvidence)
        .filter_by(candidate_pair_id=pair.id, field_name="parent_branch_relationship")
        .one()
    )
    ev_row.blocks_same_entity = False
    ev_row.evidence_direction = "NEUTRAL"
    db_session.commit()

    p_res = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=safety_actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Proposal on safe pair before version bump.",
        },
    )
    assert p_res.status_code == 200, p_res.text

    pair.version = 2
    db_session.commit()

    a_res = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=safety_actors["approver_headers"],
        json={"task_id": task_id, "action": "APPROVE"},
    )
    assert a_res.status_code == 409, a_res.text
    assert db_session.query(ReviewDecision).count() == 0
    _assert_no_identity_activation(db_session)
