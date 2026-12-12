from uuid import uuid4

import pytest

from backend.matching.blocking_engine import IdentifierItem, SourceRecordInput
from backend.matching.evidence_builder import EvidenceBuilder
from backend.matching.similarity_scorer import SimilarityScorer
from backend.models.intake import MatchingRun, SourceRecord
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.review.cluster_service import ClusterService
from backend.models.review import CandidateClusterMember
from backend.models.access_control import Role, User, UserRole
from backend.review.security import create_access_token, get_password_hash
from test_candidate_api import candidate_data


def _record(record_id, key, *, entity_pool="ACCOUNT", **values):
    return SourceRecordInput(
        source_record_id=record_id,
        source_system_code="CRM_TEST",
        entity_type=entity_pool,
        source_key=key,
        **values,
    )


def test_authoritative_identifiers_in_same_scope_conflict():
    left = _record(
        str(uuid4()),
        "CONTACT-A",
        entity_pool="CONTACT",
        primary_name="Alex Nguyen",
        identifiers=[
            IdentifierItem(
                identifier_type="NATIONAL_ID",
                identifier_value="ID-100",
                issuer="GOV",
                jurisdiction="VN",
                is_primary=True,
                entity_level="PERSON",
            )
        ],
    )
    right = _record(
        str(uuid4()),
        "CONTACT-B",
        entity_pool="CONTACT",
        primary_name="Alex Nguyen",
        identifiers=[
            IdentifierItem(
                identifier_type="NATIONAL_ID",
                identifier_value="ID-200",
                issuer="GOV",
                jurisdiction="VN",
                is_primary=True,
                entity_level="PERSON",
            )
        ],
    )

    result = SimilarityScorer("CONTACT").score_candidate_pair(left, right)

    assert "AUTHORITATIVE_IDENTIFIER_CONFLICT_NATIONAL_ID" in result.conflicts_detected
    package = EvidenceBuilder("CONTACT").build_evidence(uuid4(), left, right, result)
    conflict = next(
        item for item in package.evidence_items
        if item.field_name == "authoritative_identifier_conflict_national_id"
    )
    assert conflict.blocks_same_entity is True
    assert conflict.left_raw_value == "ID-100"
    assert conflict.right_raw_value == "ID-200"


def test_tax_id_formatting_is_normalized_before_conflict_detection():
    left = _record(
        str(uuid4()),
        "ACCOUNT-A",
        identifiers=[
            IdentifierItem(
                identifier_type="TAX_ID",
                identifier_value="031.489.2100",
                issuer="TAX",
                jurisdiction="VN",
                is_primary=True,
                entity_level="COMPANY",
            )
        ],
    )
    right = _record(
        str(uuid4()),
        "ACCOUNT-B",
        identifiers=[
            IdentifierItem(
                identifier_type="TAX_ID",
                identifier_value="0314892100",
                issuer="TAX",
                jurisdiction="VN",
                is_primary=True,
                entity_level="COMPANY",
            )
        ],
    )

    result = SimilarityScorer("ACCOUNT").score_candidate_pair(left, right)

    assert result.attribute_scores["TAX_ID"].status.value == "MATCH"
    assert not any(
        conflict.startswith("AUTHORITATIVE_IDENTIFIER_CONFLICT")
        for conflict in result.conflicts_detected
    )


def test_authoritative_conflict_evidence_uses_the_conflicting_scope():
    left = _record(
        str(uuid4()),
        "ACCOUNT-A",
        identifiers=[
            IdentifierItem(
                identifier_type="TAX_ID",
                identifier_value="0314892100",
                issuer="LEGACY",
                jurisdiction="VN",
                is_primary=False,
                entity_level="COMPANY",
            ),
            IdentifierItem(
                identifier_type="TAX_ID",
                identifier_value="0314892100-001",
                issuer="CURRENT",
                jurisdiction="VN",
                is_primary=True,
                entity_level="COMPANY",
            ),
        ],
    )
    right = _record(
        str(uuid4()),
        "ACCOUNT-B",
        identifiers=[
            IdentifierItem(
                identifier_type="TAX_ID",
                identifier_value="0314892100",
                issuer="LEGACY",
                jurisdiction="VN",
                is_primary=False,
                entity_level="COMPANY",
            ),
            IdentifierItem(
                identifier_type="TAX_ID",
                identifier_value="0314892100-002",
                issuer="CURRENT",
                jurisdiction="VN",
                is_primary=True,
                entity_level="COMPANY",
            ),
        ],
    )

    result = SimilarityScorer("ACCOUNT").score_candidate_pair(left, right)
    package = EvidenceBuilder("ACCOUNT").build_evidence(uuid4(), left, right, result)
    conflict = next(
        item for item in package.evidence_items
        if item.field_name == "authoritative_identifier_conflict_tax_id"
    )

    assert conflict.left_raw_value == "0314892100-001"
    assert conflict.right_raw_value == "0314892100-002"
    assert conflict.left_normalized_value == "0314892100001"
    assert conflict.right_normalized_value == "0314892100002"


def test_non_tax_conflict_evidence_does_not_relabel_tax_values():
    left = _record(
        str(uuid4()),
        "ACCOUNT-A",
        tax_code="0314892100",
        primary_name="Example Co.",
        normalized_name="EXAMPLE COMPANY",
    )
    right = _record(
        str(uuid4()),
        "ACCOUNT-B",
        tax_code="0314892100",
        primary_name="Example Company Ltd.",
        normalized_name="EXAMPLE COMPANY",
    )

    result = SimilarityScorer("ACCOUNT").score_candidate_pair(left, right)
    assert "BRAND_MATCH_LEGAL_VARIANCE" in result.conflicts_detected
    package = EvidenceBuilder("ACCOUNT").build_evidence(uuid4(), left, right, result)
    conflict = next(
        item for item in package.evidence_items
        if item.field_name == "brand_match_legal_variance"
    )

    assert conflict.left_raw_value is None
    assert conflict.right_raw_value is None
    assert conflict.left_normalized_value is None
    assert conflict.right_normalized_value is None


@pytest.mark.parametrize("shared_field", ["phone", "email", "address"])
def test_shared_contact_or_address_is_supporting_only(shared_field):
    values = {
        "phone": {"phone_clean": "0901234567", "phones_clean": ["0901234567"]},
        "email": {"email_clean": "sales@example.test", "emails_clean": ["sales@example.test"]},
        "address": {"address_normalized": "12 MAIN STREET"},
    }[shared_field]
    left = _record(
        str(uuid4()),
        "ACCOUNT-A",
        primary_name="Company A",
        normalized_name="COMPANY A",
        **values,
    )
    right = _record(
        str(uuid4()),
        "ACCOUNT-B",
        primary_name="Company B",
        normalized_name="COMPANY B",
        **values,
    )

    result = SimilarityScorer("ACCOUNT").score_candidate_pair(left, right)
    package = EvidenceBuilder("ACCOUNT").build_evidence(uuid4(), left, right, result)
    shared = next(
        item for item in package.evidence_items
        if item.field_name == shared_field
    )

    assert shared.evidence_direction == "POSITIVE"
    assert shared.sharing == "SHARED_VALUE"
    assert shared.blocks_same_entity is False
    assert not any(
        conflict.startswith("AUTHORITATIVE_IDENTIFIER_CONFLICT")
        for conflict in result.conflicts_detected
    )


@pytest.fixture
def cluster_triangle(db_session, candidate_data):
    account_pair = candidate_data["ACCOUNT"]
    seed_pair = db_session.query(CandidatePair).filter_by(
        id=account_pair["id"]
    ).one()
    record_a = db_session.get(SourceRecord, seed_pair.left_source_record_id)
    record_b = db_session.get(SourceRecord, seed_pair.right_source_record_id)
    record_c = SourceRecord(
        source_system_id=record_a.source_system_id,
        import_batch_id=record_a.import_batch_id,
        source_key="ACCOUNT-3",
        entity_type="ACCOUNT",
        entity_subtype="COMPANY",
        status="ACTIVE",
        record_payload={"legal_name": "Company C"},
    )
    db_session.add(record_c)
    db_session.flush()

    run = MatchingRun(
        run_code=f"CLUSTER-SAFETY-{uuid4().hex[:8]}",
        entity_pool="ACCOUNT",
        status="COMPLETED",
        total_candidates=0,
    )
    db_session.add(run)
    db_session.flush()

    return run, [str(record_a.id), str(record_b.id), str(record_c.id)]


def _add_candidate(db_session, run, first_id, second_id, *, conflict=False, field="company_name"):
    left_id, right_id = sorted((first_id, second_id))
    pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=left_id,
        right_source_record_id=right_id,
        entity_type="ACCOUNT",
        total_score=95.0,
        decision_tier="REVIEW_REQUIRED" if conflict else "HIGH_CONFIDENCE",
        proposed_category="HOLD_CONFLICT" if conflict else "REVIEW",
        same_entity_blocked=conflict,
    )
    db_session.add(pair)
    db_session.flush()
    db_session.add(
        CandidatePairEvidence(
            candidate_pair_id=pair.id,
            rule_name="RULE_CONFLICT_DETECTION" if conflict else f"RULE_{field.upper()}",
            field_name="authoritative_identifier_conflict_tax_id" if conflict else field,
            similarity_score=0.0 if conflict else 100.0,
            evidence_direction="NEGATIVE" if conflict else "POSITIVE",
            evidence_weight=0.0 if conflict else 0.3,
            sharing=None if conflict else "SHARED_VALUE",
            blocks_same_entity=conflict,
        )
    )


@pytest.mark.parametrize(
    "case",
    ["transitive_only", "identifier_conflict", "shared_contact", "shared_address"],
)
def test_cluster_creation_requires_safe_complete_pairwise_evidence(
    db_session, cluster_triangle, case
):
    run, members = cluster_triangle
    a, b, c = members
    shared_field = (
        "email" if case == "shared_contact"
        else "address" if case == "shared_address"
        else "company_name"
    )
    _add_candidate(db_session, run, a, b, field=shared_field)
    _add_candidate(db_session, run, b, c, field=shared_field)
    if case != "transitive_only":
        _add_candidate(
            db_session,
            run,
            a,
            c,
            conflict=case == "identifier_conflict",
            field=shared_field,
        )
    db_session.commit()

    cluster_service = ClusterService()
    report = cluster_service.evaluate_cluster_safety(
        db_session, run.id, "ACCOUNT", min_score_threshold=60.0
    )
    assert len(report.components) == 1
    assert report.components[0].status == "BLOCKED"
    assert set(report.components[0].member_source_record_ids) == {a, b, c}
    if case == "transitive_only":
        assert any("Missing direct candidate evidence" in reason for reason in report.components[0].reasons)
    elif case == "identifier_conflict":
        assert any("Unresolved identity conflict" in reason for reason in report.components[0].reasons)
    else:
        assert any(
            "lacks direct name or authoritative identifier support" in reason
            for reason in report.components[0].reasons
        )

    clusters = cluster_service.create_clusters_from_pairs(
        db_session, run.id, "ACCOUNT", min_score_threshold=60.0
    )

    assert clusters == []


def test_cluster_safety_endpoint_reports_blocked_members_and_reason(
    client, db_session, cluster_triangle
):
    run, members = cluster_triangle
    a, b, c = members
    _add_candidate(db_session, run, a, b)
    _add_candidate(db_session, run, b, c)
    _add_candidate(db_session, run, a, c, conflict=True)

    role = Role(role_code="AUDITOR", role_name="Auditor")
    db_session.add(role)
    db_session.flush()
    user = User(
        username="cluster_safety_auditor",
        email="cluster_safety_auditor@example.com",
        full_name="Cluster Safety Auditor",
        password_hash=get_password_hash("pw"),
        status="ACTIVE",
        is_active=True,
    )
    db_session.add(user)
    db_session.flush()
    db_session.add(UserRole(user_id=user.id, role_id=role.id))
    db_session.commit()

    token = create_access_token(user_id=user.id, username=user.username, roles=["AUDITOR"])
    response = client.get(
        "/api/review/cluster-safety",
        params={"matching_run_id": str(run.id), "entity_pool": "ACCOUNT"},
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 200, response.text
    component = response.json()["components"][0]
    assert component["status"] == "BLOCKED"
    assert set(component["member_source_record_ids"]) == {a, b, c}
    assert len(component["candidate_pair_ids"]) == 3
    assert any("Unresolved identity conflict" in reason for reason in component["reasons"])


def test_cluster_creation_allows_complete_conflict_free_direct_evidence(
    db_session, cluster_triangle
):
    run, members = cluster_triangle
    a, b, c = members
    _add_candidate(db_session, run, a, b)
    _add_candidate(db_session, run, b, c)
    _add_candidate(db_session, run, a, c)
    db_session.commit()

    clusters = ClusterService().create_clusters_from_pairs(
        db_session, run.id, "ACCOUNT", min_score_threshold=60.0
    )

    assert len(clusters) == 1
    member_count = db_session.query(CandidateClusterMember).filter_by(
        candidate_cluster_id=clusters[0].id,
        status="ACTIVE",
    ).count()
    assert member_count == 3
