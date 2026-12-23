"""2026-12-22 자동 갱신에서 드러난 제목·중복·비규정 문서 회귀 테스트.

GitHub 실행기는 매번 빈 폴더에 새로 내려받으므로, 로컬에 쌓인 파일로는 보이지 않던 문제들입니다.
"""
import io
import json
import sqlite3
import sys
import threading
import zipfile
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import check_db_diff
from src import crawler, kpc_crawler, parser
from src.crawler import RegulationCandidate
from src.db_builder import (
    _complete_truncated_title,
    _strip_own_org_prefix,
    build_database,
    is_non_regulation_doc,
    recover_doc_title,
)

PDF = b"%PDF-1.4\n" + b"x" * 300


def _client(files):
    """주소별 (본문, 원본 파일명)을 돌려주는 대역 서버."""

    def handler(req):
        body, name = files[str(req.url)]
        return httpx.Response(200, content=body, headers={"content-disposition": f"attachment; filename*=UTF-8''{quote(name)}"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def _download(tmp_path, items):
    files = {f"https://e.kr/d/{i}": (PDF + bytes([65 + i]) * 50, name) for i, (_, name) in enumerate(items)}
    state = {}
    with _client(files) as client:
        return [
            crawler.download_candidate(
                RegulationCandidate("대한태권도협회", title, f"https://e.kr/d/{i}", "https://e.kr"), client, state, tmp_path
            ).filename
            for i, (title, _) in enumerate(items)
        ]


def test_colliding_titles_keep_board_title_over_code_like_filename(tmp_path):
    names = _download(tmp_path, [("겨루기 경기규칙 (2026년)", "2026.pdf"), ("겨루기 경기규칙 (2025년)", "g_2025.pdf")])
    assert names[0] == "대한태권도협회_겨루기경기규칙_00000000.pdf"
    assert names[1].startswith("대한태권도협회_겨루기경기규칙_00000000_") and "g_2025" not in names[1]


def test_colliding_titles_still_use_meaningful_filename(tmp_path):
    names = _download(tmp_path, [("협회 규정", "a.pdf"), ("협회 규정", "여비규정.pdf")])
    assert names[1] == "대한태권도협회_여비규정_00000000.pdf"


def test_document_is_not_skipped_when_another_file_took_its_name(tmp_path):
    """저장 기록 두 개가 같은 파일명을 가리켜도, 빈 폴더에서 다시 받을 때 둘 다 저장되어야 한다."""
    name = "대한주짓수회_자격검정규정_20201103.pdf"
    files = {"https://e.kr/a": (PDF + b"A" * 60, ""), "https://e.kr/b": (PDF + b"B" * 60, "")}
    state = {"files": {u: {"sha256": crawler.sha256_bytes(b), "saved_filename": name} for u, (b, _) in files.items()}}
    with _client(files) as client:
        results = [
            crawler.download_candidate(RegulationCandidate("대한주짓수회", "자격검정규정", u, "r", date_str="20201103"), client, state, tmp_path)
            for u in files
        ]
        again = crawler.download_candidate(
            RegulationCandidate("대한주짓수회", "자격검정규정", "https://e.kr/b", "r", date_str="20201103"), client, state, tmp_path
        )
    assert len({r.filename for r in results}) == 2 and len(list(tmp_path.iterdir())) == 2
    assert [r.status for r in results] == ["updated", "updated"] and again.status == "skipped"


@pytest.mark.parametrize(
    "name, expected",
    [
        ("kd_rule_1_e.hwp", ""),
        ("g_2025.pdf", ""),
        ("admin_20260420153482.hwp", ""),
        ("이사회+운영+규정.hwp", "이사회 운영 규정"),
        ("1. 여비규정.hwp", "여비규정"),
        ("정관+1.hwp", "정관+1"),
    ],
)
def test_original_stem(name, expected):
    assert crawler._original_stem(name) == expected


def test_search_result_duplicate_keeps_untruncated_title():
    base = "https://www.korswim.co.kr/bbs/download.php?bo_table=66&wr_id=44&no=0"
    cands = [
        RegulationCandidate("대한수영연맹", "수영등급제 지도자 검", base + "&sfl=wr_subject&stx=%EC%A0%95%EA%B4%80&sop=and", "r"),
        RegulationCandidate("대한수영연맹", "수영등급제 지도자 검정관리 운영규정", base + "&page=3", "r"),
        RegulationCandidate("대한수영연맹", "다른 규정", base.replace("44", "45"), "r"),
    ]
    assert [c.title for c in crawler._merge_duplicate_candidates(cands)] == ["수영등급제 지도자 검정관리 운영규정", "다른 규정"]


def test_repeated_search_results_do_not_use_up_the_limit():
    url = "https://www.kgdagolf.or.kr/bbs/download.php?bo_table={}&wr_id={}&no=0"
    cands = [RegulationCandidate("경기도골프협회", "경기인 등록 규정", url.format("notice", 1) + f"&sfl=wr_subject&stx={i}", "r") for i in range(6)]
    cands.append(RegulationCandidate("경기도골프협회", "경기도 대표선수 선발 규정", url.format("competition", 232), "r"))
    assert len(crawler._select_prioritized(cands, ["정관"], 3)) == 2


def test_state_key_keeps_paging_outside_board_download():
    assert "page=2" in crawler._normalize_state_key_url("https://e.kr/file/view.do?id=1&page=2")


def test_regulation_links_in_post_body_are_collected():
    html = """<a href="/files/39039">사무처 여비규정230623개정.pdf</a>
      <a href="https://cdn.kr/a.pdf">● 복무규정(20200212) </a><a href="https://cdn.kr/b.hwp">여비규정.hwp</a>
      <a href="https://cdn.kr/c.pdf">참가 신청 안내</a>
      <a href="https://cdn.kr/d.pdf">200) 주짓수사범 자격검정 관리운영규정(20201103제정)</a>"""
    elems = crawler._extract_download_elements(crawler.BeautifulSoup(html, "html.parser"))
    assert crawler._linked_regulations(elems, "/files/39039") == [
        ("복무규정(20200212)", "https://cdn.kr/a.pdf"),
        ("주짓수사범 자격검정 관리운영규정(20201103제정)", "https://cdn.kr/d.pdf"),
    ]


def test_zip_skips_macos_resource_files(tmp_path):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("규정/정관.pdf", PDF)
        zf.writestr("규정/._정관.pdf", PDF + b"junk")
    with _client({"https://e.kr/z": (buf.getvalue(), "전문.zip")}) as client:
        crawler.download_candidate(RegulationCandidate("부산광역시체육회", "전문", "https://e.kr/z", "r"), client, {}, tmp_path)
    assert [p.name for p in tmp_path.iterdir()] == ["부산광역시체육회_정관_00000000.pdf"]


def _doc(*lines):
    return [
        {"chunk_type": "preamble", "content": "\n".join(lines)},
        {"chunk_type": "article", "article_num": "제1조", "content": "제1조(목적) 이 규정은 …"},
    ]


@pytest.mark.parametrize(
    "org, title, lines, expected",
    [
        ("강원특별자치도검도회", "kd_rule_1_g", ["심사위원회 내규"], "심사위원회내규"),
        ("충청남도검도회", "kd_rule_1_e", ["선수선발 내규"], "선수선발내규"),
        ("대한씨름협회", "선거관련규정및세칙등안내", ["2020.12.08.", "회장선거관리규정", "대한씨름협회 회장선거관리규정"], "회장선거관리규정"),
        ("대한씨름협회", "제42대통합씨름협회회장선거관리규정,회장선거관리규정,회장선거관리세칙", ["회장선거관리규정", "사단법인 통합씨름협회"], "회장선거관리규정"),
        ("대한역도연맹", "심판위원회규정,심판원규정", ["대한역도연맹", "공인 심판원 규정"], "심판위원회규정,심판원규정"),
        ("대한주짓수회", "사무처관련규정", ["대한주짓수회", "여비규정", "제정 2020. 2. 12."], "여비규정"),
    ],
)
def test_filename_titles_are_recovered_from_body(org, title, lines, expected):
    assert recover_doc_title(org, title, _doc(*lines)) == expected


@pytest.mark.parametrize(
    "org, title, lines, orig, expected",
    [
        ("부산광역시체육회", "부산광역시체육회실업팀설치및운", ["부산광역시체육회", "실업팀 설치 및 운영 규정"], "", "실업팀설치및운영규정"),
        ("부산광역시체육회", "부산광역시체육회수탁체육시설운여", ["부산광역시체육회", "수탁체육시설 운영 규정"], "", "수탁체육시설운영규정"),
        ("대한볼링협회", "볼링코치양성시행", ["총칙"], "볼링코치 양성 시행세칙26.06.15..pdf", "볼링코치양성시행세칙"),
        ("대한축구협회", "K3.K4리그", ["K3.K4리그", "클럽라이선스 규정"], "", "K3.K4리그클럽라이선스규정"),
        # 온전한 제목과 관련 없는 본문은 건드리지 않는다
        ("대한체육회", "정관", ["정관", "제정"], "", "정관"),
        ("대한세팍타크로협회", "강화훈련계획", ["여비규정"], "여비규정.pdf", "강화훈련계획"),
        ("대한아이스하키협회", "감사규", ["감사규정감사규정"], "", "감사규"),
    ],
)
def test_truncated_titles_are_completed(org, title, lines, orig, expected):
    assert _complete_truncated_title(org, title, _doc(*lines), orig) == expected


def test_truncated_edition_is_left_to_edition_merge():
    chunks = _doc("K3.K4리그", "클럽라이선스 규정")
    assert _complete_truncated_title("대한축구협회", "K3.K4리그", chunks, "", {"k3k4리그규정"}) == "K3.K4리그"


@pytest.mark.parametrize(
    "org, title, expected",
    [
        ("대한사이클연맹", "대한사이클연맹정관", "정관"),
        ("경상남도장애인체육회", "경남장애인체육회가맹단체운영규정", "가맹단체운영규정"),
        ("충청북도체육회", "충북체육회관관리규정", "체육회관관리규정"),
        ("대한역도연맹", "역도정관", "정관"),
        ("경상북도야구소프트볼협회", "경북야구소프트볼협회규정", "경북야구소프트볼협회규정"),
        ("경기도태권도협회", "경기도태권도협회원로복지연금위원회규정", "경기도태권도협회원로복지연금위원회규정"),
        ("대한체육회", "대한체육회장배대회", "대한체육회장배대회"),
    ],
)
def test_own_org_prefix(org, title, expected):
    assert _strip_own_org_prefix(title, org) == expected


@pytest.mark.parametrize(
    "title, articles, orig, post, expected",
    [
        ("2024년결산및2025년예산", 0, "2024년도 결산서.pdf", "[경영공시] 2024년 결산 및 2025년 예산", True),
        ("2026년청년사회서비스사업단제공인력모집", 0, "공고.pdf", "", True),
        ("e스포츠대회의경제적효과및조세혜택확대방안연구", 63, "보고서.pdf", "", True),
        ("경기인등록규정개정알림", 0, "공문.pdf", "", True),
        ("제41대회장선거안내", 62, "1대한씨름협회정관배포용.pdf", "제41대 회장 선거 안내", True),
        ("2021년스포츠윤리센터성폭력등폭력예방교육실시안내", 0, "", "", True),
        ("학교폭력가해학생선수대회참가등제재관련사항알림", 0, "학교폭력 가해학생선수 제재 관련 알림.hwp", "", True),
        ("임원공모", 0, "임원공모.hwp", "", True),
        ("선거관련규정및세칙등안내", 42, "3-1 대한씨름협회 회장선거관리규정(전문).hwp", "선거관련 규정 및 세칙 등 안내", False),
        ("예산관리내규", 12, "예산관리내규.hwp", "", False),
        ("검도경기운영요령_안내서", 0, "안내서.pdf", "", False),
        ("전라북도체육회장선거정책토론회운영지침", 0, "운영지침 안내.hwp", "", False),
        ("임원결격사유안내", 67, "[붙임2] 정관(20221111).hwp", "임원 결격사유 안내(추가)", False),
    ],
)
def test_non_regulation_posts(title, articles, orig, post, expected):
    assert is_non_regulation_doc(title, articles, orig_filename=orig, post_title=post) is expected


def test_ocr_cache_lookup_survives_too_long_names(monkeypatch):
    def too_long(self):
        raise OSError(36, "File name too long")

    monkeypatch.setattr(Path, "exists", too_long)
    assert parser._resolve_ocr_cache_path("가" * 80 + ".pdf.txt") is None


@pytest.mark.parametrize("bad, code", [(0, 0), (3, 0), (4, 1)])
def test_audit_blocks_filename_titles(monkeypatch, tmp_path, bad, code):
    titles = [f"kd_rule_1_{c}" for c in "abcd"[:bad]] + ["정관", "K3.K4리그클럽라이선스규정", "WorldAntiDopingCode2027"]
    snap = {
        "summary": {
            "db_version": "v", "built_at": "", "orgs": 1, "regulations": 1, "latest_regulations": 1, "chunks": 1,
            "empty_stub_total": 0, "dup_latest_pair_count": 0,
        },
        "latest_by_doc": {
            ("단체", t): {"org_name": "단체", "doc_type": t, "source_file": "", "article_count": 1,
                         "annex_info": {"has_seq_articles": False, "total_chars": 0}}
            for t in titles
        },
        "empty_stubs": {}, "dup_latest_pairs": [],
    }
    monkeypatch.setattr(check_db_diff, "_load_db_snapshot", lambda _p: snap)
    monkeypatch.setattr(check_db_diff, "find_unreadable_regs", lambda _p: [])
    db = tmp_path / "x.db"
    sqlite3.connect(db).close()
    assert check_db_diff.main(["--db", str(db), "--fail-on-issues"]) == code


def _parsed(parsed_dir, name, org, doc_type, source_file, lines, body, date="20260101"):
    chunks = [
        {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "\n".join(lines), "has_table": False},
        {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": body, "has_table": False},
    ]
    parsed_dir.mkdir(exist_ok=True)
    (parsed_dir / f"{name}.json").write_text(
        json.dumps(
            {"org_name": org, "doc_type": doc_type, "effective_date": date, "source_file": source_file, "file_format": "hwp",
             "article_count": 1, "annex_count": 0, "chunks": chunks},
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def _latest(db):
    conn = sqlite3.connect(db)
    rows = conn.execute("SELECT org_name, doc_type, source_file FROM regulations WHERE is_latest=1 ORDER BY 1, 2").fetchall()
    titles = conn.execute("SELECT DISTINCT org_name, doc_type FROM articles WHERE is_latest=1 ORDER BY 1, 2").fetchall()
    conn.close()
    assert titles == [r[:2] for r in rows], "조항 표의 규정명이 규정 표와 다름"
    return rows


def _old_db(tmp_path):
    """옛 제목 규칙으로 만들어진 기존 배포 DB."""
    old = tmp_path / "old"
    org = "경상남도장애인체육회"
    _parsed(old, "a", org, "이사회운영규정", f"{org}_이사회+운영+규정_20261222.hwp", ["이사회 운영 규정"], "제1조(목적) 이사회 운영")
    _parsed(old, "b", org, "인사규정", f"{org}_인사규정_20250101.hwp", ["인사규정"], "제1조(목적) 인사 관리")
    _parsed(old, "c", "강원특별자치도검도회", "심사위원회내규", "강원특별자치도검도회_kd_rule_1_g_20261222.hwp", ["심사위원회 내규"], "제1조(목적) 심사")
    db = tmp_path / "old.db"
    build_database(parsed_json_dir=old, db_path=db)
    conn = sqlite3.connect(db)
    for table in ("regulations", "articles"):
        conn.execute(f"UPDATE {table} SET doc_type='이사회+운영+규정' WHERE doc_type='이사회운영규정'")
        conn.execute(f"UPDATE {table} SET doc_type='kd_rule_1_g' WHERE doc_type='심사위원회내규'")
    conn.commit()
    conn.close()
    return db, org


def test_restore_does_not_bring_back_renamed_documents(tmp_path):
    fallback, org = _old_db(tmp_path)
    new = tmp_path / "new"
    _parsed(new, "a", org, "이사회운영규정", f"{org}_이사회운영규정_20261222.hwp", ["이사회 운영 규정"], "제1조(목적) 이사회 운영")
    db = tmp_path / "new.db"
    build_database(parsed_json_dir=new, db_path=db, fallback_db_path=fallback, failed_orgs=[org])
    assert _latest(db) == [
        ("강원특별자치도검도회", "심사위원회내규", "강원특별자치도검도회_kd_rule_1_g_20261222.hwp"),  # 통째로 빠진 단체도 제목은 정리
        (org, "이사회운영규정", f"{org}_이사회운영규정_20261222.hwp"),  # 새로 받은 문서만
        (org, "인사규정", f"{org}_인사규정_20250101.hwp"),  # 이번에 못 받은 규정은 보존
    ]


def test_kpc_document_is_not_skipped_when_another_file_took_its_name(tmp_path, monkeypatch):
    bodies = {"https://k.kr/1": PDF + b"A" * 60, "https://k.kr/2": PDF + b"B" * 60}
    monkeypatch.setattr(kpc_crawler, "_fetch_law_portal_doc", lambda job, _client: (bodies[job.portal_url], "20250101", ".pdf"))
    name = "대한장애인체육회_정관_20250101.pdf"
    state = {"files": {u: {"sha256": crawler.sha256_bytes(b), "saved_filename": name} for u, b in bodies.items()}}
    jobs = [kpc_crawler.KpcRuleJob(org_name="대한장애인체육회", title="정관", portal_url=u, hint_date=None) for u in bodies]
    saved = [kpc_crawler._save_kpc_doc(j, state, threading.Lock(), tmp_path)["file"] for j in jobs]
    assert len(set(saved)) == 2 and len(list(tmp_path.iterdir())) == 2


@pytest.mark.parametrize("skip, searched", [(False, True), (True, False)])
def test_site_wide_search_can_be_turned_off(skip, searched):
    seen = []

    def handler(req):
        seen.append(str(req.url))
        form = '<form action="/search" method="get"><input type="text" name="keyword"></form>'
        return httpx.Response(200, html=f"<html><body>{form}<p>{len(seen)}</p></body></html>")

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        crawler._fetch_paginated_pages("https://e.kr/rule", client, source={"org_name": "단체", "skip_site_search": skip})
    assert any("/search" in u for u in seen) is searched
