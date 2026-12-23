"""스캔 이미지 PDF(0청크) 및 본문 이미지·윤곽선 PDF 대상 macOS Vision OCR 캐시 생성·재파싱 스크립트.

사용법 (macOS 일반 터미널에서 실행):
    .venv/bin/python scripts/run_ocr_cache.py

    # 글자가 깨지거나 본문이 그림인 PDF만 골라 본문을 db/ocr_cache에 보관 (Linux 자동 갱신이 그대로 사용)
    # 이미 보관한 PDF를 다시 읽으려면 --overwrite를 함께 쓴다
    .venv/bin/python scripts/run_ocr_cache.py --pdf .local_merge/raw/단체_규정_20260101.pdf
"""

from __future__ import annotations

import argparse
import difflib
import json
import re
import sqlite3
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pdfplumber

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from src.db_builder import RE_TITLE_SUFFIX, build_database, is_non_regulation_doc  # noqa: E402
from src.parser import (  # noqa: E402
    MAX_GARBLED_CHARS,
    OCR_CACHE_DIR,
    PARSED_JSON_DIR,
    RAW_DOCS_DIR,
    find_ocr_cache_file,
    has_missing_numbers,
    is_heading_only,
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


OCR_SCALES = ("4", "3", "2")  # 앞의 것을 바탕으로 삼는다. 해상도가 높을수록 ①·④ 같은 기호를 덜 놓친다


_RE_DATE_TAIL = r"(\d{4}\.\s?\d{1,2}\.\s?\d{1,2}\.)\s?"


def _fix_misread_marks(line: str) -> str:
    """닫는 괄호를 숫자로 읽은 '<개정 2020.3.2.2'와 '장'을 잘못 읽은 '제9자 사무처', 짝이 안 맞는 '「…』'처럼 정답이 분명한 오독만 바로잡습니다."""
    line = re.sub(_RE_DATE_TAIL + r"[2≥](?=$|\s|<)", r"\1>", line)
    line = re.sub(_RE_DATE_TAIL + r"1$", r"\1]", line) if line.count("[") > line.count("]") else line
    line = re.sub(r"「([^「」『』]*)』", r"「\1」", line)
    return re.sub(r"^제\s*(\d{1,2})\s*[자정잠잔](?:\s+(?=[가-힣])|(?=총\s*칙))", r"제\1장 ", line)


def _restore_paragraph_marks(lines: list[str]) -> list[str]:
    """'⑤ …' 다음의 '6 …'처럼 동그라미를 놓친 항 번호를, 바로 앞 항과 번호가 이어질 때만 되살립니다.

    조문에 ②는 있는데 ①이 없으면 조 제목 뒤의 ①을 놓친 것이므로 넣어 줍니다.
    """
    out: list[str] = []
    last: int | None = None
    head_at: int | None = None  # 아직 ①이 나오지 않은 조의 제목 줄
    for line in lines:
        if head := re.match(r"제\s*\d+\s*조", line):
            last = 0 if not re.search(r"[①-⑮]", line[head.end():]) else None
            head_at = len(out) if last == 0 and re.match(r"제\s*\d+\s*조(?:의\s*\d+)?\s*\([^)]*\)\s*\S", line) else None
        if (m := re.match(r"([0-9]{1,2})\s+(?!이상|이하|이내|미만|분의|[개명일년월회인차급세]\b)(?=[가-힣])", line)) and last is not None and int(m[1]) == last + 1 <= 15:
            line = chr(0x2460 + last) + " " + line[m.end():]
        if marks := re.findall(r"^[①-⑮]|(?<=\))\s*[①-⑮]", line):
            last = ord(marks[-1].strip()) - 0x245F
            if last == 2 and head_at is not None:
                out[head_at] = re.sub(r"^([^)]*\))\s*(?:1\s+)?", r"\1 ① ", out[head_at])
            head_at = None
        out.append(line)
    return out


def _numbers(line: str) -> str:
    return "".join(re.findall(r"[0-9①-⑳%]", line))


def _counterparts(base: list[str], other: list[str]) -> tuple[list[str | None], list[str]]:
    """base의 줄마다 other에서 같은 자리의 줄(없으면 None)을 찾고, base에 없는 줄도 돌려줍니다."""
    key = [re.sub(r"\s+", "", ln) for ln in base], [re.sub(r"\s+", "", ln) for ln in other]
    found: list[str | None] = [None] * len(base)
    extra: list[str] = []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, *key, autojunk=False).get_opcodes():
        free = list(range(j1, j2))
        for i in range(i1, i2):
            if op == "equal":
                best = i - i1 + j1
            else:
                score = {j: difflib.SequenceMatcher(None, key[0][i], key[1][j]).ratio() for j in free}
                best = max(score, key=score.__getitem__, default=-1)
                if best < 0 or score[best] < 0.6:
                    continue
            found[i] = other[best]
            free.remove(best)
        extra += [other[j] for j in free]
    return found, extra


def merge_readings(readings: list[str]) -> tuple[str, list[str]]:
    """해상도를 달리해 세 번 읽은 결과에서 숫자·항 기호를 다수결로 정하고, 사람이 확인할 줄을 함께 돌려줍니다.

    한 번만 읽으면 '40일'이 '10일'로 바뀌는 일이 실제로 있었다(대한민국농구협회 회장선거관리규정 제3조).
    """
    base, *others = ([_fix_misread_marks(ln.strip()) for ln in r.splitlines() if ln.strip()] for r in readings)
    pairs = [_counterparts(base, o) for o in others]
    lines, doubts = [], []
    for i, line in enumerate(base):
        seen = [line, *(found[i] for found, _ in pairs if found[i] is not None)]
        votes = Counter(map(_numbers, seen))
        top, count = votes.most_common(1)[0]
        agreed = Counter(re.sub(r"\s+", "", s) for s in seen if _numbers(s) == top).most_common(1)[0][0]
        lines.append(next(s for s in seen if re.sub(r"\s+", "", s) == agreed) if count >= 2 else line)
        digits = {re.sub(r"[①-⑳]", "", v) for v in votes}  # 다수결로 정해졌어도 숫자가 갈렸으면 사람이 확인한다
        if re.search(r"[0-9가-힣]", line) and (count < 2 or len(digits) > 1) and not re.fullmatch(r"[-\s\d]+", line):
            doubts.append(f"{lines[-1]}  ← " + " | ".join(dict.fromkeys(s for s in seen if s != lines[-1])))
    missed = Counter(re.sub(r"\s+", "", ln) for _, extra in pairs for ln in set(extra))
    doubts += [f"빠진 줄: {ln}" for ln, n in missed.items() if n == len(pairs) and re.search(r"[가-힣]", ln)]
    return "\n".join(_restore_paragraph_marks(lines)), doubts


def store_unreadable_pdf(pdf_path: Path) -> str:
    """기본 추출로 읽을 수 없는 PDF의 본문을 캐시에 보관하고 방법('text'|'ocr'), 읽을 수 있으면 ''을 돌려줍니다.

    글꼴 정보만 없는 PDF는 PDFKit이 원문 글자를 그대로 읽으므로 OCR보다 먼저 씁니다.
    """
    helper = str(BASE_DIR / "scripts" / "pdf_vision_extract")
    with pdfplumber.open(pdf_path) as pdf:
        text = "\n".join(page.extract_text() or "" for page in pdf.pages)
    headings = len(re.findall(r"^\s*제\s*\d+\s*조", text, re.MULTILINE))

    def read(*flags: str) -> str:
        out = subprocess.run([helper, str(pdf_path), *flags], capture_output=True, text=True, timeout=900)
        if out.returncode != 0 or len(out.stdout.strip()) < 20 or "(cid:" in out.stdout:
            raise RuntimeError(f"본문을 읽지 못했습니다: {pdf_path.name} ({out.stderr.strip()[:120]})")
        return out.stdout

    if text.count("(cid:") >= MAX_GARBLED_CHARS:
        if not has_missing_numbers(body := read()):  # PDFKit도 숫자는 놓치는 PDF가 있다
            save_ocr_cache(pdf_path, body)
            return "text"
    elif not (is_heading_only(headings, len(text)) or has_missing_numbers(text) or len(text.strip()) < 50):
        return ""
    body, doubts = merge_readings([read("--force-ocr", "--scale", scale) for scale in OCR_SCALES])
    save_ocr_cache(pdf_path, body)
    if doubts:
        print(f"  [원문 확인 필요] {pdf_path.name}: 읽을 때마다 숫자가 다른 줄 {len(doubts)}개", *doubts, sep="\n      ")
    return "ocr"


def main() -> None:
    parser = argparse.ArgumentParser(description="스캔·본문 이미지 PDF 대상 macOS Vision OCR 캐시 생성")
    parser.add_argument("--no-build", action="store_true", help="OCR 후 DB 재구축 생략")
    parser.add_argument("--cache-only", action="store_true", help="OCR 캐시만 저장하고 파싱·DB 재구축 생략")
    parser.add_argument("--overwrite", action="store_true", help="이미 OCR 캐시가 있는 PDF도 재생성")
    parser.add_argument("--pdf", nargs="+", type=Path, help="이 PDF들만 검사해, 기본 추출로 읽을 수 없으면 본문을 보관")
    args = parser.parse_args()

    if args.pdf:
        for path in args.pdf:
            method = "보관본 있음" if find_ocr_cache_file(path) and not args.overwrite else {"text": "글자 복원", "ocr": "OCR", "": "정상, 보관 안 함"}[store_unreadable_pdf(path)]
            print(f"  [{method}] {path.name}", flush=True)
        return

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
