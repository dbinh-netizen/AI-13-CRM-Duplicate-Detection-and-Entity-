import csv
import hashlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "data" / "fixtures" / "w09_lookup_crosswalk_export"
DOCS_DB_DIR = REPO_ROOT / "docs" / "database_erd"
GENERATOR_SCRIPT = REPO_ROOT / "scripts" / "generate_w09_lookup_crosswalk_export_dataset.py"

# Load backend/canonical/constants.py directly so tests run cleanly on both Python 3.8 local and Python 3.12 CI
_const_spec = importlib.util.spec_from_file_location(
    "canonical_constants", REPO_ROOT / "backend" / "canonical" / "constants.py"
)
_const_mod = importlib.util.module_from_spec(_const_spec)
assert _const_spec and _const_spec.loader
_const_spec.loader.exec_module(_const_mod)
ACCOUNT_CROSSWALK_A_B_HEADERS = _const_mod.ACCOUNT_CROSSWALK_A_B_HEADERS
CONTACT_ACCOUNT_MAPPING_HEADERS = _const_mod.CONTACT_ACCOUNT_MAPPING_HEADERS


def canonical_fixture_bytes(path: Path) -> bytes:
    working = path.read_bytes()
    if not (REPO_ROOT / ".git").exists():
        return working
    relative = path.relative_to(REPO_ROOT).as_posix()
    try:
        canonical = subprocess.check_output(
            ["git", "show", f":{relative}"],
            cwd=REPO_ROOT,
            stderr=subprocess.DEVNULL,
        )
    except subprocess.CalledProcessError:
        return working.replace(b"\r\n", b"\n")
    assert working in (canonical, canonical.replace(b"\n", b"\r\n")), (
        f"Fixture differs from Git beyond checkout line endings: {relative}"
    )
    return canonical


def sha256_file(path: Path) -> str:
    return hashlib.sha256(canonical_fixture_bytes(path)).hexdigest()


def test_all_kan96_deliverables_exist():
    expected_files = [
        FIXTURE_DIR / "accounts_w09_shared_fixture.csv",
        FIXTURE_DIR / "contacts_w09_shared_fixture.csv",
        FIXTURE_DIR / "account_crosswalk_A_B_w09_expected.csv",
        FIXTURE_DIR / "contact_account_mapping_w09_expected.csv",
        FIXTURE_DIR / "W09_Canonical_Lookup_Test_Dataset.json",
        FIXTURE_DIR / "W09_Temporal_Crosswalk_Dataset.json",
        FIXTURE_DIR / "W09_Versioned_Export_Test_Dataset.json",
        FIXTURE_DIR / "W09_Expected_Results.json",
        FIXTURE_DIR / "W09_Test_Data_Manifest.json",
        DOCS_DB_DIR / "W09_Data_Reconciliation_Report.md",
        GENERATOR_SCRIPT,
    ]
    for path in expected_files:
        assert path.exists(), f"Missing KAN-96 deliverable: {path}"


def test_csv_headers_match_intake_and_export_contracts():
    w07_acc_headers = (
        (REPO_ROOT / "data/fixtures/w07_csv_regression/accounts_w07_regression_a.csv")
        .read_text(encoding="utf-8")
        .splitlines()[0]
        .split(",")
    )
    w07_con_headers = (
        (REPO_ROOT / "data/fixtures/w07_csv_regression/contacts_w07_regression.csv")
        .read_text(encoding="utf-8")
        .splitlines()[0]
        .split(",")
    )

    with (FIXTURE_DIR / "accounts_w09_shared_fixture.csv").open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == w07_acc_headers
        rows = list(reader)
        assert len({r["source_key"] for r in rows}) == len(rows)

    with (FIXTURE_DIR / "contacts_w09_shared_fixture.csv").open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == w07_con_headers
        rows = list(reader)
        assert len({r["source_key"] for r in rows}) == len(rows)

    with (FIXTURE_DIR / "account_crosswalk_A_B_w09_expected.csv").open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == ACCOUNT_CROSSWALK_A_B_HEADERS
        assert len(reader.fieldnames) == 18

    with (FIXTURE_DIR / "contact_account_mapping_w09_expected.csv").open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == CONTACT_ACCOUNT_MAPPING_HEADERS
        assert len(reader.fieldnames) == 21


def test_manifest_sha256_and_row_counts_match():
    manifest = json.loads((FIXTURE_DIR / "W09_Test_Data_Manifest.json").read_text(encoding="utf-8"))
    assert manifest["task_id"] == "KAN-96"
    artifacts = manifest["artifacts"]

    for group in ("source_csv_files", "approved_crosswalk_csv_files"):
        for _, meta in artifacts[group].items():
            fpath = REPO_ROOT / meta["relative_path"]
            assert sha256_file(fpath) == meta["sha256"]
            with fpath.open("r", encoding="utf-8", newline="") as f:
                assert len(list(csv.DictReader(f))) == meta["row_count"]

    for key in ("lookup_dataset_json", "temporal_crosswalk_json", "versioned_export_json", "expected_results_json"):
        meta = artifacts[key]
        assert sha256_file(REPO_ROOT / meta["relative_path"]) == meta["sha256"]


def test_lookup_crosswalk_export_invariants_and_exclusions():
    lookup_ds = json.loads((FIXTURE_DIR / "W09_Canonical_Lookup_Test_Dataset.json").read_text(encoding="utf-8"))
    crosswalk_ds = json.loads((FIXTURE_DIR / "W09_Temporal_Crosswalk_Dataset.json").read_text(encoding="utf-8"))
    export_ds = json.loads((FIXTURE_DIR / "W09_Versioned_Export_Test_Dataset.json").read_text(encoding="utf-8"))
    expected = json.loads((FIXTURE_DIR / "W09_Expected_Results.json").read_text(encoding="utf-8"))

    assert [s["scenario_id"] for s in lookup_ds["scenarios"]] == [f"LKP-W09-{i:02d}" for i in range(1, 11)]
    assert [r["scenario_id"] for r in expected["lookup_expected_results"]] == [f"LKP-W09-{i:02d}" for i in range(1, 11)]
    assert [t["transition_id"] for t in crosswalk_ds["transitions"]] == [f"XWK-W09-{i:02d}" for i in range(1, 4)]
    assert [s["scenario_id"] for s in export_ds["export_scenarios"]] == [f"EXP-W09-{i:02d}" for i in range(1, 7)]

    # Verify HELD, stale, RETRACTED, UNMAPPED, and restricted_vip never leak into approved crosswalk CSV
    with (FIXTURE_DIR / "account_crosswalk_A_B_w09_expected.csv").open("r", encoding="utf-8", newline="") as f:
        exported_keys = {row["source_record_key"] for row in csv.DictReader(f)}

    excluded_keys = {"ACC-W09-104", "ACC-W09-105", "ACC-W09-106", "ACC-W09-108", "ACC-W09-109"}
    assert exported_keys.isdisjoint(excluded_keys), f"Excluded keys leaked into export: {exported_keys & excluded_keys}"
    assert exported_keys == {"ACC-W09-101", "ACC-W09-102", "ACC-W09-202", "ACC-W09-203", "ACC-W09-107"}

    # Verify no duplicate active memberships and history preserved across SPLIT, UNLINK, CORRECTION
    for tr in crosswalk_ds["transitions"]:
        after = tr["after_state"]
        assert len(after["current_mappings"]) <= 1
        assert len(after["historical_mappings"]) >= 1
        for hist in after["historical_mappings"]:
            assert hist["status"] in {"SUPERSEDED", "RETRACTED"}
            assert hist["valid_to"] is not None


def test_w07_and_w08_regression_fixtures_untouched():
    w08_manifest = json.loads(
        (REPO_ROOT / "data/fixtures/w08_reversible_resolution/W08_Test_Data_Manifest.json").read_text(encoding="utf-8")
    )
    w08_artifacts = w08_manifest["artifacts"]
    for meta in (
        *w08_artifacts["source_csv_files"].values(),
        w08_artifacts["dataset_json"],
        w08_artifacts["expected_results_json"],
    ):
        assert sha256_file(REPO_ROOT / meta["relative_path"]) == meta["sha256"]


def test_generation_script_is_deterministic_and_idempotent(tmp_path):
    script = tmp_path / GENERATOR_SCRIPT.relative_to(REPO_ROOT)
    script.parent.mkdir(parents=True)
    script.write_bytes(GENERATOR_SCRIPT.read_bytes())

    fixture_dir = tmp_path / FIXTURE_DIR.relative_to(REPO_ROOT)
    manifest_path = fixture_dir / "W09_Test_Data_Manifest.json"
    before = canonical_fixture_bytes(FIXTURE_DIR / manifest_path.name)

    for _ in range(2):
        subprocess.run([sys.executable, str(script)], cwd=tmp_path, check=True)
        assert manifest_path.read_bytes() == before
        manifest = json.loads(before)
        artifacts = manifest["artifacts"]
        for meta in (
            *artifacts["source_csv_files"].values(),
            *artifacts["approved_crosswalk_csv_files"].values(),
            artifacts["lookup_dataset_json"],
            artifacts["temporal_crosswalk_json"],
            artifacts["versioned_export_json"],
            artifacts["expected_results_json"],
        ):
            assert hashlib.sha256((tmp_path / meta["relative_path"]).read_bytes()).hexdigest() == meta["sha256"]
