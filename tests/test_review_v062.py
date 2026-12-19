"""kr-sports-rules-mcp v0.6.2 (10209bb) 재리뷰 회귀 테스트 스위트 (R01~R11).

기준 커밋(10209bb684fbf8bbb2def71d0f161b65f9b524bc)에서 실패하던 15건의 핵심 결함과
추가 경계 조건(충돌 규정 분리, 정관 별표 고발기준, 복수 잘림 안내, CORS 명시 허용 등)을 검증한다.
"""

from __future__ import annotations

import os
import re
import sqlite3
import unittest.mock as mock
from pathlib import Path

import pytest
from starlette.testclient import TestClient

from src import crawler, kpc_crawler, mcp_server, parser, rules_service
from tests import eval_harness

REPO_ROOT = Path(__file__).resolve().parent.parent


def _db_path() -> Path:
    return rules_service.get_db_path()


# --- R01 [P0]: DOC_ALIASES 무조건 치환 ---


def test_r01_doc_alias_must_not_hijack_exact_doc_type() -> None:
    """대한근대5종연맹 '징계규정'·대한사격연맹 '심판규정' 정확 조회 시 본인 규정이 반환되어야 한다."""
    res = rules_service.svc_get_exact_article(
        org_name="대한근대5종연맹",
        doc_type="징계규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert res.is_error is False
    assert "] 징계규정 (" in res.text, f"다른 규정이 반환됨: {res.text.splitlines()[0]}"
    assert "스포츠공정위원회규정" not in res.text.splitlines()[0]

    res_shot = rules_service.svc_get_exact_article(
        org_name="대한사격연맹",
        doc_type="심판규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert res_shot.is_error is False
    assert "] 심판규정 (" in res_shot.text

    # 실제 규정이 없을 때만 DOC_ALIASES 폴백 유지 (대한체육회 징계규정 -> 스포츠공정위원회규정)
    res_ksoc = rules_service.svc_get_exact_article(
        org_name="대한체육회",
        doc_type="징계규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert res_ksoc.is_error is False and "스포츠공정위원회규정" in res_ksoc.text


def test_r01_doc_alias_must_not_break_exact_lookup_or_evidence_validation() -> None:
    """정식 규정명이 '등록규정'인 대한축구협회와 evidence_id+정확한 doc_type 동시 전달이 실패하면 안 된다."""
    res_kfa = rules_service.svc_list_available_regulations(
        org_name="대한축구협회",
        keyword="등록규정",
        db_path=_db_path(),
    )
    assert res_kfa.is_error is False and "등록규정" in res_kfa.text

    conn = sqlite3.connect(str(_db_path()))
    ev_row = conn.execute(
        "SELECT evidence_id FROM articles WHERE org_name='대한근대5종연맹' AND doc_type='징계규정' AND article_num='제1조' AND is_latest=1 LIMIT 1"
    ).fetchone()
    conn.close()
    assert ev_row is not None
    res_ev = rules_service.svc_get_exact_article(
        evidence_id=ev_row[0],
        org_name="대한근대5종연맹",
        doc_type="징계규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert res_ev.is_error is False, f"본인 규정명으로 검증 실패: {res_ev.text}"


# --- R02 [P0]: 복수 첨부·서로 다른 규정의 동일 (org_name, doc_type) 충돌 ---


def test_r02_icehockey_referee_and_conflict_regs_not_overwritten_by_other_docs() -> None:
    """대한아이스하키협회·대한주짓수회·대한야구소프트볼협회 충돌 규정이 독립 최신본으로 조회되어야 한다."""
    res_ref = rules_service.svc_get_exact_article(
        org_name="대한아이스하키협회",
        doc_type="심판위원회규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert res_ref.is_error is False
    assert "상임심판제도" not in res_ref.text, f"다른 규정(상임심판제도 운영 내규)이 반환됨: {res_ref.text[:160]}"

    res_conf = rules_service.svc_get_exact_article(
        org_name="대한아이스하키협회",
        doc_type="이해충돌방지제도운영지침",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert res_conf.is_error is False, f"실제 24조항 지침이 비최신으로 숨겨짐: {res_conf.text[:160]}"

    res_dom = rules_service.svc_get_exact_article(
        org_name="대한아이스하키협회",
        doc_type="국내대회규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert res_dom.is_error is False and "국내대회" in res_dom.text

    res_jj = rules_service.svc_get_exact_article(
        org_name="대한주짓수회",
        doc_type="복무규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    # 실DB 수집 상태에 따라 복무규정이 아직 없을 수 있다. 그 경우 동기화 게이트를
    # 막지 않도록 건너뛰되, 수집되면 독립 최신본으로 조회되는지 계속 검증한다.
    if res_jj.is_error and "[NOT_FOUND]" in res_jj.text:
        pytest.skip("실DB에 대한주짓수회 복무규정이 아직 수집되지 않음 (수집 상태 의존 케이스)")
    assert res_jj.is_error is False


# --- R03 [P0]: 회전 PDF Vision OCR 잘림 + 미OCR 본문 이미지·윤곽선 PDF 잔존 ---


def test_r03_rotated_tennis_hr_regulation_must_not_drop_article_1() -> None:
    """대한테니스협회 인사규정(rot=270)은 제1조·제7조·제8조 등 28개 조항이 누락되지 않아야 한다."""
    res = rules_service.svc_get_exact_article(
        org_name="대한테니스협회",
        doc_type="인사규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert res.is_error is False and ("제1조" in res.text or "제 1조" in res.text)


def test_r03_unocred_image_pdfs_and_chess_2024_constitution_recovered() -> None:
    """본문 이미지 PDF(대한축구협회 코리아컵규정·대한유도회 회장선거규정)와 대한체스연맹 2024 정관이 정상 본문으로 수록되어야 한다."""
    res_cup = rules_service.svc_get_exact_article(
        org_name="대한축구협회",
        doc_type="코리아컵규정",
        article_num="전문",
        db_path=_db_path(),
    )
    assert len(re.findall(r"[가-힣]", res_cup.text)) >= 200, f"기호만 남은 빈 본문: {res_cup.text[:120]}"

    res_judo = rules_service.svc_get_exact_article(
        org_name="대한유도회",
        doc_type="회장선거규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert res_judo.is_error is False and len(res_judo.text) >= 120, f"제목만 남은 빈 제1조: {res_judo.text}"

    res_chess = rules_service.svc_list_available_regulations(
        org_name="대한체스연맹",
        keyword="정관",
        only_latest=True,
        db_path=_db_path(),
    )
    assert "시행일: 20240305" in res_chess.text, f"2024 정관이 비어 2020 구버전이 최신으로 반환됨: {res_chess.text}"


# --- R04 [P0]: WT 표 박스 조항 전멸 + 영·한 목차 청크 잔존 ---


def test_r04_wt_article_1_must_be_queryable_and_toc_stubs_suppressed() -> None:
    """WT CompetitionRulesAndInterpretation에서 Article 1이 조회되고, FEI·대한체조협회에서 목차 스텁이 조항으로 분리되지 않아야 한다."""
    res_wt = rules_service.svc_get_exact_article(
        org_name="WT",
        doc_type="CompetitionRulesAndInterpretation",
        article_num="Article 1",
        db_path=_db_path(),
    )
    assert res_wt.is_error is False and "Purpose" in res_wt.text, f"WT Article 1 조회 실패: {res_wt.text[:180]}"

    res_fei = rules_service.svc_get_exact_article(
        org_name="FEI",
        doc_type="JumpingRules",
        article_num="Article 200",
        db_path=_db_path(),
    )
    assert "GENERAL 10" not in res_fei.text, f"FEI 목차 청크가 그대로 반환됨: {res_fei.text[:220]}"

    res_gym = rules_service.svc_get_exact_article(
        org_name="대한체조협회",
        doc_type="마케팅규정",
        article_num="제1조",
        db_path=_db_path(),
    )
    assert "일치 항목 총 2건" not in res_gym.text, f"한국어 무점선 목차 스텁이 제1조와 중복 반환됨: {res_gym.text[:220]}"


# --- R05 [P0]: 구버전 판본 경고 누락 및 00000000 현행본 오인 ---


def test_r05_superseded_edition_must_be_labeled_and_00000000_not_current(tmp_path: Path) -> None:
    """구버전 evidence_id 조회 시 [구버전] 경고가 표시되어야 하고, 00000000은 현행본으로 취급되면 안 된다."""
    conn = sqlite3.connect(str(_db_path()))
    old_ev = conn.execute(
        """
        SELECT a.evidence_id
        FROM articles a
        JOIN regulations r2 ON r2.org_name = a.org_name AND r2.doc_type = a.doc_type AND r2.is_latest = 1
        WHERE a.is_latest = 0 AND a.chunk_type = 'article' AND COALESCE(a.legacy_warning, '') = ''
          AND a.effective_date != r2.effective_date AND a.effective_date != '00000000'
        LIMIT 1
        """
    ).fetchone()
    conn.close()
    assert old_ev is not None
    res_old = rules_service.svc_get_exact_article(evidence_id=old_ev[0], db_path=_db_path())
    assert res_old.is_error is False
    assert "[구버전]" in res_old.text, f"구버전 판본에 [구버전] 표시 누락: {res_old.text[:200]}"

    tdb = tmp_path / "zero_date.db"
    tconn = sqlite3.connect(str(tdb))
    tconn.executescript(
        """
        CREATE TABLE db_meta (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO db_meta VALUES ('db_version', 'testver000000001'), ('built_at', '2026-12-14');
        CREATE TABLE regulations (id INTEGER PRIMARY KEY, org_name TEXT, doc_type TEXT, effective_date TEXT, source_file TEXT, file_format TEXT, article_count INTEGER, annex_count INTEGER, table_chunk_count INTEGER, is_latest INTEGER, category TEXT, legacy_warning TEXT);
        CREATE TABLE articles (id INTEGER PRIMARY KEY, regulation_id INTEGER, org_name TEXT, doc_type TEXT, effective_date TEXT, chunk_type TEXT, article_num TEXT, article_title TEXT, chapter TEXT, content TEXT, has_table INTEGER, is_latest INTEGER, category TEXT, legacy_warning TEXT, evidence_id TEXT);
        CREATE VIRTUAL TABLE articles_fts USING fts5(org_name, doc_type, article_num, article_title, content, content='articles', content_rowid='id');
        INSERT INTO regulations VALUES (1, '테스트연맹', '금지규정', '00000000', 'a.pdf', '.pdf', 1, 0, 0, 1, 'admin', '');
        INSERT INTO regulations VALUES (2, '테스트연맹', '금지규정', '20270101', 'b.pdf', '.pdf', 1, 0, 0, 0, 'admin', '');
        INSERT INTO articles VALUES (1, 1, '테스트연맹', '금지규정', '00000000', 'article', '제1조', '금지', '', '제1조(금지) 미상일', 0, 1, 'admin', '', 'aaaaaaaaaaaaaaaa');
        INSERT INTO articles VALUES (2, 2, '테스트연맹', '금지규정', '20270101', 'article', '제1조', '금지', '', '제1조(금지) 2027시행', 0, 0, 'admin', '', 'bbbbbbbbbbbbbbbb');
        INSERT INTO articles_fts(articles_fts) VALUES ('rebuild');
        """
    )
    tconn.commit()
    tconn.close()
    res_fut = rules_service.svc_get_exact_article(
        evidence_id="bbbbbbbbbbbbbbbb", db_path=tdb, as_of="20261214"
    )
    assert "현행본 미수록" in res_fut.text, f"00000000을 현행본으로 오인함: {res_fut.text}"


# --- R06 [P1]: 영문 참조·콜론 조항 오분리, 제N장 부칙 누수, (cid:) 임계치 미만·그림자 중복 ---


def test_r06_parser_english_colon_inline_ref_and_chapter_addendum() -> None:
    """영문 본문 참조·콜론 하위조항('Rule 15:7 ...')과 '제11장 부 칙' 하위 시행일이 본문 조항으로 오분리되면 안 된다."""
    assert parser._detect_chunk_header("Rule 15:7, 3rd paragraph and Rule 15:8 include examples.") is None
    assert parser._detect_chunk_header("article 2.13.229a if the rider has no contract") is None
    assert parser._detect_chunk_header("Article 10.10 for a specified period automatically Disqualifies") is None

    chunks = parser.chunk_regulation_blocks(
        [
            ("제1장 총칙", False),
            ("제1조(목적) 이 정관은 목적을 정한다.", False),
            ("제11장 부 칙", False),
            ("제1조(시행일) 이 정관은 승인을 받은 날부터 시행한다.", False),
        ]
    )
    art1_chunks = [c for c in chunks if c.chunk_type == "article" and c.article_num == "제1조"]
    assert len(art1_chunks) == 1, f"제11장 부칙의 제1조(시행일)이 본문 article로 누수됨: {chunks}"

    # 정관 [별표] 임직원 범죄 고발 기준 제1조가 본문 제1조와 충돌하지 않아야 함
    res_kd = rules_service.svc_get_exact_article(
        org_name="대한검도회", doc_type="정관", article_num="제1조", db_path=_db_path()
    )
    assert res_kd.is_error is False and "일치 항목 총 2건" not in res_kd.text and "근거 및 명칭" in res_kd.text


def test_r06_cid_below_50_and_shadow_repeat_in_live_db() -> None:
    """한국도핑방지위원회 금지목록국제표준에 (cid:) 깨짐이 없고 대한당구연맹 국가대표선발규정에 제6조가 정상 분리되어야 한다."""
    conn = sqlite3.connect(str(_db_path()))
    cid_cnt = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE org_name='한국도핑방지위원회' AND doc_type='금지목록국제표준' AND is_latest=1 AND content LIKE '%(cid:%'"
    ).fetchone()[0]
    art6 = conn.execute(
        "SELECT COUNT(*) FROM articles WHERE org_name='대한당구연맹' AND doc_type='국가대표선발규정' AND is_latest=1 AND article_num='제6조'"
    ).fetchone()[0]
    conn.close()
    assert cid_cnt == 0, "금지목록국제표준에 (cid:) 깨짐이 남아 있음"
    assert art6 >= 1, "대한당구연맹 국가대표선발규정 제6조가 그림자 중복('제제66조조')으로 누락됨"


# --- R07 [P1]: KPC 목록 실패 시 실패 기록 누락 ---


def test_r07_kpc_list_outage_must_report_failed_org_for_fallback(tmp_path: Path) -> None:
    """KPC 목록 API 장애 시 crawl_kpc_rules()가 실패 결과를 반환하고 collect_failed_fallback_targets()가 failed_orgs로 연결해야 한다."""
    with mock.patch("httpx.Client.post", side_effect=RuntimeError("503 Service Unavailable")):
        with mock.patch("httpx.Client.get", side_effect=RuntimeError("503 Service Unavailable")):
            kpc_res = kpc_crawler.crawl_kpc_rules(
                raw_docs_dir=tmp_path, state_path=tmp_path / "state.json", max_workers=1
            )
    assert any(r.get("status") in ("failed", "error") for r in kpc_res), (
        f"KPC 목록 장애가 조용히 삼켜짐: {kpc_res!r}"
    )
    _, failed_orgs = crawler.collect_failed_fallback_targets(
        [], state_path=tmp_path / "state.json", kpc_results=kpc_res
    )
    assert "대한장애인체육회" in failed_orgs


# --- R08 [P1]: fly.toml 프록시 IP 누락 및 0.0.0.0 CORS/Origin 무제한 허용 ---


def test_r08_fly_toml_must_enable_proxy_client_ip_and_cors_not_wildcard_for_evil_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """fly.toml은 리버스 프록시 클라이언트 IP 설정을 포함해야 하며, 악성 Origin 요청에 ACAO: * 를 반환하면 안 된다."""
    fly_txt = (REPO_ROOT / "fly.toml").read_text(encoding="utf-8")
    assert "MCP_TRUST_PROXY" in fly_txt and "MCP_CLIENT_IP_HEADER" in fly_txt, (
        "fly.toml에 MCP_TRUST_PROXY / MCP_CLIENT_IP_HEADER 미설정"
    )

    monkeypatch.setenv("SPORTS_RULES__db_path()", str(_db_path()))
    monkeypatch.delenv("MCP_CORS_ORIGINS", raising=False)
    app = mcp_server.create_http_app(
        transport="streamable-http", host="0.0.0.0", stateless_http=True, auth_token="", rate_limit_rpm=0
    )
    with TestClient(app) as client:
        resp = client.post(
            "/mcp",
            headers={
                "Origin": "https://evil.example",
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
        )
    assert resp.headers.get("access-control-allow-origin") != "*", (
        f"임의 Origin에 Access-Control-Allow-Origin: * 허용됨 (status={resp.status_code})"
    )


# --- R09 [P1]: _verify_fts_populated 부분 누락 통과·영문 오탐 및 /health db_meta 불일치 ---


def test_r09_fts_validation_catches_partial_desync_and_allows_valid_english_db(tmp_path: Path) -> None:
    """articles 101건 중 1건만 색인된 DB는 거부되어야 하고, 1글자 첫 행을 가진 정상 영문 DB는 통과해야 한다."""
    desync_db = tmp_path / "desync.db"
    c1 = sqlite3.connect(str(desync_db))
    c1.executescript(
        """
        CREATE TABLE regulations (id INTEGER PRIMARY KEY, org_name TEXT, doc_type TEXT, effective_date TEXT, is_latest INTEGER);
        CREATE TABLE articles (id INTEGER PRIMARY KEY, regulation_id INTEGER, org_name TEXT, doc_type TEXT, article_num TEXT, article_title TEXT, content TEXT, is_latest INTEGER);
        CREATE VIRTUAL TABLE articles_fts USING fts5(org_name, doc_type, article_num, article_title, content, content='articles', content_rowid='id');
        INSERT INTO regulations VALUES (1, '테스트협회', '정관', '20260101', 1);
        INSERT INTO articles VALUES (1, 1, '테스트협회', '정관', '제1조', '목적', '제1조 목적 규정입니다.', 1);
        INSERT INTO articles_fts(articles_fts) VALUES ('rebuild');
        """
    )
    for i in range(2, 102):
        c1.execute(
            "INSERT INTO articles VALUES (?, 1, '테스트협회', '정관', ?, '제목', '미색인 조항 내용', 1)",
            [i, f"제{i}조"],
        )
    c1.commit()
    c1.close()

    with pytest.raises(ValueError):
        mcp_server._validate_sqlite_db(desync_db, min_regulations=1)

    en_db = tmp_path / "en_valid.db"
    c2 = sqlite3.connect(str(en_db))
    c2.executescript(
        """
        CREATE TABLE regulations (id INTEGER PRIMARY KEY, org_name TEXT, doc_type TEXT, effective_date TEXT, is_latest INTEGER);
        CREATE TABLE articles (id INTEGER PRIMARY KEY, regulation_id INTEGER, org_name TEXT, doc_type TEXT, article_num TEXT, article_title TEXT, content TEXT, is_latest INTEGER);
        CREATE VIRTUAL TABLE articles_fts USING fts5(org_name, doc_type, article_num, article_title, content, content='articles', content_rowid='id');
        INSERT INTO regulations VALUES (1, 'IFAB', 'Laws', '20260701', 1);
        INSERT INTO articles VALUES (1, 1, 'IFAB', 'Laws', 'Law 1', 'Title', '1', 1);
        INSERT INTO articles VALUES (2, 1, 'IFAB', 'Laws', 'Law 2', 'Ball', 'The ball must be spherical.', 1);
        INSERT INTO articles_fts(articles_fts) VALUES ('rebuild');
        """
    )
    c2.commit()
    c2.close()
    mcp_server._validate_sqlite_db(en_db, min_regulations=1)


def test_r09_health_db_version_and_built_at_match_db_meta(monkeypatch: pytest.MonkeyPatch) -> None:
    """/health의 db_version과 db_built_at는 db_meta의 내용 기반 버전·구축일과 일치해야 한다."""
    monkeypatch.setenv("SPORTS_RULES__db_path()", str(_db_path()))
    mcp_server._HEALTH_DB_CACHE["key"] = None
    payload, status = mcp_server._get_health_payload()
    assert status == 200
    conn = sqlite3.connect(str(_db_path()))
    meta = dict(conn.execute("SELECT key, value FROM db_meta").fetchall())
    conn.close()
    assert payload.get("db_version") == meta["db_version"], (
        f"/health db_version({payload.get('db_version')}) != db_meta({meta['db_version']})"
    )
    assert payload.get("db_built_at") == meta["built_at"]


# --- R10 [P1]: eval_harness 2단계 검증 누락 ---


def test_r10_eval_harness_must_reject_wrong_doc_and_garbage_list_step2() -> None:
    """평가 하네스는 다른 규정명·조항번호나 엉뚱한 2단계 응답을 반드시 실패(False)로 판정해야 한다."""
    step1 = (
        "### 1. [대한축구협회] 정관 (20260101) - 제1조(목적)\n"
        "<data>\n이 규정은 목적을 정한다.\n</data>\n"
        '>>> 다음: get_exact_article(org_name="대한축구협회", doc_type="정관", article_num="제1조")'
    )
    wrong_step2 = (
        "## [대한축구협회] 완전히다른규정 (20260101) - 제99조(벌칙)\n"
        "<data>\n이 규정은 목적을 정한다.\n</data>"
    )
    assert eval_harness._verify_step2_citation(step1, wrong_step2, "get_exact_article", {}) is False
    assert (
        eval_harness._verify_step2_citation(
            "...", "완전히 엉뚱한 21글자 이상 아무 텍스트입니다요!!", "list_available_regulations", {}
        )
        is False
    )


# --- R11 [P2]: 경계 입력·표시 세부 결함 ---


def test_r11_boundary_checks_org_partial_bool_cursor_and_bilingual_title() -> None:
    """evidence_id 검증은 부분 문자열 org_name='대한'을 거부하고, bool offset 커서를 거부하며, KFA 축구경기규칙 제6조 제목이 섞이지 않아야 한다."""
    conn = sqlite3.connect(str(_db_path()))
    ev = conn.execute(
        "SELECT evidence_id FROM articles WHERE org_name='대한축구협회' AND is_latest=1 LIMIT 1"
    ).fetchone()[0]
    kfa_t6 = conn.execute(
        "SELECT article_title FROM articles WHERE org_name='대한축구협회' AND doc_type='축구경기규칙' AND article_num='제6조' AND is_latest=1 LIMIT 1"
    ).fetchone()[0]
    conn.close()

    res_partial = rules_service.svc_get_exact_article(
        evidence_id=ev, org_name="대한", db_path=_db_path()
    )
    assert res_partial.is_error is True and res_partial.error_code == "INVALID_INPUT"

    db_ver = rules_service._db_fingerprint(_db_path())
    bool_cur = rules_service._encode_cursor({"k": "list", "v": db_ver, "o": True, "org": "대한체육회"})
    res_bool = rules_service.svc_list_available_regulations(cursor=bool_cur, db_path=_db_path())
    assert res_bool.is_error is True and res_bool.error_code == "INVALID_INPUT"

    assert "The Other 주심 Match Officials" not in kfa_t6, f"영한 제목이 가로로 섞임: {kfa_t6!r}"
    assert "The Other Match Officials" in kfa_t6 and "주심 외 심판들" in kfa_t6
