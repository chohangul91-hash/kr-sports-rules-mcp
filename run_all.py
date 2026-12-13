"""수집 -> 파싱 -> DB 재구축 일괄 실행 스크립트."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from src.crawler import run_crawler
from src.db_builder import build_database
from src.intl_crawler import crawl_international_rules
from src.kpc_crawler import crawl_kpc_rules
from src.parser import parse_all_raw_docs


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    logger = logging.getLogger("run_all")

    logger.info("1/3. 국내·장애인체육·국제연맹 규정 파일 수집 시작")
    crawl_results = run_crawler()
    for r in crawl_results:
        logger.info("  [%s] %s | %s (%d bytes)", r.status, r.org_name, r.filename, r.size_bytes)

    kpc_results = crawl_kpc_rules()
    kpc_ok = sum(1 for r in kpc_results if r.get("status") in ("downloaded", "updated", "skipped"))
    logger.info("  [KPC] %d/%d건 수집 완료", kpc_ok, len(kpc_results))

    intl_results = crawl_international_rules()
    for r in intl_results:
        logger.info(
            "  [IF:%s] %s (%d bytes)",
            r.get("status", "unknown"),
            r.get("file", ""),
            int(r.get("size", 0)),
        )

    logger.info("2/3. 규정 문서 파싱 시작")
    parsed_results = parse_all_raw_docs()
    failed_files: list[str] = []
    for p in parsed_results:
        if "error" in p:
            failed_files.append(p.get("source_file", "unknown"))
            logger.warning("  [파싱실패] %s -> %s", p.get("source_file", "unknown"), p["error"])
            continue
        logger.info(
            "  %s -> 조항 %d, 별표 %d, 표 청크 %d (kordoc=%s)",
            p["source_file"],
            p["article_count"],
            p["annex_count"],
            p["table_chunk_count"],
            p["kordoc_converted"],
        )
    if failed_files:
        logger.warning("파싱 실패 건수: %d/%d건 (나머지 정상 문서로 DB 구축 진행)", len(failed_files), len(parsed_results))

    logger.info("3/3. SQLite(FTS5) DB 재구축 시작")
    fb_env = os.environ.get("FALLBACK_DB_PATH", "").strip()
    fallback_db = Path(fb_env) if fb_env else None
    summary = build_database(fallback_db_path=fallback_db, failed_source_files=failed_files)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
