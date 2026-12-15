"""W07 Stage 2 Security Hardening, Canonical Fail-Closed & Review Safety Tests.

Covers:
1. Canonical Activation Security (fail-closed):
   - POST /api/canonical/activate-singletons, /resolve-contacts, /golden-records:
     401 without/invalid JWT, 403 for inactive/revoked user/unauthorized role/revoked permission,
     and STILL 403 fail-closed even for valid APPROVER or ADMINISTRATOR until W07 Policy exists.
   - Zero CanonicalEntity, CanonicalMembership, EntityRelationship, or CanonicalField created.
2. Canonical Compute/Ingest & Entities RBAC:
   - POST /api/canonical/ingest and /match-all require JWT + active DATA_STEWARD/ADMINISTRATOR.
   - GET /api/canonical/entities requires JWT + fail-closed 403 for non-admin without access_label matrix;
     ADMINISTRATOR receives summary-only metadata without raw record_payload or provenance.
3. Proposal Supersession Safety:
   - Proposal A superseded by Proposal B BEFORE DEFER:
     - stale expected_proposal_id=A -> 409 Conflict
     - omitted expected_proposal_id -> 409 Conflict (never silently approves B)
     - valid expected_proposal_id=B -> 200 APPROVED (with identity_link_activated=False)
   - Proposal supersession AFTER DEFER and REQUEST_MORE_EVIDENCE.
4. Revoked DB Permission -> 403 Forbidden even when JWT claims role/permission.
5. Real Multi-threaded Concurrency, Stale Version, & Rollback Safety on SQLite.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from backend.database import get_db
from backend.models.access_control import Permission, Role, RolePermission, User, UserRole
from backend.models.canonical import CanonicalEntity, CanonicalField, CanonicalMembership, EntityRelationship
from backend.models.governance import AuditEvent
from backend.models.intake import ImportBatch, MatchingRun, SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import ReviewDecision, ReviewTask
from backend.review.security import create_access_token, get_password_hash
from backend.services.source_record_versioning import payload_checksum, save_version
from main import app


def _seed_rbac_actors(session):
    roles = {}
    for code, name in (
        ("DATA_STEWARD", "Data Steward"),
        ("APPROVER", "Approver"),
        ("AUDITOR", "Auditor"),
        ("ADMINISTRATOR", "Administrator"),
        ("EXTERNAL_GUEST", "External Guest"),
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
        "APPROVER": ("RECORD_VIEW", "TASK_REVIEW", "DECISION_APPROVE", "CANONICAL_MERGE"),
        "AUDITOR": ("RECORD_VIEW", "AUDIT_VIEW"),
        "ADMINISTRATOR": (
            "RECORD_VIEW",
            "RECORD_EDIT",
            "TASK_REVIEW",
            "DECISION_PROPOSE",
            "DECISION_APPROVE",
            "CANONICAL_MERGE",
            "AUDIT_VIEW",
            "ADMIN_ALL",
        ),
    }
    for role_code, perm_codes in role_perm_map.items():
        r_id = roles[role_code].id
        for p_code in perm_codes:
            p_id = perms[p_code].id
            exists = (
                session.query(RolePermission)
                .filter_by(role_id=r_id, permission_id=p_id)
                .first()
            )
            if exists is None:
                session.add(RolePermission(role_id=r_id, permission_id=p_id))
    session.flush()

    def make_user(username, role_code, *, status="ACTIVE", is_active=True, jwt_roles=None, jwt_perms=None):
        u = User(
            username=username,
            email=f"{username}@example.com",
            full_name=username,
            password_hash=get_password_hash("pw"),
            status=status,
            is_active=is_active,
        )
        session.add(u)
        session.flush()
        session.add(UserRole(user_id=u.id, role_id=roles[role_code].id))
        session.flush()
        tok = create_access_token(
            user_id=u.id,
            username=u.username,
            roles=jwt_roles if jwt_roles is not None else [role_code],
            permissions=jwt_perms if jwt_perms is not None else [],
        )
        return u, {"Authorization": f"Bearer {tok}"}

    steward, steward_h = make_user("w07_steward", "DATA_STEWARD")
    approver, approver_h = make_user("w07_approver", "APPROVER")
    approver2, approver2_h = make_user("w07_approver2", "APPROVER")
    admin, admin_h = make_user("w07_admin", "ADMINISTRATOR")
    auditor, auditor_h = make_user("w07_auditor", "AUDITOR")
    guest, guest_h = make_user("w07_guest", "EXTERNAL_GUEST")
    revoked_admin, revoked_admin_h = make_user(
        "w07_revoked_admin",
        "ADMINISTRATOR",
        status="REVOKED",
        is_active=False,
    )
    spoof_steward, spoof_steward_h = make_user(
        "w07_spoof_steward",
        "DATA_STEWARD",
        jwt_roles=["ADMINISTRATOR", "APPROVER"],
        jwt_perms=["ADMIN_ALL", "DECISION_APPROVE", "CANONICAL_MERGE"],
    )
    session.commit()
    return {
        "roles": roles,
        "perms": perms,
        "steward": steward,
        "steward_headers": steward_h,
        "approver": approver,
        "approver_headers": approver_h,
        "approver2": approver2,
        "approver2_headers": approver2_h,
        "admin": admin,
        "admin_headers": admin_h,
        "auditor": auditor,
        "auditor_headers": auditor_h,
        "guest_headers": guest_h,
        "revoked_admin_headers": revoked_admin_h,
        "spoof_steward_headers": spoof_steward_h,
    }


def _seed_safe_pair_and_task(session, suffix="01"):
    now_dt = datetime.now(timezone.utc)
    sys_a = session.query(SourceSystem).filter_by(source_code="CRM_A").first()
    if sys_a is None:
        sys_a = SourceSystem(
            source_code="CRM_A",
            source_name="CRM A",
            system_type="CRM",
            entity_type="ACCOUNT",
            is_active=True,
        )
        session.add(sys_a)
    sys_b = session.query(SourceSystem).filter_by(source_code="CRM_B").first()
    if sys_b is None:
        sys_b = SourceSystem(
            source_code="CRM_B",
            source_name="CRM B",
            system_type="CRM",
            entity_type="ACCOUNT",
            is_active=True,
        )
        session.add(sys_b)
    session.flush()

    batch_a = ImportBatch(
        source_system_id=sys_a.id,
        batch_code=f"B-S2-A-{suffix}",
        batch_type="FULL",
        file_name="a.csv",
        file_checksum=f"chk-a-{suffix}",
        file_size_bytes=100,
        status="COMPLETED",
    )
    batch_b = ImportBatch(
        source_system_id=sys_b.id,
        batch_code=f"B-S2-B-{suffix}",
        batch_type="FULL",
        file_name="b.csv",
        file_checksum=f"chk-b-{suffix}",
        file_size_bytes=100,
        status="COMPLETED",
    )
    session.add_all([batch_a, batch_b])
    session.flush()

    rec_a = SourceRecord(
        id=uuid.UUID(f"00000000-0000-4000-8000-0000000001{suffix}"),
        source_system_id=sys_a.id,
        import_batch_id=batch_a.id,
        source_key=f"S2-A-{suffix}",
        entity_type="ACCOUNT",
        entity_subtype="COMPANY",
        access_label="internal_sales",
        status="ACTIVE",
        record_payload={"legal_name": "Cong ty S2", "tax_code": "0319999991"},
        created_at=now_dt,
        updated_at=now_dt,
    )
    rec_b = SourceRecord(
        id=uuid.UUID(f"00000000-0000-4000-8000-0000000002{suffix}"),
        source_system_id=sys_b.id,
        import_batch_id=batch_b.id,
        source_key=f"S2-B-{suffix}",
        entity_type="ACCOUNT",
        entity_subtype="COMPANY",
        access_label="restricted_vip",
        status="ACTIVE",
        record_payload={"legal_name": "Cong ty S2", "tax_code": "0319999991"},
        created_at=now_dt,
        updated_at=now_dt,
    )
    session.add_all([rec_a, rec_b])
    session.flush()

    ver_a, _ = save_version(
        session,
        rec_a,
        batch_id=batch_a.id,
        payload=rec_a.record_payload,
        checksum=payload_checksum(rec_a.record_payload),
        row_anchor_hash=f"anchor-a-{suffix}",
    )
    ver_b, _ = save_version(
        session,
        rec_b,
        batch_id=batch_b.id,
        payload=rec_b.record_payload,
        checksum=payload_checksum(rec_b.record_payload),
        row_anchor_hash=f"anchor-b-{suffix}",
    )

    run = MatchingRun(
        run_code=f"RUN-S2-{suffix}",
        entity_pool="ACCOUNT",
        status="COMPLETED",
        total_candidates=1,
    )
    session.add(run)
    session.flush()

    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=rec_a.id,
        right_source_record_id=rec_b.id,
        left_source_record_version_id=ver_a.id,
        right_source_record_version_id=ver_b.id,
        entity_type="ACCOUNT",
        total_score=95.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="MERGE_CANDIDATE",
        same_entity_blocked=False,
        weak_evidence_only=False,
        version=1,
    )
    session.add(pair)
    session.flush()

    prov = f"left={ver_a.id}:right={ver_b.id}:norm_ver=1.0"
    session.add(
        CandidatePairEvidence(
            candidate_pair_id=pair.id,
            rule_name="RULE_TAX_ID",
            field_name="tax_id",
            evidence_direction="POSITIVE",
            similarity_score=100.0,
            evidence_weight=0.35,
            provenance=prov,
            method="EXACT_NORM",
            blocks_same_entity=False,
            sufficient_alone=True,
            explanation="Exact tax_code match.",
        )
    )
    task = ReviewTask(
        task_code=f"TSK-S2-{suffix}",
        task_type="PAIR_REVIEW",
        candidate_pair_id=pair.id,
        status="OPEN",
        priority="HIGH",
        created_at=now_dt,
        updated_at=now_dt,
    )
    session.add(task)
    session.commit()
    return {
        "batch_a": batch_a,
        "rec_a": rec_a,
        "rec_b": rec_b,
        "ver_a": ver_a,
        "ver_b": ver_b,
        "pair": pair,
        "task": task,
    }


def test_canonical_activation_and_write_endpoints_fail_closed_with_rbac(client, db_session):
    actors = _seed_rbac_actors(db_session)
    _seed_safe_pair_and_task(db_session, suffix="10")

    targets = [
        ("POST", "/api/canonical/activate-singletons", {"entity_pool": "ACCOUNT"}, "CANONICAL_ACTIVATION_POLICY_UNAVAILABLE"),
        ("POST", "/api/canonical/resolve-contacts", None, "CANONICAL_WRITE_POLICY_UNAVAILABLE"),
        ("POST", "/api/canonical/golden-records", None, "CANONICAL_WRITE_POLICY_UNAVAILABLE"),
    ]

    for _, path, body, expected_code in targets:
        # 1. Missing and invalid JWT -> 401
        r_missing = client.post(path, json=body) if body is not None else client.post(path)
        assert r_missing.status_code == 401
        r_invalid = client.post(
            path,
            headers={"Authorization": "Bearer invalid.jwt.token"},
            json=body,
        ) if body is not None else client.post(
            path,
            headers={"Authorization": "Bearer invalid.jwt.token"},
        )
        assert r_invalid.status_code == 401

        # 2. Inactive user, unauthorized roles, and JWT spoofing -> 403
        for hdr_key in (
            "revoked_admin_headers",
            "steward_headers",
            "auditor_headers",
            "guest_headers",
            "spoof_steward_headers",
        ):
            r_forb = (
                client.post(path, headers=actors[hdr_key], json=body)
                if body is not None
                else client.post(path, headers=actors[hdr_key])
            )
            assert r_forb.status_code == 403, f"Expected 403 for {hdr_key} on {path}"

        # 3. Even active APPROVER and ADMINISTRATOR MUST fail closed until W07 policy exists
        for hdr_key in ("approver_headers", "admin_headers"):
            r_closed = (
                client.post(path, headers=actors[hdr_key], json=body)
                if body is not None
                else client.post(path, headers=actors[hdr_key])
            )
            assert r_closed.status_code == 403, f"Expected fail-closed 403 for {hdr_key} on {path}"
            assert r_closed.json()["detail"]["code"] == expected_code

    assert db_session.query(CanonicalEntity).count() == 0
    assert db_session.query(CanonicalMembership).count() == 0
    assert db_session.query(EntityRelationship).count() == 0
    assert db_session.query(CanonicalField).count() == 0


def test_canonical_ingest_match_all_and_entities_rbac_and_access_label_fail_closed(client, db_session):
    actors = _seed_rbac_actors(db_session)
    fix = _seed_safe_pair_and_task(db_session, suffix="11")

    # Seed one safe entity (internal_sales) and one restricted entity (restricted_vip)
    now_dt = datetime.now(timezone.utc)
    canon_safe = CanonicalEntity(
        canonical_code="CAN-ACC-SAFE0001",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_at=now_dt,
        updated_at=now_dt,
    )
    canon_restricted = CanonicalEntity(
        canonical_code="CAN-ACC-RESTR001",
        entity_type="ACCOUNT",
        status="ACTIVE",
        created_at=now_dt,
        updated_at=now_dt,
    )
    db_session.add_all([canon_safe, canon_restricted])
    db_session.flush()
    db_session.add_all(
        [
            CanonicalMembership(
                canonical_entity_id=canon_safe.id,
                source_record_id=fix["rec_a"].id,
                source_record_version_id=fix["ver_a"].id,
                entity_type="ACCOUNT",
                valid_from=now_dt,
                status="USABLE",
                created_at=now_dt,
            ),
            CanonicalMembership(
                canonical_entity_id=canon_restricted.id,
                source_record_id=fix["rec_b"].id,
                source_record_version_id=fix["ver_b"].id,
                entity_type="ACCOUNT",
                valid_from=now_dt,
                status="USABLE",
                created_at=now_dt,
            ),
        ]
    )
    db_session.commit()

    # /api/canonical/ingest and /match-all reject unauthenticated / inactive / non-steward roles
    for path, payload in (
        ("/api/canonical/ingest", {"file_path": "data/sample_csv/accounts_source_a.csv", "source_code": "CRM_A", "entity_pool": "ACCOUNT"}),
        ("/api/canonical/match-all", None),
    ):
        r401 = client.post(path, json=payload) if payload is not None else client.post(path)
        assert r401.status_code == 401
        for bad_hdr in ("revoked_admin_headers", "auditor_headers", "approver_headers", "guest_headers"):
            r403 = (
                client.post(path, headers=actors[bad_hdr], json=payload)
                if payload is not None
                else client.post(path, headers=actors[bad_hdr])
            )
            assert r403.status_code == 403

    # /api/canonical/entities: 401 unauthenticated, 403 guest/revoked
    assert client.get("/api/canonical/entities").status_code == 401
    assert client.get("/api/canonical/entities", headers={"Authorization": "Bearer bad"}).status_code == 401
    assert client.get("/api/canonical/entities", headers=actors["guest_headers"]).status_code == 403
    assert client.get("/api/canonical/entities", headers=actors["revoked_admin_headers"]).status_code == 403

    # Neither non-admin nor ADMINISTRATOR may view restricted_vip entities or counts;
    # authorized active roles with RECORD_VIEW/AUDIT_VIEW only see metadata for safe baseline entities.
    for role_hdr in ("steward_headers", "approver_headers", "auditor_headers", "admin_headers"):
        r_ent = client.get("/api/canonical/entities", headers=actors[role_hdr])
        assert r_ent.status_code == 200, r_ent.text
        body = r_ent.json()
        assert body["total"] == 1
        assert len(body["entities"]) == 1
        ent = body["entities"][0]
        assert ent["canonical_code"] == "CAN-ACC-SAFE0001"
        assert "record_payload" not in str(body)
        assert "RESTR001" not in str(body)

        # Direct detail lookup for restricted_vip entity MUST fail closed 403 even for ADMINISTRATOR
        r_restr = client.get(f"/api/canonical/entities/{canon_restricted.id}", headers=actors[role_hdr])
        assert r_restr.status_code == 403
        assert r_restr.json()["detail"]["code"] == "ACCESS_LABEL_RESTRICTED"


def test_revoked_db_permission_rejects_even_with_active_role_and_jwt_claim(client, db_session):
    actors = _seed_rbac_actors(db_session)
    fix = _seed_safe_pair_and_task(db_session, suffix="12")
    task_id = str(fix["task"].id)

    # Steward submits proposal
    r_prop = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Exact tax match verified for permission revocation test.",
        },
    )
    assert r_prop.status_code == 200, r_prop.text
    prop_id = r_prop.json()["proposal_id"]

    # Revoke DECISION_APPROVE from APPROVER role_permissions in DB (leaving RECORD_VIEW intact)
    db_session.query(RolePermission).filter_by(
        role_id=actors["roles"]["APPROVER"].id,
        permission_id=actors["perms"]["DECISION_APPROVE"].id,
    ).delete()
    db_session.commit()

    # Forged JWT with APPROVER + DECISION_APPROVE claim must STILL be rejected 403 from DB
    forged_h = {
        "Authorization": f"Bearer {create_access_token(actors['approver'].id, actors['approver'].username, roles=['APPROVER'], permissions=['DECISION_APPROVE'])}"
    }
    r_adj = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=forged_h,
        json={
            "task_id": task_id,
            "action": "APPROVE",
            "expected_proposal_id": prop_id,
        },
    )
    assert r_adj.status_code == 403, r_adj.text
    assert db_session.query(ReviewDecision).count() == 0


def test_proposal_supersession_before_defer_requires_expected_proposal_id(client, db_session):
    actors = _seed_rbac_actors(db_session)
    fix = _seed_safe_pair_and_task(db_session, suffix="13")
    task_id = str(fix["task"].id)

    # 1. Steward submits proposal A
    r_p1 = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DISTINCT",
            "decision_rationale": "Initial DISTINCT proposal A reviewed by checker.",
        },
    )
    assert r_p1.status_code == 200, r_p1.text
    p1 = r_p1.json()

    # 2. Steward replaces A with proposal B (no DEFER occurred)
    r_p2 = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Superseded DUPLICATE proposal B replacing A.",
        },
    )
    assert r_p2.status_code == 200, r_p2.text
    p2 = r_p2.json()
    assert p2["proposal_id"] != p1["proposal_id"]

    # 3. Checker sending stale expected_proposal_id=p1 -> 409 Conflict
    r_stale = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": task_id,
            "action": "APPROVE",
            "expected_proposal_id": p1["proposal_id"],
        },
    )
    assert r_stale.status_code == 409, r_stale.text

    # 4. Checker omitting expected_proposal_id after supersession -> 409 Conflict (must NOT silently approve p2)
    r_omitted = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": task_id,
            "action": "APPROVE",
            "adjudication_notes": "Approving without expected_proposal_id should fail closed.",
        },
    )
    assert r_omitted.status_code == 409, r_omitted.text
    assert "superseded" in r_omitted.json()["detail"].lower()
    assert db_session.query(ReviewDecision).count() == 0

    # 5. Checker sending matching expected_proposal_id=p2 + expected_candidate_version -> 200 OK
    r_ok = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": task_id,
            "action": "APPROVE",
            "expected_proposal_id": p2["proposal_id"],
            "expected_candidate_version": p2["evidence_snapshot"]["candidate_version"],
            "expected_snapshot_fingerprint": p2["evidence_snapshot"]["snapshot_fingerprint"],
        },
    )
    assert r_ok.status_code == 200, r_ok.text
    assert r_ok.json()["status"] == "APPROVED"
    assert r_ok.json()["identity_link_activated"] is False
    assert db_session.query(CanonicalEntity).count() == 0
    assert db_session.query(CanonicalMembership).count() == 0


def test_real_concurrent_approvers_and_rollback_on_sqlite_alembic_head(tmp_path, sqlite_migrate):
    db_path = tmp_path / "w07_s2_conc.db"
    sqlite_migrate(db_path, "head", foreign_keys=True)
    engine = create_engine(
        f"sqlite:///{db_path.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )

    @event.listens_for(engine, "connect")
    def _fk(dbapi_conn, _):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.execute("PRAGMA busy_timeout=30000")
        cur.close()

    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    setup_sess = SessionLocal()
    try:
        actors = _seed_rbac_actors(setup_sess)
        fix = _seed_safe_pair_and_task(setup_sess, suffix="14")
        task_id = str(fix["task"].id)
    finally:
        setup_sess.close()

    def override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        with TestClient(app) as tc:
            r_prop = tc.post(
                f"/api/review/tasks/{task_id}/proposal",
                headers=actors["steward_headers"],
                json={
                    "task_id": task_id,
                    "decision_type": "DUPLICATE",
                    "decision_rationale": "Concurrent adjudication test proposal.",
                },
            )
            assert r_prop.status_code == 200, r_prop.text
            prop = r_prop.json()

            barrier = Barrier(2)

            def approve_race(hdr):
                barrier.wait(timeout=10)
                return tc.post(
                    f"/api/review/tasks/{task_id}/adjudicate",
                    headers=hdr,
                    json={
                        "task_id": task_id,
                        "action": "APPROVE",
                        "expected_proposal_id": prop["proposal_id"],
                        "expected_candidate_version": prop["evidence_snapshot"]["candidate_version"],
                        "expected_snapshot_fingerprint": prop["evidence_snapshot"]["snapshot_fingerprint"],
                    },
                )

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(approve_race, actors["approver_headers"])
                f2 = pool.submit(approve_race, actors["approver2_headers"])
                res1 = f1.result(timeout=15)
                res2 = f2.result(timeout=15)

            assert sorted([res1.status_code, res2.status_code]) == [200, 409]
    finally:
        app.dependency_overrides.pop(get_db, None)

    verify_sess = SessionLocal()
    try:
        assert verify_sess.query(ReviewDecision).filter_by(review_task_id=uuid.UUID(task_id)).count() == 1
        assert verify_sess.query(AuditEvent).filter_by(event_type="DECISION_APPROVED").count() == 1
        assert verify_sess.query(CanonicalEntity).count() == 0
        assert verify_sess.query(CanonicalMembership).count() == 0
    finally:
        verify_sess.close()
        engine.dispose()


def test_defer_resubmit_stale_source_version_and_mid_tx_rollback(client, db_session, monkeypatch):
    actors = _seed_rbac_actors(db_session)
    fix = _seed_safe_pair_and_task(db_session, suffix="15")
    task_id = str(fix["task"].id)

    # 1. Submit P1 then DEFER
    p1 = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Initial proposal before DEFER.",
        },
    ).json()
    r_def = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": task_id,
            "action": "DEFER",
            "adjudication_notes": "Need tax certificate verification.",
            "expected_proposal_id": p1["proposal_id"],
        },
    )
    assert r_def.status_code == 200 and r_def.json()["status"] == "DEFERRED"
    assert db_session.query(ReviewDecision).count() == 0

    # 2. Resubmit P2 after DEFER
    p2 = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "Resubmitted proposal P2 with updated evidence.",
        },
    ).json()
    # Omitting expected_proposal_id or using stale P1 -> 409 Conflict
    assert (
        client.post(
            f"/api/review/tasks/{task_id}/adjudicate",
            headers=actors["approver_headers"],
            json={"task_id": task_id, "action": "APPROVE"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            f"/api/review/tasks/{task_id}/adjudicate",
            headers=actors["approver_headers"],
            json={"task_id": task_id, "action": "APPROVE", "expected_proposal_id": p1["proposal_id"]},
        ).status_code
        == 409
    )

    # 3. Mid-transaction audit failure during APPROVE rolls back ReviewDecision cleanly
    from backend.review.approval_service import ApprovalService

    def fail_audit(*args, **kwargs):
        raise RuntimeError("Simulated audit write failure")

    with monkeypatch.context() as m:
        m.setattr(ApprovalService, "_record_audit", fail_audit)
        r_fail = client.post(
            f"/api/review/tasks/{task_id}/adjudicate",
            headers=actors["approver_headers"],
            json={
                "task_id": task_id,
                "action": "APPROVE",
                "expected_proposal_id": p2["proposal_id"],
            },
        )
        assert r_fail.status_code == 409 or r_fail.status_code == 500
    assert db_session.query(ReviewDecision).count() == 0
    assert db_session.query(AuditEvent).filter_by(event_type="DECISION_APPROVED").count() == 0
    assert db_session.get(ReviewTask, fix["task"].id).status == "IN_PROGRESS"

    # 4. New source version arrives during review -> stale evidence blocks APPROVE even when expected_snapshot_fingerprint omitted
    new_payload = {"legal_name": "Cong ty S2 Renamed", "tax_code": "0319999991"}
    save_version(
        db_session,
        fix["rec_a"],
        batch_id=fix["batch_a"].id,
        payload=new_payload,
        checksum=payload_checksum(new_payload),
        row_anchor_hash="anchor-a-v2-15",
    )
    db_session.commit()

    r_stale_src = client.post(
        f"/api/review/tasks/{task_id}/adjudicate",
        headers=actors["approver_headers"],
        json={
            "task_id": task_id,
            "action": "APPROVE",
            "expected_proposal_id": p2["proposal_id"],
        },
    )
    assert r_stale_src.status_code == 409
    assert "stale" in r_stale_src.json()["detail"].lower()
    assert db_session.query(ReviewDecision).count() == 0
    assert db_session.query(CanonicalEntity).count() == 0
    assert db_session.query(CanonicalMembership).count() == 0
