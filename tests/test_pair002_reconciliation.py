"""PAIR-002 Reconciliation & Regression Tests (ACC-2010 vs ACC-2015).

Giai đoạn 2A W06:
- Kiểm tra mapping Backend đã hoàn thiện: SourceRecord -> SourceRecordInput
  (entity_subtype/entity_level) -> CandidatePairEvidence (explanation) ->
  Candidate API (source_system_code, record_type, entity_subtype, same_entity_blocked).
- Giữ nguyên phân định phần còn phụ thuộc AI/BA: Matching Engine (SimilarityScorer)
  hiện chưa đưa PARENT_BRANCH_RELATIONSHIP / ENTITY_LEVEL_MISMATCH vào conflicts_detected
  nên same_entity_blocked vẫn là False và proposed_category vẫn là MERGE_CANDIDATE.
"""

from backend.canonical.matching_pipeline_service import build_source_record_input
from backend.matching.evidence_builder import EvidenceBuilder
from backend.matching.similarity_scorer import AttributeStatus, SimilarityScorer
from backend.models.intake import SourceRecord, SourceSystem
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.review.security import create_access_token, get_password_hash
from backend.models.access_control import Role, User, UserRole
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


def test_pair002_reconcile_backend_mapping_and_reproduce_engine_gap(
    client, db_session, tmp_path
):
    """Đối chiếu PAIR-002 sau Giai đoạn 2A: Backend mapping đã đủ, AI/BA gap được ghi nhận rõ."""

    csv_a = tmp_path / "pair002_a.csv"
    csv_b = tmp_path / "pair002_b.csv"
    csv_a.write_text(SYNTHETIC_ACC_A_CSV, encoding="utf-8")
    csv_b.write_text(SYNTHETIC_ACC_B_CSV, encoding="utf-8")

    res_a = client.post(
        "/api/canonical/ingest",
        json={"file_path": str(csv_a), "source_code": "CRM_A", "entity_pool": "ACCOUNT"},
    )
    res_b = client.post(
        "/api/canonical/ingest",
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

    # 3. Matching Engine chính thức (chưa thay đổi weights/rules vì chờ AI/BA)
    scorer = SimilarityScorer(entity_pool="ACCOUNT")
    scoring_res = scorer.score_candidate_pair(inp_a, inp_b)
    assert scoring_res.total_score == 85.9
    assert scoring_res.attribute_scores["TAX_ID"].status == AttributeStatus.MATCH
    assert "Branch/Headquarter" in scoring_res.attribute_scores["TAX_ID"].explanation
    # Tái hiện phần còn chờ AI/BA: SimilarityScorer chưa phát conflict
    assert scoring_res.conflicts_detected == []

    # 4. Chạy Matching Pipeline -> DB persistence
    match_res = client.post("/api/canonical/match-all")
    assert match_res.status_code == 200, match_res.text
    assert match_res.json()["status"] == "SUCCESS"

    db_pair = db_session.query(CandidatePair).one()
    assert str(db_pair.left_source_record_id) < str(db_pair.right_source_record_id)
    assert db_pair.total_score == 85.9
    assert db_pair.proposed_category == "MERGE_CANDIDATE"
    assert db_pair.same_entity_blocked is False

    # Regression Backend fix: explanation từ EvidenceBuilder được lưu đầy đủ xuống DB
    db_evidences = (
        db_session.query(CandidatePairEvidence)
        .filter_by(candidate_pair_id=db_pair.id)
        .all()
    )
    assert len(db_evidences) == 5
    tax_ev = [e for e in db_evidences if e.rule_name == "RULE_TAX_ID"][0]
    assert tax_ev.explanation is not None
    assert "Branch/Headquarter" in tax_ev.explanation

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
    assert api_pair["same_entity_blocked"] is False
    assert api_pair["version"] == 1
    api_tax_ev = [e for e in api_pair["evidence"] if e["rule_name"] == "RULE_TAX_ID"][0]
    assert "Branch/Headquarter" in api_tax_ev["explanation"]

    # 6. Candidate Detail & Evidence API cũng bảo toàn chính xác
    role = Role(role_code="DATA_STEWARD", role_name="Data Steward")
    db_session.add(role)
    db_session.flush()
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

    detail_res = client.get(f"/api/candidates/{db_pair.id}", headers=headers)
    assert detail_res.status_code == 200, detail_res.text
    detail_body = detail_res.json()
    subtypes_by_key = {
        detail_body["left_record"]["source_key"]: detail_body["left_record"]["entity_subtype"],
        detail_body["right_record"]["source_key"]: detail_body["right_record"]["entity_subtype"],
    }
    assert subtypes_by_key == {"ACC-2010": "COMPANY", "ACC-2015": "BRANCH"}

    ev_res = client.get(f"/api/candidates/{db_pair.id}/evidence", headers=headers)
    assert ev_res.status_code == 200, ev_res.text
    assert ev_res.json()["evidence_count"] == 5
    assert ev_res.json()["candidate_version"] == 1
