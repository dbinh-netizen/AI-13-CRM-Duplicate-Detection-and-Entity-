import csv
import io
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text

from backend.api.canonical_schemas import W08CorrectionAdjudicateRequest, W08CorrectionCreateRequest
from backend.canonical.activation_api_service import CanonicalActivationApiService
from backend.canonical.correction_service import W08CorrectionService
from backend.canonical.intake_service import IntakeService
from backend.canonical.matching_pipeline_service import CanonicalMatchingPipelineService
from backend.canonical.reversal_persistence import TemporalReversalPersistence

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
from backend.models.canonical import CanonicalEntity, CanonicalMembership
from backend.models.governance import AuditEvent, ChangedMappingManifest
from backend.models.matching import CandidatePair, CandidatePairEvidence
from backend.models.review import CandidateClusterMember, PairDecisionConstraint, ReviewDecision, ReviewTask
from backend.review.cluster_service import ClusterService
from backend.review.evidence_snapshot import evaluate_matching_version_freshness
from backend.review.pair_protection import protected_pairs
from backend.review.queue_service import ReviewQueueService, TaskFilterParams
from backend.review.task_transactions import ACTIVE_PAIR_REVIEW_STATUSES
from test_candidate_api import candidate_data
from test_kan83_reversible_resolution_dataset import FIXTURE_DIR, canonical_fixture_bytes
from test_w06_review_approval_api import _create_pair_fixture, _seed_roles_and_users
from test_w08_batch_reversal_persistence import batch_db
from test_w08_reversible_resolution_api import _seed_w08_actors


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


def test_independently_approved_distinct_pair_is_held_in_later_matching_run(
    client, db_session, candidate_data
):
    actors = _seed_roles_and_users(db_session)
    original = db_session.get(CandidatePair, candidate_data["ACCOUNT"]["id"])
    task = db_session.query(ReviewTask).filter_by(candidate_pair_id=original.id).one()
    proposal = client.post(
        f"/api/review/tasks/{task.id}/proposal", headers=actors["steward_headers"],
        json={
            "task_id": str(task.id), "decision_type": "DISTINCT",
            "decision_rationale": "Steward verified that these records represent separate identities.",
        },
    )
    assert proposal.status_code == 200, proposal.text
    approval = client.post(
        f"/api/review/tasks/{task.id}/adjudicate", headers=actors["approver_headers"],
        json={"task_id": str(task.id), "action": "APPROVE"},
    )
    assert approval.status_code == 200, approval.text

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


def _ingest_pr32_accounts(session):
    rows = {}
    for suffix, system in (("a", "CRM_A"), ("b", "CRM_B")):
        csv_path = FIXTURE_DIR / f"accounts_w08_source_{suffix}.csv"
        contents = canonical_fixture_bytes(csv_path)
        report = IntakeService().ingest_csv_file(session, contents, system, file_name=csv_path.name)
        assert report.total_rows_received == report.total_rows_valid > 0
        rows.update((row["source_key"], row) for row in csv.DictReader(io.StringIO(contents.decode("utf-8"))))
    session.commit()
    return rows


def _ingest_matching_control(session, row, **changes):
    row = {**row, **changes}
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=list(row))
    writer.writeheader()
    writer.writerow(row)
    report = IntakeService().ingest_csv_file(
        session, output.getvalue().encode(), row["source_system"], file_name=f'{row["source_key"]}.csv',
    )
    assert report.total_rows_valid == report.total_rows_received == 1
    session.commit()


def _match_pr32_accounts(session, run_type):
    run = CanonicalMatchingPipelineService().run_account_cross_source_ab(session, run_type=run_type)
    assert run.status == "COMPLETED"
    candidates = session.scalars(select(CandidatePair).filter_by(matching_run_id=UUID(str(run.matching_run_id))))
    return run, {(pair.left_source_record_id, pair.right_source_record_id): pair for pair in candidates}


@pytest.mark.parametrize("action", ["SPLIT", "UNLINK"])
def test_pr32_matching_after_approved_batch_correction(batch_db, action):
    _, _, session = batch_db
    assert session.scalar(text("SELECT version_num FROM alembic_version")) in {"0017", "0018"}
    actors = _seed_w08_actors(session)
    rows = _ingest_pr32_accounts(session)
    for key in ("staying-control", "unrelated-control"):
        _ingest_matching_control(session, rows["ACC-W08-102"], source_key=key)
    by_key = {row.source_key: row.id for row in session.scalars(select(SourceRecord))}
    moving = (by_key["ACC-W08-102"], by_key["ACC-W08-202"])
    staying = (by_key["ACC-W08-206"], by_key["staying-control"])
    unrelated = by_key["unrelated-control"]
    same_group = tuple(sorted(moving))
    cross_match = tuple(sorted((moving[1], staying[1])))
    third_match = tuple(sorted((moving[1], unrelated)))
    observed = {same_group, cross_match, third_match}

    source = CanonicalEntity(canonical_code=f"CAN-PR32-{action}", entity_type="ACCOUNT", status="ACTIVE")
    session.add(source)
    session.flush()
    old = {}
    for record in (*moving, *staying):
        version = session.scalar(select(SourceRecordVersion.id).filter_by(source_record_id=record, is_current=True))
        membership = CanonicalMembership(
            canonical_entity_id=source.id, source_record_id=record, source_record_version_id=version,
            entity_type="ACCOUNT", valid_from=datetime.now(timezone.utc) - timedelta(hours=1), status="USABLE",
        )
        session.add(membership)
        old[record] = membership
    session.commit()

    _, baseline = _match_pr32_accounts(session, MatchingRunType.FULL)
    original_ids = {baseline[endpoints].id for endpoints in observed}
    for candidate_id in original_ids:
        ReviewQueueService().create_task_for_pair(session, candidate_id)
    evidence_query = select(CandidatePairEvidence.__table__).where(
        CandidatePairEvidence.candidate_pair_id.in_(original_ids),
    ).order_by(CandidatePairEvidence.id)
    original_evidence = session.execute(evidence_query).all()
    assert original_evidence

    def visible_pair_tasks():
        queue = ReviewQueueService().get_queue(session, TaskFilterParams(page=1, limit=150))
        pairs = [
            session.get(CandidatePair, UUID(task.candidate_pair_id)) for task in queue.tasks
            if task.status in ACTIVE_PAIR_REVIEW_STATUSES and task.candidate_pair_id
        ]
        return {(pair.left_source_record_id, pair.right_source_record_id) for pair in pairs} & observed

    assert visible_pair_tasks() == observed

    maker, _ = actors["maker"]
    checker, _ = actors["checker"]
    correction = W08CorrectionService()
    proposal = correction.create_proposal(
        session, proposer_user_id=maker.id,
        request=W08CorrectionCreateRequest(
            canonical_entity_id=source.id, change_type=action, source_record_ids=list(moving),
            decision_rationale="Review both source records together.",
        ),
    )
    decision = correction.adjudicate_proposal(
        session, proposal_id=UUID(proposal.proposal_id), checker_user_id=checker.id,
        request=W08CorrectionAdjudicateRequest(action="APPROVE", decision_reason="Verified correction grouping."),
    )
    decision_id = UUID(decision.decision_id)
    result = CanonicalActivationApiService().resolve_and_activate_decision(
        session, decision_id=decision_id, caller_user_id=str(checker.id),
        raw_body={"expected_proposal_id": proposal.proposal_id},
    )
    assert result.activation_status == "ACTIVATED"
    assert result.source_canonical_entity.status == "ACTIVE"
    assert len(result.manifest_ids) == 2
    assert set(result.closed_membership_ids) == {str(old[record].id) for record in moving}

    reversal = TemporalReversalPersistence()
    effective_at = result.batch_effective_at
    destination = result.new_canonical_entity
    assert bool(destination) == (action == "SPLIT")
    for record, previous in old.items():
        just_before = effective_at - timedelta(microseconds=1)
        historical = reversal.query_membership_as_of(session, record, just_before, usable_only=False)
        usable = reversal.query_membership_as_of(session, record, just_before)
        at_boundary = reversal.query_membership_as_of(session, record, effective_at, usable_only=False)
        assert historical.membership_id == str(previous.id)
        if record in staying:
            assert at_boundary.membership_id == usable.membership_id == str(previous.id)
            assert previous.status == "USABLE" and previous.valid_to is None
        elif destination:
            assert previous.status == "SUPERSEDED" and previous.valid_to == effective_at
            assert usable.membership_id == str(previous.id)
            assert at_boundary.canonical_entity_id == str(destination.canonical_entity_id)
            assert at_boundary.valid_from == effective_at
        else:
            assert previous.status == "RETRACTED" and previous.valid_to == effective_at
            assert usable.membership_id is None and at_boundary.membership_id is None

    manifests = session.scalars(select(ChangedMappingManifest).filter_by(review_decision_id=decision_id)).all()
    assert len(manifests) == 2
    assert {row.old_membership_id for row in manifests} == {old[record].id for record in moving}
    cross_group = {tuple(sorted((departed, peer))) for departed in moving for peer in staying}
    constraints = session.scalars(select(PairDecisionConstraint).filter_by(review_decision_id=decision_id)).all()
    assert {(row.source_record_a_id, row.source_record_b_id) for row in constraints if row.is_active} == cross_group
    assert protected_pairs(session, cross_group | observed) == cross_group
    assert visible_pair_tasks() == {same_group, third_match}

    fresh_run, fresh = _match_pr32_accounts(session, MatchingRunType.FULL)
    _ingest_matching_control(session, rows["ACC-W08-202"], phone="02839118888")
    incremental_run, incremental = _match_pr32_accounts(session, MatchingRunType.INCREMENTAL)
    assert incremental_run.matching_run_id != fresh_run.matching_run_id
    assert incremental_run.reconciliation.delta_records_count == 1
    for candidates in (fresh, incremental):
        assert observed <= candidates.keys()
        assert candidates[cross_match].same_entity_blocked
        assert candidates[cross_match].proposed_category == "HOLD_CONFLICT"
        with pytest.raises(RuntimeError, match="MUST_NOT_MERGE"):
            ReviewQueueService().create_task_for_pair(session, candidates[cross_match].id)
        assert all(
            not candidates[endpoints].same_entity_blocked
            and candidates[endpoints].proposed_category != "HOLD_CONFLICT"
            for endpoints in (same_group, third_match)
        )
    for endpoints in (same_group, third_match):
        task = ReviewQueueService().create_task_for_pair(session, incremental[endpoints].id)
        assert task.candidate_pair_id == incremental[endpoints].id
        assert task.status in ACTIVE_PAIR_REVIEW_STATUSES
    assert visible_pair_tasks() == {same_group, third_match}
    assert session.execute(evidence_query).all() == original_evidence

    if action == "SPLIT":
        # A broken link must leave the inferred hold in place.
        with session.begin_nested() as trial:
            manifests[0].new_membership_id = None
            session.flush()
            assert protected_pairs(session, {same_group}) == {same_group}
            trial.rollback()
        # Verified common lineage still honors an independent explicit pair protection.
        with session.begin_nested() as trial:
            session.add(PairDecisionConstraint(
                source_record_a_id=same_group[0], source_record_b_id=same_group[1],
                review_decision_id=decision_id, constraint_type="MUST_NOT_MERGE", is_active=True,
            ))
            session.flush()
            assert protected_pairs(session, {same_group}) == {same_group}
            assert same_group not in visible_pair_tasks()
            trial.rollback()
