"""Persist source versions without changing the original intake payload."""

import hashlib
import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.models.intake import SourceRecord, SourceRecordVersion


def payload_checksum(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def save_version(
    session: Session,
    record: SourceRecord,
    *,
    batch_id,
    payload: dict,
    checksum: str,
    row_anchor_hash: str,
) -> tuple[SourceRecordVersion, bool]:
    """Reuse the current checksum or append one version in the caller's transaction.

    The caller locks an existing SourceRecord row before resolving its version.
    An ambiguous current version fails the transaction rather than rewriting history.
    """
    versions = select(SourceRecordVersion).where(
        SourceRecordVersion.source_record_id == record.id
    )
    current = session.execute(
        versions.where(SourceRecordVersion.is_current.is_(True))
    ).scalar_one_or_none()
    if current is not None and current.checksum == checksum:
        return current, False

    highest_number, latest_start = session.execute(
        select(
            func.max(SourceRecordVersion.version_number),
            func.max(SourceRecordVersion.effective_from),
        ).where(SourceRecordVersion.source_record_id == record.id)
    ).one()
    effective_from = datetime.now(timezone.utc)
    if latest_start is not None and effective_from <= latest_start:
        effective_from = latest_start + timedelta(microseconds=1)
    if current is not None:
        current.is_current = False
        current.effective_to = effective_from

    version = SourceRecordVersion(
        source_record_id=record.id,
        version_number=(highest_number or 0) + 1,
        import_batch_id=batch_id,
        row_anchor_hash=row_anchor_hash,
        raw_payload=payload,
        checksum=checksum,
        effective_from=effective_from,
        is_current=True,
    )
    session.add(version)
    record.updated_at = effective_from
    return version, True
