"""W08 Reversible Resolution HTTP API, Security, Replay, W07/W08 Resolver & History Redaction Tests."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace
from uuid import UUID, uuid4
import uuid

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from backend.api.canonical_schemas import W08CorrectionAdjudicateRequest
from backend.canonical import activation_api_service
from backend.canonical.activation_api_service import CanonicalActivationApiService
from backend.canonical.correction_service import CorrectionConflictError, W08CorrectionService
from backend.canonical.reversal_persistence import ReversalConflictError, TemporalReversalPersistence
from backend.database import get_db
from backend.models import (
    AuditEvent,
    CandidatePair,
    CandidatePairEvidence,
    CanonicalEntity,
    CanonicalField,
    CanonicalFieldProvenance,
    CanonicalMembership,
    ChangedMappingManifest,
    CorrectionProposal,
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
from backend.review.task_transactions import lock_review_task
from backend.services.source_record_versioning import payload_checksum, save_version
from main import app
from test_w07_canonical_activation_api import (
    _hdr, _make_source_pair_task, _make_user, _propose_and_approve_via_http, _seed_rbac,
)
from test_w08_batch_reversal_persistence import (
    _batch_command, _correction_rows, _seed_cluster_with_members, _sqlite_engine,
)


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


@pytest.fixture
def locking_api(tmp_path, sqlite_migrate, monkeypatch):
    path = tmp_path / "activation-locks.db"
    sqlite_migrate(path, "head", foreign_keys=True)
    engine = _sqlite_engine(path)
    sessions = sessionmaker(bind=engine, expire_on_commit=False, autoflush=False)

    def override_get_db():
        with sessions() as session:
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield path, engine, sessions, client
    finally:
        engine.dispose()


def _lock_target(statement):
    lock = getattr(statement, "_for_update_arg", None)
    if lock is None:
        return None
    sql = str(statement.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE" in sql and ("NOWAIT" in sql) == lock.nowait
    return statement.get_final_froms()[0].name, lock.nowait


@contextmanager
def _inject_lock_error(target, sqlstate):
    class DriverError(Exception):
        pgcode = sqlstate

    reached = []

    def fail(state):
        if _lock_target(state.statement) == target:
            reached.append(target)
            raise OperationalError("lock probe", {}, DriverError(sqlstate))

    event.listen(Session, "do_orm_execute", fail)
    try:
        yield
        assert reached == [target]
    finally:
        event.remove(Session, "do_orm_execute", fail)


def _run_overlapping(database, first, second):
    """Hold the first SQLite writer until the second reaches BEGIN IMMEDIATE."""
    _, engine, sessions, _ = database
    first_locked, second_at_writer, release = Event(), Event(), Event()
    traces = {"first": [], "second": []}

    def observe_lock(state):
        worker = state.session.info.get("worker")
        target = _lock_target(state.statement) if worker else None
        if target is not None:
            traces[worker].append(target)
            if worker == "first" and not first_locked.is_set():
                first_locked.set()
                assert release.wait(10)

    def observe_writer(connection, _cursor, sql, _parameters, _context, _many):
        if connection.info.get("worker") == "second" and sql == "BEGIN IMMEDIATE":
            second_at_writer.set()

    def run(worker, operation):
        with sessions() as session:
            session.info["worker"] = worker
            session.connection().info["worker"] = worker
            return operation(session)

    event.listen(Session, "do_orm_execute", observe_lock)
    event.listen(engine, "before_cursor_execute", observe_writer)
    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            try:
                leader = executor.submit(run, "first", first)
                assert first_locked.wait(10)
                follower = executor.submit(run, "second", second)
                assert second_at_writer.wait(10)
            finally:
                release.set()
            return leader.result(timeout=20), follower.result(timeout=20), traces
    finally:
        event.remove(Session, "do_orm_execute", observe_lock)
        event.remove(engine, "before_cursor_execute", observe_writer)


def _shared_record_task(session, record, version, pair):
    now = datetime.now(timezone.utc)
    payload = dict(version.raw_payload, source_key="LOCK-C")
    other = SourceRecord(
        source_system_id=record.source_system_id, import_batch_id=record.import_batch_id,
        entity_type="ACCOUNT", entity_subtype="COMPANY", entity_level="COMPANY",
        source_key="LOCK-C", status="ACTIVE", access_label=record.access_label,
        record_payload=payload, created_at=now - timedelta(seconds=10),
        updated_at=now - timedelta(seconds=10),
    )
    session.add(other)
    session.flush()
    checksum = payload_checksum(payload)
    other_version, _ = save_version(
        session, other, batch_id=record.import_batch_id, payload=payload,
        checksum=checksum, row_anchor_hash=checksum,
    )
    session.flush()
    left, right = sorted((version, other_version), key=lambda item: item.source_record_id)
    second = CandidatePair(
        matching_run_id=pair.matching_run_id, entity_type="ACCOUNT",
        left_source_record_id=left.source_record_id, right_source_record_id=right.source_record_id,
        left_source_record_version_id=left.id, right_source_record_version_id=right.id,
        total_score=94.0, decision_tier="HIGH", proposed_category="SAME_ENTITY",
        created_at=now + timedelta(seconds=2),
    )
    session.add(second)
    session.flush()
    session.add(CandidatePairEvidence(
        candidate_pair_id=second.id, rule_name="RULE_COMPANY_NAME", field_name="COMPANY_NAME",
        left_raw_value=payload["legal_name"], right_raw_value=payload["legal_name"],
        left_normalized_value=payload["legal_name"].upper(), right_normalized_value=payload["legal_name"].upper(),
        similarity_score=100.0, evidence_direction="POSITIVE", evidence_weight=0.35,
        explanation="Exact name match.", provenance=f"left={left.id}:right={right.id}:norm_ver=1.0",
    ))
    task = ReviewTask(task_code="LOCK-BC", task_type="PAIR_REVIEW", candidate_pair_id=second.id, status="OPEN")
    session.add(task)
    session.commit()
    return task.id, other.id


def _w07_approvals(database, overlapping=False):
    _, _, sessions, client = database
    with sessions() as session:
        roles, _ = _seed_rbac(session)
        maker = _make_user(session, "lock_steward", [roles["DATA_STEWARD"]])
        checker = _make_user(session, "lock_checker", [roles["APPROVER"]])
        maker_headers, headers = _hdr(maker, ["DATA_STEWARD"]), _hdr(checker, ["APPROVER"])
        first, shared, _, version, pair, task = _make_source_pair_task(session, tag="W07-LOCK")
        task_ids = [task.id]
        record_ids = {first.id, shared.id}
        if overlapping:
            task_id, other_record = _shared_record_task(session, shared, version, pair)
            task_ids.append(task_id)
            record_ids.add(other_record)
        caller = str(checker.id)
    decisions = []
    for task_id in task_ids:
        _, approval = _propose_and_approve_via_http(
            client, steward_hdr=maker_headers, approver_hdr=headers, task_id=str(task_id),
        )
        decisions.append(UUID(approval["decision_id"]))
    return caller, headers, decisions, record_ids


@pytest.mark.parametrize("overlapping", [False, True])
def test_w07_activation_preserves_blocking_decision_and_pair_first_path(locking_api, monkeypatch, overlapping):
    _, _, sessions, _ = locking_api
    caller, _, decisions, record_ids = _w07_approvals(locking_api, overlapping)
    service = CanonicalActivationApiService()
    original = activation_api_service.lock_review_task
    pair_path_calls = []

    def lock_pair_task(session, task_id):
        pair_path_calls.append(session.info["worker"])
        return original(session, task_id)

    monkeypatch.setattr(activation_api_service, "lock_review_task", lock_pair_task)

    def activate(session, decision_id):
        return service.resolve_and_activate_decision(session, decision_id=decision_id, caller_user_id=caller)

    first, second, traces = _run_overlapping(
        locking_api, lambda session: activate(session, decisions[0]),
        lambda session: activate(session, decisions[-1]),
    )
    assert (first.activation_status, second.activation_status) == (
        "ACTIVATED", "ACTIVATED" if overlapping else "REUSED",
    )
    assert first.activated_entities[0].canonical_entity_id == second.activated_entities[0].canonical_entity_id
    assert pair_path_calls == ["first", "second"]
    for trace in traces.values():
        assert trace[:2] == [("review_decisions", False), ("review_tasks", False)]
        assert not any(table == "correction_proposals" for table, _ in trace)
    with sessions() as session:
        active = session.scalars(select(CanonicalMembership).filter_by(status="USABLE", valid_to=None)).all()
        assert {row.source_record_id for row in active} == record_ids and len(active) == len(record_ids)
        assert session.scalar(select(func.count()).select_from(CanonicalEntity)) == 1
        assert session.scalar(select(func.count()).select_from(AuditEvent).filter_by(event_type="CANONICAL_ACTIVATION")) == len(decisions)


def _w08_approval(database):
    _, _, sessions, _ = database
    with sessions() as session:
        fixture = _seed_cluster_with_members(session)
        checker = fixture["checker"]
        return (
            checker.id, _hdr(checker, ["APPROVER"]), fixture["proposal"].id,
            fixture["decision"].id, _batch_command(fixture),
        )


def _adjudication_body():
    return {"action": "APPROVE", "decision_reason": "Official approval reason"}


@pytest.mark.parametrize("activation_first", [False, True])
def test_w08_adjudication_replay_and_activation_lock_proposal_first(locking_api, activation_first):
    path, _, sessions, _ = locking_api
    checker, _, proposal, decision, _ = _w08_approval(locking_api)
    before = _correction_rows(path)
    correction = W08CorrectionService()
    activation_api = CanonicalActivationApiService()

    def activate(session):
        return activation_api.resolve_and_activate_decision(
            session, decision_id=decision, caller_user_id=str(checker),
        )

    def adjudicate(session):
        def call():
            return correction.adjudicate_proposal(
                session, proposal_id=proposal, checker_user_id=checker,
                request=W08CorrectionAdjudicateRequest(**_adjudication_body()),
            )
        if not activation_first:
            assert call().idempotent_replay
        else:
            with pytest.raises(CorrectionConflictError) as exc:
                call()
            assert exc.value.code == "PROPOSAL_ALREADY_EXECUTED"
            assert not session.in_transaction()

    lead, follower, traces = _run_overlapping(
        locking_api, activate if activation_first else adjudicate, adjudicate if activation_first else activate,
    )
    applied = lead if activation_first else follower
    assert applied.activation_status == "ACTIVATED"
    for trace in traces.values():
        assert trace[:2] == [("correction_proposals", True), ("review_tasks", False)]
        assert not any(table == "review_decisions" for table, _ in trace)
    with sessions() as session:
        assert session.get(CorrectionProposal, proposal).status == "EXECUTED"
        assert session.scalar(select(func.count()).select_from(ChangedMappingManifest)) == 2
        assert session.scalar(select(func.count()).select_from(CanonicalMembership)) == 5
    after = _correction_rows(path)
    assert len(after["audit_events"]) == len(before["audit_events"]) + 2
    with sessions() as session:
        assert activate(session).activation_status == "REUSED"
    assert _correction_rows(path) == after


def test_postgresql_pair_and_batch_lock_statement_order():
    records = [UUID(int=3), UUID(int=1)]
    entity = UUID(int=2)

    class LockRecorder:
        def __init__(self):
            self.statements = []

        def get_bind(self):
            return SimpleNamespace(dialect=postgresql.dialect())

        def execute(self, statement, parameters=None):
            self.statements.append((str(statement.compile(dialect=postgresql.dialect())), parameters))
            return self

        def scalar(self, statement):
            self.execute(statement)

        def one_or_none(self):
            return (*records, "ACCOUNT")

        def all(self):
            return []

    pair = LockRecorder()
    lock_review_task(pair, UUID(int=4))
    scope_read, pair_lock, task_lock = (sql for sql, _ in pair.statements)
    assert "candidate_pairs" in scope_read and "FOR UPDATE" not in scope_read
    assert "pg_advisory_xact_lock" in pair_lock
    assert "review_tasks" in task_lock and "FOR UPDATE" in task_lock

    batch = LockRecorder()
    persistence = TemporalReversalPersistence()
    persistence._acquire_locks(batch, records, [entity])
    *advisory, source_rows, entity_row = batch.statements
    assert len(advisory) == 3 and all("pg_advisory_xact_lock" in sql for sql, _ in advisory)
    assert [params["key"] for _, params in advisory] == [
        persistence._lock_key(identifier) for identifier in (*sorted(records), entity)
    ]
    assert "source_records" in source_rows[0] and "FOR UPDATE" in source_rows[0]
    assert "canonical_entities" in entity_row[0] and "FOR UPDATE" in entity_row[0]


@pytest.mark.parametrize("operation, target, sqlstate, status, code", [
    ("w07", ("review_decisions", False), "55P03", 409, "CONCURRENT_ACTIVATION_BUSY"),
    ("w08", ("correction_proposals", True), "55P03", 409, "CONCURRENT_ACTIVATION_BUSY"),
    ("w08", ("canonical_memberships", False), "40P01", 409, "CONCURRENT_ACTIVATION_BUSY"),
    ("adjudicate", ("correction_proposals", True), "55P03", 409, "CONCURRENT_ADJUDICATION_BUSY"),
    ("adjudicate", ("review_tasks", False), "40P01", 409, "CONCURRENT_ADJUDICATION_BUSY"),
    ("adjudicate", ("review_tasks", False), "42P01", 500, None),
])
def test_lock_error_http_response_rollback_and_retry(locking_api, operation, target, sqlstate, status, code):
    path, _, _, client = locking_api
    if operation == "w07":
        _, headers, decisions, _ = _w07_approvals(locking_api)
        endpoint = f"/api/canonical/decisions/{decisions[0]}/activate"
        body = {}
    else:
        _, headers, proposal, decision, _ = _w08_approval(locking_api)
        endpoint = (
            f"/api/review/corrections/{proposal}/adjudicate" if operation == "adjudicate"
            else f"/api/canonical/decisions/{decision}/activate"
        )
        body = _adjudication_body() if operation == "adjudicate" else {}

    before = _correction_rows(path)
    with _inject_lock_error(target, sqlstate):
        failed = client.post(endpoint, json=body, headers=headers)
    assert failed.status_code == status, failed.text
    if code is not None:
        assert failed.json()["detail"]["code"] == code
    assert _correction_rows(path) == before

    retried = client.post(endpoint, json=body, headers=headers)
    assert retried.status_code == 200, retried.text
    if operation == "adjudicate":
        assert retried.json()["idempotent_replay"] is True
        assert _correction_rows(path) == before
    else:
        assert retried.json()["activation_status"] == "ACTIVATED"
        after = _correction_rows(path)
        replay = client.post(endpoint, json=body, headers=headers)
        assert replay.status_code == 200, replay.text
        assert replay.json()["activation_status"] == "REUSED"
        assert _correction_rows(path) == after


def test_direct_batch_rolls_back_outer_transaction_on_deadlock_after_writes(locking_api, monkeypatch):
    path, _, sessions, _ = locking_api
    _, _, _, _, command = _w08_approval(locking_api)
    before = _correction_rows(path)
    service = TemporalReversalPersistence()
    append = service._append_audit_event

    class Deadlock(Exception):
        pgcode = "40P01"

    def deadlock_after_audit(session, **kwargs):
        audit = append(session, **kwargs)
        if audit.event_type == "W08_CORRECTION_ACTIVATED":
            raise OperationalError("audit write probe", {}, Deadlock())
        return audit

    with sessions() as session:
        with monkeypatch.context() as patch:
            patch.setattr(service, "_append_audit_event", deadlock_after_audit)
            with pytest.raises(ReversalConflictError) as exc:
                service.apply_temporal_correction_batch(session, command)
            assert exc.value.code == "CONCURRENT_ACTIVATION_BUSY"
            assert not session.in_transaction()
            assert _correction_rows(path) == before
        assert not service.apply_temporal_correction_batch(session, command).idempotent_replay
        session.commit()
        after = _correction_rows(path)
        assert service.apply_temporal_correction_batch(session, command).idempotent_replay
        session.commit()
        assert _correction_rows(path) == after


def test_batch_retries_if_scope_grows_instead_of_locking_more_records(locking_api, monkeypatch):
    path, _, sessions, _ = locking_api
    _, _, _, _, command = _w08_approval(locking_api)
    before = _correction_rows(path)
    persistence = TemporalReversalPersistence()
    original_scope = persistence._batch_scope_record_ids
    original_lock = persistence._acquire_locks
    all_lock_calls = []
    extra_record = uuid4()

    def acquire(session, record_ids, entity_ids):
        all_lock_calls.append((set(record_ids), tuple(entity_ids)))
        return original_lock(session, record_ids, entity_ids)

    def growing_scope(session, entity_id):
        scope = original_scope(session, entity_id)
        return scope | {extra_record} if all_lock_calls else scope

    with sessions() as session:
        with monkeypatch.context() as patch:
            patch.setattr(persistence, "_acquire_locks", acquire)
            patch.setattr(persistence, "_batch_scope_record_ids", growing_scope)
            with pytest.raises(ReversalConflictError) as exc:
                persistence.apply_temporal_correction_batch(session, command)
            assert exc.value.code == "CONCURRENT_ACTIVATION_BUSY"
            assert not session.in_transaction()
            assert len(all_lock_calls) == 1
            assert all_lock_calls[0][1] == (command.source_canonical_entity_id,)
            assert extra_record not in all_lock_calls[0][0]
            assert {item.source_record_id for item in command.items} < all_lock_calls[0][0]
            assert _correction_rows(path) == before
        assert not persistence.apply_temporal_correction_batch(session, command).idempotent_replay
        session.commit()


def test_w08_serialization_failure_at_commit_rolls_back_and_retries(locking_api):
    path, _, _, client = locking_api
    _, headers, _, decision, _ = _w08_approval(locking_api)
    endpoint = f"/api/canonical/decisions/{decision}/activate"
    before = _correction_rows(path)
    calls = []

    class SerializationFailure(Exception):
        pgcode = "40001"

    def fail_commit(session):
        if not session.in_nested_transaction():
            calls.append(True)
            raise OperationalError("commit probe", {}, SerializationFailure())

    event.listen(Session, "before_commit", fail_commit)
    try:
        failed = client.post(endpoint, json={}, headers=headers)
    finally:
        event.remove(Session, "before_commit", fail_commit)

    assert calls == [True]
    assert failed.status_code == 409, failed.text
    assert failed.json()["detail"]["code"] == "CONCURRENT_ACTIVATION_BUSY"
    assert _correction_rows(path) == before
    retried = client.post(endpoint, json={}, headers=headers)
    assert retried.status_code == 200 and retried.json()["activation_status"] == "ACTIVATED"
