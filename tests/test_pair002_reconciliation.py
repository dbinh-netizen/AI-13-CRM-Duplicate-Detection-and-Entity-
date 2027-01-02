"""PAIR-002 end-to-end safety regression (ACC-2010 vs ACC-2015)."""

from backend.canonical.matching_pipeline_service import build_source_record_input
from backend.matching.evidence_builder import EvidenceBuilder
from backend.matching.similarity_scorer import AttributeStatus, SimilarityScorer
from backend.models.intake import SourceRecord, SourceRecordVersion, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.review.security import create_access_token, get_password_hash
from backend.models.access_control import Permission, Role, RolePermission, User, UserRole
from backend.review.evidence_snapshot import build_pair_evidence_snapshot
from backend.services.matcher import generate_exact_candidate_pairs


SYNTHETIC_ACC_A_CSV = (
    "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
    "ACC-2010,ERP_NORTH,COMPANY,Công ty CP Cơ khí Công nghiệp Đại Nam,"
    "0314892100,02838991122,sales@dainam-ind.vn,\"Quận 12, TP.HCM\"\n"
)

SYNTHETIC_ACC_B_CSV = (
    "source_key,source_system,entity_type,legal_name,tax_code,phone,email,address\n"
    "ACC-2015,CRM_SOUTH,BRANCH,Chi nhánh Công ty CP Cơ khí Đại Nam - Nhà máy Bình Dương,"
    "0314892100-001,02838991122,sales@dainam-ind.vn,\"KCN VSIP 1, Thuận An, Bình Dương\"\n"
)


def test_pair002_reconcile_backend_mapping_and_hold_identity_conflict(
    client, db_session, tmp_path
):
    """Reproduce and hold PAIR-002 through Matching Engine, persistence, and Candidate API."""
    role = Role(role_code="DATA_STEWARD", role_name="Data Steward")
    db_session.add(role)
    db_session.flush()
    for p_code, mod in (("RECORD_VIEW", "intake"), ("TASK_REVIEW", "review"), ("DECISION_PROPOSE", "review")):
        perm = db_session.query(Permission).filter_by(permission_code=p_code).first()
        if perm is None:
            perm = Permission(permission_code=p_code, module=mod)
            db_session.add(perm)
            db_session.flush()
        db_session.add(RolePermission(role_id=role.id, permission_id=perm.id))
    user = User(
        username="pair002_steward",
        email="pair002@example.com",
        full_name="PAIR002 Steward",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(UserRole(user_id=user.id, role_id=role.id))
    db_session.commit()
    token = create_access_token(user_id=user.id, username=user.username, roles=["DATA_STEWARD"])
    headers = {"Authorization": f"Bearer {token}"}

    csv_a = tmp_path / "pair002_a.csv"
    csv_b = tmp_path / "pair002_b.csv"
    csv_a.write_text(SYNTHETIC_ACC_A_CSV, encoding="utf-8")
    csv_b.write_text(SYNTHETIC_ACC_B_CSV, encoding="utf-8")

    res_a = client.post(
        "/api/canonical/ingest",
        headers=headers,
        json={"file_path": str(csv_a), "source_code": "CRM_A", "entity_pool": "ACCOUNT"},
    )
    res_b = client.post(
        "/api/canonical/ingest",
        headers=headers,
        json={"file_path": str(csv_b), "source_code": "CRM_B", "entity_pool": "ACCOUNT"},
    )
    assert res_a.status_code == 200, res_a.text
    assert res_b.status_code == 200, res_b.text

    rec_2010 = db_session.query(SourceRecord).filter_by(source_key="ACC-2010").one()
    rec_2015 = db_session.query(SourceRecord).filter_by(source_key="ACC-2015").one()
    sys_a = db_session.query(SourceSystem).filter_by(id=rec_2010.source_system_id).one()
    sys_b = db_session.query(SourceSystem).filter_by(id=rec_2015.source_system_id).one()

    # 1. Mapping SourceRecord -> SourceRecordInput (đã truyền entity_subtype & entity_level)
    inp_a = build_source_record_input(rec_2010, sys_a.source_code)
    inp_b = build_source_record_input(rec_2015, sys_b.source_code)
    assert inp_a.entity_subtype == "COMPANY"
    assert inp_b.entity_subtype == "BRANCH"

    # 2. Preview Matcher vẫn phát hiện PARENT_BRANCH_RELATIONSHIP
    preview_res = generate_exact_candidate_pairs([rec_2010.record_payload, rec_2015.record_payload])
    assert preview_res["total_candidates"] == 1
    assert preview_res["candidates"][0]["proposed_category"] == "RELATED_BUT_DISTINCT"
    assert "PARENT_BRANCH_RELATIONSHIP" in preview_res["candidates"][0]["conflicts"]

    # 3. Matching Engine phải giữ score nhưng phát hiện quan hệ pháp nhân khác cấp.
    scorer = SimilarityScorer(entity_pool="ACCOUNT")
    scoring_res = scorer.score_candidate_pair(inp_a, inp_b)
    assert scoring_res.total_score == 85.9
    assert scoring_res.attribute_scores["TAX_ID"].status == AttributeStatus.MATCH
    assert "Branch/Headquarter" in scoring_res.attribute_scores["TAX_ID"].explanation
    assert "PARENT_BRANCH_RELATIONSHIP" in scoring_res.conflicts_detected

    # 4. Chạy Matching Pipeline -> DB persistence
    match_res = client.post("/api/canonical/match-all", headers=headers)
    assert match_res.status_code == 200, match_res.text
    assert match_res.json()["status"] == "SUCCESS"

    db_pair = db_session.query(CandidatePair).one()
    db_session.refresh(db_pair)
    assert str(db_pair.left_source_record_id) < str(db_pair.right_source_record_id)
    assert db_pair.total_score == 85.9
    assert db_pair.proposed_category == "HOLD_CONFLICT"
    assert db_pair.same_entity_blocked is True
    source_versions = {
        str(rec_2010.id): str(
            db_session.query(SourceRecordVersion).filter_by(
                source_record_id=rec_2010.id, is_current=True
            ).one().id
        ),
        str(rec_2015.id): str(
            db_session.query(SourceRecordVersion).filter_by(
                source_record_id=rec_2015.id, is_current=True
            ).one().id
        ),
    }
    assert source_versions[str(db_pair.left_source_record_id)] == str(
        db_pair.left_source_record_version_id
    )
    assert source_versions[str(db_pair.right_source_record_id)] == str(
        db_pair.right_source_record_version_id
    )

    # Regression Backend fix: explanation từ EvidenceBuilder được lưu đầy đủ xuống DB
    db_evidences = (
        db_session.query(CandidatePairEvidence)
        .filter_by(candidate_pair_id=db_pair.id)
        .all()
    )
    assert len(db_evidences) == 6
    tax_ev = [e for e in db_evidences if e.rule_name == "RULE_TAX_ID"][0]
    assert tax_ev.explanation is not None
    assert "Branch/Headquarter" in tax_ev.explanation
    hierarchy_conflict = next(
        e for e in db_evidences
        if e.field_name == "parent_branch_relationship"
    )
    assert hierarchy_conflict.blocks_same_entity is True
    assert hierarchy_conflict.left_raw_value != hierarchy_conflict.right_raw_value
    expected_provenance = (
        f"left={db_pair.left_source_record_version_id}:"
        f"right={db_pair.right_source_record_version_id}:norm_ver=1.0"
    )
    assert {item.provenance for item in db_evidences} == {expected_provenance}
    assert {item.policy_version for item in db_evidences} == {"1.0-EXPERIMENTAL"}

    # 5. Candidate List API mapping source_system_code, record_type, entity_subtype, explanation
    api_res = client.get("/api/candidates")
    assert api_res.status_code == 200, api_res.text
    api_pair = api_res.json()["candidates"][0]
    assert api_pair["id"] == str(db_pair.id)
    assert {api_pair["left_source_key"], api_pair["right_source_key"]} == {"ACC-2010", "ACC-2015"}
    assert {api_pair["left_source_system_code"], api_pair["right_source_system_code"]} == {"CRM_A", "CRM_B"}
    assert api_pair["left_record_type"] == "ACCOUNT"
    assert api_pair["right_record_type"] == "ACCOUNT"
    assert {api_pair["left_entity_subtype"], api_pair["right_entity_subtype"]} == {"COMPANY", "BRANCH"}
    assert api_pair["same_entity_blocked"] is True
    assert api_pair["version"] == 1
    api_tax_ev = [e for e in api_pair["evidence"] if e["rule_name"] == "RULE_TAX_ID"][0]
    assert "Branch/Headquarter" in api_tax_ev["explanation"]
    assert api_tax_ev["weighted_score"] == round(
        api_tax_ev["similarity_score"] * api_tax_ev["evidence_weight"], 4
    )
    address_ev = next(
        e for e in api_pair["evidence"] if e["field_name"] == "address"
    )
    address_values_by_key = {
        api_pair["left_source_key"]: address_ev["left_raw_value"],
        api_pair["right_source_key"]: address_ev["right_raw_value"],
    }
    assert address_values_by_key == {
        "ACC-2010": "Quận 12, TP.HCM",
        "ACC-2015": "KCN VSIP 1, Thuận An, Bình Dương",
    }
    matching_evidence = api_pair["matching_evidence"]
    assert "1.0-EXPERIMENTAL" in matching_evidence["rule_version"]
    assert "parent_branch_relationship" in matching_evidence["conflict_flags"]
    assert matching_evidence["candidate_generation_reasons"]
    assert any("human review" in limitation for limitation in matching_evidence["evidence_limitations"])

    # 6. Candidate Detail & Evidence API cũng bảo toàn chính xác
    detail_res = client.get(f"/api/candidates/{db_pair.id}", headers=headers)
    assert detail_res.status_code == 200, detail_res.text
    detail_body = detail_res.json()
    subtypes_by_key = {
        detail_body["left_record"]["source_key"]: detail_body["left_record"]["entity_subtype"],
        detail_body["right_record"]["source_key"]: detail_body["right_record"]["entity_subtype"],
    }
    assert subtypes_by_key == {"ACC-2010": "COMPANY", "ACC-2015": "BRANCH"}
    assert detail_body["same_entity_blocked"] is True
    assert "parent_branch_relationship" in detail_body["matching_evidence"]["conflict_flags"]
    assert detail_body["evidence_is_stale"] is False
    assert detail_body["matching_evidence"]["freshness_status"] == "VERIFIED_FRESH"
    assert detail_body["matching_evidence"]["source_versions"]["matching"]
    assert detail_body["matching_evidence"]["source_versions"]["current_left"]
    assert detail_body["matching_evidence"]["source_versions"]["current_right"]
    snapshot = detail_body["matching_evidence"]["evidence_snapshot"]
    expected_snapshot = build_pair_evidence_snapshot(db_session, db_pair.id)
    assert snapshot["candidate_pair_id"] == str(db_pair.id)
    assert snapshot["source_record_ids"] == [
        str(db_pair.left_source_record_id),
        str(db_pair.right_source_record_id),
    ]
    assert snapshot["matching_source_record_versions"]["left_version_id"] == str(
        db_pair.left_source_record_version_id
    )
    assert snapshot["matching_source_record_versions"]["right_version_id"] == str(
        db_pair.right_source_record_version_id
    )
    assert snapshot["evidence_ids"] == expected_snapshot["evidence_ids"]
    assert snapshot["policy_versions"] == ["1.0-EXPERIMENTAL"]
    assert snapshot["snapshot_fingerprint"] == expected_snapshot["snapshot_fingerprint"]

    ev_res = client.get(f"/api/candidates/{db_pair.id}/evidence", headers=headers)
    assert ev_res.status_code == 200, ev_res.text
    evidence_body = ev_res.json()
    assert evidence_body["evidence_count"] == 6
    assert evidence_body["candidate_version"] == 1
    assert evidence_body["matching_evidence"]["conflict_flags"] == ["parent_branch_relationship"]
    assert evidence_body["matching_evidence"]["evidence_snapshot"] == snapshot

    replay_res = client.post("/api/canonical/match-all", headers=headers)
    assert replay_res.status_code == 200, replay_res.text
    replay_pairs = (
        db_session.query(CandidatePair)
        .filter(
            CandidatePair.left_source_record_id == db_pair.left_source_record_id,
            CandidatePair.right_source_record_id == db_pair.right_source_record_id,
        )
        .order_by(CandidatePair.matching_run_id)
        .all()
    )
    assert len(replay_pairs) == 2
    replay_pair = next(item for item in replay_pairs if item.id != db_pair.id)
    assert replay_pair.total_score == db_pair.total_score
    assert replay_pair.proposed_category == db_pair.proposed_category
    assert replay_pair.same_entity_blocked is db_pair.same_entity_blocked
    assert replay_pair.left_source_record_version_id == db_pair.left_source_record_version_id
    assert replay_pair.right_source_record_version_id == db_pair.right_source_record_version_id

    def evidence_content(pair_id):
        rows = (
            db_session.query(CandidatePairEvidence)
            .filter_by(candidate_pair_id=pair_id)
            .all()
        )
        return sorted(
            (
                item.rule_name,
                item.field_name,
                item.left_raw_value,
                item.right_raw_value,
                item.left_normalized_value,
                item.right_normalized_value,
                item.similarity_score,
                item.evidence_direction,
                item.evidence_weight,
                item.blocks_same_entity,
                item.sufficient_alone,
                item.explanation,
                item.policy_version,
                item.provenance,
            )
            for item in rows
        )

    assert evidence_content(db_pair.id) == evidence_content(replay_pair.id)
