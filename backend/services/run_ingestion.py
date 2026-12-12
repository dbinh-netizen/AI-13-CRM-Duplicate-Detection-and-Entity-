import os
import json
from backend.database import engine, SessionLocal
from backend.models import Base
from backend.services.intake_processor import run_intake_pipeline
from backend.services.storage_adapter import StorageAdapter


def _load_external_manifest(csv_filepath: str):
    """Đọc file manifest độc lập đi kèm CSV (ví dụ foo.csv -> foo.manifest.json) nếu có."""
    base, _ = os.path.splitext(csv_filepath)
    manifest_path = f"{base}.manifest.json"
    if not os.path.exists(manifest_path):
        return None
    with open(manifest_path, "r", encoding="utf-8") as mf:
        return json.load(mf)


def run_full_ingestion():
    Base.metadata.create_all(bind=engine)

    sources = [
        ("data/sample_csv/accounts_source_a.csv", "ACCOUNT"),
        ("data/sample_csv/accounts_source_b.csv", "ACCOUNT"),
        ("data/sample_csv/contacts_source.csv", "CONTACT"),
    ]

    reconciliation_reports = []

    print("=== [W05] BẮT ĐẦU KIỂM SOÁT CSV INTAKE, BATCH MANIFEST & PROVENANCE ===")
    for filepath, dataset_type in sources:
        if not os.path.exists(filepath):
            print(f"[WARN] Không tìm thấy file: {filepath}")
            continue

        with open(filepath, "rb") as f:
            data_bytes = f.read()

        # Chỉ nhận manifest độc lập từ bên ngoài, không tự tạo từ chính file CSV tiếp nhận
        manifest = _load_external_manifest(filepath)

        res = run_intake_pipeline(
            file_bytes=data_bytes,
            filename=os.path.basename(filepath),
            dataset_type=dataset_type,
            batch_id="BATCH_2026_W05",
        )
        with SessionLocal() as session:
            adapter = StorageAdapter(db=session)
            result = adapter.save_pipeline_result(res, manifest=manifest, require_manifest=False)
            report = adapter.reconcile_batch_with_db(result["batch_code"])
            reconciliation_reports.append(report)
            print(
                f"[{report['file_name']}] Status={report['batch_status']} "
                f"Operation={result['status']} | Received={report['received']} | "
                f"Accepted={report['accepted']} | Quarantined={report['quarantined']} | "
                f"Rejected={report['rejected']}"
            )

    print("\n=== BẢNG ĐỐI SOÁT DỮ LIỆU CSV INTAKE <-> DATABASE (SYNTHETIC) ===")
    for r in reconciliation_reports:
        print(
            f"  - Batch: {r['batch_code']} ({r['file_name']}) | Status: {r['batch_status']} | "
            f"Received={r['received']} (Accepted={r['accepted']}, Quarantined={r['quarantined']}, Rejected={r['rejected']}) | "
            f"DB SourceRecords={r['db_source_records_count']} | Balanced={r['counts_balanced']} | ProvenanceOK={r['provenance_intact']}"
        )

        for row in r["row_provenance"]:
            print(
                f"    Row={row['row_number']} | Status={row['row_status']} | "
                f"Key={row['source_key']} | Record={row['source_record_id']} | "
                f"Version={row['source_record_version_id']} | VersionBatch={row['version_batch_id']} | "
                f"Reason={row['quarantine_reason'] or '-'}"
            )

    print("\n[NOTE] Dữ liệu trên là bộ synthetic phục vụ kiểm thử tích hợp luồng CSV Intake - DB - Backend;")
    print("       KHÔNG sử dụng số liệu synthetic này để công bố precision/recall thực tế của mô hình.")


if __name__ == "__main__":
    run_full_ingestion()