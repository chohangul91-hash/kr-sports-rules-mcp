"""시·도 단위 회원종목단체 공식 웹사이트 자동 발굴 및 규정 페이지 점검 CLI.

기능:
  1) --scan-federations : db/sources.json의 중앙 종목단체 홈페이지 및 시·도지부 디렉터리에서
                          시·도 종목단체 공식 URL을 자동 추출합니다.
  2) --probe            : 발굴된 URL(및 기존 등록 URL)의 규정 메뉴·다운로드 후보 건수를 병렬 점검합니다.
  3) --save             : 후보 1건 이상 확인된 단체를 db/regional_member_sources.json에 안전 병합합니다.
  4) --scan-councils    : 17개 시·도체육회 홈페이지에서 '회원종목단체 경영공시' 허브 URL을 탐색합니다.

사용 예시:
  python scripts/discover_regional_members.py --scan-federations --probe --save --scan-councils
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import logging
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.crawler import (  # noqa: E402
    DEFAULT_HEADERS,
    REGIONAL_MEMBER_SOURCES_PATH,
    REGIONAL_SOURCES_PATH,
    SOURCES_PATH,
    _decode_html,
    _extract_board_detail_candidates_from_html,
    _extract_direct_candidates_from_html,
    _extract_html_article_candidate,
    _follow_html_redirects,
    _same_site_host,
    crawl_imweb_board,
    discover_regulation_menu_urls,
)

logger = logging.getLogger(__name__)

DISCOVERY_REPORT_PATH = ROOT_DIR / "db" / "regional_member_discovery_report.json"

# 17개 시·도 정식 명칭 및 다양한 약칭/구명칭 매핑 (긴 패턴 우선 매칭용)
REGION_PATTERNS: tuple[tuple[str, str], ...] = (
    ("서울특별시", "서울특별시"),
    ("부산광역시", "부산광역시"),
    ("대구광역시", "대구광역시"),
    ("인천광역시", "인천광역시"),
    ("광주광역시", "광주광역시"),
    ("대전광역시", "대전광역시"),
    ("울산광역시", "울산광역시"),
    ("세종특별자치시", "세종특별자치시"),
    ("강원특별자치도", "강원특별자치도"),
    ("전북특별자치도", "전북특별자치도"),
    ("제주특별자치도", "제주특별자치도"),
    ("충청북도", "충청북도"),
    ("충청남도", "충청남도"),
    ("전라북도", "전북특별자치도"),
    ("전라남도", "전라남도"),
    ("경상북도", "경상북도"),
    ("경상남도", "경상남도"),
    ("서울시", "서울특별시"),
    ("부산시", "부산광역시"),
    ("대구시", "대구광역시"),
    ("인천시", "인천광역시"),
    ("광주시", "광주광역시"),
    ("대전시", "대전광역시"),
    ("울산시", "울산광역시"),
    ("세종시", "세종특별자치시"),
    ("경기도", "경기도"),
    ("강원도", "강원특별자치도"),
    ("제주도", "제주특별자치도"),
    ("서울", "서울특별시"),
    ("부산", "부산광역시"),
    ("대구", "대구광역시"),
    ("인천", "인천광역시"),
    ("광주", "광주광역시"),
    ("대전", "대전광역시"),
    ("울산", "울산광역시"),
    ("세종", "세종특별자치시"),
    ("경기", "경기도"),
    ("강원", "강원특별자치도"),
    ("충북", "충청북도"),
    ("충남", "충청남도"),
    ("전북", "전북특별자치도"),
    ("전남", "전라남도"),
    ("경북", "경상북도"),
    ("경남", "경상남도"),
    ("제주", "제주특별자치도"),
)

REGION_ORDER: dict[str, int] = {
    "서울특별시": 1,
    "부산광역시": 2,
    "대구광역시": 3,
    "인천광역시": 4,
    "광주광역시": 5,
    "대전광역시": 6,
    "울산광역시": 7,
    "세종특별자치시": 8,
    "경기도": 9,
    "강원특별자치도": 10,
    "충청북도": 11,
    "충청남도": 12,
    "전북특별자치도": 13,
    "전라남도": 14,
    "경상북도": 15,
    "경상남도": 16,
    "제주특별자치도": 17,
}

# 중앙 종목단체 중 알려진 시·도지부 디렉터리 추가 페이지
EXTRA_FEDERATION_DIRECTORY_URLS: dict[str, list[str]] = {
    "대한태권도협회": ["https://www.koreataekwondo.co.kr/e008"],
    "대한축구협회": ["https://www.kfa.or.kr/"],
    "대한검도회": ["https://www.kumdo.org/"],
}

# 시·도체육회별 알려진 회원종목단체 현황 페이지 (누락 지역 보강)
EXTRA_COUNCIL_DIRECTORY_URLS: list[tuple[str, str]] = [
    ("서울특별시체육회", "https://www.seoulsports.or.kr/user/nd43490.do?menuCode=www/1000"),
    ("인천광역시체육회", "https://www.icsports.or.kr/fmcs/176"),
    ("대전광역시체육회", "https://www.djsc.or.kr/content/sports"),
    ("울산광역시체육회", "http://www.ussc.or.kr/organ_01.html"),
    ("세종특별자치시체육회", "https://sejongsc.or.kr/content/71"),
    ("세종특별자치시체육회", "https://sejongsc.or.kr/content/147"),
    ("경기도체육회", "https://ggsports.or.kr/gg_sports_group/sports_games/groups-status"),
    ("강원특별자치도체육회", "https://www.gwsports.or.kr/Home/H40000/H40200/H40201/boardList"),
    ("충청남도체육회", "https://www.cnsports.or.kr/home/content.do?menu_cd=000025"),
    ("전북특별자치도체육회", "https://www.jbsports.or.kr/site/menu/MENU_000000000000030"),
    ("경상남도체육회", "https://www.gnsports.or.kr/home/010501/0000/main.do"),
]

# 중앙단체 사이트에서 시·도지부 안내 서브페이지를 찾을 때 쓰는 키워드
DIRECTORY_SUBPAGE_RE = re.compile(
    r"(시[·.\s]?도|지부|회원단체|가맹단체|산하단체|관련\s*사이트|유관\s*기관|패밀리|family|branch|local)",
    re.I,
)

# 시·도체육회 사이트에서 회원종목단체 경영공시 허브를 찾을 때 쓰는 키워드
COUNCIL_HUB_RE = re.compile(
    r"(회원종목단체|회원단체|종목단체|경영공시|가맹단체)",
    re.I,
)

# 공식 종목단체 홈페이지가 아닌 외부 도메인 제외 목록
EXCLUDED_DOMAINS: tuple[str, ...] = (
    "youtube.com",
    "youtu.be",
    "instagram.com",
    "facebook.com",
    "fb.com",
    "twitter.com",
    "x.com",
    "tiktok.com",
    "naver.com",
    "daum.net",
    "kakao.com",
    "tistory.com",
    "google.com",
    "apple.com",
    "hancom.com",
    "adobe.com",
    "mcst.go.kr",
    "kspo.or.kr",
    "koreanpc.or.kr",
    "kada-ad.or.kr",
    "sports.or.kr",
    "law.go.kr",
    "acrc.go.kr",
    "k-sec.or.kr",
    "gbe.kr",
    "kusf.or.kr",
    "jumprope.co.kr",
    "sportssy.or.kr",
    "kbs.co.kr",
    "mbc.co.kr",
    "sbs.co.kr",
    "yna.co.kr",
)

# 구·군 체육회 도메인 패턴 제외 (e스포츠 도메인은 유지)
DISTRICT_COUNCIL_HOST_RE = re.compile(r"(7330\.com$|(?<!e)sports\.(?:or\.kr|com)$)", re.I)

_KNOWN_EXISTING_HOSTS_CACHE: set[str] | None = None


def _load_known_existing_hosts() -> set[str]:
    """db/sources.json(중앙) 및 db/regional_sources.json(시·도체육회)에 이미 등록된 호스트 목록을 반환합니다."""
    global _KNOWN_EXISTING_HOSTS_CACHE
    if _KNOWN_EXISTING_HOSTS_CACHE is not None:
        return _KNOWN_EXISTING_HOSTS_CACHE
    hosts: set[str] = set()
    for path in (SOURCES_PATH, REGIONAL_SOURCES_PATH):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            for src in data.get("sources", []):
                for key in ("url", "homepage"):
                    u = src.get(key) or ""
                    if u:
                        h = urlsplit(u).netloc.lower().split(":", 1)[0].removeprefix("www.")
                        if h:
                            hosts.add(h)
        except Exception:
            continue
    _KNOWN_EXISTING_HOSTS_CACHE = hosts
    return hosts


def _is_known_national_or_council_host(host: str) -> bool:
    clean = host.lower().split(":", 1)[0].removeprefix("www.")
    return clean in _load_known_existing_hosts()

SKIP_NATIONAL_ORGS: set[str] = {
    "대한체육회",
    "한국도핑방지위원회",
    "대한장애인체육회",
}

ONCLICK_HTTP_RE = re.compile(r"https?://[^\s'\"<>)\]]+", re.I)


def extract_sport_and_suffix(national_org: str) -> tuple[str, str]:
    """중앙 종목단체명에서 (종목명, 단체접미사)를 추출합니다. 예: 대한축구협회 -> ('축구', '협회')."""
    name = re.sub(r"\s+", "", national_org or "")
    for prefix in ("대한민국", "대한", "한국"):
        if name.startswith(prefix) and len(name) > len(prefix) + 1:
            name = name[len(prefix):]
            break
    for suffix in ("경기연맹", "총협회", "연맹", "협회", "회"):
        if name.endswith(suffix) and len(name) > len(suffix):
            sport = name[: -len(suffix)]
            clean_suffix = "연맹" if suffix == "경기연맹" else ("협회" if suffix == "총협회" else suffix)
            return sport, clean_suffix
    return name, "협회"


def normalize_regional_member_org(
    raw_label: str,
    fallback_sport: str = "",
    fallback_suffix: str = "협회",
) -> tuple[str, str, str] | None:
    """라벨 텍스트에서 (정규화 단체명, 시·도 정식명, 종목명)을 추출합니다.

    시·도체육회/시·도장애인체육회 자체이거나 지역 매칭이 없으면 None을 반환합니다.
    """
    txt = re.sub(r"\s+", "", raw_label or "")
    txt = re.sub(r"^\([^)]*\)|\[[^\]]*\]", "", txt)
    if not txt or len(txt) > 36:
        return None
    if "체육회" in txt or "장애인" in txt:
        return None

    matched_region = ""
    rest = ""
    for pat, canonical in REGION_PATTERNS:
        if txt.startswith(pat):
            matched_region = canonical
            rest = txt[len(pat):]
            break
    if not matched_region:
        return None

    # 라벨이 '서울', '경기도', '부산지부', '서울시지회'처럼 지역명만 있거나 지부/지회인 경우
    if not rest or rest in ("지부", "지회", "본회", "본부", "시", "도"):
        if not fallback_sport:
            return None
        return f"{matched_region}{fallback_sport}{fallback_suffix}", matched_region, fallback_sport

    # 라벨에 종목/단체명이 함께 있는 경우 (예: '서울시축구협회', '경기태권도협회', '부산검도회')
    if rest.endswith(("협회", "연맹", "회")):
        sport_part = rest
        for sfx in ("경기연맹", "총협회", "연맹", "협회", "회"):
            if sport_part.endswith(sfx) and len(sport_part) > len(sfx):
                sport_part = sport_part[: -len(sfx)]
                break
        if not sport_part or len(sport_part) < 1:
            if not fallback_sport:
                return None
            return f"{matched_region}{fallback_sport}{fallback_suffix}", matched_region, fallback_sport
        return f"{matched_region}{rest}", matched_region, sport_part

    # 라벨이 '서울축구', '경기태권도'처럼 접미사 없이 종목명만 있는 경우
    if fallback_sport and fallback_sport in rest:
        return f"{matched_region}{fallback_sport}{fallback_suffix}", matched_region, fallback_sport

    return None


def is_excluded_external_url(url: str, source_host: str) -> bool:
    """동일 사이트·비HTTP·SNS/포털/정부기관·중앙단체·시도체육회·구군체육회 링크를 제외합니다."""
    if not url:
        return True
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return True
    host = parts.netloc.lower().split(":", 1)[0].removeprefix("www.")
    if source_host and _same_site_host(host, source_host):
        return True
    if host.endswith(".go.kr"):
        return True
    if DISTRICT_COUNCIL_HOST_RE.search(host):
        return True
    for dom in EXCLUDED_DOMAINS:
        if host == dom or host.endswith("." + dom):
            return True
    if _is_known_national_or_council_host(host):
        return True
    return False


def _clean_homepage_url(url: str) -> str:
    """발굴된 URL을 깔끔한 홈페이지/진입 URL로 정리합니다."""
    parts = urlsplit(url.strip())
    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/") and not parts.query:
        return f"{parts.scheme}://{parts.netloc}{path}"
    if parts.query:
        return f"{parts.scheme}://{parts.netloc}{path}?{parts.query}"
    return f"{parts.scheme}://{parts.netloc}{path}"


def extract_member_links_from_html(
    html: str,
    page_url: str,
    national_org: str,
) -> list[dict[str, str]]:
    """HTML에서 시·도 종목단체 외부 링크 목록을 추출합니다."""
    source_host = urlsplit(page_url).netloc
    fallback_sport, fallback_suffix = extract_sport_and_suffix(national_org)
    soup = BeautifulSoup(html, "html.parser")

    found: list[dict[str, str]] = []
    seen_orgs: set[str] = set()
    seen_hosts: set[str] = set()

    def _try_add(label: str, raw_url: str) -> None:
        raw = (raw_url or "").strip()
        if not raw or raw.startswith(("javascript:", "#", "mailto:", "tel:")):
            return
        full_url = urljoin(page_url, raw)
        if is_excluded_external_url(full_url, source_host):
            return
        norm = normalize_regional_member_org(label, fallback_sport=fallback_sport, fallback_suffix=fallback_suffix)
        if not norm:
            return
        org_name, region, sport = norm
        host = urlsplit(full_url).netloc.lower().split(":", 1)[0]
        if org_name in seen_orgs or host in seen_hosts:
            return
        seen_orgs.add(org_name)
        seen_hosts.add(host)
        found.append(
            {
                "org_name": org_name,
                "region": region,
                "sport": sport,
                "homepage": _clean_homepage_url(full_url),
                "discovered_from": national_org,
            }
        )

    # 1) <a href> 및 onclick="window.open('http...')"
    for a in soup.find_all("a"):
        label = a.get_text(" ", strip=True) or (a.get("title") or "")
        if not label:
            img = a.find("img")
            if img:
                label = (img.get("alt") or img.get("title") or "").strip()
        href = (a.get("href") or "").strip()
        if href and not href.startswith(("javascript:", "#")):
            _try_add(label, href)
        else:
            oc = (a.get("onclick") or "") + " " + href
            m = ONCLICK_HTTP_RE.search(oc)
            if m:
                _try_add(label, m.group(0))

    # 2) <option value="http..."> (Family Site 드롭다운)
    for opt in soup.find_all("option"):
        val = (opt.get("value") or "").strip()
        if not val:
            continue
        if not val.startswith(("http://", "https://")) and re.match(r"^(?:www\.)?[a-z0-9.-]+\.[a-z]{2,}", val, re.I):
            val = "http://" + val
        if val.startswith(("http://", "https://")):
            _try_add(opt.get_text(" ", strip=True), val)

    # 3) <area href="..." alt="..."> (전국 지도 이미지맵)
    for area in soup.find_all("area", href=True):
        label = (area.get("alt") or area.get("title") or "").strip()
        _try_add(label, area["href"])

    return found


def _find_directory_subpages(html: str, base_url: str, max_subpages: int = 2) -> list[str]:
    """중앙 종목단체 홈페이지에서 시·도지부/회원단체 안내 서브페이지 링크를 찾습니다."""
    base_host = urlsplit(base_url).netloc
    soup = BeautifulSoup(html, "html.parser")
    out: list[str] = []
    seen: set[str] = {base_url}
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        txt = a.get_text(" ", strip=True)
        if not txt or len(txt) > 30:
            continue
        if not DIRECTORY_SUBPAGE_RE.search(txt):
            continue
        full = urljoin(base_url, href)
        if full in seen or not _same_site_host(base_host, urlsplit(full).netloc):
            continue
        seen.add(full)
        out.append(full)
        if len(out) >= max_subpages:
            break
    return out


def _scan_one_federation(org_name: str, seed_urls: list[str]) -> list[dict[str, str]]:
    results: list[dict[str, str]] = []
    seen_orgs: set[str] = set()
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=15.0, verify=False) as client:
            pages_to_scan = list(dict.fromkeys(seed_urls))
            fetched_subpages: list[str] = []
            for idx, url in enumerate(pages_to_scan):
                try:
                    resp = client.get(url, timeout=15.0)
                    if resp.status_code >= 400:
                        continue
                    final_url, html = _follow_html_redirects(resp, client, max_hops=1)
                    hits = extract_member_links_from_html(html, final_url, org_name)
                    for h in hits:
                        if h["org_name"] not in seen_orgs:
                            seen_orgs.add(h["org_name"])
                            results.append(h)
                    # 첫 번째 페이지(메인 홈페이지)에서 시·도지부 안내 서브페이지 최대 2곳 추가 탐색
                    if idx == 0:
                        for sub in _find_directory_subpages(html, final_url, max_subpages=2):
                            if sub not in pages_to_scan and sub not in fetched_subpages:
                                fetched_subpages.append(sub)
                except Exception as exc:
                    logger.debug("중앙단체 스캔 실패 (%s %s): %s", org_name, url, exc)

            for sub_url in fetched_subpages:
                try:
                    resp = client.get(sub_url, timeout=15.0)
                    if resp.status_code >= 400:
                        continue
                    final_url, html = _follow_html_redirects(resp, client, max_hops=1)
                    for h in extract_member_links_from_html(html, final_url, org_name):
                        if h["org_name"] not in seen_orgs:
                            seen_orgs.add(h["org_name"])
                            results.append(h)
                except Exception:
                    continue
    except Exception as exc:
        logger.debug("중앙단체 클라이언트 오류 (%s): %s", org_name, exc)
    return results


def scan_federations(
    sources_path: Path = SOURCES_PATH,
    workers: int = 10,
) -> list[dict[str, str]]:
    """db/sources.json의 중앙 종목단체들을 병렬 스캔하여 시·도 종목단체 공식 URL을 발굴합니다."""
    cfg = json.loads(sources_path.read_text(encoding="utf-8"))
    by_org: dict[str, list[str]] = {}
    for src in cfg.get("sources", []):
        org = src.get("org_name", "")
        if not org or org in SKIP_NATIONAL_ORGS:
            continue
        url = src.get("url", "")
        if not url:
            continue
        parts = urlsplit(url)
        root_url = f"{parts.scheme}://{parts.netloc}/"
        bucket = by_org.setdefault(org, [])
        if root_url not in bucket:
            bucket.append(root_url)
        for extra in EXTRA_FEDERATION_DIRECTORY_URLS.get(org, []):
            if extra not in bucket:
                bucket.append(extra)

    all_found: list[dict[str, str]] = []
    seen_orgs: set[str] = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {
            pool.submit(_scan_one_federation, org, urls): org
            for org, urls in by_org.items()
        }
        for fut in concurrent.futures.as_completed(futs):
            for item in fut.result():
                if item["org_name"] not in seen_orgs:
                    seen_orgs.add(item["org_name"])
                    all_found.append(item)

    all_found.sort(key=lambda x: (x["sport"], REGION_ORDER.get(x["region"], 99), x["org_name"]))
    return all_found


def _probe_one_member(entry: dict[str, Any]) -> dict[str, Any]:
    """발굴된 단일 시·도 종목단체 홈페이지에서 규정 페이지 및 다운로드 후보 존재 여부를 빠르게 점검합니다."""
    org = entry["org_name"]
    homepage = entry.get("homepage") or entry.get("url") or ""
    start_url = entry.get("url") or homepage
    discover_flag = entry.get("discover_from_homepage", True)
    priority_kws = ["규약", "정관", "스포츠공정위원회", "선거관리", "규정"]

    result: dict[str, Any] = {
        "org_name": org,
        "region": entry.get("region", ""),
        "sport": entry.get("sport", ""),
        "homepage": homepage,
        "url": start_url,
        "extra_urls": [],
        "adapter": entry.get("adapter", "regional_auto"),
        "candidates": 0,
        "ok": False,
        "discovered_from": entry.get("discovered_from", ""),
        "error": "",
    }
    fast_timeout = httpx.Timeout(connect=5.0, read=8.0, write=5.0, pool=5.0)
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=fast_timeout, verify=False) as client:
            r_init = client.get(start_url)
            if r_init.status_code >= 400:
                result["error"] = f"HTTP {r_init.status_code}"
                return result

            discovered_urls: list[str] = []
            if discover_flag:
                discovered_urls = discover_regulation_menu_urls(start_url, client, max_urls=2)
            effective_url = discovered_urls[0] if discovered_urls else str(r_init.url)
            extra_urls = discovered_urls[1:2] if len(discovered_urls) > 1 else []

            adapter_name = entry.get("adapter", "regional_auto")
            probe_src = {
                "org_name": org,
                "url": effective_url,
                "homepage": homepage,
                "priority_keywords": priority_kws,
                "max_files": 4,
                "max_pages": 1,
            }

            cands = []
            if adapter_name == "imweb_board":
                cands = crawl_imweb_board(probe_src, client)
            else:
                for check_url in [effective_url, *extra_urls]:
                    try:
                        rp = r_init if check_url == str(r_init.url) else client.get(check_url)
                        if rp.status_code >= 400:
                            continue
                        final_u, html = _follow_html_redirects(rp, client, max_hops=1)
                        cands = _extract_direct_candidates_from_html(html, final_u, org, priority_kws, max_files=20)
                        if not cands:
                            cands = _extract_board_detail_candidates_from_html(
                                html, final_u, {**probe_src, "url": final_u, "max_files": 3}, client
                            )
                        if not cands and ("imweb" in html.lower() or "bmode=view" in html.lower()):
                            cands = crawl_imweb_board({**probe_src, "url": final_u, "max_files": 3}, client)
                            if cands:
                                adapter_name = "imweb_board"
                        if not cands:
                            html_cand = _extract_html_article_candidate(html, final_u, org)
                            if html_cand:
                                cands = [html_cand]
                        if cands:
                            effective_url = final_u
                            break
                    except Exception:
                        continue

            result["url"] = effective_url
            result["extra_urls"] = [u for u in extra_urls if u != effective_url]
            result["adapter"] = adapter_name
            result["candidates"] = len(cands)
            result["ok"] = len(cands) > 0
            if not cands:
                result["error"] = "규정 다운로드 후보 0건"
    except Exception as exc:
        result["error"] = str(exc)[:80]
    return result


def probe_members(entries: list[dict[str, Any]], workers: int = 12, stream: bool = True) -> list[dict[str, Any]]:
    """발굴된 시·도 종목단체 목록을 병렬 프로브하며 진행 상황을 실시간 출력합니다."""
    if not entries:
        return []
    total = len(entries)
    out: list[dict[str, Any]] = []
    done = 0
    if stream:
        print(f"\n=== 규정 페이지 병렬 프로브 시작 ({total}곳, 워커 {workers}) ===", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_probe_one_member, e) for e in entries]
        for fut in concurrent.futures.as_completed(futs):
            res = fut.result()
            out.append(res)
            done += 1
            if stream:
                tag = "OK  " if res["ok"] else "ZERO"
                detail = f"후보 {res['candidates']:2d}건 ({res['adapter']})" if res["ok"] else res["error"]
                print(
                    f"  [{done:2d}/{total:2d}] [{tag}] ({res['sport']:<6s}) {res['org_name']:<18s} | {detail}",
                    flush=True,
                )
    out.sort(key=lambda x: (not x["ok"], x["sport"], REGION_ORDER.get(x["region"], 99), x["org_name"]))
    return out


def merge_discovered_into_sources(
    sources_path: Path,
    probed_entries: list[dict[str, Any]],
) -> tuple[int, int]:
    """후보 1건 이상 확인된 단체를 regional_member_sources.json에 안전 병합합니다.

    Returns:
        (added_count, updated_count)
    """
    if sources_path.exists():
        cfg = json.loads(sources_path.read_text(encoding="utf-8"))
    else:
        cfg = {"sources": []}

    existing_list: list[dict[str, Any]] = list(cfg.get("sources", []))
    by_org: dict[str, dict[str, Any]] = {s["org_name"]: s for s in existing_list}
    existing_hosts: set[str] = {
        urlsplit(s.get("url") or s.get("homepage") or "").netloc.lower().split(":", 1)[0].removeprefix("www.")
        for s in existing_list
        if s.get("url") or s.get("homepage")
    }

    added = 0
    updated = 0
    for item in probed_entries:
        if not item.get("ok") or item.get("candidates", 0) <= 0:
            continue
        org = item["org_name"]
        item_host = urlsplit(item.get("url") or item.get("homepage") or "").netloc.lower().split(":", 1)[0].removeprefix("www.")
        if org in by_org:
            cur = by_org[org]
            # 수동 확정된 항목(discover_from_homepage=False & enabled=True)은 덮어쓰지 않음
            if cur.get("enabled", True) and not cur.get("discover_from_homepage", False):
                continue
            cur["url"] = item["url"]
            cur["adapter"] = item.get("adapter", "regional_auto")
            cur["discover_from_homepage"] = False
            if item.get("extra_urls"):
                cur["extra_urls"] = item["extra_urls"]
            updated += 1
        elif item_host and item_host in existing_hosts:
            continue
        else:
            if item_host:
                existing_hosts.add(item_host)
            new_rec: dict[str, Any] = {
                "org_name": org,
                "region": item.get("region", ""),
                "sport": item.get("sport", ""),
                "group": "시·도종목단체",
                "adapter": item.get("adapter", "regional_auto"),
                "url": item["url"],
                "homepage": item.get("homepage") or item["url"],
                "discover_from_homepage": False,
                "priority_keywords": [
                    "규약",
                    "정관",
                    "스포츠공정위원회",
                    "선거관리",
                    "규정",
                ],
                "max_files": 100,
                "enabled": True,
            }
            if item.get("extra_urls"):
                new_rec["extra_urls"] = item["extra_urls"]
            existing_list.append(new_rec)
            by_org[org] = new_rec
            added += 1

    existing_list.sort(
        key=lambda x: (x.get("sport", ""), REGION_ORDER.get(x.get("region", ""), 99), x["org_name"])
    )
    cfg["sources"] = existing_list
    sources_path.parent.mkdir(parents=True, exist_ok=True)
    sources_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return added, updated


def _scan_one_council_hub(council: dict[str, Any]) -> dict[str, Any]:
    org = council["org_name"]
    homepage = council.get("homepage") or council["url"]
    hub_links: list[dict[str, str]] = []
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=15.0, verify=False) as client:
            resp = client.get(homepage, timeout=15.0)
            if resp.status_code < 400:
                final_url, html = _follow_html_redirects(resp, client, max_hops=1)
                base_host = urlsplit(final_url).netloc
                soup = BeautifulSoup(html, "html.parser")
                seen: set[str] = set()
                for a in soup.find_all("a", href=True):
                    txt = a.get_text(" ", strip=True)
                    if not txt or len(txt) > 35 or not COUNCIL_HUB_RE.search(txt):
                        continue
                    href = a["href"].strip()
                    if not href or href.startswith(("javascript:", "#")):
                        continue
                    full = urljoin(final_url, href)
                    if full in seen or not _same_site_host(base_host, urlsplit(full).netloc):
                        continue
                    seen.add(full)
                    hub_links.append({"label": txt, "url": full})
    except Exception as exc:
        return {"org_name": org, "homepage": homepage, "hubs": [], "error": str(exc)}
    return {"org_name": org, "homepage": homepage, "hubs": hub_links[:6], "error": ""}


def scan_councils(
    regional_sources_path: Path = REGIONAL_SOURCES_PATH,
    workers: int = 8,
) -> list[dict[str, Any]]:
    """17개 시·도체육회 홈페이지에서 회원종목단체/경영공시 허브 URL을 탐색합니다."""
    cfg = json.loads(regional_sources_path.read_text(encoding="utf-8"))
    councils = [s for s in cfg.get("sources", []) if s.get("regional_group") == "시·도체육회"]
    out: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_scan_one_council_hub, c) for c in councils]
        for fut in concurrent.futures.as_completed(futs):
            out.append(fut.result())
    order = {c["org_name"]: i for i, c in enumerate(councils)}
    out.sort(key=lambda x: order.get(x["org_name"], 99))
    return out


def _region_from_council_org(council_org: str) -> str:
    """시·도체육회 이름에서 시·도 정식 명칭을 추출합니다. 예: 부산광역시체육회 -> 부산광역시."""
    name = re.sub(r"\s+", "", council_org or "")
    for pat, canonical in REGION_PATTERNS:
        if name.startswith(pat):
            return canonical
    return ""


def _normalize_sport_name_from_council_row(raw_text: str, region: str) -> tuple[str, str] | None:
    """시·도체육회 종목단체 현황 행 텍스트에서 (정규화 단체명, 종목명)을 추출합니다."""
    txt = re.sub(r"\s+", "", raw_text or "")
    txt = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", txt)
    txt = re.sub(r"^[.·•\-]+", "", txt)
    if not txt or len(txt) < 2 or len(txt) > 30:
        return None
    if any(
        skip in txt
        for skip in (
            "체육회",
            "장애인",
            "홈페이지",
            "바로가기",
            "전화",
            "주소",
            "회장",
            "사무국",
            "연락처",
            "비고",
            "순번",
            "번호",
            "종목명",
            "단체명",
            "회원종목단체",
            "대표",
            "원장",
            "은행장",
            "㈜",
            "이사",
            "전무",
            "지도자",
            "교육청",
            "공단",
            "개인정보",
            "공공데이터",
            "부패",
            "문화전당",
            "특별시",
            "광역시",
            "특별자치",
            "경기도",
        )
    ):
        return None
    if re.fullmatch(r"[\d\-./]+", txt):
        return None

    for pat, _ in REGION_PATTERNS:
        if txt.startswith(pat) and len(txt) > len(pat) + 1:
            txt = txt[len(pat):]
            break

    suffix = "협회"
    sport = txt
    for sfx in ("경기연맹", "총협회", "연맹", "협회", "회"):
        if txt.endswith(sfx) and len(txt) > len(sfx):
            sport = txt[: -len(sfx)]
            suffix = "연맹" if sfx == "경기연맹" else ("협회" if sfx == "총협회" else sfx)
            break

    if not sport or len(sport) < 2 or len(sport) > 14 or not re.search(r"[가-힣]", sport):
        return None
    return f"{region}{sport}{suffix}", sport


def extract_member_links_from_council_page(
    html: str,
    page_url: str,
    council_org: str,
) -> list[dict[str, str]]:
    """시·도체육회 회원종목단체 현황 페이지에서 각 종목단체 공식 사이트 URL을 추출합니다."""
    region = _region_from_council_org(council_org)
    if not region:
        return []
    source_host = urlsplit(page_url).netloc.lower().split(":", 1)[0].removeprefix("www.")
    soup = BeautifulSoup(html, "html.parser")

    found: list[dict[str, str]] = []
    seen_orgs: set[str] = set()
    seen_hosts: set[str] = set()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        full_url = urljoin(page_url, href)
        if is_excluded_external_url(full_url, source_host):
            continue
        host = urlsplit(full_url).netloc.lower().split(":", 1)[0].removeprefix("www.")

        cand_texts: list[str] = []
        atxt = a.get_text(" ", strip=True)
        if atxt:
            cand_texts.append(atxt)
        row = a.find_parent("tr") or a.find_parent("li")
        if row:
            for cell in row.find_all(["td", "th", "strong", "span", "p", "h3", "h4"]):
                ct = cell.get_text(" ", strip=True)
                if ct and ct not in cand_texts:
                    cand_texts.append(ct)

        matched: tuple[str, str] | None = None
        for ct in cand_texts:
            matched = _normalize_sport_name_from_council_row(ct, region)
            if matched:
                break
        if not matched:
            continue

        org_name, sport = matched
        if org_name in seen_orgs or host in seen_hosts:
            continue
        seen_orgs.add(org_name)
        seen_hosts.add(host)
        found.append(
            {
                "org_name": org_name,
                "region": region,
                "sport": sport,
                "homepage": _clean_homepage_url(full_url),
                "discovered_from": council_org,
            }
        )
    return found


def scan_council_directories(
    report_path: Path = DISCOVERY_REPORT_PATH,
    regional_sources_path: Path = REGIONAL_SOURCES_PATH,
    workers: int = 8,
) -> list[dict[str, str]]:
    """시·도체육회 회원종목단체 현황 페이지들에서 전 종목 시·도 단체 공식 사이트를 일괄 발굴합니다."""
    council_hubs: list[dict[str, Any]] = []
    if report_path.exists():
        try:
            prev = json.loads(report_path.read_text(encoding="utf-8"))
            council_hubs = prev.get("council_hubs") or []
        except Exception:
            council_hubs = []
    if not council_hubs:
        council_hubs = scan_councils(regional_sources_path, workers=workers)

    dir_targets: list[tuple[str, str]] = list(EXTRA_COUNCIL_DIRECTORY_URLS)
    seen_target_urls: set[str] = {u for _, u in dir_targets}
    skip_label_re = re.compile(r"(선거|소식|공고|자료실|경영공시|회장/사무국장)", re.I)
    for item in council_hubs:
        c_org = item.get("org_name", "")
        for h in item.get("hubs") or []:
            lbl = h.get("label", "")
            u = h.get("url", "")
            if u and u not in seen_target_urls and not skip_label_re.search(lbl):
                seen_target_urls.add(u)
                dir_targets.append((c_org, u))

    html_headers = {
        **DEFAULT_HEADERS,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    page_param_re = re.compile(r"[?&](?:page|pageIndex|pageNo|cpage|p)=(\d+)", re.I)

    def _fetch_one(c_org: str, dir_url: str) -> list[dict[str, str]]:
        fast_to = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
        out_rows: list[dict[str, str]] = []
        seen_local_orgs: set[str] = set()
        try:
            with httpx.Client(headers=html_headers, follow_redirects=True, timeout=fast_to, verify=False) as client:
                r = client.get(dir_url)
                if r.status_code >= 400:
                    return []
                final_u, html = _follow_html_redirects(r, client, max_hops=1)
                for rec in extract_member_links_from_council_page(html, final_u, c_org):
                    if rec["org_name"] not in seen_local_orgs:
                        seen_local_orgs.add(rec["org_name"])
                        out_rows.append(rec)
                soup = BeautifulSoup(html, "html.parser")
                base_host = urlsplit(final_u).netloc
                next_pages: list[str] = []
                seen_p: set[str] = {final_u}
                for a in soup.find_all("a", href=True):
                    full_p = urljoin(final_u, a["href"].strip())
                    if full_p in seen_p or not _same_site_host(base_host, urlsplit(full_p).netloc):
                        continue
                    m_p = page_param_re.search(full_p)
                    if m_p and 2 <= int(m_p.group(1)) <= 6:
                        seen_p.add(full_p)
                        next_pages.append(full_p)
                for p_url in next_pages[:5]:
                    try:
                        rp = client.get(p_url, headers={"Referer": final_u})
                        if rp.status_code >= 400:
                            continue
                        pf_u, p_html = _follow_html_redirects(rp, client, max_hops=1)
                        for rec in extract_member_links_from_council_page(p_html, pf_u, c_org):
                            if rec["org_name"] not in seen_local_orgs:
                                seen_local_orgs.add(rec["org_name"])
                                out_rows.append(rec)
                    except Exception:
                        continue
        except Exception:
            return out_rows
        return out_rows

    all_found: list[dict[str, str]] = []
    seen_orgs: set[str] = set()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(_fetch_one, c_org, u) for c_org, u in dir_targets]
        for fut in concurrent.futures.as_completed(futs):
            for rec in fut.result():
                if rec["org_name"] not in seen_orgs:
                    seen_orgs.add(rec["org_name"])
                    all_found.append(rec)

    all_found.sort(key=lambda x: (REGION_ORDER.get(x["region"], 99), x["sport"], x["org_name"]))
    return all_found


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="시·도 종목단체 공식 사이트 자동 발굴 및 점검 CLI")
    parser.add_argument("--scan-federations", action="store_true", help="중앙 종목단체 사이트에서 시·도 종목단체 URL 자동 발굴")
    parser.add_argument(
        "--scan-council-directories",
        action="store_true",
        help="시·도체육회 회원종목단체 현황 페이지에서 전 종목 시·도 단체 URL 자동 발굴",
    )
    parser.add_argument("--probe", action="store_true", help="발굴/기존 시·도 종목단체 사이트 규정 후보 병렬 점검")
    parser.add_argument("--save", action="store_true", help="후보 1건 이상 확인된 단체를 db/regional_member_sources.json에 저장")
    parser.add_argument("--scan-councils", action="store_true", help="17개 시·도체육회 회원종목단체 경영공시 허브 URL 탐색")
    parser.add_argument("--only-new", action="store_true", help="--probe 시 이미 확정된 기존 등록 단체는 건너뛰고 신규 후보만 점검")
    parser.add_argument("--sources", type=Path, default=REGIONAL_MEMBER_SOURCES_PATH, help="시·도 종목단체 소스 JSON 경로")
    parser.add_argument("--workers", type=int, default=12, help="병렬 워커 수 (기본 12)")
    parser.add_argument("-v", "--verbose", action="store_true", help="상세 로그 출력")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO if args.verbose else logging.WARNING,
        format="%(levelname)s: %(message)s",
    )

    if not any((args.scan_federations, args.scan_council_directories, args.probe, args.scan_councils)):
        parser.print_help()
        return 0

    report: dict[str, Any] = {}
    if DISCOVERY_REPORT_PATH.exists():
        try:
            report = json.loads(DISCOVERY_REPORT_PATH.read_text(encoding="utf-8"))
        except Exception:
            report = {}

    targets: list[dict[str, Any]] = []
    seen_target_orgs: set[str] = set()
    existing_confirmed_orgs: set[str] = set()

    if args.sources.exists():
        cur_cfg = json.loads(args.sources.read_text(encoding="utf-8"))
        for s in cur_cfg.get("sources", []):
            seen_target_orgs.add(s["org_name"])
            if s.get("enabled", True) and not s.get("discover_from_homepage", False):
                existing_confirmed_orgs.add(s["org_name"])
            if not args.only_new:
                targets.append(dict(s))

    if args.scan_federations:
        discovered = scan_federations(SOURCES_PATH, workers=args.workers)
        report["discovered_from_federations"] = discovered
        new_from_scan = 0
        for d in discovered:
            if d["org_name"] not in seen_target_orgs:
                seen_target_orgs.add(d["org_name"])
                targets.append({**d, "url": d["homepage"], "discover_from_homepage": True})
                new_from_scan += 1
        print(f"=== 중앙 종목단체 스캔 결과: 총 {len(discovered)}곳 발굴 (신규 후보 {new_from_scan}곳) ===", flush=True)
        by_sport: dict[str, int] = {}
        for d in discovered:
            by_sport[d["sport"]] = by_sport.get(d["sport"], 0) + 1
        for sp, cnt in sorted(by_sport.items(), key=lambda kv: (-kv[1], kv[0])):
            print(f"  - {sp}: {cnt}곳", flush=True)

    if args.scan_council_directories:
        council_found = scan_council_directories(
            report_path=DISCOVERY_REPORT_PATH,
            regional_sources_path=REGIONAL_SOURCES_PATH,
            workers=min(args.workers, 8),
        )
        report["discovered_from_council_directories"] = council_found
        new_from_council = 0
        for d in council_found:
            if d["org_name"] not in seen_target_orgs:
                seen_target_orgs.add(d["org_name"])
                targets.append({**d, "url": d["homepage"], "discover_from_homepage": True})
                new_from_council += 1
        print(
            f"\n=== 시·도체육회 종목단체 현황 스캔 결과: 총 {len(council_found)}곳 발굴 (신규 후보 {new_from_council}곳) ===",
            flush=True,
        )
        by_region: dict[str, int] = {}
        for d in council_found:
            by_region[d["region"]] = by_region.get(d["region"], 0) + 1
        for reg, cnt in sorted(by_region.items(), key=lambda kv: REGION_ORDER.get(kv[0], 99)):
            print(f"  - {reg}: {cnt}곳", flush=True)

    if args.probe:
        probe_list = [t for t in targets if not (args.only_new and t["org_name"] in existing_confirmed_orgs)]
        probed = probe_members(probe_list, workers=args.workers, stream=True)
        report["probed"] = probed
        ok_list = [p for p in probed if p["ok"]]
        fail_list = [p for p in probed if not p["ok"]]
        print(f"\n=== 시·도 종목단체 규정 프로브 요약: 성공 {len(ok_list)}/{len(probed)}곳 ===", flush=True)
        for p in ok_list:
            print(f"[OK  ] ({p['sport']:<6s}) {p['org_name']:<18s} | 후보 {p['candidates']:3d}건 | {p['adapter']} | {p['url']}")
        if fail_list:
            print(f"\n미검출/후보 0건 ({len(fail_list)}곳, 상위 20곳 표시):")
            for p in fail_list[:20]:
                print(f"[ZERO] ({p['sport']:<6s}) {p['org_name']:<18s} | {p['homepage']} | {p['error']}")

        if args.save:
            added, updated = merge_discovered_into_sources(args.sources, probed)
            print(f"\ndb/regional_member_sources.json 반영 완료: 신규 {added}곳 추가, 기존 {updated}곳 URL 확정")

    if args.scan_councils:
        hubs = scan_councils(REGIONAL_SOURCES_PATH, workers=min(args.workers, 8))
        report["council_hubs"] = hubs
        print(f"\n=== 17개 시·도체육회 회원종목단체 허브 탐색 ===")
        for h in hubs:
            if h["hubs"]:
                links_str = " | ".join(f"{x['label']}({x['url']})" for x in h["hubs"][:3])
                print(f"[HUB ] {h['org_name']:<14s} -> {links_str}")
            else:
                print(f"[NONE] {h['org_name']:<14s} -> {h['error'] or '허브 메뉴 미검출'}")

    if report:
        DISCOVERY_REPORT_PATH.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"\n상세 발굴 리포트 저장: {DISCOVERY_REPORT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
