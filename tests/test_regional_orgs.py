"""시·도체육회(17개) 및 시·도장애인체육회(17개) 확장 기능 단위 테스트."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx

from src.crawler import (
    ADAPTERS,
    REGIONAL_SOURCES_PATH,
    crawl_regional_auto,
    discover_regulation_menu_urls,
)
from src.rules_service import (
    ORG_ALIASES,
    REGIONAL_PARA_COUNCILS,
    REGIONAL_SPORTS_COUNCILS,
    _resolve_exact_org,
    _resolve_org_alias,
    svc_list_available_regulations,
)


def _create_minimal_db(db_path: Path, orgs: list[tuple[str, str, str]]) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE regulations (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            org_name TEXT NOT NULL,
            doc_type TEXT NOT NULL,
            effective_date TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'admin',
            article_count INTEGER NOT NULL DEFAULT 1,
            annex_count INTEGER NOT NULL DEFAULT 0,
            is_latest INTEGER NOT NULL DEFAULT 1,
            legacy_warning TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            regulation_id INTEGER NOT NULL,
            org_name TEXT NOT NULL,
            doc_type TEXT NOT NULL,
            effective_date TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'admin',
            chunk_type TEXT NOT NULL DEFAULT 'article',
            article_num TEXT NOT NULL,
            article_title TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL,
            is_latest INTEGER NOT NULL DEFAULT 1,
            legacy_warning TEXT NOT NULL DEFAULT '',
            evidence_id TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE db_meta (key TEXT PRIMARY KEY, value TEXT);
        INSERT INTO db_meta VALUES ('db_version', 'test-regional');
        """
    )
    for idx, (org, doc, cat) in enumerate(orgs, start=1):
        cur = conn.execute(
            "INSERT INTO regulations (org_name, doc_type, effective_date, category) VALUES (?, ?, '20260101', ?)",
            (org, doc, cat),
        )
        reg_id = cur.lastrowid
        conn.execute(
            """
            INSERT INTO articles
                (regulation_id, org_name, doc_type, effective_date, category, article_num, article_title, content, evidence_id)
            VALUES (?, ?, ?, '20260101', ?, '제1조', '목적', '이 규정은 목적을 정한다.', ?)
            """,
            (reg_id, org, doc, cat, f"ev-{idx}"),
        )
    conn.commit()
    conn.close()


def test_regional_sources_schema_and_counts() -> None:
    assert REGIONAL_SOURCES_PATH.exists()
    data = json.loads(REGIONAL_SOURCES_PATH.read_text(encoding="utf-8"))
    sources = data.get("sources", [])
    assert len(sources) == 34

    names = [s["org_name"] for s in sources]
    assert len(set(names)) == 34

    sports_names = {s["org_name"] for s in sources if s.get("regional_group") == "시·도체육회"}
    para_names = {s["org_name"] for s in sources if s.get("regional_group") == "시·도장애인체육회"}
    assert sports_names == REGIONAL_SPORTS_COUNCILS
    assert para_names == REGIONAL_PARA_COUNCILS

    for s in sources:
        assert s["adapter"] in ADAPTERS
        assert s["url"].startswith(("http://", "https://"))
        assert s.get("enabled", True) is True


def test_regional_org_aliases_cover_all_34_orgs(tmp_path: Path) -> None:
    all_regional = REGIONAL_SPORTS_COUNCILS | REGIONAL_PARA_COUNCILS
    missing = all_regional - set(ORG_ALIASES.values())
    assert not missing

    assert _resolve_org_alias("서울체육회") == "서울특별시체육회"
    assert _resolve_org_alias("강원도체육회") == "강원특별자치도체육회"
    assert _resolve_org_alias("전라북도체육회") == "전북특별자치도체육회"
    assert _resolve_org_alias("서울시장애인체육회") == "서울특별시장애인체육회"
    assert _resolve_org_alias("SPSA") == "서울특별시장애인체육회"
    assert _resolve_org_alias("강원도장애인체육회") == "강원특별자치도장애인체육회"
    assert _resolve_org_alias("전라북도장애인체육회") == "전북특별자치도장애인체육회"

    db_path = tmp_path / "alias_test.db"
    _create_minimal_db(
        db_path,
        [
            ("대한체육회", "정관", "admin"),
            ("서울특별시체육회", "규약", "admin"),
            ("서울특별시장애인체육회", "규약", "admin"),
        ],
    )
    with sqlite3.connect(str(db_path)) as conn:
        conn.row_factory = sqlite3.Row
        assert _resolve_exact_org(conn, "서울시체육회") == ("exact", "서울특별시체육회")
        assert _resolve_exact_org(conn, "서울장애인체육회") == ("exact", "서울특별시장애인체육회")


def test_list_available_regulations_regional_grouping(tmp_path: Path) -> None:
    db_with_regional = tmp_path / "with_regional.db"
    _create_minimal_db(
        db_with_regional,
        [
            ("대한체육회", "정관", "admin"),
            ("서울특별시체육회", "규약", "admin"),
            ("경기도체육회", "스포츠공정위원회규정", "admin"),
            ("대한장애인체육회", "정관", "admin"),
            ("서울특별시장애인체육회", "규약", "admin"),
            ("국제농구연맹(FIBA)", "Official Basketball Rules", "international_rule"),
        ],
    )
    res = svc_list_available_regulations(db_path=db_with_regional)
    assert not res.is_error
    assert "국내 1·시·도체육회 2·장애인체육 1·시·도장애인체육회 1·국제 1" in res.text
    assert "## 국내 체육단체" in res.text
    assert "## 시·도체육회" in res.text
    assert "서울특별시체육회(1)" in res.text
    assert "## 국내 장애인체육단체" in res.text
    assert "## 시·도장애인체육회" in res.text
    assert "서울특별시장애인체육회(1)" in res.text
    assert "## 국제연맹(IF)" in res.text

    db_without_regional = tmp_path / "without_regional.db"
    _create_minimal_db(
        db_without_regional,
        [
            ("대한체육회", "정관", "admin"),
            ("대한장애인체육회", "정관", "admin"),
            ("국제농구연맹(FIBA)", "Official Basketball Rules", "international_rule"),
        ],
    )
    res2 = svc_list_available_regulations(db_path=db_without_regional)
    assert not res2.is_error
    assert "## 시·도체육회" not in res2.text
    assert "## 시·도장애인체육회" not in res2.text
    assert "국내 1·장애인체육 1·국제 1" in res2.text


def test_discover_regulation_menu_and_crawl_regional_auto_with_offset() -> None:
    pages: dict[str, str] = {
        "https://mock-regional.local/": """
            <html><body>
              <nav>
                <a href="/about/greeting">인사말</a>
                <a href="/privacy">개인정보처리방침</a>
                <a href="/archive/regulations">정관·규정</a>
                <a href="https://other-site.local/rules">외부링크</a>
              </nav>
            </body></html>
        """,
        "https://mock-regional.local/archive/regulations": """
            <html><body>
              <table>
                <tr>
                  <td>서울특별시체육회 규약 (2026.01.10)</td>
                  <td><a href="/files/bylaw_20260110.pdf">다운로드</a></td>
                </tr>
              </table>
              <div class="paging">
                <a href="/archive/regulations?offset=10">2</a>
              </div>
            </body></html>
        """,
        "https://mock-regional.local/archive/regulations?offset=10": """
            <html><body>
              <table>
                <tr>
                  <td>스포츠공정위원회 규정 (2026.02.15)</td>
                  <td><a href="/files/fairness_20260215.hwp">다운로드</a></td>
                </tr>
              </table>
            </body></html>
        """,
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        html = pages.get(str(request.url))
        if html is None:
            return httpx.Response(404, text="Not Found")
        return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})

    transport = httpx.MockTransport(_handler)
    with httpx.Client(transport=transport, follow_redirects=True) as client:
        discovered = discover_regulation_menu_urls("https://mock-regional.local/", client)
        assert discovered == ["https://mock-regional.local/archive/regulations"]

        source = {
            "org_name": "서울특별시체육회",
            "url": "https://mock-regional.local/",
            "adapter": "regional_auto",
            "discover_from_homepage": True,
            "priority_keywords": ["규약", "스포츠공정위원회"],
        }
        cands = crawl_regional_auto(source, client)
        dl_urls = {c.download_url for c in cands}
        assert "https://mock-regional.local/files/bylaw_20260110.pdf" in dl_urls
        assert "https://mock-regional.local/files/fairness_20260215.hwp" in dl_urls
