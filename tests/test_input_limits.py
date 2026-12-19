"""P1 3c 입력 상한·검색 시간 예산 회귀 테스트.

공개 무료 인스턴스에서 무제한 토큰 FTS + LIKE 전수 스캔 폴백으로
CPU가 고갈되지 않도록 질의 길이·토큰 수와 기타 도구 입력 길이를 제한한다.
"""

from __future__ import annotations

from src import rules_service as svc


def test_query_length_boundary() -> None:
    # 200자는 상한을 통과한다 (결과 유무와 무관하게 INVALID_INPUT이 아니어야 함)
    ok = svc.svc_search_regulations(query="징" * svc.MAX_QUERY_CHARS)
    assert ok.error_code != "INVALID_INPUT"
    # 201자는 잘라내지 않고 안내 오류를 반환한다
    too_long = svc.svc_search_regulations(query="징" * (svc.MAX_QUERY_CHARS + 1))
    assert too_long.is_error and too_long.error_code == "INVALID_INPUT"
    assert "200자" in too_long.text
    assert svc.HINT_PREFIX in too_long.text


def test_query_token_boundary() -> None:
    tokens16 = " ".join(f"없는단어{i}" for i in range(svc.MAX_QUERY_TOKENS))
    ok = svc.svc_search_regulations(query=tokens16)
    assert ok.error_code != "INVALID_INPUT"
    tokens17 = " ".join(f"없는단어{i}" for i in range(svc.MAX_QUERY_TOKENS + 1))
    too_many = svc.svc_search_regulations(query=tokens17)
    assert too_many.is_error and too_many.error_code == "INVALID_INPUT"
    assert "16개" in too_many.text


def test_fts_query_token_cap_for_internal_expansion() -> None:
    expr = svc._build_fts_query(" ".join(f"토큰{i}" for i in range(30)))
    assert expr.count('"') == svc.MAX_QUERY_TOKENS * 2


def test_other_input_length_limits() -> None:
    cases = [
        svc.svc_search_regulations(query="징계", org_name="가" * (svc.MAX_ORG_NAME_CHARS + 1)),
        svc.svc_search_regulations(query="징계", category="a" * (svc.MAX_CATEGORY_CHARS + 1)),
        svc.svc_list_available_regulations(org_name="가" * (svc.MAX_ORG_NAME_CHARS + 1)),
        svc.svc_list_available_regulations(keyword="가" * (svc.MAX_KEYWORD_CHARS + 1)),
        svc.svc_list_available_regulations(cursor="a" * (svc.MAX_CURSOR_CHARS + 1)),
        svc.svc_get_exact_article(org_name="가" * (svc.MAX_ORG_NAME_CHARS + 1)),
        svc.svc_get_exact_article(doc_type="가" * (svc.MAX_DOC_TYPE_CHARS + 1)),
        svc.svc_get_exact_article(article_num="제" + "1" * svc.MAX_ARTICLE_NUM_CHARS),
        svc.svc_get_exact_article(evidence_id="a" * (svc.MAX_EVIDENCE_ID_CHARS + 1)),
        svc.svc_get_exact_article(evidence_id="abc", around="가" * (svc.MAX_AROUND_CHARS + 1)),
        svc.svc_get_exact_article(cursor="a" * (svc.MAX_CURSOR_CHARS + 1)),
        svc.svc_compare_provisions(topic="징" * (svc.MAX_QUERY_CHARS + 1), org_list=["대한체육회"]),
        svc.svc_compare_provisions(
            topic=" ".join(f"토큰{i}" for i in range(svc.MAX_QUERY_TOKENS + 1)),
            org_list=["대한체육회"],
        ),
        svc.svc_compare_provisions(topic="징계", org_list=["가" * (svc.MAX_ORG_NAME_CHARS + 1)]),
    ]
    for res in cases:
        assert res.is_error and res.error_code == "INVALID_INPUT", res.text
        assert svc.HINT_PREFIX in res.text


def test_normal_search_still_works() -> None:
    res = svc.svc_search_regulations(query="징계", limit=2)
    assert not res.is_error
    assert "징계" in res.text


def test_query_time_budget_timeout(monkeypatch) -> None:
    monkeypatch.setattr(svc, "QUERY_TIME_BUDGET_SECONDS", 0.0)
    res = svc.svc_search_regulations(query="징계")
    assert res.is_error and res.error_code == "QUERY_TIMEOUT"
    assert svc.HINT_PREFIX in res.text
