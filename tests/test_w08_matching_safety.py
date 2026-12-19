from datetime import datetime, timedelta, timezone
from uuid import uuid4

from backend.matching.blocking_engine import IdentifierItem, SourceRecordInput
from backend.matching.matching_engine import (
    MatchingEngine,
    MatchingRunRequest,
    MatchingRunType,
)
from backend.matching.similarity_scorer import SimilarityScorer
from backend.models.intake import (
    MatchingRun,
    SourceRecord,
    SourceRecordVersion,
)
from backend.models.governance import AuditEvent
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import CandidateClusterMember, ReviewDecision, ReviewTask
from backend.review.cluster_service import ClusterService
from backend.review.evidence_snapshot import evaluate_matching_version_freshness
from backend.review.queue_service import ReviewQueueService
from backend.review.resolution_service import ResolutionService, UnlinkPairRequest
from test_candidate_api import candidate_data
from test_w06_review_approval_api import _create_pair_fixture, _seed_roles_and_users


def test_address_evidence_retains_source_text():
    left = SourceRecordInput(
        source_record_id=str(uuid4()),
        source_system_code="CRM_A",
        entity_type="ACCOUNT",
        raw_payload={"address": "  12 Nguyễn Huệ, Quận 1  "},
        address_normalized="12 NGUYEN HUE QUAN 1",
    )
    right = SourceRecordInput(
        source_record_id=str(uuid4()),
        source_system_code="CRM_B",
        entity_type="ACCOUNT",
        raw_payload={"address": "KCN VSIP 1, Bình Dương"},
        address_normalized="KCN VSIP 1 BINH DUONG",
    )

    evidence = SimilarityScorer("ACCOUNT").score_address(left, right, 0.1)

    assert evidence.left_raw == "  12 Nguyễn Huệ, Quận 1  "
    assert evidence.right_raw == "KCN VSIP 1, Bình Dương"
    assert evidence.left_normalized
    assert evidence.left_raw != evidence.left_normalized


def test_stale_source_version_holds_candidate_proposal(client, db_session):
    actors = _seed_roles_and_users(db_session)
    fixture = _create_pair_fixture(db_session, code_suffix="W08-STALE")
    newer_version = SourceRecordVersion(
        source_record_id=fixture["rec_a"].id,
        version_number=2,
        import_batch_id=fixture["batch_a"].id,
        row_anchor_hash="w08-stale-anchor",
        raw_payload={"legal_name": "Changed Alpha", "tax_code": "0399999999"},
        checksum="w08-stale-checksum",
        is_current=True,
    )
    db_session.add(newer_version)
    db_session.commit()

    candidate_response = client.get(
        f"/api/candidates/{fixture['pair'].id}",
        headers=actors["steward_headers"],
    )
    assert candidate_response.status_code == 200, candidate_response.text
    candidate_detail = candidate_response.json()
    assert candidate_detail["evidence_is_stale"] is True
    assert candidate_detail["evidence_freshness_status"] == "STALE_SOURCE_UPDATED_SINCE_MATCHING"
    assert candidate_detail["hold_reasons"]

    response = client.post(
        f"/api/review/tasks/{fixture['task'].id}/proposal",
        headers=actors["steward_headers"],
        json={
            "task_id": str(fixture["task"].id),
            "decision_type": "DISTINCT",
            "decision_rationale": "Review after source material change",
        },
    )

    assert response.status_code == 409, response.text
    assert "stale" in response.json()["detail"].lower()
    assert db_session.query(ReviewDecision).count() == 0


def test_incremental_matching_reassesses_changed_source_snapshot(
    db_session, candidate_data
):
    pair = db_session.get(CandidatePair, candidate_data["ACCOUNT"]["id"])
    record_a = db_session.get(SourceRecord, pair.left_source_record_id)
    record_b = db_session.get(SourceRecord, pair.right_source_record_id)

    version_a1 = SourceRecordVersion(
        source_record_id=record_a.id,
        version_number=1,
        import_batch_id=record_a.import_batch_id,
        row_anchor_hash="w08-incremental-a1",
        raw_payload={"legal_name": "Shared Company", "tax_code": "0314892100"},
        checksum="w08-incremental-a1",
    )
    version_b1 = SourceRecordVersion(
        source_record_id=record_b.id,
        version_number=1,
        import_batch_id=record_b.import_batch_id,
        row_anchor_hash="w08-incremental-b1",
        raw_payload={"legal_name": "Shared Company", "tax_code": "0314892100"},
        checksum="w08-incremental-b1",
    )
    db_session.add_all([version_a1, version_b1])
    db_session.flush()

    def matching_input(record, source_code, version, tax_id):
        return SourceRecordInput(
            source_record_id=str(record.id),
            source_system_code=source_code,
            entity_type="ACCOUNT",
            source_key=record.source_key,
            version_id=str(version.id),
            version_number=version.version_number,
            raw_payload={"legal_name": "Shared Company", "tax_code": tax_id},
            primary_name="Shared Company",
            normalized_name="SHARED COMPANY",
            tax_code=tax_id,
            identifiers=[
                IdentifierItem(
                    identifier_type="TAX_ID",
                    identifier_value=tax_id,
                    issuer="TAX",
                    jurisdiction="VN",
                    is_primary=True,
                    entity_level="COMPANY",
                )
            ],
        )

    right_v1 = matching_input(record_b, "CRM_B", version_b1, "0314892100")
    left_v1 = matching_input(record_a, "CRM_A", version_a1, "0314892100")
    request = MatchingRunRequest(
        run_code=f"W08-INCREMENTAL-1-{uuid4().hex[:8]}",
        entity_pool="ACCOUNT",
        run_type=MatchingRunType.INCREMENTAL,
        source_system_codes=["CRM_A", "CRM_B"],
    )
    engine = MatchingEngine()
    initial = engine.execute_matching_run(
        request,
        delta_records=[left_v1],
        existing_records=[right_v1],
        session=db_session,
    )
    initial_pair = (
        db_session.query(CandidatePair)
        .filter_by(matching_run_id=initial.matching_run_id)
        .one()
    )
    assert initial_pair.same_entity_blocked is False

    version_a2 = SourceRecordVersion(
        source_record_id=record_a.id,
        version_number=2,
        import_batch_id=record_a.import_batch_id,
        row_anchor_hash="w08-incremental-a2",
        raw_payload={"legal_name": "Shared Company", "tax_code": "0314892100-001"},
        checksum="w08-incremental-a2",
        is_current=True,
    )
    db_session.add(version_a2)
    db_session.commit()
    left_v2 = matching_input(record_a, "CRM_A", version_a2, "0314892100-001")
    reassessed = engine.execute_matching_run(
        MatchingRunRequest(
            run_code=f"W08-INCREMENTAL-2-{uuid4().hex[:8]}",
            entity_pool="ACCOUNT",
            run_type=MatchingRunType.INCREMENTAL,
            source_system_codes=["CRM_A", "CRM_B"],
        ),
        delta_records=[left_v2],
        existing_records=[right_v1],
        session=db_session,
    )
    reassessed_pair = (
        db_session.query(CandidatePair)
        .filter_by(matching_run_id=reassessed.matching_run_id)
        .one()
    )
    reassessed_evidence = (
        db_session.query(CandidatePairEvidence)
        .filter_by(candidate_pair_id=reassessed_pair.id)
        .all()
    )

    assert reassessed.total_candidates == 1
    assert reassessed_pair.same_entity_blocked is True
    assert reassessed_pair.proposed_category == "HOLD_CONFLICT"
    assert any(
        item.field_name == "authoritative_identifier_conflict_tax_id"
        for item in reassessed_evidence
    )
    assert evaluate_matching_version_freshness(
        db_session,
        reassessed_pair,
        reassessed_evidence,
    )["is_fresh"] is True
    assert evaluate_matching_version_freshness(
        db_session,
        initial_pair,
        db_session.query(CandidatePairEvidence)
        .filter_by(candidate_pair_id=initial_pair.id)
        .all(),
    )["is_fresh"] is False


def test_matching_again_does_not_duplicate_active_or_rejected_pair_review(
    db_session, candidate_data
):
    actors = _seed_roles_and_users(db_session)
    first_pair_id = candidate_data["ACCOUNT"]["id"]
    first_pair = db_session.get(CandidatePair, first_pair_id)
    first_task = ReviewQueueService().create_task_for_pair(
        db_session, first_pair.id
    )

    run = MatchingRun(
        run_code=f"W08-RERUN-{uuid4().hex[:8]}",
        entity_pool="ACCOUNT",
        status="COMPLETED",
        total_candidates=1,
    )
    db_session.add(run)
    db_session.flush()
    second_pair = CandidatePair(
        matching_run_id=run.id,
        left_source_record_id=first_pair.left_source_record_id,
        right_source_record_id=first_pair.right_source_record_id,
        entity_type="ACCOUNT",
        total_score=96.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="MERGE_CANDIDATE",
    )
    db_session.add(second_pair)
    db_session.flush()

    reused_task = ReviewQueueService().create_task_for_pair(
        db_session, second_pair.id
    )
    assert reused_task.id == first_task.id
    assert reused_task.candidate_pair_id == second_pair.id
    assert (
        db_session.query(ReviewTask)
        .filter(ReviewTask.candidate_pair_id.in_([first_pair.id, second_pair.id]))
        .count()
        == 1
    )
    assert (
        db_session.query(AuditEvent)
        .filter_by(event_type="REVIEW_TASK_CANDIDATE_REFRESHED")
        .count()
        == 1
    )

    first_task.status = "RESOLVED"
    first_task.assigned_to = None
    db_session.add(
        ReviewDecision(
            review_task_id=first_task.id,
            decision_type="DISTINCT",
            proposed_by=actors["steward"].id,
            approved_by=actors["approver"].id,
            status="REJECTED",
            decision_rationale="Explicitly rejected pair",
            proposed_at=datetime.now(timezone.utc),
            approved_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    third_run = MatchingRun(
        run_code=f"W08-REJECT-{uuid4().hex[:8]}",
        entity_pool="ACCOUNT",
        status="COMPLETED",
        total_candidates=1,
    )
    db_session.add(third_run)
    db_session.flush()
    third_pair = CandidatePair(
        matching_run_id=third_run.id,
        left_source_record_id=first_pair.left_source_record_id,
        right_source_record_id=first_pair.right_source_record_id,
        entity_type="ACCOUNT",
        total_score=99.0,
        decision_tier="HIGH_CONFIDENCE",
        proposed_category="MERGE_CANDIDATE",
    )
    db_session.add(third_pair)
    db_session.commit()

    preserved_task = ReviewQueueService().create_task_for_pair(
        db_session, third_pair.id
    )
    assert preserved_task.id == first_task.id
    assert preserved_task.status == "RESOLVED"
    assert db_session.query(ReviewTask).count() == 1


def test_unlinked_pair_is_held_in_later_matching_run(
    client, db_session, candidate_data
):
    actors = _seed_roles_and_users(db_session)
    original = db_session.get(CandidatePair, candidate_data["ACCOUNT"]["id"])
    ResolutionService().unlink_pair(
        db_session,
        UnlinkPairRequest(
            source_record_a_id=str(original.left_source_record_id),
            source_record_b_id=str(original.right_source_record_id),
            unlink_reason="Business decision explicitly unlinked this pair",
        ),
        approver_user_id=actors["approver"].id,
        actor_username=actors["approver"].username,
    )

    left = SourceRecordInput(
        source_record_id=str(original.left_source_record_id),
        source_system_code="CRM_A",
        entity_type="ACCOUNT",
        primary_name="Shared Company",
        normalized_name="SHARED COMPANY",
        raw_payload={"legal_name": "Shared Company"},
    )
    right = SourceRecordInput(
        source_record_id=str(original.right_source_record_id),
        source_system_code="CRM_B",
        entity_type="ACCOUNT",
        primary_name="Shared Company",
        normalized_name="SHARED COMPANY",
        raw_payload={"legal_name": "Shared Company"},
    )
    result = MatchingEngine().execute_matching_run(
        MatchingRunRequest(
            run_code=f"W08-UNLINK-{uuid4().hex[:8]}",
            entity_pool="ACCOUNT",
            run_type=MatchingRunType.FULL,
            source_system_codes=["CRM_A", "CRM_B"],
        ),
        records=[left, right],
        session=db_session,
    )
    reassessed_pair = (
        db_session.query(CandidatePair)
        .filter_by(matching_run_id=result.matching_run_id)
        .one()
    )

    assert reassessed_pair.same_entity_blocked is True
    assert reassessed_pair.proposed_category == "HOLD_CONFLICT"
    detail = client.get(
        f"/api/candidates/{reassessed_pair.id}",
        headers=actors["steward_headers"],
    )
    assert detail.status_code == 200, detail.text
    assert "active_pair_decision_constraint" in detail.json()["matching_evidence"]["conflict_flags"]
    assert any("constraint" in reason.lower() for reason in detail.json()["hold_reasons"])
    assert ClusterService().create_clusters_from_pairs(
        db_session, result.matching_run_id, "ACCOUNT"
    ) == []


def test_cluster_correction_checks_all_pairs_and_split_is_not_recreated(
    db_session, candidate_data
):
    base_pair = db_session.get(
        CandidatePair, candidate_data["ACCOUNT"]["id"]
    )
    record_a = db_session.get(SourceRecord, base_pair.left_source_record_id)
    record_b = db_session.get(SourceRecord, base_pair.right_source_record_id)
    record_c = SourceRecord(
        source_system_id=record_a.source_system_id,
        import_batch_id=record_a.import_batch_id,
        source_key="W08-CORRECTED-C",
        entity_type="ACCOUNT",
        status="ACTIVE",
        record_payload={"legal_name": "Company C"},
    )
    run = MatchingRun(
        run_code=f"W08-CLUSTER-{uuid4().hex[:8]}",
        entity_pool="ACCOUNT",
        status="COMPLETED",
        total_candidates=3,
    )
    db_session.add_all([record_c, run])
    db_session.flush()
    ids = [record_a.id, record_b.id, record_c.id]
    for index, (first, second) in enumerate(
        ((ids[0], ids[1]), (ids[0], ids[2]), (ids[1], ids[2]))
    ):
        left_id, right_id = sorted((first, second))
        pair = CandidatePair(
            matching_run_id=run.id,
            left_source_record_id=left_id,
            right_source_record_id=right_id,
            entity_type="ACCOUNT",
            total_score=95.0,
            decision_tier="HIGH_CONFIDENCE",
            proposed_category="REVIEW",
        )
        db_session.add(pair)
        db_session.flush()
        db_session.add(
            CandidatePairEvidence(
                candidate_pair_id=pair.id,
                rule_name="RULE_COMPANY_NAME",
                field_name="company_name",
                similarity_score=100.0,
                evidence_direction="POSITIVE",
                evidence_weight=0.3,
                explanation=f"Direct pair evidence {index}",
            )
        )
    db_session.commit()

    service = ClusterService()
    clusters = service.create_clusters_from_pairs(
        db_session, run.id, "ACCOUNT", min_score_threshold=60.0
    )
    assert len(clusters) == 1

    record_c.updated_at = datetime.now(timezone.utc) + timedelta(days=1)
    db_session.commit()
    validation = service.validate_cluster_transitive_consistency(
        db_session, clusters[0].id
    )
    assert validation.total_possible_pairs == 3
    assert not validation.is_valid
    assert any("Stale evidence" in reason for reason in validation.reasons)

    clusters[0].status = "SPLIT"
    members = (
        db_session.query(CandidateClusterMember)
        .filter_by(candidate_cluster_id=clusters[0].id)
        .all()
    )
    for member in members:
        member.status = "REMOVED"
    db_session.commit()

    assert service.create_clusters_from_pairs(
        db_session, run.id, "ACCOUNT", min_score_threshold=60.0
    ) == []
