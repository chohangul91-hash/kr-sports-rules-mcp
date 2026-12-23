"""국제연맹(IF) 공식 경기규칙 PDF 수집기.

- db/intl_sources.json에 등록된 공식 국제연맹 경기규칙 PDF를 raw_docs/에 다운로드
- SHA-256 해시를 db/crawler_state.json에 기록해 변경 없는 파일은 건너뜀
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
INTL_SOURCES_PATH = BASE_DIR / "db" / "intl_sources.json"
RAW_DOCS_DIR = BASE_DIR / "raw_docs"
STATE_PATH = BASE_DIR / "db" / "crawler_state.json"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
    ),
    "Accept": "application/pdf,application/octet-stream,*/*;q=0.8",
}


def _load_state(state_path: Path) -> dict[str, Any]:
    if state_path.exists():
        try:
            return json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"files": {}}


def _save_state(state: dict[str, Any], state_path: Path) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(f"{state_path.name}.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, state_path)


def crawl_international_rules(
    sources_path: Path = INTL_SOURCES_PATH,
    raw_docs_dir: Path = RAW_DOCS_DIR,
    state_path: Path = STATE_PATH,
) -> list[dict[str, Any]]:
    """db/intl_sources.json의 모든 국제연맹 공식 경기규칙 PDF를 다운로드합니다."""
    sources = json.loads(sources_path.read_text(encoding="utf-8"))
    raw_docs_dir.mkdir(parents=True, exist_ok=True)
    state = _load_state(state_path)
    files_state = state.setdefault("files", {})
    results: list[dict[str, Any]] = []

    with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=60.0) as client:
        for item in sources:
            org = item["org_name"]
            doc_type = item["doc_type"]
            eff_date = item["effective_date"]
            url = item["url"]
            filename = f"{org}_{doc_type}_{eff_date}.pdf"
            target = raw_docs_dir / filename

            if target.exists() and filename in files_state:
                results.append({"file": filename, "status": "skipped_existing", "size": target.stat().st_size})
                continue

            try:
                resp = client.get(url)
                resp.raise_for_status()
                content = resp.content
                if not content.startswith(b"%PDF"):
                    raise ValueError(f"PDF 헤더가 아닙니다 (content-type={resp.headers.get('content-type')})")
                sha = hashlib.sha256(content).hexdigest()
                target.write_bytes(content)
                files_state[filename] = {
                    "org_name": org,
                    "doc_type": doc_type,
                    "effective_date": eff_date,
                    "source_url": url,
                    "sha256": sha,
                    "size_bytes": len(content),
                    "downloaded_at": datetime.now(timezone.utc).isoformat(),
                    "category": "international_rule",
                }
                results.append({"file": filename, "status": "downloaded", "size": len(content)})
                logger.info("다운로드 완료: %s (%.1f KB)", filename, len(content) / 1024)
            except Exception as exc:
                logger.error("다운로드 실패 (%s): %s", filename, exc)
                results.append({"file": filename, "status": "failed", "error": str(exc)})

    _save_state(state, state_path)
    return results


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    res = crawl_international_rules()
    for r in res:
        print(r)
