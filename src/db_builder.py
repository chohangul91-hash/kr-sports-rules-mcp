"""SQLite + FTS5 규정 데이터베이스 구축기.

- parsed_json/*.json 파일을 읽어 db/sports_rules.db에 적재
- 동일 (org_name, doc_type) 그룹 중 최신 시행일(effective_date)에 is_latest=1 자동 태깅
- FTS5 전문 검색 인덱스(articles_fts) 구축
"""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
PARSED_JSON_DIR = BASE_DIR / "parsed_json"
DB_PATH = BASE_DIR / "db" / "sports_rules.db"

SCHEMA_SQL = """
DROP TABLE IF EXISTS articles_fts;
DROP TABLE IF EXISTS articles;
DROP TABLE IF EXISTS regulations;

CREATE TABLE regulations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_name TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    effective_date TEXT NOT NULL,
    source_file TEXT NOT NULL UNIQUE,
    file_format TEXT NOT NULL,
    kordoc_converted INTEGER NOT NULL DEFAULT 0,
    article_count INTEGER NOT NULL DEFAULT 0,
    annex_count INTEGER NOT NULL DEFAULT 0,
    is_latest INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    regulation_id INTEGER NOT NULL REFERENCES regulations(id) ON DELETE CASCADE,
    org_name TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    effective_date TEXT NOT NULL,
    is_latest INTEGER NOT NULL DEFAULT 0,
    chunk_type TEXT NOT NULL,
    article_num TEXT NOT NULL,
    article_title TEXT NOT NULL DEFAULT '',
    chapter TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    has_table INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX idx_regulations_org_doc ON regulations(org_name, doc_type, effective_date);
CREATE INDEX idx_articles_org_doc ON articles(org_name, doc_type, is_latest);
CREATE INDEX idx_articles_num ON articles(article_num);

CREATE VIRTUAL TABLE articles_fts USING fts5(
    org_name,
    doc_type,
    article_num,
    article_title,
    content,
    content='articles',
    content_rowid='id',
    tokenize='unicode61'
);
"""


def build_database(
    parsed_json_dir: Path = PARSED_JSON_DIR,
    db_path: Path = DB_PATH,
) -> dict[str, Any]:
    """parsed_json 디렉터리의 모든 JSON을 읽어 SQLite(FTS5) DB를 재구축합니다."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    json_files = sorted(parsed_json_dir.glob("*.json"))

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(SCHEMA_SQL)

        total_regs = 0
        total_chunks = 0

        for jf in json_files:
            data = json.loads(jf.read_text(encoding="utf-8"))
            cur = conn.execute(
                """
                INSERT INTO regulations (
                    org_name, doc_type, effective_date, source_file,
                    file_format, kordoc_converted, article_count, annex_count, is_latest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    data["org_name"],
                    data["doc_type"],
                    data["effective_date"],
                    data["source_file"],
                    data.get("file_format", ""),
                    1 if data.get("kordoc_converted") else 0,
                    int(data.get("article_count", 0)),
                    int(data.get("annex_count", 0)),
                ),
            )
            reg_id = cur.lastrowid
            total_regs += 1

            for chunk in data.get("chunks", []):
                conn.execute(
                    """
                    INSERT INTO articles (
                        regulation_id, org_name, doc_type, effective_date, is_latest,
                        chunk_type, article_num, article_title, chapter, content, has_table
                    ) VALUES (?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        reg_id,
                        data["org_name"],
                        data["doc_type"],
                        data["effective_date"],
                        chunk.get("chunk_type", "article"),
                        chunk.get("article_num", ""),
                        chunk.get("article_title", ""),
                        chunk.get("chapter", ""),
                        chunk.get("content", ""),
                        1 if chunk.get("has_table") else 0,
                    ),
                )
                total_chunks += 1

        # 동일 (org_name, doc_type) 중 최신 effective_date(동률 시 id 최대)에 is_latest=1 자동 태깅
        conn.execute("UPDATE regulations SET is_latest = 0;")
        conn.execute(
            """
            UPDATE regulations
            SET is_latest = 1
            WHERE id IN (
                SELECT id FROM (
                    SELECT id,
                           ROW_NUMBER() OVER (
                               PARTITION BY org_name, doc_type
                               ORDER BY effective_date DESC, id DESC
                           ) AS rn
                    FROM regulations
                )
                WHERE rn = 1
            );
            """
        )

        conn.execute(
            """
            UPDATE articles
            SET is_latest = (
                SELECT is_latest FROM regulations WHERE regulations.id = articles.regulation_id
            );
            """
        )

        # FTS5 인덱스 구축
        conn.execute("INSERT INTO articles_fts(articles_fts) VALUES('rebuild');")
        conn.commit()

        latest_count = conn.execute("SELECT COUNT(*) FROM regulations WHERE is_latest = 1;").fetchone()[0]
        summary = {
            "db_path": str(db_path),
            "regulations_count": total_regs,
            "latest_regulations_count": latest_count,
            "chunks_count": total_chunks,
        }
        logger.info(
            "DB 구축 완료: %s (규정 %d건, 최신 %d건, 총 청크 %d건)",
            db_path,
            total_regs,
            latest_count,
            total_chunks,
        )
        return summary
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    info = build_database()
    print(json.dumps(info, ensure_ascii=False, indent=2))
