import csv
import io
import re
from datetime import datetime, timezone
from typing import Any

NULL_TOKENS = {"", "NULL", "(NULL)", "NONE", "N/A", "-"}


def _to_int(val: Any) -> int | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", "")
    if s.upper() in NULL_TOKENS:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _to_float(val: Any) -> float | None:
    if val is None:
        return None
    s = str(val).strip().replace(",", "")
    if s.upper() in NULL_TOKENS:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _detect_delimiter(text: str) -> str:
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    if "\t" in first_line and first_line.count("\t") >= first_line.count(","):
        return "\t"
    return ","


def _detect_stat_type(norm_row: dict[str, str], explicit_type: str = "") -> str:
    st = (explicit_type or norm_row.get("STAT_TYPE") or "").strip().upper()
    if st in {"TABLE", "COLUMN", "INDEX"}:
        return st

    keys = set(norm_row.keys())
    if "COLUMN_NAME" in keys and (
        {"NUM_DISTINCT", "NUM_NULLS", "HISTOGRAM", "DENSITY"} & keys
    ):
        return "COLUMN"
    if "INDEX_NAME" in keys and (
        {"CLUSTERING_FACTOR", "LEAF_BLOCKS", "BLEVEL", "DISTINCT_KEYS"} & keys
    ):
        return "INDEX"
    if "TABLE_NAME" in keys and ({"NUM_ROWS", "BLOCKS", "AVG_ROW_LEN"} & keys):
        return "TABLE"
    return "UNKNOWN"


def _ensure_table(tables: dict[str, Any], table_name: str) -> dict[str, Any]:
    return tables.setdefault(
        table_name,
        {
            "table_name": table_name,
            "num_rows": 0,
            "blocks": 0,
            "avg_row_len": 0,
            "partitioned": "NO",
            "last_analyzed": "",
            "columns": [],
            "indexes": [],
        },
    )


def _upsert_by_key(items: list[dict[str, Any]], key_field: str, new_item: dict[str, Any]) -> None:
    target_key = new_item[key_field]
    for idx, existing in enumerate(items):
        if existing.get(key_field) == target_key:
            items[idx] = {**existing, **new_item}
            return
    items.append(new_item)


def _recalculate_cbo_metrics(table_entry: dict[str, Any]) -> None:
    """테이블 로우/블록 수를 기준으로 컬럼 선택도 및 인덱스 클러스터링 품질 재계산"""
    num_rows = table_entry.get("num_rows") or 0
    blocks = table_entry.get("blocks") or 0

    for col in table_entry.get("columns", []):
        ndv = col.get("num_distinct")
        num_nulls = col.get("num_nulls")
        hist = (col.get("histogram") or "NONE").upper()

        col["has_histogram"] = hist not in {"", "NONE"}
        col["null_ratio"] = (
            round(num_nulls / num_rows, 4) if (num_rows > 0 and num_nulls is not None) else None
        )
        col["cardinality_ratio"] = (
            round(ndv / num_rows, 6) if (num_rows > 0 and ndv is not None) else None
        )

    for idx in table_entry.get("indexes", []):
        cf = idx.get("clustering_factor")
        idx_rows = idx.get("num_rows") or num_rows

        cf_vs_blocks = round(cf / blocks, 2) if (blocks > 0 and cf is not None) else None
        cf_vs_rows = round(cf / idx_rows, 4) if (idx_rows > 0 and cf is not None) else None

        if cf is None or blocks <= 0 or idx_rows <= 0:
            grade = "UNKNOWN"
        elif cf <= blocks * 2 or (cf_vs_rows is not None and cf_vs_rows < 0.15):
            grade = "GOOD"
        elif cf_vs_rows is not None and cf_vs_rows >= 0.70:
            grade = "POOR"
        else:
            grade = "MODERATE"

        idx["cf_vs_blocks"] = cf_vs_blocks
        idx["cf_vs_rows"] = cf_vs_rows
        idx["cf_grade"] = grade

    table_entry["columns"].sort(key=lambda c: c.get("column_name", ""))
    table_entry["indexes"].sort(key=lambda i: i.get("index_name", ""))


def merge_oracle_stats_csv(
    stats_data: dict[str, Any],
    csv_text: str,
    stat_type: str = "AUTO",
) -> dict[str, Any]:
    """CSV/TSV 텍스트를 파싱해 stats.json 구조(stats_data)에 병합"""
    cleaned = csv_text.strip()
    if not cleaned:
        return {"tables_touched": [], "counts": {"table": 0, "column": 0, "index": 0}}

    delimiter = _detect_delimiter(cleaned)
    reader = csv.DictReader(io.StringIO(cleaned), delimiter=delimiter)
    tables = stats_data.setdefault("tables", {})
    now = datetime.now(timezone.utc).isoformat()

    explicit = "" if stat_type.upper() == "AUTO" else stat_type.upper()
    counts = {"table": 0, "column": 0, "index": 0}
    touched: set[str] = set()

    for raw_row in reader:
        norm = {
            k.strip().upper(): (v.strip() if isinstance(v, str) else "")
            for k, v in raw_row.items()
            if k
        }
        tname = norm.get("TABLE_NAME", "").upper()
        if not tname:
            continue

        row_type = _detect_stat_type(norm, explicit)
        if row_type == "UNKNOWN":
            continue

        entry = _ensure_table(tables, tname)
        touched.add(tname)

        if row_type == "TABLE":
            num_rows = _to_int(norm.get("NUM_ROWS"))
            blocks = _to_int(norm.get("BLOCKS"))
            avg_row_len = _to_int(norm.get("AVG_ROW_LEN"))
            if num_rows is not None:
                entry["num_rows"] = num_rows
            if blocks is not None:
                entry["blocks"] = blocks
            if avg_row_len is not None:
                entry["avg_row_len"] = avg_row_len
            if norm.get("PARTITIONED"):
                entry["partitioned"] = norm["PARTITIONED"].upper()
            if norm.get("LAST_ANALYZED"):
                entry["last_analyzed"] = norm["LAST_ANALYZED"]
            entry["updated_at"] = now
            counts["table"] += 1

        elif row_type == "COLUMN":
            cname = norm.get("COLUMN_NAME", "").upper()
            if not cname:
                continue
            col_item = {
                "column_name": cname,
                "num_distinct": _to_int(norm.get("NUM_DISTINCT")),
                "num_nulls": _to_int(norm.get("NUM_NULLS")),
                "density": _to_float(norm.get("DENSITY")),
                "num_buckets": _to_int(norm.get("NUM_BUCKETS")) or 0,
                "histogram": (norm.get("HISTOGRAM") or "NONE").upper(),
                "avg_col_len": _to_int(norm.get("AVG_COL_LEN")),
                "last_analyzed": norm.get("LAST_ANALYZED", ""),
            }
            _upsert_by_key(entry["columns"], "column_name", col_item)
            entry["updated_at"] = now
            counts["column"] += 1

        elif row_type == "INDEX":
            iname = norm.get("INDEX_NAME", "").upper()
            if not iname:
                continue
            raw_cols = norm.get("INDEX_COLUMNS", "")
            cols = [c.strip().upper() for c in re.split(r"[|,+]", raw_cols) if c.strip()]
            idx_item = {
                "index_name": iname,
                "index_type": (norm.get("INDEX_TYPE") or "NORMAL").upper(),
                "uniqueness": (norm.get("UNIQUENESS") or "NONUNIQUE").upper(),
                "columns": cols,
                "blevel": _to_int(norm.get("BLEVEL")),
                "leaf_blocks": _to_int(norm.get("LEAF_BLOCKS")),
                "distinct_keys": _to_int(norm.get("DISTINCT_KEYS")),
                "clustering_factor": _to_int(norm.get("CLUSTERING_FACTOR")),
                "num_rows": _to_int(norm.get("NUM_ROWS")),
                "last_analyzed": norm.get("LAST_ANALYZED", ""),
            }
            _upsert_by_key(entry["indexes"], "index_name", idx_item)
            entry["updated_at"] = now
            counts["index"] += 1

    for tname in touched:
        _recalculate_cbo_metrics(tables[tname])

    return {"tables_touched": sorted(touched), "counts": counts}
