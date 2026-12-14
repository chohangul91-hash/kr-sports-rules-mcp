"""시·도 단위 회원종목단체 규정 전용 수집/점검 CLI.

사용 예시:
  python scripts/crawl_regional_members.py --probe                    # 다운로드 없이 규정 메뉴·후보만 점검
  python scripts/crawl_regional_members.py --update-urls              # 자동 탐색된 규정 URL을 db/regional_member_sources.json에 반영 + 수집
  python scripts/crawl_regional_members.py --sport 축구 --probe        # 특정 종목만 필터링해 점검
  python scripts/crawl_regional_members.py --region 경기               # 특정 시·도만 필터링해 수집
  python scripts/crawl_regional_members.py --org 서울특별시축구협회     # 특정 단체명 부분 문자열 필터
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import sys
import threading
from pathlib import Path
from typing import Any

import httpx

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.crawler import (  # noqa: E402
    ADAPTERS,
    DEFAULT_HEADERS,
    RAW_DOCS_DIR,
    REGIONAL_MEMBER_SOURCES_PATH,
    STATE_PATH,
    CrawlResult,
    _resolve_source_tls_verify,
    discover_regulation_menu_urls,
    download_candidate,
    load_state,
    save_state,
)

logger = logging.getLogger(__name__)


def _process_one(
    source: dict[str, Any],
    state: dict[str, Any],
    state_lock: threading.Lock,
    raw_docs_dir: Path,
    probe: bool,
) -> dict[str, Any]:
    org = source["org_name"]
    region = source.get("region", "")
    sport = source.get("sport", "")
    adapter_name = source.get("adapter", "regional_auto")
    adapter = ADAPTERS.get(adapter_name)
    if not adapter:
        return {
            "org_name": org,
            "region": region,
            "sport": sport,
            "ok": False,
            "candidates": 0,
            "downloaded": 0,
            "updated": 0,
            "skipped": 0,
            "failed": 1,
            "discovered_urls": [],
            "error": f"알 수 없는 어댑터: {adapter_name}",
        }

    verify_tls = _resolve_source_tls_verify(source)
    discovered_urls: list[str] = []
    try:
        with httpx.Client(
            headers=DEFAULT_HEADERS,
            follow_redirects=True,
            timeout=25.0,
            verify=verify_tls,
        ) as client:
            if source.get("discover_from_homepage"):
                for hp in [source["url"], *list(source.get("fallback_urls") or [])]:
                    found = discover_regulation_menu_urls(hp, client)
                    if found:
                        discovered_urls = found
                        break
            effective_source = dict(source)
            if discovered_urls:
                effective_source["url"] = discovered_urls[0]
                effective_source["discover_from_homepage"] = False
                if len(discovered_urls) > 1:
                    effective_source["extra_urls"] = discovered_urls[1:]

            candidates = adapter(effective_source, client)
            if probe:
                return {
                    "org_name": org,
                    "region": region,
                    "sport": sport,
                    "ok": len(candidates) > 0,
                    "candidates": len(candidates),
                    "downloaded": 0,
                    "updated": 0,
                    "skipped": 0,
                    "failed": 0 if candidates else 1,
                    "discovered_urls": discovered_urls,
                    "error": "" if candidates else "규정 다운로드 후보 0건",
                }

            if not candidates:
                return {
                    "org_name": org,
                    "region": region,
                    "sport": sport,
                    "ok": False,
                    "candidates": 0,
                    "downloaded": 0,
                    "updated": 0,
                    "skipped": 0,
                    "failed": 1,
                    "discovered_urls": discovered_urls,
                    "error": "규정 다운로드 후보 0건",
                }

            results: list[CrawlResult] = [
                download_candidate(c, client, state, raw_docs_dir, state_lock=state_lock)
                for c in candidates
            ]
            dl = sum(1 for r in results if r.status == "downloaded")
            up = sum(1 for r in results if r.status == "updated")
            sk = sum(1 for r in results if r.status == "skipped")
            fa = sum(1 for r in results if r.status == "failed")
            first_err = next((r.error or "" for r in results if r.status == "failed"), "")
            return {
                "org_name": org,
                "region": region,
                "sport": sport,
                "ok": (dl + up + sk) > 0,
                "candidates": len(candidates),
                "downloaded": dl,
                "updated": up,
                "skipped": sk,
                "failed": fa,
                "discovered_urls": discovered_urls,
                "error": first_err if (dl + up + sk) == 0 else "",
            }
    except Exception as exc:
        return {
            "org_name": org,
            "region": region,
            "sport": sport,
            "ok": False,
            "candidates": 0,
            "downloaded": 0,
            "updated": 0,
            "skipped": 0,
            "failed": 1,
            "discovered_urls": discovered_urls,
            "error": str(exc),
        }


def _update_discovered_urls(
    sources_path: Path,
    summaries: list[dict[str, Any]],
) -> int:
    cfg = json.loads(sources_path.read_text(encoding="utf-8"))
    by_org = {s["org_name"]: s for s in summaries if s.get("ok") and s.get("discovered_urls")}
    updated_count = 0
    for src in cfg.get("sources", []):
        hit = by_org.get(src["org_name"])
        if not hit:
            continue
        urls = hit["discovered_urls"]
        if src.get("discover_from_homepage"):
            src.setdefault("homepage", src["url"])
            src["url"] = urls[0]
            src["discover_from_homepage"] = False
            if len(urls) > 1:
                src["extra_urls"] = urls[1:]
            updated_count += 1
    if updated_count > 0:
        sources_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return updated_count


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="시·도 종목단체 규정 수집기")
    parser.add_argument(
        "--sources",
        type=Path,
        default=REGIONAL_MEMBER_SOURCES_PATH,
        help="시·도 종목단체 소스 JSON 경로",
    )
    parser.add_argument("--raw-dir", type=Path, default=RAW_DOCS_DIR, help="원본 문서 저장 폴더")
    parser.add_argument("--state", type=Path, default=STATE_PATH, help="크롤러 상태 JSON 경로")
    parser.add_argument("--org", type=str, default="", help="특정 단체명 부분 문자열 필터")
    parser.add_argument("--region", type=str, default="", help="특정 시·도 부분 문자열 필터 (예: 서울, 경기)")
    parser.add_argument("--sport", type=str, default="", help="특정 종목 부분 문자열 필터 (예: 축구, 태권도)")
    parser.add_argument("--workers", type=int, default=8, help="병렬 수집 워커 수 (기본 8)")
    parser.add_argument("--probe", action="store_true", help="다운로드 없이 규정 메뉴 탐색 및 후보 건수만 점검")
    parser.add_argument(
        "--update-urls",
        action="store_true",
        help="홈페이지에서 자동 탐색해 성공한 규정 URL을 db/regional_member_sources.json에 저장",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="상세 로그 출력")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )

    if not args.sources.exists():
        print(f"소스 파일이 없습니다: {args.sources}")
        return 1

    cfg = json.loads(args.sources.read_text(encoding="utf-8"))
    sources = [s for s in cfg.get("sources", []) if s.get("enabled", True)]
    if args.org.strip():
        needle = args.org.strip()
        sources = [s for s in sources if needle in s["org_name"]]
    if args.region.strip():
        rneedle = args.region.strip()
        sources = [s for s in sources if rneedle in s.get("region", "") or rneedle in s["org_name"]]
    if args.sport.strip():
        sneedle = args.sport.strip()
        sources = [s for s in sources if sneedle in s.get("sport", "") or sneedle in s["org_name"]]

    if not sources:
        print(
            f"일치하는 시·도 종목단체가 없습니다 (org={args.org!r}, region={args.region!r}, sport={args.sport!r})."
        )
        return 1

    state = load_state(args.state)
    state_lock = threading.Lock()
    order = {s["org_name"]: idx for idx, s in enumerate(sources)}
    summaries: list[dict[str, Any]] = []

    if args.workers > 1 and len(sources) > 1:
        total = len(sources)
        done = 0
        print(f"=== 시·도 종목단체 규정 병렬 수집 시작 ({total}곳, 워커 {args.workers}) ===", flush=True)
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            futs = [
                pool.submit(_process_one, src, state, state_lock, args.raw_dir, args.probe)
                for src in sources
            ]
            for fut in concurrent.futures.as_completed(futs):
                res = fut.result()
                summaries.append(res)
                done += 1
                tag = "OK  " if res["ok"] else "FAIL"
                info = (
                    f"후보 {res['candidates']:2d} · 신규 {res['downloaded']:2d} · 스킵 {res['skipped']:2d}"
                    if res["ok"]
                    else (res["error"] or "0건")[:50]
                )
                print(
                    f"  [{done:2d}/{total:2d}] [{tag}] ({res['sport'] or '-':<6s}) {res['org_name']:<18s} | {info}",
                    flush=True,
                )
    else:
        for src in sources:
            summaries.append(_process_one(src, state, state_lock, args.raw_dir, args.probe))

    summaries.sort(key=lambda x: order.get(x["org_name"], 9999))

    if not args.probe:
        save_state(state, args.state)

    updated_urls = 0
    if args.update_urls:
        updated_urls = _update_discovered_urls(args.sources, summaries)

    mode_label = "PROBE" if args.probe else "CRAWL"
    print(f"=== 시·도 종목단체 규정 수집 결과 ({mode_label}, 대상 {len(summaries)}곳) ===")
    for s in summaries:
        tag = "OK  " if s["ok"] else "FAIL"
        if args.probe:
            detail = f"후보 {s['candidates']:3d}건"
        else:
            detail = (
                f"후보 {s['candidates']:3d} | 신규 {s['downloaded']:2d} · 갱신 {s['updated']:2d} "
                f"· 스킵 {s['skipped']:2d} · 실패 {s['failed']:2d}"
            )
        extra = f" | {s['error']}" if s["error"] else ""
        if s["discovered_urls"]:
            extra += f" | 탐색URL: {s['discovered_urls'][0]}"
        label = f"{s['sport'] or '-'}"
        print(f"[{tag}] ({label:<6s}) {s['org_name']:<18s} | {detail}{extra}")

    ok_cnt = sum(1 for s in summaries if s["ok"])
    fail_orgs = [s["org_name"] for s in summaries if not s["ok"]]
    tot_dl = sum(s["downloaded"] for s in summaries)
    tot_up = sum(s["updated"] for s in summaries)
    tot_sk = sum(s["skipped"] for s in summaries)
    tot_cands = sum(s["candidates"] for s in summaries)
    print(
        f"\n요약: 성공 {ok_cnt}/{len(summaries)}곳 | 후보 총 {tot_cands}건"
        + ("" if args.probe else f" | 신규 {tot_dl} · 갱신 {tot_up} · 스킵 {tot_sk}")
    )
    if updated_urls:
        print(f"db/regional_member_sources.json 자동 탐색 URL {updated_urls}곳 반영 완료")
    if fail_orgs:
        print(f"미수집/점검 필요 단체({len(fail_orgs)}곳): {', '.join(fail_orgs[:20])}" + (" ..." if len(fail_orgs) > 20 else ""))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
