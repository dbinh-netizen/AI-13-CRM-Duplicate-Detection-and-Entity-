"""Intake and Row-Level Validation Service for Milestone P2.5.

Sub-milestone: P2.5 - STEP 1: IMPORT & VALIDATE THREE SOURCE FILES
Module: backend.canonical.intake_service

Responsibilities:
1. Ingestion of 3 CSV source files:
   - File A: Account CRM_A
   - File B: Account CRM_B
   - File C: Contact CRM_C
2. Row-level validation:
   - UTF-8 decoding check
   - Mandatory source_key validation
   - In-batch duplicate key detection
   - Data hygiene & malformed field flagging
   - Row categorization: ACCEPTED, QUARANTINED, REJECTED
3. Persistence:
   - ImportBatch with checksum and row counts
   - SourceRecord (immutable payload)
   - SourceRecordVersion (SCD Type 2 snapshot anchor)
   - BatchRowResult for granular auditability
"""

from __future__ import annotations

import csv
import hashlib
import io
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union
from uuid import UUID

from pydantic import BaseModel, Field
from sqlalchemy import select, and_
from sqlalchemy.orm import Session

from backend.canonical.name_utils import first_valid_name
from backend.models.intake import BatchRowResult, ImportBatch, SourceRecord, SourceSystem
from backend.services.intake_processor import (
    CSV_ROW_COLUMN_COUNT_MISMATCH,
    canonical_csv_validation_view,
    csv_overflow_evidence,
    csv_row_payload,
)
from backend.services.source_record_versioning import save_version, payload_checksum

logger = logging.getLogger(__name__)


class RowValidationResult(BaseModel):
    row_number: int
    source_key: Optional[str]
    row_status: str  # ACCEPTED, QUARANTINED, REJECTED
    validation_errors: List[str] = Field(default_factory=list)
    raw_data: Dict[str, Any]
    source_record_id: Optional[str] = None


class BatchIngestionReport(BaseModel):
    batch_id: str
    batch_code: str
    source_code: str
    entity_type: str
    file_name: str
    file_checksum: str
    total_rows_received: int
    total_rows_valid: int
    total_rows_quarantined: int
    total_rows_rejected: int
    row_results: List[RowValidationResult] = Field(default_factory=list)


class IntakeService:
    """Enterprise-grade file intake and row validation engine."""

    def ingest_csv_file(
        self,
        session: Session,
        file_path_or_bytes: Union[str, Path, bytes],
        source_code: str,
        entity_type: str = "ACCOUNT",
        file_name: Optional[str] = None,
        actor_id: Optional[Union[str, UUID]] = None,
        **kwargs: Any,
    ) -> BatchIngestionReport:
        """
        Ingest a CSV source file (File A, B, or C) with rigorous row-level validation.
        """
        try:
            return self._ingest_csv_file(
                session, file_path_or_bytes, source_code,
                kwargs.get("entity_pool", entity_type), file_name, actor_id,
                strict_header=bool(kwargs.get("strict_header", False)),
                require_non_empty_rows=bool(kwargs.get("require_non_empty_rows", False)),
                max_rows=kwargs.get("max_rows"),
            )
        except Exception:
            session.rollback()
            raise

    def _ingest_csv_file(
        self, session, file_path_or_bytes, source_code, entity_type, file_name, actor_id,
        *, strict_header: bool, require_non_empty_rows: bool, max_rows: Optional[int],
    ) -> BatchIngestionReport:
        source_code = str(source_code or "").strip()
        if not source_code:
            raise ValueError("INVALID_SOURCE_CODE: source_code must not be empty.")

        entity_pool = str(entity_type).upper().strip()
        if entity_pool not in ("ACCOUNT", "CONTACT"):
            raise ValueError(f"INVALID_ENTITY_POOL: Invalid entity_type '{entity_type}'. Must be ACCOUNT or CONTACT.")

        # Read content bytes
        if isinstance(file_path_or_bytes, (str, Path)):
            p = Path(file_path_or_bytes)
            if not p.exists() or not p.is_file():
                raise FileNotFoundError("Input CSV file not found or inaccessible.")
            content_bytes = p.read_bytes()
            if not file_name:
                file_name = p.name
        else:
            content_bytes = file_path_or_bytes
            if not file_name:
                file_name = f"upload_{source_code}_{uuid.uuid4().hex[:6]}.csv"
            else:
                file_name = Path(file_name).name

        if not content_bytes or not content_bytes.strip():
            raise ValueError("EMPTY_FILE: Uploaded or target CSV file is empty.")
        if b"\x00" in content_bytes:
            raise ValueError("INVALID_FILE_TYPE: Binary NUL bytes detected; valid UTF-8 CSV required.")

        file_checksum = hashlib.sha256(content_bytes).hexdigest()
        file_size_bytes = len(content_bytes)

        # 1. Resolve or register SourceSystem (enforce entity_pool consistency)
        source_sys = session.execute(
            select(SourceSystem).where(SourceSystem.source_code == source_code)
        ).scalar_one_or_none()

        if source_sys is not None:
            if source_sys.entity_type and source_sys.entity_type.upper() != entity_pool:
                raise ValueError(
                    f"ENTITY_POOL_MISMATCH: SourceSystem '{source_code}' is registered for "
                    f"'{source_sys.entity_type}', not '{entity_pool}'."
                )
        else:
            source_sys = SourceSystem(
                id=uuid.uuid4(),
                source_code=source_code,
                source_name=f"System {source_code}",
                system_type="CRM",
                entity_type=entity_pool,
                is_active=True,
            )
            session.add(source_sys)
            session.flush()

        # Check existing batch with same checksum (Idempotent replay)
        existing_batch = session.execute(
            select(ImportBatch).where(
                and_(
                    ImportBatch.source_system_id == source_sys.id,
                    ImportBatch.file_checksum == file_checksum,
                )
            )
        ).scalar_one_or_none()

        if existing_batch:
            if existing_batch.status != "COMPLETED":
                raise ValueError(
                    f"Batch {existing_batch.batch_code} has not completed ({existing_batch.status})."
                )
            logger.info("Found existing batch %s for file %s. Returning existing.", existing_batch.batch_code, file_name)
            # Fetch existing row results
            row_records = session.execute(
                select(BatchRowResult)
                .where(BatchRowResult.import_batch_id == existing_batch.id)
                .order_by(BatchRowResult.row_number)
            ).scalars().all()

            results = [
                RowValidationResult(
                    row_number=r.row_number,
                    source_key=r.source_key,
                    row_status=r.row_status,
                    validation_errors=(
                        r.validation_errors.get("errors", [])
                        if isinstance(r.validation_errors, dict)
                        else r.validation_errors or []
                    ),
                    raw_data=r.raw_row_data or {},
                    source_record_id=str(r.source_record_id) if r.source_record_id else None,
                )
                for r in row_records
            ]

            return BatchIngestionReport(
                batch_id=str(existing_batch.id),
                batch_code=existing_batch.batch_code,
                source_code=source_code,
                entity_type=entity_pool,
                file_name=existing_batch.file_name,
                file_checksum=existing_batch.file_checksum,
                total_rows_received=existing_batch.total_rows_received,
                total_rows_valid=existing_batch.total_rows_valid,
                total_rows_quarantined=existing_batch.total_rows_quarantined,
                total_rows_rejected=existing_batch.total_rows_rejected,
                row_results=results,
            )

        # 2. Decode UTF-8
        try:
            text_data = content_bytes.decode("utf-8-sig")  # Handles BOM gracefully
        except UnicodeDecodeError:
            raise ValueError(f"INVALID_ENCODING: File '{file_name}' violates UTF-8 encoding requirement.")

        # 3. Parse and validate CSV structure before persisting ImportBatch
        if strict_header and (text_data.count('"') % 2 != 0):
            raise ValueError("MALFORMED_CSV: Unclosed quote character detected in CSV payload.")

        try:
            reader = csv.DictReader(io.StringIO(text_data))
            fieldnames = reader.fieldnames
            if not fieldnames:
                raise ValueError(f"INVALID_CSV_HEADER: File '{file_name}' contains no readable header.")

            normalized_headers = [str(h).strip() for h in fieldnames if h is not None]
            if strict_header:
                if not normalized_headers or any(not h for h in normalized_headers):
                    raise ValueError("INVALID_CSV_HEADER: Empty column name detected in CSV header.")
                if len(set(normalized_headers)) != len(normalized_headers):
                    raise ValueError("INVALID_CSV_HEADER: Duplicate column names detected in CSV header.")
                if not ({"source_key", "id", "code"} & set(normalized_headers)):
                    raise ValueError(
                        "INVALID_CSV_HEADER: CSV header must include 'source_key' (or compatible key column 'id'/'code')."
                    )

            parsed_rows: List[Dict[Any, Any]] = []
            for row in reader:
                if strict_header:
                    if None in row or any(v is None for v in row.values()):
                        raise ValueError(
                            "MALFORMED_CSV: Row column count does not match CSV header."
                        )
                parsed_rows.append(row)
                if max_rows is not None and len(parsed_rows) > max_rows:
                    raise ValueError(
                        f"ROW_LIMIT_EXCEEDED: CSV row count exceeds configured safety limit ({max_rows} rows)."
                    )
        except csv.Error as e:
            raise ValueError(f"MALFORMED_CSV: CSV syntax error: {e}")

        if require_non_empty_rows and len(parsed_rows) == 0:
            raise ValueError("NO_DATA_ROWS: CSV file contains header only with zero data rows.")

        now_dt = datetime.now(timezone.utc)
        batch_id = uuid.uuid4()
        batch_code = f"BATCH-{source_code}-{now_dt.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:6]}"

        batch = ImportBatch(
            id=batch_id,
            batch_code=batch_code,
            source_system_id=source_sys.id,
            batch_type="FULL",
            file_name=file_name,
            file_checksum=file_checksum,
            file_size_bytes=file_size_bytes,
            status="VALIDATING",
            imported_at=now_dt,
            imported_by=UUID(str(actor_id)) if actor_id else None,
            created_at=now_dt,
        )
        session.add(batch)
        session.flush()

        seen_keys_in_batch = set()
        total_received = 0
        total_valid = 0
        total_quarantined = 0
        total_rejected = 0
        row_validation_reports: List[RowValidationResult] = []

        for idx, row in enumerate(parsed_rows, start=1):
            total_received += 1
            row_errors: List[str] = []
            row_status = "VALID"

            overflow = csv_overflow_evidence(row)
            raw_row = overflow["named_fields"] if overflow is not None else csv_row_payload(row)
            row_evidence = overflow if overflow is not None else raw_row
            clean_row = canonical_csv_validation_view(raw_row)
            row_hash = payload_checksum(row_evidence)

            # Identify source_key
            source_key = clean_row.get("source_key") or clean_row.get("id") or clean_row.get("code")

            if overflow is not None:
                row_status = "QUARANTINED"
                row_errors.append(CSV_ROW_COLUMN_COUNT_MISMATCH)
                total_quarantined += 1
            elif not source_key:
                row_status = "REJECTED"
                row_errors.append("Mandatory field 'source_key' is missing or empty.")
                total_rejected += 1
            elif source_key in seen_keys_in_batch:
                row_status = "QUARANTINED"
                row_errors.append(f"Duplicate 'source_key' '{source_key}' detected within same batch.")
                total_quarantined += 1
            else:
                seen_keys_in_batch.add(source_key)

                # Entity-specific validation checks (W07 BUG-01 Backend policy)
                if entity_pool == "ACCOUNT":
                    company_name = first_valid_name(
                        clean_row.get("company_name"),
                        clean_row.get("legal_name"),
                        clean_row.get("primary_name"),
                    )
                    if not company_name:
                        row_status = "QUARANTINED"
                        row_errors.append("NAME_MISSING: Missing essential account field 'company_name' / 'legal_name'.")
                        total_quarantined += 1
                elif entity_pool == "CONTACT":
                    contact_name = first_valid_name(
                        clean_row.get("contact_name"),
                        clean_row.get("full_name"),
                        clean_row.get("name"),
                    )
                    if not contact_name:
                        row_status = "QUARANTINED"
                        row_errors.append("NAME_MISSING: Missing essential contact field 'contact_name' / 'full_name'.")
                        total_quarantined += 1

            source_record_id = None
            row_time = datetime.now(timezone.utc)
            if row_status == "VALID":
                total_valid += 1
                # Check if SourceRecord already exists for this source system + key
                existing_rec = session.execute(
                    select(SourceRecord).where(
                        and_(
                            SourceRecord.source_system_id == source_sys.id,
                            SourceRecord.entity_type == entity_pool,
                            SourceRecord.source_key == source_key,
                        )
                    ).with_for_update()
                ).scalar_one_or_none()

                if existing_rec is None:
                    existing_rec = SourceRecord(
                        source_system_id=source_sys.id,
                        entity_type=entity_pool,
                        source_key=source_key,
                        import_batch_id=batch.id,
                        entity_subtype=clean_row.get("entity_subtype") or clean_row.get("entity_type") or "COMPANY",
                        status="ACTIVE",
                        record_payload=raw_row,
                        created_at=now_dt,
                        updated_at=now_dt,
                    )
                    session.add(existing_rec)
                    session.flush()

                source_record_id = existing_rec.id
                version, _ = save_version(
                    session, existing_rec, batch_id=batch.id, payload=raw_row,
                    checksum=row_hash, row_anchor_hash=row_hash,
                )
                row_time = max(datetime.now(timezone.utc), version.effective_from)

            # Record BatchRowResult
            batch_row = BatchRowResult(
                id=uuid.uuid4(),
                import_batch_id=batch.id,
                row_number=idx,
                source_key=source_key,
                row_status=row_status,
                validation_errors={"errors": row_errors} if row_errors else None,
                quarantine_reason="; ".join(row_errors) if row_errors and row_status != "VALID" else None,
                raw_row_hash=row_hash,
                raw_row_data=row_evidence,
                source_record_id=source_record_id,
                created_at=row_time,
            )
            session.add(batch_row)

            row_validation_reports.append(
                RowValidationResult(
                    row_number=idx,
                    source_key=source_key,
                    row_status=row_status,
                    validation_errors=row_errors,
                    raw_data=row_evidence,
                    source_record_id=str(source_record_id) if source_record_id else None,
                )
            )

        # Update batch summary
        batch.total_rows_received = total_received
        batch.total_rows_valid = total_valid
        batch.total_rows_quarantined = total_quarantined
        batch.total_rows_rejected = total_rejected
        batch.status = "COMPLETED"
        session.commit()

        logger.info(
            "Batch %s completed: %d received, %d valid, %d quarantined, %d rejected",
            batch_code, total_received, total_valid, total_quarantined, total_rejected
        )

        return BatchIngestionReport(
            batch_id=str(batch.id),
            batch_code=batch.batch_code,
            source_code=source_code,
            entity_type=entity_pool,
            file_name=file_name,
            file_checksum=file_checksum,
            total_rows_received=total_received,
            total_rows_valid=total_valid,
            total_rows_quarantined=total_quarantined,
            total_rows_rejected=total_rejected,
            row_results=row_validation_reports,
        )

    # Alias for convenience
    ingest_file = ingest_csv_file
