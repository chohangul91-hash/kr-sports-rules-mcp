"""스캔 이미지 PDF(0청크) 대상 macOS Vision OCR 캐시 생성 및 재파싱 스크립트.

사용법 (macOS 일반 터미널에서 실행):
    .venv/bin/python scripts/run_ocr_cache.py
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.db_builder import build_database  # noqa: E402
from src.parser import OCR_CACHE_DIR, RAW_DOCS_DIR, parse_single_file  # noqa: E402


def main() -> None:
    helper = BASE_DIR / "scripts" / "pdf_vision_extract"
    if not helper.exists():
        raise SystemExit(f"OCR 바이너리를 찾을 수 없습니다: {helper}")

    conn = sqlite3.connect(str(BASE_DIR / "db" / "sports_rules.db"))
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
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
    conn.close()

    if not rows:
        print("0청크 최신 PDF가 없습니다.")
        return

    OCR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    print(f"스캔 PDF OCR 대상: {len(rows)}건")

    ok_count = 0
    for r in rows:
        src = RAW_DOCS_DIR / r["source_file"]
        if not src.exists():
            print(f"  [SKIP] 원본 없음: {r['source_file']}")
            continue
        print(f"  [OCR] {r['org_name']} | {r['doc_type']} ({r['source_file']}) ...", flush=True)
        proc = subprocess.run(
            [str(helper), str(src), "--ocr"],
            capture_output=True,
            text=True,
            timeout=300,
        )
        text = (proc.stdout or "").strip()
        if proc.returncode != 0 or len(text) < 20:
            print(f"    -> OCR 실패/빈 결과 (rc={proc.returncode}, chars={len(text)}, stderr={proc.stderr.strip()[:120]})")
            continue
        cache_path = OCR_CACHE_DIR / f"{src.name}.txt"
        cache_path.write_text(text + "\n", encoding="utf-8")
        parsed = parse_single_file(src)
        print(
            f"    -> 캐시 저장 ({len(text):,}자) | 조항 {parsed['article_count']}개, 별표 {parsed['annex_count']}개, 총 청크 {parsed['total_chunks']}개"
        )
        ok_count += 1

    print(f"\nOCR 완료: {ok_count}/{len(rows)}건")
    summary = build_database()
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
