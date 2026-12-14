"""스캔 이미지 PDF(0청크) 및 본문 이미지·윤곽선 PDF 대상 macOS Vision OCR 캐시 생성·재파싱 스크립트.

사용법 (macOS 일반 터미널에서 실행):
    .venv/bin/python scripts/run_ocr_cache.py
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.db_builder import build_database  # noqa: E402
from src.parser import RAW_DOCS_DIR, find_ocr_cache_file, parse_single_file, save_ocr_cache  # noqa: E402


def _collect_targets(db_path: Path) -> list[tuple[str, str, str, bool]]:
    """OCR이 필요한 최신 PDF 목록 [(org_name, doc_type, source_file, force_ocr)]을 수집합니다."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        zero_rows = conn.execute(
            """
            SELECT r.org_name, r.doc_type, r.source_file
            FROM regulations r
            LEFT JOIN articles a ON a.regulation_id = r.id
            WHERE r.is_latest = 1 AND r.file_format = '.pdf'
            GROUP BY r.id
            HAVING COUNT(a.id) = 0
            ORDER BY r.org_name, r.doc_type
            """
        ).fetchall()
        empty_body_rows = conn.execute(
            """
            SELECT r.org_name, r.doc_type, r.source_file
            FROM regulations r
            JOIN articles a ON a.regulation_id = r.id
            WHERE r.is_latest = 1 AND r.file_format = '.pdf' AND a.chunk_type = 'article'
            GROUP BY r.id
            HAVING COUNT(*) >= 5
               AND (
                   AVG(LENGTH(a.content)) < 40
                   OR (SUM(CASE WHEN LENGTH(a.content) < 40 THEN 1 ELSE 0 END) * 1.0 / COUNT(*)) >= 0.70
                   OR SUM(CASE WHEN a.content LIKE '%①%' AND LENGTH(a.content) < 60 THEN 1 ELSE 0 END) >= 5
               )
               AND (
                   SELECT MAX(LENGTH(a2.content)) FROM articles a2 WHERE a2.regulation_id = r.id
               ) < 20000
            ORDER BY r.org_name, r.doc_type
            """
        ).fetchall()
    finally:
        conn.close()

    targets: list[tuple[str, str, str, bool]] = []
    seen: set[str] = set()
    for r in zero_rows:
        sf = r["source_file"]
        if sf not in seen:
            seen.add(sf)
            targets.append((r["org_name"], r["doc_type"], sf, False))
    for r in empty_body_rows:
        sf = r["source_file"]
        if sf not in seen:
            seen.add(sf)
            targets.append((r["org_name"], r["doc_type"], sf, True))
    return targets


def main() -> None:
    parser = argparse.ArgumentParser(description="스캔·본문 이미지 PDF 대상 macOS Vision OCR 캐시 생성")
    parser.add_argument("--no-build", action="store_true", help="OCR 후 DB 재구축 생략")
    parser.add_argument("--overwrite", action="store_true", help="이미 OCR 캐시가 있는 PDF도 재생성")
    args = parser.parse_args()

    helper = BASE_DIR / "scripts" / "pdf_vision_extract"
    if not helper.exists():
        raise SystemExit(f"OCR 바이너리를 찾을 수 없습니다: {helper}")

    targets = _collect_targets(BASE_DIR / "db" / "sports_rules.db")
    if not targets:
        print("OCR 대상 최신 PDF가 없습니다.")
        return

    print(f"OCR 대상 최신 PDF: {len(targets)}건 (0청크 + 본문 이미지·윤곽선)")

    ok_count = 0
    for org_name, doc_type, source_file, force_ocr in targets:
        src = RAW_DOCS_DIR / source_file
        if not src.exists():
            print(f"  [SKIP] 원본 없음: {source_file}")
            continue
        if not args.overwrite and find_ocr_cache_file(src) is not None:
            print(f"  [CACHED] {org_name} | {doc_type} ({source_file}) — 기존 캐시 사용")
            ok_count += 1
            continue
        flag = "--force-ocr" if force_ocr else "--ocr"
        print(f"  [OCR {flag}] {org_name} | {doc_type} ({source_file}) ...", flush=True)
        proc = subprocess.run(
            [str(helper), str(src), flag],
            capture_output=True,
            text=True,
            timeout=300,
        )
        text = (proc.stdout or "").strip()
        if proc.returncode != 0 or len(text) < 20:
            print(f"    -> OCR 실패/빈 결과 (rc={proc.returncode}, chars={len(text)}, stderr={proc.stderr.strip()[:120]})")
            continue
        save_ocr_cache(src, text)
        parsed = parse_single_file(src)
        print(
            f"    -> 캐시 저장 ({len(text):,}자) | 조항 {parsed['article_count']}개, 별표 {parsed['annex_count']}개, 총 청크 {parsed['total_chunks']}개"
        )
        ok_count += 1

    print(f"\nOCR 완료: {ok_count}/{len(targets)}건")
    if not args.no_build:
        summary = build_database()
        print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
