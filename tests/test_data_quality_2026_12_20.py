"""2026-12-20 데이터 품질 정제·제목 교차 보정·크롤러 상태 키/실패 사유 영속화 회귀 테스트."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from src.crawler import CrawlResult, _normalize_state_key_url, _update_org_failures
from src.db_builder import build_database, is_non_regulation_doc


def test_is_non_regulation_doc_filters_forms_repeal_notices_catalog_and_redlines():
    # 서식·별첨·대진표 단독 문서 (article_count=0)
    assert is_non_regulation_doc(
        "인사규정",
        0,
        chunks=[{"content": "[별지 제1호서식]\n채 용 후 보 자 명 부\n| 구 분 | 순위 |"}],
    )
    assert is_non_regulation_doc(
        "방역및관리지침",
        0,
        chunks=[{"content": "[별첨 1] [별첨 2]\n“코로나 19” 관련 자가문진표"}],
    )
    assert is_non_regulation_doc(
        "경기규칙",
        0,
        chunks=[{"content": "(대회명)\n단체전 대진표\n(대회날짜, 장소)"}],
    )
    # 폐지 안내문 단독 (article_count=0)
    assert is_non_regulation_doc(
        "가맹경기단체규약준칙",
        0,
        chunks=[{"content": "4030. 가맹경기단체 규약 준칙 폐지\n1. 폐지이유\n상위 규정 통합"}],
    )
    # 신·구 대조표 마크다운 표 (article_count=0)
    assert is_non_regulation_doc(
        "전국배드민턴연합회경기규정",
        0,
        chunks=[{"content": "2015 경기규정 개정(안)\n\n| 현 행 | 개 정 안 | 비고 |\n| --- | --- | --- |"}],
    )
    # 별지목록·규정집목록·홍보 책자
    assert is_non_regulation_doc("회장선거관리세칙별지목록", 0)
    assert is_non_regulation_doc("규정집목록편철", 0)
    assert is_non_regulation_doc("cheersP올림픽스포츠를향한도전!", 0)


def test_is_non_regulation_doc_keeps_valid_and_repealed_multi_article_regulations():
    # 조문이 있는 폐지 규정(R04 legacy_warning 대상)은 유지되어야 함
    assert not is_non_regulation_doc(
        "특장버스운영계획규정",
        11,
        chunks=[{"content": "특장버스 운영계획 규정 폐지\n1. 폐지이유\n제1조(목적) ..."}],
    )
    # 조문 0개이지만 실제 규칙 본문인 경우 유지되어야 함
    assert not is_non_regulation_doc(
        "경기규칙",
        0,
        chunks=[{"content": "2026 국제 경기규칙\n1. 경기장 규격 및 장비 기준"}],
    )


def test_build_database_swaps_mismatched_titles_and_dedupes_mislabeled_near_duplicate(tmp_path: Path):
    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()
    db_path = tmp_path / "test.db"

    # 1) 동일 기관 내 제목-본문 상호 교차 2건
    (parsed_dir / "swap_a.json").write_text(
        json.dumps(
            {
                "org_name": "테스트광역시체육회",
                "doc_type": "체육장학예치금특별회계설치규정",
                "effective_date": "20210624",
                "source_file": "테스트광역시체육회_체육장학예치금특별회계설치규정_20210624.pdf",
                "file_format": "pdf",
                "article_count": 3,
                "chunks": [
                    {
                        "chunk_type": "preamble",
                        "article_num": "",
                        "article_title": "",
                        "chapter": "",
                        "content": "체육진흥협찬비 특별회계 설치 규정 제정 2021. 6. 24.",
                    },
                    {
                        "chunk_type": "article",
                        "article_num": "제1조",
                        "article_title": "목적",
                        "chapter": "",
                        "content": "제1조(목적) 이 규정은 체육진흥협찬비 특별회계 설치를 목적으로 한다.",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (parsed_dir / "swap_b.json").write_text(
        json.dumps(
            {
                "org_name": "테스트광역시체육회",
                "doc_type": "체육진흥협찬비특별회계설치규정",
                "effective_date": "20210624",
                "source_file": "테스트광역시체육회_체육진흥협찬비특별회계설치규정_20210624.pdf",
                "file_format": "pdf",
                "article_count": 3,
                "chunks": [
                    {
                        "chunk_type": "preamble",
                        "article_num": "",
                        "article_title": "",
                        "chapter": "",
                        "content": "체육장학예치금 특별회계 설치 규정 제정 2021. 6. 24.",
                    },
                    {
                        "chunk_type": "article",
                        "article_num": "제1조",
                        "article_title": "목적",
                        "chapter": "",
                        "content": "제1조(목적) 이 규정은 체육장학예치금 특별회계 설치를 목적으로 한다.",
                    },
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    # 2) 동일 기관 내 선두 2,000자 일치 근사 중복(오표기 '여비규정' vs 정표기 '회계규정')
    long_body = "회 계 규 정 제정 2021년 3월 12일 " + ("제1조(목적) 이 규정은 회계처리에 관한 사항을 정한다. " * 90)
    (parsed_dir / "dup_good.json").write_text(
        json.dumps(
            {
                "org_name": "테스트장애인협회",
                "doc_type": "회계규정",
                "effective_date": "20210312",
                "source_file": "테스트장애인협회_회계규정_20210312.pdf",
                "file_format": "pdf",
                "article_count": 10,
                "chunks": [
                    {
                        "chunk_type": "article",
                        "article_num": "제1조",
                        "article_title": "목적",
                        "chapter": "",
                        "content": long_body,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (parsed_dir / "dup_bad.json").write_text(
        json.dumps(
            {
                "org_name": "테스트장애인협회",
                "doc_type": "여비규정",
                "effective_date": "20210312",
                "source_file": "테스트장애인협회_여비규정_20210312.pdf",
                "file_format": "pdf",
                "article_count": 10,
                "chunks": [
                    {
                        "chunk_type": "article",
                        "article_num": "제1조",
                        "article_title": "목적",
                        "chapter": "",
                        "content": long_body + " 별표 추가 문구 48자",
                    }
                ],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    summary = build_database(parsed_json_dir=parsed_dir, db_path=db_path, crawler_state_path=None)
    assert summary["deduped_same_org_count"] == 1

    conn = sqlite3.connect(db_path)
    try:
        rows = conn.execute(
            "SELECT source_file, doc_type FROM regulations WHERE org_name = '테스트광역시체육회' ORDER BY source_file"
        ).fetchall()
        by_src = dict(rows)
        assert by_src["테스트광역시체육회_체육장학예치금특별회계설치규정_20210624.pdf"] == "체육진흥협찬비특별회계설치규정"
        assert by_src["테스트광역시체육회_체육진흥협찬비특별회계설치규정_20210624.pdf"] == "체육장학예치금특별회계설치규정"

        art_dts = dict(
            conn.execute(
                "SELECT DISTINCT r.source_file, a.doc_type FROM articles a JOIN regulations r ON r.id = a.regulation_id WHERE r.org_name = '테스트광역시체육회'"
            ).fetchall()
        )
        assert art_dts == by_src

        dup_rows = conn.execute(
            "SELECT doc_type FROM regulations WHERE org_name = '테스트장애인협회'"
        ).fetchall()
        assert dup_rows == [("회계규정",)]
    finally:
        conn.close()


def test_normalize_state_key_url_strips_volatile_nonce():
    base = "https://example.com/"
    u1 = f"{base}?action=kboard_file_download&uid=10&file=file1&kboard-file-download-nonce=aaa111"
    u2 = f"{base}?action=kboard_file_download&uid=10&file=file1&kboard-file-download-nonce=bbb222"
    assert _normalize_state_key_url(u1) == _normalize_state_key_url(u2)
    assert "nonce" not in _normalize_state_key_url(u1)
    assert "uid=10" in _normalize_state_key_url(u1)

    u3 = f"{base}download?id=5&_wpnonce=xyz&nonce=123"
    assert _normalize_state_key_url(u3) == f"{base}download?id=5"


def test_update_org_failures_persists_and_clears():
    state: dict = {"files": {}, "org_failures": {"기존성공단체": {"title": "(목록 조회 실패)", "error": "timeout"}}}
    sources = [
        {"org_name": "기존성공단체", "url": "https://example.com/a", "adapter": "generic_board"},
        {"org_name": "신규실패단체", "url": "https://example.com/b", "adapter": "spsa_org"},
    ]
    results = [
        CrawlResult(org_name="기존성공단체", title="정관", filename="a.pdf", filepath=Path("a.pdf"), size_bytes=10, sha256="abc", status="skipped"),
        CrawlResult(org_name="신규실패단체", title="(다운로드 후보 없음)", filename="", filepath=Path(""), size_bytes=0, sha256="", status="failed", error="0건"),
    ]
    _update_org_failures(state, sources, results)
    assert "기존성공단체" not in state["org_failures"]
    assert "신규실패단체" in state["org_failures"]
    assert state["org_failures"]["신규실패단체"]["title"] == "(다운로드 후보 없음)"
    assert state["org_failures"]["신규실패단체"]["adapter"] == "spsa_org"


def test_pagination_param_re_matches_start():
    from src.crawler import PAGINATION_PARAM_RE

    assert PAGINATION_PARAM_RE.match("start")
    assert PAGINATION_PARAM_RE.match("offset")
    assert PAGINATION_PARAM_RE.match("page")


def test_crawl_taekkyon_api_prefers_rule_exports_and_skips_non_reg_groups():
    from src.crawler import crawl_taekkyon_api

    class _DummyResp:
        def raise_for_status(self):
            return None

        def json(self):
            return [
                {
                    "title": "인사규정",
                    "group": "사무처 내부규정",
                    "ruleStatus": "현행",
                    "ruleEffective": "2026-03-25",
                    "files": [{"name": "인사규정_서식.pdf", "url": "/uploads/form.pdf"}],
                    "ruleExports": {
                        "files": [
                            {"name": "인사규정.hwpx", "url": "/uploads/body.hwpx", "type": "HWPX"},
                            {"name": "인사규정.pdf", "url": "/uploads/body.pdf", "type": "PDF"},
                        ]
                    },
                },
                {
                    "title": "2026년 경영공시",
                    "group": "경영공시",
                    "files": [{"name": "공시.pdf", "url": "/uploads/disc.pdf"}],
                },
                {
                    "title": "서식만있는항목",
                    "group": "사무처 내부규정",
                    "files": [{"name": "규정_서식.pdf", "url": "/uploads/only_form.pdf"}],
                },
            ]

    class _DummyClient:
        def get(self, url, headers=None):
            return _DummyResp()

    cands = crawl_taekkyon_api(
        {"org_name": "대한택견회", "url": "https://example.com/rules.html"},
        _DummyClient(),
    )
    assert len(cands) == 1
    assert cands[0].title == "인사규정"
    assert cands[0].download_url.endswith("/uploads/body.pdf")
    assert cands[0].date_str == "20260325"


def test_strip_leading_php_warning_recovers_ole2_binary():
    from src.crawler import _strip_leading_php_warning

    php_prefix = b'<div style="border:1px solid #a00"><h4>A PHP Error was encountered</h4></div>'
    hwp_body = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64
    assert _strip_leading_php_warning(php_prefix + hwp_body) == hwp_body
    assert _strip_leading_php_warning(hwp_body) == hwp_body


def test_extract_jbpsa_inline_candidates_parses_embedded_json():
    from src.crawler import _extract_jbpsa_inline_candidates

    base = "https://example.com/"
    html = (
        '<script>var list = [{"boardNO":12,"title":"가맹단체 가맹ㆍ탈퇴 규정",'
        '"fileName":"1709.hwp","fileOrgName":"104.가맹단체규정(2023.12.22.).hwp",'
        '"col_2_value":"2025.02.26. 개정","createdate":"2020-02-03"}];</script>'
    )
    cands = _extract_jbpsa_inline_candidates(
        html,
        f"{base}board.do?sub=32",
        "전북특별자치도장애인체육회",
    )
    assert len(cands) == 1
    assert cands[0].title == "가맹단체 가맹ㆍ탈퇴 규정"
    assert cands[0].date_str == "20250226"
    assert cands[0].download_url == f"{base}board/file/management_regulation/1709.hwp"


def test_crawl_alio_org_selects_latest_revision_file():
    from src.crawler import crawl_alio_org

    class _DummyResp:
        def __init__(self, status_code=200, json_data=None, text=""):
            self.status_code = status_code
            self._json = json_data
            self.text = text
            self.content = text.encode("utf-8")

        def json(self):
            return self._json

    class _DummyClient:
        def post(self, url, json=None, headers=None, timeout=None):
            return _DummyResp(
                json_data={
                    "status": "success",
                    "data": {
                        "page": {"totalPage": 1, "totalCount": 1},
                        "result": [
                            {
                                "idx": "53266",
                                "title": "조사 규정",
                                "reportFormNo": "21110",
                                "tableName": "COMM_RULE",
                                "idxName": "RULE_NO",
                                "bidType": "K1400",
                                "idate": "2026.03.18",
                            }
                        ],
                    },
                }
            )

        def get(self, url, headers=None, timeout=None):
            html = (
                '<a href="/download/rulefiledown.json?fileNo=215473">조사 규정(2025년도 03월 04일 개정).hwp</a>'
                '<a href="/download/rulefiledown.json?fileNo=232570">조사 규정(2026년도 03월 06일 개정).hwp</a>'
            )
            return _DummyResp(text=html)

    base = "https://" + "example.test"
    cands = crawl_alio_org(
        {
            "org_name": "스포츠윤리센터",
            "url": f"{base}/item/itemOrganList.do?apbaId=C1331&reportFormRootNo=21110",
        },
        _DummyClient(),
    )
    assert len(cands) == 1
    assert cands[0].title == "조사 규정"
    assert cands[0].date_str == "20260306"
    assert cands[0].download_url.endswith("fileNo=232570")


def test_sanitize_token_and_board_detail_title_filter():
    from src.crawler import _extract_board_detail_candidates_from_html, sanitize_token

    assert sanitize_token("국민체육진흥기금 보조금 사용 및 정산 지침(2025) 작성일 2025.09.09 조회수 2,147") == "국민체육진흥기금보조금사용및정산지침"

    class _DummyResp:
        def __init__(self, url, text):
            self.status_code = 200
            self.url = url
            self.text = text
            self.content = text.encode("utf-8")

    class _DummyClient:
        def get(self, url, headers=None, timeout=None):
            return _DummyResp(url, '<a href="/include/download.php?FILE_SEQ=1">규정.pdf</a>')

    list_html = (
        '<a href="pds_view.html?seq=1">2025 연감 작성일 2026.03.19 조회수 100</a>'
        '<a href="pds_view.html?seq=2">2022 KUSF 대학스포츠 운영 규정 및 운영세칙 작성일 2022.08.16 조회수 500</a>'
    )
    base = "https://" + "example.test"
    cands = _extract_board_detail_candidates_from_html(
        list_html,
        f"{base}/news/pds.html",
        {
            "org_name": "한국대학스포츠협의회",
            "title_filter_keywords": ["대학스포츠 운영 규정", "운영세칙"],
            "max_files": 5,
        },
        _DummyClient(),
    )
    assert len(cands) == 1
    assert cands[0].title == "2022 KUSF 대학스포츠 운영 규정 및 운영세칙"
    assert cands[0].date_str == "20220816"


def test_sports_portal_filedownload_supports_downfile_do_and_strips_material_icon():
    from src.crawler import crawl_sports_portal_filedownload

    class _DummyResp:
        def __init__(self, url, text):
            self.status_code = 200
            self.url = url
            self.text = text
            self.content = text.encode("utf-8")

        def raise_for_status(self):
            return None

    html = (
        '<script>function fileDown(id){location.href="/common/downFile.do?selectedId="+id;}</script>'
        '<table><tr><td><a onclick="fileDown(\'2682\')">정관.pdf <i>save_alt</i></a></td></tr></table>'
    )
    base = "https://" + "example.test"

    class _DummyClient:
        def get(self, url, headers=None, timeout=None):
            return _DummyResp(url, html)

    cands = crawl_sports_portal_filedownload(
        {"org_name": "대한루지경기연맹", "url": f"{base}/contents/def/selectRuleFedeView.do", "max_pages": 1},
        _DummyClient(),
    )
    assert len(cands) == 1
    assert cands[0].title == "정관"
    assert cands[0].download_url == f"{base}/common/downFile.do?selectedId=2682"


def test_extract_tabbed_html_article_candidates_strips_hidden_style():
    from src.crawler import _extract_tabbed_html_article_candidates

    html = (
        '<a href="javascript:goDiv(\'a\')">규약</a>'
        '<a href="javascript:goDiv(\'b\')">인사규정</a>'
        '<div id="a">' + ("<p>제1조(목적) 가나다라마바사</p><p>제2조(명칭) 아자차카</p><p>제3조(사무소) 타파하</p>" * 4) + "</div>"
        '<div id="b" style="display:none;">' + ("<p>제1조(목적) 인사규정</p><p>제2조(적용) 직원</p><p>제3조(임용) 절차</p>" * 4) + "</div>"
    )
    base = "https://" + "example.test"
    cands = _extract_tabbed_html_article_candidates(html, f"{base}/intro/prov.php", "대구광역시태권도협회")
    assert len(cands) == 2
    assert {c.title for c in cands} == {"규약", "인사규정"}
    b_cand = next(c for c in cands if c.title == "인사규정")
    assert "display:none" not in (b_cand.inline_html or "")


def test_extract_download_elements_handles_js_download_board_down_and_excludes_viewers():
    from bs4 import BeautifulSoup
    from src.crawler import _extract_download_elements

    html = (
        '<a href="javascript:file_download(\'./download.php?bo_table=data&wr_id=311&no=0\', \'a.pdf\')">정관.pdf</a>'
        '<a href="./process/board_down.php?idx=4705">규정.pdf</a>'
        '<a href="/program/amibbs/bbsExe.php?idx=10903">경남탁구협회 규약.hwp</a>'
        '<a href="/viewer/microsoft.com/download">뷰어</a>'
    )
    elems = _extract_download_elements(BeautifulSoup(html, "html.parser"))
    hrefs = [h for _, h in elems]
    assert "./download.php?bo_table=data&wr_id=311&no=0" in hrefs
    assert "./process/board_down.php?idx=4705" in hrefs
    assert "/program/amibbs/bbsExe.php?idx=10903" in hrefs
    assert not any("microsoft.com" in h for h in hrefs)



