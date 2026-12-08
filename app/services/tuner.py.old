import json
from typing import Any
from google import genai
from google.genai import types

from app.config import GEMINI_API_KEY, GEMINI_MODEL
from app.services.oracle_parser import analyze_oracle_sql
from app.services.storage_sync import store


def retrieve_similar_cases(
    tables: list[str],
    anti_patterns: list[str],
    sql: str,
    top_k: int = 3,
) -> list[dict[str, Any]]:
    """512MB RAM 친화형 경량 유사 보정 사례 검색 (테이블·태그·키워드 가중치)"""
    feedback_data = store.read("feedback_cases.json")
    cases = feedback_data.get("cases", [])
    table_set = set(tables)
    pattern_codes = {p.split(":")[0] for p in anti_patterns}
    sql_tokens = set(sql.upper().split())

    scored = []
    for case in cases:
        case_tables = set(case.get("tables", []))
        case_tags = set(case.get("tags", []))
        case_tokens = set(case.get("original_sql", "").upper().split())

        score = (
            len(table_set & case_tables) * 5
            + len(pattern_codes & case_tags) * 3
            + min(len(sql_tokens & case_tokens), 10) * 0.2
        )
        if case.get("verified_golden"):
            score += 2.0
        if score > 0:
            scored.append((score, case))

    scored.sort(key=lambda item: item[0], reverse=True)
    return [c for _, c in scored[:top_k]]


def tune_oracle_query(
    sql: str,
    execution_plan: str = "",
    bind_samples: str = "",
) -> dict[str, Any]:
    analysis = analyze_oracle_sql(sql)
    target_tables = analysis["tables"]

    all_schemas = store.read("schemas.json").get("tables", {})
    all_stats = store.read("stats.json").get("tables", {})
    feedback_data = store.read("feedback_cases.json")

    matched_schemas = {t: all_schemas[t] for t in target_tables if t in all_schemas}
    matched_stats = {t: all_stats[t] for t in target_tables if t in all_stats}
    similar_cases = retrieve_similar_cases(target_tables, analysis["anti_patterns"], sql)
    custom_rules = feedback_data.get("rules", [])

    if not GEMINI_API_KEY:
        return {
            "analysis": analysis,
            "matched_tables": list(matched_schemas.keys()),
            "similar_cases_used": [c.get("id") for c in similar_cases],
            "tuning_result": {
                "tuned_sql": sql,
                "bottlenecks": analysis["anti_patterns"] or ["GEMINI_API_KEY 미설정 상태 (정적 분석만 수행)"],
                "index_recommendations": [],
                "oracle_hints": [],
                "expected_improvement": "Render 환경변수에 GEMINI_API_KEY를 등록하면 AI 튜닝이 활성화됩니다.",
            },
        }

    system_instruction = (
        "당신은 20년 경력의 Oracle DB 성능 튜닝 수석 아키텍트입니다. "
        "CBO(Cost-Based Optimizer) 원리, 인덱스 컬럼 순서, 클러스터링 팩터, 데이터 편향(Skew), "
        "조인 순서(LEADING) 및 조인 방식(USE_NL, USE_HASH)을 근거로 SQL을 튜닝하세요. "
        "제공된 과거 보정 사례와 사내 튜닝 규칙을 최우선으로 반영해야 합니다. "
        "반드시 지정된 JSON 스키마로만 응답하세요."
    )

    user_prompt = json.dumps(
        {
            "original_sql": sql,
            "execution_plan": execution_plan or "제공되지 않음",
            "bind_samples": bind_samples or "제공되지 않음",
            "static_analysis": analysis,
            "table_schemas": matched_schemas,
            "table_statistics": matched_stats,
            "learned_feedback_cases": similar_cases,
            "custom_tuning_rules": custom_rules,
            "required_output_schema": {
                "tuned_sql": "튜닝된 Oracle SQL 전문",
                "bottlenecks": ["병목 원인 1", "병목 원인 2"],
                "changes_summary": ["수정 포인트 및 CBO 관점 근거"],
                "index_recommendations": ["CREATE INDEX ... DDL 또는 기존 인덱스 조정안"],
                "oracle_hints": ["적용한 힌트 및 사용 사유"],
                "expected_improvement": "예상 실행계획 변화 및 논리적 I/O(Buffer Gets) 절감 방향",
            },
        },
        ensure_ascii=False,
        indent=2,
    )

    client = genai.Client(api_key=GEMINI_API_KEY)
    response = client.models.generate_content(
        model=GEMINI_MODEL,
        contents=user_prompt,
        config=types.GenerateContentConfig(
            system_instruction=system_instruction,
            response_mime_type="application/json",
            temperature=0.2,
        ),
    )

    tuning_json = json.loads(response.text)
    return {
        "analysis": analysis,
        "matched_tables": list(matched_schemas.keys()),
        "similar_cases_used": [c.get("id") for c in similar_cases],
        "tuning_result": tuning_json,
    }
