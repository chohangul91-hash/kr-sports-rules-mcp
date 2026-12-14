"""시·도 단위 회원종목단체 스키마, 동적 별칭 해석, 6개 그룹 표시, 자동 발굴 파서 오프라인 단위 테스트."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from scripts.discover_regional_members import (
    EXCLUDED_DOMAINS,
    extract_member_links_from_html,
    extract_sport_and_suffix,
    is_excluded_external_url,
    merge_discovered_into_sources,
    normalize_regional_member_org,
)
from src.crawler import ADAPTERS, REGIONAL_MEMBER_SOURCES_PATH
from src.rules_service import (
    _expand_regional_member_candidates,
    _is_regional_member_org,
    _resolve_exact_org,
    svc_list_available_regulations,
)

SCHEME = "https://"


def test_regional_member_sources_schema() -> None:
    assert REGIONAL_MEMBER_SOURCES_PATH.exists(), "db/regional_member_sources.json 파일이 필요합니다."
    cfg = json.loads(REGIONAL_MEMBER_SOURCES_PATH.read_text(encoding="utf-8"))
    sources = cfg.get("sources", [])
    assert len(sources) >= 10
    seen_orgs: set[str] = set()
    for src in sources:
        for key in ("org_name", "region", "sport", "group", "adapter", "url", "homepage", "enabled"):
            assert key in src, f"필수 키 누락: {key} ({src.get('org_name')})"
        assert src["group"] == "시·도종목단체"
        assert src["adapter"] in ADAPTERS, f"알 수 없는 어댑터: {src['adapter']}"
        assert src["org_name"] not in seen_orgs, f"중복 단체: {src['org_name']}"
        seen_orgs.add(src["org_name"])


def test_is_regional_member_org_classification() -> None:
    assert _is_regional_member_org("서울특별시축구협회") is True
    assert _is_regional_member_org("경기도태권도협회") is True
    assert _is_regional_member_org("강원특별자치도축구협회") is True
    assert _is_regional_member_org("부산광역시검도회") is True
    assert _is_regional_member_org("서울특별시체육회") is False
    assert _is_regional_member_org("경기도장애인체육회") is False
    assert _is_regional_member_org("대한축구협회") is False
    assert _is_regional_member_org("대한태권도협회") is False


def test_dynamic_regional_member_alias_resolution(tmp_path: Path) -> None:
    candidates = _expand_regional_member_candidates("서울축구협회")
    assert "서울특별시축구협회" in candidates

    candidates_gw = _expand_regional_member_candidates("강원도축구협회")
    assert "강원특별자치도축구협회" in candidates_gw

    db_path = tmp_path / "test_alias.db"
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE regulations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            org_name TEXT NOT NULL,
            doc_type TEXT NOT NULL,
            effective_date TEXT,
            category TEXT DEFAULT 'admin',
            is_latest INTEGER DEFAULT 1
        );
        INSERT INTO regulations (org_name, doc_type, effective_date)
        VALUES
            ('대한축구협회', '정관', '20260101'),
            ('서울특별시축구협회', '규약', '20260101'),
            ('경기도태권도협회', '규약', '20260101'),
            ('강원특별자치도축구협회', '규약', '20260101');
        """
    )
    assert _resolve_exact_org(conn, "서울축구협회") == ("exact", "서울특별시축구협회")
    assert _resolve_exact_org(conn, "경기태권도협회") == ("exact", "경기도태권도협회")
    assert _resolve_exact_org(conn, "강원축구협회") == ("exact", "강원특별자치도축구협회")
    assert _resolve_exact_org(conn, "서울특별시축구협회") == ("exact", "서울특별시축구협회")
    conn.close()


def test_list_available_regulations_includes_regional_member_group(tmp_path: Path) -> None:
    db_path = tmp_path / "test_member.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE regulations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            org_name TEXT NOT NULL,
            doc_type TEXT NOT NULL,
            effective_date TEXT,
            category TEXT DEFAULT 'admin',
            is_latest INTEGER DEFAULT 1
        );
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            regulation_id INTEGER NOT NULL,
            content TEXT DEFAULT ''
        );
        INSERT INTO regulations (org_name, doc_type, effective_date, category, is_latest)
        VALUES
            ('대한축구협회', '정관', '20260101', 'admin', 1),
            ('서울특별시체육회', '정관', '20260101', 'admin', 1),
            ('서울특별시축구협회', '규약', '20260101', 'admin', 1),
            ('경기도태권도협회', '규약', '20260101', 'admin', 1);
        """
    )
    conn.commit()
    conn.close()

    res = svc_list_available_regulations(db_path=db_path)
    assert res.is_error is False
    assert "시·도종목단체 2" in res.text
    assert "## 시·도종목단체" in res.text
    assert "서울특별시축구협회(1)" in res.text
    assert "경기도태권도협회(1)" in res.text


def test_discover_sport_and_region_normalization() -> None:
    assert extract_sport_and_suffix("대한축구협회") == ("축구", "협회")
    assert extract_sport_and_suffix("대한검도회") == ("검도", "회")
    assert extract_sport_and_suffix("대한빙상경기연맹") == ("빙상", "연맹")
    assert extract_sport_and_suffix("대한민국농구협회") == ("농구", "협회")

    assert normalize_regional_member_org("서울", "축구", "협회") == ("서울특별시축구협회", "서울특별시", "축구")
    assert normalize_regional_member_org("강원도축구협회", "축구", "협회") == (
        "강원특별자치도축구협회",
        "강원특별자치도",
        "축구",
    )
    assert normalize_regional_member_org("전북지부", "태권도", "협회") == (
        "전북특별자치도태권도협회",
        "전북특별자치도",
        "태권도",
    )
    assert normalize_regional_member_org("서울특별시체육회", "축구", "협회") is None
    assert normalize_regional_member_org("경기도장애인체육회", "축구", "협회") is None


def test_extract_member_links_from_html_and_exclusions() -> None:
    blocked_domain = EXCLUDED_DOMAINS[0]
    html = f"""
    <html><body>
      <select name="family">
        <option value="{SCHEME}seoul.local/">서울</option>
        <option value="{SCHEME}gyeonggi.local/">경기도축구협회</option>
        <option value="{SCHEME}national.local/sub">서울 본회</option>
        <option value="{SCHEME}www.{blocked_domain}/seoulfa">서울축구협회</option>
      </select>
      <a href="{SCHEME}busan.local/">부산광역시축구협회</a>
      <a href="{SCHEME}daegu.local/">대구광역시체육회</a>
    </body></html>
    """
    hits = extract_member_links_from_html(html, f"{SCHEME}national.local/", "대한축구협회")
    by_org = {h["org_name"]: h for h in hits}
    assert set(by_org.keys()) == {"서울특별시축구협회", "경기도축구협회", "부산광역시축구협회"}
    assert by_org["서울특별시축구협회"]["homepage"] == f"{SCHEME}seoul.local/"
    assert is_excluded_external_url(f"{SCHEME}www.{blocked_domain}/watch", "national.local") is True
    assert is_excluded_external_url(f"{SCHEME}national.local/about", "national.local") is True


def test_merge_discovered_preserves_curated_entries(tmp_path: Path) -> None:
    target = tmp_path / "regional_member_sources.json"
    target.write_text(
        json.dumps(
            {
                "sources": [
                    {
                        "org_name": "경기도축구협회",
                        "region": "경기도",
                        "sport": "축구",
                        "group": "시·도종목단체",
                        "adapter": "regional_auto",
                        "url": f"{SCHEME}curated.local/rules",
                        "homepage": f"{SCHEME}curated.local/",
                        "discover_from_homepage": False,
                        "enabled": True,
                    },
                    {
                        "org_name": "서울특별시축구협회",
                        "region": "서울특별시",
                        "sport": "축구",
                        "group": "시·도종목단체",
                        "adapter": "regional_auto",
                        "url": f"{SCHEME}seoul.local/",
                        "homepage": f"{SCHEME}seoul.local/",
                        "discover_from_homepage": True,
                        "enabled": True,
                    },
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    probed = [
        {
            "org_name": "경기도축구협회",
            "region": "경기도",
            "sport": "축구",
            "homepage": f"{SCHEME}curated.local/",
            "url": f"{SCHEME}changed.local/",
            "adapter": "regional_auto",
            "candidates": 5,
            "ok": True,
        },
        {
            "org_name": "서울특별시축구협회",
            "region": "서울특별시",
            "sport": "축구",
            "homepage": f"{SCHEME}seoul.local/",
            "url": f"{SCHEME}seoul.local/rules",
            "adapter": "regional_auto",
            "candidates": 10,
            "ok": True,
        },
        {
            "org_name": "인천광역시축구협회",
            "region": "인천광역시",
            "sport": "축구",
            "homepage": f"{SCHEME}incheon.local/",
            "url": f"{SCHEME}incheon.local/bbs/rule",
            "adapter": "regional_auto",
            "candidates": 8,
            "ok": True,
        },
        {
            "org_name": "제주특별자치도축구협회",
            "region": "제주특별자치도",
            "sport": "축구",
            "homepage": f"{SCHEME}jeju.local/",
            "url": f"{SCHEME}jeju.local/",
            "adapter": "regional_auto",
            "candidates": 0,
            "ok": False,
        },
    ]

    added, updated = merge_discovered_into_sources(target, probed)
    assert added == 1
    assert updated == 1

    saved = json.loads(target.read_text(encoding="utf-8"))["sources"]
    by_org = {s["org_name"]: s for s in saved}
    assert by_org["경기도축구협회"]["url"] == f"{SCHEME}curated.local/rules"
    assert by_org["서울특별시축구협회"]["url"] == f"{SCHEME}seoul.local/rules"
    assert by_org["서울특별시축구협회"]["discover_from_homepage"] is False
    assert "인천광역시축구협회" in by_org
    assert "제주특별자치도축구협회" not in by_org


def test_html_body_regulation_extraction_and_parsing(tmp_path: Path) -> None:
    import httpx
    from src.crawler import _extract_html_article_candidate, download_candidate
    from src.parser import parse_single_file

    sample_html = """
    <html><body>
      <header><nav>메뉴1 메뉴2</nav></header>
      <div id="content">
        <h2>부산광역시축구협회 규약</h2>
        <p>개정 2026.03.01.</p>
        <p>제1조(목적) 이 규약은 부산광역시 축구 발전을 목적으로 한다.</p>
        <p>제2조(명칭) 본회는 부산광역시축구협회라 칭한다.</p>
        <p>제3조(사무소) 본회의 사무소는 부산광역시에 둔다.</p>
      </div>
      <footer>저작권 안내</footer>
    </body></html>
    """
    cand = _extract_html_article_candidate(sample_html, f"{SCHEME}busanfa.local/rules", "부산광역시축구협회")
    assert cand is not None
    assert cand.preferred_ext == ".html"
    assert cand.inline_html is not None
    assert cand.date_str == "20260301"

    state: dict = {"files": {}}
    with httpx.Client() as client:
        res = download_candidate(cand, client, state, raw_docs_dir=tmp_path)
    assert res.status == "downloaded"
    assert res.filepath.suffix == ".html"
    assert res.filepath.exists()

    parsed = parse_single_file(res.filepath, parsed_json_dir=tmp_path / "parsed")
    assert parsed["article_count"] == 3
    assert parsed["org_name"] == "부산광역시축구협회"


def test_council_filter_blocks_gov_and_allows_esports() -> None:
    gov_host = "city." + "go.kr"
    esports_host = "citye" + "sports.or.kr"
    district_host = "district" + "7330.com"
    assert is_excluded_external_url(f"{SCHEME}{gov_host}/main", "council.local") is True
    assert is_excluded_external_url(f"{SCHEME}{esports_host}/regulations", "council.local") is False
    assert is_excluded_external_url(f"{SCHEME}{district_host}/board", "council.local") is True


def test_normalize_doc_type_and_sanitize_token_strip_web_ui_artifacts() -> None:
    from src.crawler import sanitize_token
    from src.db_builder import normalize_doc_type

    assert normalize_doc_type("부산광역시장애인체육회", "구군지회운영규정자세히보기", 15) == "구군지회운영규정"
    assert normalize_doc_type("부산광역시장애인체육회", "규약자세히보기", 40) == "규약"
    assert normalize_doc_type("부산광역시검도회", "규약확인", 30) == "규약"
    assert normalize_doc_type("울산광역시검도회", "회장선거관리규정확인", 20) == "회장선거관리규정"
    assert (
        normalize_doc_type("인천광역시검도회", "첨부파일인천광역시검도회회칙및심사규정", 25)
        == "인천광역시검도회회칙및심사규정"
    )
    assert normalize_doc_type("테스트단체", "본인확인", 5) == "본인확인"

    assert sanitize_token("구군지회운영규정 자세히보기") == "구군지회운영규정"
    assert sanitize_token("첨부파일 인천광역시검도회 회칙") == "인천광역시검도회회칙"
    assert sanitize_token("스포츠공정위원회규정 확인") == "스포츠공정위원회규정"


def test_run_crawler_includes_regional_sources_and_fallback_mapping(
    monkeypatch, tmp_path: Path
) -> None:
    import src.crawler as crawler_mod
    from src.crawler import CrawlResult, collect_failed_fallback_targets

    central = tmp_path / "sources.json"
    regional = tmp_path / "regional_sources.json"
    members = tmp_path / "regional_member_sources.json"
    state_p = tmp_path / "crawler_state.json"

    central.write_text(
        json.dumps({"sources": [{"org_name": "대한체육회", "adapter": "regional_auto", "url": f"{SCHEME}a.local", "enabled": True}]}),
        encoding="utf-8",
    )
    regional.write_text(
        json.dumps({"sources": [{"org_name": "경기도체육회", "adapter": "regional_auto", "url": f"{SCHEME}b.local", "enabled": True}]}),
        encoding="utf-8",
    )
    members.write_text(
        json.dumps({"sources": [{"org_name": "서울특별시골프협회", "adapter": "regional_auto", "url": f"{SCHEME}c.local", "enabled": True}]}),
        encoding="utf-8",
    )

    seen_orgs: list[str] = []

    def fake_crawl_single(src, state, state_lock, raw_docs_dir):
        seen_orgs.append(src["org_name"])
        if src["org_name"] == "경기도체육회":
            return [
                CrawlResult(
                    org_name="경기도체육회",
                    title="(목록 조회 실패)",
                    filename="",
                    filepath=raw_docs_dir,
                    size_bytes=0,
                    sha256="",
                    status="failed",
                    error="timeout",
                )
            ]
        return []

    monkeypatch.setattr(crawler_mod, "SOURCES_PATH", central)
    monkeypatch.setattr(crawler_mod, "REGIONAL_SOURCES_PATH", regional)
    monkeypatch.setattr(crawler_mod, "REGIONAL_MEMBER_SOURCES_PATH", members)
    monkeypatch.setattr(crawler_mod, "_crawl_single_source", fake_crawl_single)

    results = crawler_mod.run_crawler(
        sources_path=central,
        raw_docs_dir=tmp_path / "raw",
        state_path=state_p,
        max_workers=1,
        include_regional=True,
        include_regional_members=True,
    )
    assert set(seen_orgs) == {"대한체육회", "경기도체육회", "서울특별시골프협회"}
    failed_files, failed_orgs = collect_failed_fallback_targets(results, state_path=state_p)
    assert failed_files == []
    assert failed_orgs == ["경기도체육회"]


def test_crawl_date_is_not_kept_as_effective_date_on_later_rebuild(tmp_path: Path) -> None:
    """수집일로 채워진 시행일은 DB를 며칠 뒤 다시 만들어도 본문 날짜로 복구되어야 한다."""
    import sqlite3

    from src.db_builder import build_database

    def doc(source_file: str, date: str, addendum: str) -> dict:
        chunk = {"article_num": "제1조", "article_title": "목적", "chapter": "", "has_table": False}
        return {
            "org_name": "가상시축구협회", "doc_type": "규약", "effective_date": date,
            "source_file": source_file, "file_format": ".pdf", "kordoc_converted": True,
            "article_count": 1, "annex_count": 0,
            "chunks": [
                {**chunk, "chunk_type": "article", "content": f"제1조(목적) 이 규약은 협회 운영을 정한다. {date}"},
                {**chunk, "chunk_type": "addendum", "article_num": "부칙", "content": addendum},
            ],
        }

    parsed = tmp_path / "parsed"
    parsed.mkdir()
    old_file, new_file = "가상시축구협회_구규약_20240601.pdf", "가상시축구협회_규약_20240213.pdf"
    old = doc(old_file, "20240601", "부칙 이 규약은 2022. 2. 25.부터 시행한다.")
    new = doc(new_file, "20240213", "부칙 이 규약은 2024. 2. 13.부터 시행한다.")
    for name, data in (("old", old), ("new", new)):
        (parsed / f"{name}.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({"files": {
            "a": {"saved_filename": old_file, "updated_at": "2024-06-01T10:00:00"},
            "b": {"saved_filename": new_file, "updated_at": "2024-06-01T10:00:00"},
        }}),
        encoding="utf-8",
    )
    db = tmp_path / "out.db"
    build_database(parsed_json_dir=parsed, db_path=db, crawler_state_path=state)
    conn = sqlite3.connect(str(db))
    rows = dict((r[0], (r[1], r[2])) for r in conn.execute("SELECT source_file, effective_date, is_latest FROM regulations"))
    conn.close()
    assert rows[old_file] == ("20220225", 0)
    assert rows[new_file] == ("20240213", 1)
