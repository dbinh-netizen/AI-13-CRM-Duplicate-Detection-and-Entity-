"""W07 Stage 3B.2 Canonical Activation API, Safety Guards, Idempotency & BUG-01 Tests.

Covers:
A. End-to-End: Steward Proposal -> Approver Approval (no canonical writes) ->
   Explicit Activation -> Canonical Registry Lookup / Mappings / Links / Provenance.
B. Security: 401 JWT, DB RBAC (CANONICAL_MERGE vs CANONICAL_SPLIT), role-permission mismatch,
   revoked permissions, stale JWT, proposer self-activation block, access_label fail-closed
   across direct records & affected target CanonicalEntity members (including ADMINISTRATOR).
C. Safety Guards: unapproved/rejected/deferred decisions, task not RESOLVED, decision not latest,
   missing ApprovedSnapshot/proposal lineage, stale version/fingerprint/evidence drift, MUST_NOT_MERGE,
   PAIR-002 conflicts, non-ACTIVE canonical entity, cross-entity merge, DISTINCT same-entity &
   persistence fail-closed, unsupported cluster, mixed entity pool.
D. Idempotency & Concurrency: REUSED retry parity (no duplicate audit/entity), partial & superseded
   state -> 409, multi-thread race on same decision & different decisions on same SourceRecord,
   mid-transaction / audit failure rollback.
E. BUG-01: placeholders (empty, whitespace, N/A, NULL, NIL, -, --, ---, .), case-insensitive,
   valid fallback, false-positive protection ('Công ty TNHH N/A Việt Nam', 'Nguyễn Văn Na', etc.),
   ACCOUNT & CONTACT, matching/preview no positive name evidence, immutable raw payload.
F. Regression: 6 GET Registry APIs read-only SQL capture, adjudicate still non-activating,
   fail-closed endpoints preserved, 0014 integrity constraints active.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.canonical.activation_service import CanonicalActivationService
from backend.canonical.intake_service import IntakeService
from backend.canonical.matching_pipeline_service import build_source_record_input
from backend.database import get_db
from backend.matching.similarity_scorer import AttributeStatus, SignalDirection, SimilarityScorer
from backend.models.access_control import Permission, Role, RolePermission, User, UserRole
from backend.models.canonical import CanonicalEntity, CanonicalMembership
from backend.models.governance import AuditEvent
from backend.models.intake import ImportBatch, MatchingRun, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import PairDecisionConstraint, ReviewDecision, ReviewTask
from backend.review.evidence_snapshot import build_pair_evidence_snapshot
from backend.review.security import create_access_token, get_password_hash
from backend.services.matcher import compare_pair
from backend.services.normalizer import enrich_normalized_fields
from backend.services.source_record_versioning import payload_checksum, save_version
from main import app


def _seed_rbac(session):
    roles = {}
    for code, name in (
        ("DATA_STEWARD", "Data Steward"),
        ("APPROVER", "Approver"),
        ("AUDITOR", "Auditor"),
        ("ADMINISTRATOR", "Administrator"),
        ("HELPER_EMPTY", "Helper Empty"),
    ):
        role = session.query(Role).filter_by(role_code=code).first()
        if role is None:
            role = Role(role_code=code, role_name=name)
            session.add(role)
            session.flush()
        roles[code] = role

    perms = {}
    for code, mod in (
        ("RECORD_VIEW", "intake"),
        ("RECORD_EDIT", "intake"),
        ("TASK_REVIEW", "review"),
        ("DECISION_PROPOSE", "review"),
        ("DECISION_APPROVE", "review"),
        ("CANONICAL_MERGE", "canonical"),
        ("CANONICAL_SPLIT", "canonical"),
        ("AUDIT_VIEW", "governance"),
        ("ADMIN_ALL", "admin"),
    ):
        perm = session.query(Permission).filter_by(permission_code=code).first()
        if perm is None:
            perm = Permission(permission_code=code, module=mod)
            session.add(perm)
            session.flush()
        perms[code] = perm

    role_perm_map = {
        "DATA_STEWARD": ("RECORD_VIEW", "TASK_REVIEW", "DECISION_PROPOSE"),
        "APPROVER": ("RECORD_VIEW", "TASK_REVIEW", "DECISION_APPROVE", "CANONICAL_MERGE", "CANONICAL_SPLIT"),
        "AUDITOR": ("RECORD_VIEW", "AUDIT_VIEW"),
        "ADMINISTRATOR": (
            "RECORD_VIEW",
            "RECORD_EDIT",
            "TASK_REVIEW",
            "DECISION_PROPOSE",
            "DECISION_APPROVE",
            "CANONICAL_MERGE",
            "CANONICAL_SPLIT",
            "AUDIT_VIEW",
            "ADMIN_ALL",
        ),
    }
    for role_code, perm_codes in role_perm_map.items():
        r_id = roles[role_code].id
        for p_code in perm_codes:
            p_id = perms[p_code].id
            if (
                session.query(RolePermission)
                .filter_by(role_id=r_id, permission_id=p_id)
                .first()
                is None
            ):
                session.add(RolePermission(role_id=r_id, permission_id=p_id))
    session.flush()
    return roles, perms


def _make_user(session, username: str, roles: list[Role], *, active: bool = True) -> User:
    u = User(
        username=username,
        email=f"{username}@example.com",
        full_name=username,
        password_hash=get_password_hash("pw-test-3b2"),
        status="ACTIVE" if active else "REVOKED",
        is_active=active,
    )
    session.add(u)
    session.flush()
    for role in roles:
        session.add(UserRole(user_id=u.id, role_id=role.id))
    session.flush()
    return u


def _hdr(user: User, role_codes: list[str], perm_codes: list[str] | None = None) -> dict[str, str]:
    tok = create_access_token(
        user_id=user.id,
        username=user.username,
        roles=role_codes,
        permissions=perm_codes or [],
    )
    return {"Authorization": f"Bearer {tok}"}


def _make_source_pair_task(
    session,
    *,
    tag: str,
    access_label_a: str = "internal_sales",
    access_label_b: str = "internal_sales",
    same_entity_blocked: bool = False,
    with_conflict_evidence: bool = False,
    entity_type_a: str = "ACCOUNT",
    entity_type_b: str = "ACCOUNT",
):
    now = datetime.now(timezone.utc)
    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").first()
    if sys_a is None:
        sys_a = SourceSystem(source_code="CRM_A", source_name="CRM A", system_type="CRM", entity_type="ACCOUNT", is_active=True)
        session.add(sys_a)
        session.flush()
    sys_b = session.query(SourceSystem).filter_by(source_code="CRM_B").first()
    if sys_b is None:
        sys_b = SourceSystem(source_code="CRM_B", source_name="CRM B", system_type="CRM", entity_type="ACCOUNT", is_active=True)
        session.add(sys_b)
        session.flush()
    sys_c = session.query(SourceSystem).filter_by(source_code="CRM_C").first()
    if sys_c is None:
        sys_c = SourceSystem(source_code="CRM_C", source_name="CRM C", system_type="CRM", entity_type="CONTACT", is_active=True)
        session.add(sys_c)
        session.flush()

    batch = ImportBatch(
        batch_code=f"BATCH-{tag}-{uuid.uuid4().hex[:6]}",
        source_system_id=sys_a.id,
        batch_type="FULL",
        file_name=f"{tag}.csv",
        file_checksum=f"chk-{tag}-{uuid.uuid4().hex[:8]}",
        file_size_bytes=128,
        status="COMPLETED",
    )
    session.add(batch)
    session.flush()

    rec_ts = datetime.now(timezone.utc) - timedelta(seconds=10)
    p_a = {"source_key": f"A-{tag}", "legal_name": f"Cong ty {tag}", "tax_code": f"031{uuid.uuid4().hex[:7]}"}
    p_b = {"source_key": f"B-{tag}", "legal_name": f"Cong ty {tag}", "tax_code": p_a["tax_code"]}
    rec_a = SourceRecord(
        source_system_id=sys_a.id if entity_type_a == "ACCOUNT" else sys_c.id,
        entity_type=entity_type_a,
        source_key=f"KEY-A-{tag}-{uuid.uuid4().hex[:4]}",
        import_batch_id=batch.id,
        entity_subtype="COMPANY",
        entity_level="COMPANY",
        status="ACTIVE",
        access_label=access_label_a,
        record_payload=p_a,
        created_at=rec_ts,
        updated_at=rec_ts,
    )
    rec_b = SourceRecord(
        source_system_id=sys_b.id if entity_type_b == "ACCOUNT" else sys_c.id,
        entity_type=entity_type_b,
        source_key=f"KEY-B-{tag}-{uuid.uuid4().hex[:4]}",
        import_batch_id=batch.id,
        entity_subtype="COMPANY",
        entity_level="COMPANY",
        status="ACTIVE",
        access_label=access_label_b,
        record_payload=p_b,
        created_at=rec_ts,
        updated_at=rec_ts,
    )
    session.add_all([rec_a, rec_b])
    session.flush()

    ver_a, _ = save_version(session, rec_a, batch_id=batch.id, payload=p_a, checksum=payload_checksum(p_a), row_anchor_hash=payload_checksum(p_a))
    ver_b, _ = save_version(session, rec_b, batch_id=batch.id, payload=p_b, checksum=payload_checksum(p_b), row_anchor_hash=payload_checksum(p_b))

    run = MatchingRun(
        run_code=f"RUN-{tag}-{uuid.uuid4().hex[:6]}",
        entity_pool=entity_type_a,
        status="COMPLETED",
    )
    session.add(run)
    session.flush()

    if rec_a.id < rec_b.id:
        left_r, right_r, left_v, right_v = rec_a, rec_b, ver_a, ver_b
    else:
        left_r, right_r, left_v, right_v = rec_b, rec_a, ver_b, ver_a

    pair = CandidatePair(
        matching_run_id=run.id,
        entity_type=entity_type_a,
        left_source_record_id=left_r.id,
        right_source_record_id=right_r.id,
        left_source_record_version_id=left_v.id,
        right_source_record_version_id=right_v.id,
        total_score=95.0,
        decision_tier="HIGH",
        proposed_category="SAME_ENTITY",
        same_entity_blocked=same_entity_blocked,
        version=1,
        created_at=datetime.now(timezone.utc) + timedelta(seconds=1),
    )
    session.add(pair)
    session.flush()

    prov = f"left={left_v.id}:right={right_v.id}:norm_ver=1.0"
    ev_name = CandidatePairEvidence(
        candidate_pair_id=pair.id,
        rule_name="RULE_COMPANY_NAME",
        field_name="COMPANY_NAME",
        left_raw_value=p_a["legal_name"],
        right_raw_value=p_b["legal_name"],
        left_normalized_value=tag.upper(),
        right_normalized_value=tag.upper(),
        similarity_score=100.0,
        evidence_direction="POSITIVE",
        evidence_weight=0.35,
        explanation="Exact name match.",
        provenance=prov,
        blocks_same_entity=False,
    )
    session.add(ev_name)
    if with_conflict_evidence:
        session.add(
            CandidatePairEvidence(
                candidate_pair_id=pair.id,
                rule_name="RULE_TAX_ID",
                field_name="TAX_ID",
                left_raw_value="0311111111",
                right_raw_value="0311111111-001",
                left_normalized_value="0311111111",
                right_normalized_value="0311111111-001",
                similarity_score=20.0,
                evidence_direction="NEGATIVE",
                evidence_weight=0.3,
                explanation="Branch/Headquarter tax root conflict.",
                provenance=prov,
                blocks_same_entity=True,
            )
        )
    task = ReviewTask(
        task_code=f"TSK-{tag}-{uuid.uuid4().hex[:6]}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair.id,
        status="OPEN",
        priority="HIGH",
    )
    session.add(task)
    session.commit()
    return rec_a, rec_b, ver_a, ver_b, pair, task


def _propose_and_approve_via_http(
    client: TestClient,
    *,
    steward_hdr: dict[str, str],
    approver_hdr: dict[str, str],
    task_id: str,
    decision_type: str = "DUPLICATE",
    action: str = "APPROVE",
    rejection_reason: str | None = None,
    relationship_type: str | None = None,
):
    prop_body = {
        "task_id": task_id,
        "decision_type": decision_type,
        "decision_rationale": f"Verified rationale for {decision_type} proposal.",
    }
    if relationship_type is not None:
        prop_body["relationship_type"] = relationship_type
    r_prop = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=steward_hdr,
        json=prop_body,
    )
    assert r_prop.status_code == 200, r_prop.text
    proposal = r_prop.json()

    r_adj = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=approver_hdr,
        json={
            "task_id": task_id,
            "action": action,
            "adjudication_notes": f"Approver action {action}",
            "rejection_reason": rejection_reason,
            "expected_proposal_id": proposal["proposal_id"],
            "expected_candidate_version": 1,
        },
    )
    assert r_adj.status_code == 200, r_adj.text
    return proposal, r_adj.json()


def test_a_end_to_end_steward_approver_activation_and_registry_lookup(client, db_session):
    roles, _ = _seed_rbac(db_session)
    steward = _make_user(db_session, "e2e_steward", [roles["DATA_STEWARD"]])
    approver = _make_user(db_session, "e2e_approver", [roles["APPROVER"]])
    auditor = _make_user(db_session, "e2e_auditor", [roles["AUDITOR"]])
    db_session.commit()

    rec_a, rec_b, ver_a, ver_b, pair, task = _make_source_pair_task(db_session, tag="E2E01")
    steward_hdr = _hdr(steward, ["DATA_STEWARD"])
    approver_hdr = _hdr(approver, ["APPROVER"])
    auditor_hdr = _hdr(auditor, ["AUDITOR"])

    # 1. Propose & Approve -> NO Canonical writes
    _prop, adj = _propose_and_approve_via_http(
        client,
        steward_hdr=steward_hdr,
        approver_hdr=approver_hdr,
        task_id=str(task.id),
    )
    assert adj["status"] == "APPROVED"
    assert adj["is_active"] is False
    assert adj["identity_link_activated"] is False
    assert db_session.query(CanonicalEntity).count() == 0
    assert db_session.query(CanonicalMembership).count() == 0

    decision_id = adj["decision_id"]

    # 2. Explicit Activation
    r_act = client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=approver_hdr,
        json={
            "expected_task_id": str(task.id),
            "expected_candidate_version": pair.version,
            "expected_snapshot_fingerprint": adj["evidence_snapshot"]["snapshot_fingerprint"],
        },
    )
    assert r_act.status_code == 200, r_act.text
    body = r_act.json()
    assert body["contract_status"] == "PROPOSED_W07"
    assert body["decision_id"] == decision_id
    assert body["review_task_id"] == str(task.id)
    assert body["decision_type"] == "DUPLICATE"
    assert body["review_decision_is_active"] is False
    assert body["activation_status"] == "ACTIVATED"
    assert len(body["activated_entities"]) == 1

    ent_view = body["activated_entities"][0]
    assert ent_view["entity_type"] == "ACCOUNT"
    assert ent_view["status"] == "ACTIVE"
    assert ent_view["action_taken"] == "CREATED"
    assert set(ent_view["member_record_ids"]) == {str(rec_a.id), str(rec_b.id)}
    assert len(ent_view["membership_ids"]) == 2
    assert ent_view["audit_event_id"] is not None

    # ReviewDecision stays append-only with is_active=False
    db_session.expire_all()
    db_dec = db_session.get(ReviewDecision, uuid.UUID(decision_id))
    assert db_dec.is_active is False

    # 3. Verify via all Read-Only Canonical Registry APIs
    canon_id = ent_view["canonical_entity_id"]
    canon_code = ent_view["canonical_code"]

    r_get = client.get(f"/api/canonical/entities/{canon_id}", headers=auditor_hdr)
    assert r_get.status_code == 200, r_get.text
    assert r_get.json()["membership_summary"]["active_membership_count"] == 2

    r_code = client.get(f"/api/canonical/entities/by-code/{canon_code}", headers=auditor_hdr)
    assert r_code.status_code == 200
    assert r_code.json()["id"] == canon_id

    r_map = client.get(f"/api/canonical/mappings?source_record_id={rec_a.id}", headers=auditor_hdr)
    assert r_map.status_code == 200
    assert r_map.json()["active_canonical_entity"]["canonical_entity_id"] == canon_id

    r_links = client.get(f"/api/canonical/source-records/{rec_b.id}/links", headers=auditor_hdr)
    assert r_links.status_code == 200
    link_item = r_links.json()["active_link"]
    assert link_item["pinned_version"]["version_id"] == str(ver_b.id)
    assert link_item["reviewed_version"]["version_id"] == str(ver_b.id)
    assert link_item["matched_version"]["version_id"] == str(ver_b.id)
    assert link_item["latest_version"]["version_id"] == str(ver_b.id)

    r_prov = client.get(f"/api/canonical/entities/{canon_id}/provenance", headers=auditor_hdr)
    assert r_prov.status_code == 200
    prov_body = r_prov.json()
    assert len(prov_body["membership_lineage"]) == 2
    assert any(d["decision_id"] == decision_id for d in prov_body["review_decisions"])
    assert any(a["audit_event_id"] == ent_view["audit_event_id"] for a in prov_body["audit_trail"])

    # 4. Also verify reusing an existing ACTIVE CanonicalEntity when 1 record is already linked
    rec_c_ts = datetime.now(timezone.utc) - timedelta(seconds=10)
    rec_c = SourceRecord(
        source_system_id=rec_b.source_system_id,
        entity_type="ACCOUNT",
        source_key=f"KEY-C-E2E-{uuid.uuid4().hex[:4]}",
        import_batch_id=rec_a.import_batch_id,
        entity_subtype="COMPANY",
        entity_level="COMPANY",
        status="ACTIVE",
        access_label="internal_sales",
        record_payload={"source_key": "C-E2E", "legal_name": "Cong ty E2E01"},
        created_at=rec_c_ts,
        updated_at=rec_c_ts,
    )
    db_session.add(rec_c)
    db_session.flush()
    ver_c, _ = save_version(db_session, rec_c, batch_id=rec_a.import_batch_id,
                            payload=rec_c.record_payload, checksum=payload_checksum(rec_c.record_payload),
                            row_anchor_hash=payload_checksum(rec_c.record_payload))
    db_session.flush()
    ver_a_cur = db_session.query(SourceRecordVersion).filter_by(source_record_id=rec_a.id, is_current=True).one()
    l2_r, r2_r, l2_v, r2_v = (rec_a, rec_c, ver_a_cur, ver_c) if rec_a.id < rec_c.id else (rec_c, rec_a, ver_c, ver_a_cur)
    pair2 = CandidatePair(
        matching_run_id=pair.matching_run_id,
        entity_type="ACCOUNT",
        left_source_record_id=l2_r.id,
        right_source_record_id=r2_r.id,
        left_source_record_version_id=l2_v.id,
        right_source_record_version_id=r2_v.id,
        total_score=93.0,
        decision_tier="HIGH",
        proposed_category="SAME_ENTITY",
        same_entity_blocked=False,
        version=1,
        created_at=datetime.now(timezone.utc) + timedelta(seconds=2),
    )
    db_session.add(pair2)
    db_session.flush()
    db_session.add(
        CandidatePairEvidence(
            candidate_pair_id=pair2.id,
            rule_name="RULE_COMPANY_NAME",
            field_name="COMPANY_NAME",
            left_raw_value="Cong ty E2E01",
            right_raw_value="Cong ty E2E01",
            left_normalized_value="E2E01",
            right_normalized_value="E2E01",
            similarity_score=100.0,
            evidence_direction="POSITIVE",
            evidence_weight=0.35,
            explanation="Exact name match.",
            provenance=f"left={l2_v.id}:right={r2_v.id}:norm_ver=1.0",
            blocks_same_entity=False,
        )
    )
    task2 = ReviewTask(
        task_code=f"TSK-E2E-REUSE-{uuid.uuid4().hex[:6]}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair2.id,
        status="OPEN",
        priority="HIGH",
    )
    db_session.add(task2)
    db_session.commit()

    _, adj2 = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(task2.id)
    )
    r_act2 = client.post(f"/api/canonical/decisions/{adj2['decision_id']}/activate", headers=approver_hdr, json={})
    assert r_act2.status_code == 200, r_act2.text
    assert r_act2.json()["activated_entities"][0]["canonical_entity_id"] == canon_id
    assert r_act2.json()["activated_entities"][0]["action_taken"] == "REUSED"


def test_b_activation_security_rbac_and_access_label(client, db_session):
    roles, perms = _seed_rbac(db_session)
    steward = _make_user(db_session, "sec_steward", [roles["DATA_STEWARD"]])
    approver = _make_user(db_session, "sec_approver", [roles["APPROVER"]])
    auditor = _make_user(db_session, "sec_auditor", [roles["AUDITOR"]])
    admin = _make_user(db_session, "sec_admin", [roles["ADMINISTRATOR"]])
    inactive = _make_user(db_session, "sec_inactive", [roles["APPROVER"]], active=False)
    dual_maker = _make_user(db_session, "sec_dual_maker", [roles["DATA_STEWARD"], roles["APPROVER"]])

    # Role with only CANONICAL_SPLIT (missing CANONICAL_MERGE) + unrelated empty role
    split_only_role = Role(role_code="SPLIT_ONLY", role_name="Split Only")
    merge_only_role = Role(role_code="MERGE_ONLY", role_name="Merge Only")
    db_session.add_all([split_only_role, merge_only_role])
    db_session.flush()
    # Notice: APPROVER has DEC_APPROVE+CANONICAL_MERGE, let's test helper role holding RECORD_VIEW while APPROVER loses perm
    # Plus separate test for role holding CANONICAL_SPLIT only: use APPROVER role copy semantics via mismatched perm user
    approver_no_merge_role = roles["HELPER_EMPTY"]
    db_session.add(RolePermission(role_id=approver_no_merge_role.id, permission_id=perms["RECORD_VIEW"].id))

    _rec_a, _rec_b, _va, _vb, _pair, task = _make_source_pair_task(db_session, tag="SEC01")
    _, adj = _propose_and_approve_via_http(
        client,
        steward_hdr=_hdr(steward, ["DATA_STEWARD"]),
        approver_hdr=_hdr(approver, ["APPROVER"]),
        task_id=str(task.id),
    )
    decision_id = adj["decision_id"]

    # Missing / invalid JWT -> 401
    assert client.post(f"/api/canonical/decisions/{decision_id}/activate", json={}).status_code == 401
    assert client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers={"Authorization": "Bearer bad.token.sig"},
        json={},
    ).status_code == 401

    # Unauthorized roles / inactive user / stale JWT claims -> 403
    assert client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=_hdr(steward, ["APPROVER"], ["CANONICAL_MERGE", "ADMIN_ALL"]),  # forged/stale JWT claim
        json={},
    ).status_code == 403
    assert client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=_hdr(auditor, ["AUDITOR"]),
        json={},
    ).status_code == 403
    assert client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=_hdr(inactive, ["APPROVER"]),
        json={},
    ).status_code == 403

    # Dual-role user who created Proposal CANNOT activate the approved decision
    _ra2, _rb2, _va2, _vb2, _p2, task_maker = _make_source_pair_task(db_session, tag="SECMAKER")
    _, adj_maker = _propose_and_approve_via_http(
        client,
        steward_hdr=_hdr(dual_maker, ["DATA_STEWARD"]),
        approver_hdr=_hdr(approver, ["APPROVER"]),
        task_id=str(task_maker.id),
    )
    r_maker_act = client.post(
        f"/api/canonical/decisions/{adj_maker['decision_id']}/activate",
        headers=_hdr(dual_maker, ["APPROVER"]),
        json={},
    )
    assert r_maker_act.status_code == 403
    assert r_maker_act.json()["detail"]["code"] == "PROPOSER_CANNOT_ACTIVATE"

    # Nonexistent decision -> 404 for authorized Approver, 403 for Auditor
    assert client.post(
        f"/api/canonical/decisions/{uuid.uuid4()}/activate",
        headers=_hdr(approver, ["APPROVER"]),
        json={},
    ).status_code == 404
    assert client.post(
        f"/api/canonical/decisions/{uuid.uuid4()}/activate",
        headers=_hdr(auditor, ["AUDITOR"]),
        json={},
    ).status_code == 403

    # Restricted access_label on direct record -> 403 EVEN FOR ADMINISTRATOR (and before 409 state leaks)
    _r_vip_a, _r_vip_b, _vva, _vvb, _pvip, task_vip = _make_source_pair_task(
        db_session, tag="SECVIP", access_label_a="restricted_vip", access_label_b="internal_sales"
    )
    _, adj_vip = _propose_and_approve_via_http(
        client,
        steward_hdr=_hdr(steward, ["DATA_STEWARD"]),
        approver_hdr=_hdr(approver, ["APPROVER"]),
        task_id=str(task_vip.id),
    )
    r_vip = client.post(
        f"/api/canonical/decisions/{adj_vip['decision_id']}/activate",
        headers=_hdr(admin, ["ADMINISTRATOR"]),
        json={},
    )
    assert r_vip.status_code == 403
    assert r_vip.json()["detail"]["code"] == "ACCESS_LABEL_RESTRICTED"
    assert str(_r_vip_a.id) not in r_vip.text

    # Restricted access_label on another existing member of target CanonicalEntity -> 403!
    rec_pub_1, rec_pub_2, vp1, vp2, _ppub, task_pub = _make_source_pair_task(db_session, tag="SECENT")
    rec_vip_extra = SourceRecord(
        source_system_id=rec_pub_1.source_system_id,
        entity_type="ACCOUNT",
        source_key=f"VIP-EXIST-{uuid.uuid4().hex[:5]}",
        import_batch_id=rec_pub_1.import_batch_id,
        entity_subtype="COMPANY",
        entity_level="COMPANY",
        status="ACTIVE",
        access_label="restricted_vip",
        record_payload={"source_key": "VIP-EXIST", "legal_name": "Secret Entity"},
    )
    db_session.add(rec_vip_extra)
    db_session.flush()
    v_vip_ex, _ = save_version(db_session, rec_vip_extra, batch_id=rec_pub_1.import_batch_id,
                               payload=rec_vip_extra.record_payload, checksum=payload_checksum(rec_vip_extra.record_payload),
                               row_anchor_hash=payload_checksum(rec_vip_extra.record_payload))
    canon_mixed = CanonicalEntity(
        canonical_code=f"CAN-ACC-VIP-{uuid.uuid4().hex[:6]}",
        entity_type="ACCOUNT",
        status="ACTIVE",
    )
    db_session.add(canon_mixed)
    db_session.flush()
    now = datetime.now(timezone.utc)
    db_session.add_all(
        [
            CanonicalMembership(
                canonical_entity_id=canon_mixed.id,
                source_record_id=rec_pub_1.id,
                source_record_version_id=vp1.id,
                entity_type="ACCOUNT",
                valid_from=now,
                status="USABLE",
            ),
            CanonicalMembership(
                canonical_entity_id=canon_mixed.id,
                source_record_id=rec_vip_extra.id,
                source_record_version_id=v_vip_ex.id,
                entity_type="ACCOUNT",
                valid_from=now,
                status="USABLE",
            ),
        ]
    )
    db_session.commit()
    _, adj_ent = _propose_and_approve_via_http(
        client,
        steward_hdr=_hdr(steward, ["DATA_STEWARD"]),
        approver_hdr=_hdr(approver, ["APPROVER"]),
        task_id=str(task_pub.id),
    )
    r_ent_vip = client.post(
        f"/api/canonical/decisions/{adj_ent['decision_id']}/activate",
        headers=_hdr(admin, ["ADMINISTRATOR"]),
        json={},
    )
    assert r_ent_vip.status_code == 403
    assert r_ent_vip.json()["detail"]["code"] == "ACCESS_LABEL_RESTRICTED"
    assert canon_mixed.canonical_code not in r_ent_vip.text

    # Role permission revocation: remove CANONICAL_MERGE from APPROVER -> 403 even with VALID JWT
    db_session.query(RolePermission).filter_by(
        role_id=roles["APPROVER"].id, permission_id=perms["CANONICAL_MERGE"].id
    ).delete()
    db_session.commit()
    assert client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=_hdr(approver, ["APPROVER"], ["CANONICAL_MERGE"]),
        json={},
    ).status_code == 403

    # DISTINCT requires CANONICAL_SPLIT: revoke CANONICAL_SPLIT from APPROVER? Not needed, verify approver still
    # has CANONICAL_SPLIT -> reaches 409 DISTINCT fail-closed, whereas removing CANONICAL_SPLIT gives 403!
    _d_a, _d_b, _dva, _dvb, _dp, task_dist = _make_source_pair_task(db_session, tag="SECDIST")
    # Re-add DECISION_APPROVE check works; approver lacks CANONICAL_MERGE but still holds CANONICAL_SPLIT
    _, adj_dist = _propose_and_approve_via_http(
        client,
        steward_hdr=_hdr(steward, ["DATA_STEWARD"]),
        approver_hdr=_hdr(approver, ["APPROVER"]),
        task_id=str(task_dist.id),
        decision_type="DISTINCT",
    )
    r_dist_allowed_perm = client.post(
        f"/api/canonical/decisions/{adj_dist['decision_id']}/activate",
        headers=_hdr(approver, ["APPROVER"]),
        json={},
    )
    assert r_dist_allowed_perm.status_code == 409  # Passed RBAC, blocked by DISTINCT fail-closed guard
    db_session.query(RolePermission).filter_by(
        role_id=roles["APPROVER"].id, permission_id=perms["CANONICAL_SPLIT"].id
    ).delete()
    # Give APPROVER CANONICAL_MERGE only, verify calling on DISTINCT returns 403!
    db_session.add(RolePermission(role_id=roles["APPROVER"].id, permission_id=perms["CANONICAL_MERGE"].id))
    db_session.commit()
    assert client.post(
        f"/api/canonical/decisions/{adj_dist['decision_id']}/activate",
        headers=_hdr(approver, ["APPROVER"]),
        json={},
    ).status_code == 403


def test_c_activation_safety_guards_and_unsupported_scenarios(client, db_session):
    roles, _ = _seed_rbac(db_session)
    steward = _make_user(db_session, "saf_steward", [roles["DATA_STEWARD"]])
    approver = _make_user(db_session, "saf_approver", [roles["APPROVER"]])
    steward_hdr = _hdr(steward, ["DATA_STEWARD"])
    approver_hdr = _hdr(approver, ["APPROVER"])

    # 1. REJECTED decision -> 409 DECISION_NOT_APPROVED
    _r1, _r2, _v1, _v2, _p1, t_rej = _make_source_pair_task(db_session, tag="SAFREJ")
    _, adj_rej = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr,
        task_id=str(t_rej.id), action="REJECT", rejection_reason="Rejected duplicate claim",
    )
    r = client.post(f"/api/canonical/decisions/{adj_rej['decision_id']}/activate", headers=approver_hdr, json={})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "DECISION_NOT_APPROVED"

    # 2. Expected field mismatch (task_id / candidate_version / fingerprint) -> 409
    rec_a, rec_b, _va, _vb, pair_ok, t_ok = _make_source_pair_task(db_session, tag="SAFOK")
    _, adj_ok = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t_ok.id)
    )
    dec_ok_id = adj_ok["decision_id"]
    assert client.post(
        f"/api/canonical/decisions/{dec_ok_id}/activate",
        headers=approver_hdr,
        json={"expected_task_id": str(uuid.uuid4())},
    ).status_code == 409
    assert client.post(
        f"/api/canonical/decisions/{dec_ok_id}/activate",
        headers=approver_hdr,
        json={"expected_candidate_version": 99},
    ).status_code == 409
    assert client.post(
        f"/api/canonical/decisions/{dec_ok_id}/activate",
        headers=approver_hdr,
        json={"expected_snapshot_fingerprint": "0" * 64},
    ).status_code == 409

    # 3. PAIR-002 / MUST_NOT_MERGE after Approval -> 409 (even with empty body)
    s_a, s_b = (rec_a.id, rec_b.id) if rec_a.id < rec_b.id else (rec_b.id, rec_a.id)
    db_session.add(
        PairDecisionConstraint(
            source_record_a_id=s_a,
            source_record_b_id=s_b,
            constraint_type="MUST_NOT_MERGE",
            review_decision_id=uuid.UUID(dec_ok_id),
            is_active=True,
        )
    )
    db_session.commit()
    r_blocked = client.post(f"/api/canonical/decisions/{dec_ok_id}/activate", headers=approver_hdr, json={})
    assert r_blocked.status_code == 409

    # 4. Stale SourceRecordVersion after Approval -> 409 STALE_EVIDENCE_SNAPSHOT / STALE_SOURCE_VERSION
    ra_s, _rb_s, _vas, _vbs, _ps, t_stale = _make_source_pair_task(db_session, tag="SAFSTALE")
    _, adj_stale = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t_stale.id)
    )
    save_version(
        db_session, ra_s, batch_id=ra_s.import_batch_id,
        payload={"source_key": ra_s.source_key, "legal_name": "Updated Co"},
        checksum="updated_checksum_after_approval",
        row_anchor_hash="updated_checksum_after_approval",
    )
    db_session.commit()
    assert client.post(f"/api/canonical/decisions/{adj_stale['decision_id']}/activate", headers=approver_hdr, json={}).status_code == 409

    # 5. Non-ACTIVE CanonicalEntity target -> 409 CANONICAL_ENTITY_NOT_ACTIVE
    ra_inact, _rb_inact, va_inact, _vb_inact, _p_inact, t_inact = _make_source_pair_task(db_session, tag="SAFINACT")
    _, adj_inact = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t_inact.id)
    )
    merged_ent = CanonicalEntity(
        canonical_code=f"CAN-ACC-MRG-{uuid.uuid4().hex[:6]}",
        entity_type="ACCOUNT",
        status="MERGED",
    )
    db_session.add(merged_ent)
    db_session.flush()
    db_session.add(
        CanonicalMembership(
            canonical_entity_id=merged_ent.id,
            source_record_id=ra_inact.id,
            source_record_version_id=va_inact.id,
            entity_type="ACCOUNT",
            valid_from=datetime.now(timezone.utc),
            status="USABLE",
        )
    )
    db_session.commit()
    r_inact = client.post(f"/api/canonical/decisions/{adj_inact['decision_id']}/activate", headers=approver_hdr, json={})
    assert r_inact.status_code == 409
    assert r_inact.json()["detail"]["code"] == "CANONICAL_ENTITY_NOT_ACTIVE"

    # 6. Cross-entity merge (C1 != C2) -> 409 CROSS_ENTITY_MERGE_REQUIRES_REDIRECT_POLICY
    ra_x, rb_x, vax, vbx, _px, t_x = _make_source_pair_task(db_session, tag="SAFX")
    _, adj_x = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t_x.id)
    )
    c1 = CanonicalEntity(canonical_code=f"CAN-ACC-X1-{uuid.uuid4().hex[:5]}", entity_type="ACCOUNT", status="ACTIVE")
    c2 = CanonicalEntity(canonical_code=f"CAN-ACC-X2-{uuid.uuid4().hex[:5]}", entity_type="ACCOUNT", status="ACTIVE")
    db_session.add_all([c1, c2])
    db_session.flush()
    now = datetime.now(timezone.utc)
    db_session.add_all(
        [
            CanonicalMembership(canonical_entity_id=c1.id, source_record_id=ra_x.id, source_record_version_id=vax.id, entity_type="ACCOUNT", valid_from=now, status="USABLE"),
            CanonicalMembership(canonical_entity_id=c2.id, source_record_id=rb_x.id, source_record_version_id=vbx.id, entity_type="ACCOUNT", valid_from=now, status="USABLE"),
        ]
    )
    db_session.commit()
    r_cross = client.post(f"/api/canonical/decisions/{adj_x['decision_id']}/activate", headers=approver_hdr, json={})
    assert r_cross.status_code == 409
    assert r_cross.json()["detail"]["code"] == "CROSS_ENTITY_MERGE_REQUIRES_REDIRECT_POLICY"

    # 7. DISTINCT when both records share the SAME CanonicalEntity -> 409 DISTINCT_SAME_ENTITY_SPLIT_UNSUPPORTED
    ra_ds, rb_ds, vads, vbds, _pds, t_ds = _make_source_pair_task(db_session, tag="SAFDS")
    _, adj_ds = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t_ds.id), decision_type="DISTINCT"
    )
    c_shared = CanonicalEntity(canonical_code=f"CAN-ACC-SHR-{uuid.uuid4().hex[:5]}", entity_type="ACCOUNT", status="ACTIVE")
    db_session.add(c_shared)
    db_session.flush()
    db_session.add_all(
        [
            CanonicalMembership(canonical_entity_id=c_shared.id, source_record_id=ra_ds.id, source_record_version_id=vads.id, entity_type="ACCOUNT", valid_from=now, status="USABLE"),
            CanonicalMembership(canonical_entity_id=c_shared.id, source_record_id=rb_ds.id, source_record_version_id=vbds.id, entity_type="ACCOUNT", valid_from=now, status="USABLE"),
        ]
    )
    db_session.commit()
    r_ds = client.post(f"/api/canonical/decisions/{adj_ds['decision_id']}/activate", headers=approver_hdr, json={})
    assert r_ds.status_code == 409
    assert r_ds.json()["detail"]["code"] == "DISTINCT_SAME_ENTITY_SPLIT_UNSUPPORTED"

    # 8. Mixed entity pool check & Direct non-APPROVED synthetic DB decision
    ra_m, rb_m, _vam, _vbm, _pm, t_mix = _make_source_pair_task(db_session, tag="SAFMIX")
    _, adj_mix = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t_mix.id)
    )
    # Verify Task not RESOLVED -> 409
    t_mix_obj = db_session.get(ReviewTask, t_mix.id)
    t_mix_obj.status = "IN_PROGRESS"
    db_session.commit()
    r_unresolved = client.post(f"/api/canonical/decisions/{adj_mix['decision_id']}/activate", headers=approver_hdr, json={})
    assert r_unresolved.status_code == 409
    assert r_unresolved.json()["detail"]["code"] == "TASK_NOT_RESOLVED"

    # 9. Cluster target -> 409 CLUSTER_ACTIVATION_UNSUPPORTED
    from backend.models.review import CandidateCluster, CandidateClusterMember
    cls_obj = CandidateCluster(
        cluster_code=f"CLS-UNSUP-{uuid.uuid4().hex[:5]}",
        matching_run_id=pair_ok.matching_run_id,
        entity_pool="ACCOUNT",
        status="APPROVED",
        suggested_action="MERGE",
    )
    db_session.add(cls_obj)
    db_session.flush()
    db_session.add_all(
        [
            CandidateClusterMember(candidate_cluster_id=cls_obj.id, source_record_id=ra_m.id, status="ACTIVE"),
            CandidateClusterMember(candidate_cluster_id=cls_obj.id, source_record_id=rb_m.id, status="ACTIVE"),
        ]
    )
    t_cls = ReviewTask(
        task_code=f"TSK-CLS-{uuid.uuid4().hex[:5]}",
        task_type="CLUSTER_REVIEW",
        candidate_cluster_id=cls_obj.id,
        status="RESOLVED",
        priority="HIGH",
    )
    db_session.add(t_cls)
    db_session.flush()
    dec_cls = ReviewDecision(
        review_task_id=t_cls.id,
        decision_type="DUPLICATE",
        proposed_by=steward.id,
        approved_by=approver.id,
        approved_at=datetime.now(timezone.utc),
        status="APPROVED",
        is_active=False,
        is_latest=True,
        decision_rationale="Cluster merge rationale",
    )
    db_session.add(dec_cls)
    db_session.commit()
    r_cls = client.post(f"/api/canonical/decisions/{dec_cls.id}/activate", headers=approver_hdr, json={})
    assert r_cls.status_code == 409
    assert r_cls.json()["detail"]["code"] == "CLUSTER_ACTIVATION_UNSUPPORTED"

    # 10. Verify decision.status='PROPOSED' / DEFERRED task / missing snapshot
    t_nosnap = ReviewTask(
        task_code=f"TSK-NOSNAP-{uuid.uuid4().hex[:5]}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair_ok.id,
        status="RESOLVED",
        priority="HIGH",
    )
    db_session.add(t_nosnap)
    db_session.flush()
    dec_nosnap = ReviewDecision(
        review_task_id=t_nosnap.id,
        decision_type="DUPLICATE",
        proposed_by=steward.id,
        approved_by=approver.id,
        approved_at=datetime.now(timezone.utc),
        status="APPROVED",
        is_active=False,
        is_latest=True,
        decision_rationale="Synthetic decision lacking ApprovedSnapshot audit",
    )
    db_session.add(dec_nosnap)
    db_session.commit()
    r_nosnap = client.post(f"/api/canonical/decisions/{dec_nosnap.id}/activate", headers=approver_hdr, json={})
    assert r_nosnap.status_code == 409
    assert r_nosnap.json()["detail"]["code"] == "APPROVED_SNAPSHOT_INVALID"

    # Synthetic unapproved (PROPOSED) decision -> 409 DECISION_NOT_APPROVED
    _ra_l, _rb_l, _val, _vbl, pair_prop_only, t_lat = _make_source_pair_task(db_session, tag="SAFPROP")
    dec_prop_only = ReviewDecision(
        review_task_id=t_lat.id,
        decision_type="MERGE",
        proposed_by=steward.id,
        status="PROPOSED",
        is_active=False,
        is_latest=True,
        decision_rationale="Unapproved proposal row",
    )
    db_session.add(dec_prop_only)
    db_session.commit()
    r_prop_only = client.post(f"/api/canonical/decisions/{dec_prop_only.id}/activate", headers=approver_hdr, json={})
    assert r_prop_only.status_code == 409
    assert r_prop_only.json()["detail"]["code"] == "DECISION_NOT_APPROVED"

    # 11. Unsupported decision type via HTTP proposal ('RELATED') -> 409 UNSUPPORTED_DECISION_TYPE
    _rar, _rbr, _var, _vbr, _pr, t_rel = _make_source_pair_task(db_session, tag="SAFREL")
    _, adj_rel = _propose_and_approve_via_http(
        client,
        steward_hdr=steward_hdr,
        approver_hdr=approver_hdr,
        task_id=str(t_rel.id),
        decision_type="RELATED",
        relationship_type="PARENT_SUBSIDIARY",
    )
    r_rel = client.post(f"/api/canonical/decisions/{adj_rel['decision_id']}/activate", headers=approver_hdr, json={})
    assert r_rel.status_code == 409
    assert r_rel.json()["detail"]["code"] == "UNSUPPORTED_DECISION_TYPE"

    # Non-latest APPROVED decision -> 409 DECISION_NOT_LATEST
    _ra_nl, _rb_nl, _va_nl, _vb_nl, pair_nl, t_nl = _make_source_pair_task(db_session, tag="SAFNONLAT")
    p_nl, _ = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t_nl.id)
    )
    t_nl.status = "RESOLVED"
    t_nl2 = ReviewTask(
        task_code=f"TSK-NL2-{uuid.uuid4().hex[:5]}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair_nl.id,
        status="RESOLVED",
        priority="HIGH",
    )
    db_session.add(t_nl2)
    db_session.flush()
    snap_nl = build_pair_evidence_snapshot(db_session, pair_nl.id)
    dec_nl = ReviewDecision(
        review_task_id=t_nl2.id,
        decision_type="DUPLICATE",
        proposed_by=steward.id,
        approved_by=approver.id,
        approved_at=datetime.now(timezone.utc),
        status="APPROVED",
        is_active=False,
        is_latest=False,
        decision_rationale="Non-latest decision",
        evidence_snapshot=snap_nl,
    )
    db_session.add(dec_nl)
    db_session.commit()
    r_nl = client.post(f"/api/canonical/decisions/{dec_nl.id}/activate", headers=approver_hdr, json={})
    assert r_nl.status_code == 409
    assert r_nl.json()["detail"]["code"] == "DECISION_NOT_LATEST"

    # Legacy/DB-level MERGE decision with full ApprovedSnapshot & proposal lineage succeeds cleanly
    _ram, _rbm, vam, vbm, pm, t_mrg = _make_source_pair_task(db_session, tag="SAFMERGE")
    t_mrg.status = "RESOLVED"
    prop_mrg, _ = _propose_and_approve_via_http(
        client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t_mrg.id)
    )
    # Create clean pair task for MERGE row reusing the real PROPOSAL_SUBMITTED task pattern
    _ram2, _rbm2, vam2, vbm2, pm2, t_mrg2 = _make_source_pair_task(db_session, tag="SAFMERGE2")
    prop_id_m2 = str(uuid.uuid4())
    t_mrg2.status = "RESOLVED"
    db_session.add(
        AuditEvent(
            event_type="PROPOSAL_SUBMITTED",
            actor_id=steward.id,
            actor_username=steward.username,
            target_entity_type="review_tasks",
            target_entity_id=str(t_mrg2.id),
            action="PROPOSE",
            details_payload={"proposal_id": prop_id_m2, "task_id": str(t_mrg2.id)},
            event_hash=uuid.uuid4().hex * 2,
        )
    )
    snap_m2 = build_pair_evidence_snapshot(db_session, pm2.id)
    dec_mrg2 = ReviewDecision(
        review_task_id=t_mrg2.id,
        decision_type="MERGE",
        proposed_by=steward.id,
        approved_by=approver.id,
        approved_at=datetime.now(timezone.utc),
        status="APPROVED",
        is_active=False,
        is_latest=True,
        decision_rationale="DB MERGE decision",
        evidence_snapshot=snap_m2,
    )
    db_session.add(dec_mrg2)
    db_session.flush()
    db_session.add(
        AuditEvent(
            event_type="DECISION_APPROVED",
            actor_id=approver.id,
            actor_username=approver.username,
            target_entity_type="review_decisions",
            target_entity_id=str(dec_mrg2.id),
            action="APPROVE",
            details_payload={
                "proposal_id": prop_id_m2,
                "snapshot_fingerprint": snap_m2["snapshot_fingerprint"],
                "reviewed_snapshot": {
                    "target": "pair",
                    "target_id": str(pm2.id),
                    "versions": {
                        str(pm2.left_source_record_id): str(pm2.left_source_record_version_id),
                        str(pm2.right_source_record_id): str(pm2.right_source_record_version_id),
                    },
                },
            },
            event_hash=uuid.uuid4().hex * 2,
        )
    )
    db_session.commit()
    r_mrg = client.post(f"/api/canonical/decisions/{dec_mrg2.id}/activate", headers=approver_hdr, json={})
    assert r_mrg.status_code == 200, r_mrg.text
    assert r_mrg.json()["decision_type"] == "MERGE"

    # 12. Invalid request payload (422)
    assert client.post(
        f"/api/canonical/decisions/{adj_mix['decision_id']}/activate",
        headers=approver_hdr,
        json={"expected_candidate_version": 0},
    ).status_code == 422


def test_d_idempotency_concurrency_and_atomic_rollback(db_session, tmp_path, monkeypatch, sqlite_migrate):
    # Separate file-backed SQLite DB migrated to 0014 for true multi-threaded testing
    db_file = tmp_path / "conc_3b2.db"
    sqlite_migrate(db_file, "head", foreign_keys=True)
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30},
        isolation_level="AUTOCOMMIT",
    )
    @event.listens_for(engine, "connect")
    def _pragmas(dbapi_conn, _rec):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON;")
        cur.execute("PRAGMA busy_timeout=30000;")
        cur.close()

    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)

    def _override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _override_get_db
    try:
        client = TestClient(app)
        s = SessionLocal()
        roles, _ = _seed_rbac(s)
        steward = _make_user(s, "conc_steward", [roles["DATA_STEWARD"]])
        approver = _make_user(s, "conc_approver", [roles["APPROVER"]])
        s.commit()
        steward_hdr = _hdr(steward, ["DATA_STEWARD"])
        approver_hdr = _hdr(approver, ["APPROVER"])

        rec1, rec2, _v1, _v2, pair1, t1 = _make_source_pair_task(s, tag="CONC1")
        # Create second pair sharing rec1 + a fresh rec3
        rec3 = SourceRecord(
            source_system_id=rec2.source_system_id,
            entity_type="ACCOUNT",
            source_key=f"KEY-CONC3-{uuid.uuid4().hex[:5]}",
            import_batch_id=rec1.import_batch_id,
            entity_subtype="COMPANY",
            entity_level="COMPANY",
            status="ACTIVE",
            access_label="internal_sales",
            record_payload={"source_key": "CONC3", "legal_name": "Cong ty CONC1"},
        )
        s.add(rec3)
        s.flush()
        v1 = s.query(SourceRecordVersion).filter_by(source_record_id=rec1.id, is_current=True).one()
        v3, _ = save_version(s, rec3, batch_id=rec1.import_batch_id,
                             payload=rec3.record_payload, checksum=payload_checksum(rec3.record_payload),
                             row_anchor_hash=payload_checksum(rec3.record_payload))
        s.flush()
        lc_r, rc_r, lc_v, rc_v = (rec1, rec3, v1, v3) if rec1.id < rec3.id else (rec3, rec1, v3, v1)
        pair2 = CandidatePair(
            matching_run_id=pair1.matching_run_id,
            entity_type="ACCOUNT",
            left_source_record_id=lc_r.id,
            right_source_record_id=rc_r.id,
            left_source_record_version_id=lc_v.id,
            right_source_record_version_id=rc_v.id,
            total_score=94.0,
            decision_tier="HIGH",
            proposed_category="SAME_ENTITY",
            same_entity_blocked=False,
            version=1,
            created_at=datetime.now(timezone.utc) + timedelta(seconds=2),
        )
        s.add(pair2)
        s.flush()
        s.add(
            CandidatePairEvidence(
                candidate_pair_id=pair2.id,
                rule_name="RULE_COMPANY_NAME",
                field_name="COMPANY_NAME",
                left_raw_value="Cong ty CONC1",
                right_raw_value="Cong ty CONC1",
                left_normalized_value="CONC1",
                right_normalized_value="CONC1",
                similarity_score=100.0,
                evidence_direction="POSITIVE",
                evidence_weight=0.35,
                explanation="Exact match.",
                provenance=f"left={lc_v.id}:right={rc_v.id}:norm_ver=1.0",
                blocks_same_entity=False,
            )
        )
        t2 = ReviewTask(
            task_code=f"TSK-CONC2-{uuid.uuid4().hex[:6]}",
            task_type="PAIR_REVIEW",
            candidate_pair_id=pair2.id,
            status="OPEN",
            priority="HIGH",
        )
        s.add(t2)
        s.commit()

        _, adj1 = _propose_and_approve_via_http(client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t1.id))
        _, adj2 = _propose_and_approve_via_http(client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t2.id))
        dec1_id = adj1["decision_id"]
        dec2_id = adj2["decision_id"]

        # 1. Audit failure mid-transaction -> full rollback (zero CanonicalEntity / Membership / Audit)
        def _boom(*_args, **_kwargs):
            raise RuntimeError("Simulated audit persistence error")

        monkeypatch.setattr(CanonicalActivationService, "_log_audit_event", _boom)
        with TestClient(app) as tc:
            r_fail = tc.post(f"/api/canonical/decisions/{dec1_id}/activate", headers=approver_hdr, json={})
        assert r_fail.status_code == 500
        s.expire_all()
        assert s.query(CanonicalEntity).count() == 0
        assert s.query(CanonicalMembership).count() == 0
        monkeypatch.undo()

        # 2. Concurrent activation race on SAME decision_id -> 1 ACTIVATED + 1 REUSED (no duplicate writes)
        barrier = Barrier(2)

        def _hit(d_id: str):
            barrier.wait(timeout=10)
            with TestClient(app) as tc:
                return tc.post(f"/api/canonical/decisions/{d_id}/activate", headers=approver_hdr, json={})

        with ThreadPoolExecutor(max_workers=2) as pool:
            res_list = list(pool.map(_hit, [dec1_id, dec1_id]))
        assert all(r.status_code == 200 for r in res_list), [r.text for r in res_list]
        statuses = sorted(r.json()["activation_status"] for r in res_list)
        assert statuses == ["ACTIVATED", "REUSED"]
        s.expire_all()
        assert s.query(CanonicalEntity).count() == 1
        assert s.query(CanonicalMembership).filter_by(status="USABLE", valid_to=None).count() == 2

        # 3. Retry sequential after activation -> still REUSED, same audit count
        before_audits = s.query(AuditEvent).filter_by(event_type="CANONICAL_ACTIVATION").count()
        r_retry = client.post(f"/api/canonical/decisions/{dec1_id}/activate", headers=approver_hdr, json={})
        assert r_retry.status_code == 200
        assert r_retry.json()["activation_status"] == "REUSED"
        assert r_retry.json()["activated_entities"][0]["audit_event_id"] is None
        assert s.query(AuditEvent).filter_by(event_type="CANONICAL_ACTIVATION").count() == before_audits

        # 4. Partial membership state (1 of 2 memberships for a decision) -> 409 PARTIAL_ACTIVATION_STATE
        rec_p1, rec_p2, vp1, vp2, _pp_pair, t_part = _make_source_pair_task(s, tag="PART1")
        _, adj_part = _propose_and_approve_via_http(client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(t_part.id))
        c_part = CanonicalEntity(canonical_code=f"CAN-ACC-PRT-{uuid.uuid4().hex[:5]}", entity_type="ACCOUNT", status="ACTIVE")
        s.add(c_part)
        s.flush()
        s.add(
            CanonicalMembership(
                canonical_entity_id=c_part.id,
                source_record_id=rec_p1.id,
                source_record_version_id=vp1.id,
                entity_type="ACCOUNT",
                valid_from=datetime.now(timezone.utc),
                status="USABLE",
                review_decision_id=uuid.UUID(adj_part["decision_id"]),
            )
        )
        s.commit()
        r_part = client.post(f"/api/canonical/decisions/{adj_part['decision_id']}/activate", headers=approver_hdr, json={})
        assert r_part.status_code == 409
        assert r_part.json()["detail"]["code"] == "PARTIAL_ACTIVATION_STATE"

        # 5. Activate D2 sharing rec1 -> rec2 & rec3 end up in same CanonicalEntity, D1 membership superseded -> retrying D1 returns 409
        r_d2 = client.post(f"/api/canonical/decisions/{dec2_id}/activate", headers=approver_hdr, json={})
        assert r_d2.status_code == 200, r_d2.text
        r_d1_after = client.post(f"/api/canonical/decisions/{dec1_id}/activate", headers=approver_hdr, json={})
        assert r_d1_after.status_code == 409
        assert r_d1_after.json()["detail"]["code"] == "DECISION_MEMBERSHIP_SUPERSEDED"

        # 6. Concurrent activation of TWO DIFFERENT decisions touching the SAME SourceRecord
        rx1, rx2, vx1, vx2, px1, tx1 = _make_source_pair_task(s, tag="DRACE1")
        rx3 = SourceRecord(
            source_system_id=rx2.source_system_id,
            entity_type="ACCOUNT",
            source_key=f"KEY-DRACE3-{uuid.uuid4().hex[:5]}",
            import_batch_id=rx1.import_batch_id,
            entity_subtype="COMPANY",
            entity_level="COMPANY",
            status="ACTIVE",
            access_label="internal_sales",
            record_payload={"source_key": "DRACE3", "legal_name": "Cong ty DRACE1"},
            created_at=datetime.now(timezone.utc) - timedelta(seconds=10),
            updated_at=datetime.now(timezone.utc) - timedelta(seconds=10),
        )
        s.add(rx3)
        s.flush()
        vx3, _ = save_version(
            s, rx3, batch_id=rx1.import_batch_id,
            payload=rx3.record_payload, checksum=payload_checksum(rx3.record_payload),
            row_anchor_hash=payload_checksum(rx3.record_payload),
        )
        s.flush()
        lrx, rrx, lvx, rvx = (rx1, rx3, vx1, vx3) if rx1.id < rx3.id else (rx3, rx1, vx3, vx1)
        px2 = CandidatePair(
            matching_run_id=px1.matching_run_id,
            entity_type="ACCOUNT",
            left_source_record_id=lrx.id,
            right_source_record_id=rrx.id,
            left_source_record_version_id=lvx.id,
            right_source_record_version_id=rvx.id,
            total_score=94.0,
            decision_tier="HIGH",
            proposed_category="SAME_ENTITY",
            same_entity_blocked=False,
            version=1,
            created_at=datetime.now(timezone.utc) + timedelta(seconds=2),
        )
        s.add(px2)
        s.flush()
        s.add(
            CandidatePairEvidence(
                candidate_pair_id=px2.id,
                rule_name="RULE_COMPANY_NAME",
                field_name="COMPANY_NAME",
                left_raw_value="Cong ty DRACE1",
                right_raw_value="Cong ty DRACE1",
                left_normalized_value="DRACE1",
                right_normalized_value="DRACE1",
                similarity_score=100.0,
                evidence_direction="POSITIVE",
                evidence_weight=0.35,
                explanation="Exact match.",
                provenance=f"left={lvx.id}:right={rvx.id}:norm_ver=1.0",
                blocks_same_entity=False,
            )
        )
        tx2 = ReviewTask(
            task_code=f"TSK-DRACE2-{uuid.uuid4().hex[:6]}",
            task_type="PAIR_REVIEW",
            candidate_pair_id=px2.id,
            status="OPEN",
            priority="HIGH",
        )
        s.add(tx2)
        s.commit()

        _, adj_rx1 = _propose_and_approve_via_http(client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(tx1.id))
        _, adj_rx2 = _propose_and_approve_via_http(client, steward_hdr=steward_hdr, approver_hdr=approver_hdr, task_id=str(tx2.id))
        race_barrier = Barrier(2)

        def _hit_other(d_id: str):
            race_barrier.wait(timeout=10)
            with TestClient(app) as tc:
                return tc.post(f"/api/canonical/decisions/{d_id}/activate", headers=approver_hdr, json={})

        with ThreadPoolExecutor(max_workers=2) as pool:
            race_res = list(pool.map(_hit_other, [adj_rx1["decision_id"], adj_rx2["decision_id"]]))
        assert all(r.status_code == 200 for r in race_res), [r.text for r in race_res]
        s.expire_all()
        rx1_active = s.query(CanonicalMembership).filter_by(source_record_id=rx1.id, status="USABLE", valid_to=None).all()
        assert len(rx1_active) == 1
        assert len({r.json()["activated_entities"][0]["canonical_entity_id"] for r in race_res}) == 1
        s.close()
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_e_bug01_placeholders_intake_matching_and_false_positives(db_session):
    svc = IntakeService()

    # 1. ACCOUNT: empty, whitespace, N/A, NULL, NIL, -, --, ---, . + fallback + valid names containing substrings
    acc_csv = (
        "source_key,legal_name,company_name,tax_code,phone,email,address\n"
        "A_EMPTY,, ,0310000001,0901000001,e1@ex.com,HCM\n"
        "A_NA_SLASH,N/A,,0310000002,0901000002,e2@ex.com,HCM\n"
        "A_NULL_LC,  null ,,0310000003,0901000003,e3@ex.com,HCM\n"
        "A_NIL,Nil,,0310000004,0901000004,e4@ex.com,HCM\n"
        "A_DASH1,-,,0310000005,0901000005,e5@ex.com,HCM\n"
        "A_DASH2,--,,0310000006,0901000006,e6@ex.com,HCM\n"
        "A_DASH3,---,,0310000007,0901000007,e7@ex.com,HCM\n"
        "A_DOT,.,,0310000008,0901000008,e8@ex.com,HCM\n"
        "A_FALLBACK,N/A,Cong ty Fallback Hop Le,0310000009,0901000009,e9@ex.com,HCM\n"
        "A_SUBSTR,Cong ty TNHH N/A Viet Nam,,0310000010,0901000010,e10@ex.com,HCM\n"
        "A_NULLPOINT,NullPoint Co,,0310000011,0901000011,e11@ex.com,HCM\n"
        "A_UNKNOWNTECH,UnknownTech,,0310000012,0901000012,e12@ex.com,HCM\n"
    ).encode("utf-8")

    rep_acc = svc.ingest_csv_file(db_session, acc_csv, source_code="CRM_A", entity_pool="ACCOUNT")
    assert rep_acc.total_rows_received == 12
    assert rep_acc.total_rows_quarantined == 8
    assert rep_acc.total_rows_valid == 4

    by_key = {row.source_key: row for row in rep_acc.row_results}
    for qk in ("A_EMPTY", "A_NA_SLASH", "A_NULL_LC", "A_NIL", "A_DASH1", "A_DASH2", "A_DASH3", "A_DOT"):
        assert by_key[qk].row_status == "QUARANTINED"
        assert any("NAME_MISSING" in err for err in by_key[qk].validation_errors)

    # Raw payload / raw row evidence untouched
    assert by_key["A_NA_SLASH"].raw_data["legal_name"] == "N/A"
    assert by_key["A_FALLBACK"].row_status == "VALID"
    assert by_key["A_SUBSTR"].row_status == "VALID"
    assert by_key["A_NULLPOINT"].row_status == "VALID"
    assert by_key["A_UNKNOWNTECH"].row_status == "VALID"

    # 2. CONTACT: placeholder quarantine & false positive protection ('Nguyễn Văn Na' / 'Na')
    con_csv = (
        "source_key,full_name,contact_name,phone,email\n"
        "C_PLACEHOLDER,n/a,---,0911111111,c1@ex.com\n"
        "C_FALLBACK,NULL,Tran Thi Binh,0911111112,c2@ex.com\n"
        "C_REAL_NA,Nguyen Van Na,,0911111113,c3@ex.com\n"
    ).encode("utf-8")
    rep_con = svc.ingest_csv_file(db_session, con_csv, source_code="CRM_C", entity_pool="CONTACT")
    assert rep_con.total_rows_received == 3
    assert rep_con.total_rows_quarantined == 1
    assert rep_con.total_rows_valid == 2

    # 3. Pre-existing DB records with 'N/A' or '---' produce MISSING / NEUTRAL in Matching & Preview
    sys_a = db_session.query(SourceSystem).filter_by(source_code="CRM_A").one()
    batch = db_session.query(ImportBatch).first()
    old_1 = SourceRecord(
        source_system_id=sys_a.id, entity_type="ACCOUNT", source_key="OLD-NA-1", import_batch_id=batch.id,
        status="ACTIVE", record_payload={"source_key": "OLD-NA-1", "legal_name": "N/A", "phone": "0909998881"},
    )
    old_2 = SourceRecord(
        source_system_id=sys_a.id, entity_type="ACCOUNT", source_key="OLD-NA-2", import_batch_id=batch.id,
        status="ACTIVE", record_payload={"source_key": "OLD-NA-2", "legal_name": "n/a", "phone": "0909998881"},
    )
    db_session.add_all([old_1, old_2])
    db_session.flush()

    inp_1 = build_source_record_input(old_1, "CRM_A")
    inp_2 = build_source_record_input(old_2, "CRM_A")
    assert inp_1.primary_name == ""
    assert inp_2.primary_name == ""
    assert old_1.record_payload["legal_name"] == "N/A"  # raw payload immutable

    scorer = SimilarityScorer(entity_pool="ACCOUNT")
    name_score = scorer.score_name(inp_1, inp_2, weight=0.2, is_account=True)
    assert name_score.status == AttributeStatus.MISSING
    assert name_score.signal_direction == SignalDirection.NEUTRAL
    assert name_score.similarity_score == 0.0

    # Preview exact matcher ignores placeholder names (phone-only 30.0 < threshold -> None; tax+phone -> 75.0 without name reason)
    norm1_ph = enrich_normalized_fields({"source_key": "P1", "entity_type": "ACCOUNT", "legal_name": "N/A", "phone": "0909998881"})
    norm2_ph = enrich_normalized_fields({"source_key": "P2", "entity_type": "ACCOUNT", "legal_name": "n/a", "phone": "0909998881"})
    assert compare_pair(norm1_ph, norm2_ph) is None

    norm1 = enrich_normalized_fields({"source_key": "P1", "entity_type": "ACCOUNT", "legal_name": "N/A", "tax_code": "0318889999", "phone": "0909998881"})
    norm2 = enrich_normalized_fields({"source_key": "P2", "entity_type": "ACCOUNT", "legal_name": "n/a", "tax_code": "0318889999", "phone": "0909998881"})
    preview_res = compare_pair(norm1, norm2)
    assert preview_res is not None
    assert preview_res["similarity_score"] == 75.0
    assert not any("Tên" in r for r in preview_res["reasons"])


def test_f_regression_boundaries_and_fail_closed_endpoints(client, db_session):
    roles, _ = _seed_rbac(db_session)
    admin = _make_user(db_session, "reg_admin", [roles["ADMINISTRATOR"]])
    admin_hdr = _hdr(admin, ["ADMINISTRATOR"])
    db_session.commit()

    # Disabled write/activation/export endpoints remain fail-closed
    assert client.post("/api/canonical/activate-singletons", headers=admin_hdr, json={"entity_pool": "ACCOUNT"}).status_code == 403
    assert client.post("/api/canonical/resolve-contacts", headers=admin_hdr).status_code == 403
    assert client.post("/api/canonical/golden-records", headers=admin_hdr).status_code == 403
    assert client.post("/api/canonical/export").status_code == 403
    assert client.post(
        "/api/approve",
        json={
            "left_source_key": "A",
            "right_source_key": "B",
            "decision_category": "DUPLICATE",
            "steward_user": "s",
            "approver_user": "a",
            "reason": "test",
        },
    ).status_code == 410

    # Read-only SQL capture on Registry GET endpoints -> 0 INSERT/UPDATE/DELETE/REPLACE
    writes: list[str] = []

    def _capture_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        op = statement.lstrip().split(" ", 1)[0].upper() if statement.strip() else ""
        if op in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            writes.append(statement)

    bind = db_session.get_bind()
    event.listen(bind, "before_cursor_execute", _capture_sql)
    try:
        assert client.get("/api/canonical/entities", headers=admin_hdr).status_code == 200
        assert client.get(f"/api/canonical/entities/{uuid.uuid4()}", headers=admin_hdr).status_code == 404
        assert client.get("/api/canonical/entities/by-code/CAN-ACC-NONEXIST", headers=admin_hdr).status_code == 404
        assert writes == []
    finally:
        event.remove(bind, "before_cursor_execute", _capture_sql)



# W07 Final Review: FIX-03 transitive constraint regression tests.

def _final_fix03_state(session):
    session.expire_all()

    return {
        "entities": [
            (str(row.id), row.status, str(row.redirect_to_canonical_id))
            for row in session.query(CanonicalEntity)
            .order_by(CanonicalEntity.id).all()
        ],
        "memberships": [
            (
                str(row.id),
                str(row.canonical_entity_id),
                str(row.source_record_id),
                str(row.source_record_version_id),
                str(row.review_decision_id),
                row.status,
                str(row.valid_from),
                str(row.valid_to),
            )
            for row in session.query(CanonicalMembership)
            .order_by(CanonicalMembership.id).all()
        ],
        "audits": [
            str(row.id)
            for row in session.query(AuditEvent)
            .order_by(AuditEvent.id).all()
        ],
    }


def _final_fix03_prepare(client, session):
    roles, _ = _seed_rbac(session)

    steward = _make_user(
        session, "fix03_steward", [roles["DATA_STEWARD"]]
    )
    approver = _make_user(
        session, "fix03_approver", [roles["APPROVER"]]
    )

    session.commit()

    steward_hdr = _hdr(steward, ["DATA_STEWARD"])
    approver_hdr = _hdr(approver, ["APPROVER"])

    a, b, va, vb, pair_ab, task_ab = _make_source_pair_task(
        session, tag="FIX03AB"
    )

    _, approved_ab = _propose_and_approve_via_http(
        client,
        steward_hdr=steward_hdr,
        approver_hdr=approver_hdr,
        task_id=str(task_ab.id),
    )

    decision_ab = approved_ab["decision_id"]

    activated = client.post(
        f"/api/canonical/decisions/{decision_ab}/activate",
        headers=approver_hdr,
        json={},
    )

    assert activated.status_code == 200, activated.text
    assert activated.json()["activation_status"] == "ACTIVATED"

    canonical_id = activated.json()["activated_entities"][0][
        "canonical_entity_id"
    ]

    # C is a fresh record with the same valid business attributes.
    now = datetime.now(timezone.utc) - timedelta(seconds=10)
    payload = dict(b.record_payload)
    payload["source_key"] = "FIX03-C"

    c = SourceRecord(
        source_system_id=b.source_system_id,
        entity_type="ACCOUNT",
        source_key=f"FIX03-C-{uuid.uuid4().hex[:8]}",
        import_batch_id=b.import_batch_id,
        entity_subtype="COMPANY",
        entity_level="COMPANY",
        status="ACTIVE",
        access_label="internal_sales",
        record_payload=payload,
        created_at=now,
        updated_at=now,
    )

    session.add(c)
    session.flush()

    vc, _ = save_version(
        session,
        c,
        batch_id=c.import_batch_id,
        payload=payload,
        checksum=payload_checksum(payload),
        row_anchor_hash=payload_checksum(payload),
    )

    session.flush()

    vb_current = session.query(SourceRecordVersion).filter_by(
        source_record_id=b.id,
        is_current=True,
    ).one()

    vc_current = session.query(SourceRecordVersion).filter_by(
        source_record_id=c.id,
        is_current=True,
    ).one()

    assert vb_current.id is not None
    assert vc_current.id is not None

    if b.id < c.id:
        left, right, lv, rv = b, c, vb_current, vc_current
    else:
        left, right, lv, rv = c, b, vc_current, vb_current

    pair_bc = CandidatePair(
        matching_run_id=pair_ab.matching_run_id,
        entity_type="ACCOUNT",
        left_source_record_id=left.id,
        right_source_record_id=right.id,
        left_source_record_version_id=lv.id,
        right_source_record_version_id=rv.id,
        total_score=95.0,
        decision_tier="HIGH",
        proposed_category="SAME_ENTITY",
        same_entity_blocked=False,
        version=1,
        created_at=datetime.now(timezone.utc),
    )

    session.add(pair_bc)
    session.flush()

    session.add(
        CandidatePairEvidence(
            candidate_pair_id=pair_bc.id,
            rule_name="RULE_COMPANY_NAME",
            field_name="COMPANY_NAME",
            left_raw_value=payload["legal_name"],
            right_raw_value=payload["legal_name"],
            left_normalized_value="FIX03",
            right_normalized_value="FIX03",
            similarity_score=100.0,
            evidence_direction="POSITIVE",
            evidence_weight=0.35,
            explanation="Exact name match.",
            provenance=f"left={lv.id}:right={rv.id}:norm_ver=1.0",
            blocks_same_entity=False,
        )
    )

    task_bc = ReviewTask(
        task_code=f"TSK-FIX03-{uuid.uuid4().hex[:8]}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair_bc.id,
        status="OPEN",
        priority="HIGH",
    )

    session.add(task_bc)
    session.commit()

    from backend.review.snapshots import (
        capture_review_snapshot,
        approved_snapshot,
    )

    expected_versions = {
        left.id: lv.id,
        right.id: rv.id,
    }

    captured = capture_review_snapshot(session, task_bc)

    assert captured is not None, (
        "FIX03 fixture: capture_review_snapshot returned None"
    )
    assert captured.target == "pair"
    assert captured.target_id == pair_bc.id
    assert captured.versions == expected_versions

    _, approved_bc = _propose_and_approve_via_http(
        client,
        steward_hdr=steward_hdr,
        approver_hdr=approver_hdr,
        task_id=str(task_bc.id),
    )

    session.expire_all()

    bound_snapshot = approved_snapshot(
        session,
        uuid.UUID(approved_bc["decision_id"]),
    )

    assert bound_snapshot is not None, (
        "FIX03 fixture: approved_snapshot returned None"
    )
    assert bound_snapshot.target == "pair"
    assert bound_snapshot.target_id == pair_bc.id
    assert bound_snapshot.versions == expected_versions

    return {
        "a": a.id,
        "b": b.id,
        "c": c.id,
        "canonical_id": canonical_id,
        "decision_ab": decision_ab,
        "decision_bc": approved_bc["decision_id"],
        "headers": approver_hdr,
    }


def _final_fix03_add_constraint(session, data):
    first, second = sorted([data["a"], data["c"]])

    session.add(
        PairDecisionConstraint(
            source_record_a_id=first,
            source_record_b_id=second,
            constraint_type="MUST_NOT_MERGE",
            review_decision_id=uuid.UUID(data["decision_ab"]),
            is_active=True,
        )
    )

    session.commit()


def test_w07_fix03_transitive_constraint_blocks_activation_atomically(
    client, db_session
):
    data = _final_fix03_prepare(client, db_session)

    # A+B already share a CanonicalEntity.
    # B+C was approved, but A-C is explicitly forbidden.
    _final_fix03_add_constraint(db_session, data)

    before = _final_fix03_state(db_session)

    response = client.post(
        f"/api/canonical/decisions/{data['decision_bc']}/activate",
        headers=data["headers"],
        json={},
    )

    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "CANONICAL_MEMBERSHIP_CONFLICT", response.text
    assert _final_fix03_state(db_session) == before

    assert db_session.query(CanonicalMembership).filter_by(
        source_record_id=data["c"],
        status="USABLE",
        valid_to=None,
    ).count() == 0


def test_w07_fix03_retry_rechecks_transitive_constraint(
    client, db_session
):
    data = _final_fix03_prepare(client, db_session)

    path = f"/api/canonical/decisions/{data['decision_bc']}/activate"

    # Without a constraint, B+C may reuse the existing entity.
    first = client.post(path, headers=data["headers"], json={})

    assert first.status_code == 200, first.text
    assert first.json()["activation_status"] == "ACTIVATED"
    assert first.json()["activated_entities"][0][
        "canonical_entity_id"
    ] == data["canonical_id"]

    retry = client.post(path, headers=data["headers"], json={})

    assert retry.status_code == 200, retry.text
    assert retry.json()["activation_status"] == "REUSED"

    # A-C constraint appears after successful activation.
    _final_fix03_add_constraint(db_session, data)

    before = _final_fix03_state(db_session)

    blocked = client.post(path, headers=data["headers"], json={})

    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["detail"]["code"] == "CANONICAL_MEMBERSHIP_CONFLICT", blocked.text
    assert _final_fix03_state(db_session) == before
