import re
from typing import Any
import sqlglot
from sqlglot import exp

from app.services.oracle_parser import analyze_oracle_sql
from app.services.storage_sync import store
from app.services.tuner import retrieve_similar_cases


def _extract_table_aliases(parsed: exp.Expression) -> dict[str, str]:
    """alias(or table_name) -> REAL_TABLE_NAME 매핑 추출"""
    alias_map: dict[str, str] = {}
    for tbl in parsed.find_all(exp.Table):
        real_name = (tbl.name or "").upper()
        if not real_name:
            continue
        alias = (tbl.alias or "").upper()
        if alias:
            alias_map[alias] = real_name
        alias_map[real_name] = real_name
    return alias_map


def _preferred_alias(table_name: str, alias_map: dict[str, str]) -> str:
    for alias, real in alias_map.items():
        if real == table_name and alias != table_name:
            return alias
    return table_name


def _rewrite_to_char_dates(sql: str, changes: list[str]) -> str:
    """WHERE 절의 TO_CHAR(col, 'YYYYMM'/'YYYYMMDD'/'YYYY') = expr 패턴을 인덱스 친화 범위 조건으로 변환"""
    # 1) TO_CHAR(col, 'YYYYMM') = rhs
    pat_ym = re.compile(
        r"TO_CHAR\s*\(\s*([A-Za-z0-9_.$#]+)\s*,\s*'YYYYMM'\s*\)\s*=\s*([:'A-Za-z0-9_.$#]+)",
        flags=re.IGNORECASE,
    )
    def repl_ym(m: re.Match) -> str:
        col, rhs = m.group(1), m.group(2)
        changes.append(f"날짜 좌변 가공 제거: TO_CHAR({col}, 'YYYYMM') = {rhs} -> >=, < 월 범위 조건으로 변환 (인덱스 Range Scan 유도)")
        return f"{col} >= TO_DATE({rhs} || '01', 'YYYYMMDD')\n   AND {col} <  ADD_MONTHS(TO_DATE({rhs} || '01', 'YYYYMMDD'), 1)"

    sql = pat_ym.sub(repl_ym, sql)

    # 2) TO_CHAR(col, 'YYYYMMDD') = rhs
    pat_ymd = re.compile(
        r"TO_CHAR\s*\(\s*([A-Za-z0-9_.$#]+)\s*,\s*'YYYYMMDD'\s*\)\s*=\s*([:'A-Za-z0-9_.$#]+)",
        flags=re.IGNORECASE,
    )
    def repl_ymd(m: re.Match) -> str:
        col, rhs = m.group(1), m.group(2)
        changes.append(f"날짜 좌변 가공 제거: TO_CHAR({col}, 'YYYYMMDD') = {rhs} -> >=, < 일 범위 조건으로 변환")
        return f"{col} >= TO_DATE({rhs}, 'YYYYMMDD')\n   AND {col} <  TO_DATE({rhs}, 'YYYYMMDD') + 1"

    sql = pat_ymd.sub(repl_ymd, sql)

    # 3) TO_CHAR(col, 'YYYY') = rhs
    pat_y = re.compile(
        r"TO_CHAR\s*\(\s*([A-Za-z0-9_.$#]+)\s*,\s*'YYYY'\s*\)\s*=\s*([:'A-Za-z0-9_.$#]+)",
        flags=re.IGNORECASE,
    )
    def repl_y(m: re.Match) -> str:
        col, rhs = m.group(1), m.group(2)
        changes.append(f"날짜 좌변 가공 제거: TO_CHAR({col}, 'YYYY') = {rhs} -> >=, < 연 범위 조건으로 변환")
        return f"{col} >= TO_DATE({rhs} || '0101', 'YYYYMMDD')\n   AND {col} <  ADD_MONTHS(TO_DATE({rhs} || '0101', 'YYYYMMDD'), 12)"

    sql = pat_y.sub(repl_y, sql)

    # 4) TRUNC(col) = rhs
    pat_trunc = re.compile(
        r"TRUNC\s*\(\s*([A-Za-z0-9_.$#]+)\s*\)\s*=\s*([:'A-Za-z0-9_.$#()]+)",
        flags=re.IGNORECASE,
    )
    def repl_trunc(m: re.Match) -> str:
        col, rhs = m.group(1), m.group(2)
        changes.append(f"날짜 좌변 가공 제거: TRUNC({col}) = {rhs} -> >=, < 일 범위 조건으로 변환")
        return f"{col} >= TRUNC({rhs})\n   AND {col} <  TRUNC({rhs}) + 1"

    sql = pat_trunc.sub(repl_trunc, sql)
    return sql


def _rewrite_not_in_to_not_exists(sql: str, changes: list[str]) -> str:
    """col NOT IN (SELECT sub_col FROM sub_tbl [WHERE ...]) -> NOT EXISTS 상관 서브쿼리 변환"""
    pat = re.compile(
        r"([A-Za-z0-9_.$#]+)\s+NOT\s+IN\s*\(\s*SELECT\s+([A-Za-z0-9_.$#]+)\s+FROM\s+([A-Za-z0-9_.$#]+)(?:\s+([A-Za-z0-9_]+))?(?:\s+WHERE\s+([^)]+))?\s*\)",
        flags=re.IGNORECASE | re.DOTALL,
    )

    def repl(m: re.Match) -> str:
        outer_col = m.group(1).strip()
        sub_col = m.group(2).strip()
        sub_tbl = m.group(3).strip()
        sub_alias = (m.group(4) or "SUB_E").strip()
        # WHERE 절이 별칭으로 오인되는 경우 방지
        if sub_alias.upper() == "WHERE":
            sub_alias = "SUB_E"
        sub_where = (m.group(5) or "").strip()

        sub_col_ref = sub_col if "." in sub_col else f"{sub_alias}.{sub_col}"
        extra_cond = f"\n          AND {sub_where}" if sub_where else ""
        changes.append(
            f"NOT IN -> NOT EXISTS 전환: {outer_col} NOT IN ({sub_tbl})을 상관 Anti-Join으로 변경 (NULL 안전 및 조기 종료 유도)"
        )
        return (
            f"NOT EXISTS (\n"
            f"       SELECT 1\n"
            f"         FROM {sub_tbl} {sub_alias}\n"
            f"        WHERE {sub_col_ref} = {outer_col}{extra_cond}\n"
            f"   )"
        )

    return pat.sub(repl, sql)


def _expand_select_star(
    sql: str,
    alias_map: dict[str, str],
    matched_schemas: dict[str, Any],
    changes: list[str],
) -> str:
    """schemas.json에 등록된 컬럼 정보로 SELECT * 자동 전개"""
    if not re.search(r"\bSELECT\s+(?:/\*\+.*?\*/\s*)?\*\s+FROM\b", sql, flags=re.IGNORECASE | re.DOTALL):
        return sql
    if not matched_schemas:
        return sql

    expanded_cols: list[str] = []
    seen_tables: set[str] = set()
    for alias, real_tbl in alias_map.items():
        if real_tbl in seen_tables or real_tbl not in matched_schemas:
            continue
        seen_tables.add(real_tbl)
        prefix = _preferred_alias(real_tbl, alias_map)
        cols = matched_schemas[real_tbl].get("columns", [])
        for c in cols[:8]:  # 가독성을 위해 테이블당 주요 컬럼 최대 8개 전개
            expanded_cols.append(f"{prefix}.{c['name']}")

    if not expanded_cols:
        return sql

    col_block = ",\n       ".join(expanded_cols)
    new_sql = re.sub(
        r"(\bSELECT\s+(?:/\*\+.*?\*/\s*)?)\*(\s+FROM\b)",
        rf"\1{col_block}\2",
        sql,
        count=1,
        flags=re.IGNORECASE | re.DOTALL,
    )
    if new_sql != sql:
        changes.append(f"SELECT * 제거: 등록된 스키마 기준으로 {len(expanded_cols)}개 명시적 컬럼으로 전개 (불필요한 테이블 액세스·정렬 메모리 절감)")
    return new_sql


def _inject_oracle_hint(sql: str, hint_body: str) -> str:
    """SELECT 직후에 /*+ ... */ 힌트 삽입 (기존 힌트가 있으면 교체하지 않고 병합)"""
    if not hint_body.strip():
        return sql
    if re.search(r"/\*\+.*?\*/", sql, flags=re.DOTALL):
        return sql
    return re.sub(
        r"\bSELECT\b",
        f"SELECT /*+ {hint_body} */",
        sql,
        count=1,
        flags=re.IGNORECASE,
    )


def _extract_where_predicates(sql: str, alias_map: dict[str, str]) -> dict[str, dict[str, set[str]]]:
    """테이블별 WHERE 조건 컬럼을 등치(=) / 범위(>=, <=, >, <, BETWEEN) / LIKE로 분류"""
    preds: dict[str, dict[str, set[str]]] = {}

    def _add(tbl: str, kind: str, col: str) -> None:
        preds.setdefault(tbl, {"eq": set(), "range": set(), "like": set()})[kind].add(col)

    try:
        parsed = sqlglot.parse_one(sql, read="oracle")
    except Exception:
        return preds

    default_tbl = next(iter(set(alias_map.values())), "") if len(set(alias_map.values())) == 1 else ""

    for where in parsed.find_all(exp.Where):
        for eq in where.find_all(exp.EQ):
            if isinstance(eq.this, exp.Column):
                t_key = (eq.this.table or "").upper()
                real_t = alias_map.get(t_key, default_tbl)
                if real_t:
                    _add(real_t, "eq", eq.this.name.upper())
        for rng in where.find_all(exp.GT, exp.GTE, exp.LT, exp.LTE, exp.Between):
            if isinstance(rng.this, exp.Column):
                t_key = (rng.this.table or "").upper()
                real_t = alias_map.get(t_key, default_tbl)
                if real_t:
                    _add(real_t, "range", rng.this.name.upper())
        for lk in where.find_all(exp.Like):
            if isinstance(lk.this, exp.Column):
                t_key = (lk.this.table or "").upper()
                real_t = alias_map.get(t_key, default_tbl)
                if real_t:
                    _add(real_t, "like", lk.this.name.upper())

    return preds


def _estimate_table_cardinality(
    table_name: str,
    table_stats: dict[str, Any],
    table_preds: dict[str, set[str]],
) -> tuple[float, list[str]]:
    """stats.json의 num_rows, NDV, 히스토그램으로 예상 추출 건수 추정"""
    notes: list[str] = []
    num_rows = float(table_stats.get("num_rows") or 100000)
    col_map = {c["column_name"]: c for c in table_stats.get("columns", [])}
    selectivity = 1.0

    for col in table_preds.get("eq", set()):
        cstat = col_map.get(col)
        if cstat and cstat.get("num_distinct"):
            ndv = max(float(cstat["num_distinct"]), 1.0)
            selectivity *= (1.0 / ndv)
            if cstat.get("has_histogram") and ndv <= 10:
                notes.append(
                    f"{table_name}.{col}: 저카디널리티(NDV={int(ndv)}) + {cstat.get('histogram')} 히스토그램 존재 (데이터 편향 Skew 주의)"
                )
        else:
            selectivity *= 0.05

    for col in table_preds.get("range", set()):
        selectivity *= 0.05

    for col in table_preds.get("like", set()):
        selectivity *= 0.20

    est_rows = max(1.0, num_rows * selectivity)
    return est_rows, notes


def _evaluate_indexes_and_hints(
    target_tables: list[str],
    alias_map: dict[str, str],
    preds: dict[str, dict[str, set[str]]],
    matched_schemas: dict[str, Any],
    matched_stats: dict[str, Any],
    bottlenecks: list[str],
    changes: list[str],
) -> tuple[list[str], list[str], str]:
    """CBO 휴리스틱으로 드라이빙 테이블, 조인 방식, 인덱스 힌트 및 신규 인덱스 DDL 생성"""
    oracle_hints: list[str] = []
    index_recs: list[str] = []
    hint_tokens: list[str] = []

    table_estimates: list[tuple[float, str]] = []
    chosen_indexes: dict[str, dict[str, Any]] = {}

    for tbl in target_tables:
        t_stats = matched_stats.get(tbl, {})
        t_preds = preds.get(tbl, {"eq": set(), "range": set(), "like": set()})
        est_rows, skew_notes = _estimate_table_cardinality(tbl, t_stats, t_preds)
        table_estimates.append((est_rows, tbl))
        bottlenecks.extend(skew_notes)

        # 기존 인덱스 평가 (stats.json 우선, 없으면 schemas.json)
        idx_list = t_stats.get("indexes") or matched_schemas.get(tbl, {}).get("indexes", [])
        filter_cols = t_preds["eq"] | t_preds["range"]
        if not filter_cols:
            continue

        best_idx = None
        best_score = -1
        for idx in idx_list:
            cols = idx.get("columns", [])
            if not cols:
                continue
            lead_col = cols[0]
            if lead_col not in filter_cols:
                continue
            score = 10 if lead_col in t_preds["eq"] else 7
            score += sum(2 for c in cols[1:] if c in filter_cols)
            cf_grade = idx.get("cf_grade", "UNKNOWN")
            if cf_grade == "GOOD":
                score += 5
            elif cf_grade == "POOR":
                score -= 6
                bottlenecks.append(
                    f"{tbl}.{idx['index_name']}: 클러스터링 팩터 POOR (CF={idx.get('clustering_factor')}) - 대량 범위 스캔 시 랜덤 I/O 과다 주의"
                )
            if score > best_score:
                best_score = score
                best_idx = idx

        if best_idx and best_score >= 5:
            chosen_indexes[tbl] = best_idx
            alias = _preferred_alias(tbl, alias_map)
            hint_tokens.append(f"INDEX({alias} {best_idx['index_name']})")
            oracle_hints.append(
                f"INDEX({alias} {best_idx['index_name']}): 선두 컬럼({best_idx['columns'][0]}) 조건 매칭 및 CF={best_idx.get('cf_grade', 'UNKNOWN')}"
            )
        elif filter_cols:
            # 기존 인덱스로 커버 안 되는 경우 신규 복합 인덱스 추천 (= 조건 선행 + 범위 조건 후행)
            ordered_cols = sorted(t_preds["eq"]) + sorted(t_preds["range"] - t_preds["eq"])
            if ordered_cols:
                idx_name = f"IDX_{tbl}_{'_'.join(ordered_cols[:2])}"[:30]
                index_recs.append(f"CREATE INDEX {idx_name} ON {tbl} ({', '.join(ordered_cols[:3])});")

    # 다중 테이블 조인 시 LEADING & USE_NL / USE_HASH 결정
    if len(table_estimates) >= 2:
        table_estimates.sort(key=lambda x: x[0])
        ordered_aliases = [_preferred_alias(t, alias_map) for _, t in table_estimates]
        driving_est, driving_tbl = table_estimates[0]

        leading_hint = f"LEADING({' '.join(ordered_aliases)})"
        hint_tokens.insert(0, leading_hint)
        oracle_hints.insert(
            0,
            f"{leading_hint}: 예상 추출 건수가 가장 적은 {driving_tbl}(약 {int(driving_est):,}건)을 드라이빙 테이블로 선정",
        )

        # 후행 테이블 조인 방식 결정
        inner_aliases = ordered_aliases[1:]
        if driving_est <= 20000:
            join_hint = f"USE_NL({' '.join(inner_aliases)})"
            hint_tokens.insert(1, join_hint)
            oracle_hints.insert(
                1,
                f"{join_hint}: 드라이빙 결과 집합이 작아({int(driving_est):,}건 추정) Nested Loops 조인이 유리",
            )
        else:
            join_hint = f"USE_HASH({' '.join(inner_aliases)})"
            hint_tokens.insert(1, join_hint)
            oracle_hints.insert(
                1,
                f"{join_hint}: 드라이빙 결과 집합이 대량({int(driving_est):,}건 추정)이므로 Hash Join으로 랜덤 I/O 방지",
            )

    return oracle_hints, index_recs, " ".join(hint_tokens)


def tune_oracle_query_local(
    sql: str,
    execution_plan: str = "",
    bind_samples: str = "",
) -> dict[str, Any]:
    """외부 AI 호출 없이 100% 로컬 AST 리라이팅 + CBO 통계 휴리스틱 + 학습 사례 기반 자동 튜닝"""
    analysis = analyze_oracle_sql(sql)
    target_tables = analysis["tables"]

    all_schemas = store.read("schemas.json").get("tables", {})
    all_stats = store.read("stats.json").get("tables", {})
    feedback_data = store.read("feedback_cases.json")

    matched_schemas = {t: all_schemas[t] for t in target_tables if t in all_schemas}
    matched_stats = {t: all_stats[t] for t in target_tables if t in all_stats}
    similar_cases = retrieve_similar_cases(target_tables, analysis["anti_patterns"], sql)
    custom_rules = feedback_data.get("rules", [])

    try:
        parsed = sqlglot.parse_one(sql, read="oracle")
        alias_map = _extract_table_aliases(parsed)
    except Exception:
        alias_map = {t: t for t in target_tables}

    bottlenecks = list(analysis["anti_patterns"])
    changes: list[str] = []

    # 1. 실행계획 텍스트 기반 추가 병목 탐지
    if execution_plan:
        if re.search(r"TABLE ACCESS FULL", execution_plan, flags=re.IGNORECASE):
            bottlenecks.append("XPLAN_FULL_SCAN: 실행계획에 TABLE ACCESS FULL 존재 - 인덱스 경유 또는 파티션 프루닝 필요")
        if re.search(r"MERGE JOIN CARTESIAN", execution_plan, flags=re.IGNORECASE):
            bottlenecks.append("XPLAN_CARTESIAN: 실행계획에 CARTESIAN 조인 존재 - 조인 조건 누락 확인 필수")

    # 2. 결정론적 SQL 리라이팅 수행
    tuned_sql = sql.strip()
    tuned_sql = _rewrite_to_char_dates(tuned_sql, changes)
    tuned_sql = _rewrite_not_in_to_not_exists(tuned_sql, changes)
    tuned_sql = _expand_select_star(tuned_sql, alias_map, matched_schemas, changes)

    # 3. 변환된 SQL 기준으로 WHERE 조건 재추출 및 CBO 힌트·인덱스 산출
    preds = _extract_where_predicates(tuned_sql, alias_map)
    oracle_hints, index_recs, hint_body = _evaluate_indexes_and_hints(
        target_tables=target_tables,
        alias_map=alias_map,
        preds=preds,
        matched_schemas=matched_schemas,
        matched_stats=matched_stats,
        bottlenecks=bottlenecks,
        changes=changes,
    )

    if hint_body:
        tuned_sql = _inject_oracle_hint(tuned_sql, hint_body)
        changes.append(f"CBO 통계 기반 힌트 주입: /*+ {hint_body} */")

    # 4. 과거 학습 사례 및 사내 규칙 반영 안내
    for case in similar_cases:
        reason = case.get("correction_reason") or ""
        if reason:
            changes.append(f"[학습 사례 {case['id']} 참고] {reason}")

    if custom_rules:
        matched_rule_texts = [r["rule"] for r in custom_rules[:3]]
        changes.append("적용 검토 사내 규칙: " + " / ".join(matched_rule_texts))

    if not changes:
        changes.append("명백한 정적 안티패턴이나 인덱스 가공이 탐지되지 않았습니다. 스키마·통계정보 등록 후 재분석하거나 AI 심화 튜닝을 활용하세요.")

    expected_msg = (
        "로컬 AST 리라이팅 및 CBO 통계 휴리스틱으로 튜닝안을 생성했습니다. "
        "실제 DB에서 DBMS_XPLAN.DISPLAY_CURSOR로 Buffer Gets 절감 여부를 검증한 뒤 보정 사례로 저장하세요."
    )

    return {
        "model_used": "local-cbo-rule-engine",
        "fallback_used": False,
        "ai_status": "local",
        "ai_error": None,
        "attempts": ["local-cbo-rule-engine: 성공 (API 호출 없음)"],
        "analysis": analysis,
        "matched_tables": list(matched_schemas.keys()),
        "similar_cases_used": [c.get("id") for c in similar_cases],
        "tuning_result": {
            "tuned_sql": tuned_sql,
            "bottlenecks": bottlenecks or ["정적 분석 및 통계 기준 특이 병목 없음"],
            "changes_summary": changes,
            "index_recommendations": index_recs,
            "oracle_hints": oracle_hints,
            "expected_improvement": expected_msg,
        },
    }
