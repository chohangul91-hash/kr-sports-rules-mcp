"""회원종목단체 규정 URL 자동 탐색 및 수집 가능성 프로빙 모듈.

대한체육회 회원종목단체 현황(https://on.sports.or.kr/stat/statorg.do)의 실제 DOM
(`h3.indv306001__title`, `div.indv306001__card`)에서 전체 회원종목단체를 추출하고,
각 단체 홈페이지의 규정 페이지와 다운로드 패턴을 비동기 프로빙하여
`db/discovery_report.json` 및 `db/sources.json`에 반영합니다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
STAT_ORG_URL = "https://on.sports.or.kr/stat/statorg.do"
DEFAULT_SOURCES_PATH = BASE_DIR / "db" / "sources.json"
DEFAULT_REPORT_PATH = BASE_DIR / "db" / "discovery_report.json"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
}

RULE_KEYWORDS = ("정관", "규정", "제규정", "스포츠공정", "규칙", "회칙")
DIRECT_DL_PAT = re.compile(
    r"(download\.php|filedown|down\.do|download\.asp|download\.cm|/download/|\.hwp|\.hwpx|\.pdf|atchfile)",
    re.I,
)
POST_LINK_PAT = re.compile(r"(wr_id=|view|detail|bbs|board|idx=|seq=|no=)", re.I)


@dataclass
class DiscoveredOrg:
    org_name: str
    homepage_url: str
    rules_url: str | None = None
    rules_candidates: list[tuple[str, str]] = field(default_factory=list)
    status: str = "pending"
    pattern: str = "unknown"
    dl_count: int = 0
    sample_dl: str | None = None
    adapter: str = "generic_direct"
    enabled: bool = False


def fetch_member_organizations(url: str = STAT_ORG_URL, timeout: float = 20.0) -> list[DiscoveredOrg]:
    """on.sports.or.kr/stat/statorg.do에서 전체 회원종목단체명과 홈페이지 URL을 추출합니다."""
    resp = httpx.get(url, headers=DEFAULT_HEADERS, follow_redirects=True, timeout=timeout, verify=False)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    orgs: list[DiscoveredOrg] = []
    seen: set[str] = set()
    for h3 in soup.select("h3.indv306001__title"):
        raw_name = h3.get_text(" ", strip=True)
        name = re.sub(r"\[.*?\]", "", raw_name).strip()
        name = re.sub(r"^(?:사단법인|재단법인|\(사\)|\(재\)|\(사단법인\)|\(재단법인\))\s*", "", name).strip()
        card = h3.find_next_sibling("div", class_="indv306001__card")
        link = card.find("a", href=True) if card else None
        homepage = link["href"].strip() if link else ""
        if homepage and not homepage.startswith("http"):
            homepage = "http://" + homepage
        if name and homepage and name not in seen:
            seen.add(name)
            orgs.append(DiscoveredOrg(org_name=name, homepage_url=homepage))
    return orgs


async def _probe_single_org(
    sem: asyncio.Semaphore,
    client: httpx.AsyncClient,
    org: DiscoveredOrg,
    timeout: float = 10.0,
) -> DiscoveredOrg:
    async with sem:
        try:
            resp = await client.get(org.homepage_url, timeout=timeout)
            if resp.status_code >= 400:
                org.status = f"http_{resp.status_code}"
                return org

            soup = BeautifulSoup(resp.text, "html.parser")
            found: list[tuple[str, str]] = []
            seen_urls: set[str] = set()
            for a in soup.find_all("a", href=True):
                txt = a.get_text(" ", strip=True)
                href = a["href"].strip()
                if not txt or href.startswith(("javascript:", "#", "mailto:", "tel:")):
                    continue
                if any(k in txt for k in RULE_KEYWORDS) and len(txt) <= 30:
                    full = urljoin(str(resp.url), href)
                    if full not in seen_urls:
                        seen_urls.add(full)
                        found.append((txt, full))

            org.rules_candidates = found[:3]
            if not found:
                org.status = "no_rules_link_in_static_html"
                return org

            org.rules_url = found[0][1]
            r2 = await client.get(org.rules_url, timeout=timeout)
            if r2.status_code >= 400:
                org.status = f"rules_http_{r2.status_code}"
                return org

            s2 = BeautifulSoup(r2.text, "html.parser")
            direct_dl = [
                a["href"].strip()
                for a in s2.find_all("a", href=True)
                if DIRECT_DL_PAT.search(a["href"])
            ]
            org.status = "ok"
            if direct_dl:
                sample = direct_dl[0].lower()
                if "download.php" in sample:
                    org.pattern = "gnuboard_direct"
                elif any(k in sample for k in ("filedown", "down.do", "atchfile")):
                    org.pattern = "egov_direct"
                elif any(k in sample for k in (".pdf", ".hwp", ".hwpx")):
                    org.pattern = "static_file_direct"
                else:
                    org.pattern = "other_direct_download"
                org.dl_count = len(direct_dl)
                org.sample_dl = direct_dl[0][:120]
                org.adapter = "generic_direct"
            else:
                post_links = [
                    a["href"]
                    for a in s2.find_all("a", href=True)
                    if POST_LINK_PAT.search(a["href"])
                ]
                org.pattern = "board_list_needs_detail" if post_links else "js_or_empty_or_inline_text"
                org.adapter = "board_detail" if post_links else "playwright_required"
            return org
        except Exception as exc:
            org.status = f"error:{type(exc).__name__}"
            return org


async def probe_all_organizations(
    orgs: list[DiscoveredOrg],
    concurrency: int = 15,
    timeout: float = 10.0,
) -> list[DiscoveredOrg]:
    sem = asyncio.Semaphore(concurrency)
    async with httpx.AsyncClient(headers=DEFAULT_HEADERS, follow_redirects=True, verify=False) as client:
        tasks = [_probe_single_org(sem, client, org, timeout=timeout) for org in orgs]
        return await asyncio.gather(*tasks)


def run_discovery(report_path: Path = DEFAULT_REPORT_PATH) -> dict[str, Any]:
    """전체 회원종목단체 추출 + 프로빙을 수행하고 리포트를 저장합니다."""
    orgs = fetch_member_organizations()
    probed = asyncio.run(probe_all_organizations(orgs))

    status_counts = dict(Counter(o.status for o in probed))
    pattern_counts = dict(Counter(o.pattern for o in probed if o.status == "ok"))
    report = {
        "discovered_at": datetime.now().isoformat(timespec="seconds"),
        "source_url": STAT_ORG_URL,
        "total_organizations": len(probed),
        "status_summary": status_counts,
        "pattern_summary": pattern_counts,
        "organizations": [asdict(o) for o in probed],
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(
        "종목단체 탐색 완료: 총 %d곳, 규정 페이지 발견 %d곳 (직접 다운로드 %d곳)",
        len(probed),
        status_counts.get("ok", 0),
        sum(
            pattern_counts.get(k, 0)
            for k in ("gnuboard_direct", "egov_direct", "static_file_direct", "other_direct_download")
        ),
    )
    return report


def merge_into_sources(
    discovered: list[DiscoveredOrg],
    sources_path: Path = DEFAULT_SOURCES_PATH,
    enable_direct: bool = False,
) -> dict[str, Any]:
    """기존 db/sources.json을 유지하면서 신규 발견된 단체를 병합 저장합니다."""
    if sources_path.exists():
        data = json.loads(sources_path.read_text(encoding="utf-8"))
    else:
        data = {"sources": []}

    existing_names = {item["org_name"] for item in data.get("sources", [])}
    added = 0
    for org in discovered:
        if org.org_name in existing_names:
            continue
        is_direct = org.pattern in ("gnuboard_direct", "egov_direct", "static_file_direct", "other_direct_download")
        entry = {
            "org_name": org.org_name,
            "adapter": "generic_direct" if is_direct else org.adapter,
            "url": org.rules_url or org.homepage_url,
            "priority_keywords": ["스포츠공정위원회", "정관", "국가대표", "경기인"],
            "max_files": 2,
            "enabled": bool(enable_direct and is_direct),
            "discovered_pattern": org.pattern,
        }
        data["sources"].append(entry)
        added += 1

    sources_path.parent.mkdir(parents=True, exist_ok=True)
    sources_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info("sources.json 병합 완료: 신규 %d건 추가", added)
    return data


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    rep = run_discovery()
    print(json.dumps({k: rep[k] for k in ("total_organizations", "status_summary", "pattern_summary")}, ensure_ascii=False, indent=2))
