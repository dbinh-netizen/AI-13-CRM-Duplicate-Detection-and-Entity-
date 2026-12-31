"""Tenant-scoped Live CSV Intake API (RFP DAT 01, DAT 02, DAT 03, DAT 04, SEC 01-05).

Supports 3 explicit intake slots per company (Tenant):
- CRM_A (Account Pool)
- CRM_B (Account Pool)
- CRM_C (Contact Pool)

Every upload persists directly to:
- import_batches (immutable batch manifest + SHA-256 idempotency)
- batch_row_results (row-level reconciliation: received == valid + quarantined)
- source_records & source_record_versions (immutable raw evidence, SCD2 versioning)
- source_identifiers (TAX_ID, PHONE, EMAIL)
- audit_events (append-only SHA-256 hash-chained audit trail)
"""
from __future__ import annotations

import csv
from datetime import datetime, timezone
from difflib import SequenceMatcher
import hashlib
import io
import json
import re
from typing import Any, Dict, List, Literal, Optional
import unicodedata
import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from backend.api.auth_routes import _append_audit, _verify_live_user
from backend.config import CANDIDATE_CEILING
from backend.database import get_db
from backend.models.access_control import TenantSourceBinding
from backend.models.intake import (
    BatchRowResult,
    ImportBatch,
    MatchingRun,
    SourceIdentifier,
    SourceRecord,
    SourceRecordVersion,
    SourceSystem,
)
from backend.models.matching import (
    CandidateBlockingPath,
    CandidatePair,
    CandidatePairEvidence,
)
from backend.review.security import UserContext, get_current_user

router = APIRouter(prefix="/api/intake", tags=["Live CSV Intake (DAT 01-04)"])

MAX_ROWS_PER_FILE = 5000


class CsvUploadRequest(BaseModel):
    file_name: str = Field(min_length=1, max_length=255)
    csv_text: str = Field(min_length=1)
    batch_name: Optional[str] = Field(default=None, max_length=150)
    extraction_at: Optional[str] = None


def _pick(row: Dict[str, Any], *keys: str) -> str:
    for k in keys:
        if k in row and row[k] is not None:
            v = str(row[k]).strip()
            if v:
                return v
    return ""


def _resolve_tenant_slot_source(db: Session, tenant_id, tenant_code: str, slot: str) -> SourceSystem:
    expected_code = f"{tenant_code}_{slot}"
    src = db.execute(
        select(SourceSystem)
        .join(TenantSourceBinding, TenantSourceBinding.source_system_id == SourceSystem.id)
        .where(
            TenantSourceBinding.tenant_id == tenant_id,
            SourceSystem.source_code == expected_code,
            SourceSystem.is_active.is_(True),
        )
    ).scalar_one_or_none()
    if src is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail={"code": "SOURCE_SLOT_NOT_FOUND", "message": f"Không tìm thấy nguồn '{expected_code}' thuộc công ty của bạn."},
        )
    return src


@router.get("/batches")
def list_tenant_import_batches(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> List[Dict[str, Any]]:
    _, _, _, tenant, roles, _ = _verify_live_user(db, ctx)
    if "ADMINISTRATOR" in roles:
        raise HTTPException(status_code=403, detail={"code": "ADMINISTRATOR_DATA_ACCESS_FORBIDDEN", "message": "SEC 01: Admin không truy cập màn hình nạp dữ liệu nghiệp vụ."})

    rows = db.execute(
        select(ImportBatch, SourceSystem.source_code, SourceSystem.entity_type)
        .join(SourceSystem, SourceSystem.id == ImportBatch.source_system_id)
        .join(TenantSourceBinding, TenantSourceBinding.source_system_id == SourceSystem.id)
        .where(TenantSourceBinding.tenant_id == tenant.id)
        .order_by(desc(ImportBatch.imported_at))
        .limit(30)
    ).all()

    return [
        {
            "id": str(b.id),
            "batch_code": b.batch_code,
            "batch_name": (b.notes or "").strip() or b.batch_code,
            "source_code": scode,
            "entity_type": etype,
            "file_name": b.file_name,
            "status": b.status,
            "total_rows_received": b.total_rows_received,
            "total_rows_valid": b.total_rows_valid,
            "total_rows_quarantined": b.total_rows_quarantined,
            "imported_at": b.imported_at.isoformat() if b.imported_at else None,
        }
        for b, scode, etype in rows
    ]


@router.post("/upload/{slot}", status_code=status.HTTP_201_CREATED)
def upload_csv_batch(
    slot: Literal["CRM_A", "CRM_B", "CRM_C"],
    payload: CsvUploadRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, _, tenant, roles, _ = _verify_live_user(db, ctx)
    if "DATA_STEWARD" not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "STEWARD_ROLE_REQUIRED", "message": "Chỉ DATA_STEWARD mới được phép nạp file CSV vào hệ thống (SEC 01)."},
        )

    src = _resolve_tenant_slot_source(db, tenant.id, tenant.tenant_code, slot)
    entity_type = src.entity_type  # ACCOUNT for CRM_A/B, CONTACT for CRM_C

    raw_bytes = payload.csv_text.encode("utf-8")
    file_checksum = hashlib.sha256(raw_bytes).hexdigest()

    # DAT 02: Idempotent retry on identical (source_system_id, file_checksum)
    existing_batch = db.execute(
        select(ImportBatch).where(
            ImportBatch.source_system_id == src.id,
            ImportBatch.file_checksum == file_checksum,
        )
    ).scalar_one_or_none()
    if existing_batch is not None:
        return {
            "idempotent_retry": True,
            "batch_id": str(existing_batch.id),
            "batch_code": existing_batch.batch_code,
            "batch_name": (existing_batch.notes or "").strip() or existing_batch.batch_code,
            "source_code": src.source_code,
            "entity_type": entity_type,
            "file_name": existing_batch.file_name,
            "total_rows_received": existing_batch.total_rows_received,
            "total_rows_valid": existing_batch.total_rows_valid,
            "total_rows_quarantined": existing_batch.total_rows_quarantined,
            "created_records": 0,
            "updated_versions": 0,
            "quarantine_samples": [],
            "message": f"File trùng checksum đã được nạp trước đó ({existing_batch.batch_code}) — bỏ qua trùng lặp theo DAT 02.",
        }

    # Parse UTF-8 CSV (strip BOM if present)
    text_clean = payload.csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(text_clean))
    if not reader.fieldnames:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "INVALID_CSV_HEADER", "message": "File CSV không có dòng tiêu đề hợp lệ."},
        )

    rows = list(reader)
    if len(rows) == 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "EMPTY_CSV", "message": "File CSV không có dòng dữ liệu nào."},
        )
    if len(rows) > MAX_ROWS_PER_FILE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail={"code": "MAX_ROWS_EXCEEDED", "message": f"Vượt quá giới hạn {MAX_ROWS_PER_FILE} dòng / file theo RFP."},
        )

    now = datetime.now(timezone.utc)
    extraction_dt = now
    if payload.extraction_at:
        try:
            extraction_dt = datetime.fromisoformat(payload.extraction_at.replace("Z", "+00:00"))
            if extraction_dt.tzinfo is None:
                extraction_dt = extraction_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            extraction_dt = now

    batch_code = f"CSV-{src.source_code}-{now.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
    clean_batch_name = (payload.batch_name or "").strip() or None
    batch = ImportBatch(
        id=uuid.uuid4(),
        batch_code=batch_code,
        source_system_id=src.id,
        batch_type="FULL",
        file_name=payload.file_name.strip()[:255],
        file_checksum=file_checksum,
        file_size_bytes=len(raw_bytes),
        total_rows_received=len(rows),
        total_rows_valid=0,
        total_rows_quarantined=0,
        total_rows_rejected=0,
        status="VALIDATING",
        extraction_at=extraction_dt,
        imported_at=now,
        imported_by=actor.id,
        notes=clean_batch_name,
        created_at=now,
    )
    db.add(batch)
    db.flush()

    seen_keys: set[str] = set()
    valid_count = 0
    quarantined_count = 0
    created_records = 0
    updated_versions = 0
    quarantine_samples: List[Dict[str, Any]] = []

    for idx, raw_row in enumerate(rows, start=1):
        # Normalize keys to lowercase stripped while keeping original raw values untouched (DAT 01)
        clean_row: Dict[str, Any] = {}
        for k, v in raw_row.items():
            if k is None:
                continue
            clean_row[k.strip()] = v.strip() if isinstance(v, str) else v

        lower_map = {k.lower(): v for k, v in clean_row.items()}
        row_json = json.dumps(clean_row, sort_keys=True, ensure_ascii=False)
        row_hash = hashlib.sha256(row_json.encode("utf-8")).hexdigest()

        source_key = _pick(lower_map, "source_key", "record_id", "account_id", "contact_id", "id", "code")
        name_val = _pick(
            lower_map,
            "legal_name",
            "full_name",
            "company_name",
            "account_name",
            "contact_name",
            "name",
        )
        tax_id = _pick(lower_map, "tax_id", "mst", "tax_code")
        phone = _pick(lower_map, "phone", "phone_number", "mobile", "tel")
        email = _pick(lower_map, "email", "email_address")
        address = _pick(lower_map, "address", "raw_address", "street_address")

        q_reason: Optional[str] = None
        if not source_key:
            q_reason = "Thiếu khóa nguồn (source_key / account_id / contact_id)."
        elif source_key in seen_keys:
            q_reason = f"Trùng source_key '{source_key}' trong cùng lô CSV (DAT 02)."
        elif not name_val and not tax_id and not phone and not email:
            q_reason = "Thiếu toàn bộ trường định danh tối thiểu (tên, MST, SĐT, email)."

        if q_reason is not None:
            quarantined_count += 1
            db.add(
                BatchRowResult(
                    id=uuid.uuid4(),
                    import_batch_id=batch.id,
                    row_number=idx,
                    source_key=source_key or None,
                    row_status="QUARANTINED",
                    quarantine_reason=q_reason,
                    raw_row_hash=row_hash,
                    raw_row_data=clean_row,
                    created_at=now,
                )
            )
            if len(quarantine_samples) < 10:
                quarantine_samples.append({"row_number": idx, "source_key": source_key or "—", "reason": q_reason})
            continue

        seen_keys.add(source_key)
        valid_count += 1

        # Build canonicalized raw payload preserving original CSV columns
        payload_dict = dict(clean_row)
        if name_val:
            if entity_type == "CONTACT":
                payload_dict.setdefault("full_name", name_val)
            payload_dict.setdefault("legal_name", name_val)
        if tax_id:
            payload_dict.setdefault("tax_id", tax_id)
        if phone:
            payload_dict.setdefault("phone", phone)
        if email:
            payload_dict.setdefault("email", email)
        if address:
            payload_dict.setdefault("address", address)

        rec = db.execute(
            select(SourceRecord).where(
                SourceRecord.source_system_id == src.id,
                SourceRecord.entity_type == entity_type,
                SourceRecord.source_key == source_key,
            )
        ).scalar_one_or_none()

        if rec is None:
            rec = SourceRecord(
                id=uuid.uuid4(),
                source_system_id=src.id,
                entity_type=entity_type,
                source_key=source_key,
                import_batch_id=batch.id,
                entity_level=_pick(lower_map, "entity_level") or ("COMPANY" if entity_type == "ACCOUNT" else None),
                access_label=_pick(lower_map, "access_label") or "internal_sales",
                eligibility_status="eligible",
                status="ACTIVE",
                record_payload=payload_dict,
                created_at=now,
                updated_at=now,
            )
            db.add(rec)
            db.flush()
            db.add(
                SourceRecordVersion(
                    id=uuid.uuid4(),
                    source_record_id=rec.id,
                    version_number=1,
                    import_batch_id=batch.id,
                    row_anchor_hash=hashlib.sha256(f"{batch_code}:{idx}:{row_hash}".encode("utf-8")).hexdigest(),
                    raw_payload=payload_dict,
                    checksum=row_hash,
                    effective_from=now,
                    is_current=True,
                    created_at=now,
                )
            )
            created_records += 1
        else:
            cur_ver = db.execute(
                select(SourceRecordVersion).where(
                    SourceRecordVersion.source_record_id == rec.id,
                    SourceRecordVersion.is_current.is_(True),
                )
            ).scalar_one_or_none()
            if cur_ver is None or cur_ver.checksum != row_hash:
                next_v = (cur_ver.version_number + 1) if cur_ver else 1
                if cur_ver is not None:
                    cur_ver.is_current = False
                    cur_ver.effective_to = now
                rec.import_batch_id = batch.id
                rec.record_payload = payload_dict
                rec.updated_at = now
                db.add(
                    SourceRecordVersion(
                        id=uuid.uuid4(),
                        source_record_id=rec.id,
                        version_number=next_v,
                        import_batch_id=batch.id,
                        row_anchor_hash=hashlib.sha256(f"{batch_code}:{idx}:{row_hash}".encode("utf-8")).hexdigest(),
                        raw_payload=payload_dict,
                        checksum=row_hash,
                        effective_from=now,
                        is_current=True,
                        created_at=now,
                    )
                )
                updated_versions += 1

        # Store raw identifiers (idempotent per source_record_id, type, value)
        for itype, ival in (("TAX_ID", tax_id), ("PHONE", phone), ("EMAIL", email)):
            if not ival:
                continue
            exists_ident = db.execute(
                select(SourceIdentifier.id).where(
                    SourceIdentifier.source_record_id == rec.id,
                    SourceIdentifier.identifier_type == itype,
                    SourceIdentifier.identifier_value == ival[:100],
                )
            ).scalar_one_or_none()
            if exists_ident is None:
                db.add(
                    SourceIdentifier(
                        id=uuid.uuid4(),
                        source_record_id=rec.id,
                        identifier_type=itype,
                        identifier_value=ival[:100],
                        is_primary=(itype == "TAX_ID"),
                        created_at=now,
                    )
                )

        db.add(
            BatchRowResult(
                id=uuid.uuid4(),
                import_batch_id=batch.id,
                row_number=idx,
                source_key=source_key,
                row_status="VALID",
                raw_row_hash=row_hash,
                raw_row_data=clean_row,
                source_record_id=rec.id,
                created_at=now,
            )
        )

    batch.total_rows_valid = valid_count
    batch.total_rows_quarantined = quarantined_count
    batch.status = "COMPLETED" if valid_count > 0 else "QUARANTINED"

    _append_audit(
        db,
        event_type="CSV_BATCH_IMPORTED",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="ImportBatch",
        target_id=str(batch.id),
        action="CREATE",
        details={
            "batch_code": batch_code,
            "source_code": src.source_code,
            "entity_type": entity_type,
            "file_name": batch.file_name,
            "received": len(rows),
            "valid": valid_count,
            "quarantined": quarantined_count,
            "created_records": created_records,
            "updated_versions": updated_versions,
        },
    )
    db.commit()

    return {
        "idempotent_retry": False,
        "batch_id": str(batch.id),
        "batch_code": batch_code,
        "batch_name": clean_batch_name or batch_code,
        "source_code": src.source_code,
        "entity_type": entity_type,
        "file_name": batch.file_name,
        "total_rows_received": len(rows),
        "total_rows_valid": valid_count,
        "total_rows_quarantined": quarantined_count,
        "created_records": created_records,
        "updated_versions": updated_versions,
        "quarantine_samples": quarantine_samples,
        "message": f"Đã nạp thành công lô {batch_code} vào Database ({valid_count} hợp lệ, {quarantined_count} quarantine).",
    }


# ---------------------------------------------------------------------------
# Explicit Matching Scan Trigger (MAT 01-08, DAT 04, SEC 01-05)
# ---------------------------------------------------------------------------

def _fold_vi(text: str) -> str:
    if not text:
        return ""
    s = text.replace("đ", "d").replace("Đ", "D")
    s = unicodedata.normalize("NFD", s)
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = re.sub(r"[^a-zA-Z0-9\s]", " ", s).lower()
    s = re.sub(r"\b(cong ty|cty|tnhh|co phan|cp|tm|dv|thuong mai|dich vu|mtv)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _norm_phone(phone: str) -> str:
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("84") and len(digits) >= 10:
        digits = "0" + digits[2:]
    return digits


def _norm_tax(tax: str) -> str:
    return re.sub(r"\s+", "", (tax or "").strip())


class RunMatchingScanRequest(BaseModel):
    scan_name: Optional[str] = Field(default=None, max_length=150)


@router.post("/run-matching", status_code=status.HTTP_201_CREATED)
def run_tenant_matching_scan(
    payload: RunMatchingScanRequest,
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    actor, _, _, tenant, roles, _ = _verify_live_user(db, ctx)
    if "DATA_STEWARD" not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={"code": "STEWARD_ROLE_REQUIRED", "message": "Chỉ DATA_STEWARD mới được kích hoạt quét phát hiện trùng lặp."},
        )

    tenant_source_ids = list(
        db.execute(
            select(TenantSourceBinding.source_system_id).where(TenantSourceBinding.tenant_id == tenant.id)
        ).scalars().all()
    )
    if not tenant_source_ids:
        raise HTTPException(status_code=404, detail={"code": "NO_TENANT_SOURCES", "message": "Công ty chưa có nguồn CRM nào."})

    # Load all existing candidate pairs for this tenant's records so we never duplicate an existing pair
    records = db.execute(
        select(SourceRecord).where(
            SourceRecord.source_system_id.in_(tenant_source_ids),
            SourceRecord.status == "ACTIVE",
        )
    ).scalars().all()
    rec_ids = [r.id for r in records]

    existing_pairs = set()
    if rec_ids:
        for l_id, r_id in db.execute(
            select(CandidatePair.left_source_record_id, CandidatePair.right_source_record_id).where(
                CandidatePair.left_source_record_id.in_(rec_ids)
            )
        ).all():
            existing_pairs.add((str(l_id), str(r_id)))

    # Map current version per record
    cur_versions: Dict[Any, SourceRecordVersion] = {}
    if rec_ids:
        for v in db.execute(
            select(SourceRecordVersion).where(
                SourceRecordVersion.source_record_id.in_(rec_ids),
                SourceRecordVersion.is_current.is_(True),
            )
        ).scalars().all():
            cur_versions[v.source_record_id] = v

    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y%m%d-%H%M%S")
    scan_label = (payload.scan_name or "").strip() or f"Đợt quét {ts}"

    acc_records = [r for r in records if r.entity_type == "ACCOUNT"]
    con_records = [r for r in records if r.entity_type == "CONTACT"]

    new_acc = 0
    new_con = 0
    blocked_cnt = 0
    acc_run_code = None
    con_run_code = None

    def _ensure_run(pool: str) -> MatchingRun:
        nonlocal acc_run_code, con_run_code
        code = f"SCAN-{tenant.tenant_code}-{pool[:3]}-{ts}-{uuid.uuid4().hex[:4].upper()}"
        run = MatchingRun(
            id=uuid.uuid4(),
            run_code=code,
            entity_pool=pool,
            status="COMPLETED",
            ceiling_breached=False,
            notes=scan_label,
            created_at=now,
        )
        db.add(run)
        db.flush()
        if pool == "ACCOUNT":
            acc_run_code = code
        else:
            con_run_code = code
        return run

    # 1. ACCOUNT POOL SCAN (DAT 04: strictly ACCOUNT vs ACCOUNT)
    acc_run: Optional[MatchingRun] = None
    for i in range(len(acc_records)):
        for j in range(i + 1, len(acc_records)):
            r1, r2 = acc_records[i], acc_records[j]
            left_r, right_r = (r1, r2) if str(r1.id) < str(r2.id) else (r2, r1)
            pair_key = (str(left_r.id), str(right_r.id))
            if pair_key in existing_pairs:
                continue

            p1 = left_r.record_payload or {}
            p2 = right_r.record_payload or {}
            t1, t2 = _norm_tax(p1.get("tax_id", "")), _norm_tax(p2.get("tax_id", ""))
            n1_raw, n2_raw = str(p1.get("legal_name", "")), str(p2.get("legal_name", ""))
            n1, n2 = _fold_vi(n1_raw), _fold_vi(n2_raw)
            ph1, ph2 = _norm_phone(p1.get("phone", "")), _norm_phone(p2.get("phone", ""))

            tax_exact = bool(t1 and t2 and t1 == t2)
            branch_conflict = bool(t1 and t2 and len(t1) >= 10 and len(t2) >= 10 and t1[:10] == t2[:10] and t1 != t2)
            name_sim = round(SequenceMatcher(None, n1, n2).ratio() * 100.0, 1) if (n1 and n2) else 0.0
            phone_match = bool(ph1 and ph2 and len(ph1) >= 9 and ph1 == ph2)

            if not (tax_exact or branch_conflict or (name_sim >= 80.0 and (phone_match or name_sim >= 90.0))):
                continue

            if new_acc + new_con >= CANDIDATE_CEILING:
                if acc_run:
                    acc_run.ceiling_breached = True
                    acc_run.status = "HELD"
                break

            if acc_run is None:
                acc_run = _ensure_run("ACCOUNT")

            evidences: List[Dict[str, Any]] = []
            score = 0.0
            b_key, b_val = "name_fuzzy", n1[:80] or "name"

            if tax_exact:
                score += 55.0
                b_key, b_val = "tax_id_exact", t1
                evidences.append({
                    "rule_name": "TAX_ID_EXACT_MATCH",
                    "field_name": "tax_id",
                    "left_raw_value": t1,
                    "right_raw_value": t2,
                    "left_normalized_value": t1,
                    "right_normalized_value": t2,
                    "similarity_score": 100.0,
                    "evidence_direction": "POSITIVE",
                    "evidence_weight": 0.55,
                    "method": "EXACT",
                    "sharing": "UNIQUE",
                    "blocks_same_entity": False,
                    "sufficient_alone": False,
                    "explanation": "Trùng khớp chính xác Mã số thuế (giữ nguyên số 0 đầu).",
                })
            elif branch_conflict:
                score += 65.0
                b_key, b_val = "tax_id_root_10", t1[:10]
                evidences.append({
                    "rule_name": "TAX_ID_BRANCH_SUFFIX_CONFLICT",
                    "field_name": "tax_id",
                    "left_raw_value": t1,
                    "right_raw_value": t2,
                    "left_normalized_value": t1,
                    "right_normalized_value": t2,
                    "similarity_score": 70.0,
                    "evidence_direction": "NEGATIVE",
                    "evidence_weight": -0.60,
                    "method": "BRANCH_CONFLICT",
                    "sharing": "SHARED_ROOT",
                    "blocks_same_entity": True,
                    "sufficient_alone": False,
                    "explanation": "MAT 05: Trùng 10 số gốc MST nhưng khác hậu tố chi nhánh (-001/-002). Chặn gộp SAME_ENTITY.",
                })

            if name_sim >= 65.0:
                score += round(name_sim * 0.30, 1)
                evidences.append({
                    "rule_name": "LEGAL_NAME_DIACRITIC_FUZZY",
                    "field_name": "legal_name",
                    "left_raw_value": n1_raw,
                    "right_raw_value": n2_raw,
                    "left_normalized_value": n1,
                    "right_normalized_value": n2,
                    "similarity_score": name_sim,
                    "evidence_direction": "POSITIVE",
                    "evidence_weight": 0.30,
                    "method": "FUZZY_VI_FOLDED",
                    "sharing": "UNIQUE",
                    "blocks_same_entity": False,
                    "sufficient_alone": False,
                    "explanation": f"Tên pháp lý tương đồng {name_sim}% sau chuẩn hóa dấu tiếng Việt & viết tắt.",
                })

            if phone_match:
                score += 15.0
                if b_key == "name_fuzzy":
                    b_key, b_val = "phone_exact", ph1
                evidences.append({
                    "rule_name": "PHONE_EXACT_MATCH",
                    "field_name": "phone",
                    "left_raw_value": str(p1.get("phone", "")),
                    "right_raw_value": str(p2.get("phone", "")),
                    "left_normalized_value": ph1,
                    "right_normalized_value": ph2,
                    "similarity_score": 100.0,
                    "evidence_direction": "POSITIVE",
                    "evidence_weight": 0.15,
                    "method": "EXACT",
                    "sharing": "UNIQUE",
                    "blocks_same_entity": False,
                    "sufficient_alone": False,
                    "explanation": "Trùng số điện thoại sau khi chuẩn hóa +84 -> 0.",
                })

            score = min(99.5, max(65.0, round(score, 1)))
            tier = "HIGH_CONFIDENCE" if (score >= 85.0 and not branch_conflict) else "SUSPECTED"
            category = "RELATED_BUT_DISTINCT" if branch_conflict else "SAME_ENTITY"
            if branch_conflict:
                blocked_cnt += 1

            pair = CandidatePair(
                id=uuid.uuid4(),
                matching_run_id=acc_run.id,
                left_source_record_id=left_r.id,
                right_source_record_id=right_r.id,
                left_source_record_version_id=cur_versions[left_r.id].id if left_r.id in cur_versions else None,
                right_source_record_version_id=cur_versions[right_r.id].id if right_r.id in cur_versions else None,
                entity_type="ACCOUNT",
                total_score=score,
                decision_tier=tier,
                proposed_category=category,
                version=1,
                same_entity_blocked=branch_conflict,
                weak_evidence_only=False,
            )
            db.add(pair)
            db.flush()
            db.add(CandidateBlockingPath(id=uuid.uuid4(), candidate_pair_id=pair.id, blocking_key_name=b_key, blocking_value=b_val))
            for ev in evidences:
                db.add(CandidatePairEvidence(id=uuid.uuid4(), candidate_pair_id=pair.id, **ev))
            existing_pairs.add(pair_key)
            new_acc += 1

    # 2. CONTACT POOL SCAN (DAT 04: strictly CONTACT vs CONTACT)
    con_run: Optional[MatchingRun] = None
    for i in range(len(con_records)):
        for j in range(i + 1, len(con_records)):
            r1, r2 = con_records[i], con_records[j]
            left_r, right_r = (r1, r2) if str(r1.id) < str(r2.id) else (r2, r1)
            pair_key = (str(left_r.id), str(right_r.id))
            if pair_key in existing_pairs:
                continue

            p1 = left_r.record_payload or {}
            p2 = right_r.record_payload or {}
            n1_raw = str(p1.get("full_name") or p1.get("legal_name") or "")
            n2_raw = str(p2.get("full_name") or p2.get("legal_name") or "")
            n1, n2 = _fold_vi(n1_raw), _fold_vi(n2_raw)
            ph1, ph2 = _norm_phone(p1.get("phone", "")), _norm_phone(p2.get("phone", ""))
            em1, em2 = str(p1.get("email", "")).strip().lower(), str(p2.get("email", "")).strip().lower()

            phone_match = bool(ph1 and ph2 and len(ph1) >= 9 and ph1 == ph2)
            email_match = bool(em1 and em2 and em1 == em2)
            name_sim = round(SequenceMatcher(None, n1, n2).ratio() * 100.0, 1) if (n1 and n2) else 0.0

            if not (phone_match or email_match or name_sim >= 88.0):
                continue

            if con_run is None:
                con_run = _ensure_run("CONTACT")

            evidences = []
            score = 0.0
            b_key, b_val = "contact_name", n1[:80] or "contact"
            if phone_match:
                score += 50.0
                b_key, b_val = "contact_phone_exact", ph1
                evidences.append({
                    "rule_name": "CONTACT_PHONE_EXACT",
                    "field_name": "phone",
                    "left_raw_value": str(p1.get("phone", "")),
                    "right_raw_value": str(p2.get("phone", "")),
                    "left_normalized_value": ph1,
                    "right_normalized_value": ph2,
                    "similarity_score": 100.0,
                    "evidence_direction": "POSITIVE",
                    "evidence_weight": 0.50,
                    "method": "EXACT",
                    "sharing": "UNIQUE",
                    "blocks_same_entity": False,
                    "sufficient_alone": False,
                    "explanation": "Trùng số điện thoại cá nhân của người liên hệ.",
                })
            if name_sim >= 70.0:
                score += round(name_sim * 0.42, 1)
                evidences.append({
                    "rule_name": "CONTACT_NAME_DIACRITICS",
                    "field_name": "full_name",
                    "left_raw_value": n1_raw,
                    "right_raw_value": n2_raw,
                    "left_normalized_value": n1,
                    "right_normalized_value": n2,
                    "similarity_score": name_sim,
                    "evidence_direction": "POSITIVE",
                    "evidence_weight": 0.40,
                    "method": "FUZZY_VI_FOLDED",
                    "sharing": "UNIQUE",
                    "blocks_same_entity": False,
                    "sufficient_alone": False,
                    "explanation": f"Họ tên người liên hệ tương đồng {name_sim}% (so sánh có dấu & không dấu).",
                })
            if email_match:
                score += 35.0
                evidences.append({
                    "rule_name": "CONTACT_EMAIL_EXACT",
                    "field_name": "email",
                    "left_raw_value": em1,
                    "right_raw_value": em2,
                    "left_normalized_value": em1,
                    "right_normalized_value": em2,
                    "similarity_score": 100.0,
                    "evidence_direction": "POSITIVE",
                    "evidence_weight": 0.35,
                    "method": "EXACT",
                    "sharing": "UNIQUE",
                    "blocks_same_entity": False,
                    "sufficient_alone": False,
                    "explanation": "Trùng khớp chính xác địa chỉ email cá nhân.",
                })

            score = min(99.5, max(65.0, round(score, 1)))
            pair = CandidatePair(
                id=uuid.uuid4(),
                matching_run_id=con_run.id,
                left_source_record_id=left_r.id,
                right_source_record_id=right_r.id,
                left_source_record_version_id=cur_versions[left_r.id].id if left_r.id in cur_versions else None,
                right_source_record_version_id=cur_versions[right_r.id].id if right_r.id in cur_versions else None,
                entity_type="CONTACT",
                total_score=score,
                decision_tier="HIGH_CONFIDENCE" if score >= 85.0 else "SUSPECTED",
                proposed_category="SAME_ENTITY",
                version=1,
                same_entity_blocked=False,
                weak_evidence_only=False,
            )
            db.add(pair)
            db.flush()
            db.add(CandidateBlockingPath(id=uuid.uuid4(), candidate_pair_id=pair.id, blocking_key_name=b_key, blocking_value=b_val))
            for ev in evidences:
                db.add(CandidatePairEvidence(id=uuid.uuid4(), candidate_pair_id=pair.id, **ev))
            existing_pairs.add(pair_key)
            new_con += 1

    total_new = new_acc + new_con
    _append_audit(
        db,
        event_type="MATCHING_SCAN_EXECUTED",
        actor_id=actor.id,
        actor_username=actor.username,
        target_type="MatchingRun",
        target_id=acc_run_code or con_run_code or tenant.tenant_code,
        action="CREATE",
        details={
            "tenant_code": tenant.tenant_code,
            "scan_name": scan_label,
            "records_scanned": len(records),
            "new_account_pairs": new_acc,
            "new_contact_pairs": new_con,
            "blocked_conflict_pairs": blocked_cnt,
        },
    )
    db.commit()

    return {
        "scan_name": scan_label,
        "account_run_code": acc_run_code,
        "contact_run_code": con_run_code,
        "records_scanned": len(records),
        "new_pairs_created": total_new,
        "new_account_pairs": new_acc,
        "new_contact_pairs": new_con,
        "blocked_conflict_pairs": blocked_cnt,
        "message": (
            f"Đã quét {len(records)} bản ghi — phát hiện {total_new} cặp nghi trùng mới "
            f"({new_acc} Account, {new_con} Contact, {blocked_cnt} cặp chặn xung đột)."
            if total_new > 0
            else f"Đã quét {len(records)} bản ghi — không phát hiện cặp nghi trùng mới nào."
        ),
    }


@router.get("/runs")
def list_tenant_matching_runs(
    ctx: UserContext = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Dict[str, Any]:
    """List matching scan runs belonging to the logged-in user's company (tenant)."""
    actor, _, _, tenant, roles, _ = _verify_live_user(db, ctx)
    if "ADMINISTRATOR" in roles and "DATA_STEWARD" not in roles and "APPROVER" not in roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin không xem dữ liệu cặp nghi trùng của doanh nghiệp.",
        )

    src_ids = [
        row[0]
        for row in db.execute(
            select(TenantSourceBinding.source_system_id).where(
                TenantSourceBinding.tenant_id == tenant.id
            )
        ).all()
    ]
    if not src_ids:
        return {"tenant_code": tenant.tenant_code, "runs": []}

    # Find matching runs that produced candidate pairs for this tenant's source records
    rows = db.execute(
        select(
            MatchingRun,
            func.count(CandidatePair.id).label("pair_count"),
        )
        .join(CandidatePair, CandidatePair.matching_run_id == MatchingRun.id)
        .join(SourceRecord, SourceRecord.id == CandidatePair.left_source_record_id)
        .where(SourceRecord.source_system_id.in_(src_ids))
        .group_by(MatchingRun.id)
        .order_by(desc(MatchingRun.created_at))
    ).all()

    return {
        "tenant_code": tenant.tenant_code,
        "runs": [
            {
                "id": str(run.id),
                "run_code": run.run_code,
                "scan_name": (run.notes or "").strip() or run.run_code,
                "entity_pool": run.entity_pool,
                "status": run.status,
                "pair_count": int(pair_count or 0),
                "created_at": run.created_at.isoformat() if run.created_at else None,
            }
            for run, pair_count in rows
        ],
    }
