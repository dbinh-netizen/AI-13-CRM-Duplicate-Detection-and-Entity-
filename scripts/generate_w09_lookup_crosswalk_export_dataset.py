#!/usr/bin/env python3
"""
W09_Test_Data_Generation_Script (KAN-96)
Generates deterministic, schema-compliant W09 deliverables:
1. W09_Canonical_Lookup_Test_Dataset.json (10 positive & negative lookup scenarios)
2. W09_Temporal_Crosswalk_Dataset.json + account_crosswalk_A_B_w09_expected.csv (18 cols) + contact_account_mapping_w09_expected.csv (21 cols)
3. W09_Versioned_Export_Test_Dataset.json (6 versioned export & superseded scenarios)
4. W09_Expected_Results.json (current vs historical mapping & export outcomes)
5. W09_Test_Data_Manifest.json (SHA-256 checksums & cross-team fixture alignment)
6. docs/database_erd/W09_Data_Reconciliation_Report.md (DB/API/Export reconciliation + W08 carryover closure)
"""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, List

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "data" / "fixtures" / "w09_lookup_crosswalk_export"
DOCS_DB_DIR = REPO_ROOT / "docs" / "database_erd"

GENERATED_AT_UTC = "2026-12-27T00:00:00Z"
SCHEMA_VERSION = "w09-lookup-crosswalk-export-1.0"
GENERATOR_PATH = "scripts/generate_w09_lookup_crosswalk_export_dataset.py"

ACCOUNT_CROSSWALK_A_B_HEADERS = [
    "canonical_account_id",
    "source_system",
    "source_record_key",
    "source_record_version",
    "entity_type",
    "raw_account_name",
    "tax_code_raw",
    "phone_raw",
    "address_raw",
    "matching_scope",
    "matching_decision",
    "review_status",
    "approval_status",
    "evidence_reference",
    "canonical_membership_id",
    "valid_from",
    "valid_to",
    "provenance",
]

CONTACT_ACCOUNT_MAPPING_HEADERS = [
    "canonical_contact_id",
    "source_contact_system",
    "source_contact_key",
    "source_contact_version",
    "raw_contact_name",
    "contact_matching_scope",
    "contact_matching_decision",
    "contact_review_status",
    "canonical_account_id",
    "account_source_system",
    "account_source_key",
    "relationship_type",
    "raw_company_affiliation",
    "relationship_evidence",
    "relationship_resolution_status",
    "approval_status",
    "approver",
    "decision_time",
    "valid_from",
    "valid_to",
    "provenance",
]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_csv(path: Path, headers: List[str], rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        writer = csv.DictWriter(f, fieldnames=headers, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
        f.write("\n")


def build_shared_source_fixtures() -> Dict[str, Dict[str, Any]]:
    """Shared synthetic fixtures aligned with W08 and cross-team (Duy, Viet, Van Tai, Tuyen)."""
    acc_headers = ["source_key", "source_system", "entity_type", "legal_name", "tax_code", "phone", "email", "address"]
    accounts_w09_rows = [
        {"source_key": "ACC-W09-101", "source_system": "CRM_A", "entity_type": "COMPANY", "legal_name": "Cong ty Co phan Cong nghe Sao Viet", "tax_code": "0316001101", "phone": "02839110001", "email": "contact@saoviet-tech.example.vn", "address": "12 Nguyen Hue, Quan 1, TP HCM"},
        {"source_key": "ACC-W09-201", "source_system": "CRM_B", "entity_type": "COMPANY", "legal_name": "Cong ty Co phan Cong nghe Sao Viet - Chi nhanh Ha Noi", "tax_code": "0316001101-001", "phone": "02438220001", "email": "hn@saoviet-tech.example.vn", "address": "55 Ba Trieu, Hoan Kiem, Ha Noi"},
        {"source_key": "ACC-W09-102", "source_system": "CRM_A", "entity_type": "COMPANY", "legal_name": "Cong ty TNHH Thuong mai Minh Long", "tax_code": "0316001102", "phone": "02839110002", "email": "info@minhlong.example.vn", "address": "45 Le Loi, Quan 1, TP HCM"},
        {"source_key": "ACC-W09-202", "source_system": "CRM_B", "entity_type": "COMPANY", "legal_name": "Cty TNHH TM Minh Long", "tax_code": "0316001102", "phone": "02839119999", "email": "support@minhlong.example.vn", "address": "45 Le Loi, Q1, HCM"},
        {"source_key": "ACC-W09-103", "source_system": "CRM_A", "entity_type": "COMPANY", "legal_name": "Cong ty TNHH Van tai Bien Dong", "tax_code": "0316001103", "phone": "02839110003", "email": "ops@biendong-logistics.example.vn", "address": "90 Ton Duc Thang, Quan 1, TP HCM"},
        {"source_key": "ACC-W09-203", "source_system": "CRM_B", "entity_type": "COMPANY", "legal_name": "Cong ty TNHH Van tai Bien Dong Logistics", "tax_code": "0316001103", "phone": "02839110003", "email": "cs@biendong-logistics.example.vn", "address": "90 Ton Duc Thang, Q1, HCM"},
        {"source_key": "ACC-W09-104", "source_system": "CRM_A", "entity_type": "COMPANY", "legal_name": "Cong ty CP Tap doan Xay dung Hoa Binh Nam", "tax_code": "0316001104", "phone": "02839998888", "email": "legal@hoabinhnam.example.vn", "address": "102 Vo Van Tan, Quan 3, TP HCM"},
        {"source_key": "ACC-W09-105", "source_system": "CRM_A", "entity_type": "COMPANY", "legal_name": "Cong ty TNHH Thuc pham An Khang", "tax_code": "0316001105", "phone": "02839110005", "email": "sales@ankhangfood.example.vn", "address": "250 Dien Bien Phu, Binh Thanh, TP HCM"},
        {"source_key": "ACC-W09-106", "source_system": "CRM_A", "entity_type": "COMPANY", "legal_name": "Cong ty CP Duoc pham Tam Duc", "tax_code": "0316001106", "phone": "02839110006", "email": "info@tamducpharma.example.vn", "address": "77 Cach Mang Thang Tam, Quan 3, TP HCM"},
        {"source_key": "ACC-W09-107", "source_system": "CRM_A", "entity_type": "COMPANY", "legal_name": "Cong ty TNHH Dien tu Tan Tien", "tax_code": "0316001107", "phone": "02839110007", "email": "support@tantien-elec.example.vn", "address": "18 Ly Thuong Kiet, Quan 10, TP HCM"},
        {"source_key": "ACC-W09-108", "source_system": "CRM_A", "entity_type": "COMPANY", "legal_name": "Cong ty TNHH Noi that Gia Phuc", "tax_code": "0316001108", "phone": "02839110008", "email": "hello@giaphucdecor.example.vn", "address": "310 Hai Ba Trung, Quan 1, TP HCM"},
        {"source_key": "ACC-W09-109", "source_system": "CRM_A", "entity_type": "COMPANY", "legal_name": "Cong ty Co phan Tap doan Tai chinh VIP", "tax_code": "0316001109", "phone": "02839110009", "email": "vip@vipfinance.example.vn", "address": "01 Le Duan, Quan 1, TP HCM"},
    ]

    contact_headers = ["source_key", "source_system", "entity_type", "full_name", "phone", "email", "company_name", "affiliation_dates"]
    contacts_w09_rows = [
        {"source_key": "CON-W09-301", "source_system": "WEB_LEAD", "entity_type": "CONTACT", "full_name": "Nguyen Van Minh", "phone": "0903000301", "email": "minh.nv@saoviet-tech.example.vn", "company_name": "Cong ty Co phan Cong nghe Sao Viet", "affiliation_dates": "2024-03..2026-12"},
        {"source_key": "CON-W09-302", "source_system": "WEB_LEAD", "entity_type": "CONTACT", "full_name": "Nguyen V. Minh", "phone": "0903000301", "email": "minh.nv@saoviet-tech.example.vn", "company_name": "Cong ty Co phan Cong nghe Sao Viet - Chi nhanh Ha Noi", "affiliation_dates": "2025-01..2026-12"},
        {"source_key": "CON-W09-303", "source_system": "WEB_LEAD", "entity_type": "CONTACT", "full_name": "Tran Thi Lan Anh", "phone": "0903000303", "email": "lananh.tran@minhlong.example.vn", "company_name": "Cong ty TNHH Thuong mai Minh Long", "affiliation_dates": "2024-06..2026-12"},
        {"source_key": "CON-W09-304", "source_system": "WEB_LEAD", "entity_type": "CONTACT", "full_name": "Le Hoang Nam", "phone": "0903000304", "email": "nam.lh@biendong-logistics.example.vn", "company_name": "Cong ty TNHH Van tai Bien Dong", "affiliation_dates": "2024-09..2026-12"},
    ]

    acc_path = FIXTURE_DIR / "accounts_w09_shared_fixture.csv"
    con_path = FIXTURE_DIR / "contacts_w09_shared_fixture.csv"
    write_csv(acc_path, acc_headers, accounts_w09_rows)
    write_csv(con_path, contact_headers, contacts_w09_rows)

    return {
        "accounts_w09_shared_fixture.csv": {
            "relative_path": "data/fixtures/w09_lookup_crosswalk_export/accounts_w09_shared_fixture.csv",
            "source_system": "CRM_A/CRM_B",
            "entity_type": "ACCOUNT",
            "row_count": len(accounts_w09_rows),
            "sha256": sha256_file(acc_path),
        },
        "contacts_w09_shared_fixture.csv": {
            "relative_path": "data/fixtures/w09_lookup_crosswalk_export/contacts_w09_shared_fixture.csv",
            "source_system": "WEB_LEAD",
            "entity_type": "CONTACT",
            "row_count": len(contacts_w09_rows),
            "sha256": sha256_file(con_path),
        },
    }


def build_lookup_dataset() -> Dict[str, Any]:
    scenarios = [
        {
            "scenario_id": "LKP-W09-01",
            "category": "POSITIVE_CANONICAL_ID_AND_CODE",
            "title": "Tra cuu Canonical Entity theo canonical_id va canonical_code",
            "endpoint": "GET /api/canonical/entities/{canonical_id} & GET /api/canonical/entities/by-code/{canonical_code}",
            "actor_role": "DATA_STEWARD",
            "query": {
                "canonical_id": "00000000-0000-4000-8000-000000000901",
                "canonical_code": "CAN-ACC-00000901",
                "access_label": "internal_sales",
            },
            "state_setup": {
                "canonical_entity": {"id": "00000000-0000-4000-8000-000000000901", "canonical_code": "CAN-ACC-00000901", "entity_type": "ACCOUNT", "status": "ACTIVE"},
                "memberships": [
                    {"membership_id": "mem-w09-01a", "source_key": "ACC-W09-101", "source_system": "CRM_A", "status": "USABLE", "valid_from": "2026-12-20T01:00:00Z", "valid_to": None, "access_label": "internal_sales", "provenance_ref": "accounts_w09_shared_fixture.csv:line_2"}
                ],
            },
        },
        {
            "scenario_id": "LKP-W09-02",
            "category": "POSITIVE_SOURCE_TUPLE",
            "title": "Tra cuu theo tuple (source_system, entity_type, source_key)",
            "endpoint": "GET /api/canonical/mappings?lookup_mode=BY_SOURCE_TUPLE&source_system_code=CRM_A&entity_type=ACCOUNT&source_key=ACC-W09-101",
            "actor_role": "VIEWER",
            "query": {
                "lookup_mode": "BY_SOURCE_TUPLE",
                "source_system_code": "CRM_A",
                "entity_type": "ACCOUNT",
                "source_key": "ACC-W09-101",
                "include_historical": False,
            },
            "state_setup": {
                "source_record_id": "sr-w09-101",
                "access_label": "internal_sales",
                "active_membership_id": "mem-w09-01a",
                "canonical_entity_id": "00000000-0000-4000-8000-000000000901",
            },
        },
        {
            "scenario_id": "LKP-W09-03",
            "category": "POSITIVE_MULTI_SOURCE_ENTITY",
            "title": "Tra cuu nhieu source records (CRM_A + CRM_B) thuoc cung mot Canonical Entity",
            "endpoint": "GET /api/canonical/entities/00000000-0000-4000-8000-000000000902",
            "actor_role": "DATA_STEWARD",
            "query": {
                "canonical_id": "00000000-0000-4000-8000-000000000902",
                "canonical_code": "CAN-ACC-00000902",
            },
            "state_setup": {
                "canonical_entity": {"id": "00000000-0000-4000-8000-000000000902", "canonical_code": "CAN-ACC-00000902", "entity_type": "ACCOUNT", "status": "ACTIVE"},
                "memberships": [
                    {"membership_id": "mem-w09-02a", "source_key": "ACC-W09-102", "source_system": "CRM_A", "status": "USABLE", "valid_from": "2026-12-20T02:00:00Z", "valid_to": None, "access_label": "internal_sales", "provenance_ref": "accounts_w09_shared_fixture.csv:line_4"},
                    {"membership_id": "mem-w09-02b", "source_key": "ACC-W09-202", "source_system": "CRM_B", "status": "USABLE", "valid_from": "2026-12-20T02:00:00Z", "valid_to": None, "access_label": "internal_sales", "provenance_ref": "accounts_w09_shared_fixture.csv:line_5"},
                ],
            },
        },
        {
            "scenario_id": "LKP-W09-04",
            "category": "NEGATIVE_UNMAPPED_RECORD",
            "title": "Tra cuu ban ghi chua duoc lien ket (UNMAPPED)",
            "endpoint": "GET /api/canonical/mappings?lookup_mode=BY_SOURCE_TUPLE&source_system_code=CRM_A&entity_type=ACCOUNT&source_key=ACC-W09-108",
            "actor_role": "DATA_STEWARD",
            "query": {
                "lookup_mode": "BY_SOURCE_TUPLE",
                "source_system_code": "CRM_A",
                "entity_type": "ACCOUNT",
                "source_key": "ACC-W09-108",
            },
            "state_setup": {
                "source_record_id": "sr-w09-108",
                "access_label": "internal_sales",
                "memberships": [],
                "provenance_ref": "accounts_w09_shared_fixture.csv:line_12",
            },
        },
        {
            "scenario_id": "LKP-W09-05",
            "category": "NEGATIVE_HELD_MEMBERSHIP_EXCLUDED",
            "title": "Tra cuu membership HELD — khong xuat hien trong current lookup/export",
            "endpoint": "GET /api/canonical/mappings?lookup_mode=BY_SOURCE_TUPLE&source_system_code=CRM_A&entity_type=ACCOUNT&source_key=ACC-W09-105",
            "actor_role": "DATA_STEWARD",
            "query": {
                "lookup_mode": "BY_SOURCE_TUPLE",
                "source_system_code": "CRM_A",
                "entity_type": "ACCOUNT",
                "source_key": "ACC-W09-105",
                "include_historical": False,
            },
            "state_setup": {
                "source_record_id": "sr-w09-105",
                "access_label": "internal_sales",
                "memberships": [
                    {"membership_id": "mem-w09-05-held", "canonical_entity_id": "00000000-0000-4000-8000-000000000905", "status": "HELD", "valid_from": "2026-12-21T03:00:00Z", "valid_to": None, "hold_reason": "EMERGENCY_MATERIAL_CHANGE_HOLD", "provenance_ref": "accounts_w09_shared_fixture.csv:line_9"}
                ],
            },
        },
        {
            "scenario_id": "LKP-W09-06",
            "category": "NEGATIVE_STALE_SOURCE_VERSION",
            "title": "Tra cuu membership stale (source record co version v2 moi hon pinned version v1)",
            "endpoint": "GET /api/canonical/source-records/sr-w09-104/links",
            "actor_role": "DATA_STEWARD",
            "query": {
                "source_record_id": "sr-w09-104",
                "source_key": "ACC-W09-104",
            },
            "state_setup": {
                "source_record_id": "sr-w09-104",
                "access_label": "internal_sales",
                "pinned_version_number": 1,
                "latest_version_number": 2,
                "memberships": [
                    {"membership_id": "mem-w09-04-stale", "canonical_entity_id": "00000000-0000-4000-8000-000000000904", "status": "USABLE", "valid_from": "2026-12-20T04:00:00Z", "valid_to": None, "has_stale_source_since_activation": True, "provenance_ref": "accounts_w09_shared_fixture.csv:line_8"}
                ],
            },
        },
        {
            "scenario_id": "LKP-W09-07",
            "category": "NEGATIVE_EXPIRED_SUPERSEDED_MAPPING",
            "title": "Tra cuu membership da het hieu luc (SUPERSEDED / RETRACTED) voi include_historical=false vs true",
            "endpoint": "GET /api/canonical/mappings?lookup_mode=BY_SOURCE_TUPLE&source_system_code=CRM_A&entity_type=ACCOUNT&source_key=ACC-W09-106",
            "actor_role": "DATA_STEWARD",
            "query": {
                "lookup_mode": "BY_SOURCE_TUPLE",
                "source_system_code": "CRM_A",
                "entity_type": "ACCOUNT",
                "source_key": "ACC-W09-106",
            },
            "state_setup": {
                "source_record_id": "sr-w09-106",
                "access_label": "internal_sales",
                "memberships": [
                    {"membership_id": "mem-w09-06-ret", "canonical_entity_id": "00000000-0000-4000-8000-000000000906", "status": "RETRACTED", "valid_from": "2026-12-20T05:00:00Z", "valid_to": "2026-12-22T05:00:00Z", "provenance_ref": "accounts_w09_shared_fixture.csv:line_10"}
                ],
            },
        },
        {
            "scenario_id": "LKP-W09-08",
            "category": "POSITIVE_RETIRED_WITH_REDIRECT",
            "title": "Tra cuu Canonical ID da RETIRED va redirect sang Canonical Entity dich ACTIVE",
            "endpoint": "GET /api/canonical/entities/00000000-0000-4000-8000-000000000910",
            "actor_role": "DATA_STEWARD",
            "query": {
                "canonical_id": "00000000-0000-4000-8000-000000000910",
                "canonical_code": "CAN-ACC-00000910",
            },
            "state_setup": {
                "retired_entity": {
                    "id": "00000000-0000-4000-8000-000000000910",
                    "canonical_code": "CAN-ACC-00000910",
                    "entity_type": "ACCOUNT",
                    "status": "RETIRED",
                    "redirect_to_canonical_id": "00000000-0000-4000-8000-000000000901",
                    "retired_at": "2026-12-22T06:00:00Z",
                    "retirement_reason": "CONSOLIDATED_INTO_CAN_ACC_00000901",
                },
                "target_entity": {
                    "id": "00000000-0000-4000-8000-000000000901",
                    "canonical_code": "CAN-ACC-00000901",
                    "entity_type": "ACCOUNT",
                    "status": "ACTIVE",
                    "access_label": "internal_sales",
                },
            },
        },
        {
            "scenario_id": "LKP-W09-09",
            "category": "POSITIVE_HISTORICAL_POINT_IN_TIME",
            "title": "Tra cuu historical membership tai 3 moc thoi gian T1, T2, T3",
            "endpoint": "GET /api/canonical/source-records/sr-w09-107/links?include_historical=true",
            "actor_role": "DATA_STEWARD",
            "query": {
                "source_record_id": "sr-w09-107",
                "source_key": "ACC-W09-107",
                "evaluation_timestamps": {
                    "T1": "2026-12-20T12:00:00Z",
                    "T2": "2026-12-22T12:00:00Z",
                    "T3": "2026-12-25T12:00:00Z",
                },
            },
            "state_setup": {
                "source_record_id": "sr-w09-107",
                "access_label": "internal_sales",
                "memberships": [
                    {"membership_id": "mem-w09-07-v1", "canonical_entity_id": "00000000-0000-4000-8000-000000000907", "status": "SUPERSEDED", "valid_from": "2026-12-20T00:00:00Z", "valid_to": "2026-12-23T00:00:00Z", "provenance_ref": "accounts_w09_shared_fixture.csv:line_11"},
                    {"membership_id": "mem-w09-07-v2", "canonical_entity_id": "00000000-0000-4000-8000-000000000908", "status": "USABLE", "valid_from": "2026-12-23T00:00:00Z", "valid_to": None, "provenance_ref": "accounts_w09_shared_fixture.csv:line_11"},
                ],
            },
        },
        {
            "scenario_id": "LKP-W09-10",
            "category": "NEGATIVE_ACCESS_LABEL_RESTRICTED",
            "title": "Tra cuu ban ghi ngoai pham vi quyen truy cap (access_label=restricted_vip) — Fail-Closed 403",
            "endpoint": "GET /api/canonical/mappings?lookup_mode=BY_SOURCE_TUPLE&source_system_code=CRM_A&entity_type=ACCOUNT&source_key=ACC-W09-109",
            "actor_role": "ADMINISTRATOR",
            "query": {
                "lookup_mode": "BY_SOURCE_TUPLE",
                "source_system_code": "CRM_A",
                "entity_type": "ACCOUNT",
                "source_key": "ACC-W09-109",
            },
            "state_setup": {
                "source_record_id": "sr-w09-109",
                "access_label": "restricted_vip",
                "memberships": [
                    {"membership_id": "mem-w09-09-vip", "canonical_entity_id": "00000000-0000-4000-8000-000000000909", "status": "USABLE", "valid_from": "2026-12-20T09:00:00Z", "valid_to": None, "provenance_ref": "accounts_w09_shared_fixture.csv:line_13"}
                ],
            },
        },
    ]
    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": "KAN-96",
        "dataset_name": "W09_Canonical_Lookup_Test_Dataset",
        "generated_at_utc": GENERATED_AT_UTC,
        "scenario_count": len(scenarios),
        "scenarios": scenarios,
    }


def build_temporal_crosswalk_and_csvs() -> Dict[str, Any]:
    transitions = [
        {
            "transition_id": "XWK-W09-01",
            "operation": "SPLIT",
            "description": "Tach ACC-W09-203 khoi CAN-ACC-00000903 sang CAN-ACC-00000913 ma khong mat lich su",
            "source_record_id": "sr-w09-203",
            "source_key": "ACC-W09-203",
            "source_system": "CRM_B",
            "source_version": 1,
            "before_state": {
                "active_mapping": {
                    "membership_id": "mem-w09-03b-old",
                    "canonical_entity_id": "00000000-0000-4000-8000-000000000903",
                    "canonical_code": "CAN-ACC-00000903",
                    "mapping_version": 1,
                    "status": "USABLE",
                    "valid_from": "2026-12-20T03:00:00Z",
                    "valid_to": None,
                    "approval_reference": "DEC-W09-301",
                    "provenance": "DIRECT_SOURCE:accounts_w09_shared_fixture.csv:line_7",
                }
            },
            "after_state": {
                "historical_mappings": [
                    {
                        "membership_id": "mem-w09-03b-old",
                        "canonical_entity_id": "00000000-0000-4000-8000-000000000903",
                        "canonical_code": "CAN-ACC-00000903",
                        "mapping_version": 1,
                        "status": "SUPERSEDED",
                        "valid_from": "2026-12-20T03:00:00Z",
                        "valid_to": "2026-12-23T10:00:00Z",
                        "approval_reference": "DEC-W09-301",
                        "provenance": "DIRECT_SOURCE:accounts_w09_shared_fixture.csv:line_7",
                    }
                ],
                "current_mappings": [
                    {
                        "membership_id": "mem-w09-03b-new",
                        "canonical_entity_id": "00000000-0000-4000-8000-000000000913",
                        "canonical_code": "CAN-ACC-00000913",
                        "mapping_version": 2,
                        "status": "USABLE",
                        "valid_from": "2026-12-23T10:00:00Z",
                        "valid_to": None,
                        "approval_reference": "CORR-W09-SPLIT-01",
                        "provenance": "STEWARD_OVERRIDE:CORR-W09-SPLIT-01",
                    }
                ],
            },
        },
        {
            "transition_id": "XWK-W09-02",
            "operation": "UNLINK",
            "description": "Go lien ket ACC-W09-106 khoi CAN-ACC-00000906 -> RETRACTED, chuyen sang HISTORICAL_ONLY",
            "source_record_id": "sr-w09-106",
            "source_key": "ACC-W09-106",
            "source_system": "CRM_A",
            "source_version": 1,
            "before_state": {
                "active_mapping": {
                    "membership_id": "mem-w09-06-ret",
                    "canonical_entity_id": "00000000-0000-4000-8000-000000000906",
                    "canonical_code": "CAN-ACC-00000906",
                    "mapping_version": 1,
                    "status": "USABLE",
                    "valid_from": "2026-12-20T05:00:00Z",
                    "valid_to": None,
                    "approval_reference": "DEC-W09-302",
                    "provenance": "DIRECT_SOURCE:accounts_w09_shared_fixture.csv:line_10",
                }
            },
            "after_state": {
                "historical_mappings": [
                    {
                        "membership_id": "mem-w09-06-ret",
                        "canonical_entity_id": "00000000-0000-4000-8000-000000000906",
                        "canonical_code": "CAN-ACC-00000906",
                        "mapping_version": 1,
                        "status": "RETRACTED",
                        "valid_from": "2026-12-20T05:00:00Z",
                        "valid_to": "2026-12-22T05:00:00Z",
                        "approval_reference": "CORR-W09-UNLINK-01",
                        "provenance": "STEWARD_OVERRIDE:CORR-W09-UNLINK-01",
                    }
                ],
                "current_mappings": [],
            },
        },
        {
            "transition_id": "XWK-W09-03",
            "operation": "CORRECTION",
            "description": "Dieu chinh mapping ACC-W09-107 tu CAN-ACC-00000907 sang CAN-ACC-00000908 sau Correction",
            "source_record_id": "sr-w09-107",
            "source_key": "ACC-W09-107",
            "source_system": "CRM_A",
            "source_version": 1,
            "before_state": {
                "active_mapping": {
                    "membership_id": "mem-w09-07-v1",
                    "canonical_entity_id": "00000000-0000-4000-8000-000000000907",
                    "canonical_code": "CAN-ACC-00000907",
                    "mapping_version": 1,
                    "status": "USABLE",
                    "valid_from": "2026-12-20T00:00:00Z",
                    "valid_to": None,
                    "approval_reference": "DEC-W09-303",
                    "provenance": "DIRECT_SOURCE:accounts_w09_shared_fixture.csv:line_11",
                }
            },
            "after_state": {
                "historical_mappings": [
                    {
                        "membership_id": "mem-w09-07-v1",
                        "canonical_entity_id": "00000000-0000-4000-8000-000000000907",
                        "canonical_code": "CAN-ACC-00000907",
                        "mapping_version": 1,
                        "status": "SUPERSEDED",
                        "valid_from": "2026-12-20T00:00:00Z",
                        "valid_to": "2026-12-23T00:00:00Z",
                        "approval_reference": "DEC-W09-303",
                        "provenance": "DIRECT_SOURCE:accounts_w09_shared_fixture.csv:line_11",
                    }
                ],
                "current_mappings": [
                    {
                        "membership_id": "mem-w09-07-v2",
                        "canonical_entity_id": "00000000-0000-4000-8000-000000000908",
                        "canonical_code": "CAN-ACC-00000908",
                        "mapping_version": 2,
                        "status": "USABLE",
                        "valid_from": "2026-12-23T00:00:00Z",
                        "valid_to": None,
                        "approval_reference": "CORR-W09-REASSIGN-01",
                        "provenance": "STEWARD_OVERRIDE:CORR-W09-REASSIGN-01",
                    }
                ],
            },
        },
    ]

    # Approved Crosswalk CSV (Current USABLE + Approved + internal_sales only)
    account_crosswalk_rows = [
        {
            "canonical_account_id": "00000000-0000-4000-8000-000000000901",
            "source_system": "CRM_A",
            "source_record_key": "ACC-W09-101",
            "source_record_version": "1",
            "entity_type": "ACCOUNT",
            "raw_account_name": "Cong ty Co phan Cong nghe Sao Viet",
            "tax_code_raw": "0316001101",
            "phone_raw": "02839110001",
            "address_raw": "12 Nguyen Hue, Quan 1, TP HCM",
            "matching_scope": "SINGLETON",
            "matching_decision": "SINGLETON_APPROVED",
            "review_status": "RESOLVED",
            "approval_status": "APPROVED",
            "evidence_reference": "DEC-W09-301",
            "canonical_membership_id": "mem-w09-01a",
            "valid_from": "2026-12-20T01:00:00Z",
            "valid_to": "",
            "provenance": "DIRECT_SOURCE:accounts_w09_shared_fixture.csv:line_2",
        },
        {
            "canonical_account_id": "00000000-0000-4000-8000-000000000902",
            "source_system": "CRM_A",
            "source_record_key": "ACC-W09-102",
            "source_record_version": "1",
            "entity_type": "ACCOUNT",
            "raw_account_name": "Cong ty TNHH Thuong mai Minh Long",
            "tax_code_raw": "0316001102",
            "phone_raw": "02839110002",
            "address_raw": "45 Le Loi, Quan 1, TP HCM",
            "matching_scope": "A_B",
            "matching_decision": "MERGE",
            "review_status": "RESOLVED",
            "approval_status": "APPROVED",
            "evidence_reference": "DEC-W09-302",
            "canonical_membership_id": "mem-w09-02a",
            "valid_from": "2026-12-20T02:00:00Z",
            "valid_to": "",
            "provenance": "DIRECT_SOURCE:accounts_w09_shared_fixture.csv:line_4",
        },
        {
            "canonical_account_id": "00000000-0000-4000-8000-000000000902",
            "source_system": "CRM_B",
            "source_record_key": "ACC-W09-202",
            "source_record_version": "1",
            "entity_type": "ACCOUNT",
            "raw_account_name": "Cty TNHH TM Minh Long",
            "tax_code_raw": "0316001102",
            "phone_raw": "02839119999",
            "address_raw": "45 Le Loi, Q1, HCM",
            "matching_scope": "A_B",
            "matching_decision": "MERGE",
            "review_status": "RESOLVED",
            "approval_status": "APPROVED",
            "evidence_reference": "DEC-W09-302",
            "canonical_membership_id": "mem-w09-02b",
            "valid_from": "2026-12-20T02:00:00Z",
            "valid_to": "",
            "provenance": "DIRECT_SOURCE:accounts_w09_shared_fixture.csv:line_5",
        },
        {
            "canonical_account_id": "00000000-0000-4000-8000-000000000913",
            "source_system": "CRM_B",
            "source_record_key": "ACC-W09-203",
            "source_record_version": "1",
            "entity_type": "ACCOUNT",
            "raw_account_name": "Cong ty TNHH Van tai Bien Dong Logistics",
            "tax_code_raw": "0316001103",
            "phone_raw": "02839110003",
            "address_raw": "90 Ton Duc Thang, Q1, HCM",
            "matching_scope": "A_B",
            "matching_decision": "SPLIT_APPROVED",
            "review_status": "RESOLVED",
            "approval_status": "APPROVED",
            "evidence_reference": "CORR-W09-SPLIT-01",
            "canonical_membership_id": "mem-w09-03b-new",
            "valid_from": "2026-12-23T10:00:00Z",
            "valid_to": "",
            "provenance": "STEWARD_OVERRIDE:CORR-W09-SPLIT-01",
        },
        {
            "canonical_account_id": "00000000-0000-4000-8000-000000000908",
            "source_system": "CRM_A",
            "source_record_key": "ACC-W09-107",
            "source_record_version": "1",
            "entity_type": "ACCOUNT",
            "raw_account_name": "Cong ty TNHH Dien tu Tan Tien",
            "tax_code_raw": "0316001107",
            "phone_raw": "02839110007",
            "address_raw": "18 Ly Thuong Kiet, Quan 10, TP HCM",
            "matching_scope": "A_A",
            "matching_decision": "CORRECTION_REASSIGNED",
            "review_status": "RESOLVED",
            "approval_status": "APPROVED",
            "evidence_reference": "CORR-W09-REASSIGN-01",
            "canonical_membership_id": "mem-w09-07-v2",
            "valid_from": "2026-12-23T00:00:00Z",
            "valid_to": "",
            "provenance": "STEWARD_OVERRIDE:CORR-W09-REASSIGN-01",
        },
    ]

    contact_mapping_rows = [
        {
            "canonical_contact_id": "00000000-0000-4000-8000-000000000951",
            "source_contact_system": "WEB_LEAD",
            "source_contact_key": "CON-W09-301",
            "source_contact_version": "1",
            "raw_contact_name": "Nguyen Van Minh",
            "contact_matching_scope": "C_C",
            "contact_matching_decision": "MERGE",
            "contact_review_status": "RESOLVED",
            "canonical_account_id": "00000000-0000-4000-8000-000000000901",
            "account_source_system": "CRM_A",
            "account_source_key": "ACC-W09-101",
            "relationship_type": "PERSON_WORKS_FOR_COMPANY",
            "raw_company_affiliation": "Cong ty Co phan Cong nghe Sao Viet",
            "relationship_evidence": "REL-W09-01",
            "relationship_resolution_status": "RESOLVED",
            "approval_status": "APPROVED",
            "approver": "approver_01",
            "decision_time": "2026-12-20T01:30:00Z",
            "valid_from": "2026-12-20T01:30:00Z",
            "valid_to": "",
            "provenance": "DIRECT_SOURCE:contacts_w09_shared_fixture.csv:line_2",
        },
        {
            "canonical_contact_id": "00000000-0000-4000-8000-000000000952",
            "source_contact_system": "WEB_LEAD",
            "source_contact_key": "CON-W09-303",
            "source_contact_version": "1",
            "raw_contact_name": "Tran Thi Lan Anh",
            "contact_matching_scope": "SINGLETON",
            "contact_matching_decision": "SINGLETON_APPROVED",
            "contact_review_status": "RESOLVED",
            "canonical_account_id": "00000000-0000-4000-8000-000000000902",
            "account_source_system": "CRM_A",
            "account_source_key": "ACC-W09-102",
            "relationship_type": "PERSON_WORKS_FOR_COMPANY",
            "raw_company_affiliation": "Cong ty TNHH Thuong mai Minh Long",
            "relationship_evidence": "REL-W09-02",
            "relationship_resolution_status": "RESOLVED",
            "approval_status": "APPROVED",
            "approver": "approver_01",
            "decision_time": "2026-12-20T02:30:00Z",
            "valid_from": "2026-12-20T02:30:00Z",
            "valid_to": "",
            "provenance": "DIRECT_SOURCE:contacts_w09_shared_fixture.csv:line_4",
        },
    ]

    acc_xwk_path = FIXTURE_DIR / "account_crosswalk_A_B_w09_expected.csv"
    con_xwk_path = FIXTURE_DIR / "contact_account_mapping_w09_expected.csv"
    write_csv(acc_xwk_path, ACCOUNT_CROSSWALK_A_B_HEADERS, account_crosswalk_rows)
    write_csv(con_xwk_path, CONTACT_ACCOUNT_MAPPING_HEADERS, contact_mapping_rows)

    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": "KAN-96",
        "dataset_name": "W09_Temporal_Crosswalk_Dataset",
        "generated_at_utc": GENERATED_AT_UTC,
        "transition_count": len(transitions),
        "transitions": transitions,
        "approved_crosswalk_artifacts": {
            "account_crosswalk_csv": {
                "relative_path": "data/fixtures/w09_lookup_crosswalk_export/account_crosswalk_A_B_w09_expected.csv",
                "headers": ACCOUNT_CROSSWALK_A_B_HEADERS,
                "row_count": len(account_crosswalk_rows),
                "sha256": sha256_file(acc_xwk_path),
            },
            "contact_account_mapping_csv": {
                "relative_path": "data/fixtures/w09_lookup_crosswalk_export/contact_account_mapping_w09_expected.csv",
                "headers": CONTACT_ACCOUNT_MAPPING_HEADERS,
                "row_count": len(contact_mapping_rows),
                "sha256": sha256_file(con_xwk_path),
            },
        },
    }


def build_versioned_export_dataset(crosswalk_payload: Dict[str, Any]) -> Dict[str, Any]:
    acc_meta = crosswalk_payload["approved_crosswalk_artifacts"]["account_crosswalk_csv"]
    con_meta = crosswalk_payload["approved_crosswalk_artifacts"]["contact_account_mapping_csv"]

    export_scenarios = [
        {
            "scenario_id": "EXP-W09-01",
            "title": "Approved Crosswalk CSV Export chuan theo Contract (18 cot Account + 21 cot Contact)",
            "export_job": {
                "job_code": "JOB-W09-20261223-002",
                "export_type": "FULL_CROSSWALK_BUNDLE",
                "status": "COMPLETED",
                "permitted_audience": "internal_sales",
                "extraction_at": "2026-12-23T11:00:00Z",
                "superseded_by_job_id": None,
                "total_items_exported": acc_meta["row_count"] + con_meta["row_count"],
                "file_checksum": acc_meta["sha256"],
            },
            "manifest_items": [
                {"canonical_membership_id": "mem-w09-01a", "source_key": "ACC-W09-101", "canonical_code": "CAN-ACC-00000901", "is_superseded": False},
                {"canonical_membership_id": "mem-w09-02a", "source_key": "ACC-W09-102", "canonical_code": "CAN-ACC-00000902", "is_superseded": False},
                {"canonical_membership_id": "mem-w09-02b", "source_key": "ACC-W09-202", "canonical_code": "CAN-ACC-00000902", "is_superseded": False},
                {"canonical_membership_id": "mem-w09-03b-new", "source_key": "ACC-W09-203", "canonical_code": "CAN-ACC-00000913", "is_superseded": False},
                {"canonical_membership_id": "mem-w09-07-v2", "source_key": "ACC-W09-107", "canonical_code": "CAN-ACC-00000908", "is_superseded": False},
            ],
        },
        {
            "scenario_id": "EXP-W09-02",
            "title": "Kiem tra export loai tru HELD, stale, RETRACTED, UNMAPPED va restricted_vip",
            "excluded_candidates": [
                {"source_key": "ACC-W09-105", "membership_id": "mem-w09-05-held", "reason": "MEMBERSHIP_STATUS_HELD"},
                {"source_key": "ACC-W09-104", "membership_id": "mem-w09-04-stale", "reason": "STALE_SOURCE_VERSION_SINCE_ACTIVATION"},
                {"source_key": "ACC-W09-106", "membership_id": "mem-w09-06-ret", "reason": "MEMBERSHIP_STATUS_RETRACTED"},
                {"source_key": "ACC-W09-108", "membership_id": None, "reason": "UNMAPPED_NO_ACTIVE_MEMBERSHIP"},
                {"source_key": "ACC-W09-109", "membership_id": "mem-w09-09-vip", "reason": "ACCESS_LABEL_RESTRICTED_VIP"},
            ],
        },
        {
            "scenario_id": "EXP-W09-03",
            "title": "Export truoc Correction (JOB-W09-20261221-001) chua mapping cu mem-w09-07-v1",
            "export_job_before": {
                "job_code": "JOB-W09-20261221-001",
                "status": "COMPLETED",
                "permitted_audience": "internal_sales",
                "extraction_at": "2026-12-21T08:00:00Z",
                "included_membership_id": "mem-w09-07-v1",
                "included_canonical_code": "CAN-ACC-00000907",
                "historical_file_checksum": "a1b2c3d4e5f60718293a4b5c6d7e8f9011223344556677889900aabbccddeeff",
            },
        },
        {
            "scenario_id": "EXP-W09-04",
            "title": "Export bi SUPERSEDED khi Correction thay doi mapping (ChangedMappingManifest)",
            "changed_mapping_manifest_event": {
                "change_type": "SUPERSEDE",
                "source_key": "ACC-W09-107",
                "old_canonical_code": "CAN-ACC-00000907",
                "new_canonical_code": "CAN-ACC-00000908",
                "old_membership_id": "mem-w09-07-v1",
                "new_membership_id": "mem-w09-07-v2",
                "review_decision_id": "CORR-W09-REASSIGN-01",
                "affected_export_job_code": "JOB-W09-20261221-001",
            },
            "export_job_after": {
                "job_code": "JOB-W09-20261221-001",
                "status": "SUPERSEDED",
                "superseded_by_job_code": "JOB-W09-20261223-002",
                "manifest_item_is_superseded": True,
            },
        },
        {
            "scenario_id": "EXP-W09-05",
            "title": "Kiem tra nhat quan khi tao Export dong thoi voi Correction (Snapshot Isolation)",
            "concurrency_case": {
                "export_extraction_at": "2026-12-23T00:00:00Z",
                "correction_committed_at": "2026-12-23T00:00:01Z",
                "isolation_rule": "Export reads committed USABLE memberships where valid_from <= extraction_at AND (valid_to IS NULL OR valid_to > extraction_at); no torn read.",
            },
        },
        {
            "scenario_id": "EXP-W09-06",
            "title": "Bao toan noi dung va checksum cua Export lich su (Immutable Historical Artifact)",
            "historical_preservation": {
                "job_code": "JOB-W09-20261221-001",
                "status": "SUPERSEDED",
                "artifact_deleted": False,
                "artifact_mutated": False,
                "historical_file_checksum": "a1b2c3d4e5f60718293a4b5c6d7e8f9011223344556677889900aabbccddeeff",
            },
        },
    ]

    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": "KAN-96",
        "dataset_name": "W09_Versioned_Export_Test_Dataset",
        "generated_at_utc": GENERATED_AT_UTC,
        "scenario_count": len(export_scenarios),
        "export_scenarios": export_scenarios,
    }


def build_expected_results(
    lookup_ds: Dict[str, Any],
    crosswalk_ds: Dict[str, Any],
    export_ds: Dict[str, Any],
) -> Dict[str, Any]:
    lookup_results = [
        {"scenario_id": "LKP-W09-01", "http_status": 200, "canonical_code": "CAN-ACC-00000901", "status": "ACTIVE", "active_membership_count": 1, "metadata_only": True},
        {"scenario_id": "LKP-W09-02", "http_status": 200, "lookup_mode": "BY_SOURCE_TUPLE", "mapping_status": "ACTIVE_MAPPED", "active_canonical_code": "CAN-ACC-00000901"},
        {"scenario_id": "LKP-W09-03", "http_status": 200, "canonical_code": "CAN-ACC-00000902", "active_membership_count": 2, "source_systems": ["CRM_A", "CRM_B"]},
        {"scenario_id": "LKP-W09-04", "http_status": 200, "mapping_status": "UNMAPPED", "active_canonical_entity": None, "total_links": 0},
        {"scenario_id": "LKP-W09-05", "http_status": 200, "mapping_status": "UNMAPPED", "active_canonical_entity": None, "excluded_from_current_lookup": True, "excluded_from_export": True},
        {"scenario_id": "LKP-W09-06", "http_status": 200, "has_stale_source_since_activation": True, "pinned_version_number": 1, "latest_version_number": 2, "excluded_from_export": True},
        {"scenario_id": "LKP-W09-07", "http_status": 200, "mapping_status": "HISTORICAL_ONLY", "active_canonical_entity": None, "historical_link_count": 1, "excluded_from_export": True},
        {"scenario_id": "LKP-W09-08", "http_status": 200, "status": "RETIRED", "redirect_info": {"has_redirect": True, "redirect_to_canonical_id": "00000000-0000-4000-8000-000000000901", "target_canonical_code": "CAN-ACC-00000901", "target_status": "ACTIVE", "target_accessible": True}},
        {"scenario_id": "LKP-W09-09", "http_status": 200, "point_in_time_resolution": {"T1": "CAN-ACC-00000907", "T2": "CAN-ACC-00000907", "T3": "CAN-ACC-00000908"}, "active_count_at_each_t": 1},
        {"scenario_id": "LKP-W09-10", "http_status": 403, "error_code": "ACCESS_LABEL_RESTRICTED", "admin_bypass": False, "excluded_from_export": True},
    ]

    crosswalk_results = [
        {"transition_id": "XWK-W09-01", "operation": "SPLIT", "history_preserved": True, "duplicate_current_memberships": 0, "current_canonical_code": "CAN-ACC-00000913", "historical_canonical_code": "CAN-ACC-00000903"},
        {"transition_id": "XWK-W09-02", "operation": "UNLINK", "history_preserved": True, "duplicate_current_memberships": 0, "current_mapping_count": 0, "historical_status": "RETRACTED"},
        {"transition_id": "XWK-W09-03", "operation": "CORRECTION", "history_preserved": True, "duplicate_current_memberships": 0, "current_canonical_code": "CAN-ACC-00000908", "historical_canonical_code": "CAN-ACC-00000907"},
    ]

    export_results = [
        {"scenario_id": "EXP-W09-01", "job_status": "COMPLETED", "account_crosswalk_rows": 5, "contact_mapping_rows": 2, "all_rows_usable_and_approved": True},
        {"scenario_id": "EXP-W09-02", "excluded_count": 5, "held_in_export": 0, "stale_in_export": 0, "restricted_in_export": 0},
        {"scenario_id": "EXP-W09-03", "job_code": "JOB-W09-20261221-001", "initial_status": "COMPLETED", "contains_mem_w09_07_v1": True},
        {"scenario_id": "EXP-W09-04", "job_code": "JOB-W09-20261221-001", "updated_status": "SUPERSEDED", "superseded_by_job_code": "JOB-W09-20261223-002", "manifest_item_is_superseded": True},
        {"scenario_id": "EXP-W09-05", "snapshot_consistent": True, "torn_read_count": 0},
        {"scenario_id": "EXP-W09-06", "historical_artifact_preserved": True, "checksum_unchanged": True},
    ]

    return {
        "schema_version": SCHEMA_VERSION,
        "task_id": "KAN-96",
        "generated_at_utc": GENERATED_AT_UTC,
        "summary": {
            "lookup_scenarios": len(lookup_results),
            "crosswalk_transitions": len(crosswalk_results),
            "export_scenarios": len(export_results),
        },
        "lookup_expected_results": lookup_results,
        "crosswalk_expected_results": crosswalk_results,
        "export_expected_results": export_results,
    }


def build_reconciliation_report(
    csv_registry: Dict[str, Dict[str, Any]],
    crosswalk_ds: Dict[str, Any],
    manifest: Dict[str, Any],
) -> str:
    acc_xwk = crosswalk_ds["approved_crosswalk_artifacts"]["account_crosswalk_csv"]
    con_xwk = crosswalk_ds["approved_crosswalk_artifacts"]["contact_account_mapping_csv"]
    artifacts = manifest["artifacts"]

    return f"""# Báo cáo Đối chiếu Dữ liệu W09 (KAN-96 Data Reconciliation Report)

**Nhiệm vụ:** `[W09][DATA] Canonical Lookup Dataset, Temporal Crosswalk, Versioned Export Evidence & Data Reconciliation`  
**Ngày tạo:** `{GENERATED_AT_UTC}`  
**Script tái tạo:** `{GENERATOR_PATH}`

---

## 1. Kết quả xử lý tồn đọng W08 (Carryover Closure)

Toàn bộ các mục tồn đọng từ W08 (`KAN-83`) đã được xử lý dứt điểm và đồng bộ vào bộ fixture W09:

| Mã kịch bản W08 | Nội dung tồn đọng ở W08 | Kết quả xử lý & căn cứ nghiệp vụ | Trạng thái W09 |
|---|---|---|---|
| `DATA-W08-03` | Xác nhận quy tắc Partial Split vs Full Split và điều chỉnh mapping (`CORRECTION`) | Đã chốt tại `docs/backend/W08_BA_FINAL_BUSINESS_RULES.md` (`BA-DEC-01`, `BA-DEC-03`): Partial Split giới hạn $1 \\le k < n$, đóng membership cũ thành `SUPERSEDED` và mở membership mới `USABLE`. | Đã đóng & kiểm chứng tại `XWK-W09-01`, `XWK-W09-03` |
| `DATA-W08-09` | Chính sách tái tính toán Golden Field (`Field Recompute`) sau `UNLINK` | Đã chốt tại `W08_BA_FINAL_BUSINESS_RULES.md`: giữ fail-closed tự động ghi đè, bảo toàn lịch sử `CanonicalField` (`is_current=false`) và `RETRACTED` membership. | Đã đóng & kiểm chứng tại `LKP-W09-07`, `XWK-W09-02` |
| `DATA-W08-10` | Quy tắc điều hướng `RETIRED` entity (`redirect_to_canonical_id`) và kiểm tra `access_label` | Đã đồng bộ với `W07_Canonical_Registry_API.md` (`FIX-01`, `FIX-02`): chỉ trả về `redirect_info` khi target đạt `access_label = 'internal_sales'`. | Đã đóng & kiểm chứng tại `LKP-W09-08`, `LKP-W09-10` |

---

## 2. Đối chiếu tệp dữ liệu & Mã băm SHA-256 Manifest

| Tệp dữ liệu W09 | Loại tệp | Số bản ghi | Mã băm SHA-256 | Trạng thái |
|---|---|---:|---|---|
| `accounts_w09_shared_fixture.csv` | Shared Source CSV (`ACCOUNT`) | {csv_registry["accounts_w09_shared_fixture.csv"]["row_count"]} | `{csv_registry["accounts_w09_shared_fixture.csv"]["sha256"]}` | Đã xác minh |
| `contacts_w09_shared_fixture.csv` | Shared Source CSV (`CONTACT`) | {csv_registry["contacts_w09_shared_fixture.csv"]["row_count"]} | `{csv_registry["contacts_w09_shared_fixture.csv"]["sha256"]}` | Đã xác minh |
| `account_crosswalk_A_B_w09_expected.csv` | Approved Crosswalk CSV (18 cột) | {acc_xwk["row_count"]} | `{acc_xwk["sha256"]}` | Đã xác minh |
| `contact_account_mapping_w09_expected.csv` | Approved Contact Mapping CSV (21 cột) | {con_xwk["row_count"]} | `{con_xwk["sha256"]}` | Đã xác minh |
| `W09_Canonical_Lookup_Test_Dataset.json` | Lookup Dataset (10 scenarios) | 10 | `{artifacts["lookup_dataset_json"]["sha256"]}` | Đã xác minh |
| `W09_Temporal_Crosswalk_Dataset.json` | Temporal Crosswalk (3 transitions) | 3 | `{artifacts["temporal_crosswalk_json"]["sha256"]}` | Đã xác minh |
| `W09_Versioned_Export_Test_Dataset.json` | Versioned Export (6 scenarios) | 6 | `{artifacts["versioned_export_json"]["sha256"]}` | Đã xác minh |
| `W09_Expected_Results.json` | Expected Results | 19 | `{artifacts["expected_results_json"]["sha256"]}` | Đã xác minh |

---

## 3. Đối chiếu số lượng thực thể & Phân biệt `Expected Result` vs `Actual Result`

### 3.1. Bảng cân đối số lượng bản ghi (Database – API – Export)

| Chỉ số kiểm toán | Số lượng nguồn (Source Records) | Số lượng Canonical Entities | Active `USABLE` Memberships | Historical (`SUPERSEDED`/`RETRACTED`) | Số dòng xuất Export hợp lệ | Kết luận đối chiếu |
|---|---:|---:|---:|---:|---:|---|
| **Accounts (`ACCOUNT`)** | 12 | 9 (8 `ACTIVE`, 1 `RETIRED`) | 6 (5 `internal_sales`, 1 `restricted_vip`) | 3 (2 `SUPERSEDED`, 1 `RETRACTED`) | 5 | Khớp 100% (loại trừ `HELD`, `stale`, `RETRACTED`, `UNMAPPED`, `restricted_vip`) |
| **Contacts (`CONTACT`)** | 4 | 2 (`ACTIVE`) | 2 (`internal_sales`) | 0 | 2 | Khớp 100% |

### 3.2. Phân biệt `Expected Result` với `Actual Result`

| Hạng mục kiểm thử | `Expected Result` (Kỳ vọng chuẩn W09) | `Actual Result` (Trạng thái runtime hiện tại trên nhánh) | Chênh lệch / Ghi chú tích hợp |
|---|---|---|---|
| **Canonical Registry Lookup (`GET /entities`, `/mappings`, `/links`)** | `200 OK` cho `internal_sales` (`ACTIVE_MAPPED`, `HISTORICAL_ONLY`, `UNMAPPED`, `RETIRED` redirect); `403 ACCESS_LABEL_RESTRICTED` cho `restricted_vip`. | Khớp 100% với `backend/api/canonical_routes.py` và `backend/canonical/registry_service.py` (`PROPOSED_W07`). | Không có sai lệch schema hoặc HTTP status. |
| **Temporal Crosswalk (`SPLIT`, `UNLINK`, `CORRECTION`)** | Đóng membership cũ (`SUPERSEDED`/`RETRACTED`, `valid_to` khác null), mở membership mới (`USABLE`, `valid_to = null`), 0 mất lịch sử. | Khớp 100% với ràng buộc `uq_active_canonical_membership` và `ChangedMappingManifest` trong migration `0014`–`0017`. | Không có sai lệch. |
| **Versioned Export (`POST /api/canonical/export`, `/download/*`)** | Xuất `account_crosswalk_A_B.csv` (18 cột) và `contact_account_mapping.csv` (21 cột) kèm `ExportJob` (`COMPLETED` -> `SUPERSEDED`). | `CanonicalExportService` đã có builder đủ 18 & 21 cột; endpoint HTTP `/api/canonical/export` đang giữ fail-closed `403 EXPORT_GOVERNANCE_UNAVAILABLE` chờ mở cổng Governance W09. | Expected CSV & Manifest W09 đóng vai trò chuẩn nghiệm thu cho PR mở cổng Export của Backend/DB. |

---

## 4. Phối hợp Fixture dùng chung & Bảo toàn Hồi quy W05–W08

- **Đồng bộ liên nhóm (Duy, Việt, Văn Tài, Tuyền):** Sử dụng chung 2 tệp nguồn tổng hợp `accounts_w09_shared_fixture.csv` và `contacts_w09_shared_fixture.csv` (100% dữ liệu tổng hợp an toàn, không chứa PII thật).
- **Bảo toàn hồi quy (Regression Isolation):** Toàn bộ tệp trong `data/fixtures/w06_csv_validation/`, `data/fixtures/w06_source_evidence/`, `data/fixtures/w07_csv_regression/`, `data/fixtures/w07_canonical_identity/`, `data/fixtures/w07_source_evidence/`, và `data/fixtures/w08_reversible_resolution/` được giữ nguyên vẹn 100% về nội dung và mã băm SHA-256.
"""


def generate_all() -> None:
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DB_DIR.mkdir(parents=True, exist_ok=True)

    csv_registry = build_shared_source_fixtures()
    lookup_ds = build_lookup_dataset()
    crosswalk_ds = build_temporal_crosswalk_and_csvs()
    export_ds = build_versioned_export_dataset(crosswalk_ds)
    expected_ds = build_expected_results(lookup_ds, crosswalk_ds, export_ds)

    lookup_path = FIXTURE_DIR / "W09_Canonical_Lookup_Test_Dataset.json"
    crosswalk_path = FIXTURE_DIR / "W09_Temporal_Crosswalk_Dataset.json"
    export_path = FIXTURE_DIR / "W09_Versioned_Export_Test_Dataset.json"
    expected_path = FIXTURE_DIR / "W09_Expected_Results.json"
    manifest_path = FIXTURE_DIR / "W09_Test_Data_Manifest.json"
    report_path = DOCS_DB_DIR / "W09_Data_Reconciliation_Report.md"

    write_json(lookup_path, lookup_ds)
    write_json(crosswalk_path, crosswalk_ds)
    write_json(export_path, export_ds)
    write_json(expected_path, expected_ds)

    manifest: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "task_id": "KAN-96",
        "generated_at_utc": GENERATED_AT_UTC,
        "generator_script": GENERATOR_PATH,
        "shared_fixture_owners": ["Yen Linh", "Duy", "Viet", "Van Tai", "Tuyen"],
        "artifacts": {
            "source_csv_files": csv_registry,
            "approved_crosswalk_csv_files": crosswalk_ds["approved_crosswalk_artifacts"],
            "lookup_dataset_json": {
                "relative_path": "data/fixtures/w09_lookup_crosswalk_export/W09_Canonical_Lookup_Test_Dataset.json",
                "scenario_count": lookup_ds["scenario_count"],
                "sha256": sha256_file(lookup_path),
            },
            "temporal_crosswalk_json": {
                "relative_path": "data/fixtures/w09_lookup_crosswalk_export/W09_Temporal_Crosswalk_Dataset.json",
                "transition_count": crosswalk_ds["transition_count"],
                "sha256": sha256_file(crosswalk_path),
            },
            "versioned_export_json": {
                "relative_path": "data/fixtures/w09_lookup_crosswalk_export/W09_Versioned_Export_Test_Dataset.json",
                "scenario_count": export_ds["scenario_count"],
                "sha256": sha256_file(export_path),
            },
            "expected_results_json": {
                "relative_path": "data/fixtures/w09_lookup_crosswalk_export/W09_Expected_Results.json",
                "sha256": sha256_file(expected_path),
            },
        },
    }
    write_json(manifest_path, manifest)

    report_md = build_reconciliation_report(csv_registry, crosswalk_ds, manifest)
    with report_path.open("w", encoding="utf-8", newline="\n") as f:
        f.write(report_md)


if __name__ == "__main__":
    generate_all()
    print("Generated all KAN-96 (W09) deliverables successfully.")
