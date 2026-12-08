import json
import logging
import re
import time
from typing import Any
from google import genai
from google.genai import types

from app.config import GEMINI_API_KEY, GEMINI_FALLBACK_MODELS, GEMINI_MODEL
from app.services.oracle_parser import analyze_oracle_sql
from app.services.storage_sync import store

logger = logging.getLogger(__name__)

TRANSIENT_STATUS_CODES = {429, 500, 502, 503, 504}
TRANSIENT_KEYWORDS = (
    "503",
    "429",
    "UNAVAILABLE",
    "RESOURCE_EXHAUSTED",
    "OVERLOADED",
    "DEADLINE_EXCEEDED",
    "TIMEOUT",
)
NOT_FOUND_KEYWORDS = ("404", "NOT_FOUND")
RETRY_DELAYS_SEC = (1.5,)  # 모델당 최대 2회 시도 (초회 + 1.5초 후 재시도 1회)


def _get_error_code(exc: Exception) -> int | None:
    for attr in ("code", "status_code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int):
            return val
    return None


def _is_transient_error(exc: Exception) -> bool:
    code = _get_error_code(exc)
    if code in TRANSIENT_STATUS_CODES:
        return True
    msg = str(exc).upper()
    return any(kw in msg for kw in TRANSIENT_KEYWORDS)


def _is_not_found_error(exc: Exception) -> bool:
    code = _get_error_code(exc)
    if code == 404:
        return True
    msg = str(exc).upper()
    return any(kw in msg for kw in NOT_FOUND_KEYWORDS)


def _parse_json_response(raw_text: str | None) -> dict[str, Any]:
    """마크다운 코드펜스나 앞뒤 설명 텍스트가 섞여도 JSON 객체를 안전하게 추출"""
    if not raw_text or not raw_text.strip():
        raise ValueError("Gemini API가 빈 응답을 반환했습니다.")

    cleaned = raw_text.strip()
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", cleaned, flags=re.IGNORECASE)
    if fence_match:
        cleaned = fence_match.group(1).strip()

    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end > start:
            parsed = json.loads(cleaned[start : end + 1])
        else:
            raise

    if not isinstance(parsed, dict):
        raise ValueError("Gemini JSON 응답 최상위 구조가 객체(dict)가 아닙니다.")
    return parsed


def _normalize_tuning_result(raw: dict[str, Any], fallback_sql: str) -> dict[str, Any]:
    def _as_list(val: Any) -> list[str]:
        if isinstance(val, list):
            return [str(x) for x in val if x is not None and str(x).strip()]
        if isinstance(val, str) and val.strip():
            return [val.strip()]
        return []

    return {
        "tuned_sql": str(raw.get("tuned_sql") or fallback_sql),
        "bottlenecks": _as_list(raw.get("bottlenecks")),
        "changes_summary": _as_list(raw.get("changes_summary")),
        "index_recommendations": _as_list(raw.get("index_recommendations")),
        "oracle_hints": _as_list(raw.get("oracle_hints")),
        "expected_improvement": str(raw.get("expected_improvement") or "-"),
    }


def _generate_with_retry_and_fallback(
    client: Any,
    system_instruction: str,
    user_prompt: str,
    candidate_models: list[str],
    sleep_fn: Any = time.sleep,
) -> tuple[str, dict[str, Any], list[str]]:
    """
    503/429 일시 장애 시 짧은 재시도 후 폴백 모델로 자동 전환.
    성공 시 (사용된 모델명, 파싱된 JSON dict, 시도 로그) 반환.
    """
    attempts_log: list[str] = []
    last_exc: Exception | None = None

    for model_name in candidate_models:
        max_attempts = 1 + len(RETRY_DELAYS_SEC)
        for attempt_idx in range(max_attempts):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=user_prompt,
                    config=types.GenerateContentConfig(
                        system_instruction=system_instruction,
                        response_mime_type="application/json",
                        temperature=0.2,
                    ),
                )
                raw_json = _parse_json_response(getattr(response, "text", None))
                attempts_log.append(f"{model_name} (시도 {attempt_idx + 1}): 성공")
                return model_name, raw_json, attempts_log
            except Exception as exc:
                last_exc = exc
                attempts_log.append(
                    f"{model_name} (시도 {attempt_idx + 1}): {type(exc).__name__}: {exc}"
                )
                logger.warning(
                    "Gemini call failed [%s attempt %d/%d]: %s",
                    model_name,
                    attempt_idx + 1,
                    max_attempts,
                    exc,
                )

                if _is_transient_error(exc):
                    if attempt_idx < len(RETRY_DELAYS_SEC):
                        sleep_fn(RETRY_DELAYS_SEC[attempt_idx])
                        continue
                    # 해당 모델 재시도 소진 -> 다음 폴백 모델로 전환
                    break

                if _is_not_found_error(exc):
                    # 모델 미존재 -> 재시도 없이 즉시 다음 폴백 모델로 전환
                    break

                # API 키 오류, 지역 차단(400) 등 비일시적 오류는 즉시 중단
                raise

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("호출 가능한 Gemini 모델 후보가 없습니다.")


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
            "model_used": GEMINI_MODEL,
            "fallback_used": False,
            "ai_status": "skipped",
            "ai_error": None,
            "attempts": [],
            "analysis": analysis,
            "matched_tables": list(matched_schemas.keys()),
            "similar_cases_used": [c.get("id") for c in similar_cases],
            "tuning_result": {
                "tuned_sql": sql,
                "bottlenecks": analysis["anti_patterns"] or ["GEMINI_API_KEY 미설정 상태 (정적 분석만 수행)"],
                "changes_summary": [],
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

    candidate_models = [GEMINI_MODEL, *GEMINI_FALLBACK_MODELS]
    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        used_model, raw_json, attempts_log = _generate_with_retry_and_fallback(
            client=client,
            system_instruction=system_instruction,
            user_prompt=user_prompt,
            candidate_models=candidate_models,
        )
        tuning_json = _normalize_tuning_result(raw_json, sql)
        return {
            "model_used": used_model,
            "fallback_used": used_model != GEMINI_MODEL,
            "ai_status": "ok",
            "ai_error": None,
            "attempts": attempts_log,
            "analysis": analysis,
            "matched_tables": list(matched_schemas.keys()),
            "similar_cases_used": [c.get("id") for c in similar_cases],
            "tuning_result": tuning_json,
        }
    except Exception as exc:
        logger.exception("Gemini tuning failed across models %s: %s", candidate_models, exc)
        err_msg = f"[{', '.join(candidate_models)}] {type(exc).__name__}: {exc}"
        return {
            "model_used": GEMINI_MODEL,
            "fallback_used": False,
            "ai_status": "error",
            "ai_error": err_msg,
            "attempts": [],
            "analysis": analysis,
            "matched_tables": list(matched_schemas.keys()),
            "similar_cases_used": [c.get("id") for c in similar_cases],
            "tuning_result": {
                "tuned_sql": sql,
                "bottlenecks": analysis["anti_patterns"] or ["정적 분석에서 탐지된 안티패턴 없음"],
                "changes_summary": [f"AI 호출 오류로 정적 분석 결과만 반환됨: {err_msg}"],
                "index_recommendations": [],
                "oracle_hints": [],
                "expected_improvement": "잠시 후 재시도하거나 Render 환경변수(GEMINI_MODEL, GEMINI_FALLBACK_MODELS)를 확인하세요.",
            },
        }
