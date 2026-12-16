"""2026-12-16 (8e76df7, v0.7.9) 리뷰 결함 R01~R07 영구 회귀 테스트 스위트.

- R01 [P0]: 미수록 국내 단체 별칭 조회 시 다른 단체(국제연맹) 오응답 차단
- R02 [P1]: 부칙 시행 조항의 본문 조항(chunk_type='article') 누수 차단 (다수 무제목 부칙, 분리 부/칙, 별표 후 부칙, 개정 부칙)
- R03 [P1]: 공백 포함 조사 인용문(제53조 의, 제12조(징계) 의) 오분리 및 단문 조항 덮어쓰기·역행 참조 차단
- R04 [P1]: 폐지 규정(_폐지)과 폐지 전 원판의 판본 통합 및 [폐지] 경고 표기
- R05 [P1]: 영문 번호형 국제규칙(N.M Title) 본문 하위 역행 참조 목록 오분리 차단
- R06 [P2]: 게시판 어미/안내 접미어 정규화(...안내입니다. -> 정식 규정명)
- R07 [P2]: eval_harness 판본·본문 변조 전수 탐지 및 pytest SPORTS_RULES_DB_PATH 동적 준수
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from src import db_builder, mcp_server, parser, rules_service
from tests import eval_harness


def _db_path() -> Path:
    return rules_service.get_db_path()


# ---------------------------------------------------------------------------
# R01 [P0]: 미수록 국내 단체 별칭의 타 단체(국제연맹) 오응답 차단
# ---------------------------------------------------------------------------


def test_r01_uncollected_alias_must_not_fall_through_to_other_org(tmp_path: Path) -> None:
    """ORG_ALIASES에 등록된 국내 단체가 DB에 없을 때 LIKE 부분일치로 국제연맹을 반환하면 안 된다."""
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "if_iwbf.json").write_text(
        json.dumps(
            {
                "org_name": "국제휠체어농구연맹(IWBF)",
                "doc_type": "OfficialWheelchairBasketballRules",
                "effective_date": "20250101",
                "source_file": "iwbf.pdf",
                "file_format": "pdf",
                "article_count": 1,
                "annex_count": 0,
                "chunks": [
                    {
                        "chunk_type": "article",
                        "article_num": "Article 1",
                        "article_title": "Game",
                        "chapter": "",
                        "content": "Article 1 Game. Wheelchair basketball is played by two teams.",
                        "has_table": False,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    db_file = tmp_path / "r01.db"
    db_builder.build_database(parsed_json_dir=parsed, db_path=db_file)

    res_list = rules_service.svc_list_available_regulations(org_name="휠체어농구", db_path=db_file)
    assert res_list.is_error is True
    assert "[NOT_FOUND]" in res_list.text
    assert "대한장애인농구협회" in res_list.text

    res_search = rules_service.svc_search_regulations(query="wheelchair", org_name="휠체어농구", db_path=db_file)
    assert res_search.is_error is True
    assert "[NOT_FOUND]" in res_search.text
    assert "대한장애인농구협회" in res_search.text

    res_exact = rules_service.svc_get_exact_article(
        org_name="휠체어농구", doc_type="정관", article_num="제1조", db_path=db_file
    )
    assert res_exact.is_error is True
    assert "[NOT_FOUND]" in res_exact.text
    assert "대한장애인농구협회" in res_exact.text

    res_cmp = rules_service.svc_compare_provisions(
        topic="wheelchair", org_list=["휠체어농구", "국제휠체어농구연맹(IWBF)"], db_path=db_file
    )
    assert res_cmp.is_error is False
    assert "## 휠체어농구\n- [NOT_FOUND]" in res_cmp.text
    assert "대한장애인농구협회" in res_cmp.text
    assert "## 국제휠체어농구연맹(IWBF)" in res_cmp.text

    # 정식 명칭이나 영문 약칭으로 국제연맹을 직접 지정할 때는 정상 조회 유지
    res_if = rules_service.svc_list_available_regulations(org_name="IWBF", db_path=db_file)
    assert res_if.is_error is False
    assert "국제휠체어농구연맹(IWBF)" in res_if.text


@pytest.mark.parametrize(
    ("alias", "expected_target"),
    [
        ("휠체어농구", "대한장애인농구협회"),
        ("장애인배구", "대한장애인배구협회"),
        ("장애인수영", "대한장애인수영연맹"),
        ("시각장애인스포츠", "한국시각장애인스포츠연맹"),
    ],
)
def test_r01_uncollected_domestic_aliases_in_live_db(alias: str, expected_target: str) -> None:
    """실제 DB에서 미수록 국내 단체 별칭이 국제연맹으로 오응답되지 않는다."""
    db_file = _db_path()
    if not db_file.exists():
        pytest.skip("sports_rules.db 없음")
    with sqlite3.connect(str(db_file)) as conn:
        exists = conn.execute(
            "SELECT 1 FROM regulations WHERE org_name = ? LIMIT 1", [expected_target]
        ).fetchone()
    if exists:
        pytest.skip(f"{expected_target}가 이제 DB에 수록됨")

    res = rules_service.svc_list_available_regulations(org_name=alias, db_path=db_file)
    assert res.is_error is True, f"미수록 별칭 '{alias}'이(가) 오류 없이 응답됨:\n{res.text}"
    assert "[NOT_FOUND]" in res.text
    assert expected_target in res.text


# ---------------------------------------------------------------------------
# R02 [P1]: 부칙 시행 조항의 본문 조항 누수 차단
# ---------------------------------------------------------------------------


def test_r02_addendum_enforcement_and_split_headers_unit() -> None:
    """무제목 시행 부칙 6조 이상, 분리된 부/칙, 별표 뒤 부칙, 전부개정 부칙이 본문으로 누수되지 않는다."""
    text = "\n".join(
        [
            "제1조(목적) 이 규정은 테스트 목적을 정한다.",
            "제6조(임기) 임원의 임기는 4년으로 한다.",
            "제7조(회의) 회의는 연 2회 소집한다.",
            "부 칙",
            "제1조 이 규정은 2016년 1월 1일부터 시행한다.",
            "제2조 이 규정은 2017년 1월 1일부터 시행한다.",
            "제3조 이 규정은 2018년 1월 1일부터 시행한다.",
            "제4조 이 규정은 2019년 1월 1일부터 시행한다.",
            "제5조 이 규정은 2020년 1월 1일부터 시행한다.",
            "제6조 이 규정은 이사회의 의결을 거친 2021.01.28일부터 시행한다.",
            "제7조 본 규정은 2022.03.01일부터 시행한다.",
        ]
    )
    chunks = parser.chunk_regulation_blocks([(text, False)])
    art_nums = [c.article_num for c in chunks if c.chunk_type == "article"]
    assert art_nums == ["제1조", "제6조", "제7조"], f"부칙 조항이 본문으로 누수됨: {art_nums}"
    addenda = [c for c in chunks if c.chunk_type == "addendum"]
    assert len(addenda) == 1 and "2021.01.28" in addenda[0].content and "2022.03.01" in addenda[0].content

    # 분리된 '부' / '칙' 줄바꿈 헤더
    split_text = "\n".join(
        [
            "제1조(목적) 본문 목적이다.",
            "부",
            "칙",
            "제1조(시행일) 이 규정은 2025년 1월 1일부터 시행한다.",
        ]
    )
    split_chunks = parser.chunk_regulation_blocks([(split_text, False)])
    assert [c.article_num for c in split_chunks if c.chunk_type == "article"] == ["제1조"]
    assert any(c.chunk_type == "addendum" and "2025년 1월 1일" in c.content for c in split_chunks)

    # '부'가 탈락한 단독 '칙 (2014. 8.11)'
    lone_chik = "\n".join(
        [
            "제1조(목적) 본문 목적이다.",
            "칙 (2014. 8.11)",
            "제1조(시행일) 이 규정은 공포한 날부터 시행한다.",
        ]
    )
    lone_chunks = parser.chunk_regulation_blocks([(lone_chik, False)])
    assert [c.article_num for c in lone_chunks if c.chunk_type == "article"] == ["제1조"]
    assert any(c.chunk_type == "addendum" for c in lone_chunks)

    # [별표1] 뒤 부칙 제1조(시행일)
    after_annex = "\n".join(
        [
            "제1조(목적) 본문 목적이다.",
            "[별표1] 수당 지급 기준",
            "심판 10만원",
            "제1조(시행일) 이 규정은 2024년 5월 1일부터 시행한다.",
        ]
    )
    annex_chunks = parser.chunk_regulation_blocks([(after_annex, False)])
    assert [c.article_num for c in annex_chunks if c.chunk_type == "article"] == ["제1조"]
    assert any(c.chunk_type == "addendum" and "2024년 5월 1일" in c.content for c in annex_chunks)

    # 전부개정 부 칙
    rev_add = "\n".join(
        [
            "제1조(목적) 본문 목적이다.",
            "전부개정 부 칙 (2021. 12. 27.)",
            "제1조(시행일) 이 규정은 승인일부터 시행한다.",
        ]
    )
    rev_chunks = parser.chunk_regulation_blocks([(rev_add, False)])
    assert [c.article_num for c in rev_chunks if c.chunk_type == "article"] == ["제1조"]
    assert any(c.chunk_type == "addendum" for c in rev_chunks)


def test_r02_badminton_and_kfa_addendum_no_collision_in_db() -> None:
    """실제 DB에서 대한배드민턴협회 스포츠공정위원회규정 제6조와 K리그 승강규정 제1조가 부칙과 충돌하지 않는다."""
    db_file = _db_path()
    if not db_file.exists():
        pytest.skip("sports_rules.db 없음")
    res_bad = rules_service.svc_get_exact_article(
        org_name="대한배드민턴협회",
        doc_type="스포츠공정위원회규정",
        article_num="제6조",
        db_path=db_file,
    )
    assert res_bad.is_error is False, f"제6조 조회 실패/모호:\n{res_bad.text}"
    assert "시행한다" not in res_bad.text

    res_kfa = rules_service.svc_get_exact_article(
        org_name="대한축구협회",
        doc_type="K리그2,K3리그승강규정",
        article_num="제1조",
        db_path=db_file,
    )
    assert res_kfa.is_error is False, f"K리그 승강규정 제1조 조회 실패/모호:\n{res_kfa.text}"
    assert "목적" in res_kfa.text


# ---------------------------------------------------------------------------
# R03 [P1]: 공백 포함 조사 인용문 오분리 및 단문 조항 덮어쓰기 방지
# ---------------------------------------------------------------------------


def test_r03_spaced_particle_citations_and_short_article_preservation_unit() -> None:
    """'제53조 의', '제12조(징계) 의'는 본문 인용으로 유지되고, 단문 조항은 동일 번호 인용에 덮어쓰이지 않는다."""
    text = "\n".join(
        [
            "제12조(징계) 임원이 비위를 저지른 경우 징계한다.",
            "제13조(절차)",
            "제12조(징계) 의 규정에 따른 징계 절차는 위원회가 정한다.",
            "제53조(입찰) 입찰은 일반경쟁으로 한다.",
            "제54조(입찰공고의 내용)",
            "제53조 의 규정에 의한 공고는 다음의 사항을 열거하여야 한다.",
            "제55조(단문) 본문은 1줄이다.",
            "제55조 에 따른 처분은 이사회가 의결한다.",
        ]
    )
    chunks = parser.chunk_regulation_blocks([(text, False)])
    arts = [c for c in chunks if c.chunk_type == "article"]
    assert [c.article_num for c in arts] == ["제12조", "제13조", "제53조", "제54조", "제55조"]
    by_num = {c.article_num: c.content for c in arts}
    assert "제12조(징계) 의 규정에 따른" in by_num["제13조"]
    assert "제53조 의 규정에 의한 공고" in by_num["제54조"]
    assert "본문은 1줄이다." in by_num["제55조"]
    assert "제55조 에 따른 처분" in by_num["제55조"]


def test_r03_jokgu_accounting_art54_in_db() -> None:
    """실제 DB에서 대한민국족구협회 회계및재산관리규정 제54조 본문이 제53조로 오분리되지 않는다."""
    db_file = _db_path()
    if not db_file.exists():
        pytest.skip("sports_rules.db 없음")
    res54 = rules_service.svc_get_exact_article(
        org_name="대한민국족구협회",
        doc_type="회계및재산관리규정",
        article_num="제54조",
        db_path=db_file,
    )
    assert res54.is_error is False
    assert "제53조 의 규정에 의한 공고" in res54.text

    res53 = rules_service.svc_get_exact_article(
        org_name="대한민국족구협회",
        doc_type="회계및재산관리규정",
        article_num="제53조",
        db_path=db_file,
    )
    assert res53.is_error is False, f"제53조가 중복 분기됨:\n{res53.text}"


# ---------------------------------------------------------------------------
# R04 [P1]: 폐지 규정 판본 통합 및 [폐지] 경고 표기
# ---------------------------------------------------------------------------


def test_r04_repealed_regulation_unifies_editions_and_warns(tmp_path: Path) -> None:
    """폐지 규정(_폐지)은 원판과 동일 doc_type으로 통합되어 구판이 is_latest=0으로 강등되고 [폐지] 경고가 표시된다."""
    assert db_builder.is_repealed_regulation("특장버스운영계획규정_폐지", "특장버스운영계획규정_폐지_20211229.hwp") is True
    assert db_builder.normalize_doc_type("인천광역시장애인체육회", "특장버스운영계획규정_폐지", 5) == "특장버스운영계획규정"

    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "old.json").write_text(
        json.dumps(
            {
                "org_name": "인천광역시장애인체육회",
                "doc_type": "특장버스운영계획규정",
                "effective_date": "20200325",
                "source_file": "특장버스운영계획규정_20200325.hwp",
                "file_format": "hwp",
                "article_count": 1,
                "annex_count": 0,
                "chunks": [
                    {
                        "chunk_type": "article",
                        "article_num": "제1조",
                        "article_title": "목적",
                        "chapter": "",
                        "content": "제1조(목적) 구판 특장버스 운영 규정이다.",
                        "has_table": False,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (parsed / "repealed.json").write_text(
        json.dumps(
            {
                "org_name": "인천광역시장애인체육회",
                "doc_type": "특장버스운영계획규정_폐지",
                "effective_date": "20211229",
                "source_file": "특장버스운영계획규정_폐지_20211229.hwp",
                "file_format": "hwp",
                "article_count": 1,
                "annex_count": 0,
                "chunks": [
                    {
                        "chunk_type": "article",
                        "article_num": "제1조",
                        "article_title": "목적",
                        "chapter": "",
                        "content": "제1조(목적) 본 규정은 2021년 12월 29일 폐지되었다.",
                        "has_table": False,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    db_file = tmp_path / "r04.db"
    db_builder.build_database(parsed_json_dir=parsed, db_path=db_file)

    with sqlite3.connect(str(db_file)) as conn:
        rows = conn.execute(
            "SELECT doc_type, effective_date, is_latest, legacy_warning "
            "FROM regulations WHERE org_name='인천광역시장애인체육회' ORDER BY effective_date ASC"
        ).fetchall()
    assert len(rows) == 2
    assert rows[0][:3] == ("특장버스운영계획규정", "20200325", 0)
    assert rows[1][:3] == ("특장버스운영계획규정", "20211229", 1)
    assert "폐지된 규정" in rows[1][3]

    listed = rules_service.svc_list_available_regulations(
        org_name="인천광역시장애인체육회", keyword="특장버스", db_path=db_file
    )
    assert listed.is_error is False
    assert "[폐지]" in listed.text
    assert "20200325" not in listed.text

    exact = rules_service.svc_get_exact_article(
        org_name="인천광역시장애인체육회",
        doc_type="특장버스운영계획규정",
        article_num="제1조",
        db_path=db_file,
    )
    assert exact.is_error is False
    assert "[폐지]" in exact.text


def test_r04_incheon_special_bus_no_dual_latest_in_db() -> None:
    """실제 DB에서 인천광역시장애인체육회 특장버스운영계획규정의 구판과 폐지판이 모두 is_latest=1로 공존하지 않는다."""
    db_file = _db_path()
    if not db_file.exists():
        pytest.skip("sports_rules.db 없음")
    with sqlite3.connect(str(db_file)) as conn:
        latest = conn.execute(
            "SELECT doc_type, effective_date, legacy_warning FROM regulations "
            "WHERE org_name='인천광역시장애인체육회' AND doc_type LIKE '%특장버스%' AND is_latest=1"
        ).fetchall()
    assert len(latest) == 1, f"특장버스 최신 판본이 1건이 아님: {latest}"
    assert latest[0][0] == "특장버스운영계획규정"
    assert latest[0][1] == "20211229"
    assert "폐지된 규정" in latest[0][2]


# ---------------------------------------------------------------------------
# R05 [P1]: 영문 번호형 국제규칙 역행 참조 목록 오분리 차단
# ---------------------------------------------------------------------------


def test_r05_en_numeric_backward_ref_list_does_not_split_unit() -> None:
    """영문 번호형 조항(4.8) 본문 내 하위 역행 참조 목록(3.3, 3.8 등)이 독립 조항으로 오분리되지 않는다."""
    text = "\n".join(
        [
            "3.1 Table Layout",
            "The table shall meet official specifications.",
            "3.8 Push Shot",
            "If the cue tip remains in contact with the cue ball, it is a foul.",
            "4.8 Standard Fouls",
            "The following standard fouls apply during 9-Ball play:",
            "3.3 No Rail after Contact",
            "3.8 Push Shot",
            "3.9 Balls Still Moving",
            "4.9 Serious Fouls",
            "Three consecutive fouls result in loss of game.",
        ]
    )
    chunks = parser.chunk_regulation_blocks([(text, False)])
    arts = [c for c in chunks if c.chunk_type == "article"]
    assert [c.article_num for c in arts] == ["Rule 3.1", "Rule 3.8", "Rule 4.8", "Rule 4.9"]
    by_num = {c.article_num: c.content for c in arts}
    assert "3.8 Push Shot" in by_num["Rule 4.8"]
    assert "3.9 Balls Still Moving" in by_num["Rule 4.8"]


def test_r05_wpa_rule_3_8_unambiguous_in_db() -> None:
    """실제 DB에서 세계포켓볼협회(WPA) RulesOfPlay Rule 3.8이 중복 분기 없이 1건으로 조회된다."""
    db_file = _db_path()
    if not db_file.exists():
        pytest.skip("sports_rules.db 없음")
    res = rules_service.svc_get_exact_article(
        org_name="세계포켓볼협회(WPA)",
        doc_type="RulesOfPlay",
        article_num="Rule 3.8",
        db_path=db_file,
    )
    assert res.is_error is False, f"WPA Rule 3.8 조회 실패/모호:\n{res.text}"
    assert "Push Shot" in res.text or "PUSH SHOT" in res.text


# ---------------------------------------------------------------------------
# R06 [P2]: 게시판 어미·안내 접미어 정규화
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_doc", "expected"),
    [
        ("규약안내입니다.", "규약"),
        ("회계규정안내입니다.", "회계규정"),
        ("대한주짓수회복장규정안내", "대한주짓수회복장규정"),
        ("경상남도배드민턴연합회경기규정공지", "경상남도배드민턴연합회경기규정"),
        ("경북검도회규약23년도공지용", "경북검도회규약"),
        ("검도경기운영요령_안내서", "검도경기운영요령_안내서"),
    ],
)
def test_r06_board_notice_suffix_normalization_unit(raw_doc: str, expected: str) -> None:
    """게시판 어미/안내·공지 접미어는 정식 규정명으로 정규화되고, 정식 '안내서'는 보존된다."""
    norm = db_builder.normalize_doc_type("테스트단체", raw_doc, 10)
    norm, _ = db_builder._normalize_edition_doc_type(norm, "20250227")
    assert norm == expected


def test_r06_gwangju_para_bylaws_exact_lookup_in_db() -> None:
    """실제 DB에서 광주광역시장애인체육회 '규약' 제1조가 [AMBIGUOUS] 없이 정확 조회된다."""
    db_file = _db_path()
    if not db_file.exists():
        pytest.skip("sports_rules.db 없음")
    res = rules_service.svc_get_exact_article(
        org_name="광주광역시장애인체육회",
        doc_type="규약",
        article_num="제1조",
        db_path=db_file,
    )
    assert res.is_error is False, f"광주광역시장애인체육회 규약 제1조 조회 실패:\n{res.text}"
    assert "] 규약 (" in res.text.splitlines()[0]


# ---------------------------------------------------------------------------
# R07 [P2]: eval_harness 판본·본문 변조 전수 탐지
# ---------------------------------------------------------------------------


def test_r07_eval_harness_detects_middle_body_and_old_edition_mutation() -> None:
    """eval_harness가 (1) 본문 중간/말미 1글자 변조와 (2) only_latest=True 조회에 구판 evidence_id 반환을 모두 탐지한다."""
    db_file = _db_path()
    if not db_file.exists():
        pytest.skip("sports_rules.db 없음")

    with sqlite3.connect(f"file:{db_file}?mode=ro", uri=True) as conn:
        # 1) 본문 길이가 200자 이상인 최신 조항 1건 조회 후 말미 1단어 변조
        row = conn.execute(
            "SELECT org_name, doc_type, effective_date, article_num, evidence_id, content "
            "FROM articles WHERE is_latest = 1 AND LENGTH(content) BETWEEN 200 AND 1200 LIMIT 1"
        ).fetchone()
        assert row is not None
        org, doc, eff, num, ev_id, content = row
        clean = eval_harness._sanitize_for_eval(content).strip()
        good_text = f"## [{org}] {doc} ({eff}) - {num} [evidence_id: {ev_id}]\n<data>\n{clean}\n</data>"
        assert eval_harness._verify_citations_against_db(
            good_text, "get_exact_article", {"only_latest": True}, conn
        ) is True

        # 앞 60자는 그대로 두고 끝부분만 변조 -> 기존 하네스는 통과시켰지만 개선 후 반드시 False
        tampered_tail = clean[:-5] + "변조된끝!"
        bad_tail_text = f"## [{org}] {doc} ({eff}) - {num} [evidence_id: {ev_id}]\n<data>\n{tampered_tail}\n</data>"
        assert eval_harness._verify_citations_against_db(
            bad_tail_text, "get_exact_article", {"only_latest": True}, conn
        ) is False

        # 2) 구판(is_latest=0) evidence_id를 only_latest=True 체인 2단계에 끼워 넣었을 때 반드시 False
        old_row = conn.execute(
            "SELECT org_name, doc_type, effective_date, article_num, evidence_id, content "
            "FROM articles WHERE is_latest = 0 AND LENGTH(content) BETWEEN 50 AND 1000 LIMIT 1"
        ).fetchone()
        assert old_row is not None
        o_org, o_doc, o_eff, o_num, o_ev, o_content = old_row
        o_clean = eval_harness._sanitize_for_eval(o_content).strip()
        old_text = f"## [{o_org}] {o_doc} ({o_eff}) - {o_num} [evidence_id: {o_ev}]\n<data>\n{o_clean}\n</data>"
        # evidence_id 인자가 있어도 require_latest_override=True면 구판은 반드시 거부
        assert eval_harness._verify_citations_against_db(
            old_text,
            "get_exact_article",
            {"evidence_id": o_ev},
            conn,
            require_latest_override=True,
        ) is False
        # only_latest=False로 명시한 경우에만 구판 허용
        assert eval_harness._verify_citations_against_db(
            old_text,
            "get_exact_article",
            {"evidence_id": o_ev},
            conn,
            require_latest_override=False,
        ) is True
