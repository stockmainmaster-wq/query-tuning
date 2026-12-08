#!/usr/bin/env python3
"""
Oracle Query Tuning System 원클릭 E2E 기능 점검 스크립트 (표준 라이브러리만 사용)

사용법:
  python 06_test_e2e.py https://your-service.onrender.com
  python 06_test_e2e.py http://localhost:8000
  python 06_test_e2e.py https://your-service.onrender.com --write
  (기본 모드는 읽기 + /api/tune 점검만 수행하며, --write 옵션을 주면 샘플 DDL/통계/피드백까지 실제 저장 테스트)
"""
import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


def http_json(base_url: str, method: str, path: str, payload: dict | None = None, timeout: int = 60):
    url = base_url.rstrip("/") + path
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8")
            return resp.status, json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        err_body = e.read().decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.code} on {method} {path}: {err_body}") from e


def load_text(filename: str) -> str:
    p = BASE_DIR / filename
    if not p.exists():
        raise FileNotFoundError(f"샘플 파일이 없습니다: {p}")
    return p.read_text(encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser(description="Oracle Query Tuning System E2E 점검")
    parser.add_argument("base_url", help="대상 서버 URL (예: https://query-tuning.onrender.com)")
    parser.add_argument(
        "--write",
        action="store_true",
        help="DDL/통계/보정사례 POST 저장 테스트까지 실행 (GitHub data/에 반영됨)",
    )
    args = parser.parse_args()
    base_url = args.base_url

    print(f"=== 대상 서버: {base_url} (모드: {'READ+WRITE' if args.write else 'READ+TUNE ONLY'}) ===")

    # 1. Health Check
    status, health = http_json(base_url, "GET", "/health")
    assert status == 200 and health.get("status") == "ok", f"Health 실패: {health}"
    print(f"[PASS] 1. /health -> ok (github_sync_enabled={health.get('github_sync_enabled')})")

    # 2. DDL Upload (optional write)
    if args.write:
        ddl_text = load_text("01_sample_ddl.sql")
        status, res = http_json(base_url, "POST", "/api/schemas/ddl", {"ddl": ddl_text})
        assert status == 200 and "ORDERS" in res.get("upserted", []), f"DDL 업로드 실패: {res}"
        print(f"[PASS] 2. /api/schemas/ddl -> {len(res['upserted'])}개 테이블 반영 {res['upserted']}")
    else:
        status, res = http_json(base_url, "GET", "/api/schemas")
        print(f"[PASS] 2. GET /api/schemas -> 현재 등록 테이블 {len(res.get('tables', {}))}개")

    # 3. Stats 3-type Bundle Import (optional write)
    if args.write:
        bundle = {
            "tables_csv": load_text("02_stats_tables.csv"),
            "columns_csv": load_text("03_stats_columns.csv"),
            "indexes_csv": load_text("04_stats_indexes.csv"),
        }
        status, res = http_json(base_url, "POST", "/api/stats/import-bundle", bundle)
        c = res.get("counts", {})
        assert status == 200 and c.get("table", 0) >= 5 and c.get("column", 0) >= 10 and c.get("index", 0) >= 5
        print(f"[PASS] 3. /api/stats/import-bundle -> T:{c['table']} C:{c['column']} I:{c['index']}")
    else:
        status, res = http_json(base_url, "GET", "/api/stats")
        print(f"[PASS] 3. GET /api/stats -> 현재 통계 테이블 {len(res.get('tables', {}))}개")

    # 4. Auto Tuning Test
    test_sql = (
        "SELECT *\n"
        "  FROM ORDERS O\n"
        "  JOIN CUSTOMERS C ON O.CUST_ID = C.CUST_ID\n"
        " WHERE TO_CHAR(O.ORDER_DT, 'YYYYMM') = :P_YM\n"
        "   AND O.STATUS_CD NOT IN (SELECT CODE FROM EXCLUDE_CODES WHERE USE_YN = 'Y')\n"
        " ORDER BY O.ORDER_DT DESC"
    )
    status, tune_res = http_json(
        base_url,
        "POST",
        "/api/tune",
        {"sql": test_sql, "bind_samples": ":P_YM = '202612'"},
    )
    assert status == 200 and "tuning_result" in tune_res, f"튜닝 실패: {tune_res}"
    anti = tune_res.get("analysis", {}).get("anti_patterns", [])
    print(f"[PASS] 4. /api/tune -> 매칭 테이블:{tune_res.get('matched_tables')} | 정적 안티패턴:{len(anti)}건")

    # 5. Feedback & Learning Loop Test (optional write)
    if args.write:
        corrected_sql = (
            "SELECT /*+ LEADING(O C) USE_NL(C) INDEX(O IDX_ORDERS_DT_STATUS) */\n"
            "       O.ORDER_ID, O.ORDER_DT, O.STATUS_CD, O.TOTAL_AMT, C.CUST_NAME\n"
            "  FROM ORDERS O\n"
            "  JOIN CUSTOMERS C ON O.CUST_ID = C.CUST_ID\n"
            " WHERE O.ORDER_DT >= TO_DATE(:P_YM || '01', 'YYYYMMDD')\n"
            "   AND O.ORDER_DT <  ADD_MONTHS(TO_DATE(:P_YM || '01', 'YYYYMMDD'), 1)\n"
            "   AND NOT EXISTS (SELECT 1 FROM EXCLUDE_CODES E WHERE E.CODE = O.STATUS_CD AND E.USE_YN = 'Y')\n"
            " ORDER BY O.ORDER_DT DESC"
        )
        fb_payload = {
            "original_sql": test_sql,
            "ai_tuned_sql": tune_res["tuning_result"].get("tuned_sql", ""),
            "corrected_sql": corrected_sql,
            "correction_reason": "IDX_ORDERS_DT_STATUS CF=GOOD 활용, 날짜 좌변 가공 제거 및 NOT EXISTS 전환",
            "before_ms": 4250,
            "after_ms": 42,
            "before_buffer_gets": 245800,
            "after_buffer_gets": 310,
            "verified_golden": True,
            "add_as_rule": "날짜 컬럼(ORDER_DT)은 TO_CHAR 가공 대신 >=, < 범위 조건을 사용한다.",
        }
        status, fb_res = http_json(base_url, "POST", "/api/feedback", fb_payload)
        case_id = fb_res.get("case", {}).get("id")
        assert status == 200 and case_id, f"피드백 저장 실패: {fb_res}"
        print(f"[PASS] 5. /api/feedback -> 사례 저장 완료 ({case_id})")

        # Re-run similar query to confirm RAG retrieval picks up the saved case
        status, re_tune = http_json(
            base_url,
            "POST",
            "/api/tune",
            {"sql": "SELECT * FROM ORDERS WHERE TO_CHAR(ORDER_DT, 'YYYYMM') = :P_YM"},
        )
        used = re_tune.get("similar_cases_used", [])
        assert case_id in used, f"학습 사례 미매칭: expected {case_id} in {used}"
        print(f"[PASS] 6. 재튜닝 학습 회귀 검증 -> 참조 학습 사례 매칭 확인 {used}")
    else:
        status, fb_list = http_json(base_url, "GET", "/api/feedback")
        print(
            f"[PASS] 5. GET /api/feedback -> 사례 {len(fb_list.get('cases', []))}건, "
            f"규칙 {len(fb_list.get('rules', []))}건"
        )

    print("\n모든 점검 항목을 정상 통과했습니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
