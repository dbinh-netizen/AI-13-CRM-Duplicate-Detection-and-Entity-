import csv
import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURE_DIR = REPO_ROOT / "data" / "fixtures" / "w08_reversible_resolution"
DOCS_DB_DIR = REPO_ROOT / "docs" / "database_erd"
GENERATOR_SCRIPT = REPO_ROOT / "scripts" / "generate_w08_reversible_dataset.py"

VALID_ENTITY_STATUSES = {"ACTIVE", "MERGED", "SPLIT", "ARCHIVED", "RETIRED"}
VALID_MEMBERSHIP_STATUSES = {"USABLE", "HELD", "SUPERSEDED", "RETRACTED"}
VALID_DECISION_TYPES = {"DUPLICATE", "MERGE", "DISTINCT", "RELATED"}


def canonical_fixture_bytes(path: Path) -> bytes:
    working = path.read_bytes()
    if not (REPO_ROOT / ".git").exists():
        return working
    relative = path.relative_to(REPO_ROOT).as_posix()
    canonical = subprocess.check_output(["git", "show", f":{relative}"], cwd=REPO_ROOT)
    assert working in (canonical, canonical.replace(b"\n", b"\r\n")), (
        f"Fixture differs from Git beyond checkout line endings: {relative}"
    )
    return canonical


def sha256_file(path: Path) -> str:
    return hashlib.sha256(canonical_fixture_bytes(path)).hexdigest()


def test_all_six_kan83_deliverables_exist():
    expected_files = [
        FIXTURE_DIR / "accounts_w08_source_a.csv",
        FIXTURE_DIR / "accounts_w08_source_a_v2.csv",
        FIXTURE_DIR / "accounts_w08_source_b.csv",
        FIXTURE_DIR / "contacts_w08_source.csv",
        FIXTURE_DIR / "W08_Reversible_Resolution_Test_Dataset.json",
        FIXTURE_DIR / "W08_Expected_Results.json",
        FIXTURE_DIR / "W08_Test_Data_Manifest.json",
        DOCS_DB_DIR / "W08_Source_Provenance_Report.md",
        DOCS_DB_DIR / "W08_Data_Reconciliation_Report.md",
        GENERATOR_SCRIPT,
    ]
    for path in expected_files:
        assert path.exists(), f"Missing KAN-83 deliverable: {path}"


def test_csv_headers_and_rows_match_w07_intake_contract():
    w07_acc_headers = (REPO_ROOT / "data/fixtures/w07_csv_regression/accounts_w07_regression_a.csv").read_text(encoding="utf-8").splitlines()[0].split(",")
    w07_con_headers = (REPO_ROOT / "data/fixtures/w07_csv_regression/contacts_w07_regression.csv").read_text(encoding="utf-8").splitlines()[0].split(",")

    for acc_file in ("accounts_w08_source_a.csv", "accounts_w08_source_a_v2.csv", "accounts_w08_source_b.csv"):
        with (FIXTURE_DIR / acc_file).open("r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            assert reader.fieldnames == w07_acc_headers, f"Header mismatch in {acc_file}"
            rows = list(reader)
            keys = [r["source_key"] for r in rows]
            assert len(keys) == len(set(keys)) and all(keys)
            assert all(r["entity_type"] == "COMPANY" for r in rows)

    with (FIXTURE_DIR / "contacts_w08_source.csv").open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == w07_con_headers, "Header mismatch in contacts_w08_source.csv"
        rows = list(reader)
        keys = [r["source_key"] for r in rows]
        assert len(keys) == len(set(keys)) and all(keys)
        assert all(r["entity_type"] == "CONTACT" for r in rows)


def test_manifest_sha256_and_row_counts_match():
    manifest = json.loads((FIXTURE_DIR / "W08_Test_Data_Manifest.json").read_text(encoding="utf-8"))
    assert manifest["task_id"] == "KAN-83"
    for filename, meta in manifest["artifacts"]["source_csv_files"].items():
        fpath = REPO_ROOT / meta["relative_path"]
        assert sha256_file(fpath) == meta["sha256"]
        with fpath.open("r", encoding="utf-8", newline="") as f:
            assert len(list(csv.DictReader(f))) == meta["row_count"]
    for key in ("dataset_json", "expected_results_json"):
        meta = manifest["artifacts"][key]
        assert sha256_file(REPO_ROOT / meta["relative_path"]) == meta["sha256"]


def test_twelve_scenarios_and_expected_results_alignment():
    dataset = json.loads((FIXTURE_DIR / "W08_Reversible_Resolution_Test_Dataset.json").read_text(encoding="utf-8"))
    expected = json.loads((FIXTURE_DIR / "W08_Expected_Results.json").read_text(encoding="utf-8"))
    scenarios, results = dataset["scenarios"], expected["expected_results"]
    assert len(scenarios) == 12 and len(results) == 12
    assert [s["scenario_id"] for s in scenarios] == [f"DATA-W08-{i:02d}" for i in range(1, 13)]
    assert [r["scenario_id"] for r in results] == [f"DATA-W08-{i:02d}" for i in range(1, 13)]
    for r in results:
        assert r["business_rule_status"] in {"APPROVED", "PROPOSED_W08", "PENDING_BUSINESS_RULE"}
    assert [r["scenario_id"] for r in results if r["business_rule_status"] == "PENDING_BUSINESS_RULE"] == ["DATA-W08-09"]
    assert [r["scenario_id"] for r in results if r["business_rule_status"] == "PROPOSED_W08"] == ["DATA-W08-03", "DATA-W08-10"]


def test_physical_provenance_anchors_resolve_to_real_csv_rows():
    dataset = json.loads((FIXTURE_DIR / "W08_Reversible_Resolution_Test_Dataset.json").read_text(encoding="utf-8"))
    cache = {}
    for sc in dataset["scenarios"]:
        init = sc["initial_state"]
        for item in init.get("memberships", []) + init.get("source_version_timeline", []):
            fname, line_tok = item["provenance_ref"].split(" ")[0].split(":")
            line_num = int(line_tok.replace("line_", ""))
            if fname not in cache:
                with (FIXTURE_DIR / fname).open("r", encoding="utf-8", newline="") as f:
                    cache[fname] = list(csv.reader(f))
            assert 2 <= line_num <= len(cache[fname])


def test_db_schema_invariants_and_w06_w07_regression():
    dataset = json.loads((FIXTURE_DIR / "W08_Reversible_Resolution_Test_Dataset.json").read_text(encoding="utf-8"))
    expected = json.loads((FIXTURE_DIR / "W08_Expected_Results.json").read_text(encoding="utf-8"))
    for sc in dataset["scenarios"]:
        init = sc["initial_state"]
        for ent in init.get("canonical_entities", []):
            assert ent["status"] in VALID_ENTITY_STATUSES
        for mem in init.get("memberships", []):
            assert mem["status"] in VALID_MEMBERSHIP_STATUSES
        for cst in init.get("pair_decision_constraints", []):
            assert cst["source_key_a"] < cst["source_key_b"]
        pe = sc["proposal_and_evidence"]
        if "action_type" in pe:
            assert pe["action_type"] in VALID_DECISION_TYPES
        if pe.get("approved_by"):
            assert pe["proposed_by"] != pe["approved_by"]

    sc11 = next(r for r in expected["expected_results"] if r["scenario_id"] == "DATA-W08-11")
    assert sc11["valid_decision_outcome"]["active_membership_count_at_any_t"] == 1
    sc12 = next(r for r in expected["expected_results"] if r["scenario_id"] == "DATA-W08-12")
    assert sc12["valid_decision_outcome"]["database_state_after"]["orphan_records"] == 0

    for stem in ("accounts_w07_regression_a", "accounts_w07_regression_b", "contacts_w07_regression"):
        w07_dir = REPO_ROOT / "data/fixtures/w07_csv_regression"
        m = json.loads((w07_dir / f"{stem}.manifest.json").read_text(encoding="utf-8"))
        assert sha256_file(w07_dir / f"{stem}.csv") == m["file_sha256"]


def test_generation_script_is_deterministic_and_idempotent(tmp_path):
    script = tmp_path / GENERATOR_SCRIPT.relative_to(REPO_ROOT)
    script.parent.mkdir(parents=True)
    script.write_bytes(GENERATOR_SCRIPT.read_bytes())
    fixture_dir = tmp_path / FIXTURE_DIR.relative_to(REPO_ROOT)
    manifest_path = fixture_dir / "W08_Test_Data_Manifest.json"
    before = canonical_fixture_bytes(FIXTURE_DIR / manifest_path.name)

    for _ in range(2):
        subprocess.run([sys.executable, str(script)], cwd=tmp_path, check=True)
        assert manifest_path.read_bytes() == before
        manifest = json.loads(before)
        artifacts = manifest["artifacts"]
        for meta in (*artifacts["source_csv_files"].values(), artifacts["dataset_json"], artifacts["expected_results_json"]):
            assert hashlib.sha256((tmp_path / meta["relative_path"]).read_bytes()).hexdigest() == meta["sha256"]
