import csv
import io
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.services.oracle_parser import analyze_oracle_sql, parse_oracle_ddl
from app.services.storage_sync import store
from app.services.tuner import tune_oracle_query

STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    await store.sync_from_github()
    yield


app = FastAPI(title="Oracle Query Tuning System", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


# --- Pydantic Models ---
class TuneRequest(BaseModel):
    sql: str = Field(..., min_length=5)
    execution_plan: str = ""
    bind_samples: str = ""


class DDLUploadRequest(BaseModel):
    ddl: str = Field(..., min_length=10)


class StatsUpsertRequest(BaseModel):
    table_name: str
    num_rows: int = 0
    blocks: int = 0
    avg_row_len: int = 0
    last_analyzed: str = ""
    columns: list[dict[str, Any]] = Field(default_factory=list)
    indexes: list[dict[str, Any]] = Field(default_factory=list)


class StatsCsvImportRequest(BaseModel):
    csv_text: str


class FeedbackRequest(BaseModel):
    original_sql: str
    ai_tuned_sql: str
    corrected_sql: str
    correction_reason: str
    tags: list[str] = Field(default_factory=list)
    before_ms: float | None = None
    after_ms: float | None = None
    before_buffer_gets: int | None = None
    after_buffer_gets: int | None = None
    verified_golden: bool = False
    add_as_rule: str = ""


# --- Routes ---
@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/health")
async def health():
    return {
        "status": "ok",
        "github_sync_enabled": store.enabled,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# 1. 자동 튜닝
@app.post("/api/tune")
async def api_tune(req: TuneRequest):
    return tune_oracle_query(req.sql, req.execution_plan, req.bind_samples)


# 2. 테이블 스키마 관리
@app.get("/api/schemas")
async def list_schemas():
    return store.read("schemas.json")


@app.post("/api/schemas/ddl")
async def upload_ddl(req: DDLUploadRequest):
    parsed = parse_oracle_ddl(req.ddl)
    if not parsed:
        raise HTTPException(status_code=400, detail="파싱 가능한 CREATE TABLE/INDEX 문이 없습니다.")

    data = store.read("schemas.json")
    tables = data.setdefault("tables", {})
    now = datetime.now(timezone.utc).isoformat()

    for tname, info in parsed.items():
        existing = tables.get(tname, {})
        merged_cols = info["columns"] or existing.get("columns", [])
        merged_idxs = existing.get("indexes", [])
        existing_idx_names = {i["index_name"] for i in merged_idxs}
        for idx in info["indexes"]:
            if idx["index_name"] not in existing_idx_names:
                merged_idxs.append(idx)

        tables[tname] = {
            "table_name": tname,
            "columns": merged_cols,
            "indexes": merged_idxs,
            "updated_at": now,
        }

    sync_res = await store.write(
        "schemas.json",
        data,
        f"schema: upsert {', '.join(parsed.keys())}",
    )
    return {"upserted": list(parsed.keys()), "sync": sync_res}


# 3. 테이블 통계정보 관리
@app.get("/api/stats")
async def list_stats():
    return store.read("stats.json")


@app.post("/api/stats")
async def upsert_stats(req: StatsUpsertRequest):
    data = store.read("stats.json")
    tname = req.table_name.upper().strip()
    data.setdefault("tables", {})[tname] = {
        **req.model_dump(),
        "table_name": tname,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    sync_res = await store.write("stats.json", data, f"stats: update {tname}")
    return {"table": tname, "sync": sync_res}


@app.post("/api/stats/csv")
async def import_stats_csv(req: StatsCsvImportRequest):
    """USER_TABLES 추출 CSV 일괄 반영 (헤더: TABLE_NAME,NUM_ROWS,BLOCKS,AVG_ROW_LEN,LAST_ANALYZED)"""
    reader = csv.DictReader(io.StringIO(req.csv_text.strip()))
    data = store.read("stats.json")
    tables = data.setdefault("tables", {})
    updated = []

    for row in reader:
        norm = {k.strip().upper(): (v.strip() if v else "") for k, v in row.items() if k}
        tname = norm.get("TABLE_NAME", "").upper()
        if not tname:
            continue
        existing = tables.get(tname, {"columns": [], "indexes": []})
        existing.update({
            "table_name": tname,
            "num_rows": int(norm.get("NUM_ROWS") or 0),
            "blocks": int(norm.get("BLOCKS") or 0),
            "avg_row_len": int(norm.get("AVG_ROW_LEN") or 0),
            "last_analyzed": norm.get("LAST_ANALYZED", ""),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        })
        tables[tname] = existing
        updated.append(tname)

    if not updated:
        raise HTTPException(status_code=400, detail="유효한 TABLE_NAME 행이 없습니다.")

    sync_res = await store.write("stats.json", data, f"stats: csv import ({len(updated)} tables)")
    return {"imported_tables": updated, "sync": sync_res}


# 4. 자동튜닝 결과 보정 및 학습
@app.get("/api/feedback")
async def list_feedback():
    return store.read("feedback_cases.json")


@app.post("/api/feedback")
async def save_feedback(req: FeedbackRequest):
    analysis = analyze_oracle_sql(req.original_sql)
    data = store.read("feedback_cases.json")
    case_id = f"CASE-{uuid.uuid4().hex[:8].upper()}"

    auto_tags = [p.split(":")[0] for p in analysis["anti_patterns"]]
    merged_tags = sorted(set(req.tags + auto_tags))

    case = {
        "id": case_id,
        "tables": analysis["tables"],
        "tags": merged_tags,
        "original_sql": req.original_sql,
        "ai_tuned_sql": req.ai_tuned_sql,
        "corrected_sql": req.corrected_sql,
        "correction_reason": req.correction_reason,
        "metrics": {
            "before_ms": req.before_ms,
            "after_ms": req.after_ms,
            "before_buffer_gets": req.before_buffer_gets,
            "after_buffer_gets": req.after_buffer_gets,
        },
        "verified_golden": req.verified_golden,
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    data.setdefault("cases", []).insert(0, case)

    if req.add_as_rule.strip():
        data.setdefault("rules", []).append({
            "id": f"RULE-{uuid.uuid4().hex[:6].upper()}",
            "rule": req.add_as_rule.strip(),
            "created_at": case["created_at"],
        })

    sync_res = await store.write("feedback_cases.json", data, f"feedback: add {case_id}")
    return {"case": case, "sync": sync_res}
