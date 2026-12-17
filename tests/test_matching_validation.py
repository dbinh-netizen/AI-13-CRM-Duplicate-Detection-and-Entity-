
import pytest

from backend.services.matcher import compare_pair


def make_record(source_key, name):
    return {
        "source_key": source_key,
        "entity_type": "ACCOUNT",
        "norm_name_accent": name,
        "norm_name_no_accent": name,
        "tax_root": "0123456789",
        "tax_code": "0123456789",
        "norm_phone": "0901234567",
    }


@pytest.mark.parametrize(
    "left_name, right_name",
    [
        ("", ""),
        ("", "CONG TY ABC"),
        ("CONG TY ABC", ""),
        ("   ", "   "),
    ],
)
def test_missing_legal_name_has_no_name_evidence(
    left_name, right_name
):
    """Tên trống không được coi là bằng chứng trùng tên."""

    left = make_record("TEST-A", left_name)
    right = make_record("TEST-B", right_name)

    result = compare_pair(left, right)

    assert not any(
        "Tương đồng Tên" in reason
        for reason in result["reasons"]
    ), f"Invalid name evidence: {result}"


def test_valid_matching_names_have_name_evidence():
    """Tên hợp lệ giống nhau có bằng chứng exact matching."""

    left = make_record("TEST-A", "CONG TY ABC")
    right = make_record("TEST-B", "CONG TY ABC")

    result = compare_pair(left, right)

    assert result is not None
    assert result["similarity_score"] == 95.0

    assert any(
        "Trùng khớp Tên chuẩn hóa" in reason
        for reason in result["reasons"]
    )

    assert not any(
        "Tương đồng Tên" in reason
        for reason in result["reasons"]
    )


def test_valid_matching_names_have_fuzzy_evidence():
    """Tên hợp lệ có bằng chứng tương đồng khi bật fuzzy."""

    left = make_record("TEST-A", "CONG TY ABC")
    right = make_record("TEST-B", "CONG TY ABC")

    result = compare_pair(left, right, enable_fuzzy=True)

    assert result is not None
    assert result["similarity_score"] == 95.0

    assert any(
        "Tương đồng Tên" in reason
        for reason in result["reasons"]
    )


@pytest.mark.parametrize(
    "left_name, right_name",
    [
        ("", ""),
        (None, None),
        ("", "CONG TY ABC"),
        ("CONG TY ABC", ""),
        ("   ", "   "),
        ("\t\n ", "  "),
        (None, "CONG TY ABC"),
    ],
)
def test_bug01_preview_matcher_pipeline_no_name_evidence_on_empty_or_whitespace(
    left_name, right_name
):
    """BUG-01: CSV Preview Matcher (exact + fuzzy) không chuyển tên trống/whitespace thành bằng chứng khớp tên."""
    from backend.services.matcher import generate_exact_candidate_pairs
    from backend.services.normalizer import enrich_normalized_fields

    raw_left = {
        "source_key": "PREVIEW-A",
        "entity_type": "COMPANY",
        "legal_name": left_name,
        "tax_code": "0123456789",
        "phone": "0901234567",
    }
    raw_right = {
        "source_key": "PREVIEW-B",
        "entity_type": "COMPANY",
        "legal_name": right_name,
        "tax_code": "0123456789",
        "phone": "0901234567",
    }

    exact_res = generate_exact_candidate_pairs([raw_left, raw_right])
    assert exact_res["total_candidates"] == 1
    cand = exact_res["candidates"][0]
    assert cand["similarity_score"] == 75.0
    assert not any(
        "Tên" in reason for reason in cand["reasons"]
    ), f"Unexpected name evidence in exact match: {cand}"

    fuzzy_res = compare_pair(
        enrich_normalized_fields(raw_left),
        enrich_normalized_fields(raw_right),
        enable_fuzzy=True,
    )
    assert fuzzy_res is not None
    assert fuzzy_res["similarity_score"] == 75.0
    assert not any(
        "Tên" in reason for reason in fuzzy_res["reasons"]
    ), f"Unexpected name evidence in fuzzy match: {fuzzy_res}"


@pytest.mark.parametrize(
    "entity_pool, left_name, right_name",
    [
        ("ACCOUNT", "", ""),
        ("ACCOUNT", "   ", "   "),
        ("ACCOUNT", "", "CONG TY ABC"),
        ("ACCOUNT", "CONG TY ABC", "   "),
        ("CONTACT", "", ""),
        ("CONTACT", "   ", "NGUYEN VAN A"),
    ],
)
def test_bug01_official_matching_engine_treats_empty_name_as_missing_neutral(
    entity_pool, left_name, right_name
):
    """BUG-01: SimilarityScorer & EvidenceBuilder chính thức coi tên trống/whitespace là MISSING/NEUTRAL."""
    from backend.matching.blocking_engine import SourceRecordInput
    from backend.matching.evidence_builder import EvidenceBuilder
    from backend.matching.similarity_scorer import (
        AttributeStatus,
        SignalDirection,
        SimilarityScorer,
    )

    attr_key = "COMPANY_NAME" if entity_pool == "ACCOUNT" else "CONTACT_NAME"
    rule_key = f"RULE_{attr_key}"

    left = SourceRecordInput(
        source_record_id="00000000-0000-4000-8000-000000000011",
        source_system_code="CRM_A" if entity_pool == "ACCOUNT" else "CRM_C",
        entity_type=entity_pool,
        source_key="SIM-L",
        tax_code="0123456789" if entity_pool == "ACCOUNT" else None,
        tax_code_root="0123456789" if entity_pool == "ACCOUNT" else None,
        phone_clean="0901234567",
        primary_name=left_name,
        normalized_name=left_name.strip(),
    )
    right = SourceRecordInput(
        source_record_id="00000000-0000-4000-8000-000000000012",
        source_system_code="CRM_B" if entity_pool == "ACCOUNT" else "CRM_C",
        entity_type=entity_pool,
        source_key="SIM-R",
        tax_code="0123456789" if entity_pool == "ACCOUNT" else None,
        tax_code_root="0123456789" if entity_pool == "ACCOUNT" else None,
        phone_clean="0901234567",
        primary_name=right_name,
        normalized_name=right_name.strip(),
    )

    scorer = SimilarityScorer(entity_pool=entity_pool)
    score_res = scorer.score_candidate_pair(left, right)

    name_detail = score_res.attribute_scores[attr_key]
    assert name_detail.status == AttributeStatus.MISSING
    assert name_detail.similarity_score == 0.0
    assert name_detail.weighted_score == 0.0
    assert name_detail.signal_direction == SignalDirection.NEUTRAL
    assert attr_key in score_res.missing_attributes

    score_res.attribute_scores[attr_key] = name_detail.model_copy(
        update={"explanation": f"Exact normalized {attr_key} match."}
    )
    builder = EvidenceBuilder(entity_pool=entity_pool)
    pkg = builder.build_evidence(
        candidate_pair_id="00000000-0000-4000-8000-000000000013",
        left=left,
        right=right,
        scoring_result=score_res,
    )
    name_ev = [ev for ev in pkg.evidence_items if ev.rule_name == rule_key]
    assert len(name_ev) == 1
    assert name_ev[0].evidence_direction == "NEUTRAL"
    assert name_ev[0].similarity_score is None
    assert "missing" in name_ev[0].explanation.lower()
    assert "match" not in name_ev[0].explanation.lower()


@pytest.mark.parametrize(
    "payload",
    [
        {"file_path": "", "source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        {"file_path": "   ", "source_code": "CRM_A", "entity_pool": "ACCOUNT"},
        {"file_path": "data/sample_csv/accounts_source_a.csv", "source_code": "  ", "entity_pool": "ACCOUNT"},
        {"file_path": "data/sample_csv/accounts_source_a.csv", "source_code": "CRM_A", "entity_pool": "INVALID"},
    ],
)
def test_bug01_ingest_request_pydantic_validation_returns_422(client, payload):
    """BUG-01: Technical Pydantic schema validation trên POST /api/canonical/ingest."""
    from backend.review.security import create_access_token

    token = create_access_token(
        user_id="00000000-0000-4000-8000-000000000022",
        username="steward_ingest_validation",
        roles=["DATA_STEWARD"],
    )
    response = client.post(
        "/api/canonical/ingest",
        headers={"Authorization": f"Bearer {token}"},
        json=payload,
    )
    assert response.status_code == 422, response.text
def test_bug01_proposal_rationale_whitespace_returns_422(client):
    """BUG-01: ProposalSubmissionRequest từ chối rationale chỉ gồm khoảng trắng."""
    from backend.review.security import create_access_token

    token = create_access_token(
        user_id="00000000-0000-4000-8000-000000000020",
        username="steward_validation",
        roles=["DATA_STEWARD"],
    )
    task_id = "00000000-0000-4000-8000-000000000021"
    response = client.post(
        f"/api/review/tasks/{task_id}/proposal",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "task_id": task_id,
            "decision_type": "DUPLICATE",
            "decision_rationale": "     ",
        },
    )
    assert response.status_code == 422, response.text