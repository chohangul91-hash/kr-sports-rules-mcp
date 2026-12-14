"""PR 1 (R01, R02, R03, R10) 근거 고정·판본 보존·비교 단체 확정 회귀 테스트."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from src import db_builder, mcp_server, rules_service as svc
from tests.eval_harness import parse_first_hint_call, run_deterministic_eval


# ---------------------------------------------------------------------------
# 1. 리뷰 원문 재현 테스트 (R01, R02)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "org,term,latest,want,avoid",
    [
        ("대한장애인볼링협회", "선수 교체", True, "제31조 11항 교체", None),
        ("대한요가회", "강의자 자격", True, "강의자 자격", None),
        ("대한스쿼시연맹", "회장을 선출하기", True, "회장선거", None),
        ("대한바이애슬론연맹", "임명방법", False, "임명방법", "의사정족수"),
    ],
)
def test_follow_first_result(org, term, latest, want, avoid):
    hit = svc.svc_search_regulations(query=term, org_name=org, limit=1, only_latest=latest)
    assert not hit.is_error and want in hit.text
    name, args = parse_first_hint_call(hit.text)
    assert name == "get_exact_article"
    result = svc.svc_get_exact_article(**{**args, "full": True})
    assert not result.is_error
    assert want in result.text
    if avoid:
        assert avoid not in result.text


def test_match_survives_full_text_cap():
    query = "two equal halves of 45 minutes"
    first = svc.svc_search_regulations(query, org_name="IFAB")
    assert not first.is_error and query in first.text
    name, args = parse_first_hint_call(first.text)
    assert name == "get_exact_article"
    second = svc.svc_get_exact_article(**{**args, "full": True})
    assert not second.is_error
    assert query in second.text


# ---------------------------------------------------------------------------
# 2. R01/R02: evidence_id 고정, 불일치/만료, 다중 후보, around, 대소문자, 구버전 DB 호환
# ---------------------------------------------------------------------------
def _make_sample_db(tmp_path: Path, with_evidence_id: bool = True) -> Path:
    """테스트용 소형 SQLite DB 생성 (신규 스키마 또는 evidence_id 없는 구버전 스키마)."""
    parsed_dir = tmp_path / "parsed"
    parsed_dir.mkdir(exist_ok=True)

    # 같은 (단체, 규정, 조항번호)가 4건인 문서 + 과거판/최신판 2개 판본 + 긴 본문(40,000자)
    docs = [
        {
            "org_name": "대한테스트협회",
            "doc_type": "테스트규정",
            "effective_date": "20220330",
            "source_file": "대한테스트협회_테스트규정_20220330.pdf",
            "file_format": "pdf",
            "article_count": 1,
            "annex_count": 0,
            "chunks": [
                {
                    "chunk_type": "article",
                    "article_num": "제9조",
                    "article_title": "임명방법",
                    "chapter": "제2장",
                    "content": "제9조(임명방법) 과거판 위원 임명방법에 관한 규정이다.",
                    "has_table": False,
                }
            ],
        },
        {
            "org_name": "대한테스트협회",
            "doc_type": "테스트규정",
            "effective_date": "20260522",
            "source_file": "대한테스트협회_테스트규정_20260522.pdf",
            "file_format": "pdf",
            "article_count": 6,
            "annex_count": 0,
            "chunks": [
                {
                    "chunk_type": "article",
                    "article_num": "제9조",
                    "article_title": "의사정족수",
                    "chapter": "제2장",
                    "content": "제9조(의사정족수) 최신판 의사정족수에 관한 규정이다.",
                    "has_table": False,
                },
                {
                    "chunk_type": "article",
                    "article_num": "제31조",
                    "article_title": "1항",
                    "chapter": "제3장",
                    "content": "제31조 1항 기본 규칙.",
                    "has_table": False,
                },
                {
                    "chunk_type": "article",
                    "article_num": "제31조",
                    "article_title": "2항",
                    "chapter": "제3장",
                    "content": "제31조 2항 진행 규칙.",
                    "has_table": False,
                },
                {
                    "chunk_type": "article",
                    "article_num": "제31조",
                    "article_title": "3항",
                    "chapter": "제3장",
                    "content": "제31조 3항 판정 규칙.",
                    "has_table": False,
                },
                {
                    "chunk_type": "article",
                    "article_num": "제31조",
                    "article_title": "4항 교체",
                    "chapter": "제3장",
                    "content": "제31조 4항 선수 교체 절차는 경기 시작 30분 전에 신고한다.",
                    "has_table": False,
                },
                {
                    "chunk_type": "article",
                    "article_num": "제50조",
                    "article_title": "장문규정",
                    "chapter": "제4장",
                    "content": ("앞부분 내용입니다. " * 2200)
                    + "\n핵심문구_후반부_특수규정: 선수 교체는 3회까지 허용한다.\n"
                    + ("뒷부분 내용입니다. " * 1000),
                    "has_table": False,
                },
            ],
        },
        {
            "org_name": "대한장애인테스트협회",
            "doc_type": "스포츠공정위원회규정",
            "effective_date": "20260101",
            "source_file": "대한장애인테스트협회_스포츠공정위원회규정_20260101.pdf",
            "file_format": "pdf",
            "article_count": 1,
            "annex_count": 0,
            "chunks": [
                {
                    "chunk_type": "article",
                    "article_num": "제20조",
                    "article_title": "징계",
                    "chapter": "제3장",
                    "content": "제20조(징계) 장애인테스트협회 징계 기준이다.",
                    "has_table": False,
                }
            ],
        },
        {
            "org_name": "국제축구평의회(IFAB)",
            "doc_type": "LawsOfTheGame",
            "effective_date": "20250701",
            "source_file": "국제축구평의회(IFAB)_LawsOfTheGame_20250701.pdf",
            "file_format": "pdf",
            "article_count": 1,
            "annex_count": 0,
            "chunks": [
                {
                    "chunk_type": "article",
                    "article_num": "Law 11",
                    "article_title": "Offside",
                    "chapter": "Laws",
                    "content": "Law 11 Offside: A player is in an offside position.",
                    "has_table": False,
                }
            ],
        },
    ]
    for idx, d in enumerate(docs):
        (parsed_dir / f"doc_{idx}.json").write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")

    db_path = tmp_path / "test.db"
    db_builder.build_database(parsed_json_dir=parsed_dir, db_path=db_path)

    if not with_evidence_id:
        conn = sqlite3.connect(str(db_path))
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(articles)").fetchall()]
            if "evidence_id" in cols:
                conn.execute("DROP INDEX IF EXISTS idx_articles_evidence_id")
                conn.execute("ALTER TABLE articles DROP COLUMN evidence_id")
                conn.commit()
        finally:
            conn.close()

    return db_path


def test_evidence_id_direct_mismatch_and_stale(tmp_path):
    db_path = _make_sample_db(tmp_path, with_evidence_id=True)

    # 1) 검색 결과에 evidence_id 포함 & 1위 안내가 evidence_id 전달
    hit = svc.svc_search_regulations("선수 교체", org_name="대한테스트협회", limit=2, db_path=db_path)
    assert not hit.is_error
    assert "evidence_id" in hit.text
    tool_name, args = parse_first_hint_call(hit.text)
    assert tool_name == "get_exact_article"
    assert "evidence_id" in args and len(args["evidence_id"]) == 16

    # 2) evidence_id만으로 조회 (나머지 인자 생략)
    direct = svc.svc_get_exact_article(evidence_id=args["evidence_id"], db_path=db_path)
    assert not direct.is_error
    assert "제31조 4항 선수 교체" in direct.text

    # 3) evidence_id와 함께 준 단체/규정/조항이 다르면 오류
    mismatch = svc.svc_get_exact_article(
        org_name="대한장애인테스트협회",
        evidence_id=args["evidence_id"],
        db_path=db_path,
    )
    assert mismatch.is_error
    assert mismatch.error_code == "INVALID_INPUT"

    # 4) DB에 없는 evidence_id -> [STALE_REFERENCE]
    stale = svc.svc_get_exact_article(evidence_id="deadbeefcafebabe", db_path=db_path)
    assert stale.is_error
    assert stale.error_code == "STALE_REFERENCE"
    assert "[STALE_REFERENCE]" in stale.text


def test_ambiguous_article_candidates_and_around_window(tmp_path):
    db_path = _make_sample_db(tmp_path, with_evidence_id=True)

    # 같은 판본에 4건인 제31조를 번호만으로 조회 -> [AMBIGUOUS] + 후보 목록(evidence_id 포함)
    amb = svc.svc_get_exact_article(
        org_name="대한테스트협회",
        doc_type="테스트규정",
        article_num="제31조",
        db_path=db_path,
    )
    assert amb.is_error
    assert amb.error_code == "AMBIGUOUS"
    assert "evidence_id" in amb.text
    assert "4항 교체" in amb.text

    # 판본이 다른 제9조를 only_latest=False로 번호만 조회 -> [AMBIGUOUS]
    diff_ed = svc.svc_get_exact_article(
        org_name="대한테스트협회",
        doc_type="테스트규정",
        article_num="제9조",
        only_latest=False,
        db_path=db_path,
    )
    assert diff_ed.is_error
    assert diff_ed.error_code == "AMBIGUOUS"
    assert "20220330" in diff_ed.text and "20260522" in diff_ed.text

    # 30,000자 초과 본문에서 around로 후반부 문구 조회
    hit_long = svc.svc_search_regulations(
        "핵심문구_후반부_특수규정", org_name="대한테스트협회", limit=1, db_path=db_path
    )
    assert not hit_long.is_error
    _, args = parse_first_hint_call(hit_long.text)
    full_res = svc.svc_get_exact_article(**{**args, "full": True}, db_path=db_path)
    assert not full_res.is_error
    assert "핵심문구_후반부_특수규정" in full_res.text


def test_case_insensitive_english_article_num(tmp_path):
    db_path = _make_sample_db(tmp_path, with_evidence_id=True)
    res = svc.svc_get_exact_article(
        org_name="IFAB",
        doc_type="LawsOfTheGame",
        article_num="law 11",
        db_path=db_path,
    )
    assert not res.is_error
    assert "offside position" in res.text


def test_legacy_db_without_evidence_id_column(tmp_path):
    db_path = _make_sample_db(tmp_path, with_evidence_id=False)
    hit = svc.svc_search_regulations("의사정족수", org_name="대한테스트협회", limit=1, db_path=db_path)
    assert not hit.is_error
    assert "의사정족수" in hit.text
    res = svc.svc_get_exact_article(
        org_name="대한테스트협회",
        doc_type="테스트규정",
        article_num="제9조",
        db_path=db_path,
    )
    assert not res.is_error
    assert "의사정족수" in res.text


# ---------------------------------------------------------------------------
# 3. R03: compare_provisions 단체 확정·모호·공백·없는 단체·제목에 실제 단체명
# ---------------------------------------------------------------------------
def test_compare_provisions_ambiguous_blank_and_exact():
    # "볼링"은 대한볼링협회 + 대한장애인볼링협회(및 국제볼링연맹) 중 모호 -> [AMBIGUOUS_ORG]
    res_amb = svc.svc_compare_provisions(topic="징계", org_list=["축구", "볼링"])
    assert not res_amb.is_error
    assert "[AMBIGUOUS_ORG]" in res_amb.text
    assert "대한볼링협회" in res_amb.text and "대한장애인볼링협회" in res_amb.text
    assert "대한축구협회" in res_amb.text

    # 정식 이름 지정 시 해당 단체 결과만 반환
    res_exact = svc.svc_compare_provisions(topic="징계", org_list=["대한볼링협회"])
    assert not res_exact.is_error
    assert "대한볼링협회" in res_exact.text
    assert "대한장애인볼링협회" not in res_exact.text

    # 공백 항목 거부 -> INVALID_INPUT
    res_blank = svc.svc_compare_provisions(topic="징계", org_list=["대한축구협회", "   "])
    assert res_blank.is_error
    assert res_blank.error_code == "INVALID_INPUT"

    # 없는 단체 + 정상 단체 혼합 시 누락 목록 명시
    res_partial = svc.svc_compare_provisions(topic="징계", org_list=["대한축구협회", "없는가상협회XYZ"])
    assert not res_partial.is_error
    assert "[NOT_FOUND]" in res_partial.text
    assert "없는가상협회XYZ" in res_partial.text


# ---------------------------------------------------------------------------
# 4. R10: 평가 하네스가 다른 조항 반환 대조군을 실패로 감지하는지 검증
# ---------------------------------------------------------------------------
def test_eval_harness_detects_wrong_article_control():
    """2단계 get_exact_article이 다른 조항을 돌려주면 평가 하네스가 실패해야 한다."""
    original_call = mcp_server.svc_get_exact_article

    def _sabotaged_get_exact_article(*args, **kwargs):
        return svc.ServiceResult(
            text="## [대한검도회] 엉뚱한규정 (20200101) - 제999조\n<data>\n전혀 다른 조항 본문입니다. 길이 20자 초과.\n</data>",
            is_error=False,
        )

    with patch.object(mcp_server, "svc_get_exact_article", side_effect=_sabotaged_get_exact_article):
        report = asyncio.run(run_deterministic_eval())

    assert report["eval"]["passed"] < report["eval"]["total"]
    # chain_02_search_to_exact는 반드시 실패해야 함
    case_map = {c["id"]: c for c in report["eval"]["cases"]}
    assert case_map["chain_02_search_to_exact"]["passed"] is False
    assert original_call is not None
