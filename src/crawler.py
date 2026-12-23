"""국내 체육 종목단체 규정집 자동 수집기.

- 대상 사이트 HTML 구조 기반 어댑터(대한체육회, 대한검도회)
- Playwright 폴백 헬퍼 내장(JS 기반 게시판/다운로드 대응)
- 파일명 정규화: 단체명_규정명_시행일(YYYYMMDD).확장자
- SHA-256 해시 기반 변경 감지(db/crawler_state.json)
"""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import hashlib
import io
import json
import logging
import os
import re
import ssl
import threading
import unicodedata
import zipfile
from dataclasses import dataclass, replace
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

MAX_FILE_SIZE_BYTES = 35 * 1024 * 1024  # 35MB 초과 비규정 대용량 파일(계간지 등) 스킵
DEFAULT_MAX_FILES = 200
DEFAULT_MAX_PAGES = 12

import httpx
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
RAW_DOCS_DIR = BASE_DIR / "raw_docs"
SOURCES_PATH = BASE_DIR / "db" / "sources.json"
REGIONAL_SOURCES_PATH = BASE_DIR / "db" / "regional_sources.json"
REGIONAL_MEMBER_SOURCES_PATH = BASE_DIR / "db" / "regional_member_sources.json"
STATE_PATH = BASE_DIR / "db" / "crawler_state.json"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.8",
}


@dataclass
class RegulationCandidate:
    org_name: str
    title: str
    download_url: str
    referer: str
    date_str: str | None = None  # YYYYMMDD
    preferred_ext: str | None = None
    post_data: dict[str, Any] | None = None
    extra_headers: dict[str, str] | None = None
    inline_html: str | None = None


@dataclass
class CrawlResult:
    org_name: str
    title: str
    filename: str
    filepath: Path
    size_bytes: int
    sha256: str
    status: str  # "downloaded" | "updated" | "skipped" | "failed"
    error: str | None = None
    state_key: str = ""


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_date_yyyymmdd(text: str | None) -> str | None:
    """문자열에서 YYYYMMDD 형식의 날짜를 추출합니다."""
    if not text:
        return None
    # 2026년도 11월 2일 / 2026년 8월 3일
    m = re.search(r"(20\d{2})\s*년(?:도)?\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일", text)
    if m:
        return f"{int(m.group(1)):04d}{int(m.group(2)):02d}{int(m.group(3)):02d}"
    # 2026-09-30 / 2026.09.30 / 2026/09/30 / 2026. 4. 2.
    m = re.search(r"(20\d{2})[.\-/\s]+(\d{1,2})[.\-/\s]+(\d{1,2})", text)
    if m and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
        return f"{int(m.group(1)):04d}{int(m.group(2)):02d}{int(m.group(3)):02d}"
    # 20260930
    m = re.search(r"(20\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])", text)
    if m:
        return f"{m.group(1)}{m.group(2)}{m.group(3)}"
    # 2자리 연도: 23.-4.-27. / 24.11.19. / 26.04.22
    m = re.search(r"(?<!\d)([12]\d)[.\-\s]+(\d{1,2})[.\-\s]+(\d{1,2})(?!\d)", text)
    if m and 1 <= int(m.group(2)) <= 12 and 1 <= int(m.group(3)) <= 31:
        return f"20{int(m.group(1)):02d}{int(m.group(2)):02d}{int(m.group(3)):02d}"
    # 6자리 YYMMDD: 260422, 251211
    m = re.search(r"(?<!\d)(2[0-9])(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])(?!\d)", text)
    if m:
        return f"20{m.group(1)}{m.group(2)}{m.group(3)}"
    return None


def decode_content_disposition_filename(header_val: str) -> str:
    """Content-Disposition 헤더에서 UTF-8/EUC-KR 파일명을 안전하게 디코딩합니다."""
    if not header_val:
        return ""
    # RFC 5987 filename*=UTF-8''...
    m_star = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''([^;]+)", header_val)
    if m_star:
        return unquote(m_star.group(1).strip().strip('"'))

    m = re.search(r'filename\s*=\s*"([^"]+)"|filename\s*=\s*([^;]+)', header_val)
    if not m:
        return ""
    raw = (m.group(1) or m.group(2) or "").strip()
    if "%" in raw:
        raw = unquote(raw)
    # httpx decodes headers as latin-1; recover euc-kr / utf-8 if mojibake
    try:
        raw_bytes = raw.encode("latin-1")
        for enc in ("utf-8", "cp949", "euc-kr"):
            try:
                return raw_bytes.decode(enc)
            except UnicodeDecodeError:
                continue
    except UnicodeEncodeError:
        pass
    return raw


def detect_extension_from_bytes(data: bytes, fallback_name: str = "") -> str:
    """매직 바이트 및 파일명에서 확장자(.hwp, .hwpx, .pdf)를 판별합니다."""
    if data.startswith(b"%PDF"):
        return ".pdf"
    if data.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        return ".hwp"
    if data.startswith(b"PK\x03\x04"):
        # ZIP 기반 HWPX 확인
        if b"Contents/header.xml" in data or b"application/hwp+zip" in data:
            return ".hwpx"
        if fallback_name.lower().endswith(".hwpx"):
            return ".hwpx"
    lower = fallback_name.lower()
    for ext in (".hwpx", ".hwp", ".pdf"):
        if lower.endswith(ext):
            return ext
    return ".bin"


def sanitize_token(text: str) -> str:
    """파일명 컴포넌트용 문자열 정규화."""
    cleaned = re.sub(r"\s*작성일\s*\d{4}.*$", "", text)
    cleaned = re.sub(r"\s*조회수?\s*[\d,]+\s*$", "", cleaned)
    cleaned = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", cleaned)
    cleaned = re.sub(r"^(?:\d+[.\s]+|공지\s*|첨부파일[\s_\-]*)", "", cleaned)
    cleaned = re.sub(r"[\\/:*?\"<>|·\s\-]+", "", cleaned)
    cleaned = re.sub(
        r"(?:자세히보기|바로보기|미리보기|원문보기|다운로드|파일다운|전문|일부개정|개정)+$",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"(?<=(?:규정|규약|정관|규칙|세칙|지침|내규|강령|요강|요령))확인$",
        "",
        cleaned,
    )
    return cleaned.strip("_")[:40] or "미상규정"


def normalize_filename(org_name: str, doc_title: str, effective_date: str, ext: str) -> str:
    """파일명 규칙: 단체명_규정명_시행일(YYYYMMDD).확장자"""
    org_clean = sanitize_token(org_name)
    doc_clean = sanitize_token(doc_title)
    # 규정명 앞 중복 단체명 제거 (예: 대한체육회 정관 -> 정관)
    if doc_clean.startswith(org_clean) and len(doc_clean) > len(org_clean):
        doc_clean = doc_clean[len(org_clean):]
    date_clean = effective_date if re.fullmatch(r"\d{8}", effective_date or "") else "00000000"
    ext_clean = ext if ext.startswith(".") else f".{ext}"
    return f"{org_clean}_{doc_clean}_{date_clean}{ext_clean.lower()}"


def fetch_html_with_playwright(url: str, timeout_ms: int = 30000) -> str:
    """JS 렌더링이 필요한 게시판용 Playwright 폴백 HTML 로더."""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            page.goto(url, wait_until="networkidle", timeout=timeout_ms)
            return page.content()
        finally:
            browser.close()


def _cand_key(item: RegulationCandidate) -> str:
    if item.post_data:
        return f"{item.download_url}#" + json.dumps(item.post_data, sort_keys=True, ensure_ascii=False)
    return item.download_url


def _resolve_max_files(source: dict[str, Any], default: int = DEFAULT_MAX_FILES) -> int:
    val = source.get("max_files")
    if val is None or int(val) <= 0:
        return default
    return int(val)


def _set_query_param(url: str, key: str, value: str) -> str:
    parts = urlsplit(url)
    params = dict(parse_qsl(parts.query, keep_blank_values=True))
    params[key] = value
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(params), ""))


PAGINATION_PARAM_RE = re.compile(
    r"^(?:page|pageindex|pageno|cpage|nowpage|curpage|pageid|pg|p|now_page|board_page|currentpage|page_no|startpage|offset|start)$",
    re.I,
)
SEARCH_INPUT_RE = re.compile(
    r"^(?:searchvalue|searcnt2?|keyword|q|stx|sh_value|searchkeyword|searchword|sword|skey|search_text|find_word|searchstr)$",
    re.I,
)
POST_PAGE_FIELD_RE = re.compile(r"^(?:pagenum|page|currpage|pageindex|pageno|cpage|nowpage)$", re.I)
DEFAULT_SEARCH_KEYWORDS = ("규정", "정관", "지침", "규칙", "세칙")


def _extract_search_forms(first_url: str, first_html: str) -> list[tuple[str, str, str, dict[str, str], str | None]]:
    """HTML 내 게시판 검색 <form>에서 (action_url, method, search_field, base_data, page_field) 추출."""
    soup = BeautifulSoup(first_html, "html.parser")
    found: list[tuple[str, str, str, dict[str, str], str | None]] = []
    seen_fields: set[tuple[str, str]] = set()
    for form in soup.find_all("form"):
        search_field = None
        page_field = None
        base_data: dict[str, str] = {}
        for inp in form.find_all("input"):
            nm = (inp.get("name") or "").strip()
            if not nm:
                continue
            itype = (inp.get("type") or "text").lower()
            if SEARCH_INPUT_RE.match(nm) and itype in ("text", "search", ""):
                search_field = nm
            if POST_PAGE_FIELD_RE.match(nm):
                page_field = nm
            if itype in ("hidden", "text", "search", ""):
                base_data[nm] = inp.get("value") or ""
        for sel in form.find_all("select"):
            nm = (sel.get("name") or "").strip()
            if not nm:
                continue
            opt = sel.find("option", selected=True) or sel.find("option")
            base_data[nm] = (opt.get("value") if opt else "") or ""
        if not search_field:
            continue
        action = urljoin(first_url, (form.get("action") or "").strip() or first_url)
        method = (form.get("method") or "get").lower()
        key = (action, search_field)
        if key in seen_fields:
            continue
        seen_fields.add(key)
        found.append((action, method, search_field, base_data, page_field))
    return found


def _submit_form(
    client: httpx.Client,
    action: str,
    method: str,
    data: dict[str, str],
    referer: str,
    is_euc_kr: bool,
) -> httpx.Response:
    if method == "post":
        if is_euc_kr:
            encoded = urlencode(data, encoding="cp949", errors="ignore")
            return client.post(
                action,
                content=encoded.encode("ascii", errors="ignore"),
                headers={"Referer": referer, "Content-Type": "application/x-www-form-urlencoded"},
                timeout=20.0,
            )
        return client.post(action, data=data, headers={"Referer": referer}, timeout=20.0)
    if is_euc_kr:
        encoded = urlencode(data, encoding="cp949", errors="ignore")
        sep = "&" if "?" in action else "?"
        return client.get(f"{action}{sep}{encoded}", headers={"Referer": referer}, timeout=20.0)
    return client.get(action, params=data, headers={"Referer": referer}, timeout=20.0)


def _record_partial_list_error(source: dict[str, Any] | None, reason: str) -> None:
    """페이지네이션·상세 조회 부분 실패(HTTP 5xx/네트워크 예외)를 source에 기록해 폴백 보존을 활성화합니다."""
    if source is None:
        return
    prev = str(source.get("_partial_list_error") or "").strip()
    if not prev:
        source["_partial_list_error"] = reason
    elif reason not in prev and len(prev) < 240:
        source["_partial_list_error"] = f"{prev}; {reason}"


def _fetch_paginated_pages(
    url: str,
    client: httpx.Client,
    max_pages: int = DEFAULT_MAX_PAGES,
    search_keywords: tuple[str, ...] | list[str] | None = DEFAULT_SEARCH_KEYWORDS,
    source: dict[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """1페이지 HTML, 페이지네이션(GET/POST), 게시판 키워드 검색('규정','정관','지침','규칙','세칙') 결과를 수집합니다."""
    resp = client.get(url)
    resp.raise_for_status()
    first_url = str(resp.url)
    first_html = _decode_html(resp)
    pages: list[tuple[str, str]] = [(first_url, first_html)]
    if max_pages <= 1 and not search_keywords:
        return pages

    base_parts = urlsplit(first_url)
    seen_urls: set[str] = {first_url}
    seen_hashes: set[str] = {sha256_bytes(first_html.encode("utf-8", errors="ignore"))}
    page_queue: list[tuple[int, str]] = []
    queued_urls: set[str] = {first_url}

    def _discover_links(html: str, cur_url: str) -> None:
        soup = BeautifulSoup(html, "html.parser")
        # 1) 일반 <a href> 페이지네이션 파라미터 탐색
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
                continue
            full = urljoin(cur_url, href)
            p = urlsplit(full)
            if p.netloc != base_parts.netloc or p.path.rstrip("/") != base_parts.path.rstrip("/"):
                continue
            if any(k in full.lower() for k in ("wr_id=", "bmode=view", "mode=view", "vid=", "idx=", "view.", "detail")):
                continue
            qdict = dict(parse_qsl(p.query, keep_blank_values=True))
            pnum = None
            is_offset = False
            for k, v in qdict.items():
                if PAGINATION_PARAM_RE.match(k) and v.isdigit():
                    pnum = int(v)
                    is_offset = k.lower() in ("offset", "start")
                    break
            valid_page = (1 <= pnum <= max_pages * 100) if (is_offset and pnum is not None) else (pnum is not None and 2 <= pnum <= max_pages)
            if valid_page and full not in queued_urls:
                queued_urls.add(full)
                page_queue.append((pnum, full))

        # 2) JS 페이지네이션(fn_egov_link_page / goPage / fnPage 등) 폴백
        if not page_queue:
            js_nums: set[int] = set()
            for m in re.finditer(
                r"(?:fn_egov_link_page|fn_link_page|goPage|fnPage|pageMove|fnSearch|movePage)\s*\(\s*['\"]?(\d+)['\"]?\s*\)",
                html,
                re.I,
            ):
                n = int(m.group(1))
                if 2 <= n <= max_pages:
                    js_nums.add(n)
            if js_nums:
                param_name = "pageIndex" if "pageIndex" in html else ("pageNo" if "pageNo" in html else "page")
                for n in sorted(js_nums):
                    cand_u = _set_query_param(cur_url, param_name, str(n))
                    if cand_u not in queued_urls:
                        queued_urls.add(cand_u)
                        page_queue.append((n, cand_u))

    _discover_links(first_html, first_url)
    idx = 0
    while len(pages) < max_pages and idx < len(page_queue):
        page_queue.sort(key=lambda x: x[0])
        _, next_url = page_queue[idx]
        idx += 1
        if next_url in seen_urls:
            continue
        seen_urls.add(next_url)
        try:
            r = client.get(next_url, headers={"Referer": first_url}, timeout=20.0)
            if r.status_code >= 500:
                _record_partial_list_error(source, f"HTTP {r.status_code} on {next_url}")
                logger.warning("페이지네이션 서버 오류 (%s): HTTP %d", next_url, r.status_code)
                continue
            if r.status_code >= 400:
                continue
            h = _decode_html(r)
            hh = sha256_bytes(h.encode("utf-8", errors="ignore"))
            if hh in seen_hashes:
                continue
            seen_hashes.add(hh)
            final_u = str(r.url)
            pages.append((final_u, h))
            _discover_links(h, final_u)
        except Exception as exc:
            _record_partial_list_error(source, f"{type(exc).__name__} on {next_url}")
            logger.warning("페이지네이션 조회 예외 (%s): %s", next_url, exc)
            continue

    # 3) POST 페이지네이션 + 게시판 키워드 검색('규정', '정관', '지침', '규칙', '세칙')
    head_low = first_html[:2500].lower()
    is_euc_kr = "euc-kr" in head_low or "ks_c_5601" in head_low or "cp949" in head_low
    forms = _extract_search_forms(first_url, first_html)

    if forms:
        # 3a) GET 페이지네이션이 1페이지만 잡혔고 POST 폼에 page 필드가 있으면 2~6페이지 순회
        if len(pages) == 1:
            for action, method, search_field, base_data, page_field in forms[:1]:
                if method == "post" and page_field:
                    for pno in range(2, min(max_pages, 6) + 1):
                        try:
                            pdata = {**base_data, page_field: str(pno)}
                            r = _submit_form(client, action, "post", pdata, first_url, is_euc_kr)
                            if r.status_code >= 500:
                                _record_partial_list_error(source, f"POST HTTP {r.status_code} on page {pno}")
                                break
                            if r.status_code >= 400:
                                break
                            h = _decode_html(r)
                            hh = sha256_bytes(h.encode("utf-8", errors="ignore"))
                            if hh in seen_hashes:
                                break
                            seen_hashes.add(hh)
                            pages.append((str(r.url), h))
                        except Exception as exc:
                            _record_partial_list_error(source, f"POST {type(exc).__name__} on page {pno}")
                            break

        # 3b) 키워드 검색 폼 자동 제출 (자료실/공지 혼재 게시판에서도 규정/정관/지침/규칙 누락 방지)
        #     검색창이 홈페이지 통합검색이면 공지·교육자료까지 걸리므로 출처 설정 skip_site_search로 끈다
        if search_keywords and not (source or {}).get("skip_site_search"):
            for action, method, search_field, base_data, page_field in forms[:2]:
                for kw in search_keywords:
                    try:
                        qdata = {**base_data, search_field: kw}
                        if page_field:
                            qdata[page_field] = "1"
                        r = _submit_form(client, action, method, qdata, first_url, is_euc_kr)
                        if r.status_code >= 500:
                            _record_partial_list_error(source, f"search '{kw}' HTTP {r.status_code}")
                            continue
                        if r.status_code >= 400:
                            continue
                        h = _decode_html(r)
                        hh = sha256_bytes(h.encode("utf-8", errors="ignore"))
                        if hh in seen_hashes:
                            continue
                        seen_hashes.add(hh)
                        pages.append((str(r.url), h))
                    except Exception as exc:
                        _record_partial_list_error(source, f"search '{kw}' {type(exc).__name__}")
                        continue

    return pages


def _select_prioritized(
    items: list[RegulationCandidate],
    priority_keywords: list[str],
    max_files: int,
) -> list[RegulationCandidate]:
    items = _merge_duplicate_candidates(items)  # 검색 화면에서 되풀이된 같은 첨부가 수집 한도를 채우지 않게 한다
    selected: list[RegulationCandidate] = []
    used_keys: set[str] = set()

    for kw in priority_keywords:
        for item in items:
            k = _cand_key(item)
            if k in used_keys:
                continue
            if kw.replace(" ", "") in item.title.replace(" ", ""):
                selected.append(item)
                used_keys.add(k)
                break
        if len(selected) >= max_files:
            return selected[:max_files]

    # 부족하면 최신 날짜순으로 보충
    remaining = [i for i in items if _cand_key(i) not in used_keys]
    remaining.sort(key=lambda x: x.date_str or "00000000", reverse=True)
    for item in remaining:
        if len(selected) >= max_files:
            break
        selected.append(item)
    return selected[:max_files]


def crawl_sports_or_kr(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한체육회 정관 및 규정 게시판 어댑터 (전체 페이지네이션 지원)."""
    url = source["url"]
    org_name = source["org_name"]
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))

    candidates: list[RegulationCandidate] = []
    seen_urls: set[str] = set()
    for page in range(1, max_pages + 1):
        page_url = url if page == 1 else _set_query_param(url, "pageIndex", str(page))
        resp = client.get(page_url)
        if resp.status_code >= 500:
            source["_partial_list_error"] = f"HTTP {resp.status_code} on page {page}"
            logger.warning("목록 페이지 %d 서버 오류 (%s): HTTP %d", page, org_name, resp.status_code)
            break
        if resp.status_code >= 400:
            break
        soup = BeautifulSoup(resp.text, "html.parser")
        added = 0
        for tr in soup.select("table tbody tr"):
            tds = tr.find_all("td")
            if not tds:
                continue
            link = tr.find("a", href=re.compile(r"fileDown\.do"))
            if not link:
                continue
            title_td = BeautifulSoup(str(tds[0]), "html.parser")
            for ul in title_td.find_all("ul"):
                ul.decompose()
            title = title_td.get_text(" ", strip=True)
            if not title:
                continue
            download_url = urljoin(page_url, link["href"])
            if download_url in seen_urls:
                continue
            seen_urls.add(download_url)
            added += 1
            candidates.append(
                RegulationCandidate(
                    org_name=org_name,
                    title=title,
                    download_url=download_url,
                    referer=page_url,
                    date_str=extract_date_yyyymmdd(title),
                )
            )
        if added == 0 or len(candidates) >= max_files:
            break

    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관"]),
        max_files,
    )


def crawl_kumdo_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한검도회 규정 페이지 어댑터.

    각 규정마다 한글(no=0)과 PDF(no=1)를 모두 제공하므로,
    스포츠공정위원회 규정은 HWP(kordoc 변환 검증용), 나머지 규정은 PDF(pdfplumber 파싱 검증용)를
    우선 선택하여 다양한 포맷을 모두 수집·검증합니다.
    """
    url = source["url"]
    org_name = source["org_name"]
    resp = client.get(url)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    candidates: list[RegulationCandidate] = []
    seen_rows: set[int] = set()
    for a in soup.find_all("a", href=re.compile(r"download\.php")):
        tr = a.find_parent("tr")
        if not tr or id(tr) in seen_rows:
            continue
        seen_rows.add(id(tr))
        tds = tr.find_all(["td", "th"])
        texts = [td.get_text(" ", strip=True) for td in tds]
        row_date = None
        for t in texts:
            d = extract_date_yyyymmdd(t)
            if d:
                row_date = d
                break

        # 규정명 추출: 날짜/파일 링크 칸 제외, 마지막 텍스트 셀 선택
        title = ""
        for t in texts:
            if not t or extract_date_yyyymmdd(t) or "File" in t or t in ("정관", "대한검도회 규정", "분과위원회 규정", "내규 및 시행세칙"):
                continue
            title = t
            break
        if not title:
            # '정관 | 정관 | 2026-04-03' 케이스 처리
            non_meta = [t for t in texts if t and not extract_date_yyyymmdd(t) and "File" not in t]
            if non_meta:
                title = non_meta[-1]

        hwp_link = None
        pdf_link = None
        for link in tr.find_all("a", href=re.compile(r"download\.php")):
            ltxt = link.get_text(" ", strip=True).lower()
            href = urljoin(url, link["href"])
            if "한글" in ltxt or "no=0" in href:
                hwp_link = href
            elif "pdf" in ltxt or "no=1" in href:
                pdf_link = href

        if not title or not (hwp_link or pdf_link):
            continue

        # 스포츠공정위원회 규정은 HWP 우선, 나머지는 PDF 우선(없으면 가용 링크)
        if "스포츠공정" in title and hwp_link:
            chosen_url = hwp_link
            pref_ext = ".hwp"
        else:
            chosen_url = pdf_link or hwp_link
            pref_ext = ".pdf" if pdf_link else ".hwp"

        candidates.append(
            RegulationCandidate(
                org_name=org_name,
                title=title,
                download_url=chosen_url,
                referer=url,
                date_str=row_date,
                preferred_ext=pref_ext,
            )
        )

    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "심사 규정", "정관"]),
        _resolve_max_files(source),
    )


GENERIC_DL_PAT = re.compile(
    r"(download\.php|board_down\.php|bbsexe\.php|filedown|file_down|down\.do|download\.asp|download\.cm|file_download|kboard_file_download|/download/|/common/download|/api/attachments/|/files/att/|/files/\d+|/exec/down|\.hwp|\.hwpx|\.pdf|atchfile)",
    re.I,
)
SKIP_IMAGE_EXT_PAT = re.compile(r"\.(?:jpg|jpeg|png|gif|svg|webp|bmp)(?:\?|$|&)", re.I)
EXTERNAL_VIEWER_DOMAINS = ("microsoft.com", "hancom.com", "adobe.com")
JS_FILEDOWNLOAD_URL_PAT = re.compile(r"file_download\s*\(\s*['\"]([^'\"]+)['\"]", re.I)
DOC_TEXT_EXT_PAT = re.compile(r"\.(?:hwp|hwpx|pdf)(?:\s*\([^)]*\))?$", re.I)
POST_DETAIL_PAT = re.compile(
    r"(wr_id=|mode=view|nid=|vid=|view|detail|read|uid=|idx=|seq=|bmode=view|bmode=read|post_view|board_view|content_view|page_id=|board_no=|num=|article|com_board_idx=|task=view|content\.php\?no=|/rules/\d+|/boards/[^/]+/\d+|/about_\d+/\d+|/regulations/[0-9a-f-]{8,})",
    re.I,
)
ONCLICK_URL_PAT = re.compile(r"(?:location\.href|window\.open)\s*[\(=]\s*['\"]([^'\"]+)['\"]", re.I)
FILEDOWNLOAD_FN_PAT = re.compile(r"filedown(?:load)?\s*\(\s*['\"]?(\d+)['\"]?\s*\)", re.I)
GENERIC_SKIP_LABELS = {
    "다운로드", "다운받기", "자세히보기", "바로보기", "download", "보기", "열기", "규정",
    "korean", "english", "한글", "pdf", "hwp", "hwpx", "file", "파일", "첨부파일",
}


_LINKED_REG_TITLE_RE = re.compile(r"[가-힣].*(?:규정|규약|정관|규칙|세칙|지침|내규)\s*(?:\([\d.\s]+(?:제정|개정)?\))?$")


def _linked_regulations(dl_elems: list[tuple[Any, str]], chosen_href: str) -> list[tuple[str, str]]:
    """게시글 본문에 규정명으로 걸린 문서 링크('● 복무규정(20200212)')를 (제목, 주소)로 돌려줍니다.

    같은 규정을 HWP·PDF로 함께 올린 첨부 목록은 파일명이 그대로 보이므로 제외합니다.
    """
    found: list[tuple[str, str]] = []
    for el, href in dl_elems:
        text = re.sub(r"^\d+\)\s*", "", el.get_text(" ", strip=True).lstrip("●○■□◆◇▶▷•·-* ")).strip()
        is_document = urlsplit(href).path.lower().endswith((".pdf", ".hwp", ".hwpx"))
        if href != chosen_href and is_document and _LINKED_REG_TITLE_RE.search(text) and len(text) <= 60:
            found.append((text, href))
    return found


def _decode_html(resp: httpx.Response) -> str:
    """EUC-KR/CP949 인코딩 한국 사이트의 한글 깨짐을 방지하며 HTML 텍스트를 디코딩합니다."""
    txt = resp.text
    head = txt[:2000].lower()
    if "\ufffd" in txt or "euc-kr" in head or "ks_c_5601" in head or "cp949" in head:
        try:
            decoded = resp.content.decode("cp949", errors="replace")
            if decoded.count("\ufffd") < txt.count("\ufffd") or "euc-kr" in head or "ks_c_5601" in head:
                return decoded
        except Exception:
            pass
    return txt


def _extract_download_elements(soup: BeautifulSoup) -> list[tuple[Any, str]]:
    """<a> 태그의 href(또는 download 속성) 및 <button>/<a>의 onclick에서 다운로드 URL 후보를 추출합니다."""
    items: list[tuple[Any, str]] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:")):
            continue
        if href.lower().startswith("javascript:"):
            m_js = JS_FILEDOWNLOAD_URL_PAT.search(href)
            if m_js:
                js_url = m_js.group(1).strip()
                if (
                    GENERIC_DL_PAT.search(js_url)
                    and not SKIP_IMAGE_EXT_PAT.search(js_url)
                    and not any(dom in js_url.lower() for dom in EXTERNAL_VIEWER_DOMAINS)
                ):
                    items.append((a, js_url))
            continue
        if any(dom in href.lower() for dom in EXTERNAL_VIEWER_DOMAINS):
            continue
        has_dl_attr = a.has_attr("download") and not SKIP_IMAGE_EXT_PAT.search(str(a.get("download") or ""))
        has_doc_text = bool(DOC_TEXT_EXT_PAT.search(a.get_text(" ", strip=True)))
        if (GENERIC_DL_PAT.search(href) or has_dl_attr or has_doc_text) and not SKIP_IMAGE_EXT_PAT.search(href):
            items.append((a, href))
    for el in soup.find_all(["button", "a"], onclick=True):
        oc = el.get("onclick") or ""
        m = ONCLICK_URL_PAT.search(oc)
        if (
            m
            and GENERIC_DL_PAT.search(m.group(1))
            and not SKIP_IMAGE_EXT_PAT.search(m.group(1))
            and not any(dom in m.group(1).lower() for dom in EXTERNAL_VIEWER_DOMAINS)
        ):
            items.append((el, m.group(1).strip()))
    return items


def _infer_title_and_date(a_tag: Any, href: str) -> tuple[str, str | None]:
    """다운로드 태그, 상위 행(tr/li/div), URL 파일명에서 규정 제목과 날짜를 추론합니다."""
    atxt = a_tag.get_text(" ", strip=True)
    atxt = re.sub(r"\s*(?:save_alt|file_download|download)\s*$", "", atxt, flags=re.I).strip()
    atxt = re.sub(r"\.(?:pdf|hwpx|hwp)\s*$", "", atxt, flags=re.I).strip()
    decoded_href = unquote(href)
    date_str = extract_date_yyyymmdd(atxt) or extract_date_yyyymmdd(decoded_href)

    # 1) 태그 텍스트 자체가 의미 있는 규정 제목인 경우
    if atxt and atxt.lower() not in GENERIC_SKIP_LABELS and re.search(r"[가-힣]{2,}", atxt):
        clean = re.sub(r"\s*다운로드\s*$", "", atxt).strip()
        return clean, date_str

    # 2) 상위 tr / li / 컨테이너에서 행 텍스트 추출
    container = a_tag.find_parent("tr") or a_tag.find_parent("li")
    if container and container.name == "li" and not re.search(r"[가-힣]{2,}", container.get_text(" ", strip=True)):
        if container.parent and container.parent.name in ("ul", "ol", "div"):
            container = container.parent
    if not container:
        p = a_tag.parent
        for _ in range(3):
            if p and len(p.get_text(" ", strip=True)) > 8:
                container = p
                break
            p = p.parent if p else None

    if container:
        raw_parts = [s.strip() for s in container.stripped_strings if s.strip()]
        for part in raw_parts:
            if not date_str:
                date_str = extract_date_yyyymmdd(part)
        for part in raw_parts:
            low = part.lower()
            if low in GENERIC_SKIP_LABELS or re.fullmatch(r"\d+", part) or part in ("공지", "담당"):
                continue
            if "담당" in part and len(part) <= 20:
                continue
            if extract_date_yyyymmdd(part) and len(re.sub(r"[\d.\-/\s]", "", part)) < 2:
                continue
            if re.search(r"[가-힣]{2,}", part):
                return part, date_str

    # 3) URL 파일명에서 추출
    basename = Path(decoded_href.split("?", 1)[0]).stem
    if re.search(r"[가-힣]{2,}", basename):
        return basename, date_str
    m_file = re.search(r"(?:file|getName)=([^&]+)", decoded_href, re.I)
    if m_file:
        return Path(m_file.group(1)).stem, date_str
    return "", date_str


def _extract_direct_candidates_from_html(
    html: str,
    base_url: str,
    org_name: str,
    priority_keywords: list[str],
    max_files: int,
    title_filter_keywords: list[str] | None = None,
) -> list[RegulationCandidate]:
    soup = BeautifulSoup(html, "html.parser")
    candidates: list[RegulationCandidate] = []
    seen_urls: set[str] = set()
    for el, href in _extract_download_elements(soup):
        full_url = urljoin(base_url, href)
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        title, date_str = _infer_title_and_date(el, href)
        if not title:
            continue
        if title_filter_keywords:
            tns = title.replace(" ", "")
            if not any(kw.replace(" ", "") in tns for kw in title_filter_keywords):
                continue
        candidates.append(
            RegulationCandidate(
                org_name=org_name,
                title=title,
                download_url=full_url,
                referer=base_url,
                date_str=date_str,
            )
        )
    return _select_prioritized(candidates, priority_keywords, max_files)


def crawl_generic_direct(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """그누보드/전자정부/정적파일/아임웹/KBoard 등 직접 다운로드 링크형 규정 페이지 범용 어댑터 (페이지네이션 지원)."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)
    all_cands: list[RegulationCandidate] = []
    seen: set[str] = set()
    for page_url, html in pages:
        page_cands = _extract_direct_candidates_from_html(
            html,
            page_url,
            source["org_name"],
            source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표"]),
            max_files,
            title_filter_keywords=source.get("title_filter_keywords"),
        )
        for c in page_cands:
            k = _cand_key(c)
            if k not in seen:
                seen.add(k)
                all_cands.append(c)
    return _select_prioritized(
        all_cands,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표"]),
        max_files,
    )


def _extract_board_detail_candidates_from_html(
    html: str,
    base_url: str,
    source: dict[str, Any],
    client: httpx.Client,
) -> list[RegulationCandidate]:
    org_name = source["org_name"]
    max_files = _resolve_max_files(source)
    priority_keywords = source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"])

    # 1단계: 목록에서 직접 다운로드(href 또는 onclick)가 있으면 우선 수집
    direct_candidates = _extract_direct_candidates_from_html(
        html, base_url, org_name, priority_keywords, max_files,
        title_filter_keywords=source.get("title_filter_keywords"),
    )
    if direct_candidates:
        return direct_candidates

    # 2단계: 게시글 상세 링크 후보 수집
    soup = BeautifulSoup(html, "html.parser")
    post_candidates: list[tuple[int, str, str, str | None]] = []
    seen_posts: set[str] = set()

    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        if not POST_DETAIL_PAT.search(href):
            continue
        full_post_url = urljoin(base_url, href)
        if full_post_url == base_url or full_post_url in seen_posts:
            continue
        hlow = href.lower()
        is_explicit_view = any(
            k in hlow
            for k in (
                "wr_id=", "uid=", "idx=", "nid=", "vid=", "mode=view", "flag=read", "mod=document",
                "bmode=view", "com_board_idx=", "content.php?no=", "view", "detail",
            )
        )
        if not is_explicit_view and any(skip in hlow for skip in ("login", "member", "page=", "sca=", "sfl=", "write", "rss")):
            continue

        raw_title = a.get_text(" ", strip=True)
        title = re.sub(r"\s*작성일\s*\d{4}.*$", "", raw_title).strip()
        title = re.sub(r"\s*조회수?\s*[\d,]+\s*$", "", title).strip()
        if not title or len(title) < 2 or not re.search(r"[가-힣]{2,}", title):
            continue
        if title in ("목록", "이전", "다음", "처음", "마지막", "더보기", "전체", "정관·규정", "관련규정", "규정"):
            continue
        title_filter_kws = source.get("title_filter_keywords")
        if title_filter_kws:
            tns_check = title.replace(" ", "")
            if not any(kw.replace(" ", "") in tns_check for kw in title_filter_kws):
                continue
        seen_posts.add(full_post_url)

        row = a.find_parent("tr") or a.find_parent("li")
        row_text = row.get_text(" ", strip=True) if row else raw_title
        date_str = extract_date_yyyymmdd(raw_title) or extract_date_yyyymmdd(row_text)

        score = 0
        title_nospace = title.replace(" ", "")
        for idx, kw in enumerate(priority_keywords):
            if kw.replace(" ", "") in title_nospace:
                score = 100 - idx * 10
                break
        if score == 0 and any(k in title_nospace for k in ("규정", "정관", "규칙", "세칙", "지침", "공정")):
            score = 20
        post_candidates.append((score, title, full_post_url, date_str))

    post_candidates.sort(key=lambda x: (x[0], x[3] or "00000000"), reverse=True)

    candidates: list[RegulationCandidate] = []
    seen_dl: set[str] = set()
    for _, post_title, post_url, post_date in post_candidates[: max_files * 4]:
        if len(candidates) >= max_files:
            break
        try:
            pr = client.get(post_url, headers={"Referer": base_url}, timeout=15.0)
            if pr.status_code >= 500:
                _record_partial_list_error(source, f"detail HTTP {pr.status_code} on {post_url}")
                continue
            if pr.status_code >= 400:
                continue
            pr_html = _decode_html(pr)
            psoup = BeautifulSoup(pr_html, "html.parser")
            dl_elems = _extract_download_elements(psoup)
            if not dl_elems:
                continue
            chosen_href = dl_elems[0][1]
            for el, href in dl_elems:
                txt_href = (el.get_text(" ", strip=True) + " " + href).lower()
                if any(ext in txt_href for ext in (".hwpx", ".hwp", ".pdf")):
                    chosen_href = href
                    break
            dl_url = urljoin(str(pr.url), chosen_href)
            if dl_url in seen_dl:
                continue
            seen_dl.add(dl_url)
            candidates.append(
                RegulationCandidate(
                    org_name=org_name,
                    title=post_title,
                    download_url=dl_url,
                    referer=str(pr.url),
                    date_str=post_date or extract_date_yyyymmdd(pr_html[:2000]),
                )
            )
            for link_title, href in _linked_regulations(dl_elems, chosen_href):
                link_url = urljoin(str(pr.url), href)
                if link_url not in seen_dl:
                    seen_dl.add(link_url)
                    candidates.append(
                        RegulationCandidate(
                            org_name=org_name,
                            title=link_title,
                            download_url=link_url,
                            referer=str(pr.url),
                            date_str=extract_date_yyyymmdd(link_title),
                        )
                    )
        except Exception as exc:
            _record_partial_list_error(source, f"detail {type(exc).__name__} on {post_url}")
            logger.debug("상세 게시글 조회 실패 (%s): %s", post_url, exc)
            continue

    return candidates[:max_files]


def crawl_board_detail(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """2단계 게시판 어댑터: 다중 페이지 목록 -> 개별 게시글 상세 -> 첨부파일 링크 추출."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)
    all_cands: list[RegulationCandidate] = []
    seen: set[str] = set()
    for page_url, html in pages:
        if len(all_cands) >= max_files:
            break
        rem = max_files - len(all_cands)
        sub_src = {**source, "max_files": rem}
        page_cands = _extract_board_detail_candidates_from_html(html, page_url, sub_src, client)
        if sub_src.get("_partial_list_error"):
            _record_partial_list_error(source, str(sub_src["_partial_list_error"]))
        for c in page_cands:
            k = _cand_key(c)
            if k not in seen:
                seen.add(k)
                all_cands.append(c)
    return all_cands[:max_files]


def crawl_sports_portal_filedownload(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """sports.or.kr 계열 포털(대한요트협회, 대한조정협회 등)의 filedownload(id)/data-id 전용 어댑터."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)

    candidates: list[RegulationCandidate] = []
    seen: set[str] = set()
    for base_url, html in pages:
        m_base = re.search(r"""['"](/common/(?:download/\?[^'"]*id=|downFile\.do\?[^'"]*Id=))['"]""", html, re.I)
        dl_prefix = source.get("download_url_prefix") or (m_base.group(1) if m_base else "/common/download/?pos=rules&id=")
        soup = BeautifulSoup(html, "html.parser")
        for el in soup.find_all(["button", "a"]):
            rid = None
            oc = el.get("onclick") or ""
            m = FILEDOWNLOAD_FN_PAT.search(oc)
            if m:
                rid = m.group(1)
            elif el.get("data-id") and str(el.get("data-id")).isdigit():
                rid = str(el.get("data-id"))
            if not rid:
                continue
            dl_url = urljoin(base_url, f"{dl_prefix}{rid}")
            if dl_url in seen:
                continue
            seen.add(dl_url)
            title, date_str = _infer_title_and_date(el, dl_url)
            if not title:
                continue
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=dl_url,
                    referer=base_url,
                    date_str=date_str,
                )
            )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"]),
        max_files,
    )


def crawl_kva_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한배구협회 전용 어댑터: fnBtnBoardDetail(boardSq) -> usrBoardDetail.do -> boardFileDown.do."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    priority_keywords = source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"])
    posts: list[tuple[int, str, str, str | None]] = []
    seen_sq: set[str] = set()
    base_url = source["url"]
    for page in range(1, max_pages + 1):
        purl = source["url"] if page == 1 else _set_query_param(source["url"], "pageIndex", str(page))
        resp = client.get(purl)
        if resp.status_code >= 500:
            source["_partial_list_error"] = f"HTTP {resp.status_code} on page {page}"
            logger.warning("목록 페이지 %d 서버 오류 (%s): HTTP %d", page, source["org_name"], resp.status_code)
            break
        if resp.status_code >= 400:
            break
        html = _decode_html(resp)
        base_url = str(resp.url)
        soup = BeautifulSoup(html, "html.parser")
        added = 0
        for btn in soup.find_all(["button", "a"], onclick=True):
            oc = btn.get("onclick") or ""
            m = re.search(r"fnBtnBoardDetail\s*\(\s*['\"](\d+)['\"]\s*,\s*['\"]([^'\"]*)['\"]", oc)
            if not m or m.group(2) == "Y":
                continue
            board_sq = m.group(1)
            if board_sq in seen_sq:
                continue
            seen_sq.add(board_sq)
            tr = btn.find_parent("tr")
            title = ""
            date_str = None
            if tr:
                for td in tr.find_all("td"):
                    t = td.get_text(" ", strip=True)
                    if not t or t in ("다운받기", "다운로드") or re.fullmatch(r"\d+", t):
                        continue
                    d = extract_date_yyyymmdd(t)
                    if d and len(re.sub(r"[\d.\-/\s]", "", t)) < 2:
                        date_str = d
                        continue
                    if re.search(r"[가-힣]{2,}", t) and not title:
                        title = t
                        date_str = date_str or extract_date_yyyymmdd(t)
            if not title:
                continue
            score = 20
            tns = title.replace(" ", "")
            for idx, kw in enumerate(priority_keywords):
                if kw.replace(" ", "") in tns:
                    score = 100 - idx * 10
                    break
            detail_url = urljoin(base_url, f"/user/usr11Board/usrBoardDetail.do?p_idNm=artOfAss&boardSq={board_sq}")
            posts.append((score, title, detail_url, date_str))
            added += 1
        if added == 0 or len(posts) >= max_files:
            break

    posts.sort(key=lambda x: (x[0], x[3] or "00000000"), reverse=True)
    candidates: list[RegulationCandidate] = []
    for _, title, detail_url, date_str in posts[: max(max_files * 2, 100)]:
        if len(candidates) >= max_files:
            break
        try:
            dr = client.get(detail_url, headers={"Referer": base_url}, timeout=15.0)
        except Exception as exc:
            _record_partial_list_error(source, f"kva detail {type(exc).__name__} on {detail_url}")
            continue
        if dr.status_code >= 500:
            _record_partial_list_error(source, f"kva detail HTTP {dr.status_code} on {detail_url}")
            continue
        if dr.status_code >= 400:
            continue
        dsoup = BeautifulSoup(_decode_html(dr), "html.parser")
        dl_elems = _extract_download_elements(dsoup)
        if not dl_elems:
            continue
        dl_url = urljoin(str(dr.url), dl_elems[0][1])
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=dl_url,
                referer=str(dr.url),
                date_str=date_str,
            )
        )
    return candidates[:max_files]


def crawl_judo_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한유도회 전용 어댑터: ViewPagingLink(i1, i2) -> POST view.asp -> commonFileDown.asp."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    priority_keywords = source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"])
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)
    base_url = pages[0][0]

    posts: list[tuple[int, str, str, str, str | None]] = []
    seen_ids: set[tuple[str, str]] = set()
    for _, html in pages:
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", onclick=True):
            oc = a.get("onclick") or ""
            m = re.search(r"ViewPagingLink\s*\(\s*(\d+)\s*,\s*(\d+)\s*\)", oc)
            if not m:
                continue
            key = (m.group(1), m.group(2))
            if key in seen_ids:
                continue
            seen_ids.add(key)
            title = a.get_text(" ", strip=True)
            if not title or len(title) < 2:
                continue
            tr = a.find_parent("tr")
            date_str = extract_date_yyyymmdd(title) or (extract_date_yyyymmdd(tr.get_text(" ", strip=True)) if tr else None)
            score = 20
            tns = title.replace(" ", "")
            for idx, kw in enumerate(priority_keywords):
                if kw.replace(" ", "") in tns:
                    score = 100 - idx * 10
                    break
            posts.append((score, title, m.group(1), m.group(2), date_str))

    posts.sort(key=lambda x: (x[0], x[4] or "00000000"), reverse=True)
    candidates: list[RegulationCandidate] = []
    view_url = urljoin(base_url, "view.asp")
    for _, title, i1, i2, date_str in posts[: max(max_files * 2, 100)]:
        if len(candidates) >= max_files:
            break
        try:
            dr = client.post(view_url, data={"i1": i1, "i2": i2}, headers={"Referer": base_url})
        except Exception as exc:
            _record_partial_list_error(source, f"judo detail {type(exc).__name__}")
            continue
        if dr.status_code >= 500:
            _record_partial_list_error(source, f"judo detail HTTP {dr.status_code}")
            continue
        if dr.status_code >= 400:
            continue
        dhtml = _decode_html(dr)
        mp = re.search(r'PSeq1\s*=\s*["\']([^"\']+)["\']', dhtml)
        mf = re.search(r'FileName1\s*=\s*["\']([^"\']+)["\']', dhtml)
        if not mp:
            continue
        fnames = [f.strip() for f in (mf.group(1).split("^") if mf else []) if f.strip()]
        if not fnames:
            continue
        fname_hint = fnames[0]
        dl_url = urljoin(base_url, f"../../filedown/Regulation/{quote(fname_hint)}")
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=dl_url,
                referer=view_url,
                date_str=extract_date_yyyymmdd(fname_hint) or date_str,
            )
        )
    return candidates[:max_files]


def crawl_gateball_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한게이트볼협회 전용 어댑터: data-IDX_CONTENTS -> /index.php/Contents -> /index.php/Contents/Download."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)
    base_url, first_html = pages[0]
    m_b = re.search(r"IDX_BOARD:\s*(\d+)", first_html)
    idx_board = m_b.group(1) if m_b else "15"
    priority_keywords = source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"])

    posts: list[tuple[int, str, str, str | None]] = []
    seen_idx: set[str] = set()
    for _, html in pages:
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", attrs={"name": "data_row"}):
            idx_c = str(a.get("data-idx_contents") or a.get("data-IDX_CONTENTS") or "")
            if not idx_c or idx_c in seen_idx:
                continue
            seen_idx.add(idx_c)
            title = a.get_text(" ", strip=True)
            tr = a.find_parent("tr")
            date_str = extract_date_yyyymmdd(title) or (extract_date_yyyymmdd(tr.get_text(" ", strip=True)) if tr else None)
            score = 20
            tns = title.replace(" ", "")
            for idx, kw in enumerate(priority_keywords):
                if kw.replace(" ", "") in tns:
                    score = 100 - idx * 10
                    break
            posts.append((score, title, idx_c, date_str))

    posts.sort(key=lambda x: (x[0], x[3] or "00000000"), reverse=True)
    candidates: list[RegulationCandidate] = []
    for _, title, idx_c, date_str in posts[: max(max_files * 2, 100)]:
        if len(candidates) >= max_files:
            break
        detail_url = urljoin(base_url, f"/index.php/Contents?IDX_BOARD={idx_board}&IDX_CONTENTS={idx_c}")
        try:
            dr = client.get(detail_url, headers={"Referer": base_url})
        except Exception as exc:
            _record_partial_list_error(source, f"gateball detail {type(exc).__name__}")
            continue
        if dr.status_code >= 500:
            _record_partial_list_error(source, f"gateball detail HTTP {dr.status_code}")
            continue
        if dr.status_code >= 400:
            continue
        dsoup = BeautifulSoup(_decode_html(dr), "html.parser")
        fa = dsoup.find("a", attrs={"name": "file_download"})
        if not fa:
            continue
        b_id = fa.get("data-board", idx_board)
        c_id = fa.get("data-contents", idx_c)
        f_idx = fa.get("data-index", "0")
        dl_url = urljoin(base_url, f"/index.php/Contents/Download?IDX_BOARD={b_id}&IDX_CONTENTS={c_id}&index={f_idx}")
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=dl_url,
                referer=detail_url,
                date_str=date_str,
            )
        )
    return candidates[:max_files]


def crawl_mangboard_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """WordPress MangBoard 전용 어댑터 (대한스키스노보드협회 등)."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)
    base_url, first_html = pages[0]
    m_ajax = re.search(r'mb_urls\["ajax_url"\]\s*=\s*["\']([^"\']+)["\']', first_html)
    ajax_url = m_ajax.group(1) if m_ajax else urljoin(base_url, "/wp-admin/admin-ajax.php")
    priority_keywords = source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"])

    posts: list[tuple[int, str, str, str | None]] = []
    seen: set[str] = set()
    for page_url, html in pages:
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            m_vid = re.search(r"vid=(\d+)", a["href"])
            if not m_vid:
                continue
            vid_key = m_vid.group(1)
            if vid_key in seen:
                continue
            full_url = urljoin(page_url, a["href"])
            title = a.get_text(" ", strip=True)
            if not title or len(title) < 2:
                continue
            seen.add(vid_key)
            tr = a.find_parent("tr")
            date_str = extract_date_yyyymmdd(title) or (extract_date_yyyymmdd(tr.get_text(" ", strip=True)) if tr else None)
            score = 20
            tns = title.replace(" ", "")
            for idx, kw in enumerate(priority_keywords):
                if kw.replace(" ", "") in tns:
                    score = 100 - idx * 10
                    break
            posts.append((score, title, full_url, date_str))

    posts.sort(key=lambda x: (x[0], x[3] or "00000000"), reverse=True)
    candidates: list[RegulationCandidate] = []
    for _, title, post_url, date_str in posts[: max(max_files * 2, 100)]:
        if len(candidates) >= max_files:
            break
        try:
            dr = client.get(post_url, headers={"Referer": base_url})
        except Exception as exc:
            _record_partial_list_error(source, f"mangboard detail {type(exc).__name__}")
            continue
        if dr.status_code >= 500:
            _record_partial_list_error(source, f"mangboard detail HTTP {dr.status_code}")
            continue
        if dr.status_code >= 400:
            continue
        dhtml = _decode_html(dr)
        mb = re.search(r'mb_options\["board_name"\]\s*=\s*["\']([^"\']+)["\']', dhtml)
        bname = mb.group(1) if mb else "bod_01"
        mn = re.search(r'mb_options\["nonce"\]\s*=\s*["\']([^"\']+)["\']', dhtml)
        mf = re.search(r"sendBoardFileData\s*\(\s*(\d+)\s*,\s*'([^']+)'\s*\)", dhtml)
        if not mf:
            continue
        file_pid, file_name = mf.group(1), mf.group(2)
        payload = dict(parse_qsl(mn.group(1))) if mn else {}
        payload.update({
            "action": "mb_board",
            "mode": "file",
            "board_action": "file_download",
            "board_name": bname,
            "file_pid": file_pid,
            "file_name": file_name,
        })
        try:
            ar = client.post(ajax_url, data=payload, headers={"Referer": post_url})
        except Exception as exc:
            _record_partial_list_error(source, f"mangboard ajax {type(exc).__name__}")
            continue
        if ar.status_code >= 500:
            _record_partial_list_error(source, f"mangboard ajax HTTP {ar.status_code}")
            continue
        if ar.status_code >= 400:
            continue
        try:
            fp = ar.json().get("data", {}).get("file_path", "")
            dec_path = base64.b64decode(unquote(fp)).decode("utf-8", errors="replace")
        except Exception as exc:
            _record_partial_list_error(source, f"mangboard ajax 응답 해석 {type(exc).__name__}")
            continue
        if not dec_path:
            continue
        dl_url = urljoin(base_url, f"/wp-content/uploads/mangboard/{quote(dec_path, safe='/')}")
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=dl_url,
                referer=post_url,
                date_str=extract_date_yyyymmdd(dec_path) or date_str,
            )
        )
    return candidates[:max_files]


def crawl_esports_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """한국이스포츠협회 전용 어댑터: Download(doc_id, fid) -> POST /action/file_download."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)

    candidates: list[RegulationCandidate] = []
    seen: set[tuple[str, str]] = set()
    for base_url, html in pages:
        soup = BeautifulSoup(html, "html.parser")
        dl_url = urljoin(base_url, "/action/file_download")
        for a in soup.find_all("a", href=True):
            m = re.search(r"Download\s*\(\s*'([^']+)'\s*,\s*'([^']+)'\s*\)", a["href"] + " " + (a.get("onclick") or ""))
            if not m:
                continue
            doc_id, fid = m.group(1), m.group(2)
            if (doc_id, fid) in seen:
                continue
            seen.add((doc_id, fid))
            tr = a.find_parent("tr") or a.find_parent("li")
            title, date_str = _infer_title_and_date(a, a["href"])
            if (not title or len(title) < 2) and tr:
                title = tr.get_text(" ", strip=True)[:40]
                date_str = date_str or extract_date_yyyymmdd(tr.get_text(" ", strip=True))
            if not title:
                continue
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=dl_url,
                    referer=base_url,
                    date_str=date_str,
                    post_data={
                        "submitType": "download",
                        "doc_grp": "T_BOARD_FIX",
                        "bcode": "board_data",
                        "doc_id": doc_id,
                        "fid": fid,
                    },
                )
            )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"]),
        max_files,
    )


def crawl_tennis_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한테니스협회 전용 어댑터: fn_allFileDown_list(articleSeq) -> POST /community/allFileDown.do."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)

    candidates: list[RegulationCandidate] = []
    seen_pk: set[str] = set()
    for base_url, html in pages:
        soup = BeautifulSoup(html, "html.parser")
        dl_url = urljoin(base_url, "/community/allFileDown.do")
        for li in soup.select("li.regulations-item"):
            a = li.find("a", onclick=re.compile(r"fn_allFileDown_list\s*\(\s*\d+\s*\)"))
            if not a:
                continue
            m = re.search(r"fn_allFileDown_list\s*\(\s*(\d+)\s*\)", a.get("onclick") or "")
            if not m or m.group(1) in seen_pk:
                continue
            seen_pk.add(m.group(1))
            h4 = li.find(["h4", "h3", "strong"])
            title = h4.get_text(" ", strip=True) if h4 else li.get_text(" ", strip=True)[:40]
            date_str = extract_date_yyyymmdd(title)
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=dl_url,
                    referer=base_url,
                    date_str=date_str,
                    post_data={"tablePkSeq": m.group(1)},
                )
            )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"]),
        max_files,
    )


def crawl_yoga_api(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한요가회 REST API 전용 어댑터: GET /api/v1/bbs/REGULATION."""
    base_url = source["url"]
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    candidates: list[RegulationCandidate] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        api_url = urljoin(base_url, f"/api/v1/bbs/REGULATION?searchWord=&page={page}&size=50")
        try:
            resp = client.get(api_url, headers={"Referer": base_url})
        except Exception as exc:
            if page == 1:
                raise
            _record_partial_list_error(source, f"yoga_api {type(exc).__name__} on page {page}")
            break
        if resp.status_code >= 500:
            _record_partial_list_error(source, f"yoga_api HTTP {resp.status_code} on page {page}")
            break
        if resp.status_code >= 400:
            break
        items = resp.json().get("data", {}).get("list", [])
        if not items:
            break
        added = 0
        for it in items:
            title = (it.get("title") or "").strip()
            files = it.get("fileList") or []
            if not title or not files:
                continue
            f0 = files[0]
            fpath = f0.get("filePath") or ""
            if not fpath:
                continue
            dl_url = urljoin(base_url, fpath)
            if dl_url in seen:
                continue
            seen.add(dl_url)
            added += 1
            date_str = extract_date_yyyymmdd(f0.get("fileOriginalName")) or extract_date_yyyymmdd(title) or extract_date_yyyymmdd(it.get("registrationDt"))
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=dl_url,
                    referer=base_url,
                    date_str=date_str,
                )
            )
        if added == 0 or len(candidates) >= max_files:
            break
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"]),
        max_files,
    )


def crawl_roller_api(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한롤러스포츠연맹 REST API 전용 어댑터: GET /api/regulations/."""
    base_url = source["url"]
    api_url = urljoin(base_url, "/api/regulations")
    resp = client.get(api_url, headers={"Referer": base_url})
    resp.raise_for_status()
    data = resp.json()
    candidates: list[RegulationCandidate] = []
    for val in (data.values() if isinstance(data, dict) else [data]):
        if not isinstance(val, list):
            continue
        for it in val:
            if not isinstance(it, dict):
                continue
            title = (it.get("title") or "").strip()
            furl = (it.get("fileUrl") or "").strip()
            if not title or not furl:
                continue
            date_str = extract_date_yyyymmdd(it.get("revision")) or extract_date_yyyymmdd(title) or extract_date_yyyymmdd(it.get("updatedAt"))
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=furl,
                    referer=base_url,
                    date_str=date_str,
                )
            )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"]),
        _resolve_max_files(source),
    )


def crawl_parkgolf_api(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한파크골프협회 REST API 전용 어댑터: GET /api/policies."""
    base_url = source["url"]
    api_url = urljoin(base_url, "/api/policies")
    resp = client.get(api_url, headers={"Referer": base_url})
    resp.raise_for_status()
    items = resp.json().get("data", [])
    candidates: list[RegulationCandidate] = []
    for it in items:
        title = (it.get("title") or "").strip()
        files = it.get("files") or []
        if not title or not files:
            continue
        f0 = files[0]
        furl = (f0.get("url") or "").strip()
        if not furl:
            continue
        date_str = extract_date_yyyymmdd(title) or extract_date_yyyymmdd(f0.get("name")) or extract_date_yyyymmdd(it.get("updatedAt"))
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=furl,
                referer=base_url,
                date_str=date_str,
            )
        )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"]),
        _resolve_max_files(source),
    )


def crawl_kua_api(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한수중·핀수영협회 REST API 전용 어댑터: GET /next-proxy/regulations."""
    base_url = source["url"]
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    candidates: list[RegulationCandidate] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        api_url = urljoin(base_url, f"/next-proxy/regulations?page={page}&size=50")
        try:
            resp = client.get(api_url, headers={"Referer": base_url})
        except Exception as exc:
            if page == 1:
                raise
            _record_partial_list_error(source, f"kua_api {type(exc).__name__} on page {page}")
            break
        if resp.status_code >= 500:
            _record_partial_list_error(source, f"kua_api HTTP {resp.status_code} on page {page}")
            break
        if resp.status_code >= 400:
            break
        items = resp.json().get("regulations", [])
        if not items:
            break
        added = 0
        for it in items:
            title = (it.get("title") or "").strip()
            fpath = (it.get("filePath") or "").strip()
            if not title or not fpath:
                continue
            dl_url = urljoin(base_url, fpath)
            if dl_url in seen:
                continue
            seen.add(dl_url)
            added += 1
            date_str = extract_date_yyyymmdd(title) or extract_date_yyyymmdd(it.get("fileFileName")) or extract_date_yyyymmdd(it.get("createdAt"))
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=dl_url,
                    referer=base_url,
                    date_str=date_str,
                )
            )
        if added == 0 or len(candidates) >= max_files:
            break
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"]),
        max_files,
    )


def crawl_imweb_board(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """아임웹 게시판 전용 어댑터 (대한보디빌딩협회 등): bmode=view&idx=... -> cdn.imweb.me/upload/..."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)
    base_url = pages[0][0]
    priority_keywords = source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"])

    posts: list[tuple[int, str, str, str | None]] = []
    seen: set[str] = set()
    for page_url, html in pages:
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            m = re.search(r"bmode=view&(?:amp;)?idx=(\d+)", a["href"])
            if not m:
                continue
            idx_val = m.group(1)
            if idx_val in seen:
                continue
            title = a.get_text(" ", strip=True)
            if not title or len(title) < 2 or not re.search(r"[가-힣]{2,}", title):
                continue
            seen.add(idx_val)
            date_str = extract_date_yyyymmdd(title)
            score = 20
            tns = title.replace(" ", "")
            for i, kw in enumerate(priority_keywords):
                if kw.replace(" ", "") in tns:
                    score = 100 - i * 10
                    break
            posts.append((score, title, f"{page_url.split('?')[0]}?bmode=view&idx={idx_val}", date_str))

    posts.sort(key=lambda x: (x[0], x[3] or "00000000"), reverse=True)
    candidates: list[RegulationCandidate] = []
    for _, title, post_url, date_str in posts[: max(max_files * 2, 100)]:
        if len(candidates) >= max_files:
            break
        try:
            dr = client.get(post_url, headers={"Referer": base_url})
        except Exception as exc:
            _record_partial_list_error(source, f"imweb detail {type(exc).__name__}")
            continue
        if dr.status_code >= 500:
            _record_partial_list_error(source, f"imweb detail HTTP {dr.status_code}")
            continue
        if dr.status_code >= 400:
            continue
        m_file = re.search(r"(S[0-9a-zA-Z]{10,}/[0-9a-zA-Z_-]+\.(?:pdf|hwp|hwpx))", dr.text, re.I)
        if not m_file:
            continue
        dl_url = f"https://cdn.imweb.me/upload/{m_file.group(1)}"
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=dl_url,
                referer=post_url,
                date_str=date_str,
            )
        )
    return candidates[:max_files]


def crawl_appcom_community(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """AppComUtil 전자정부 게시판 공통 어댑터 (대한민국족구협회, 대한탁구협회)."""
    url = source["url"]
    r0 = client.get(url)
    r0.raise_for_status()
    base_url = str(r0.url)
    m_bseq = re.search(r"/community/(\d+)/list\.do", base_url)
    bseq = m_bseq.group(1) if m_bseq else "1"
    m_csrf = re.search(r'name=["\']csrf-token["\']\s+content=["\']([^"\']+)["\']', r0.text)
    hdrs = {"Referer": base_url, "X-Requested-With": "XMLHttpRequest"}
    if m_csrf:
        hdrs["X-CSRF-TOKEN"] = m_csrf.group(1)

    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    priority_keywords = source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"])

    all_items: list[dict[str, Any]] = []
    seen_aseq: set[str] = set()
    for page in range(1, max_pages + 1):
        try:
            rl = client.post(
                urljoin(base_url, "/community/api/article/list.do"),
                data={"boardSeq": bseq, "currentPage": str(page), "recordCountPerPage": "20", "pageUnit": "20", "pageSize": "20"},
                headers=hdrs,
            )
        except Exception as exc:
            if page == 1:
                raise
            _record_partial_list_error(source, f"appcom list {type(exc).__name__} on page {page}")
            break
        if rl.status_code >= 500:
            _record_partial_list_error(source, f"appcom list HTTP {rl.status_code} on page {page}")
            break
        if rl.status_code >= 400:
            break
        j = rl.json()
        lst = j.get("data", {}).get("list") or []
        if not lst:
            break
        added = 0
        for it in lst:
            aseq = str(it.get("articleSeq") or "")
            if aseq and aseq not in seen_aseq:
                seen_aseq.add(aseq)
                all_items.append(it)
                added += 1
        if added == 0 or len(all_items) >= max_files:
            break

    scored: list[tuple[int, str, str, str | None]] = []
    for it in all_items:
        title = (it.get("title") or "").strip()
        aseq = str(it.get("articleSeq") or "")
        if not title or not aseq:
            continue
        date_str = extract_date_yyyymmdd(title) or extract_date_yyyymmdd(it.get("regDttm"))
        score = 20
        tns = title.replace(" ", "")
        for idx, kw in enumerate(priority_keywords):
            if kw.replace(" ", "") in tns:
                score = 100 - idx * 10
                break
        scored.append((score, title, aseq, date_str))

    scored.sort(key=lambda x: (x[0], x[3] or "00000000"), reverse=True)
    candidates: list[RegulationCandidate] = []
    dl_url = urljoin(base_url, "/common/file/down.do")
    for _, title, aseq, date_str in scored[: max(max_files * 2, 100)]:
        if len(candidates) >= max_files:
            break
        try:
            rd = client.post(
                urljoin(base_url, "/community/api/article/detail.do"),
                data={"boardSeq": bseq, "articleSeq": aseq},
                headers=hdrs,
            )
        except Exception as exc:
            _record_partial_list_error(source, f"appcom detail {type(exc).__name__}")
            continue
        if rd.status_code >= 500:
            _record_partial_list_error(source, f"appcom detail HTTP {rd.status_code}")
            continue
        if rd.status_code >= 400:
            continue
        d = rd.json().get("data", {})
        if isinstance(d, dict) and isinstance(d.get("data"), dict):
            d = d["data"]
        gfiles = d.get("gfile") or []
        if not gfiles:
            continue
        f0 = gfiles[0]
        fseq = str(f0.get("fileSeq") or "")
        f_url = (f0.get("fileUrl") or "").strip()
        atc_nm = (f0.get("atcFileNm") or "").strip()
        if (not m_csrf) and f_url and atc_nm:
            direct_dl = urljoin(base_url, f_url.rstrip("/") + "/" + quote(atc_nm))
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=direct_dl,
                    referer=base_url,
                    date_str=extract_date_yyyymmdd(f0.get("orgFileNm")) or date_str,
                )
            )
        elif fseq:
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=dl_url,
                    referer=base_url,
                    date_str=extract_date_yyyymmdd(f0.get("orgFileNm")) or date_str,
                    post_data={"fileSeq": fseq},
                    extra_headers=hdrs,
                )
            )
    return candidates[:max_files]


def crawl_badminton_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한배드민턴협회 전용 어댑터: fn_fileDown('C', idx) -> /dev/dist/commonFileDown.asp."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, source=source)
    candidates: list[RegulationCandidate] = []
    seen: set[str] = set()
    for base_url, html in pages:
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", onclick=True):
            oc = a.get("onclick") or ""
            m = re.search(r"fn_fileDown\s*\(\s*'([^']+)'\s*,\s*'([^']+)'\s*\)", oc)
            if not m:
                continue
            ptype, idx_val = m.group(1), m.group(2)
            dl_url = urljoin(base_url, f"/dev/dist/commonFileDown.asp?pType={quote(ptype)}&idx={quote(idx_val)}")
            if dl_url in seen:
                continue
            seen.add(dl_url)
            title, date_str = _infer_title_and_date(a, oc)
            if not title:
                tr = a.find_parent("tr")
                title = tr.get_text(" ", strip=True)[:40] if tr else f"규정_{idx_val[:6]}"
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=dl_url,
                    referer=base_url,
                    date_str=date_str,
                )
            )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"]),
        max_files,
    )


_TAEKKYON_SKIP_GROUPS = frozenset({"경영공시", "일반 양식", "시·도택견회 양식", "회의 결과"})


def crawl_taekkyon_api(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한택견회 JSON API 전용 어댑터: GET /resources.json (ruleExports 본문 PDF/HWPX 우선)."""
    base_url = source["url"]
    resp = client.get(urljoin(base_url, "/resources.json"), headers={"Referer": base_url})
    resp.raise_for_status()
    items = resp.json()
    candidates: list[RegulationCandidate] = []
    for it in items:
        title = (it.get("title") or "").strip()
        group = (it.get("group") or "").strip()
        if not title or group in _TAEKKYON_SKIP_GROUPS:
            continue
        exports = it.get("ruleExports") or {}
        exp_files = exports.get("files") or [] if isinstance(exports, dict) else []
        chosen = None
        if exp_files:
            for pref in ("PDF", "HWPX", "HWP"):
                chosen = next((f for f in exp_files if str(f.get("type") or "").upper() == pref and f.get("url")), None)
                if chosen:
                    break
            if not chosen:
                chosen = next((f for f in exp_files if f.get("url")), None)
        else:
            # ruleExports가 없는 항목 중 첨부 서식 전용 파일은 제외
            raw_files = [f for f in (it.get("files") or []) if f.get("url") and "서식" not in str(f.get("name") or "")]
            if raw_files:
                chosen = raw_files[0]
        if not chosen:
            continue
        furl = (chosen.get("url") or "").strip()
        if not furl:
            continue
        date_str = extract_date_yyyymmdd(it.get("ruleEffective")) or extract_date_yyyymmdd(it.get("ruleAmended")) or extract_date_yyyymmdd(title)
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=urljoin(base_url, furl),
                referer=base_url,
                date_str=date_str,
            )
        )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "인사규정", "규정"]),
        _resolve_max_files(source),
    )


def crawl_archery_api(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한양궁협회 REST API 전용 어댑터."""
    base_url = source["url"]
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    parts = urlsplit(base_url)
    api_host = parts.netloc.replace("www.", "main-api.") if "main-api." not in parts.netloc else parts.netloc
    candidates: list[RegulationCandidate] = []
    seen: set[str] = set()
    for page in range(max_pages):
        api_url = f"https://{api_host}/api/client/rules?page={page}&size=50"
        try:
            resp = client.get(api_url, headers={"Referer": base_url})
        except Exception as exc:
            if page == 0:
                raise
            _record_partial_list_error(source, f"archery_api {type(exc).__name__} on page {page}")
            break
        if resp.status_code >= 500:
            _record_partial_list_error(source, f"archery_api HTTP {resp.status_code} on page {page}")
            break
        if resp.status_code >= 400:
            break
        data = resp.json().get("data", {})
        items = data.get("content", [])
        if not items:
            break
        added = 0
        for it in items:
            title = (it.get("title") or "").strip()
            files = it.get("attachedFiles") or []
            if not title or not files:
                continue
            if not re.search(r"[가-힣]", title):
                continue
            f0 = files[0]
            furl = (f0.get("fileUrl") or "").strip()
            if not furl or furl in seen:
                continue
            seen.add(furl)
            added += 1
            date_str = extract_date_yyyymmdd(title) or extract_date_yyyymmdd(f0.get("fileName")) or extract_date_yyyymmdd(furl)
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=furl,
                    referer=base_url,
                    date_str=date_str,
                )
            )
        total_pages = data.get("totalPages")
        if added == 0 or len(candidates) >= max_files or (isinstance(total_pages, int) and page + 1 >= total_pages):
            break
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "경기규정", "규정"]),
        max_files,
    )


def crawl_curling_api(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한컬링연맹 REST API 전용 어댑터: GET /api/list?category=8&now_page=N."""
    base_url = source["url"]
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    candidates: list[RegulationCandidate] = []
    seen: set[str] = set()
    for page in range(1, max_pages + 1):
        try:
            resp = client.get(urljoin(base_url, f"/api/list?category=8&now_page={page}"), headers={"Referer": base_url})
        except Exception as exc:
            if page == 1:
                raise
            _record_partial_list_error(source, f"curling_api {type(exc).__name__} on page {page}")
            break
        if resp.status_code >= 500:
            _record_partial_list_error(source, f"curling_api HTTP {resp.status_code} on page {page}")
            break
        if resp.status_code >= 400:
            break
        items = resp.json()
        if not isinstance(items, list) or not items:
            break
        added = 0
        for it in items:
            title = (it.get("subject") or "").strip()
            tdir = (it.get("timedir") or "").strip().strip("/")
            raw_fn = it.get("fileuniqname") or it.get("filename") or ""
            if not title or not tdir or not raw_fn:
                continue
            try:
                fnames = json.loads(raw_fn) if isinstance(raw_fn, str) else raw_fn
            except Exception:
                fnames = [raw_fn]
            chosen = None
            for fn in fnames:
                if isinstance(fn, str) and fn.lower().endswith((".pdf", ".hwpx", ".hwp")):
                    chosen = fn
                    if fn.lower().endswith(".pdf"):
                        break
            if not chosen:
                continue
            dl_url = urljoin(base_url, f"/{tdir}/{quote(chosen)}")
            if dl_url in seen:
                continue
            seen.add(dl_url)
            added += 1
            date_str = extract_date_yyyymmdd(title) or extract_date_yyyymmdd(chosen) or extract_date_yyyymmdd(it.get("writetime"))
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=dl_url,
                    referer=base_url,
                    date_str=date_str,
                )
            )
        if added == 0 or len(candidates) >= max_files:
            break
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "국가대표", "규정"]),
        max_files,
    )


def crawl_kta_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한태권도협회 전용 어댑터: javascript:file_download('URL') 및 직링크 PDF(겨루기·품새·격파) 수집."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, search_keywords=None, source=source)

    candidates: list[RegulationCandidate] = []
    seen: set[str] = set()
    js_dl_re = re.compile(r"file_download\s*\(\s*['\"]([^'\"]+)['\"]\s*\)", re.I)

    for page_url, html in pages:
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            m_js = js_dl_re.search(href)
            if m_js:
                dl_url = urljoin(page_url, m_js.group(1))
            elif re.search(r"\.(?:pdf|hwp|hwpx)(?:\?|$)", href, re.I):
                dl_url = urljoin(page_url, href)
            else:
                continue
            if dl_url in seen:
                continue
            seen.add(dl_url)
            title, date_str = _infer_title_and_date(a, dl_url)
            if not title:
                # 상단 겨루기/품새/격파 다운로드 버튼 등
                parent = a.find_parent(["li", "div", "tr"])
                if parent:
                    ptxt = re.sub(r"다운로드", "", parent.get_text(" ", strip=True)).strip()
                    if re.search(r"[가-힣]{2,}", ptxt):
                        title = ptxt[:50]
                        date_str = date_str or extract_date_yyyymmdd(ptxt)
            if not title:
                title = Path(unquote(dl_url.split("?", 1)[0])).stem
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=dl_url,
                    referer=page_url,
                    date_str=date_str,
                )
            )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["스포츠공정위원회", "정관", "경기규칙", "규정"]),
        max_files,
    )


def crawl_playwright_board(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """JS/AJAX 렌더링이 필요한 규정 게시판용 Playwright 범용 어댑터."""
    html = fetch_html_with_playwright(source["url"], timeout_ms=25000)
    return _extract_board_detail_candidates_from_html(html, source["url"], source, client)


REGIONAL_MENU_KEYWORDS: tuple[tuple[str, int], ...] = (
    ("관련규정", 100),
    ("정관·규정", 100),
    ("정관및규정", 100),
    ("규약및규정", 100),
    ("제규정", 95),
    ("규정집", 95),
    ("정관/규정", 95),
    ("규약/규정", 95),
    ("내규및지침", 85),
    ("각종지침", 80),
    ("정관", 75),
    ("규약", 75),
    ("규정", 70),
    ("법령", 65),
)
REGIONAL_MENU_EXCLUDE_RE = re.compile(
    r"(개인정보|이메일|저작권|이용약관|오시는길|찾아오시는|사이트맵|로그인|회원가입|채용|입찰|공지|포토|갤러리|동영상|보도자료)",
    re.I,
)


def _same_site_host(host_a: str, host_b: str) -> bool:
    a = host_a.lower().split(":", 1)[0].removeprefix("www.").removeprefix("m.")
    b = host_b.lower().split(":", 1)[0].removeprefix("www.").removeprefix("m.")
    return bool(a and b) and (a == b or a.endswith("." + b) or b.endswith("." + a))


META_REFRESH_URL_RE = re.compile(r"url\s*=\s*['\"]?([^'\"\s>]+)", re.I)
JS_REDIRECT_URL_RE = re.compile(
    r"(?:window\.)?(?:top\.)?(?:self\.)?location(?:\.href)?\s*=\s*['\"]([^'\"]+)['\"]|location\.replace\s*\(\s*['\"]([^'\"]+)['\"]\s*\)",
    re.I,
)


def _follow_html_redirects(
    resp: httpx.Response,
    client: httpx.Client,
    max_hops: int = 2,
) -> tuple[str, str]:
    """meta-refresh 또는 짧은 JS 리다이렉트 스텁을 최대 max_hops회 추적합니다."""
    cur_url = str(resp.url)
    html = _decode_html(resp)
    base_host = urlsplit(cur_url).netloc
    for _ in range(max_hops):
        next_rel = ""
        soup = BeautifulSoup(html, "html.parser")
        meta = soup.find("meta", attrs={"http-equiv": re.compile(r"^refresh$", re.I)})
        if meta and meta.get("content"):
            m_meta = META_REFRESH_URL_RE.search(str(meta.get("content")))
            if m_meta:
                next_rel = m_meta.group(1).strip()
        if not next_rel and len(html) < 4000:
            m_js = JS_REDIRECT_URL_RE.search(html)
            if m_js:
                next_rel = (m_js.group(1) or m_js.group(2) or "").strip()
        if not next_rel and soup.find("frameset"):
            for fr in soup.find_all("frame"):
                fsrc = (fr.get("src") or "").strip()
                if fsrc and not fsrc.lower().startswith("about:"):
                    next_rel = fsrc
                    break
        if not next_rel:
            break
        next_url = urljoin(cur_url, next_rel)
        if next_url == cur_url or not _same_site_host(base_host, urlsplit(next_url).netloc):
            break
        try:
            r2 = client.get(next_url, headers={"Referer": cur_url}, timeout=20.0)
            if r2.status_code >= 400:
                break
            cur_url = str(r2.url)
            html = _decode_html(r2)
        except Exception:
            break
    return cur_url, html


def discover_regulation_menu_urls(
    homepage_url: str,
    client: httpx.Client,
    max_urls: int = 4,
) -> list[str]:
    """지역 체육회 홈페이지 네비게이션에서 정관·규정 메뉴 URL을 자동 탐색합니다."""
    try:
        resp = client.get(homepage_url, timeout=20.0)
        resp.raise_for_status()
    except Exception as exc:
        logger.debug("홈페이지 탐색 실패 (%s): %s", homepage_url, exc)
        return []

    final_base, html = _follow_html_redirects(resp, client)
    base_host = urlsplit(final_base).netloc
    soup = BeautifulSoup(html, "html.parser")
    scored: list[tuple[int, str]] = []
    seen: set[str] = {final_base}

    def _consider(label: str, raw_href: str) -> None:
        href = (raw_href or "").strip()
        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            return
        full = urljoin(final_base, href)
        if full in seen or SKIP_IMAGE_EXT_PAT.search(full):
            return
        if not _same_site_host(base_host, urlsplit(full).netloc):
            return
        txt_clean = re.sub(r"\s+", "", label or "")
        if not txt_clean or len(txt_clean) > 30 or REGIONAL_MENU_EXCLUDE_RE.search(txt_clean):
            return
        best = 0
        for kw, pts in REGIONAL_MENU_KEYWORDS:
            if txt_clean == kw:
                best = max(best, pts + 20)
            elif kw in txt_clean:
                best = max(best, pts)
        if best == 0:
            low_url = full.lower()
            if any(tok in low_url for tok in ("/law", "/rule", "/regulation", "gyujeong", "provision")):
                best = 55
        if best > 0:
            seen.add(full)
            scored.append((best, full))

    for a in soup.find_all("a", href=True):
        _consider(a.get_text(" ", strip=True), a["href"])
    for el in soup.find_all(["a", "button", "li"], onclick=True):
        m = ONCLICK_URL_PAT.search(el.get("onclick") or "")
        if m:
            _consider(el.get_text(" ", strip=True), m.group(1))

    scored.sort(key=lambda x: (-x[0], len(x[1])))
    return [u for _, u in scored[:max_urls]]


HTML_ARTICLE_HEADER_RE = re.compile(r"제\s*(\d+)\s*조")
HTML_CONTENT_SELECTORS: tuple[str, ...] = (
    "#bo_v_con",
    ".xe_content",
    ".view_content",
    ".board_view",
    ".bbs_view",
    ".sub_content",
    "#sub_content",
    "#contents",
    "#content",
    ".contents",
    ".content",
    "main",
    "article",
)


def _extract_html_article_candidate(
    html: str,
    page_url: str,
    org_name: str,
    fallback_title: str = "",
) -> RegulationCandidate | None:
    """첨부파일 없이 웹페이지 본문에 직접 게시된 규정 HTML을 추출합니다(제N조 3개 이상 확인 시)."""
    if not html or len(html) < 200:
        return None
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup.find_all(["script", "style", "noscript", "iframe", "svg", "header", "footer", "nav", "aside"]):
        tag.decompose()
    for tag in list(soup.find_all(True)):
        if getattr(tag, "attrs", None) is None:
            continue
        cls_id = (" ".join(tag.get("class") or []) + " " + str(tag.get("id") or "")).lower()
        if any(k in cls_id for k in ("gnb", "lnb", "snb", "sidebar", "breadcrumb", "sitemap", "footer", "copyright")):
            tag.decompose()

    container = None
    best_count = 0
    for sel in HTML_CONTENT_SELECTORS:
        for node in soup.select(sel):
            txt = node.get_text("\n", strip=True)
            art_nums = set(HTML_ARTICLE_HEADER_RE.findall(txt))
            if len(art_nums) > best_count:
                best_count = len(art_nums)
                container = node
    if container is None or best_count < 3:
        body = soup.body or soup
        txt = body.get_text("\n", strip=True)
        art_nums = set(HTML_ARTICLE_HEADER_RE.findall(txt))
        if len(art_nums) < 3:
            return None
        container = body

    body_text = container.get_text("\n", strip=True)
    title = fallback_title.strip()
    if not title:
        for h_tag in container.find_all(["h1", "h2", "h3", "h4", "strong"], limit=8):
            ht = h_tag.get_text(" ", strip=True)
            if ht and 2 <= len(ht) <= 45 and any(k in ht for k in ("규약", "정관", "규정", "규칙", "세칙", "지침")):
                title = ht
                break
    if not title:
        for line in body_text.splitlines()[:15]:
            ln = line.strip()
            if ln and 2 <= len(ln) <= 45 and any(k in ln for k in ("규약", "정관", "규정", "규칙")):
                title = ln
                break
    if not title:
        title = f"{org_name} 규약"

    date_str = extract_date_yyyymmdd(title) or extract_date_yyyymmdd(body_text[:1500]) or extract_date_yyyymmdd(body_text[-1500:])
    wrapped_html = (
        "<!DOCTYPE html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
        f"<title>{title}</title></head><body>{container}</body></html>"
    )
    return RegulationCandidate(
        org_name=org_name,
        title=title,
        download_url=page_url,
        referer=page_url,
        date_str=date_str,
        preferred_ext=".html",
        inline_html=wrapped_html,
    )


def _extract_tabbed_html_article_candidates(
    html: str,
    page_url: str,
    org_name: str,
) -> list[RegulationCandidate]:
    """단일 HTML 페이지 내 탭 전환형(<div id='a'>, goDiv('a') 등) 다중 규정을 개별 후보로 분리 추출합니다."""
    soup = BeautifulSoup(html, "html.parser")
    tab_labels: dict[str, str] = {}
    for a in soup.find_all("a"):
        href_oc = (a.get("href") or "") + " " + (a.get("onclick") or "")
        m = re.search(r"goDiv\s*\(\s*['\"]([a-zA-Z0-9_-]+)['\"]\s*\)", href_oc)
        if not m:
            continue
        tid = m.group(1)
        lbl = " ".join(a.get_text(" ", strip=True).split())
        if lbl and tid not in tab_labels:
            tab_labels[tid] = lbl
    if len(tab_labels) < 2:
        return []

    cands: list[RegulationCandidate] = []
    for tid, lbl in tab_labels.items():
        div = soup.find("div", id=tid)
        if not div:
            continue
        div_clone = BeautifulSoup(str(div), "html.parser")
        root_div = div_clone.find("div", id=tid)
        if root_div and root_div.has_attr("style"):
            del root_div["style"]
        for nav_ul in div_clone.find_all(["ul", "table"]):
            if len(nav_ul.find_all("a", href=re.compile(r"goDiv", re.I))) >= 2:
                nav_ul.decompose()
        cand = _extract_html_article_candidate(str(div_clone), f"{page_url}#{tid}", org_name, fallback_title=lbl)
        if cand:
            cands.append(cand)
    return cands if len(cands) >= 2 else []


def _collect_html_body_candidates(
    page_url: str,
    org_name: str,
    client: httpx.Client,
    max_posts: int = 10,
    source: dict[str, Any] | None = None,
) -> list[RegulationCandidate]:
    """단일 규정 페이지 또는 게시판 상세글에서 HTML 본문형 규정을 수집합니다."""
    out: list[RegulationCandidate] = []
    try:
        r = client.get(page_url, timeout=15.0)
        if r.status_code >= 400:
            if r.status_code >= 500:
                _record_partial_list_error(source, f"html_body HTTP {r.status_code} on {page_url}")
            return []
        final_u, html = _follow_html_redirects(r, client, max_hops=1)
    except Exception as exc:
        _record_partial_list_error(source, f"html_body {type(exc).__name__} on {page_url}")
        return []

    tabbed = _extract_tabbed_html_article_candidates(html, final_u, org_name)
    if tabbed:
        return tabbed

    direct = _extract_html_article_candidate(html, final_u, org_name)
    if direct:
        out.append(direct)
        return out

    soup = BeautifulSoup(html, "html.parser")
    base_host = urlsplit(final_u).netloc
    seen_u: set[str] = {final_u}
    detail_links: list[tuple[str, str]] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("javascript:", "#", "mailto:", "tel:")):
            continue
        txt = a.get_text(" ", strip=True)
        if not txt or len(txt) < 2 or len(txt) > 60:
            continue
        if not any(k in txt for k in ("규약", "정관", "규정", "규칙", "세칙", "지침")):
            continue
        full = urljoin(final_u, href)
        if full in seen_u or not _same_site_host(base_host, urlsplit(full).netloc):
            continue
        seen_u.add(full)
        detail_links.append((txt, full))
        if len(detail_links) >= max_posts:
            break

    for post_title, post_url in detail_links:
        try:
            pr = client.get(post_url, headers={"Referer": final_u}, timeout=12.0)
            if pr.status_code >= 400:
                if pr.status_code >= 500:
                    _record_partial_list_error(source, f"html_body HTTP {pr.status_code} on {post_url}")
                continue
            p_final, p_html = _follow_html_redirects(pr, client, max_hops=1)
            cand = _extract_html_article_candidate(p_html, p_final, org_name, fallback_title=post_title)
            if cand:
                out.append(cand)
        except Exception as exc:
            _record_partial_list_error(source, f"html_body {type(exc).__name__} on {post_url}")
            continue
    return out


def crawl_regional_auto(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """시·도체육회 및 시·도종목단체 범용 어댑터 (직링크 -> 게시판 상세 -> HTML 본문형 -> 홈페이지 메뉴 자동 탐색)."""
    max_files = _resolve_max_files(source)
    priority_keywords = source.get("priority_keywords", ["정관", "규약", "스포츠공정위원회", "규정"])
    target_urls: list[str] = []
    discovered_used = False

    if source.get("discover_from_homepage"):
        discovered_used = True
        seed_homepages = [source["url"], *list(source.get("fallback_urls") or [])]
        for hp in seed_homepages:
            found = discover_regulation_menu_urls(hp, client)
            if found:
                target_urls.extend(found)
                break
        if not target_urls:
            target_urls.append(source["url"])
    else:
        target_urls.append(source["url"])
        target_urls.extend(list(source.get("extra_urls") or []))

    def _collect_from_urls(urls: list[str]) -> list[RegulationCandidate]:
        collected: list[RegulationCandidate] = []
        seen_keys: set[str] = set()
        partial_errors: list[str] = []
        for target_url in urls:
            sub_src = {**source, "url": target_url, "max_files": max_files}
            sub_src.pop("_partial_list_error", None)
            cands: list[RegulationCandidate] = []
            url_errors: list[str] = []
            try:
                cands = crawl_generic_direct(sub_src, client)
            except Exception as exc:
                url_errors.append(f"direct {type(exc).__name__} on {target_url}")
                logger.debug("regional_auto direct 실패 (%s): %s", target_url, exc)
            sub_err = sub_src.pop("_partial_list_error", None)
            if sub_err:
                partial_errors.append(str(sub_err))
            if not cands:
                try:
                    cands = crawl_board_detail(sub_src, client)
                except Exception as exc:
                    url_errors.append(f"board_detail {type(exc).__name__} on {target_url}")
                    logger.debug("regional_auto board_detail 실패 (%s): %s", target_url, exc)
                sub_err = sub_src.pop("_partial_list_error", None)
                if sub_err:
                    partial_errors.append(str(sub_err))
            if not cands:
                try:
                    cands = _collect_html_body_candidates(target_url, source["org_name"], client, source=sub_src)
                except Exception as exc:
                    url_errors.append(f"html_body {type(exc).__name__} on {target_url}")
                    logger.debug("regional_auto html_body 실패 (%s): %s", target_url, exc)
                sub_err = sub_src.pop("_partial_list_error", None)
                if sub_err:
                    partial_errors.append(str(sub_err))
            if not cands and url_errors:
                partial_errors.append(url_errors[-1])
            for c in cands:
                k = _cand_key(c)
                if k not in seen_keys:
                    seen_keys.add(k)
                    collected.append(c)
        for err in partial_errors:
            _record_partial_list_error(source, err)
        return collected

    all_cands = _collect_from_urls(target_urls)

    if not all_cands and not discovered_used and source.get("homepage"):
        fallback_urls = discover_regulation_menu_urls(source["homepage"], client)
        fallback_urls = [u for u in fallback_urls if u not in target_urls]
        if fallback_urls:
            all_cands = _collect_from_urls(fallback_urls)

    return _select_prioritized(all_cands, priority_keywords, max_files)


def crawl_jnsports_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """전라남도체육회 전용 어댑터: fileDownload(filename, filenameOrg, f_path) -> POST /fileDownload.es."""
    max_files = _resolve_max_files(source)
    resp = client.get(source["url"], timeout=20.0)
    resp.raise_for_status()
    base_url = str(resp.url)
    soup = BeautifulSoup(_decode_html(resp), "html.parser")
    fn_re = re.compile(r"fileDownload\s*\(\s*'([^']+)'\s*,\s*'([^']+)'\s*,\s*'([^']+)'\s*\)")
    candidates: list[RegulationCandidate] = []
    seen: set[str] = set()
    for a in soup.find_all("a", onclick=True):
        m = fn_re.search(a.get("onclick") or "")
        if not m:
            continue
        fname, fname_org, f_path = m.group(1), m.group(2), m.group(3)
        key = f"{f_path}/{fname}"
        if key in seen:
            continue
        seen.add(key)
        tr = a.find_parent("tr")
        title = ""
        if tr:
            tds = tr.find_all("td")
            if len(tds) >= 2:
                title = tds[1].get_text(" ", strip=True)
        if not title:
            title = Path(fname_org.replace("+", " ")).stem
        date_str = extract_date_yyyymmdd(fname_org) or extract_date_yyyymmdd(fname) or extract_date_yyyymmdd(title)
        dl_url = urljoin(base_url, f"/fileDownload.es?f_path={quote(f_path, safe='/')}")
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=dl_url,
                referer=base_url,
                date_str=date_str,
                post_data={"filename": fname, "filenameOrg": fname_org},
            )
        )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["정관", "스포츠공정위원회", "회원종목단체", "규정"]),
        max_files,
    )


def crawl_spsa_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """서울특별시장애인체육회 전용 어댑터: /archive/regulations (?offset=N) + /images/sub/{code}.{ext} 폴백."""
    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    pages = _fetch_paginated_pages(source["url"], client, max_pages=max_pages, search_keywords=None, source=source)
    candidates: list[RegulationCandidate] = []
    seen_codes: set[str] = set()
    for page_url, html in pages:
        soup = BeautifulSoup(html, "html.parser")
        for tr in soup.select("table tr"):
            tds = tr.find_all("td")
            if len(tds) < 3:
                continue
            code = tds[0].get_text(" ", strip=True)
            title = tds[1].get_text(" ", strip=True)
            if not title or not re.search(r"[가-힣]{2,}", title):
                continue
            file_a = tr.find("a", href=re.compile(r"\.(?:pdf|hwp|hwpx)", re.I))
            raw_href = file_a["href"].strip() if file_a else ""
            ext_txt = tds[2].get_text(" ", strip=True).lower()
            ext = ".hwp" if "hwp" in ext_txt else ".pdf"
            if raw_href:
                m_ext = re.search(r"(\.(?:pdf|hwpx|hwp))$", raw_href.split("?", 1)[0], re.I)
                if m_ext:
                    ext = m_ext.group(1).lower()
            date_str = extract_date_yyyymmdd(tr.get_text(" ", strip=True))
            dedup_key = f"{code}|{title}"
            if dedup_key in seen_codes:
                continue
            seen_codes.add(dedup_key)
            chosen_url = urljoin(page_url, raw_href) if raw_href else ""
            if code.isdigit():
                code_url = urljoin(page_url, f"/images/sub/{code}{ext}")
                try:
                    hr = client.head(code_url, headers={"Referer": page_url}, timeout=10.0)
                    if hr.status_code < 400:
                        chosen_url = code_url
                except Exception:
                    pass
            if not chosen_url:
                continue
            candidates.append(
                RegulationCandidate(
                    org_name=source["org_name"],
                    title=title,
                    download_url=chosen_url,
                    referer=page_url,
                    date_str=date_str,
                    preferred_ext=ext,
                )
            )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["규약", "법제상벌위원회", "가맹단체", "규정"]),
        max_files,
    )


def crawl_cnsports_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """충청남도체육회 전용 어댑터: Accept: text/html로 HTML 수신 후 /home/contents/fileDownload/{idx}.do 수집."""
    max_files = _resolve_max_files(source)
    resp = client.get(
        source["url"],
        headers={"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"},
        timeout=20.0,
    )
    resp.raise_for_status()
    base_url = str(resp.url)
    html = _decode_html(resp)
    soup = BeautifulSoup(html, "html.parser")

    candidates: list[RegulationCandidate] = []
    seen_ids: set[str] = set()
    fn_re = re.compile(r"fileDown\s*\(\s*['\"]?(\d+)['\"]?\s*\)", re.I)
    for a in soup.find_all("a", href=True):
        href = a["href"].strip().strip('\\"\'')
        m = fn_re.search(href)
        if not m:
            continue
        fid = m.group(1)
        if fid in seen_ids:
            continue
        seen_ids.add(fid)
        tr = a.find_parent("tr")
        title = ""
        if tr:
            tds = tr.find_all("td")
            if tds:
                title = tds[0].get_text(" ", strip=True)
        if not title:
            title = f"충청남도체육회규정_{fid}"
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=urljoin(base_url, f"/home/contents/fileDownload/{fid}.do"),
                referer=base_url,
                date_str=extract_date_yyyymmdd(title),
            )
        )
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["정관", "스포츠공정위원회", "회원종목단체", "규정"]),
        max_files,
    )


def _extract_jbpsa_inline_candidates(
    html: str,
    page_url: str,
    org_name: str,
    file_prefix: str = "/board/file/management_regulation/",
) -> list[RegulationCandidate]:
    """전북특별자치도장애인체육회 게시판 HTML 내 인라인 JSON 객체에서 규정 파일 후보를 추출합니다."""
    cands: list[RegulationCandidate] = []
    seen_files: set[str] = set()
    for m in re.finditer(r'\{[^{}]*"boardNO"\s*:\s*\d+[^{}]*\}', html):
        try:
            obj = json.loads(m.group(0))
        except Exception:
            continue
        fname = str(obj.get("fileName") or "").strip()
        title = str(obj.get("title") or "").strip()
        if not fname or not title or fname in seen_files:
            continue
        seen_files.add(fname)
        orig_fn = str(obj.get("fileOrgName") or "").strip()
        col2 = str(obj.get("col_2_value") or "").strip()
        created = str(obj.get("createdate") or "").strip()
        date_str = (
            extract_date_yyyymmdd(col2)
            or extract_date_yyyymmdd(orig_fn)
            or extract_date_yyyymmdd(title)
            or extract_date_yyyymmdd(created)
        )
        dl_url = urljoin(page_url, f"{file_prefix}{fname}")
        cands.append(
            RegulationCandidate(
                org_name=org_name,
                title=title,
                download_url=dl_url,
                referer=page_url,
                date_str=date_str,
            )
        )
    return cands


def crawl_jbpsa_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """전북특별자치도장애인체육회 전용 어댑터: menuRedirect -> 카테고리/페이지별 인라인 JSON 규정 추출."""
    homepage = source.get("homepage") or source["url"]
    menu_type = str(source.get("menu_type") or "sub")
    menu_num = str(source.get("menu_number") or "32")
    redirect_url = urljoin(homepage, f"/menuRedirect.do?type={menu_type}&numberStr={menu_num}")
    resolved_url = source["url"]
    try:
        r = client.post(redirect_url, headers={"Referer": homepage, "X-Requested-With": "XMLHttpRequest"}, timeout=15.0)
        if r.status_code >= 500:
            _record_partial_list_error(source, f"jbpsa menuRedirect HTTP {r.status_code}")
        elif r.status_code < 400:
            body = r.text.strip()
            if body.startswith("OK|"):
                body = body[3:].strip()
            if body and not body.startswith("<"):
                resolved_url = urljoin(homepage, body)
    except Exception as exc:
        _record_partial_list_error(source, f"jbpsa menuRedirect {type(exc).__name__}")
        logger.debug("jbpsa menuRedirect 실패: %s", exc)

    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", DEFAULT_MAX_PAGES))
    candidates: list[RegulationCandidate] = []
    seen_urls: set[str] = set()
    try:
        first_pages = _fetch_paginated_pages(resolved_url, client, max_pages=max_pages, search_keywords=None, source=source)
        first_html = first_pages[0][1] if first_pages else ""
        m_prefix = re.search(r'"(/board/file/[^"/]+/)"', first_html)
        file_prefix = m_prefix.group(1) if m_prefix else "/board/file/management_regulation/"

        cat_ids: list[str] = []
        for m_cat in re.finditer(r"paraAdd\s*\(\s*this\s*,\s*'(\d+)'\s*\)", first_html):
            cid = m_cat.group(1)
            if cid not in cat_ids:
                cat_ids.append(cid)

        all_pages: list[tuple[str, str]] = list(first_pages)
        cur_cat = dict(parse_qsl(urlsplit(resolved_url).query)).get("category", "")
        for cid in cat_ids:
            if cid == cur_cat:
                continue
            cat_url = _set_query_param(resolved_url, "category", cid)
            cat_url = _set_query_param(cat_url, "page", "1")
            try:
                all_pages.extend(
                    _fetch_paginated_pages(cat_url, client, max_pages=max_pages, search_keywords=None, source=source)
                )
            except Exception as exc:
                _record_partial_list_error(source, f"jbpsa cat={cid} {type(exc).__name__}")

        for purl, phtml in all_pages:
            for c in _extract_jbpsa_inline_candidates(phtml, purl, source["org_name"], file_prefix=file_prefix):
                if c.download_url not in seen_urls:
                    seen_urls.add(c.download_url)
                    candidates.append(c)
    except Exception as exc:
        _record_partial_list_error(source, f"jbpsa inline {type(exc).__name__}")
        logger.debug("jbpsa 인라인 JSON 추출 실패: %s", exc)

    if candidates:
        return _select_prioritized(
            candidates,
            source.get("priority_keywords", ["규약", "법제상벌위원회", "가맹단체", "규정"]),
            max_files,
        )

    sub_src = {**source, "url": resolved_url, "discover_from_homepage": False}
    sub_src.pop("_partial_list_error", None)
    cands = crawl_regional_auto(sub_src, client)
    if sub_src.get("_partial_list_error"):
        _record_partial_list_error(source, str(sub_src["_partial_list_error"]))
    return cands


def crawl_gnsports_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """경상남도체육회 전용 어댑터: gfn_Download 정적 행 + 0060/0070 인라인 JS 배열 파싱 -> POST /home/download.do."""
    max_files = _resolve_max_files(source)
    urls = [source["url"], *list(source.get("extra_urls") or [])]
    dl_re = re.compile(
        r"""gfn_Download\s*\(\s*["']([^"']+)["']\s*,\s*["']([^"']+)["']\s*,\s*["']([^"']+)["']\s*,\s*["']([^"']+)["']\s*\)""",
        re.I,
    )
    js_row_re = re.compile(
        r"""'subject'\s*:\s*'([^']+)'[\s\S]{0,600}?'fileDir'\s*:\s*'([^']+)'[\s\S]{0,200}?'fileSystemName'\s*:\s*'([^']+)'[\s\S]{0,400}?'tIdx'\s*:\s*'([^']+)'""",
    )
    candidates: list[RegulationCandidate] = []
    seen: set[tuple[str, str]] = set()
    for page_url in urls:
        try:
            resp = client.get(page_url, timeout=20.0)
            if resp.status_code >= 500:
                _record_partial_list_error(source, f"gnsports HTTP {resp.status_code} on {page_url}")
                continue
            if resp.status_code >= 400:
                continue
            base_url = str(resp.url)
            html = _decode_html(resp)
            soup = BeautifulSoup(html, "html.parser")
            dl_url = urljoin(base_url, "/home/download.do")
            for a in soup.find_all("a", onclick=True):
                m = dl_re.search(a.get("onclick") or "")
                if not m:
                    continue
                bd_id, t_idx, file_dir, file_sys = (x.strip() for x in m.groups())
                if (t_idx, file_sys) in seen or "+" in t_idx:
                    continue
                seen.add((t_idx, file_sys))
                tr = a.find_parent("tr")
                title = ""
                if tr:
                    tds = tr.find_all("td")
                    if tds:
                        title = tds[0].get_text(" ", strip=True)
                if not title:
                    title = Path(file_sys).stem
                candidates.append(
                    RegulationCandidate(
                        org_name=source["org_name"],
                        title=title,
                        download_url=dl_url,
                        referer=base_url,
                        date_str=extract_date_yyyymmdd(title),
                        post_data={
                            "BD_ID": bd_id,
                            "T_IDX": t_idx,
                            "FILE_DIR": file_dir,
                            "FILE_SYSTEM_NAME": file_sys,
                        },
                    )
                )
            for m in js_row_re.finditer(html):
                subj, file_dir, file_sys, t_idx = (x.strip() for x in m.groups())
                if (t_idx, file_sys) in seen:
                    continue
                seen.add((t_idx, file_sys))
                candidates.append(
                    RegulationCandidate(
                        org_name=source["org_name"],
                        title=subj,
                        download_url=dl_url,
                        referer=base_url,
                        date_str=extract_date_yyyymmdd(subj),
                        post_data={
                            "BD_ID": "RULE",
                            "T_IDX": t_idx,
                            "FILE_DIR": file_dir,
                            "FILE_SYSTEM_NAME": file_sys,
                        },
                    )
                )
        except Exception as exc:
            _record_partial_list_error(source, f"gnsports {type(exc).__name__} on {page_url}")
            logger.debug("gnsports 수집 실패 (%s): %s", page_url, exc)
    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["정관", "스포츠공정위원회", "회원종목단체", "규정"]),
        max_files,
    )


def crawl_alio_org(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """공공기관 경영정보 공개시스템(ALIO) 내부규정(21110) 범용 어댑터.

    - POST /item/itemReportListSusi.json 페이지네이션으로 기관별 전체 내부규정 목록 조회
    - 각 항목 상세(/item/itemBoard{reportFormNo}.do)에서 최신 개정본 첨부파일(/download/rulefiledown.json?fileNo=...) 1건 선정
    """
    base_url = source["url"]
    params = dict(parse_qsl(urlsplit(base_url).query, keep_blank_values=True))
    apba_id = (params.get("apbaId") or source.get("apba_id") or "").strip()
    root_no = (params.get("reportFormRootNo") or source.get("report_form_root_no") or "21110").strip()
    if not apba_id:
        raise ValueError("alio_org 소스 URL에 apbaId 파라미터가 필요합니다")

    max_files = _resolve_max_files(source)
    max_pages = int(source.get("max_pages", 25))
    list_api = urljoin(base_url, "/item/itemReportListSusi.json")
    all_items: list[dict[str, Any]] = []
    seen_idx: set[str] = set()
    total_pages = max_pages

    for page in range(1, max_pages + 1):
        if page > total_pages:
            break
        try:
            resp = client.post(
                list_api,
                json={"apbaId": apba_id, "reportFormRootNo": root_no, "pageNo": page},
                headers={"Referer": base_url, "X-Requested-With": "XMLHttpRequest"},
                timeout=20.0,
            )
        except Exception as exc:
            if page == 1:
                raise
            _record_partial_list_error(source, f"alio list {type(exc).__name__} on page {page}")
            break
        if resp.status_code >= 500:
            _record_partial_list_error(source, f"alio list HTTP {resp.status_code} on page {page}")
            break
        if resp.status_code >= 400:
            break
        data = resp.json().get("data") or {}
        page_info = data.get("page") or {}
        if isinstance(page_info.get("totalPage"), int) and page_info["totalPage"] > 0:
            total_pages = min(max_pages, page_info["totalPage"])
        rows = data.get("result") or []
        if not rows:
            break
        for row in rows:
            idx_val = str(row.get("idx") or "").strip()
            if idx_val and idx_val not in seen_idx:
                seen_idx.add(idx_val)
                all_items.append(row)

    candidates: list[RegulationCandidate] = []
    file_no_re = re.compile(r"fileNo=(\d+)", re.I)

    for row in all_items:
        title = str(row.get("title") or "").strip()
        idx_val = str(row.get("idx") or "").strip()
        if not title or not idx_val:
            continue
        rform = str(row.get("reportFormNo") or root_no).strip()
        tname = str(row.get("tableName") or "COMM_RULE").strip()
        iname = str(row.get("idxName") or "RULE_NO").strip()
        btype = str(row.get("bidType") or "K1400").strip()
        detail_url = urljoin(
            base_url,
            f"/item/itemBoard{rform}.do?apbaId={quote(apba_id)}&nowcode={quote(rform)}"
            f"&reportFormNo={quote(rform)}&table_name={quote(tname)}&idx_name={quote(iname)}"
            f"&idx={quote(idx_val)}&reportGbn=N&bid_type={quote(btype)}",
        )
        try:
            dr = client.get(detail_url, headers={"Referer": base_url}, timeout=15.0)
        except Exception as exc:
            _record_partial_list_error(source, f"alio detail {type(exc).__name__} idx={idx_val}")
            continue
        if dr.status_code >= 500:
            _record_partial_list_error(source, f"alio detail HTTP {dr.status_code} idx={idx_val}")
            continue
        if dr.status_code >= 400:
            continue

        dsoup = BeautifulSoup(_decode_html(dr), "html.parser")
        file_links: list[tuple[str, int, str, str]] = []
        for a in dsoup.find_all("a", href=True):
            href = a["href"].strip()
            if "rulefiledown" not in href.lower():
                continue
            ltxt = " ".join(a.get_text(" ", strip=True).split())
            m_fno = file_no_re.search(href)
            fno = int(m_fno.group(1)) if m_fno else 0
            ldate = extract_date_yyyymmdd(ltxt) or ""
            file_links.append((ldate, fno, ltxt, urljoin(detail_url, href)))
        if not file_links:
            continue
        # 최신 개정본 1건 선택 (개정일 -> fileNo 내림차순)
        file_links.sort(key=lambda x: (x[0], x[1]))
        latest_date, _, _, dl_url = file_links[-1]
        row_date = (
            latest_date
            or extract_date_yyyymmdd(str(row.get("stDate") or ""))
            or extract_date_yyyymmdd(str(row.get("idate") or ""))
            or extract_date_yyyymmdd(title)
        )
        candidates.append(
            RegulationCandidate(
                org_name=source["org_name"],
                title=title,
                download_url=dl_url,
                referer=detail_url,
                date_str=row_date or None,
            )
        )

    return _select_prioritized(
        candidates,
        source.get("priority_keywords", ["정관", "조사", "징계", "인사", "규정"]),
        max_files,
    )


ADAPTERS = {
    "sports_or_kr": crawl_sports_or_kr,
    "kumdo_org": crawl_kumdo_org,
    "generic_direct": crawl_generic_direct,
    "board_detail": crawl_board_detail,
    "sports_portal_filedownload": crawl_sports_portal_filedownload,
    "kva_org": crawl_kva_org,
    "judo_org": crawl_judo_org,
    "gateball_org": crawl_gateball_org,
    "mangboard_org": crawl_mangboard_org,
    "esports_org": crawl_esports_org,
    "tennis_org": crawl_tennis_org,
    "yoga_api": crawl_yoga_api,
    "roller_api": crawl_roller_api,
    "parkgolf_api": crawl_parkgolf_api,
    "kua_api": crawl_kua_api,
    "imweb_board": crawl_imweb_board,
    "appcom_community": crawl_appcom_community,
    "badminton_org": crawl_badminton_org,
    "taekkyon_api": crawl_taekkyon_api,
    "archery_api": crawl_archery_api,
    "curling_api": crawl_curling_api,
    "kta_org": crawl_kta_org,
    "playwright_board": crawl_playwright_board,
    "regional_auto": crawl_regional_auto,
    "jnsports_org": crawl_jnsports_org,
    "spsa_org": crawl_spsa_org,
    "cnsports_org": crawl_cnsports_org,
    "jbpsa_org": crawl_jbpsa_org,
    "gnsports_org": crawl_gnsports_org,
    "alio_org": crawl_alio_org,
}


def load_state(state_path: Path = STATE_PATH) -> dict[str, Any]:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"updated_at": None, "files": {}}


def save_state(state: dict[str, Any], state_path: Path = STATE_PATH) -> None:
    """수집 상태를 임시 파일에 쓴 뒤 교체합니다 (중단돼도 기존 상태 파일이 깨지지 않음)."""
    state["updated_at"] = datetime.now().isoformat(timespec="seconds")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_name(f"{state_path.name}.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, state_path)


def _encode_url_cp949(url: str) -> str:
    """구형 ASP/IIS 서버를 위해 경로 및 쿼리의 한글을 CP949로 퍼센트 인코딩합니다."""
    parts = urlsplit(url)
    path = quote(unquote(parts.path), safe="/:@!$&'()*+,;=-._~", encoding="cp949", errors="ignore")
    query = quote(unquote(parts.query), safe="=&/:@!$()*+,;=-._~", encoding="cp949", errors="ignore")
    return urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def _decode_zip_member_name(name: str) -> str:
    """ZIP 내부 한글 파일명(CP949/UTF-8)을 안전하게 복원합니다."""
    try:
        raw = name.encode("cp437")
        for enc in ("utf-8", "cp949", "euc-kr"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
    except UnicodeEncodeError:
        pass
    return name


_RE_MEMBER_YEAR_MONTH = re.compile(r"((?:19|20)\d{2})\s*년도?\s*(\d{1,2})\s*월")


def _zip_member_date(member_name: str, zip_name: str, zip_date: str) -> str:
    """ZIP에 함께 든 판본별 시행일을 정합니다.

    '공시운영지침(2021년도 6월 개정).pdf'처럼 연·월만 적힌 이전 판본에 ZIP 전체의 시행일을 주면 현행판과 파일명이
    같아져 덮어쓰게 됩니다. ZIP과 이름이 같은 파일만 현행판으로 보고, 나머지는 파일명의 연·월 1일을 씁니다.
    """
    if exact := extract_date_yyyymmdd(member_name):
        return exact
    stem = Path(member_name).stem.strip()
    if stem == Path(zip_name or "").stem.strip():
        return zip_date
    m = _RE_MEMBER_YEAR_MONTH.search(stem)
    if m and 1 <= int(m.group(2)) <= 12:
        return f"{m.group(1)}{int(m.group(2)):02d}01"
    return zip_date


def _is_html_payload(data: bytes) -> bool:
    head = data[:256].lstrip().lower()
    return head.startswith((b"<!doctype", b"<html", b"<script", b"<meta", b"<?xml"))


def _strip_leading_php_warning(data: bytes) -> bytes:
    """서버 PHP 경고/Notice HTML이 바이너리(HWP/PDF/ZIP) 앞에 섞인 경우 선두 경고 블록을 제거합니다."""
    head = data[:2048]
    if not any(tok in head for tok in (b"A PHP Error was encountered", b"<b>Warning</b>", b"<b>Notice</b>")):
        return data
    offsets = [idx for magic in (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"%PDF", b"PK\x03\x04") if (idx := head.find(magic)) > 0]
    if offsets:
        return data[min(offsets):]
    return data


_VOLATILE_STATE_QUERY_KEYS = frozenset({"phpsessid", "jsessionid", "nonce", "_wpnonce", "kboard-file-download-nonce"})


# 그누보드 첨부 주소에 따라붙는 목록·검색 화면 정보. 같은 파일을 여러 번 받지 않도록 키에서 뺀다
_BOARD_LIST_QUERY_KEYS = frozenset({"sfl", "stx", "sop", "sst", "sod", "spt", "page"})


def _normalize_state_key_url(url: str) -> str:
    """일회성 보안 토큰(nonce 등) 쿼리 파라미터를 제거해 crawler_state 중복 키 생성을 방지합니다."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    is_board_download = parts.path.lower().endswith("/bbs/download.php")
    filtered = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if k.lower() not in _VOLATILE_STATE_QUERY_KEYS
        and not k.lower().endswith(("-nonce", "_nonce"))
        and not (is_board_download and k.lower() in _BOARD_LIST_QUERY_KEYS)
    ]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(filtered), parts.fragment))


def _request_limited(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    data: Any = None,
    max_bytes: int = MAX_FILE_SIZE_BYTES,
) -> httpx.Response:
    """본문을 상한까지만 읽습니다. 초과하면 전부 내려받지 않고 바로 중단합니다."""
    if not isinstance(client, httpx.Client):  # 테스트용 대역 클라이언트
        return client.post(url, data=data, headers=headers) if method == "POST" else client.get(url, headers=headers)
    with client.stream(method, url, headers=headers, data=data) as resp:
        body = bytearray()
        for part in resp.iter_bytes():
            body += part
            if len(body) > max_bytes:
                raise ValueError(f"파일 크기 상한 초과로 스킵 (> {max_bytes // (1024 * 1024)}MB)")
        # 첨부파일명이 한글(EUC-KR/UTF-8)인 헤더는 문자열로 넘기면 ASCII 인코딩 오류가 나므로 원시 바이트를 그대로 옮긴다
        out_headers = [
            (k, v)
            for k, v in resp.headers.raw
            if k.lower() not in (b"content-encoding", b"content-length", b"transfer-encoding")
        ]
        return httpx.Response(resp.status_code, headers=out_headers, content=bytes(body), request=resp.request)


_CODE_LIKE_STEM_RE = re.compile(r"(?=.*[_\-\d])(?:[A-Za-z0-9]{1,6}|\d+)(?:[_\-.](?:[A-Za-z0-9]{1,6}|\d+))*")


def _original_stem(orig_name: str) -> str:
    """원본 파일명에서 규정명으로 쓸 부분만 남깁니다. 'kd_rule_1_e'·'g_2025' 같은 코드형 이름이면 빈 문자열입니다."""
    stem = unicodedata.normalize("NFC", Path(orig_name).stem)
    if "+" in stem and " " not in stem:  # 폼 인코딩된 공백: '이사회+운영+규정'
        stem = re.sub(r"\+(?=[가-힣])|\+(?=(?:19|20)\d{6})|\+$", " ", stem)
    stem = re.sub(r"^\d+(?:-\d+)?\.\s*[-_]?", "", stem).strip()
    return "" if _CODE_LIKE_STEM_RE.fullmatch(stem) else stem


def _merge_duplicate_candidates(candidates: list[RegulationCandidate]) -> list[RegulationCandidate]:
    """같은 첨부를 가리키는 후보를 하나로 합칩니다.

    게시판 검색 화면은 검색어가 강조된 지점에서 제목이 잘리므로('수영등급제 지도자 검'), 가장 긴 제목을 남깁니다.
    """
    merged: dict[str, RegulationCandidate] = {}
    for idx, cand in enumerate(candidates):
        is_board_file = urlsplit(cand.download_url).path.lower().endswith("/bbs/download.php")
        key = _normalize_state_key_url(cand.download_url) if is_board_file and not cand.post_data else f"#{idx}"
        kept = merged.get(key)
        if kept is None:
            merged[key] = cand
        elif len(cand.title) > len(kept.title):
            merged[key] = replace(cand, date_str=cand.date_str or kept.date_str)
    return list(merged.values())


def download_candidate(
    cand: RegulationCandidate,
    client: httpx.Client,
    state: dict[str, Any],
    raw_docs_dir: Path = RAW_DOCS_DIR,
    state_lock: threading.Lock | None = None,
) -> CrawlResult:
    raw_docs_dir.mkdir(parents=True, exist_ok=True)
    norm_state_url = _normalize_state_key_url(cand.download_url)
    state_key = (
        f"{norm_state_url}#" + json.dumps(cand.post_data, sort_keys=True, ensure_ascii=False)
        if cand.post_data
        else norm_state_url
    )
    req_headers = {"Referer": cand.referer}
    if cand.extra_headers:
        req_headers.update(cand.extra_headers)
    try:
        is_html_doc = bool(cand.inline_html) or (cand.preferred_ext or "").lower() in (".html", ".htm")
        orig_name = ""
        last_mod_hdr = ""
        if cand.inline_html:
            content = cand.inline_html.encode("utf-8")
            ext = ".html"
        else:
            if cand.post_data:
                resp = _request_limited(client, "POST", cand.download_url, data=cand.post_data, headers=req_headers)
            else:
                resp = _request_limited(client, "GET", cand.download_url, headers=req_headers)
            content = resp.content
            if (not is_html_doc) and (not cand.post_data) and (resp.status_code >= 400 or len(content) < 200 or _is_html_payload(content)) and re.search(r"[가-힣]", unquote(cand.download_url)):
                cp949_url = _encode_url_cp949(cand.download_url)
                if cp949_url != cand.download_url:
                    resp2 = _request_limited(client, "GET", cp949_url, headers={"Referer": cand.referer})
                    if resp2.status_code < 400 and len(resp2.content) >= 200 and not _is_html_payload(resp2.content):
                        resp = resp2
                        content = resp2.content

            resp.raise_for_status()
            if not is_html_doc:
                content = _strip_leading_php_warning(content)
            if len(content) < 100 or (not is_html_doc and _is_html_payload(content)):
                raise ValueError(f"유효한 문서 바이너리가 아닙니다 (len={len(content)}, ct={resp.headers.get('content-type')})")
            if len(content) > MAX_FILE_SIZE_BYTES:
                raise ValueError(f"파일 크기 상한 초과로 스킵 ({len(content) // (1024 * 1024)}MB > {MAX_FILE_SIZE_BYTES // (1024 * 1024)}MB)")

            orig_name = decode_content_disposition_filename(resp.headers.get("content-disposition", ""))
            last_mod_hdr = resp.headers.get("last-modified", "")
            ext = ".html" if is_html_doc else detect_extension_from_bytes(content, orig_name or (cand.preferred_ext or ""))

        effective_date = (
            extract_date_yyyymmdd(orig_name)
            or cand.date_str
            or extract_date_yyyymmdd(cand.title)
        )
        if not effective_date and last_mod_hdr:
            try:
                dt = parsedate_to_datetime(last_mod_hdr)
                effective_date = dt.strftime("%Y%m%d")
            except Exception:
                pass
        if not effective_date:
            effective_date = "00000000"

        digest = sha256_bytes(content)

        # 일반 ZIP 압축 파일(HWPX 제외) 자동 해제
        if ext == ".bin" and content.startswith(b"PK\x03\x04"):
            extracted_files: list[str] = []
            written: dict[str, str] = {}
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if info.file_size > MAX_FILE_SIZE_BYTES:
                        logger.warning("ZIP 내부 파일이 크기 상한을 넘어 건너뜁니다: %s", info.filename)
                        continue
                    member_name = _decode_zip_member_name(info.filename)
                    if Path(member_name).name.startswith("._") or member_name.startswith("__MACOSX/"):  # macOS 압축 부속 파일
                        continue
                    member_bytes = zf.read(info)
                    m_ext = detect_extension_from_bytes(member_bytes, member_name)
                    if m_ext not in (".hwp", ".hwpx", ".pdf"):
                        continue
                    m_date = _zip_member_date(member_name, orig_name, effective_date)
                    m_title = Path(member_name).stem
                    m_filename = normalize_filename(cand.org_name, m_title, m_date, m_ext)
                    m_digest = sha256_bytes(member_bytes)
                    if written.setdefault(m_filename, m_digest) != m_digest:  # 같은 달에 두 번 개정된 판본 등
                        m_filename = f"{Path(m_filename).stem}_{m_digest[:6]}{m_ext}"
                        written[m_filename] = m_digest
                    (raw_docs_dir / m_filename).write_bytes(member_bytes)
                    if m_filename not in extracted_files:
                        extracted_files.append(m_filename)
            if not extracted_files:
                raise ValueError("ZIP 압축 파일 내부에 지원하는 규정 문서(.hwp/.hwpx/.pdf)가 없습니다.")
            rec = {
                "org_name": cand.org_name,
                "title": cand.title,
                "original_filename": orig_name,
                "saved_filename": ", ".join(extracted_files),
                "effective_date": effective_date,
                "ext": ".zip",
                "size_bytes": len(content),
                "sha256": digest,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            if state_lock:
                with state_lock:
                    state.setdefault("files", {})[state_key] = rec
            else:
                state.setdefault("files", {})[state_key] = rec
            logger.info("zip_extracted: %s -> %d개 문서 추출", cand.title, len(extracted_files))
            return CrawlResult(
                org_name=cand.org_name,
                title=cand.title,
                filename=extracted_files[0],
                filepath=raw_docs_dir / extracted_files[0],
                size_bytes=len(content),
                sha256=digest,
                status="downloaded",
                state_key=state_key,
            )

        if ext not in (".hwp", ".hwpx", ".pdf", ".html", ".htm"):
            raise ValueError(f"지원하지 않는 파일 포맷입니다 (ext={ext}, orig={orig_name})")

        eff_title = cand.title
        clean_eff = sanitize_token(eff_title)
        if (len(clean_eff) <= 3 or clean_eff in ("규정제", "규정개정", "제개정") or eff_title.strip() in GENERIC_SKIP_LABELS) and orig_name:
            eff_title = _original_stem(orig_name) or eff_title
        filename = normalize_filename(cand.org_name, eff_title, effective_date, ext)
        filepath = raw_docs_dir / filename

        def _check_and_resolve() -> tuple[dict[str, Any] | None, str, Path]:
            files_map = state.setdefault("files", {})
            prev_rec = files_map.get(state_key)
            if prev_rec and prev_rec.get("sha256") == digest and prev_rec.get("saved_filename"):
                prev_fp = raw_docs_dir / prev_rec["saved_filename"]
                # 빈 폴더에서 시작하면 다른 문서가 먼저 같은 이름을 차지할 수 있으므로 내용까지 확인한다
                if prev_fp.exists() and sha256_bytes(prev_fp.read_bytes()) == digest:
                    return prev_rec, prev_rec["saved_filename"], prev_fp
            # 서로 다른 state_key가 동일 파일명에 다른 바이너리를 쓰려는 경우 충돌 방지:
            # Content-Disposition 원본 파일명(orig_name)이 있으면 별도 규정명으로 저장해 병합·은폐 차단 (R02)
            fn = filename
            fp = filepath
            if fp.exists():
                existing_digest = sha256_bytes(fp.read_bytes())
                if existing_digest != digest:
                    if orig_name:
                        orig_stem = _original_stem(orig_name)  # 코드형 이름이면 게시판 제목에 해시를 붙여 저장
                        if orig_stem and len(sanitize_token(orig_stem)) >= 2:
                            alt_fn = normalize_filename(cand.org_name, orig_stem, effective_date, ext)
                            alt_fp = raw_docs_dir / alt_fn
                            if alt_fn != fn:
                                if not alt_fp.exists() or sha256_bytes(alt_fp.read_bytes()) == digest:
                                    return prev_rec, alt_fn, alt_fp
                                alt_fn = f"{alt_fp.stem}_{digest[:6]}{alt_fp.suffix}"
                                return prev_rec, alt_fn, raw_docs_dir / alt_fn
                    stem, sfx = fp.stem, fp.suffix
                    fn = f"{stem}_{digest[:6]}{sfx}"
                    fp = raw_docs_dir / fn
            return prev_rec, fn, fp

        with state_lock or contextlib.nullcontext():  # 이름을 정하고 쓰기까지 한 번에 해야 병렬 수집에서 서로 덮어쓰지 않는다
            prev, filename, filepath = _check_and_resolve()
            unchanged = bool(prev and prev.get("sha256") == digest and filepath.exists())
            if not unchanged:
                filepath.write_bytes(content)

        if unchanged:
            logger.debug("변경 없음(스킵): %s", filename)
            return CrawlResult(
                org_name=cand.org_name,
                title=cand.title,
                filename=filename,
                filepath=filepath,
                size_bytes=len(content),
                sha256=digest,
                status="skipped",
                state_key=state_key,
            )

        status = "updated" if prev else "downloaded"
        rec = {
            "org_name": cand.org_name,
            "title": cand.title,
            "original_filename": orig_name,
            "saved_filename": filename,
            "effective_date": effective_date,
            "ext": ext,
            "size_bytes": len(content),
            "sha256": digest,
            "updated_at": datetime.now().isoformat(timespec="seconds"),
        }
        if state_lock:
            with state_lock:
                state.setdefault("files", {})[state_key] = rec
        else:
            state.setdefault("files", {})[state_key] = rec
        logger.info("%s: %s (%d bytes)", status, filename, len(content))
        return CrawlResult(
            org_name=cand.org_name,
            title=cand.title,
            filename=filename,
            filepath=filepath,
            size_bytes=len(content),
            sha256=digest,
            status=status,
            state_key=state_key,
        )
    except Exception as exc:
        logger.error("다운로드 실패 (%s - %s): %s", cand.org_name, cand.title, exc)
        return CrawlResult(
            org_name=cand.org_name,
            title=cand.title,
            filename="",
            filepath=raw_docs_dir,
            size_bytes=0,
            sha256="",
            status="failed",
            error=str(exc),
            state_key=state_key,
        )


def _resolve_source_tls_verify(source: dict[str, Any]) -> bool | ssl.SSLContext:
    """소스별 TLS 인증서 검증 설정을 반환합니다 (verify_tls=False 또는 legacy_ssl=True 예외 지원)."""
    verify_flag = bool(source["verify_tls"]) if "verify_tls" in source else True
    if source.get("legacy_ssl"):
        ctx = ssl.create_default_context()
        ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
        if not verify_flag:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx
    return verify_flag


def _crawl_single_source(
    source: dict[str, Any],
    state: dict[str, Any],
    state_lock: threading.Lock,
    raw_docs_dir: Path,
) -> list[CrawlResult]:
    adapter_name = source.get("adapter")
    adapter = ADAPTERS.get(adapter_name)
    if not adapter:
        logger.warning("알 수 없는 어댑터: %s", adapter_name)
        return []
    verify_tls = _resolve_source_tls_verify(source)
    if not verify_tls:
        logger.warning(
            "TLS 인증서 검증 예외 적용 (%s): %s",
            source.get("org_name", "unknown"),
            source.get("verify_tls_reason", "explicit verify_tls=false"),
        )
    org_results: list[CrawlResult] = []
    with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=25.0, verify=verify_tls) as client:
        logger.info("수집 시작: %s (%s)", source["org_name"], source["url"])
        try:
            candidates = adapter(source, client)
        except Exception as exc:
            logger.error("목록 수집 실패 (%s): %s", source["org_name"], exc)
            return [
                CrawlResult(
                    org_name=source["org_name"],
                    title="(목록 조회 실패)",
                    filename="",
                    filepath=raw_docs_dir,
                    size_bytes=0,
                    sha256="",
                    status="failed",
                    error=str(exc),
                )
            ]
        logger.info("후보 %d건 선정 (%s)", len(candidates), source["org_name"])
        if not candidates:
            return [
                CrawlResult(
                    org_name=source["org_name"],
                    title="(다운로드 후보 없음)",
                    filename="",
                    filepath=raw_docs_dir,
                    size_bytes=0,
                    sha256="",
                    status="failed",
                    error="규정 다운로드 링크를 찾지 못했습니다",
                )
            ]
        partial_err = source.pop("_partial_list_error", None)
        if partial_err:
            org_results.append(
                CrawlResult(
                    org_name=source["org_name"],
                    title="(목록 부분 실패)",
                    filename="",
                    filepath=raw_docs_dir,
                    size_bytes=0,
                    sha256="",
                    status="failed",
                    error=str(partial_err),
                )
            )
        for cand in _merge_duplicate_candidates(candidates):
            org_results.append(download_candidate(cand, client, state, raw_docs_dir, state_lock=state_lock))
    return org_results


def run_crawler(
    sources_path: Path = SOURCES_PATH,
    raw_docs_dir: Path = RAW_DOCS_DIR,
    state_path: Path = STATE_PATH,
    max_workers: int = 8,
    include_regional: bool = True,
    include_regional_members: bool = True,
) -> list[CrawlResult]:
    config = json.loads(sources_path.read_text(encoding="utf-8"))
    all_sources = list(config.get("sources", []))
    if include_regional and sources_path == SOURCES_PATH and REGIONAL_SOURCES_PATH.exists():
        reg_cfg = json.loads(REGIONAL_SOURCES_PATH.read_text(encoding="utf-8"))
        all_sources.extend(reg_cfg.get("sources", []))
    if include_regional_members and sources_path == SOURCES_PATH and REGIONAL_MEMBER_SOURCES_PATH.exists():
        mem_cfg = json.loads(REGIONAL_MEMBER_SOURCES_PATH.read_text(encoding="utf-8"))
        all_sources.extend(mem_cfg.get("sources", []))
    state = load_state(state_path)
    state_lock = threading.Lock()
    enabled_sources = [s for s in all_sources if s.get("enabled", True)]
    results: list[CrawlResult] = []

    if max_workers > 1 and len(enabled_sources) > 1:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [
                pool.submit(_crawl_single_source, src, state, state_lock, raw_docs_dir)
                for src in enabled_sources
            ]
            for fut in concurrent.futures.as_completed(futs):
                results.extend(fut.result())
    else:
        for src in enabled_sources:
            results.extend(_crawl_single_source(src, state, state_lock, raw_docs_dir))

    _update_org_failures(state, enabled_sources, results)
    save_state(state, state_path)
    return results


def _update_org_failures(
    state: dict[str, Any],
    enabled_sources: list[dict[str, Any]],
    results: list[CrawlResult],
) -> None:
    """기관 단위 수집 실패 사유를 state['org_failures']에 영속화하고, 정상 수집된 기관은 해제합니다."""
    org_failures: dict[str, Any] = state.setdefault("org_failures", {})
    by_org: dict[str, list[CrawlResult]] = {}
    for r in results:
        by_org.setdefault(r.org_name, []).append(r)
    now_iso = datetime.now().isoformat(timespec="seconds")
    for src in enabled_sources:
        org_name = str(src.get("org_name") or "").strip()
        if not org_name:
            continue
        org_res = by_org.get(org_name, [])
        org_err = next(
            (
                r
                for r in org_res
                if r.status == "failed"
                and r.title in ("(목록 조회 실패)", "(다운로드 후보 없음)", "(목록 부분 실패)")
            ),
            None,
        )
        if org_err is not None:
            org_failures[org_name] = {
                "title": org_err.title,
                "error": org_err.error,
                "url": str(src.get("url") or ""),
                "adapter": str(src.get("adapter") or ""),
                "updated_at": now_iso,
            }
        elif any(r.status in ("downloaded", "updated", "skipped") for r in org_res):
            org_failures.pop(org_name, None)


def collect_failed_fallback_targets(
    crawl_results: list[CrawlResult],
    state_path: Path = STATE_PATH,
    intl_results: list[dict[str, Any]] | None = None,
    kpc_results: list[dict[str, Any]] | None = None,
) -> tuple[list[str], list[str]]:
    """다운로드·목록 수집 실패 결과를 기존 DB 폴백 복원 대상(파일명 목록, 단체명 목록)으로 매핑합니다."""
    state = load_state(state_path)
    files_map: dict[str, Any] = state.get("files", {})
    failed_files: list[str] = []
    failed_orgs: list[str] = []
    seen_files: set[str] = set()
    seen_orgs: set[str] = set()

    for r in crawl_results:
        if r.status != "failed":
            continue
        if r.title in ("(목록 조회 실패)", "(다운로드 후보 없음)", "(목록 부분 실패)"):
            if r.org_name and r.org_name not in seen_orgs:
                seen_orgs.add(r.org_name)
                failed_orgs.append(r.org_name)
            continue
        prev = files_map.get(r.state_key) if r.state_key else None
        if prev and prev.get("saved_filename"):
            for fn in str(prev["saved_filename"]).split(", "):
                fn_clean = fn.strip()
                if fn_clean and fn_clean not in seen_files:
                    seen_files.add(fn_clean)
                    failed_files.append(fn_clean)

    for item in (intl_results or []):
        if item.get("status") in ("failed", "error"):
            fn = str(item.get("file") or item.get("filename") or "").strip()
            if fn and fn not in seen_files:
                seen_files.add(fn)
                failed_files.append(fn)

    for item in (kpc_results or []):
        if item.get("status") in ("failed", "error"):
            item_title = str(item.get("title") or "").strip()
            item_org = str(item.get("org_name") or "").strip()
            if item_title in ("(목록 조회 실패)", "(다운로드 후보 없음)", "(목록 부분 실패)"):
                if item_org == "__KPC_ALL_MEMBERS__":
                    for rec in files_map.values():
                        org_v = str(rec.get("org_name") or "").strip()
                        if org_v and (
                            org_v.startswith("대한장애인")
                            or org_v in ("한국농아인스포츠연맹", "한국시각장애인스포츠연맹")
                        ):
                            if org_v not in seen_orgs:
                                seen_orgs.add(org_v)
                                failed_orgs.append(org_v)
                elif item_org and item_org not in seen_orgs:
                    seen_orgs.add(item_org)
                    failed_orgs.append(item_org)
                continue
            fn = str(item.get("file") or item.get("filename") or "").strip()
            if fn:
                if fn not in seen_files:
                    seen_files.add(fn)
                    failed_files.append(fn)
                continue
            sk = str(item.get("state_key") or "").strip()
            prev = files_map.get(sk) if sk else None
            if prev and prev.get("saved_filename"):
                for saved_fn in str(prev["saved_filename"]).split(", "):
                    fn_clean = saved_fn.strip()
                    if fn_clean and fn_clean not in seen_files:
                        seen_files.add(fn_clean)
                        failed_files.append(fn_clean)

    return failed_files, failed_orgs


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    res = run_crawler()
    for r in res:
        print(f"[{r.status}] {r.org_name} | {r.filename} ({r.size_bytes} bytes) {r.error or ''}")
