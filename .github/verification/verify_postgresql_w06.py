"""Run W06 governance and W07 database tests only against this verifier's disposable PostgreSQL server."""

import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from scripts.verify_postgresql_intake_concurrency import (  # noqa: E402
    IMAGE, PGDATA, VerificationUnavailable, require, run_container,
)

W06 = "tests/test_w06_review_persistence.py"
NATIVE = ".github/verification/test_postgresql_w06.py"
DATABASE_PLUGIN = "w06_postgresql_databases"
PLAN = {
    f"{NATIVE}::test_fresh_database": ("PG-MIG-01", "PG-MIG-13", "PG-MIG-14", "PG27-01"),
    f"{NATIVE}::test_populated_upgrade_and_reupgrade": (
        "PG-MIG-02", "PG-MIG-03", "PG-MIG-04", "PG-MIG-05", "PG-MIG-06", "PG-MIG-07",
        "PG-MIG-08", "PG-MIG-09", "PG-MIG-10", "PG-MIG-13", "PG-MIG-14", "PG-MIG-15",
    ),
    f"{NATIVE}::test_downgrade_rejects_w06_history": ("PG-MIG-11",),
    f"{NATIVE}::test_upgrade_ddl_rolls_back": ("PG-MIG-12",),
    f"{NATIVE}::test_w07_postgresql_migration_roundtrip_and_history": ("PG-W07-MIGRATION", "PG27-01", "PG27-07"),
    f"{NATIVE}::test_w07_postgresql_half_open_interval_integrity": ("PG-W07-INTERVALS", "PG27-07"),
    f"{NATIVE}::test_w07_postgresql_concurrent_overlapping_inserts": ("PG-W07-CONCURRENCY", "PG27-07"),
    f"{NATIVE}::test_w07_postgresql_existing_data_preflight[overlap]": ("PG-W07-PREFLIGHT-OVERLAP", "PG27-07"),
    f"{NATIVE}::test_w07_postgresql_existing_data_preflight[self_redirect]": (
        "PG-W07-PREFLIGHT-SELF-REDIRECT", "PG27-07",
    ),
    f"{NATIVE}::test_w07_postgresql_registry_api_populated_readonly": ("PG27-01", "PG27-09"),
    f"{NATIVE}::test_w07_postgresql_explicit_activation_maker_checker": ("PG27-02",),
    f"{NATIVE}::test_w07_postgresql_concurrent_activation_same_decision": ("PG27-03", "PG27-05"),
    f"{NATIVE}::test_w07_postgresql_concurrent_activation_overlapping_records": (
        "PG27-04", "PG27-05", "PG27-07",
    ),
    f"{NATIVE}::test_w07_postgresql_activation_idempotency_and_retry": ("PG27-05",),
    f"{NATIVE}::test_w07_postgresql_activation_rejects_partial_state": ("PG27-05",),
    f"{NATIVE}::test_w07_postgresql_activation_atomic_rollback": ("PG27-06",),
    f"{NATIVE}::test_w07_postgresql_activation_stale_evidence_and_conflicts": ("PG27-08", "PG27-05"),
    f"{NATIVE}::test_w07_postgresql_activation_rbac_maker_checker_and_labels": ("PG27-09",),
    f"{NATIVE}::test_preserves_pr14_triggers_and_rollback": ("PG-TRG-PR14", "PG-MIG-14"),
    f"{NATIVE}::test_historical_source_version_protects_raw_payload": ("PG-TRG-VERSION",),
    f"{NATIVE}::test_historical_f2_upgrade_postgresql": ("PG-F2-HIST",),
    f"{NATIVE}::test_intake_serializes_with_forbidden_source_version_update": ("PG-SVI-22",),
    f"{W06}::test_match_snap_02": ("PG-SNAP-01",),
    f"{W06}::test_match_snap_03": ("PG-SNAP-02",),
    f"{W06}::test_match_snap_08": ("PG-SNAP-03",),
    f"{NATIVE}::test_source_advances_between_proposal_and_approval": ("PG-SNAP-04", "PG-SNAP-06"),
    f"{W06}::test_http_def_18_activation_rejects_snapshot_that_became_stale": (
        "PG-SNAP-05", "PG-SNAP-06", "PG27-08",
    ),
    f"{W06}::test_act_snap_01": ("PG-SNAP-07",),
    f"{NATIVE}::test_activation_blocks_intake_until_commit": ("PG-SNAP-07", "PG-SNAP-08", "PG-SNAP-09"),
    f"{NATIVE}::test_intake_lock_rejects_activation_with_nowait": (
        "PG-SNAP-08", "PG-SNAP-09", "PG-SNAP-10", "PG-SNAP-11",
    ),
    f"{W06}::test_act_snap_12": ("PG-SNAP-11", "PG-SNAP-12"),
    f"{W06}::test_gold_snap_02": ("PG-GOLD-01",),
    f"{W06}::test_end_to_end_snapshot_lineage": ("PG-GOLD-01", "PG-GOLD-02"),
    f"{NATIVE}::test_two_golden_writers_serialize": ("PG-GOLD-03", "PG-GOLD-06"),
    f"{W06}::test_gold_snap_04": ("PG-GOLD-04", "PG-GOLD-05"),
    f"{W06}::test_gold_snap_11": ("PG-GOLD-07",),
    f"{W06}::test_gold_snap_09": ("PG-GOLD-08",),
    f"{W06}::test_def_19_authenticated_http_compatibility": (
        "PG-REV-01", "PG-REV-02", "PG-REV-03", "PG-REV-04", "PG-REV-05", "PG-REV-15",
    ),
    f"{W06}::test_http_def_08_16_reject_resumed_proposal_once": ("PG-REV-06", "PG-REV-14", "PG-REV-15"),
    f"{W06}::test_http_def_rejects_unbound_proposal[HTTP-DEF-09]": ("PG-REV-07",),
    f"{W06}::test_http_def_rejects_unbound_proposal[HTTP-DEF-10]": ("PG-REV-08",),
    f"{W06}::test_http_def_rejects_unbound_proposal[HTTP-DEF-11]": ("PG-REV-09",),
    f"{W06}::test_http_def_13_14_rejects_unauthorized_approval": ("PG-REV-10", "PG-REV-11"),
    f"{W06}::test_http_def_concurrent_defer_approve_reject": ("PG-REV-12", "PG-REV-14"),
    f"{W06}::test_http_def_17_concurrent_proposal_replacement": ("PG-REV-13",),
    f"{W06}::test_http_def_20_rolls_back_failed_approval_audit": ("PG-REV-16",),
    f"{W06}::test_def_18_historical_deferred_decision_is_immutable": ("PG-REV-17",),
    f"{W06}::test_http_def_15_legacy_request_on_task_without_deferral": ("PG-REV-18",),
    f"{W06}::test_rel_02_04_07_08_11_15_preserve_existing_relationships": (
        "PG-REL-01", "PG-REL-02", "PG-REL-03", "PG-REL-07",
    ),
    f"{NATIVE}::test_concurrent_held_proposals_do_not_duplicate": ("PG-REL-04", "PG-REL-05"),
    f"{W06}::test_rel_12_replay_does_not_duplicate_edges_or_audit": ("PG-REL-05",),
    f"{W06}::test_rel_14_audit_failure_rolls_back_new_held_edge": ("PG-REL-06",),
    **{
        f"{W06}::test_exp_http_is_closed_to_unverified_audiences[{method}-{path}]": ("PG-EXP-GUARD",)
        for method, path in (
            ("POST", "/api/canonical/export"), ("GET", "/api/canonical/downloads"),
            ("GET", "/api/canonical/download/account-crosswalk"),
            ("GET", "/api/canonical/download/contact-account-mapping"),
            ("GET", "/api/canonical/download/process-report-pdf"),
            ("GET", "/api/export/crosswalk.csv"),
        )
    },
    f"{W06}::test_exp_unverified_attempts_leave_jobs_and_artifacts_intact": ("PG-EXP-GUARD",),
}
for _node_id, _case_list in tuple(PLAN.items()):
    PLAN[_node_id] = tuple(dict.fromkeys((*_case_list, "PG27-10")))
PLAN.update({
    f"{NATIVE}::test_pg28_upgrade_and_guard": ("PG28-01",),
    f"{NATIVE}::test_pg28_duplicate_preflight": ("PG28-02",),
    f"{NATIVE}::test_pg28_scope_defaults_and_history": ("PG28-03",),
    f"{NATIVE}::test_pg28_registry_activation": ("PG28-04",),
    f"{NATIVE}::test_pg28_non_admin_roundtrip": ("PG28-05",),
    f"{NATIVE}::test_w08_postgresql_0016_reversal_and_lifecycle_triggers": ("PG-W08-01",),
    f"{NATIVE}::test_w08_postgresql_0016_temporal_reversal_and_downgrade_guard": ("PG-W08-02",),
    f"{NATIVE}::test_w08_postgresql_decision_bound_to_record": ("PG-W08-03",),
    f"{NATIVE}::test_w08_postgresql_replay_changed_target": ("PG-W08-04",),
    f"{NATIVE}::test_w08_postgresql_retirement_with_open_usable_membership": ("PG-W08-05",),
    f"{NATIVE}::test_w08_postgresql_cycle_35": ("PG-W08-06",),
    f"{NATIVE}::test_w08_postgresql_preflight_cycle": ("PG-W08-07",),
    f"{NATIVE}::test_w08_postgresql_attach_vs_retire": ("PG-W08-08",),
})
PLAN.update({
    f"{NATIVE}::test_ai31_postgresql_pair_creation_contends_across_runs[commit]": ("PG-AI31-02-CREATE",),
    f"{NATIVE}::test_ai31_postgresql_pair_creation_contends_across_runs[rollback]": (
        "PG-AI31-02-CREATE-ROLLBACK",
    ),
    f"{NATIVE}::test_ai31_postgresql_refresh_locks_before_task_mutation[submit]": ("PG-AI31-02-REFRESH-SUBMIT",),
    f"{NATIVE}::test_ai31_postgresql_refresh_locks_before_task_mutation[adjudicate]": (
        "PG-AI31-02-REFRESH-ADJUDICATE",
    ),
    f"{NATIVE}::test_ai31_postgresql_rejection_rolls_back_task_hold_and_audit": ("PG-AI31-05-REJECT-ROLLBACK",),
    f"{W06}::test_ai31_01_missing_edge_holds_cluster_review[support-from-another-run]": (
        "PG-AI31-01-INCOMPLETE",
    ),
    **{
        f"{W06}::test_ai31_01_foreign_conflict_still_blocks_cluster[{stage}]": ("PG-AI31-01-CROSS-RUN",)
        for stage in ("approval", "activation")
    },
    **{
        f"{W06}::test_ai31_01_evidence_edits_invalidate_cluster_binding[left_raw_value-{stage}]": (
            "PG-AI31-01-BINDING",
        )
        for stage in ("approval", "activation")
    },
    f"{W06}::test_act_snap_08": ("PG-AI31-01-BINDING",),
    f"{W06}::test_ai31_03_match_all_tracks_incremental_versions_and_lost_blockers": ("PG-AI31-03-LOST-BLOCKER",),
    f"{W06}::test_ai31_03_failed_incremental_run_preserves_checkpoint_and_review": (
        "PG-AI31-03-CHECKPOINT-ROLLBACK",
    ),
    **{
        f"{W06}::test_ai31_04_temporal_separation_holds_only_former_peers[{explicit}-{action}]": (
            f"PG-AI31-04-{action}",
        )
        for explicit in (False, True)
        for action in ("SPLIT", "UNLINK")
    },
    f"{W06}::test_ai31_04_audited_candidate_split_does_not_veto_unrelated_pair": ("PG-AI31-04-EXACT-PAIR",),
    **{
        f"{W06}::test_ai31_05_matching_and_review_keep_terminal_pair_on_hold[{decision}]": (
            "PG-AI31-05-TERMINAL-HOLD",
        )
        for decision in ("DUPLICATE-REJECT", "DISTINCT-APPROVE")
    },
    f"{W06}::test_ai31_06_current_assessment_history_and_constraint_filters": ("PG-AI31-06-WORKLIST",),
})
PLAN.update({
    f"{NATIVE}::test_pg33_populated_0017_upgrade_and_downgrade_guard": ("PG33-01-MIGRATION",),
    f"{NATIVE}::test_pg33_w08_proposal_contention_and_manifest_replay[adjudicate]": (
        "PG33-03-ADJUDICATION-FIRST", "PG33-09-MANIFEST-REPLAY",
    ),
    f"{NATIVE}::test_pg33_w08_proposal_contention_and_manifest_replay[activate]": (
        "PG33-03-ACTIVATION-FIRST", "PG33-09-MANIFEST-REPLAY",
    ),
    f"{NATIVE}::test_pg33_w08_deadlock_sqlstate_rolls_back_and_retries": ("PG33-03-DEADLOCK-ROLLBACK",),
    **{
        f"tests/test_w08_batch_reversal_persistence.py::test_direct_batch_rejects_mismatched_approval_without_writes[{field}]": (
            f"PG33-04-BINDING-{field.upper()}",
        )
        for field in ("task", "proposal", "entity", "action", "membership", "version")
    },
    "tests/test_w08_batch_reversal_persistence.py::test_direct_batch_rejects_same_count_staying_member_replacement": (
        "PG33-05-STALE-MEMBERS",
    ),
    **{
        f"{NATIVE}::test_pg33_legacy_resolution_authorization[{operation}]": (f"PG33-06-{operation.upper()}-AUTH",)
        for operation in ("split", "unlink")
    },
    f"{NATIVE}::test_pg33_legacy_split_contends_with_w07_activation[split]": ("PG33-06-SPLIT-FIRST",),
    f"{NATIVE}::test_pg33_legacy_split_contends_with_w07_activation[activate]": ("PG33-06-ACTIVATION-FIRST",),
    **{
        f"tests/test_w08_matching_safety.py::test_pr32_matching_after_approved_batch_correction[{action}]": (
            f"PG33-07-{action}-MATCHING",
        )
        for action in ("SPLIT", "UNLINK")
    },
})
PLAN.update({
    f"{NATIVE}::test_pg_w09_temporal_lookup_crosswalk_and_explain_plans": ("PG-W09-01",),
    f"{NATIVE}::test_pg_w09_concurrent_export_and_correction_consistency[export_first]": ("PG-W09-02",),
    f"{NATIVE}::test_pg_w09_concurrent_export_and_correction_consistency[correction_first]": ("PG-W09-03",),
})
CASE_IDS = sorted({case for cases in PLAN.values() for case in cases})
IDENTITY_SQL = (
    "SELECT current_database(), current_user, inet_server_port(), "
    "current_setting('data_directory'), current_setting('server_version_num')"
)
SAFE_HTTP_RESULTS = re.compile(
    r"\[(?:\(\d{3}, (?:None|'[A-Z][A-Z0-9_]*')\)(?:, )?)+\]"
)


def _set_alembic_database_url(config: Config, database_url: str) -> None:
    # Alembic's ConfigParser interpolates percent signs when it reads this value.
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))


class DisposableDatabases:
    """Allocate one database per test inside the verified, owned PostgreSQL container."""

    def __init__(self, repo, port, user, password):
        require(repo == REPO and re.fullmatch(r"pr18_w06_[a-f0-9]{16}", user) is not None,
                "Unrecognized disposable PostgreSQL identity")
        require(port > 0 and self.valid_password(password), "Invalid disposable connection parameters")
        self.repo = repo
        self.control_url = sa.URL.create(
            "postgresql+psycopg2", username=user, password=password, host="127.0.0.1", port=port, database=user,
            query={"connect_timeout": "5", "options": "-c lock_timeout=12000 -c statement_timeout=40000"},
        )

    @staticmethod
    def valid_password(value):
        return isinstance(value, str) and re.fullmatch(r"[a-f0-9]{48}", value) is not None

    def _checked_engine(self, url):
        require(url.set(database=self.control_url.database) == self.control_url, "Unexpected engine URL")
        engine = sa.create_engine(url)

        @sa.event.listens_for(engine, "connect")
        def verify_identity(dbapi_connection, _record):
            try:
                with dbapi_connection.cursor() as cursor:
                    cursor.execute(IDENTITY_SQL)
                    database, user, port, directory, version = cursor.fetchone()
                    require(
                        (database, user, port, directory) == (url.database, url.username, 5432, PGDATA)
                        and int(version) // 10000 == 15,
                        "Connected to a different PostgreSQL server or database",
                    )
            finally:
                dbapi_connection.rollback()

        return engine

    def verified_identity(self):
        with self._checked_engine_context(self.control_url) as engine, engine.connect() as connection:
            require(not sa.inspect(connection).get_table_names(schema="public"), "Control database must be empty")
        return {
            "version_major": 15, "host": self.control_url.host, "host_port": self.control_url.port,
            "server_port": 5432, "database": self.control_url.database, "user": self.control_url.username,
            "storage": "disposable tmpfs",
        }

    @contextmanager
    def _checked_engine_context(self, url):
        engine = self._checked_engine(url)
        try:
            yield engine
        finally:
            engine.dispose()

    @contextmanager
    def database(self):
        name = f"w06_case_{uuid4().hex}"
        with self._checked_engine_context(self.control_url) as admin:
            with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                connection.exec_driver_sql(f'CREATE DATABASE "{name}"')
            try:
                with self._checked_engine_context(self.control_url.set(database=name)) as engine:
                    with engine.connect() as connection:
                        require(not sa.inspect(connection).get_table_names(schema="public"),
                                "Case database must be empty before migration")
                    yield engine
            finally:
                with admin.connect().execution_options(isolation_level="AUTOCOMMIT") as connection:
                    connection.exec_driver_sql(f'DROP DATABASE "{name}"')

    def config(self):
        config = Config(str(self.repo / "alembic.ini"))
        config.set_main_option("script_location", str(self.repo / "backend" / "alembic"))
        return config

    def migrate(self, engine, target="head", *, downgrade=False):
        url = engine.url
        require(url.set(database=self.control_url.database) == self.control_url
                and re.fullmatch(r"w06_case_[a-f0-9]{32}", url.database) is not None,
                "Migration target is outside the disposable case database")
        config = self.config()
        _set_alembic_database_url(config, url.render_as_string(hide_password=False))

        def verified_engine(configuration, prefix, **_kwargs):
            require(sa.make_url(configuration[f"{prefix}url"]) == url,
                    "Alembic selected a different database URL")
            return engine

        # Alembic reads its URL from the checked config. The FastAPI app imported
        # by pytest still boots in memory; only these fixtures receive PG sessions.
        require(os.environ["DATABASE_URL"] == "sqlite:///:memory:", "Unsafe ambient database URL")
        with patch.object(sa, "engine_from_config", verified_engine):
            operation = command.downgrade if downgrade else command.upgrade
            operation(config, target)


class Results:
    def __init__(self, databases=None):
        self.databases = databases
        self.collected = set()
        self.tests = {}

    def pytest_configure(self, config):
        if self.databases is not None:
            config.pluginmanager.register(self.databases, DATABASE_PLUGIN)

    def pytest_collection_finish(self, session):
        self.collected = {item.nodeid for item in session.items}

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_makereport(self, item, call):
        result = yield
        report = result.get_result()
        entry = self.tests.setdefault(item.nodeid, {"status": "NOT TESTED"})
        if report.failed:
            entry.update(status="FAILED", phase=report.when)
            file, line, _ = report.location
            if line is not None:
                entry["location"] = f"{file}:{line + 1}"
            if call.excinfo is not None:
                error = call.excinfo.value
                entry["error_type"] = type(error).__name__
                for frame in reversed(call.excinfo.traceback):
                    try:
                        frame_path = Path(str(frame.path)).resolve()
                        relative_path = frame_path.relative_to(REPO).as_posix()
                    except (OSError, ValueError):
                        continue
                    entry["failure_location"] = f"{relative_path}:{frame.lineno + 1}"
                    break
                # Retain only the overlap test's compact HTTP status/code tuple;
                # arbitrary assertion text and response bodies may contain data.
                assertion_details = str(error)
                if SAFE_HTTP_RESULTS.fullmatch(assertion_details):
                    entry["safe_assertion_details"] = assertion_details
                while error is not None:
                    state = getattr(getattr(error, "orig", error), "pgcode", None)
                    if isinstance(state, str) and re.fullmatch(r"[A-Z0-9]{5}", state):
                        entry["sqlstate"] = state
                        break
                    error = error.__cause__
        elif report.when == "call" and report.passed:
            entry["status"] = "PASS"


def run_cases(*, databases=None):
    # Prevent bootstrap or subprocesses from using a pre-existing PostgreSQL URL.
    os.environ["DATABASE_URL"] = "sqlite:///:memory:"
    os.environ["APP_ENV"] = "integration"
    os.environ["PYTEST_ADDOPTS"] = ""
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    results = Results(databases)
    args = ["-q", "-p", "no:cacheprovider", *PLAN]
    if databases is None:
        args.insert(0, "--collect-only")
    previous_logging = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        code = pytest.main(args, plugins=[results])
    finally:
        logging.disable(previous_logging)
    return int(code), results


def classify(report, results=None):
    test_results = results.tests if results is not None else {}
    for case in CASE_IDS:
        tests = {name: test_results.get(name, {"status": "NOT TESTED"})
                 for name, cases in PLAN.items() if case in cases}
        statuses = {result["status"] for result in tests.values()}
        status = "FAILED" if "FAILED" in statuses else "PASS" if statuses == {"PASS"} else "NOT TESTED"
        report["cases"].append({"case": case, "status": status, "tests": tests})
    if report.get("error"):
        report["status"] = "FAILED"
    elif all(case["status"] == "PASS" for case in report["cases"]):
        report["status"] = "PASS"
    elif any(case["status"] == "FAILED" for case in report["cases"]):
        report["status"] = "FAILED"
    else:
        report["status"] = "NOT TESTED"


def verify_database(report, repo, port, user, password):
    databases = DisposableDatabases(repo, port, user, password)
    report["identity"] = databases.verified_identity()
    scripts = ScriptDirectory.from_config(databases.config())
    heads = scripts.get_heads()
    require(len(heads) == 1 and scripts.get_revision("0013").down_revision == "0012"
            and scripts.get_revision("0012").down_revision == "0011"
            and scripts.get_revision("0011").down_revision == "0010", "Unexpected W06 migration graph")
    report["head"] = heads[0]
    code, results = run_cases(databases=databases)
    report["pytest_exit"] = code
    if results.collected != set(PLAN) or code not in (0, 1):
        report["error"] = "PostgreSQL test inventory or test runner failed"
    if code and not any(entry["status"] == "FAILED" for entry in results.tests.values()):
        report["error"] = "PostgreSQL pytest exited without a failed test result"
    classify(report, results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--run-disposable-docker", action="store_true")
    mode.add_argument("--check-plan", action="store_true")
    parser.add_argument("--report-json", type=Path)
    args = parser.parse_args()
    if args.check_plan:
        with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
            code, results = run_cases()
        if code or results.collected != set(PLAN):
            print("W06 PostgreSQL test inventory could not be collected.")
            return 1
        print(f"Collected {len(PLAN)} PostgreSQL test selections for {len(CASE_IDS)} case IDs. No tests executed.")
        return 0

    report = {
        "schema": 1, "image": IMAGE, "cases": [],
        "blocked_contract": ["Approved cross-pool relationship transition", "Positive Export EXP-P01..EXP-P15"],
    }
    try:
        # Keep driver/Docker/application output out of the public report and CI logs.
        with open(os.devnull, "w", encoding="utf-8") as sink, redirect_stdout(sink), redirect_stderr(sink):
            run_container(report, verify_database=verify_database, name_prefix="pr18_w06")
    except VerificationUnavailable:
        report["unavailable"] = "Local Docker executable is unavailable."
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        if "identity" not in report:
            report["unavailable"] = f"Disposable PostgreSQL startup failed ({type(error).__name__})."
        else:
            report["error"] = f"Disposable PostgreSQL harness failed ({type(error).__name__})."
    except Exception as error:
        report["error"] = type(error).__name__
    if not report["cases"]:
        classify(report)
    elif "error" in report:
        report["status"] = "FAILED"
    serialized = json.dumps(report, indent=2, sort_keys=True)
    if args.report_json:
        with args.report_json.open("x", encoding="utf-8") as output:
            output.write(serialized + "\n")
    print(serialized)
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())
