import logging
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.config import GEMINI_API_KEY, GEMINI_MODEL
from app.services.oracle_parser import analyze_oracle_sql, parse_oracle_ddl
from app.services.stats_importer import merge_oracle_stats_csv
from app.services.storage_sync import store
from app.services.rule_tuner import tune_oracle_query_local
from app.services.tuner import tune_oracle_query

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).resolve().parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    await store.sync_from_github()
    yield


app = FastAPI(title="Oracle Query Tuning System", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s: %s", request.method, request.url.path, exc)
    return JSONResponse(
        status_code=500,
        content={"detail": f"서버 내부 오류 ({type(exc).__name__}): {exc}"},
    )


# --- Pydantic Models ---
class TuneRequest(BaseModel):
    sql: str = Field(..., min_length=5)
    execution_plan: str = ""
    bind_samples: str = ""
    mode: str = "rule"  # "rule" (무제한 로컬 엔진) | "ai" (Gemini 심화 튜닝)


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
    stat_type: str = "AUTO"  # AUTO | TABLE | COLUMN | INDEX


class StatsBundleImportRequest(BaseModel):
    tables_csv: str = ""
    columns_csv: str = ""
    indexes_csv: str = ""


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
        "gemini_api_configured": bool(GEMINI_API_KEY),
        "gemini_model": GEMINI_MODEL,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


# 1. 자동 튜닝
@app.post("/api/tune")
async def api_tune(req: TuneRequest):
    try:
        if req.mode.lower() == "ai":
            return tune_oracle_query(req.sql, req.execution_plan, req.bind_samples)
        return tune_oracle_query_local(req.sql, req.execution_plan, req.bind_samples)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Tune endpoint failed: %s", exc)
        raise HTTPException(
            status_code=500,
            detail=f"튜닝 실행 중 오류 발생 ({type(exc).__name__}): {exc}",
        ) from exc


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
    """단일 CSV/TSV 자동 판별 임포트 (TABLE / COLUMN / INDEX 모두 지원)"""
    data = store.read("stats.json")
    summary = merge_oracle_stats_csv(data, req.csv_text, stat_type=req.stat_type)

    if not summary["tables_touched"]:
        raise HTTPException(
            status_code=400,
            detail="파싱 가능한 Oracle 통계 행이 없습니다. 헤더(TABLE_NAME 등)를 확인하세요.",
        )

    c = summary["counts"]
    commit_msg = (
        f"stats: import T:{c['table']} C:{c['column']} I:{c['index']} "
        f"({len(summary['tables_touched'])} tables)"
    )
    sync_res = await store.write("stats.json", data, commit_msg)
    return {**summary, "sync": sync_res}


@app.post("/api/stats/import-bundle")
async def import_stats_bundle(req: StatsBundleImportRequest):
    """USER_TABLES + USER_TAB_COL_STATISTICS + USER_INDEXES 3종 일괄 병합"""
    data = store.read("stats.json")
    touched: set[str] = set()
    total_counts = {"table": 0, "column": 0, "index": 0}

    for text, kind in (
        (req.tables_csv, "TABLE"),
        (req.columns_csv, "COLUMN"),
        (req.indexes_csv, "INDEX"),
    ):
        if text.strip():
            res = merge_oracle_stats_csv(data, text, stat_type=kind)
            touched.update(res["tables_touched"])
            for k in total_counts:
                total_counts[k] += res["counts"][k]

    if not touched:
        raise HTTPException(status_code=400, detail="반영할 통계 CSV 데이터가 비어 있습니다.")

    commit_msg = (
        f"stats: bundle import T:{total_counts['table']} "
        f"C:{total_counts['column']} I:{total_counts['index']} ({len(touched)} tables)"
    )
    sync_res = await store.write("stats.json", data, commit_msg)
    return {
        "tables_touched": sorted(touched),
        "counts": total_counts,
        "sync": sync_res,
    }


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
