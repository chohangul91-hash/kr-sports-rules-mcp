"""scripts/check_db_diff.py 회귀 Diff 게이트 단위 테스트."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from scripts.check_db_diff import audit_single_db, diff_databases, main


def _create_mini_db(
    db_path: Path,
    regs: list[dict],
    chunks: list[dict],
    db_version: str = "v1",
    built_at: str = "2026-12-17",
) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE db_meta (key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE regulations (
            id INTEGER PRIMARY KEY,
            org_name TEXT,
            doc_type TEXT,
            effective_date TEXT,
            category TEXT,
            source_file TEXT,
            file_format TEXT,
            kordoc_converted INTEGER DEFAULT 0,
            article_count INTEGER DEFAULT 0,
            annex_count INTEGER DEFAULT 0,
            is_latest INTEGER DEFAULT 1,
            legacy_warning TEXT DEFAULT ''
        );
        CREATE TABLE articles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            regulation_id INTEGER,
            org_name TEXT,
            doc_type TEXT,
            effective_date TEXT,
            category TEXT,
            is_latest INTEGER DEFAULT 1,
            legacy_warning TEXT DEFAULT '',
            chunk_type TEXT,
            article_num TEXT,
            article_title TEXT DEFAULT '',
            chapter TEXT DEFAULT '',
            content TEXT,
            has_table INTEGER DEFAULT 0,
            evidence_id TEXT DEFAULT ''
        );
        """
    )
    conn.execute("INSERT INTO db_meta VALUES ('db_version', ?)", (db_version,))
    conn.execute("INSERT INTO db_meta VALUES ('built_at', ?)", (built_at,))
    for r in regs:
        conn.execute(
            """
            INSERT INTO regulations (id, org_name, doc_type, effective_date, category, source_file, file_format, article_count, is_latest)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                r["id"],
                r["org_name"],
                r["doc_type"],
                r["effective_date"],
                r.get("category", "admin"),
                r["source_file"],
                r.get("file_format", "pdf"),
                r.get("article_count", 10),
                r.get("is_latest", 1),
            ),
        )
    for c in chunks:
        conn.execute(
            """
            INSERT INTO articles (regulation_id, org_name, doc_type, effective_date, category, is_latest, chunk_type, article_num, content, evidence_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                c["regulation_id"],
                c["org_name"],
                c["doc_type"],
                c.get("effective_date", "20240101"),
                c.get("category", "admin"),
                c.get("is_latest", 1),
                c["chunk_type"],
                c["article_num"],
                c["content"],
                c.get("evidence_id", "e1"),
            ),
        )
    conn.commit()
    conn.close()


def test_identical_db_has_zero_regressions(tmp_path: Path) -> None:
    regs = [
        {"id": 1, "org_name": "대한배드민턴협회", "doc_type": "심판위원회규정", "effective_date": "20240206", "source_file": "a.hwp", "article_count": 49}
    ]
    chunks = [
        {"regulation_id": 1, "org_name": "대한배드민턴협회", "doc_type": "심판위원회규정", "chunk_type": "article", "article_num": "제1조", "content": "제1조(목적) 본문"}
    ]
    old_db = tmp_path / "old.db"
    new_db = tmp_path / "new.db"
    _create_mini_db(old_db, regs, chunks, db_version="oldv")
    _create_mini_db(new_db, regs, chunks, db_version="newv")

    res = diff_databases(old_db, new_db)
    assert res["unexpected_total"] == 0
    assert main(["--old", str(old_db), "--new", str(new_db)]) == 0


def test_detects_effective_date_rollback_and_ignores_crawl_placeholder(tmp_path: Path) -> None:
    old_db = tmp_path / "old.db"
    new_db = tmp_path / "new.db"
    _create_mini_db(
        old_db,
        [
            {"id": 1, "org_name": "대한배드민턴협회", "doc_type": "심판위원회규정", "effective_date": "20240206", "source_file": "badm.hwp", "article_count": 49},
            {"id": 2, "org_name": "대한장애인사격연맹", "doc_type": "법제상벌위원회규정", "effective_date": "20261213", "source_file": "shoot.pdf", "article_count": 20},
        ],
        [],
        built_at="2026-12-16",
    )
    _create_mini_db(
        new_db,
        [
            {"id": 1, "org_name": "대한배드민턴협회", "doc_type": "심판위원회규정", "effective_date": "19950101", "source_file": "badm.hwp", "article_count": 49},
            {"id": 2, "org_name": "대한장애인사격연맹", "doc_type": "법제상벌위원회규정", "effective_date": "20240906", "source_file": "shoot.pdf", "article_count": 20},
        ],
        [],
        built_at="2026-12-17",
    )

    res = diff_databases(old_db, new_db)
    rollbacks = res["regressions"]["effective_date_rollback"]
    assert len(rollbacks) == 1
    assert rollbacks[0]["org_name"] == "대한배드민턴협회"
    assert res["info_count"] == 1  # 20261213 수집일 해소는 info로 분류
    assert main(["--old", str(old_db), "--new", str(new_db)]) == 1
    assert main(["--old", str(old_db), "--new", str(new_db), "--allow", "대한배드민턴협회"]) == 0


def test_detects_annex_swallowing_and_article_drop(tmp_path: Path) -> None:
    old_db = tmp_path / "old.db"
    new_db = tmp_path / "new.db"
    _create_mini_db(
        old_db,
        [{"id": 1, "org_name": "대한볼링협회", "doc_type": "경기용품규정", "effective_date": "20250508", "source_file": "bowl.pdf", "article_count": 20}],
        [{"regulation_id": 1, "org_name": "대한볼링협회", "doc_type": "경기용품규정", "chunk_type": "annex", "article_num": "[별표 4]", "content": "계약서 짧은 내용"}],
    )
    swallowed = "계약서 내용\n" + ("가" * 600) + "\n공인경기장 시행세칙\n제1조(목적) 본문\n제2조(설치근거) 본문"
    _create_mini_db(
        new_db,
        [{"id": 1, "org_name": "대한볼링협회", "doc_type": "경기용품규정", "effective_date": "20250508", "source_file": "bowl.pdf", "article_count": 17}],
        [{"regulation_id": 1, "org_name": "대한볼링협회", "doc_type": "경기용품규정", "chunk_type": "annex", "article_num": "[별표 4]", "content": swallowed}],
    )

    res = diff_databases(old_db, new_db)
    assert len(res["regressions"]["article_count_drop_or_spike"]) == 1
    assert len(res["regressions"]["annex_swallowed_articles"]) == 1


def test_detects_doc_type_drift_duplicate_latest_and_empty_stubs(tmp_path: Path) -> None:
    old_db = tmp_path / "old.db"
    new_db = tmp_path / "new.db"
    _create_mini_db(
        old_db,
        [
            {"id": 1, "org_name": "대한축구협회", "doc_type": "K3K4리그규정", "effective_date": "20260721", "source_file": "kfa_2026.pdf", "article_count": 48},
            {"id": 2, "org_name": "대한축구협회", "doc_type": "K3K4리그규정", "effective_date": "20250902", "source_file": "kfa_2025.pdf", "article_count": 48, "is_latest": 0},
            {"id": 3, "org_name": "WBSC", "doc_type": "OfficialRules", "effective_date": "20250617", "source_file": "wbsc.pdf", "article_count": 10},
        ],
        [
            {"regulation_id": 3, "org_name": "WBSC", "doc_type": "OfficialRules", "chunk_type": "article", "article_num": "Rule 2.1", "content": "Rule 2.1 The Playing Field body text."},
        ],
    )
    _create_mini_db(
        new_db,
        [
            {"id": 1, "org_name": "대한축구협회", "doc_type": "K3K4리그규정", "effective_date": "20260721", "source_file": "kfa_2026.pdf", "article_count": 48},
            {"id": 2, "org_name": "대한축구협회", "doc_type": "클럽라이선스규정", "effective_date": "20250902", "source_file": "kfa_2025.pdf", "article_count": 48, "is_latest": 1},
            {"id": 3, "org_name": "WBSC", "doc_type": "OfficialRules", "effective_date": "20250617", "source_file": "wbsc.pdf", "article_count": 11},
            {"id": 4, "org_name": "울산장애인체육회", "doc_type": "가맹단체가맹,탈퇴규정", "effective_date": "20200724", "source_file": "u1.hwp", "article_count": 9},
            {"id": 5, "org_name": "울산장애인체육회", "doc_type": "가맹단체가맹\u119e탈퇴규정", "effective_date": "20200724", "source_file": "u2.pdf", "article_count": 9},
        ],
        [
            {"regulation_id": 3, "org_name": "WBSC", "doc_type": "OfficialRules", "chunk_type": "article", "article_num": "Rule 2.01", "content": "Rule 2.01"},
        ],
    )

    res = diff_databases(old_db, new_db)
    drift_kinds = {x["kind"] for x in res["regressions"]["doc_type_drift_or_dual_latest"]}
    assert "doc_type_changed" in drift_kinds
    assert "new_duplicate_latest_pair" in drift_kinds
    assert len(res["regressions"]["empty_stub_increase"]) == 1

    single = audit_single_db(new_db)
    assert single["summary"]["empty_stub_total"] == 1
    assert single["summary"]["dup_latest_pair_count"] == 1
