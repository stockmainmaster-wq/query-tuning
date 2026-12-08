import re
from typing import Any
import sqlglot
from sqlglot import exp


def _strip_oracle_storage_clauses(ddl: str) -> str:
    cleaned = re.sub(r"STORAGE\s*\([^)]*\)", "", ddl, flags=re.IGNORECASE | re.DOTALL)
    cleaned = re.sub(
        r"\b(TABLESPACE|PCTFREE|PCTUSED|INITRANS|MAXTRANS|LOGGING|NOLOGGING|NOCOMPRESS|COMPRESS)\b(\s+\w+)?",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned


def parse_oracle_ddl(ddl_script: str) -> dict[str, Any]:
    """CREATE TABLE / CREATE INDEX DDL을 파싱해 스키마 딕셔너리로 변환"""
    cleaned = _strip_oracle_storage_clauses(ddl_script)
    statements = sqlglot.parse(cleaned, read="oracle")
    tables: dict[str, Any] = {}
    indexes: list[dict[str, Any]] = []

    for stmt in statements:
        if not isinstance(stmt, exp.Create):
            continue

        kind = (stmt.args.get("kind") or "").upper()
        if kind == "TABLE" and isinstance(stmt.this, exp.Schema):
            table_name = stmt.this.this.name.upper()
            columns = []
            pk_cols = []
            for expr in stmt.this.expressions:
                if isinstance(expr, exp.ColumnDef):
                    col_name = expr.this.name.upper()
                    col_type = expr.args.get("kind").sql(dialect="oracle") if expr.args.get("kind") else "UNKNOWN"
                    constraints = [c.sql(dialect="oracle").upper() for c in (expr.args.get("constraints") or [])]
                    is_pk = any("PRIMARY KEY" in c for c in constraints)
                    nullable = not any("NOT NULL" in c for c in constraints) and not is_pk
                    if is_pk:
                        pk_cols.append(col_name)
                    columns.append({
                        "name": col_name,
                        "type": col_type,
                        "nullable": nullable,
                        "pk": is_pk,
                    })
                elif isinstance(expr, exp.PrimaryKey):
                    pk_cols.extend(col.name.upper() for col in expr.find_all(exp.Identifier))

            for col in columns:
                if col["name"] in pk_cols:
                    col["pk"] = True
                    col["nullable"] = False

            tables[table_name] = {
                "table_name": table_name,
                "columns": columns,
                "indexes": [],
            }

        elif "INDEX" in kind and isinstance(stmt.this, exp.Index):
            idx_name = stmt.this.name.upper()
            table_node = stmt.this.args.get("table")
            params = stmt.this.args.get("params")
            table_name = table_node.name.upper() if table_node else ""
            cols = [c.name.upper() for c in params.find_all(exp.Identifier)] if params else []
            indexes.append({
                "index_name": idx_name,
                "table_name": table_name,
                "unique": "UNIQUE" in kind,
                "columns": cols,
            })

    for idx in indexes:
        tname = idx["table_name"]
        if tname in tables:
            tables[tname]["indexes"].append(idx)
        elif tname:
            tables[tname] = {"table_name": tname, "columns": [], "indexes": [idx]}

    return tables


def analyze_oracle_sql(sql: str) -> dict[str, Any]:
    """Oracle SQL의 참조 테이블 및 정적 안티패턴 추출"""
    result: dict[str, Any] = {
        "tables": [],
        "anti_patterns": [],
        "has_subquery": False,
        "join_count": 0,
    }
    try:
        parsed = sqlglot.parse_one(sql, read="oracle")
    except Exception as exc:
        result["anti_patterns"].append(f"SQL_PARSE_WARNING: {exc}")
        return result

    tables = sorted({t.name.upper() for t in parsed.find_all(exp.Table) if t.name})
    result["tables"] = tables
    result["join_count"] = len(list(parsed.find_all(exp.Join)))
    result["has_subquery"] = any(True for _ in parsed.find_all(exp.Subquery))

    # 1. SELECT * 탐지
    for select in parsed.find_all(exp.Select):
        if any(isinstance(e, exp.Star) for e in select.expressions):
            result["anti_patterns"].append("SELECT_STAR: 불필요한 컬럼 조회로 테이블 랜덤 액세스·정렬 메모리 증가")
            break

    # 2. WHERE 절 인덱스 컬럼 좌변 가공 (TO_CHAR, SUBSTR, NVL, TRUNC 등)
    for where in parsed.find_all(exp.Where):
        for cmp_node in where.find_all(exp.EQ, exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between):
            left = cmp_node.this
            if left is not None and isinstance(left, (exp.Func, exp.Anonymous)) and list(left.find_all(exp.Column)):
                result["anti_patterns"].append(
                    f"INDEX_COLUMN_TRANSFORM: WHERE 좌변 가공 탐지 ({left.sql(dialect='oracle')}) - 인덱스 미사용 유발"
                )
        for like in where.find_all(exp.Like):
            if like.expression is not None:
                pattern = like.expression.sql(dialect="oracle")
                if pattern.startswith("'%"):
                    result["anti_patterns"].append(
                        f"LEADING_WILDCARD_LIKE: 선행 와일드카드 검색 ({like.sql(dialect='oracle')}) - Full Scan 유발"
                    )
        if any(True for _ in where.find_all(exp.Or)):
            result["anti_patterns"].append("OR_PREDICATE: WHERE 절 OR 조건 - CONCATENATION 또는 UNION ALL 분리 검토 필요")

    if re.search(r"\bNOT\s+IN\b", sql, flags=re.IGNORECASE):
        result["anti_patterns"].append("NOT_IN_SUBQUERY: NULL 처리로 Anti-Join 비효율 발생 가능 - NOT EXISTS 전환 검토")

    return result
