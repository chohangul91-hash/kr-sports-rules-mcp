"""스캔 이미지 PDF(0청크) 및 본문 이미지·윤곽선 PDF 대상 macOS Vision OCR 캐시 생성·재파싱 스크립트.

사용법 (macOS 일반 터미널에서 실행):
    .venv/bin/python scripts/run_ocr_cache.py
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path

import pdfplumber

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.db_builder import RE_TITLE_SUFFIX, build_database, is_non_regulation_doc  # noqa: E402
from src.parser import (  # noqa: E402
    OCR_CACHE_DIR,
    PARSED_JSON_DIR,
    RAW_DOCS_DIR,
    find_ocr_cache_file,
    parse_single_file,
    save_ocr_cache,
)

# 크롤링 일자 폴백 해시 파일명(예: *_20261213_f11595.pdf) — 구판 스캔본 대량 재OCR 방지
_CRAWL_DATE_DUP_RE = re.compile(r"_202612\d{2}_[0-9a-f]{6}\.pdf$", re.IGNORECASE)


def _pdf_page_stats(pdf_path: Path) -> tuple[int, bool]:
    """PDF의 (페이지 수, 0이 아닌 회전 페이지 존재 여부)를 반환합니다."""
    try:
        with pdfplumber.open(pdf_path) as pdf:
            pages = len(pdf.pages)
            has_rot = any(((pg.rotation or 0) % 360) != 0 for pg in pdf.pages)
            return pages, has_rot
    except Exception:
        return 0, False


def _pdf_empty_page_ratio(pdf_path: Path) -> float:
    """텍스트가 거의 없으면서(공백 제외 15자 미만) 이미지나 벡터 윤곽선이 있는 스캔·윤곽선 페이지 비율을 반환합니다."""
    try:
        with pdfplumber.open(pdf_path) as pdf:
            total = len(pdf.pages)
            if total == 0:
                return 0.0
            visual_empty = 0
            for pg in pdf.pages:
                txt = re.sub(r"\s+", "", pg.extract_text() or "")
                if len(txt) < 15 and (len(pg.images) > 0 or len(pg.curves) >= 50):
                    visual_empty += 1
            return visual_empty / total
    except Exception:
        return 0.0


def _collect_unindexed_scans(
    parsed_dir: Path = PARSED_JSON_DIR, raw_dir: Path = RAW_DOCS_DIR
) -> list[tuple[str, str, str]]:
    """본문이 비어 DB에 아예 실리지 못한 스캔 PDF [(단체, 규정명, 원본 파일명)]을 찾습니다.

    DB 구축은 0청크 문서를 건너뛰므로 DB만 보고 대상을 고르면 이런 문서는 영원히 OCR되지 않습니다
    (경상북도야구소프트볼협회 규정 등 2026-12-22 확인). 규정명으로 볼 수 있는 문서만 고르고 공고·공시류는 뺍니다.
    """
    found: list[tuple[str, str, str]] = []
    for path in sorted(parsed_dir.glob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        source_file = str(data.get("source_file") or "")
        if data.get("file_format") != ".pdf" or not (raw_dir / source_file).exists():
            continue
        if sum(len(str(c.get("content", "")).strip()) for c in data.get("chunks", [])) >= 50:
            continue
        if _CRAWL_DATE_DUP_RE.search(source_file):
            continue
        doc_type = str(data.get("doc_type") or "")
        if RE_TITLE_SUFFIX.search(doc_type) and not is_non_regulation_doc(doc_type, 0, orig_filename=source_file):
            found.append((str(data.get("org_name") or ""), doc_type, source_file))
    return found


def _collect_targets(db_path: Path) -> list[tuple[str, str, str, bool, bool]]:
    """OCR이 필요한 PDF 목록 [(org_name, doc_type, source_file, force_ocr, must_overwrite)]을 수집합니다."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        # 1) 최신판 0청크 PDF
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

        # 2) 더 최신 시행일인데 0청크라서 구판이 is_latest=1을 점유 중인 비최신 PDF (R03: 대한체스연맹 정관 20240305 등)
        newer_zero_rows = conn.execute(
            """
            SELECT r.org_name, r.doc_type, r.source_file, r.effective_date
            FROM regulations r
            LEFT JOIN articles a ON a.regulation_id = r.id
            WHERE r.is_latest = 0 AND r.file_format = '.pdf'
              AND r.effective_date > COALESCE(
                  (SELECT MAX(r2.effective_date) FROM regulations r2
                   WHERE r2.org_name = r.org_name AND r2.doc_type = r.doc_type AND r2.is_latest = 1),
                  ''
              )
            GROUP BY r.id
            HAVING COUNT(a.id) = 0
            ORDER BY r.org_name, r.doc_type
            """
        ).fetchall()

        # 3) 빈 조항·기호만 있는 최신 PDF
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

        # 4) 다중 페이지(2p+)인데 페이지당 텍스트 밀도가 극도로 낮은 PDF (기호·쪽번호·윤곽선·대형 혼합 스캔 PDF)
        low_density_candidates = conn.execute(
            """
            SELECT r.org_name, r.doc_type, r.source_file, r.is_latest,
                   COALESCE(SUM(LENGTH(a.content)), 0) AS total_chars,
                   SUM(CASE WHEN a.chunk_type = 'article' THEN 1 ELSE 0 END) AS art_chunks,
                   COUNT(a.id) AS total_chunks
            FROM regulations r
            LEFT JOIN articles a ON a.regulation_id = r.id
            WHERE r.file_format = '.pdf'
              AND (r.is_latest = 1 OR r.doc_type LIKE '%올림픽참가규정%')
            GROUP BY r.id
            HAVING total_chars < 3000
               OR art_chunks = 0
               OR (total_chunks <= 2 AND total_chars < 50000)
            ORDER BY r.org_name, r.doc_type, r.source_file
            """
        ).fetchall()
    finally:
        conn.close()

    targets: list[tuple[str, str, str, bool, bool]] = []
    seen: set[str] = set()

    def _add(org: str, doc: str, sf: str, force: bool, overwrite: bool = False) -> None:
        if sf in seen:
            return
        seen.add(sf)
        targets.append((org, doc, sf, force, overwrite))

    # 0) 기존 OCR 캐시 중 회전 페이지가 있는 PDF는 수정된 Swift 헬퍼로 강제 재생성 (R03: 대한테니스협회 인사규정)
    idx_path = OCR_CACHE_DIR / "index.json"
    if idx_path.exists():
        try:
            idx_map = json.loads(idx_path.read_text(encoding="utf-8"))
        except Exception:
            idx_map = {}
        for txt_name in idx_map.values():
            pdf_name = txt_name[:-4] if isinstance(txt_name, str) and txt_name.endswith(".txt") else str(txt_name)
            pdf_path = RAW_DOCS_DIR / pdf_name
            if pdf_path.exists() and pdf_path.suffix.lower() == ".pdf":
                _, has_rot = _pdf_page_stats(pdf_path)
                if has_rot:
                    parts = pdf_name.split("_")
                    _add(parts[0], parts[1] if len(parts) > 1 else pdf_name, pdf_name, True, True)

    for r in zero_rows:
        _add(r["org_name"], r["doc_type"], r["source_file"], False)
    for org, doc, sf in _collect_unindexed_scans():
        _add(org, doc, sf, False)
    for r in newer_zero_rows:
        sf = r["source_file"]
        if _CRAWL_DATE_DUP_RE.search(sf):
            continue
        _add(r["org_name"], r["doc_type"], sf, False)
    for r in empty_body_rows:
        _add(r["org_name"], r["doc_type"], r["source_file"], True)
    for r in low_density_candidates:
        sf = r["source_file"]
        if sf in seen:
            continue
        # 비규정 문서(설명자료 등)는 구조적 필터로 제외
        if is_non_regulation_doc(r["doc_type"], int(r["art_chunks"]), orig_filename=sf):
            continue
        pdf_path = RAW_DOCS_DIR / sf
        if not pdf_path.exists():
            continue
        pages, _ = _pdf_page_stats(pdf_path)
        if pages >= 2 and (
            (int(r["total_chars"]) / pages) < 120
            or _pdf_empty_page_ratio(pdf_path) >= 0.5
        ):
            _add(r["org_name"], r["doc_type"], sf, True)

    return targets


def main() -> None:
    parser = argparse.ArgumentParser(description="스캔·본문 이미지 PDF 대상 macOS Vision OCR 캐시 생성")
    parser.add_argument("--no-build", action="store_true", help="OCR 후 DB 재구축 생략")
    parser.add_argument("--cache-only", action="store_true", help="OCR 캐시만 저장하고 파싱·DB 재구축 생략")
    parser.add_argument("--overwrite", action="store_true", help="이미 OCR 캐시가 있는 PDF도 재생성")
    args = parser.parse_args()

    helper = BASE_DIR / "scripts" / "pdf_vision_extract"
    if not helper.exists():
        raise SystemExit(f"OCR 바이너리를 찾을 수 없습니다: {helper}")

    targets = _collect_targets(BASE_DIR / "db" / "sports_rules.db")
    if not targets:
        print("OCR 대상 PDF가 없습니다.")
        return

    print(f"OCR 대상 PDF: {len(targets)}건 (회전 재생성 + 0청크 + 저밀도/본문 이미지)")

    ok_count = 0
    for org_name, doc_type, source_file, force_ocr, must_overwrite in targets:
        src = RAW_DOCS_DIR / source_file
        if not src.exists():
            print(f"  [SKIP] 원본 없음: {source_file}")
            continue
        if not (args.overwrite or must_overwrite) and find_ocr_cache_file(src) is not None:
            print(f"  [CACHED] {org_name} | {doc_type} ({source_file}) — 기존 캐시 사용")
            ok_count += 1
            continue
        flag = "--force-ocr" if force_ocr else "--ocr"
        print(f"  [OCR {flag}] {org_name} | {doc_type} ({source_file}) ...", flush=True)
        proc = subprocess.run(
            [str(helper), str(src), flag],
            capture_output=True,
            text=True,
            timeout=900,
        )
        text = (proc.stdout or "").strip()
        if proc.returncode != 0 or len(text) < 20:
            print(f"    -> OCR 실패/빈 결과 (rc={proc.returncode}, chars={len(text)}, stderr={proc.stderr.strip()[:120]})")
            continue
        save_ocr_cache(src, text)
        if args.cache_only:
            print(f"    -> 캐시 저장 ({len(text):,}자)")
        else:
            parsed = parse_single_file(src)
            print(
                f"    -> 캐시 저장 ({len(text):,}자) | 조항 {parsed['article_count']}개, 별표 {parsed['annex_count']}개, 총 청크 {parsed['total_chunks']}개"
            )
        ok_count += 1

    print(f"\nOCR 완료: {ok_count}/{len(targets)}건")
    if not args.no_build and not args.cache_only:
        summary = build_database()
        print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
