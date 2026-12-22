#!/usr/bin/env python3
"""국제연맹 규칙(db/intl_sources.json)의 등록 주소에 있는 현재 원문이 보유본과 같은지 점검합니다.

intl_crawler는 주소와 시행일이 목록에 고정돼 있고 이미 받은 파일은 다시 확인하지 않으므로, 같은 주소에 새 판이
올라오거나 주소가 사라져도 알 수 없습니다. 이 스크립트는 DB와 원본을 고치지 않고 차이만 알려 줍니다.

사용법:
    python scripts/check_intl_updates.py [--json-out 결과.json] [--save-dir 새파일을_담을_폴더]

판정: same(동일) · repackaged(파일은 다르지만 본문 동일) · changed(본문 변경) · gone(404/410) · error(접속 실패)
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import re
import sys
from pathlib import Path
from typing import Any

import httpx
import pypdfium2 as pdfium

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.intl_crawler import DEFAULT_HEADERS, INTL_SOURCES_PATH, RAW_DOCS_DIR  # noqa: E402

LABELS = ("changed", "gone", "error", "repackaged", "same")


def _pdf_text(data: bytes) -> str:
    """공백을 뺀 본문. PDF를 다시 내보내기만 한 경우와 실제 개정을 구분하는 데 씁니다."""
    doc = pdfium.PdfDocument(data)
    try:
        return "".join(re.sub(r"\s+", "", page.get_textpage().get_text_range()) for page in doc)
    finally:
        doc.close()


def compare_edition(old: bytes, new: bytes) -> tuple[str, str]:
    if hashlib.sha256(old).digest() == hashlib.sha256(new).digest():
        return "same", ""
    old_text, new_text = _pdf_text(old), _pdf_text(new)
    if old_text == new_text:
        return "repackaged", f"{len(old):,}→{len(new):,}바이트"
    return "changed", f"본문 {len(old_text):,}→{len(new_text):,}자"


def _held_file(item: dict[str, Any], name: str) -> Path | None:
    """보유본을 찾습니다. 목록의 시행일만 나중에 고친 경우 파일명 날짜가 다를 수 있습니다."""
    if (RAW_DOCS_DIR / name).exists():
        return RAW_DOCS_DIR / name
    prefix = f"{item['org_name']}_{item['doc_type']}_"
    same_doc = sorted(p for p in RAW_DOCS_DIR.iterdir() if re.fullmatch(re.escape(prefix) + r"\d{8}\.pdf", p.name))
    return same_doc[-1] if same_doc else None


def fetch(item: dict[str, Any], client: httpx.Client) -> tuple[str, str, bytes]:
    try:
        resp = client.get(item["url"])
    except httpx.HTTPError as exc:
        return "error", type(exc).__name__, b""
    if resp.status_code in (404, 410):
        return "gone", f"HTTP {resp.status_code}", b""
    if resp.status_code >= 400:
        return "error", f"HTTP {resp.status_code}", b""
    if not resp.content.startswith(b"%PDF"):
        return "error", f"PDF가 아님 ({resp.headers.get('content-type', '')})", b""
    return "ok", "", resp.content


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="국제연맹 규칙 새 판 점검")
    ap.add_argument("--json-out", type=Path)
    ap.add_argument("--save-dir", type=Path, help="본문이 바뀐 새 PDF를 검토용으로 저장할 폴더")
    ap.add_argument("--workers", type=int, default=8)
    args = ap.parse_args(argv)

    items = json.loads(INTL_SOURCES_PATH.read_text(encoding="utf-8"))
    with (
        httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=45.0) as client,
        concurrent.futures.ThreadPoolExecutor(args.workers) as pool,
    ):
        fetched = list(pool.map(lambda it: fetch(it, client), items))

    # pdfium은 스레드 안전하지 않으므로 본문 비교는 순서대로 한다
    results: list[dict[str, Any]] = []
    for item, (status, detail, content) in zip(items, fetched, strict=True):
        name = f"{item['org_name']}_{item['doc_type']}_{item['effective_date']}.pdf"
        held = _held_file(item, name)
        if status == "ok":
            if held is not None:
                status, detail = compare_edition(held.read_bytes(), content)
            else:
                status, detail = "changed", "보유본 없음"
        if status == "changed" and args.save_dir:
            args.save_dir.mkdir(parents=True, exist_ok=True)
            (args.save_dir / name).write_bytes(content)
        results.append({"status": status, "file": name, "detail": detail, "url": item["url"]})

    for label in LABELS:
        rows = [r for r in results if r["status"] == label]
        print(f"[{label}] {len(rows)}건")
        if label != "same":
            for r in rows:
                print(f"  - {r['file']} | {r['detail']} | {r['url']}")
    if args.json_out:
        args.json_out.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
