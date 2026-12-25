"""W08 Reversible Resolution HTTP API, Security, Replay, W07/W08 Resolver & History Redaction Tests."""

from datetime import datetime, timedelta, timezone
import uuid

from fastapi.testclient import TestClient
import pytest

from backend.models import (
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
    ImportBatch,
    PairDecisionConstraint,
    Permission,
    ReviewDecision,
    ReviewTask,
    Role,
    RolePermission,
    SourceRecord,
    SourceSystem,
    User,
    UserAccessScope,
    UserRole,
    UserSecurityState,
)
from backend.review.security import create_access_token, get_password_hash
from backend.services.source_record_versioning import payload_checksum, save_version


def _seed_w08_actors(session):
    roles = {}
    for code in ("DATA_STEWARD", "APPROVER", "AUDITOR", "ADMINISTRATOR"):
        r = session.query(Role).filter_by(role_code=code).first()
        if r is None:
            r = Role(role_code=code, role_name=code)
            session.add(r)
            session.flush()
        roles[code] = r

    perms = {}
    for code, mod in (
        ("RECORD_VIEW", "intake"),
        ("TASK_REVIEW", "review"),
        ("DECISION_PROPOSE", "review"),
        ("DECISION_APPROVE", "review"),
        ("CANONICAL_MERGE", "canonical"),
        ("CANONICAL_SPLIT", "canonical"),
        ("AUDIT_VIEW", "governance"),
    ):
        p = session.query(Permission).filter_by(permission_code=code).first()
        if p is None:
            p = Permission(permission_code=code, module=mod)
            session.add(p)
            session.flush()
        perms[code] = p

    grants = {
        "DATA_STEWARD": ("RECORD_VIEW", "TASK_REVIEW", "DECISION_PROPOSE"),
        "APPROVER": ("RECORD_VIEW", "TASK_REVIEW", "DECISION_APPROVE", "CANONICAL_MERGE", "CANONICAL_SPLIT"),
        "AUDITOR": ("RECORD_VIEW", "AUDIT_VIEW"),
        "ADMINISTRATOR": ("RECORD_VIEW", "TASK_REVIEW", "DECISION_PROPOSE", "DECISION_APPROVE", "CANONICAL_SPLIT", "AUDIT_VIEW"),
    }
    for rcode, pcodes in grants.items():
        for pcode in pcodes:
            if not session.query(RolePermission).filter_by(role_id=roles[rcode].id, permission_id=perms[pcode].id).first():
                session.add(RolePermission(role_id=roles[rcode].id, permission_id=perms[pcode].id))
    session.flush()

    def make_user(uname, role_codes, access_labels=("internal_sales",), revoked=False):
        u = User(
            username=uname,
            email=f"{uname}@songnhat.vn",
            full_name=uname,
            password_hash=get_password_hash("pw"),
            status="ACTIVE",
            is_active=True,
        )
        session.add(u)
        session.flush()
        for rc in role_codes:
            session.add(UserRole(user_id=u.id, role_id=roles[rc].id))
        for lbl in access_labels:
            session.add(UserAccessScope(user_id=u.id, entity_type="ACCOUNT", access_label=lbl, is_active=True))
        if revoked:
            session.add(
                UserSecurityState(
                    user_id=u.id,
                    token_version=2,
                    revoked_at=datetime.now(timezone.utc),
                    revocation_reason="Revoked for test",
                )
            )
        session.flush()
        hdr = {
            "Authorization": f"Bearer {create_access_token(u.id, u.username, role_codes, [])}"
        }
        return u, hdr

    maker, maker_h = make_user("w08_maker", ["DATA_STEWARD"])
    checker, checker_h = make_user("w08_checker", ["APPROVER"])
    dual_maker, dual_maker_h = make_user("w08_dual", ["DATA_STEWARD", "APPROVER"])
    auditor, auditor_h = make_user("w08_auditor", ["AUDITOR"])
    admin, admin_h = make_user("w08_admin", ["ADMINISTRATOR"])
    unscoped_checker, unscoped_checker_h = make_user("w08_unscoped", ["APPROVER"], access_labels=())
    revoked_checker, revoked_checker_h = make_user("w08_revoked", ["APPROVER"], revoked=True)
    session.commit()
    return {
        "maker": (maker, maker_h),
        "checker": (checker, checker_h),
        "dual": (dual_maker, dual_maker_h),
        "auditor": (auditor, auditor_h),
        "admin": (admin, admin_h),
        "unscoped": (unscoped_checker, unscoped_checker_h),
        "revoked": (revoked_checker, revoked_checker_h),
    }


def _seed_canonical_cluster(session, *, member_count: int = 3, access_label: str = "internal_sales"):
    t0 = datetime.now(timezone.utc) - timedelta(hours=1)
    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").first()
    if sys_a is None:
        sys_a = SourceSystem(source_code="CRM_A", source_name="CRM A", system_type="CRM", entity_type="ACCOUNT", is_active=True)
        session.add(sys_a)
        session.flush()

    batch = ImportBatch(
        batch_code=f"API-B-{uuid.uuid4().hex[:6]}",
        source_system_id=sys_a.id,
        batch_type="FULL",
        file_name="api.csv",
        file_checksum=f"api-chk-{uuid.uuid4().hex[:6]}",
        file_size_bytes=128,
        status="COMPLETED",
    )
    canon = CanonicalEntity(
        canonical_code=f"CAN-ACC-API-{uuid.uuid4().hex[:6].upper()}",
        entity_type="ACCOUNT",
        status="ACTIVE",
    )
    session.add_all([batch, canon])
    session.flush()

    recs, vers, mems, fields = [], [], [], []
    for i in range(member_count):
        payload = {"legal_name": f"Secret Entity {i}", "tax_code": f"0310000{i}"}
        rec = SourceRecord(
            source_system_id=sys_a.id,
            import_batch_id=batch.id,
            source_key=f"API-KEY-{i}-{uuid.uuid4().hex[:4]}",
            entity_type="ACCOUNT",
            status="ACTIVE",
            access_label=access_label,
            record_payload=payload,
        )
        session.add(rec)
        session.flush()
        ver, _ = save_version(
            session,
            rec,
            batch_id=batch.id,
            payload=payload,
            checksum=payload_checksum(payload),
            row_anchor_hash=f"api-anch-{i}-{uuid.uuid4().hex[:4]}",
        )
        mem = CanonicalMembership(
            canonical_entity_id=canon.id,
            source_record_id=rec.id,
            source_record_version_id=ver.id,
            entity_type="ACCOUNT",
            valid_from=t0,
            valid_to=None,
            status="USABLE",
        )
        session.add(mem)
        session.flush()
        cfield = CanonicalField(
            canonical_entity_id=canon.id,
            field_name=f"legal_name_{i}",
            field_value=f"SENSITIVE_PII_NAME_{i}",
            precedence_rule="SOURCE_PRIORITY",
            competing_values=[{"val": f"SENSITIVE_COMPETING_{i}"}],
            valid_from=t0,
            is_current=True,
        )
        session.add(cfield)
        session.flush()
        session.add(
            CanonicalFieldProvenance(
                canonical_field_id=cfield.id,
                source_record_id=rec.id,
                source_record_version_id=ver.id,
                source_field_name="legal_name",
                provenance_type="DIRECT_SOURCE",
            )
        )
        recs.append(rec)
        vers.append(ver)
        mems.append(mem)
        fields.append(cfield)
    session.commit()
    return {"batch": batch, "canonical": canon, "records": recs, "versions": vers, "memberships": mems, "fields": fields}


def test_w08_openapi_has_no_duplicate_prefix_and_lists_all_five_endpoints(client):
    spec = client.get("/openapi.json").json()
    paths = set(spec["paths"].keys())
    assert not any(p.startswith("/api/api/") for p in paths)
    expected_paths = {
        "/api/review/corrections",
        "/api/review/corrections/pending",
        "/api/review/corrections/{proposal_id}/adjudicate",
        "/api/canonical/decisions/{decision_id}/activate",
        "/api/canonical/entities/{canonical_id}/history",
    }
    assert expected_paths.issubset(paths)


def test_w08_full_batch_split_lifecycle_w06_isolation_and_history_redaction(client, db_session):
    actors = _seed_w08_actors(db_session)
    data = _seed_canonical_cluster(db_session, member_count=3)
    _, maker_h = actors["maker"]
    _, checker_h = actors["checker"]
    _, dual_h = actors["dual"]
    _, auditor_h = actors["auditor"]
    _, admin_h = actors["admin"]
    _, revoked_h = actors["revoked"]
    _, unscoped_h = actors["unscoped"]

    entity_id = str(data["canonical"].id)
    rec_a, rec_b, rec_c = data["records"]

    # Reject HOLD / SUPERSEDE / persist_must_not_merge=false / effective_at / k=n on v1
    assert client.post(
        "/api/review/corrections",
        headers=maker_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "HOLD",
            "source_record_ids": [str(rec_b.id)],
            "decision_rationale": "Attempt HOLD via HTTP v1",
        },
    ).status_code == 422
    assert client.post(
        "/api/review/corrections",
        headers=maker_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "SPLIT",
            "source_record_ids": [str(rec_b.id)],
            "decision_rationale": "Attempt false constraint",
            "persist_must_not_merge": False,
        },
    ).status_code == 422
    assert client.post(
        "/api/review/corrections",
        headers=maker_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "SPLIT",
            "source_record_ids": [str(rec_b.id)],
            "decision_rationale": "Attempt client effective_at",
            "effective_at": "2026-06-01T00:00:00Z",
        },
    ).status_code == 422
    assert client.post(
        "/api/review/corrections",
        headers=maker_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "SPLIT",
            "source_record_ids": [str(rec_a.id), str(rec_b.id), str(rec_c.id)],
            "decision_rationale": "Attempt k=n partial split",
        },
    ).status_code == 422

    # ADMINISTRATOR write denied (403)
    assert client.post(
        "/api/review/corrections",
        headers=admin_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "SPLIT",
            "source_record_ids": [str(rec_b.id), str(rec_c.id)],
            "decision_rationale": "Admin attempt",
        },
    ).status_code == 403

    # Dual Maker creates Batch SPLIT for {B, C}
    r_create = client.post(
        "/api/review/corrections",
        headers=dual_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "SPLIT",
            "source_record_ids": [str(rec_b.id), str(rec_c.id)],
            "decision_rationale": "STEWARD_INTERNAL_RATIONALE_DO_NOT_LEAK_TO_HISTORY",
            "evidence_summary": "Distinct branch tax identifiers",
        },
    )
    assert r_create.status_code == 201, r_create.text
    prop = r_create.json()
    proposal_id = prop["proposal_id"]
    task_id = prop["task_id"]
    assert prop["target_canonical_code"] == "PENDING_ASSIGNMENT"
    assert prop["is_active"] is False

    # W06 queue & W06 adjudicate MUST NOT expose or handle CORRECTION_REVIEW task
    w06_q = client.get("/api/review/queue", headers=checker_h).json()
    assert not any(t["task_id"] == task_id for t in w06_q["tasks"])
    w06_pend = client.get("/api/review/proposals/pending", headers=checker_h).json()
    assert not any(p["task_id"] == task_id for p in w06_pend["proposals"])
    assert client.post(f"/api/review/tasks/{task_id}/assign", headers=maker_h).status_code == 409

    # Maker cannot self-approve (403)
    assert client.post(
        f"/api/review/corrections/{proposal_id}/adjudicate",
        headers=dual_h,
        json={"action": "APPROVE", "decision_reason": "Self approve attempt"},
    ).status_code == 403

    # Revoked checker returns 401; unscoped checker returns 403
    assert client.post(
        f"/api/review/corrections/{proposal_id}/adjudicate",
        headers=revoked_h,
        json={"action": "APPROVE", "decision_reason": "Revoked attempt"},
    ).status_code == 401
    assert client.post(
        f"/api/review/corrections/{proposal_id}/adjudicate",
        headers=unscoped_h,
        json={"action": "APPROVE", "decision_reason": "Unscoped attempt"},
    ).status_code == 403

    # Independent Checker APPROVEs
    mem_ids = [i["expected_active_membership_id"] for i in prop["items"]]
    ver_ids = [i["expected_source_record_version_id"] for i in prop["items"]]
    adj_payload = {
        "action": "APPROVE",
        "decision_reason": "OFFICIAL_APPROVER_REASON_W08",
        "expected_snapshot_fingerprint": prop["snapshot_fingerprint"],
        "expected_active_membership_ids": mem_ids,
        "expected_source_record_version_ids": ver_ids,
    }
    r_adj = client.post(f"/api/review/corrections/{proposal_id}/adjudicate", headers=checker_h, json=adj_payload)
    assert r_adj.status_code == 200, r_adj.text
    adj = r_adj.json()
    assert adj["decision_id"] is not None
    assert adj["is_active"] is False
    assert adj["ready_for_activation"] is True
    assert adj["idempotent_replay"] is False
    decision_id = adj["decision_id"]

    # Adjudication replay with identical expected_* returns 200 replay; omitting expected_* returns 409!
    r_adj_replay = client.post(f"/api/review/corrections/{proposal_id}/adjudicate", headers=checker_h, json=adj_payload)
    assert r_adj_replay.status_code == 200
    assert r_adj_replay.json()["idempotent_replay"] is True
    assert r_adj_replay.json()["decision_id"] == decision_id

    adj_omitted = {"action": "APPROVE", "decision_reason": "OFFICIAL_APPROVER_REASON_W08"}
    assert client.post(
        f"/api/review/corrections/{proposal_id}/adjudicate", headers=checker_h, json=adj_omitted
    ).status_code == 409

    # Cross-branch W07 fields sent to W08 decision -> 422 (zero DB mutation)
    assert client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=checker_h,
        json={"expected_candidate_version": 1},
    ).status_code == 422

    # Maker cannot self-activate (403); ADMINISTRATOR cannot activate (403)
    assert client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=dual_h,
        json={},
    ).status_code == 403
    assert client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=admin_h,
        json={},
    ).status_code == 403

    # Activate W08 Batch SPLIT
    act_payload = {
        "expected_proposal_id": proposal_id,
        "expected_snapshot_fingerprint": prop["snapshot_fingerprint"],
        "expected_active_membership_ids": mem_ids,
        "expected_source_record_version_ids": ver_ids,
    }
    r_act = client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=checker_h,
        json=act_payload,
    )
    assert r_act.status_code == 200, r_act.text
    act = r_act.json()
    assert act["activation_status"] == "ACTIVATED"
    assert act["source_canonical_entity"]["status"] == "ACTIVE"
    assert act["new_canonical_entity"]["status"] == "ACTIVE"
    assert act["golden_record_recalculation_required"] is True
    assert len(act["created_constraint_ids"]) == 2

    # EXECUTED proposal cannot be adjudicated again (409)
    assert client.post(
        f"/api/review/corrections/{proposal_id}/adjudicate", headers=checker_h, json=adj_payload
    ).status_code == 409

    # Activation idempotent replay succeeds, and omitted expected_* pin on replay is 409
    r_act_reuse = client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=checker_h,
        json=act_payload,
    )
    assert r_act_reuse.status_code == 200
    assert r_act_reuse.json()["activation_status"] == "REUSED"
    assert client.post(
        f"/api/canonical/decisions/{decision_id}/activate",
        headers=checker_h,
        json={},
    ).status_code == 409

    # History v1: 401 unauth/revoked, 403 unscoped; Auditor sees decision_reason ONLY, NO PII / NO rationale
    assert client.get(f"/api/canonical/entities/{entity_id}/history").status_code == 401
    assert client.get(f"/api/canonical/entities/{entity_id}/history", headers=revoked_h).status_code == 401
    assert client.get(f"/api/canonical/entities/{entity_id}/history", headers=unscoped_h).status_code == 403

    r_hist = client.get(f"/api/canonical/entities/{entity_id}/history", headers=auditor_h)
    assert r_hist.status_code == 200, r_hist.text
    hist_text = r_hist.text
    assert "OFFICIAL_APPROVER_REASON_W08" in hist_text
    assert "STEWARD_INTERNAL_RATIONALE_DO_NOT_LEAK_TO_HISTORY" not in hist_text
    assert "SENSITIVE_PII_NAME" not in hist_text
    assert "SENSITIVE_COMPETING" not in hist_text
    assert "0310000" not in hist_text


def test_w08_reject_defer_request_more_evidence_and_stale_guards(client, db_session):
    actors = _seed_w08_actors(db_session)
    data = _seed_canonical_cluster(db_session, member_count=2)
    _, maker_h = actors["maker"]
    _, checker_h = actors["checker"]
    entity_id = str(data["canonical"].id)
    rec_a, rec_b = data["records"]

    # 1. REJECT creates zero ReviewDecision and zero MUST_NOT_MERGE
    p_rej = client.post(
        "/api/review/corrections",
        headers=maker_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "SPLIT",
            "source_record_ids": [str(rec_b.id)],
            "decision_rationale": "Test REJECT no decision",
        },
    ).json()
    r_rej = client.post(
        f"/api/review/corrections/{p_rej['proposal_id']}/adjudicate",
        headers=checker_h,
        json={"action": "REJECT", "rejection_reason": "Valid shared entity"},
    )
    assert r_rej.status_code == 200, r_rej.text
    assert r_rej.json()["decision_id"] is None
    assert r_rej.json()["proposal_status"] == "REJECTED"
    assert db_session.query(ReviewDecision).count() == 0
    assert db_session.query(PairDecisionConstraint).count() == 0

    # 2. DEFER is non-terminal and can later be adjudicated to REQUEST_MORE_EVIDENCE (terminal)
    p_def = client.post(
        "/api/review/corrections",
        headers=maker_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "UNLINK",
            "source_record_ids": [str(rec_b.id)],
            "decision_rationale": "Test DEFER -> REQUEST_MORE_EVIDENCE",
        },
    ).json()
    r_def = client.post(
        f"/api/review/corrections/{p_def['proposal_id']}/adjudicate",
        headers=checker_h,
        json={"action": "DEFER", "decision_reason": "Wait for tax cert"},
    )
    assert r_def.status_code == 200
    assert r_def.json()["proposal_status"] == "DEFERRED"
    assert r_def.json()["is_terminal"] is False
    assert r_def.json()["decision_id"] is None

    r_rme = client.post(
        f"/api/review/corrections/{p_def['proposal_id']}/adjudicate",
        headers=checker_h,
        json={"action": "REQUEST_MORE_EVIDENCE", "decision_reason": "Need signed document"},
    )
    assert r_rme.status_code == 200
    assert r_rme.json()["proposal_status"] == "REQUEST_MORE_EVIDENCE"
    assert r_rme.json()["is_terminal"] is True
    assert r_rme.json()["decision_id"] is None

    # Terminal REQUEST_MORE_EVIDENCE blocks subsequent APPROVE with 409
    assert client.post(
        f"/api/review/corrections/{p_def['proposal_id']}/adjudicate",
        headers=checker_h,
        json={"action": "APPROVE", "decision_reason": "Try approve terminal"},
    ).status_code == 409

    # 3. Stale source version blocks APPROVE with 409 and queue shows STALE_REVIEW_REQUIRED
    p_stale = client.post(
        "/api/review/corrections",
        headers=maker_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "UNLINK",
            "source_record_ids": [str(rec_b.id)],
            "decision_rationale": "Test stale block",
        },
    ).json()
    save_version(
        db_session,
        rec_b,
        batch_id=data["batch"].id,
        payload={"legal_name": "Updated B v2", "tax_code": "0319999999"},
        checksum="v2-chk",
        row_anchor_hash="v2-anch",
    )
    db_session.commit()

    q_list = client.get("/api/review/corrections/pending", headers=checker_h).json()["proposals"]
    matched = [p for p in q_list if p["proposal_id"] == p_stale["proposal_id"]][0]
    assert matched["proposal_status"] == "STALE_REVIEW_REQUIRED"
    assert matched["is_evidence_stale"] is True
    assert matched["can_approve"] is False
    assert client.post(
        f"/api/review/corrections/{p_stale['proposal_id']}/adjudicate",
        headers=checker_h,
        json={"action": "APPROVE", "decision_reason": "Try stale approve"},
    ).status_code == 409


def test_w08_resolver_rejects_w08_payload_on_w07_pair_decision_and_preserves_w07_activation(client, db_session):
    from backend.models.intake import MatchingRun
    from backend.models.matching import CandidatePair, CandidatePairEvidence

    actors = _seed_w08_actors(db_session)
    _, maker_h = actors["maker"]
    _, checker_h = actors["checker"]

    sys_a = db_session.query(SourceSystem).filter_by(source_code="CRM_A").first()
    if sys_a is None:
        sys_a = SourceSystem(source_code="CRM_A", source_name="CRM A", system_type="CRM", entity_type="ACCOUNT", is_active=True)
        db_session.add(sys_a)
        db_session.flush()
    batch = ImportBatch(
        batch_code=f"W07R-{uuid.uuid4().hex[:6]}",
        source_system_id=sys_a.id,
        batch_type="FULL",
        file_name="w07r.csv",
        file_checksum=f"w07r-{uuid.uuid4().hex[:6]}",
        file_size_bytes=100,
        status="COMPLETED",
    )
    db_session.add(batch)
    db_session.flush()

    pa = {"legal_name": "W07 Pair Alpha", "tax_code": "0318881111"}
    pb = {"legal_name": "W07 Pair Alpha Co", "tax_code": "0318881111"}
    rec_ts = datetime.now(timezone.utc) - timedelta(seconds=10)
    ra = SourceRecord(source_system_id=sys_a.id, import_batch_id=batch.id, source_key="W07R-A", entity_type="ACCOUNT", status="ACTIVE", access_label="internal_sales", record_payload=pa, created_at=rec_ts, updated_at=rec_ts)
    rb = SourceRecord(source_system_id=sys_a.id, import_batch_id=batch.id, source_key="W07R-B", entity_type="ACCOUNT", status="ACTIVE", access_label="internal_sales", record_payload=pb, created_at=rec_ts, updated_at=rec_ts)
    db_session.add_all([ra, rb])
    db_session.flush()
    va, _ = save_version(db_session, ra, batch_id=batch.id, payload=pa, checksum=payload_checksum(pa), row_anchor_hash="w07ra")
    vb, _ = save_version(db_session, rb, batch_id=batch.id, payload=pb, checksum=payload_checksum(pb), row_anchor_hash="w07rb")

    run = MatchingRun(run_code=f"W07R-RUN-{uuid.uuid4().hex[:6]}", entity_pool="ACCOUNT", status="COMPLETED")
    db_session.add(run)
    db_session.flush()
    la, rb_id = (ra.id, rb.id) if ra.id < rb.id else (rb.id, ra.id)
    lva, rvb = (va.id, vb.id) if ra.id < rb.id else (vb.id, va.id)
    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=la,
        right_source_record_id=rb_id,
        left_source_record_version_id=lva,
        right_source_record_version_id=rvb,
        entity_type="ACCOUNT",
        total_score=95.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="REVIEW",
        version=1,
        created_at=datetime.now(timezone.utc) + timedelta(seconds=1),
    )
    db_session.add(pair)
    db_session.flush()
    ev = CandidatePairEvidence(
        candidate_pair_id=pair.id,
        rule_name="EXACT_TAX",
        field_name="tax_code",
        similarity_score=100.0,
        evidence_direction="POSITIVE",
        evidence_weight=1.0,
        provenance=f"left={lva}:right={rvb}:norm_ver=1.0",
    )
    db_session.add(ev)
    db_session.flush()
    task = ReviewTask(
        task_code=f"TSK-W07R-{uuid.uuid4().hex[:6]}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair.id,
        status="OPEN",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
    )
    db_session.add(task)
    db_session.commit()

    # Propose and Approve via W07 endpoints so ApprovedSnapshot audit lineage exists
    r_prop = client.post(
        f"/api/review/tasks/{task.id}/proposal",
        headers=maker_h,
        json={
            "task_id": str(task.id),
            "decision_type": "DUPLICATE",
            "decision_rationale": "Exact tax code match for W07 pair",
            "evidence_refs": [str(ev.id)],
        },
    )
    assert r_prop.status_code == 200, r_prop.text
    r_adj = client.post(
        f"/api/review/tasks/{task.id}/adjudicate",
        headers=checker_h,
        json={
            "task_id": str(task.id),
            "action": "APPROVE",
            "adjudication_notes": "Approved W07 pair",
            "expected_proposal_id": r_prop.json()["proposal_id"],
        },
    )
    assert r_adj.status_code == 200, r_adj.text
    dec_id = r_adj.json()["decision_id"]

    # Cross-branch W08 payload on W07 DUPLICATE decision -> 422, zero CanonicalEntity mutation
    assert db_session.query(CanonicalEntity).count() == 0
    r_cross = client.post(
        f"/api/canonical/decisions/{dec_id}/activate",
        headers=checker_h,
        json={"expected_proposal_id": str(uuid.uuid4())},
    )
    assert r_cross.status_code == 422
    assert r_cross.json()["detail"]["code"] == "W08_PAYLOAD_NOT_ALLOWED_FOR_W07_DECISION"
    assert db_session.query(CanonicalEntity).count() == 0

    # Valid W07 Pair activation succeeds with original W07 contract
    r_ok = client.post(
        f"/api/canonical/decisions/{dec_id}/activate",
        headers=checker_h,
        json={},
    )
    assert r_ok.status_code == 200, r_ok.text
    body = r_ok.json()
    assert body["contract_status"] == "PROPOSED_W07"
    assert body["decision_type"] == "DUPLICATE"
    assert body["activation_status"] == "ACTIVATED"


def test_w08_unlink_retires_empty_entity_and_concurrent_adjudicate_returns_409(client, db_session, monkeypatch):
    actors = _seed_w08_actors(db_session)
    data = _seed_canonical_cluster(db_session, member_count=2)
    _, maker_h = actors["maker"]
    _, checker_h = actors["checker"]
    entity_id = str(data["canonical"].id)
    rec_a, rec_b = data["records"]

    # UNLINK k=n (both records) through HTTP lifecycle -> RETRACTED, RETIRED, HISTORICAL_ONLY
    r_prop = client.post(
        "/api/review/corrections",
        headers=maker_h,
        json={
            "canonical_entity_id": entity_id,
            "change_type": "UNLINK",
            "source_record_ids": [str(rec_a.id), str(rec_b.id)],
            "decision_rationale": "Dissolve entity completely via UNLINK",
        },
    )
    assert r_prop.status_code == 201, r_prop.text
    pid = r_prop.json()["proposal_id"]

    # Concurrent adjudication lock conflict -> 409 CONCURRENT_ADJUDICATION_BUSY
    from backend.api import review_routes
    from backend.canonical.correction_service import CorrectionConflictError

    def _busy(*args, **kwargs):
        raise CorrectionConflictError("CONCURRENT_ADJUDICATION_BUSY", "Locked by concurrent transaction")

    orig_lock = review_routes.correction_service._lock_proposal_nowait
    monkeypatch.setattr(review_routes.correction_service, "_lock_proposal_nowait", _busy)
    r_busy = client.post(
        f"/api/review/corrections/{pid}/adjudicate",
        headers=checker_h,
        json={"action": "APPROVE", "decision_reason": "Lock race check"},
    )
    assert r_busy.status_code == 409
    assert r_busy.json()["detail"]["code"] == "CONCURRENT_ADJUDICATION_BUSY"
    monkeypatch.setattr(review_routes.correction_service, "_lock_proposal_nowait", orig_lock)

    r_adj = client.post(
        f"/api/review/corrections/{pid}/adjudicate",
        headers=checker_h,
        json={"action": "APPROVE", "decision_reason": "Approved full UNLINK"},
    )
    assert r_adj.status_code == 200, r_adj.text
    dec_id = r_adj.json()["decision_id"]

    r_act = client.post(f"/api/canonical/decisions/{dec_id}/activate", headers=checker_h, json={})
    assert r_act.status_code == 200, r_act.text
    act_body = r_act.json()
    assert act_body["source_canonical_entity"]["status"] == "RETIRED"
    assert act_body["new_canonical_entity"] is None
    assert act_body["created_constraint_ids"] == []

    # /api/canonical/mappings reports HISTORICAL_ONLY for unlinked records and no singleton created
    for rec in (rec_a, rec_b):
        m_resp = client.get(
            f"/api/canonical/mappings?source_record_id={rec.id}&include_historical=true",
            headers=checker_h,
        )
        assert m_resp.status_code == 200, m_resp.text
        m_data = m_resp.json()
        assert m_data["mapping_status"] == "HISTORICAL_ONLY"
        assert m_data["source_record"]["status"] == "ACTIVE"
        assert all(link["status"] == "RETRACTED" for link in m_data["entity_links"])
