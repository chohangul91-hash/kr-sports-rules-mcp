"""v0.6.1(d55df26) 리뷰 회귀 테스트 (R01~R13)."""

from __future__ import annotations

import gzip
import json
import os
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from src import db_builder, mcp_server, parser, rules_service as svc
from tests.eval_harness import parse_first_hint_call


def _make_pdf(path: Path, items: list[tuple[int, int, str]], width: int = 595, height: int = 842) -> None:
    body = "".join(f"BT /F1 9 Tf {x} {y} Td ({t}) Tj ET\n" for x, y, t in items).encode()
    objs = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 {width} {height}]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>".encode(),
        b"<</Length %d>>\nstream\n%s\nendstream" % (len(body), body),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offs)
    path.write_bytes(out + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref)


def test_r01_bitmap_body_pdf_articles_have_body_text() -> None:
    """R01: 대한민국농구협회·대한유도회·대한씨름협회 정관 조항은 제목만이 아니라 실제 본문을 포함해야 한다."""
    r_kba = svc.svc_get_exact_article("대한민국농구협회", "정관", "제4조", full=True)
    assert not r_kba.is_error
    assert len(r_kba.text) > 200 and "1." in r_kba.text

    r_kja = svc.svc_get_exact_article("대한유도회", "정관", "제1조", full=True)
    assert not r_kja.is_error and len(r_kja.text) > 120

    r_ssa = svc.svc_get_exact_article("대한씨름협회", "정관", "제1조", full=True)
    assert not r_ssa.is_error and len(r_ssa.text) > 120


def test_r02_three_column_pdf_articles_are_not_interleaved() -> None:
    """R02-A: 3단 편집 PDF(대한하키협회 여비규정·대한레슬링협회 사무관리내규)는 조항이 섞이거나 누락되지 않아야 한다."""
    r_h3 = svc.svc_get_exact_article("대한하키협회", "여비규정", "제3조", full=True)
    assert not r_h3.is_error
    assert "제7조" not in r_h3.text

    r_h7 = svc.svc_get_exact_article("대한하키협회", "여비규정", "제7조", full=True)
    assert not r_h7.is_error

    r_w1 = svc.svc_get_exact_article("대한레슬링협회", "사무관리내규", "제1조", full=True)
    assert not r_w1.is_error
    assert "제3조" not in r_w1.text and "제7조" not in r_w1.text


def test_r02_one_column_portrait_spaced_heading_is_not_split() -> None:
    """R02-B: 1단 세로 PDF의 자간 제목('부   칙')은 2단으로 오분할되지 않아야 한다."""
    # 합성 워드 목록으로 _detect_column_gutters 직접 검증 (raw_docs 유무와 독립)
    words: list[dict[str, object]] = []
    for idx in range(6):
        y = 100.0 + idx * 90.0
        words.extend([
            {"text": "부", "x0": 242.6, "x1": 253.7, "top": y, "bottom": y + 10.0},
            {"text": "칙", "x0": 275.5, "x1": 286.6, "top": y, "bottom": y + 10.0},
            {"text": "<2021.", "x0": 292.1, "x1": 330.0, "top": y, "bottom": y + 10.0},
            {"text": "2.23>", "x0": 335.5, "x1": 366.8, "top": y, "bottom": y + 10.0},
            {"text": f"제1조(시행일)", "x0": 56.6, "x1": 128.7, "top": y + 20.0, "bottom": y + 30.0},
        ])
    assert parser._detect_column_gutters(words, 595.3, []) == []

    # 로컬 raw_docs가 있으면 실제 파일도 함께 확인
    pdf_path = Path("raw_docs/대한근대5종연맹_선수위원회규정_20210827.pdf")
    if pdf_path.exists():
        blocks = parser.extract_blocks_from_pdf(pdf_path)
        assert not any(t.strip() == "부" for t, _ in blocks)
        assert any("부" in t and "칙" in t for t, _ in blocks)


def test_r02_two_column_mid_page_spanning_heading_keeps_y_order(tmp_path: Path) -> None:
    """R02-C: 2단 페이지 중간에 위치한 전폭 제목은 쪽 맨 끝으로 밀리지 않고 원래 Y 위치에 남아야 한다."""
    items: list[tuple[int, int, str]] = []
    for i in range(6):
        items.append((50, 760 - i * 18, f"Article 1 upper left column line {i} text"))
        items.append((330, 760 - i * 18, f"Article 2 upper right column line {i} text"))
    items.append((120, 580, "CHAPTER 2 MID-PAGE SPANNING HEADING ACROSS BOTH COLUMNS"))
    for i in range(6):
        items.append((50, 520 - i * 18, f"Article 3 lower left column line {i} text"))
        items.append((330, 520 - i * 18, f"Article 4 lower right column line {i} text"))
    pdf_file = tmp_path / "mid_span.pdf"
    _make_pdf(pdf_file, items, width=595, height=842)
    lines = [t for t, _ in parser.extract_blocks_from_pdf(pdf_file)]
    span_idx = next(i for i, t in enumerate(lines) if "MID-PAGE SPANNING HEADING" in t)
    lower_first_idx = next(i for i, t in enumerate(lines) if "Article 3 lower left" in t)
    assert span_idx < lower_first_idx, f"중간 전폭 제목이 하단 본문 뒤로 밀렸습니다: span={span_idx}, lower={lower_first_idx}"


def test_r03_toc_without_dots_does_not_hijack_articles() -> None:
    """R03-A: 점선 없는 목차 줄이 실제 조항 번호를 가로채 1줄짜리 목차만 반환하지 않아야 한다."""
    # 단위 테스트: 점선 없는 목차 3줄 이상 + 본문
    synthetic_blocks = [
        ("목차", False),
        ("제1조 목적 1", False),
        ("제2조 정의 2", False),
        ("제3조 적용범위 3", False),
        ("제1조(목적) 이 규정은 실제 본문 조항이다.", False),
    ]
    syn_chunks = parser.chunk_regulation_blocks(synthetic_blocks)
    j1_chunks = [c for c in syn_chunks if c.article_num == "제1조"]
    assert len(j1_chunks) == 1 and "실제 본문 조항" in j1_chunks[0].content

    # 실제 DB: 대한축구협회 축구경기규칙 제11조 및 ITF RulesOfTennis Rule 1
    r_kfa = svc.svc_get_exact_article("대한축구협회", "축구경기규칙", "제11조", full=True)
    assert not r_kfa.is_error
    assert len(r_kfa.text) > 300 and "오프사이드 위치" in r_kfa.text

    r_itf = svc.svc_get_exact_article("국제테니스연맹(ITF)", "RulesOfTennis", "Rule 1", full=True)
    assert not r_itf.is_error
    assert len(r_itf.text) > 300 and "rectangle" in r_itf.text.lower()


def test_r03_korean_inline_citation_with_title_not_split() -> None:
    """R03-B: 괄호 제목 뒤에 조사가 바로 붙은 본문 인용 문장은 새 조항 헤더로 분리하지 않아야 한다."""
    assert parser._detect_chunk_header("제31조(이해충돌방지담당관의 지정)에 따라 이해충돌 방지 제도의 운영을 담당") is None
    assert parser._detect_chunk_header("제245조(공연음란)의 죄") is None
    # 중첩 괄호 정상 조항 제목은 유지되어야 함
    nested = parser._detect_chunk_header("제8조(대표(급)의 교육) ① 대표(급) 지도자 및 선수는...")
    assert nested == ("article", "제8조", "대표(급)의 교육")

    r_tri = svc.svc_get_exact_article("대한철인3종협회", "이해충돌방지제도운영지침", "제31조")
    assert r_tri.is_error and r_tri.error_code == "NOT_FOUND"


def test_r04_ambiguous_org_is_not_silently_mixed_or_picked() -> None:
    """R04: 모호한 단체명('볼링')은 search_regulations·get_exact_article에서도 [AMBIGUOUS_ORG]로 거부해야 한다."""
    r_exact = svc.svc_get_exact_article("볼링", "국가대표선발규정", "제1조")
    assert r_exact.is_error and r_exact.error_code == "AMBIGUOUS_ORG"
    assert "대한볼링협회" in r_exact.text and "대한장애인볼링협회" in r_exact.text

    r_search = svc.svc_search_regulations("징계", org_name="볼링", limit=5)
    assert r_search.is_error and r_search.error_code == "AMBIGUOUS_ORG"
    assert "대한볼링협회" in r_search.text and "대한장애인볼링협회" in r_search.text


def test_r05_ifab_laws_of_the_game_law_1_to_17_intact_in_db() -> None:
    """R05: 배포 DB의 IFAB LawsOfTheGame은 Law 1~17이 각각 1건씩 정확히 조회되어야 한다."""
    r11 = svc.svc_get_exact_article("국제축구평의회(IFAB)", "LawsOfTheGame", "Law 11")
    assert not r11.is_error, f"Law 11이 단일 조회되어야 합니다: {r11.text[:200]}"
    conn = sqlite3.connect(f"file:{svc.get_db_path()}?mode=ro", uri=True)
    try:
        counts = dict(
            conn.execute(
                "SELECT article_num, COUNT(*) FROM articles "
                "WHERE org_name='국제축구평의회(IFAB)' AND doc_type='LawsOfTheGame' AND is_latest=1 "
                "AND chunk_type='article' AND article_num LIKE 'Law %' GROUP BY article_num"
            ).fetchall()
        )
    finally:
        conn.close()
    assert counts == {f"Law {n}": 1 for n in range(1, 18)}


def test_r06_multi_row_truncation_hint_reaches_truncated_row() -> None:
    """R06-A: 2~3건 동시 반환 시 2번째 행이 생략되었다면 후속 안내가 생략된 행의 전문을 가리켜야 한다."""
    r1 = svc.svc_get_exact_article("국제근대5종연맹(UIPM)", "CompetitionRulesAndEquipmentRegulations", "Rule 1.11.1")
    assert not r1.is_error and "생략" in r1.text
    parsed = parse_first_hint_call(r1.text)
    assert parsed is not None and parsed[0] == "get_exact_article"
    r2 = svc.svc_get_exact_article(**parsed[1])
    assert not r2.is_error and "생략" not in r2.text and len(r2.text) > 2000


def test_r06_list_old_edition_hint_preserves_listed_edition() -> None:
    """R06-B: only_latest=False 목록에서 구버전 행의 후속 안내는 그 구버전 판본을 조회해야 한다."""
    p1 = svc.svc_list_available_regulations(
        org_name="대한국학기공협회", keyword="국학기공대회규칙", only_latest=False, limit=1
    )
    assert not p1.is_error
    cur = re.search(r'cursor="([^"]+)"', p1.text).group(1)
    p2 = svc.svc_list_available_regulations(
        org_name="대한국학기공협회", keyword="국학기공대회규칙", only_latest=False, limit=1, cursor=cur
    )
    assert not p2.is_error and "20250702" in p2.text
    m = re.search(r"get_exact_article\((.*)\)\s*$", p2.text, re.MULTILINE)
    assert m is not None
    parsed = parse_first_hint_call(">>> 다음: get_exact_article(" + m.group(1) + ")")
    assert parsed is not None
    r2 = svc.svc_get_exact_article(**parsed[1])
    assert not r2.is_error and "(20250702)" in r2.text


def test_r06_compare_cross_lingual_hint_preserves_english_match() -> None:
    """R06-C: compare_provisions 한영 교차 검색의 후속 안내는 매칭된 영문 구간을 보존해야 한다."""
    r1 = svc.svc_compare_provisions(topic="평영", org_list=["국제패럴림픽위원회(IPC)"])
    assert not r1.is_error and "breaststroke" in r1.text.lower()
    parsed = parse_first_hint_call(r1.text)
    assert parsed is not None and parsed[0] == "get_exact_article"
    r2 = svc.svc_get_exact_article(**parsed[1])
    assert not r2.is_error and "breaststroke" in r2.text.lower()


def test_r07_query_as_of_activates_scheduled_edition_at_query_time(tmp_path: Path) -> None:
    """R07: 현행판+시행 예정본 DB를 예정일 이후 시점(as_of)으로 조회하면 새 시행판이 최신으로 반환되어야 한다."""
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    for fn, dt, body in [
        ("old.json", "20260101", "Article 1 old 2026 edition text."),
        ("new.json", "20270101", "Article 1 active 2027 edition text."),
    ]:
        (parsed / fn).write_text(
            json.dumps(
                {
                    "org_name": "세계반도핑기구(WADA)",
                    "doc_type": "Code",
                    "effective_date": dt,
                    "source_file": f"WADA_Code_{dt}.pdf",
                    "file_format": ".pdf",
                    "kordoc_converted": False,
                    "article_count": 1,
                    "annex_count": 0,
                    "chunks": [
                        {
                            "chunk_type": "article",
                            "article_num": "Article 1",
                            "article_title": "Scope",
                            "chapter": "",
                            "content": body,
                            "has_table": False,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    db_file = tmp_path / "wada.db"
    db_builder.build_database(parsed_json_dir=parsed, db_path=db_file, as_of="20261214")
    res = svc.svc_get_exact_article(
        "세계반도핑기구(WADA)", "Code", "Article 1", only_latest=True, db_path=db_file, as_of="20270102"
    )
    assert not res.is_error and "(20270101)" in res.text and "active 2027 edition" in res.text


def test_r08_empty_fts_index_fails_db_validation_and_health(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """R08: FTS5 색인이 비어 있는 DB는 _validate_sqlite_db와 /health에서 거부되어야 한다."""
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    (parsed / "d.json").write_text(
        json.dumps(
            {
                "org_name": "대한체육회",
                "doc_type": "정관",
                "effective_date": "20260101",
                "source_file": "대한체육회_정관_20260101.hwp",
                "file_format": ".hwp",
                "kordoc_converted": True,
                "article_count": 1,
                "annex_count": 0,
                "chunks": [
                    {
                        "chunk_type": "article",
                        "article_num": "제1조",
                        "article_title": "목적",
                        "chapter": "",
                        "content": "제1조(목적) 대한체육회 정관이다.",
                        "has_table": False,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    db_file = tmp_path / "empty_fts.db"
    db_builder.build_database(parsed_json_dir=parsed, db_path=db_file)
    conn = sqlite3.connect(str(db_file))
    conn.execute("DROP TABLE articles_fts")
    conn.execute(
        "CREATE VIRTUAL TABLE articles_fts USING fts5("
        "org_name, doc_type, article_num, article_title, content, "
        "content='articles', content_rowid='id', tokenize='unicode61')"
    )
    conn.commit()
    conn.close()

    with pytest.raises(ValueError):
        mcp_server._validate_sqlite_db(db_file, min_regulations=1)

    monkeypatch.setenv("SPORTS_RULES_DB_PATH", str(db_file))
    mcp_server._HEALTH_DB_CACHE["key"] = None
    mcp_server._HEALTH_DB_CACHE["stats"] = None
    _, status = mcp_server._get_health_payload()
    assert status == 503


def test_r09_rate_limit_blocks_leftmost_xff_spoofing(monkeypatch: pytest.MonkeyPatch) -> None:
    """R09: MCP_TRUST_PROXY=true에서도 클라이언트가 X-Forwarded-For 앞쪽 값을 바꿔 RPM 제한을 우회할 수 없어야 한다."""
    monkeypatch.setenv("MCP_TRUST_PROXY", "true")
    monkeypatch.delenv("MCP_TRUSTED_PROXY_IPS", raising=False)
    monkeypatch.delenv("MCP_CLIENT_IP_HEADER", raising=False)
    monkeypatch.setenv("MCP_TRUSTED_PROXY_HOPS", "1")

    async def _ok(_req):
        return JSONResponse({"ok": True})

    app = mcp_server._RateLimitASGI(Starlette(routes=[Route("/mcp", _ok)]), rpm=2)
    with TestClient(app) as client:
        codes = [
            client.get("/mcp", headers={"X-Forwarded-For": f"198.51.100.{i}, 203.0.113.5"}).status_code
            for i in range(1, 5)
        ]
    assert 429 in codes, f"XFF 맨 앞 값 위조로 호출 제한이 우회됐습니다: {codes}"


def test_r10_addendum_does_not_swallow_following_regulation_articles() -> None:
    """R10: 합본 문서에서 부칙 뒤에 이어지는 새 규정의 본문 조항들이 부칙 청크에 흡수되지 않아야 한다."""
    blocks = [
        ("제1조(목적) 규정 A의 목적이다.", False),
        ("부 칙 (2024. 6. 14.)", False),
        ("제1조(시행일) 이 규정은 의결한 날부터 시행한다.", False),
        ("도핑방지규정", False),
        ("제1장 총칙", False),
        ("제1조(목적) 도핑방지규정의 목적이다.", False),
        ("제2조(적용범위) 모든 선수에게 적용한다.", False),
    ]
    chunks = parser.chunk_regulation_blocks(blocks)
    article_nums = [c.article_num for c in chunks if c.chunk_type == "article"]
    assert "제2조" in article_nums, f"부칙 뒤 후속 규정 제2조가 흡수됐습니다: {[(c.chunk_type, c.article_num) for c in chunks]}"


def test_r11_eval_harness_cli_exits_nonzero_on_failure(tmp_path: Path) -> None:
    """R11: eval_harness CLI는 평가 실패 케이스가 있을 때 0이 아닌 종료 코드를 반환해야 한다."""
    bad_ds = tmp_path / "bad_eval.json"
    bad_ds.write_text(
        json.dumps(
            [
                {
                    "id": "intentional_fail",
                    "initial_tool": "list_available_regulations",
                    "initial_args": {},
                    "expect_chain": False,
                    "expected_evidence": ["절대_존재하지_않는_문자열_XYZ_999"],
                }
            ],
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    proc = subprocess.run(
        [sys.executable, "-m", "tests.eval_harness", "--dataset", str(bad_ds)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode != 0


def test_r12_fallback_checked_date_does_not_stamp_failure_day(tmp_path: Path) -> None:
    """R12: .db.gz를 당일 해제해 폴백할 때 마지막 확인일이 해제(실패) 당일이 아니라 직전 DB 생성일이어야 한다."""
    old_parsed = tmp_path / "old"
    old_parsed.mkdir()
    (old_parsed / "a.json").write_text(
        json.dumps(
            {
                "org_name": "테스트협회",
                "doc_type": "규정A",
                "effective_date": "20250101",
                "source_file": "테스트협회_규정A_20250101.hwp",
                "file_format": ".hwp",
                "kordoc_converted": True,
                "article_count": 1,
                "annex_count": 0,
                "chunks": [
                    {
                        "chunk_type": "article",
                        "article_num": "제1조",
                        "article_title": "목적",
                        "chapter": "",
                        "content": "제1조 규정A 본문",
                        "has_table": False,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    prev_db = tmp_path / "prev_orig.db"
    db_builder.build_database(parsed_json_dir=old_parsed, db_path=prev_db, as_of="20261101")
    os.utime(prev_db, (1793491200, 1793491200))  # 2026-11-01 UTC
    gz_file = tmp_path / "prev.db.gz"
    with open(prev_db, "rb") as fin, gzip.open(gz_file, "wb") as fout:
        fout.write(fin.read())
    extracted = tmp_path / "prev_extracted_today.db"
    with gzip.open(gz_file, "rb") as fin, open(extracted, "wb") as fout:
        fout.write(fin.read())

    new_parsed = tmp_path / "new"
    new_parsed.mkdir()
    new_db = tmp_path / "new.db"
    db_builder.build_database(
        parsed_json_dir=new_parsed,
        db_path=new_db,
        fallback_db_path=extracted,
        failed_source_files=["테스트협회_규정A_20250101.hwp"],
        as_of="20261214",
    )
    conn = sqlite3.connect(str(new_db))
    warn = conn.execute("SELECT legacy_warning FROM regulations LIMIT 1").fetchone()[0]
    conn.close()
    assert "2026-11-01" in warn and "2026-12-14" not in warn


def test_r13_cursor_rejects_mismatched_target_and_supports_legacy_row_id(tmp_path: Path) -> None:
    """R13: cursor가 다른 대상에 재사용되면 오류를 반환하고, 구버전 DB 커서 전용 호출도 동작해야 한다."""
    conn = sqlite3.connect(f"file:{svc.get_db_path()}?mode=ro", uri=True)
    tkd_ev = conn.execute(
        "SELECT evidence_id FROM articles WHERE org_name='대한태권도협회' AND doc_type='격파경기규칙' AND article_num='제16조' AND is_latest=1 LIMIT 1"
    ).fetchone()[0]
    short_ev = conn.execute(
        "SELECT evidence_id FROM articles WHERE is_latest=1 AND length(content) BETWEEN 300 AND 800 LIMIT 1"
    ).fetchone()[0]
    conn.close()

    p1 = svc.svc_get_exact_article(evidence_id=tkd_ev, full=True)
    tkd_cur = re.search(r'cursor="([^"]+)"', p1.text).group(1)
    mismatched = svc.svc_get_exact_article(evidence_id=short_ev, full=True, cursor=tkd_cur)
    assert mismatched.is_error and mismatched.error_code == "INVALID_INPUT"

    lp1 = svc.svc_list_available_regulations(org_name="대한체육회", limit=20)
    ksoc_cur = re.search(r'cursor="([^"]+)"', lp1.text).group(1)
    list_mismatch = svc.svc_list_available_regulations(org_name="대한축구협회", limit=20, cursor=ksoc_cur)
    assert list_mismatch.is_error and list_mismatch.error_code == "INVALID_INPUT"

    # 구버전 DB(evidence_id 열 없음) 커서 전용 호출 검증
    parsed = tmp_path / "leg"
    parsed.mkdir()
    (parsed / "d.json").write_text(
        json.dumps(
            {
                "org_name": "대한테스트협회",
                "doc_type": "장문규정",
                "effective_date": "20260101",
                "source_file": "대한테스트협회_장문규정_20260101.hwp",
                "file_format": ".hwp",
                "kordoc_converted": True,
                "article_count": 1,
                "annex_count": 0,
                "chunks": [
                    {
                        "chunk_type": "article",
                        "article_num": "제1조",
                        "article_title": "장문",
                        "chapter": "",
                        "content": "앞" * 31000 + "끝문구_TAIL",
                        "has_table": False,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    leg_db = tmp_path / "legacy.db"
    db_builder.build_database(parsed_json_dir=parsed, db_path=leg_db)
    c = sqlite3.connect(str(leg_db))
    c.execute("DROP INDEX IF EXISTS idx_articles_evidence_id")
    c.execute("ALTER TABLE articles DROP COLUMN evidence_id")
    c.commit()
    c.close()

    r_leg1 = svc.svc_get_exact_article("대한테스트협회", "장문규정", "제1조", full=True, db_path=leg_db)
    leg_cur = re.search(r'cursor="([^"]+)"', r_leg1.text).group(1)
    r_leg2 = svc.svc_get_exact_article(cursor=leg_cur, db_path=leg_db)
    assert not r_leg2.is_error and "끝문구_TAIL" in r_leg2.text
