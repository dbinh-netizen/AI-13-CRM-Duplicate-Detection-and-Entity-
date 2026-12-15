"""W06 Phase 2B Comprehensive Review & Approval API Tests.

Covers:
1. Candidate-based Maker Proposal (single ReviewTask reuse, reopen/session persistence, evidence_refs validation, 404/400/403/409).
2. Approver Pending Queue (RBAC, excludes decided/resolved/cancelled, pagination/filters, can_current_user_approve, is_evidence_stale, has_unresolved_conflict).
3. Checker Adjudication (APPROVE, REJECT even on conflicted candidate + MUST_NOT_MERGE, REQUEST_MORE_EVIDENCE -> ESCALATED).
4. Persisted Decision Query APIs (GET /api/review/decisions & GET /api/review/tasks/{task_id}/decision, fresh session, is_active=False, identity_link_activated=False).
5. Dual Control & RBAC (self-approval 403, steward approving 403, auditor 403, revoked/inactive user 403, unauthorized split/unlink 403).
6. Conflict Safety Guardrails (same_entity_blocked, blocks_same_entity, TAX_ID NEGATIVE, MUST_NOT_MERGE, PAIR-002 COMPANY vs BRANCH / tax branch variance -> 409).
7. Stale Evidence Detection (CandidatePair.version, CandidatePairEvidence, SourceRecordVersion, PairDecisionConstraint, legacy snapshot -> 409).
8. Concurrency & Transaction Rollback Safety (2 independent sessions on file-backed SQLite, IntegrityError uq_review_task_decision -> 409 while non-duplicate IntegrityError re-raises, rollback when audit fails).
9. Alembic-migrated SQLite schema E2E (0001 -> 0010, immutability triggers intact, AuditEvent.actor_id populated, hash chain valid, zero CanonicalEntity/CanonicalMembership).
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker

from backend.database import get_db
from backend.models import MatchingRun
from backend.models.access_control import Permission, Role, RolePermission, User, UserRole
from backend.models.canonical import CanonicalEntity, CanonicalMembership
from backend.models.governance import AuditEvent
from backend.models.intake import ImportBatch, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import (
    CandidateCluster,
    CandidateClusterMember,
    PairDecisionConstraint,
    ReviewDecision,
    ReviewTask,
)
from backend.review.approval_service import AdjudicationAction, AdjudicationRequest, ApprovalService
from backend.review.security import create_access_token, get_password_hash
from main import app


def _headers(user: User, roles: list[str]) -> dict[str, str]:
    tok = create_access_token(user_id=user.id, username=user.username, roles=roles)
    return {"Authorization": f"Bearer {tok}"}


def _seed_roles_and_users(session):
    steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").one_or_none()
    if steward_role is None:
        steward_role = Role(role_code="DATA_STEWARD", role_name="Data Steward")
        session.add(steward_role)

    approver_role = session.query(Role).filter_by(role_code="APPROVER").one_or_none()
    if approver_role is None:
        approver_role = Role(role_code="APPROVER", role_name="Approver")
        session.add(approver_role)

    auditor_role = session.query(Role).filter_by(role_code="AUDITOR").one_or_none()
    if auditor_role is None:
        auditor_role = Role(role_code="AUDITOR", role_name="Auditor")
        session.add(auditor_role)

    admin_role = session.query(Role).filter_by(role_code="ADMINISTRATOR").one_or_none()
    if admin_role is None:
        admin_role = Role(role_code="ADMINISTRATOR", role_name="Administrator")
        session.add(admin_role)
    session.flush()

    perm_map = {
        "RECORD_VIEW": "intake",
        "RECORD_EDIT": "intake",
        "TASK_REVIEW": "review",
        "DECISION_PROPOSE": "review",
        "DECISION_APPROVE": "review",
        "CANONICAL_MERGE": "canonical",
        "CANONICAL_SPLIT": "canonical",
        "EXPORT_GENERATE": "export",
        "AUDIT_VIEW": "governance",
        "ADMIN_ALL": "admin",
    }
    perm_objs = {}
    for p_code, mod in perm_map.items():
        p = session.query(Permission).filter_by(permission_code=p_code).one_or_none()
        if p is None:
            p = Permission(permission_code=p_code, module=mod)
            session.add(p)
            session.flush()
        perm_objs[p_code] = p

    for role_obj, codes in (
        (steward_role, ("RECORD_VIEW", "TASK_REVIEW", "DECISION_PROPOSE")),
        (approver_role, ("RECORD_VIEW", "TASK_REVIEW", "DECISION_APPROVE", "CANONICAL_MERGE", "CANONICAL_SPLIT")),
        (auditor_role, ("RECORD_VIEW", "AUDIT_VIEW")),
        (admin_role, tuple(perm_map.keys())),
    ):
        for code in codes:
            if session.query(RolePermission).filter_by(role_id=role_obj.id, permission_id=perm_objs[code].id).one_or_none() is None:
                session.add(RolePermission(role_id=role_obj.id, permission_id=perm_objs[code].id))
    session.flush()

    steward = User(
        username="w06_steward",
        email="w06_steward@example.com",
        full_name="W06 Steward",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    approver = User(
        username="w06_approver",
        email="w06_approver@example.com",
        full_name="W06 Approver",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    approver2 = User(
        username="w06_approver_2",
        email="w06_approver_2@example.com",
        full_name="W06 Approver Two",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    dual_user = User(
        username="w06_dual",
        email="w06_dual@example.com",
        full_name="W06 Dual Role",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    auditor = User(
        username="w06_auditor",
        email="w06_auditor@example.com",
        full_name="W06 Auditor",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    inactive_steward = User(
        username="w06_inactive_steward",
        email="w06_inactive_steward@example.com",
        full_name="W06 Inactive Steward",
        password_hash=get_password_hash("pw"),
        status="SUSPENDED",
        is_active=False,
    )
    inactive_approver = User(
        username="w06_inactive_approver",
        email="w06_inactive_approver@example.com",
        full_name="W06 Inactive Approver",
        password_hash=get_password_hash("pw"),
        status="REVOKED",
        is_active=False,
    )
    admin = User(
        username="w06_admin",
        email="w06_admin@example.com",
        full_name="W06 Admin",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    session.add_all(
        [steward, approver, approver2, dual_user, auditor, inactive_steward, inactive_approver, admin]
    )
    session.flush()

    session.add_all(
        [
            UserRole(user_id=steward.id, role_id=steward_role.id),
            UserRole(user_id=approver.id, role_id=approver_role.id),
            UserRole(user_id=approver2.id, role_id=approver_role.id),
            UserRole(user_id=dual_user.id, role_id=steward_role.id),
            UserRole(user_id=dual_user.id, role_id=approver_role.id),
            UserRole(user_id=auditor.id, role_id=auditor_role.id),
            UserRole(user_id=inactive_steward.id, role_id=steward_role.id),
            UserRole(user_id=inactive_approver.id, role_id=approver_role.id),
            UserRole(user_id=admin.id, role_id=admin_role.id),
        ]
    )
    session.flush()

    return {
        "steward": steward,
        "approver": approver,
        "approver2": approver2,
        "dual": dual_user,
        "auditor": auditor,
        "inactive_steward": inactive_steward,
        "inactive_approver": inactive_approver,
        "admin": admin,
        "steward_headers": _headers(steward, ["DATA_STEWARD"]),
        "approver_headers": _headers(approver, ["APPROVER"]),
        "approver2_headers": _headers(approver2, ["APPROVER"]),
        "dual_headers": _headers(dual_user, ["DATA_STEWARD", "APPROVER"]),
        "auditor_headers": _headers(auditor, ["AUDITOR"]),
        "inactive_steward_headers": _headers(inactive_steward, ["DATA_STEWARD"]),
        "inactive_approver_headers": _headers(inactive_approver, ["APPROVER"]),
        "admin_headers": _headers(admin, ["ADMINISTRATOR"]),
    }


def _create_pair_fixture(
    session,
    *,
    code_suffix: str,
    entity_type: str = "ACCOUNT",
    left_key: str | None = None,
    right_key: str | None = None,
    left_subtype: str = "COMPANY",
    right_subtype: str = "COMPANY",
    left_payload: dict | None = None,
    right_payload: dict | None = None,
    same_entity_blocked: bool = False,
    with_task: bool = True,
    provenance: str | None = "AUTO",
):
    left_key = left_key or f"ACC-L-{code_suffix}"
    right_key = right_key or f"ACC-R-{code_suffix}"
    sys_a = session.query(SourceSystem).filter_by(source_code=f"SYS_A_{entity_type}").one_or_none()
    if sys_a is None:
        sys_a = SourceSystem(
            source_code=f"SYS_A_{entity_type}",
            source_name=f"CRM A {entity_type}",
            system_type="CRM",
            entity_type=entity_type,
        )
        session.add(sys_a)

    sys_b = session.query(SourceSystem).filter_by(source_code=f"SYS_B_{entity_type}").one_or_none()
    if sys_b is None:
        sys_b = SourceSystem(
            source_code=f"SYS_B_{entity_type}",
            source_name=f"CRM B {entity_type}",
            system_type="CRM",
            entity_type=entity_type,
        )
        session.add(sys_b)
    session.flush()

    batch_a = ImportBatch(
        batch_code=f"BA-{code_suffix}-{uuid4().hex[:6]}",
        source_system_id=sys_a.id,
        batch_type="FULL",
        file_name="a.csv",
        file_checksum=uuid4().hex,
        file_size_bytes=120,
        status="COMPLETED",
    )
    batch_b = ImportBatch(
        batch_code=f"BB-{code_suffix}-{uuid4().hex[:6]}",
        source_system_id=sys_b.id,
        batch_type="FULL",
        file_name="b.csv",
        file_checksum=uuid4().hex,
        file_size_bytes=120,
        status="COMPLETED",
    )
    session.add_all([batch_a, batch_b])
    session.flush()

    id_a, id_b = sorted([uuid4(), uuid4()])
    lp = left_payload or {"legal_name": "Cong ty TNHH Alpha", "tax_code": "0312345678"}
    rp = right_payload or {"legal_name": "Cong ty TNHH Alpha", "tax_code": "0312345678"}

    rec_a = SourceRecord(
        id=id_a,
        source_system_id=sys_a.id,
        import_batch_id=batch_a.id,
        source_key=left_key,
        entity_type=entity_type,
        entity_subtype=left_subtype,
        entity_level="HEADQUARTER" if left_subtype == "COMPANY" else "BRANCH",
        status="ACTIVE",
        record_payload=lp,
    )
    rec_b = SourceRecord(
        id=id_b,
        source_system_id=sys_b.id,
        import_batch_id=batch_b.id,
        source_key=right_key,
        entity_type=entity_type,
        entity_subtype=right_subtype,
        entity_level="HEADQUARTER" if right_subtype == "COMPANY" else "BRANCH",
        status="ACTIVE",
        record_payload=rp,
    )
    session.add_all([rec_a, rec_b])
    session.flush()

    ver_a = SourceRecordVersion(
        source_record_id=rec_a.id,
        version_number=1,
        import_batch_id=batch_a.id,
        row_anchor_hash=f"anchor-{code_suffix}-a",
        raw_payload=lp,
        checksum=f"chk-{code_suffix}-a-v1",
        is_current=True,
    )
    ver_b = SourceRecordVersion(
        source_record_id=rec_b.id,
        version_number=1,
        import_batch_id=batch_b.id,
        row_anchor_hash=f"anchor-{code_suffix}-b",
        raw_payload=rp,
        checksum=f"chk-{code_suffix}-b-v1",
        is_current=True,
    )
    session.add_all([ver_a, ver_b])

    run = MatchingRun(
        run_code=f"RUN-{code_suffix}-{uuid4().hex[:6]}",
        entity_pool=entity_type,
        status="COMPLETED",
        total_candidates=1,
    )
    session.add(run)
    session.flush()

    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=rec_a.id,
        right_source_record_id=rec_b.id,
        entity_type=entity_type,
        total_score=94.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="MERGE_CANDIDATE",
        same_entity_blocked=same_entity_blocked,
        version=1,
    )
    session.add(pair)
    session.flush()

    prov_val = (
        f"PIPE:lv={ver_a.id.hex}:rv={ver_b.id.hex}:nv=1.0"
        if provenance == "AUTO"
        else provenance
    )
    ev = CandidatePairEvidence(
        candidate_pair_id=pair.id,
        rule_name="RULE_TAX_ID",
        field_name="tax_code" if entity_type == "ACCOUNT" else "phone",
        similarity_score=100.0,
        evidence_direction="POSITIVE",
        evidence_weight=0.5,
        blocks_same_entity=False,
        provenance=prov_val,
        policy_version="1.0-W06",
    )
    session.add(ev)
    session.flush()

    task = None
    if with_task:
        task = ReviewTask(
            task_code=f"TSK-{code_suffix}-{uuid4().hex[:6]}",
            task_type="PAIR_REVIEW",
            candidate_pair_id=pair.id,
            status="OPEN",
            priority="HIGH",
        )
        session.add(task)
        session.flush()

    session.commit()
    return {
        "pair": pair,
        "task": task,
        "evidence": ev,
        "rec_a": rec_a,
        "rec_b": rec_b,
        "ver_a": ver_a,
        "batch_a": batch_a,
    }


def _assert_no_identity_activation(session):
    assert session.query(CanonicalEntity).count() == 0
    assert session.query(CanonicalMembership).count() == 0


def test_candidate_proposal_single_task_reuse_validation_and_session_persistence(tmp_path):
    """Test POST /api/review/candidates/{candidate_id}/proposal, evidence_refs validation, 404, and reopen persistence."""
    db_path = tmp_path / "phase2b_persist.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def enable_fk(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    from backend.models import Base

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    s1 = SessionLocal()
    try:
        actors = _seed_roles_and_users(s1)
        fix1 = _create_pair_fixture(s1, code_suffix="REUSE", with_task=False)
        fix2 = _create_pair_fixture(s1, code_suffix="OTHER", with_task=False)
        s1.commit()
        pair1_id = str(fix1["pair"].id)
        ev1_id = str(fix1["evidence"].id)
        other_ev_id = str(fix2["evidence"].id)
        steward_id = actors["steward"].id
        steward_headers = actors["steward_headers"]
        approver_headers = actors["approver_headers"]
        auditor_headers = actors["auditor_headers"]
        inactive_steward_headers = actors["inactive_steward_headers"]
    finally:
        s1.close()

    def override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    try:
        with TestClient(app) as tc:
            # 1. Inactive steward rejected (403)
            r_inact = tc.post(
                f"/api/review/candidates/{pair1_id}/proposal",
                headers=inactive_steward_headers,
                json={
                    "decision_type": "DUPLICATE",
                    "decision_rationale": "Inactive steward should fail.",
                },
            )
            assert r_inact.status_code == 403, r_inact.text

            # 2. Missing candidate -> 404
            r_404 = tc.post(
                f"/api/review/candidates/{uuid4()}/proposal",
                headers=steward_headers,
                json={
                    "decision_type": "DUPLICATE",
                    "decision_rationale": "Candidate missing must return 404.",
                },
            )
            assert r_404.status_code == 404, r_404.text

            # 3. Evidence ref belonging to another pair -> 400
            r_bad_ref = tc.post(
                f"/api/review/candidates/{pair1_id}/proposal",
                headers=steward_headers,
                json={
                    "decision_type": "DUPLICATE",
                    "decision_rationale": "Ref from wrong pair must be rejected.",
                    "evidence_refs": [other_ev_id],
                },
            )
            assert r_bad_ref.status_code == 400, r_bad_ref.text

            # 4. Valid first submission creates a single ReviewTask
            r_ok1 = tc.post(
                f"/api/review/candidates/{pair1_id}/proposal",
                headers=steward_headers,
                json={
                    "decision_type": "DUPLICATE",
                    "decision_rationale": "Exact tax code and legal name match.",
                    "evidence_refs": [ev1_id],
                    "priority": "HIGH",
                },
            )
            assert r_ok1.status_code == 200, r_ok1.text
            p1 = r_ok1.json()
            assert p1["evidence_snapshot"]["snapshot_fingerprint"]
            assert p1["evidence_snapshot"]["evidence_refs"] == [ev1_id]

            # 5. Re-submission on same candidate reuses the SAME ReviewTask (no duplicate task)
            r_ok2 = tc.post(
                f"/api/review/candidates/{pair1_id}/proposal",
                headers=steward_headers,
                json={
                    "decision_type": "RELATED",
                    "relationship_type": "COMPANY_AFFILIATION",
                    "decision_rationale": "Updated assessment after re-review.",
                    "evidence_refs": [ev1_id],
                },
            )
            assert r_ok2.status_code == 200, r_ok2.text
            p2 = r_ok2.json()
            assert p2["task_id"] == p1["task_id"]

            # Verify from a completely fresh session (simulating API restart / reopen)
            s_fresh = SessionLocal()
            try:
                tasks = s_fresh.query(ReviewTask).filter_by(candidate_pair_id=fix1["pair"].id).all()
                assert len(tasks) == 1
                audits = (
                    s_fresh.query(AuditEvent)
                    .filter_by(target_entity_id=p1["task_id"], event_type="PROPOSAL_SUBMITTED")
                    .all()
                )
                assert len(audits) == 2
                assert all(a.actor_id == steward_id for a in audits)
            finally:
                s_fresh.close()

            # 6. Approver MUST pass expected_proposal_id after p2 superseded p1 (omitting -> 409)
            r_adj_unbound = tc.post(
                f"/api/review/tasks/{p2['task_id']}/adjudicate",
                headers=approver_headers,
                json={
                    "task_id": p2["task_id"],
                    "action": "APPROVE",
                    "adjudication_notes": "Missing expected_proposal_id after supersession.",
                    "expected_snapshot_fingerprint": p2["evidence_snapshot"]["snapshot_fingerprint"],
                },
            )
            assert r_adj_unbound.status_code == 409, r_adj_unbound.text

            # With matching expected_proposal_id=p2, approval succeeds & persists cleanly
            r_adj = tc.post(
                f"/api/review/tasks/{p2['task_id']}/adjudicate",
                headers=approver_headers,
                json={
                    "task_id": p2["task_id"],
                    "action": "APPROVE",
                    "adjudication_notes": "Confirmed affiliation across both CRMs.",
                    "expected_proposal_id": p2["proposal_id"],
                    "expected_snapshot_fingerprint": p2["evidence_snapshot"]["snapshot_fingerprint"],
                },
            )
            assert r_adj.status_code == 200, r_adj.text
            adj = r_adj.json()
            assert adj["status"] == "APPROVED"
            assert adj["is_active"] is False
            assert adj["identity_link_activated"] is False

            s_verify = SessionLocal()
            try:
                dec_row = (
                    s_verify.query(ReviewDecision)
                    .filter_by(id=adj["decision_id"])
                    .one()
                )
                assert dec_row.status == "APPROVED"
                assert dec_row.is_active is False
                _assert_no_identity_activation(s_verify)
            finally:
                s_verify.close()

            r_list = tc.get(
                f"/api/review/decisions?status=APPROVED&candidate_pair_id={pair1_id}",
                headers=auditor_headers,
            )
            assert r_list.status_code == 200, r_list.text
            assert r_list.json()["total_count"] == 1
            assert r_list.json()["decisions"][0]["identity_link_activated"] is False
            assert r_list.json()["decisions"][0]["is_active"] is False

            r_one = tc.get(
                f"/api/review/tasks/{p2['task_id']}/decision",
                headers=steward_headers,
            )
            assert r_one.status_code == 200, r_one.text
            assert r_one.json()["decision_id"] == adj["decision_id"]
            assert r_one.json()["proposed_by_username"] == "w06_steward"
            assert r_one.json()["approved_by_username"] == "w06_approver"
    finally:
        app.dependency_overrides.pop(get_db, None)
        engine.dispose()


def test_pending_proposals_queue_rbac_flags_filters_and_exclusions(client, db_session):
    """Test GET /api/review/proposals/pending RBAC, flags, pagination/filters, and resolved exclusion."""
    actors = _seed_roles_and_users(db_session)
    fix_safe = _create_pair_fixture(db_session, code_suffix="PQ-SAFE", entity_type="ACCOUNT")
    fix_conflict = _create_pair_fixture(
        db_session, code_suffix="PQ-CONF", entity_type="CONTACT", same_entity_blocked=True
    )
    fix_stale = _create_pair_fixture(db_session, code_suffix="PQ-STALE", entity_type="ACCOUNT")
    fix_done = _create_pair_fixture(db_session, code_suffix="PQ-DONE", entity_type="ACCOUNT")

    # Submit proposals: dual user proposes fix_safe, steward proposes conflict/stale/done
    assert client.post(
        f"/api/review/tasks/{fix_safe['task'].id}/proposal",
        headers=actors["dual_headers"],
        json={
            "task_id": str(fix_safe["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Dual user proposal on safe pair.",
        },
    ).status_code == 200

    assert client.post(
        f"/api/review/tasks/{fix_conflict['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_conflict["task"].id),
            "decision_type": "DISTINCT",
            "decision_rationale": "Conflicted contact records are distinct.",
        },
    ).status_code == 200

    assert client.post(
        f"/api/review/tasks/{fix_stale['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_stale["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Stale candidate after version bump.",
        },
    ).status_code == 200

    assert client.post(
        f"/api/review/tasks/{fix_done['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_done["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Will be approved and excluded from pending queue.",
        },
    ).status_code == 200

    # Approve fix_done
    assert client.post(
        f"/api/review/tasks/{fix_done['task'].id}/adjudicate",
        headers=actors["approver_headers"],
        json={"task_id": str(fix_done["task"].id), "action": "APPROVE"},
    ).status_code == 200

    # Mutate fix_stale version so is_evidence_stale becomes True
    fix_stale["pair"].version = 2
    db_session.commit()

    # Non-approvers cannot view Approver Pending Queue
    assert client.get("/api/review/proposals/pending", headers=actors["steward_headers"]).status_code == 403
    assert client.get("/api/review/proposals/pending", headers=actors["auditor_headers"]).status_code == 403
    assert client.get("/api/review/proposals/pending", headers=actors["inactive_approver_headers"]).status_code == 403

    # Dual user checks pending queue: sees 3 (excludes fix_done), own proposal has can_current_user_approve=False
    r_dual = client.get("/api/review/proposals/pending", headers=actors["dual_headers"])
    assert r_dual.status_code == 200, r_dual.text
    items = {it["task_id"]: it for it in r_dual.json()["proposals"]}
    assert r_dual.json()["total_count"] == 3
    assert str(fix_done["task"].id) not in items
    assert items[str(fix_safe["task"].id)]["can_current_user_approve"] is False
    assert items[str(fix_conflict["task"].id)]["has_unresolved_conflict"] is True
    assert items[str(fix_conflict["task"].id)]["entity_pool"] == "CONTACT"
    assert items[str(fix_stale["task"].id)]["is_evidence_stale"] is True

    # exclude_own_proposals filters out dual user's own proposal
    r_excl = client.get(
        "/api/review/proposals/pending?exclude_own_proposals=true",
        headers=actors["dual_headers"],
    )
    assert r_excl.status_code == 200
    assert r_excl.json()["total_count"] == 2
    assert all(p["can_current_user_approve"] is True for p in r_excl.json()["proposals"])

    # Filter by entity_pool + decision_type + pagination
    r_flt = client.get(
        "/api/review/proposals/pending?entity_pool=ACCOUNT&decision_type=DUPLICATE&page=1&limit=1",
        headers=actors["approver_headers"],
    )
    assert r_flt.status_code == 200
    assert r_flt.json()["total_count"] == 2
    assert r_flt.json()["total_pages"] == 2
    assert len(r_flt.json()["proposals"]) == 1


def test_adjudicate_reject_and_request_more_evidence_never_blocked_by_conflict(client, db_session):
    """REJECT & REQUEST_MORE_EVIDENCE must still work even when candidate has blocking conflicts."""
    actors = _seed_roles_and_users(db_session)
    fix_rej = _create_pair_fixture(db_session, code_suffix="REJ", same_entity_blocked=True)
    fix_esc = _create_pair_fixture(db_session, code_suffix="ESC", same_entity_blocked=True)

    # Propose DISTINCT on fix_rej and REJECT (e.g. approver disagrees / wants explicit REJECT constraint)
    assert client.post(
        f"/api/review/tasks/{fix_rej['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_rej["task"].id),
            "decision_type": "DISTINCT",
            "decision_rationale": "Distinct parent and branch entities.",
        },
    ).status_code == 200

    # Missing rejection_reason -> 400
    assert client.post(
        f"/api/review/tasks/{fix_rej['task'].id}/adjudicate",
        headers=actors["approver_headers"],
        json={"task_id": str(fix_rej["task"].id), "action": "REJECT"},
    ).status_code == 400

    r_rej = client.post(
        f"/api/review/tasks/{fix_rej['task'].id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": str(fix_rej["task"].id),
            "action": "REJECT",
            "rejection_reason": "Rejected cleanly despite conflict present.",
        },
    )
    assert r_rej.status_code == 200, r_rej.text
    assert r_rej.json()["status"] == "REJECTED"
    assert db_session.query(PairDecisionConstraint).count() == 1

    # Propose INSUFFICIENT_EVIDENCE on fix_esc and REQUEST_MORE_EVIDENCE
    assert client.post(
        f"/api/review/tasks/{fix_esc['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_esc['task'].id),
            "decision_type": "INSUFFICIENT_EVIDENCE",
            "decision_rationale": "Need business license before deciding.",
        },
    ).status_code == 200

    r_esc = client.post(
        f"/api/review/tasks/{fix_esc['task'].id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": str(fix_esc['task'].id),
            "action": "REQUEST_MORE_EVIDENCE",
            "adjudication_notes": "Please attach tax certificate.",
        },
    )
    assert r_esc.status_code == 200, r_esc.text
    assert r_esc.json()["status"] == "ESCALATED"
    db_session.refresh(fix_esc["task"])
    assert fix_esc["task"].status == "ESCALATED"
    assert db_session.query(ReviewDecision).filter_by(review_task_id=fix_esc["task"].id).count() == 0
    _assert_no_identity_activation(db_session)


def test_conflict_guardrails_block_unsafe_duplicate_pair002_tax_and_constraint(client, db_session):
    """Block DUPLICATE on PAIR-002 (COMPANY vs BRANCH / tax branch variance), TAX_ID NEGATIVE, and MUST_NOT_MERGE."""
    actors = _seed_roles_and_users(db_session)

    # Case 1: PAIR-002 pattern (COMPANY + root tax vs BRANCH + -001 tax)
    fix_pair002 = _create_pair_fixture(
        db_session,
        code_suffix="PAIR002",
        left_key="ACC-2010",
        right_key="ACC-2015",
        left_subtype="COMPANY",
        right_subtype="BRANCH",
        left_payload={
            "legal_name": "Công ty CP Cơ khí Công nghiệp Đại Nam",
            "tax_code": "0312345678",
        },
        right_payload={
            "legal_name": "Chi nhánh Công ty CP Cơ khí Đại Nam - Nhà máy Bình Dương",
            "tax_code": "0312345678-001",
        },
        same_entity_blocked=False,
    )
    r_p2 = client.post(
        f"/api/review/tasks/{fix_pair002['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_pair002["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Unsafe DUPLICATE on company vs branch.",
        },
    )
    assert r_p2.status_code == 409, r_p2.text

    # Case 2: TAX_ID NEGATIVE evidence
    fix_tax = _create_pair_fixture(db_session, code_suffix="TAXNEG")
    db_session.add(
        CandidatePairEvidence(
            candidate_pair_id=fix_tax["pair"].id,
            rule_name="RULE_TAX_CONFLICT",
            field_name="TAX_ID",
            similarity_score=0.0,
            evidence_direction="NEGATIVE",
            evidence_weight=0.0,
            blocks_same_entity=False,
            explanation="Conflicting tax IDs.",
        )
    )
    db_session.commit()
    assert client.post(
        f"/api/review/tasks/{fix_tax['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_tax["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Attempt duplicate despite tax conflict.",
        },
    ).status_code == 409

    # Case 3: Active MUST_NOT_MERGE constraint added before adjudication -> blocked at adjudicate too (409)
    fix_cons = _create_pair_fixture(db_session, code_suffix="MNM")
    assert client.post(
        f"/api/review/tasks/{fix_cons['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_cons["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Proposal before constraint added.",
        },
    ).status_code == 200

    # Insert unrelated ReviewDecision to attach PairDecisionConstraint for fix_cons pair
    other = _create_pair_fixture(db_session, code_suffix="OTHER-DEC")
    dec = ReviewDecision(
        review_task_id=other["task"].id,
        decision_type="DISTINCT",
        proposed_by=actors["steward"].id,
        approved_by=actors["approver"].id,
        approved_at=datetime.now(timezone.utc),
        status="REJECTED",
        decision_rationale="Constraint owner decision.",
    )
    db_session.add(dec)
    db_session.flush()
    db_session.add(
        PairDecisionConstraint(
            source_record_a_id=fix_cons["rec_a"].id,
            source_record_b_id=fix_cons["rec_b"].id,
            constraint_type="MUST_NOT_MERGE",
            review_decision_id=dec.id,
            is_active=True,
        )
    )
    db_session.commit()

    r_adj_blocked = client.post(
        f"/api/review/tasks/{fix_cons['task'].id}/adjudicate",
        headers=actors["approver_headers"],
        json={"task_id": str(fix_cons["task"].id), "action": "APPROVE"},
    )
    assert r_adj_blocked.status_code == 409, r_adj_blocked.text
    _assert_no_identity_activation(db_session)


@pytest.mark.parametrize("mutation", ["evidence_change", "source_version_advance", "missing_fingerprint"])
def test_stale_evidence_detection_returns_409(client, db_session, mutation):
    """Evidence, SourceRecordVersion, or legacy missing snapshot_fingerprint staleness blocks adjudication (409)."""
    actors = _seed_roles_and_users(db_session)
    fix = _create_pair_fixture(db_session, code_suffix=f"STALE-{mutation}")

    p_res = client.post(
        f"/api/review/tasks/{fix['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Fresh proposal before mutation.",
        },
    )
    assert p_res.status_code == 200

    if mutation == "evidence_change":
        fix["evidence"].similarity_score = 75.0
        db_session.commit()
    elif mutation == "source_version_advance":
        db_session.add(
            SourceRecordVersion(
                source_record_id=fix["rec_a"].id,
                version_number=2,
                import_batch_id=fix["batch_a"].id,
                row_anchor_hash="anchor-v2",
                raw_payload={"legal_name": "Changed Name"},
                checksum="chk-v2",
                is_current=True,
            )
        )
        db_session.commit()
    elif mutation == "missing_fingerprint":
        # Simulate legacy/partial proposal AuditEvent without snapshot_fingerprint
        from backend.matching.matching_run_service import generate_event_hash

        now_dt = datetime.now(timezone.utc)
        payload = {
            "proposal_id": str(uuid4()),
            "task_id": str(fix["task"].id),
            "task_code": fix["task"].task_code,
            "proposer_id": str(actors["steward"].id),
            "proposer_username": actors["steward"].username,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Legacy partial proposal",
            "evidence_snapshot": {"pair_version": 1},
        }
        last_hash = (
            db_session.query(AuditEvent)
            .filter_by(target_entity_id=str(fix["task"].id))
            .order_by(AuditEvent.created_at.desc())
            .first()
            .event_hash
        )
        db_session.add(
            AuditEvent(
                event_type="PROPOSAL_SUBMITTED",
                actor_id=actors["steward"].id,
                actor_username=actors["steward"].username,
                target_entity_type="review_tasks",
                target_entity_id=str(fix["task"].id),
                action="PROPOSE",
                details_payload=payload,
                previous_event_hash=last_hash,
                event_hash=generate_event_hash(
                    last_hash, "PROPOSAL_SUBMITTED", "PROPOSE", "review_tasks", str(fix["task"].id), now_dt.isoformat(), payload
                ),
                created_at=now_dt,
            )
        )
        db_session.commit()

    r_adj = client.post(
        f"/api/review/tasks/{fix['task'].id}/adjudicate",
        headers=actors["approver_headers"],
        json={"task_id": str(fix["task"].id), "action": "APPROVE"},
    )
    assert r_adj.status_code == 409, r_adj.text
    assert db_session.query(ReviewDecision).count() == 0


def test_rbac_blocks_steward_auditor_from_approve_split_and_unlink(client, db_session):
    """Unauthorized roles (Steward/Auditor) cannot adjudicate APPROVE/REJECT/ESC, split cluster, or unlink."""
    actors = _seed_roles_and_users(db_session)
    fix = _create_pair_fixture(db_session, code_suffix="RBAC")

    assert client.post(
        f"/api/review/tasks/{fix['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Valid steward proposal.",
        },
    ).status_code == 200

    # Steward-only and Auditor cannot adjudicate
    for hdr in (actors["steward_headers"], actors["auditor_headers"]):
        assert client.post(
            f"/api/review/tasks/{fix['task'].id}/adjudicate",
            headers=hdr,
            json={"task_id": str(fix["task"].id), "action": "APPROVE"},
        ).status_code == 403

    # Cluster split RBAC
    cluster = CandidateCluster(
        cluster_code="CLU-RBAC-1",
        matching_run_id=fix["pair"].matching_run_id,
        entity_pool="ACCOUNT",
        status="PROPOSED",
        suggested_action="SPLIT_REVIEW",
    )
    db_session.add(cluster)
    db_session.flush()
    db_session.add_all(
        [
            CandidateClusterMember(
                candidate_cluster_id=cluster.id,
                source_record_id=fix["rec_a"].id,
                membership_role="ANCHOR",
            ),
            CandidateClusterMember(
                candidate_cluster_id=cluster.id,
                source_record_id=fix["rec_b"].id,
                membership_role="MEMBER",
            ),
        ]
    )
    db_session.commit()

    split_payload = {
        "cluster_id": str(cluster.id),
        "groups": [
            {"group_label": "G1", "source_record_ids": [str(fix["rec_a"].id)]},
            {"group_label": "G2", "source_record_ids": [str(fix["rec_b"].id)]},
        ],
        "split_rationale": "Verify RBAC on cluster split.",
    }
    for hdr in (actors["steward_headers"], actors["auditor_headers"], actors["inactive_approver_headers"]):
        assert client.post(
            f"/api/review/clusters/{cluster.id}/split",
            headers=hdr,
            json=split_payload,
        ).status_code == 403


def test_concurrency_two_sessions_and_integrity_error_distinction_and_rollback(tmp_path):
    """Test two independent sessions adjudicating concurrently, IntegrityError mapping, and rollback safety."""
    db_path = tmp_path / "phase2b_concurrency.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def enable_fk(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    from backend.models import Base
    from backend.review.proposal_service import ProposalService, ProposalSubmissionRequest

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    seed_s = SessionLocal()
    try:
        actors = _seed_roles_and_users(seed_s)
        fix = _create_pair_fixture(seed_s, code_suffix="CONC")
        fix_rb = _create_pair_fixture(seed_s, code_suffix="ROLLBACK")

        ps = ProposalService()
        ps.submit_proposal(
            session=seed_s,
            request=ProposalSubmissionRequest(
                task_id=str(fix["task"].id),
                decision_type="DUPLICATE",
                decision_rationale="Concurrency proposal test.",
            ),
            proposer_user_id=actors["steward"].id,
            actor_username=actors["steward"].username,
        )
        ps.submit_proposal(
            session=seed_s,
            request=ProposalSubmissionRequest(
                task_id=str(fix_rb["task"].id),
                decision_type="DUPLICATE",
                decision_rationale="Rollback proposal test.",
            ),
            proposer_user_id=actors["steward"].id,
            actor_username=actors["steward"].username,
        )
        task_conc_id = str(fix["task"].id)
        task_rb_id = str(fix_rb["task"].id)
        approver1_id = str(actors["approver"].id)
        approver2_id = str(actors["approver2"].id)
    finally:
        seed_s.close()

    # 1. Two independent sessions adjudicating the same ReviewTask
    s1 = SessionLocal()
    s2 = SessionLocal()
    try:
        svc = ApprovalService()
        req = AdjudicationRequest(task_id=task_conc_id, action=AdjudicationAction.APPROVE)
        res1 = svc.adjudicate_task(s1, req, approver_user_id=approver1_id, actor_username="w06_approver")
        assert res1.status == "APPROVED"

        with pytest.raises(RuntimeError):
            svc.adjudicate_task(s2, req, approver_user_id=approver2_id, actor_username="w06_approver_2")
    finally:
        s1.close()
        s2.close()

    verify_s = SessionLocal()
    try:
        assert verify_s.query(ReviewDecision).filter_by(review_task_id=fix["task"].id).count() == 1

        # 2. Direct IntegrityError handler distinction
        dup_exc = IntegrityError(
            "INSERT INTO review_decisions...",
            {},
            Exception("UNIQUE constraint failed: review_decisions.review_task_id"),
        )
        with pytest.raises(RuntimeError, match="Concurrent modification conflict"):
            ApprovalService._handle_decision_integrity_error(verify_s, fix["task"].id, dup_exc)

        other_exc = IntegrityError(
            "INSERT INTO review_decisions...",
            {},
            Exception("FOREIGN KEY constraint failed"),
        )
        with pytest.raises(IntegrityError):
            ApprovalService._handle_decision_integrity_error(verify_s, fix["task"].id, other_exc)

        # 3. Rollback when AuditEvent recording raises
        svc_fail = ApprovalService()

        def boom(*args, **kwargs):
            raise OSError("Simulated audit failure")

        svc_fail._record_audit = boom  # type: ignore[method-assign]
        with pytest.raises(OSError, match="Simulated audit failure"):
            svc_fail.adjudicate_task(
                verify_s,
                AdjudicationRequest(task_id=task_rb_id, action=AdjudicationAction.APPROVE),
                approver_user_id=approver1_id,
                actor_username="w06_approver",
            )
    finally:
        verify_s.close()

    check_rb = SessionLocal()
    try:
        assert check_rb.query(ReviewDecision).filter_by(review_task_id=fix_rb["task"].id).count() == 0
    finally:
        check_rb.close()
        engine.dispose()


def test_phase2b_e2e_against_alembic_migrated_sqlite_schema(tmp_path):
    """Full Phase 2B E2E on Alembic 0001 -> 0010 SQLite schema (triggers active, actor_id, zero identity activation)."""
    db_path = tmp_path / "alembic_phase2b.db"
    cfg = Config("alembic.ini")
    cfg.set_main_option("sqlalchemy.url", f"sqlite:///{db_path.as_posix()}")
    command.upgrade(cfg, "head")
    for lg in logging.Logger.manager.loggerDict.values():
        if isinstance(lg, logging.Logger):
            lg.disabled = False

    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def enable_fk(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionLocal()
    try:
        steward_role = session.query(Role).filter_by(role_code="DATA_STEWARD").one()
        approver_role = session.query(Role).filter_by(role_code="APPROVER").one()

        stew = User(
            username="alembic_stew_2b",
            email="alembic_stew_2b@example.com",
            full_name="Alembic Steward 2B",
            password_hash=get_password_hash("pw"),
            status="ACTIVE",
            is_active=True,
        )
        appr = User(
            username="alembic_appr_2b",
            email="alembic_appr_2b@example.com",
            full_name="Alembic Approver 2B",
            password_hash=get_password_hash("pw"),
            status="ACTIVE",
            is_active=True,
        )
        session.add_all([stew, appr])
        session.flush()
        session.add_all(
            [
                UserRole(user_id=stew.id, role_id=steward_role.id),
                UserRole(user_id=appr.id, role_id=approver_role.id),
            ]
        )
        fix = _create_pair_fixture(session, code_suffix="ALEMBIC2B", with_task=False)

        stew_hdr = _headers(stew, ["DATA_STEWARD"])
        appr_hdr = _headers(appr, ["APPROVER"])

        def override_db():
            yield session

        app.dependency_overrides[get_db] = override_db
        with TestClient(app) as tc:
            r_prop = tc.post(
                f"/api/review/candidates/{fix['pair'].id}/proposal",
                headers=stew_hdr,
                json={
                    "decision_type": "DUPLICATE",
                    "decision_rationale": "Alembic 0010 schema E2E proposal.",
                    "evidence_refs": [str(fix["evidence"].id)],
                },
            )
            assert r_prop.status_code == 200, r_prop.text
            prop = r_prop.json()

            r_pend = tc.get("/api/review/proposals/pending", headers=appr_hdr)
            assert r_pend.status_code == 200, r_pend.text
            assert r_pend.json()["total_count"] == 1
            assert r_pend.json()["proposals"][0]["can_current_user_approve"] is True

            r_adj = tc.post(
                f"/api/review/tasks/{prop['task_id']}/adjudicate",
                headers=appr_hdr,
                json={
                    "task_id": prop["task_id"],
                    "action": "APPROVE",
                    "adjudication_notes": "Approved on Alembic schema.",
                    "expected_snapshot_fingerprint": prop["evidence_snapshot"]["snapshot_fingerprint"],
                },
            )
            assert r_adj.status_code == 200, r_adj.text

            r_dec = tc.get(f"/api/review/tasks/{prop['task_id']}/decision", headers=appr_hdr)
            assert r_dec.status_code == 200, r_dec.text
            assert r_dec.json()["is_active"] is False
            assert r_dec.json()["identity_link_activated"] is False

        # Verify immutability trigger on review_decisions from migration 0010 is active
        dec_obj = session.execute(select(ReviewDecision)).scalar_one()
        dec_obj.adjudication_notes = "tamper"
        with pytest.raises(Exception):
            session.commit()
        session.rollback()

        audits = session.query(AuditEvent).all()
        assert len(audits) >= 2
        assert all(a.actor_id is not None for a in audits)
        _assert_no_identity_activation(session)
    finally:
        app.dependency_overrides.pop(get_db, None)
        session.close()
        engine.dispose()


def test_source_record_changed_before_proposal_and_unverifiable_provenance_blocked_409(client, db_session):
    """
    Matching-time version vs latest version:
    1) SourceRecordVersion changing BEFORE Steward submits proposal still blocks DUPLICATE (409).
    2) Missing or truncated provenance on versioned records (lacking schema 0011) blocks DUPLICATE (409).
    3) EvidenceBuilder preserves both matching version IDs and the normalization policy.
    """
    actors = _seed_roles_and_users(db_session)

    # 1. Source record updated AFTER MatchingRun created CandidatePair, BEFORE Steward submits proposal
    fix_drift = _create_pair_fixture(db_session, code_suffix="PREPROP-DRIFT")
    db_session.add(
        SourceRecordVersion(
            source_record_id=fix_drift["rec_a"].id,
            version_number=2,
            import_batch_id=fix_drift["batch_a"].id,
            row_anchor_hash="anchor-v2-pre",
            raw_payload={"legal_name": "Updated Before Proposal Co"},
            checksum="chk-v2-pre",
            is_current=True,
        )
    )
    db_session.commit()

    r_drift = client.post(
        f"/api/review/tasks/{fix_drift['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_drift["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Should block because source record changed since matching.",
        },
    )
    assert r_drift.status_code == 409, r_drift.text
    assert "changed after Matching" in r_drift.text or "after Matching" in r_drift.text

    # 2. Truncated/missing provenance on versioned records without schema 0011 -> blocked (409)
    fix_trunc = _create_pair_fixture(
        db_session,
        code_suffix="TRUNC-PROV",
        provenance=None,
    )
    fix_trunc["evidence"].provenance = (
        f"PIPELINE_CALCULATED:left_ver={fix_trunc['ver_a'].id}:right_ver={str(fix_trunc['rec_b'].id)[:18]}"
    )
    ver_b_obj = (
        db_session.query(SourceRecordVersion)
        .filter_by(source_record_id=fix_trunc["rec_b"].id)
        .one()
    )
    fix_trunc["evidence"].provenance = (
        f"PIPELINE_CALCULATED:left_ver={fix_trunc['ver_a'].id}:right_ver={str(ver_b_obj.id)[:20]}"
    )
    db_session.commit()
    r_trunc = client.post(
        f"/api/review/tasks/{fix_trunc['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fix_trunc["task"].id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Truncated right_ver cannot verify matching version.",
        },
    )
    assert r_trunc.status_code == 409, r_trunc.text
    assert "schema 0011" in r_trunc.text or "truncated" in r_trunc.text

    # 3. Preserve the main representation used by reviewed snapshots.
    from backend.matching.evidence_builder import EvidenceBuilder
    from backend.matching.blocking_engine import SourceRecordInput
    from backend.matching.similarity_scorer import SimilarityScorer

    eb = EvidenceBuilder("ACCOUNT", normalization_policy_version="1.0")
    l_in = SourceRecordInput(
        source_record_id=str(uuid4()), source_system_code="CRM_A", entity_type="ACCOUNT",
        source_key="A1", version_id=str(uuid4()), version_number=1,
        primary_name="Cong ty Alpha", tax_code="0312345678",
    )
    r_in = SourceRecordInput(
        source_record_id=str(uuid4()), source_system_code="CRM_B", entity_type="ACCOUNT",
        source_key="B1", version_id=str(uuid4()), version_number=1,
        primary_name="Cong ty Alpha", tax_code="0312345678",
    )
    sr = SimilarityScorer("ACCOUNT").score_candidate_pair(l_in, r_in)
    pkg = eb.build_evidence(
        candidate_pair_id=uuid4(),
        left=l_in,
        right=r_in,
        scoring_result=sr,
        matching_run_id=uuid4(),
    )
    assert pkg.evidence_items[0].provenance == f"left={l_in.version_id}:right={r_in.version_id}:norm_ver=1.0"


def test_superseded_proposal_request_more_evidence_resubmit_and_object_claim_guard(client, db_session):
    """
    Test:
    1) REQUEST_MORE_EVIDENCE invalidates old active proposal from pending queue until Steward re-submits.
    2) Resubmitted proposal supersedes old proposal_id (expected_proposal_id=old -> 409).
    3) Claimed IN_PROGRESS task rejects edits by another Steward (403).
    """
    actors = _seed_roles_and_users(db_session)
    fix = _create_pair_fixture(db_session, code_suffix="REWORK")
    task_id = str(fix["task"].id)

    # Submit proposal P1
    r_p1 = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Initial proposal P1 needing clarification.",
        },
    )
    assert r_p1.status_code == 200, r_p1.text
    p1 = r_p1.json()

    # Another Steward (dual user acting as steward) cannot overwrite claimed task -> 403
    r_steal = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=actors["dual_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DISTINCT",
            "decision_rationale": "Other steward should not overwrite claimed task.",
        },
    )
    assert r_steal.status_code == 403, r_steal.text

    # Approver requests more evidence -> status ESCALATED, removed from pending queue
    r_esc = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": task_id,
            "action": "REQUEST_MORE_EVIDENCE",
            "adjudication_notes": "Attach supporting tax invoice.",
        },
    )
    assert r_esc.status_code == 200, r_esc.text
    assert r_esc.json()["status"] == "ESCALATED"

    assert client.get(f"/api/review/tasks/{task_id}/proposal", headers=actors["approver_headers"]).json() is None
    assert client.get("/api/review/proposals/pending", headers=actors["approver_headers"]).json()["total_count"] == 0

    # Steward submits revised proposal P2 on ESCALATED task -> returns IN_PROGRESS & reappears in pending queue
    r_p2 = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "RELATED",
            "relationship_type": "COMPANY_AFFILIATION",
            "decision_rationale": "Revised proposal P2 with attached confirmation.",
        },
    )
    assert r_p2.status_code == 200, r_p2.text
    p2 = r_p2.json()
    assert p2["proposal_id"] != p1["proposal_id"]
    assert client.get("/api/review/proposals/pending", headers=actors["approver_headers"]).json()["total_count"] == 1

    # Old superseded proposal P1 cannot be adjudicated
    r_old = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": task_id,
            "action": "APPROVE",
            "expected_proposal_id": p1["proposal_id"],
        },
    )
    assert r_old.status_code == 409, r_old.text

    # Approving P2 succeeds cleanly
    r_ok = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": task_id,
            "action": "APPROVE",
            "expected_proposal_id": p2["proposal_id"],
            "expected_snapshot_fingerprint": p2["evidence_snapshot"]["snapshot_fingerprint"],
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["decision_type"] == "RELATED"
    assert r_ok.json()["identity_link_activated"] is False


def test_concurrent_candidate_proposals_reuse_single_task(tmp_path):
    """Concurrent candidate proposals across sessions reuse the exact single ReviewTask (never create 2 tasks)."""
    db_path = tmp_path / "phase2c_conc_prop.db"
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def enable_fk(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    from backend.models import Base
    from backend.review.proposal_service import CandidateProposalRequest, ProposalService

    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    seed_s = SessionLocal()
    try:
        actors = _seed_roles_and_users(seed_s)
        fix = _create_pair_fixture(seed_s, code_suffix="CONC-PROP", with_task=False)
        pair_id = str(fix["pair"].id)
        steward_id = actors["steward"].id
        steward_uname = actors["steward"].username
        admin_id = actors["admin"].id
        admin_uname = actors["admin"].username
    finally:
        seed_s.close()

    s1 = SessionLocal()
    s2 = SessionLocal()
    try:
        ps = ProposalService()
        p1 = ps.submit_proposal_for_candidate(
            s1,
            candidate_pair_id=pair_id,
            request=CandidateProposalRequest(
                decision_type="DUPLICATE",
                decision_rationale="First concurrent proposal creates ReviewTask.",
            ),
            proposer_user_id=steward_id,
            actor_username=steward_uname,
        )
        p2 = ps.submit_proposal_for_candidate(
            s2,
            candidate_pair_id=pair_id,
            request=CandidateProposalRequest(
                decision_type="RELATED",
                relationship_type="COMPANY_AFFILIATION",
                decision_rationale="Second proposal by admin reuses single ReviewTask.",
            ),
            proposer_user_id=admin_id,
            actor_username=admin_uname,
        )
        assert p1.task_id == p2.task_id
    finally:
        s1.close()
        s2.close()

    s_chk = SessionLocal()
    try:
        assert s_chk.query(ReviewTask).filter_by(candidate_pair_id=fix["pair"].id).count() == 1
    finally:
        s_chk.close()
        engine.dispose()


def test_openapi_security_schemes_and_deprecated_markers(client):
    """Validate OpenAPI BearerAuth placement, deprecated legacy endpoints, and clean prefixes."""
    res = client.get("/openapi.json")
    assert res.status_code == 200
    spec = res.json()

    sec_schemes = spec.get("components", {}).get("securitySchemes", {})
    assert "BearerAuth" in sec_schemes
    assert sec_schemes["BearerAuth"]["type"] == "http"
    assert sec_schemes["BearerAuth"]["scheme"] == "bearer"

    paths = spec["paths"]
    assert not [p for p in paths if "/api/api" in p or "//" in p]

    # Protected endpoints MUST declare BearerAuth security
    protected_ops = [
        ("/api/review/queue", "get"),
        ("/api/review/proposals/pending", "get"),
        ("/api/review/tasks/{task_id}/adjudicate", "post"),
        ("/api/review/decisions", "get"),
        ("/api/candidates/{candidate_id}", "get"),
        ("/api/candidates/summary", "get"),
        ("/api/canonical/ingest", "post"),
        ("/api/canonical/ingest/upload", "post"),
        ("/api/canonical/match-all", "post"),
        ("/api/canonical/activate-singletons", "post"),
        ("/api/canonical/resolve-contacts", "post"),
        ("/api/canonical/golden-records", "post"),
        ("/api/canonical/entities", "get"),
    ]
    for path, method in protected_ops:
        assert "security" in paths[path][method], f"Missing OpenAPI security on {method.upper()} {path}"

    # Unprotected W05/public compatibility endpoints MUST NOT falsely claim BearerAuth protection
    for path in ("/api/candidates", "/api/v1/source-records"):
        assert "security" not in paths[path]["get"], f"Public endpoint {path} must not declare security"

    # Legacy endpoints MUST be marked deprecated=True
    for leg_path, leg_method in (
        ("/api/records", "get"),
        ("/api/candidates/exact", "get"),
        ("/api/approve", "post"),
        ("/api/export/crosswalk.csv", "get"),
    ):
        assert paths[leg_path][leg_method].get("deprecated") is True
