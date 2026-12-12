"""W07 regression for the original GT-005 PAIR-002 source rows."""

import csv
from pathlib import Path

from backend.matching.blocking_engine import (
    SourceRecordInput,
    clean_address_tokens,
    clean_email_address,
    clean_phone_number,
    clean_tax_id,
    clean_vietnamese_company_name,
    extract_tax_root,
)
from backend.matching.similarity_scorer import SimilarityScorer
from backend.services.intake_processor import run_intake_pipeline


DATA_DIR = Path(__file__).resolve().parents[1] / "data" / "sample_csv"


def _read_rows(filename):
    with (DATA_DIR / filename).open(encoding="utf-8-sig", newline="") as source:
        return list(csv.DictReader(source))


def _matching_input(row, row_number):
    tax_code = clean_tax_id(row["tax_code"])
    phone = clean_phone_number(row["phone"])
    email = clean_email_address(row["email"])
    normalized_name = clean_vietnamese_company_name(row["legal_name"])
    return SourceRecordInput(
        source_record_id=f"fixture:{row['source_system']}:{row['source_key']}:line-{row_number}",
        source_system_code=row["source_system"],
        entity_type="ACCOUNT",
        entity_subtype=row["entity_type"],
        source_key=row["source_key"],
        raw_payload=row,
        tax_code=tax_code or None,
        tax_code_root=extract_tax_root(tax_code) or None,
        primary_name=row["legal_name"],
        normalized_name=normalized_name or None,
        name_tokens=normalized_name.split() if normalized_name else [],
        phone_clean=phone or None,
        phones_clean=[phone] if phone else [],
        email_clean=email or None,
        emails_clean=[email] if email else [],
        address_normalized=clean_address_tokens(row["address"]) or None,
    )


def test_original_gt005_pair_is_distinct_from_the_duplicate_acc001_key():
    rows_a = _read_rows("accounts_source_a.csv")
    rows_b = _read_rows("accounts_source_b.csv")
    acc001_rows = [
        (line, row)
        for line, row in enumerate(rows_a, start=2)
        if row["source_key"] == "ACC001"
    ]
    cus014_rows = [
        (line, row)
        for line, row in enumerate(rows_b, start=2)
        if row["source_key"] == "CUS014"
    ]

    assert len(acc001_rows) == 2
    assert len(cus014_rows) == 1
    cus014 = cus014_rows[0][1]

    intake_a = run_intake_pipeline(
        (DATA_DIR / "accounts_source_a.csv").read_bytes(),
        "accounts_source_a.csv",
        "ACCOUNT",
        "W07_PAIR002_A",
    )
    intake_b = run_intake_pipeline(
        (DATA_DIR / "accounts_source_b.csv").read_bytes(),
        "accounts_source_b.csv",
        "ACCOUNT",
        "W07_PAIR002_B",
    )
    quarantined_acc001 = [
        record for record in intake_a["quarantine_records"]
        if record["stable_key"] == "ACC001"
    ]
    assert len(quarantined_acc001) == 2
    assert {record["reason"] for record in quarantined_acc001} == {
        "CONFLICTING_DUPLICATE_KEY"
    }
    assert any(record["stable_key"] == "CUS014" for record in intake_b["valid_records"])

    correct_acc001 = _matching_input(acc001_rows[0][1], acc001_rows[0][0])
    conflicting_acc001 = _matching_input(acc001_rows[1][1], acc001_rows[1][0])
    cus014_input = _matching_input(cus014, cus014_rows[0][0])

    assert correct_acc001.source_key == "ACC001"
    assert correct_acc001.source_system_code == "CRM_A"
    assert correct_acc001.version_id is None
    assert cus014_input.source_key == "CUS014"
    assert cus014_input.source_system_code == "CRM_B"
    assert cus014_input.version_id is None
    assert correct_acc001.normalized_name == cus014_input.normalized_name == "ANH DUONG"
    assert correct_acc001.tax_code == cus014_input.tax_code == "0312345678"
    assert correct_acc001.phone_clean == cus014_input.phone_clean == "0901234567"
    assert correct_acc001.email_clean == cus014_input.email_clean == "contact@anhduong.vn"

    scorer = SimilarityScorer("ACCOUNT")
    true_pair = scorer.score_candidate_pair(correct_acc001, cus014_input)
    components = true_pair.attribute_scores
    assert true_pair.total_score == 100.0
    assert true_pair.positive_signals == ["TAX_ID", "COMPANY_NAME", "PHONE", "EMAIL", "ADDRESS"]
    assert not true_pair.negative_signals
    assert sum(detail.weighted_score for detail in components.values()) == 100.0
    assert true_pair.conflicts_detected == ["BRAND_MATCH_LEGAL_VARIANCE"]

    wrong_duplicate = scorer.score_candidate_pair(conflicting_acc001, cus014_input)
    assert wrong_duplicate.total_score == 24.53
    assert {"TAX_ID", "COMPANY_NAME", "PHONE", "EMAIL"}.issubset(
        set(wrong_duplicate.negative_signals)
    )
    assert "CONFLICT_TAX_ID" in wrong_duplicate.conflicts_detected
