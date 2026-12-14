"""국내 체육 종목단체 규정집 자동 수집기.

- 대상 사이트 HTML 구조 기반 어댑터(대한체육회, 대한검도회)
- Playwright 폴백 헬퍼 내장(JS 기반 게시판/다운로드 대응)
- 파일명 정규화: 단체명_규정명_시행일(YYYYMMDD).확장자
- SHA-256 해시 기반 변경 감지(db/crawler_state.json)
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import io
import json
import logging
import re
import threading
import unicodedata
import zipfile
from dataclasses import dataclass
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
STATE_PATH = BASE_DIR / "db" / "crawler_state.json"

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
    )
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
    cleaned = re.sub(r"\([^)]*\)|\[[^\]]*\]", "", text)
    cleaned = re.sub(r"^(?:\d+[.\s]+|공지\s*)", "", cleaned)
    cleaned = re.sub(r"[\\/:*?\"<>|·\s\-]+", "", cleaned)
    cleaned = re.sub(r"(?:다운로드|전문|일부개정|개정)+$", "", cleaned)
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
    r"^(?:page|pageindex|pageno|cpage|nowpage|curpage|pageid|pg|p|now_page|board_page|currentpage|page_no|startpage)$",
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
            if p.netloc != base_parts.netloc or p.path != base_parts.path:
                continue
            if any(k in full.lower() for k in ("wr_id=", "bmode=view", "mode=view", "vid=", "idx=", "view.", "detail")):
                continue
            qdict = dict(parse_qsl(p.query, keep_blank_values=True))
            pnum = None
            for k, v in qdict.items():
                if PAGINATION_PARAM_RE.match(k) and v.isdigit():
                    pnum = int(v)
                    break
            if pnum is not None and 2 <= pnum <= max_pages and full not in queued_urls:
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
        if search_keywords:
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
    r"(download\.php|filedown|down\.do|download\.asp|download\.cm|file_download|kboard_file_download|/download/|/common/download|/files/att/|/files/\d+|/exec/down|\.hwp|\.hwpx|\.pdf|atchfile)",
    re.I,
)
SKIP_IMAGE_EXT_PAT = re.compile(r"\.(?:jpg|jpeg|png|gif|svg|webp|bmp)(?:\?|$|&)", re.I)
POST_DETAIL_PAT = re.compile(
    r"(wr_id=|mode=view|nid=|vid=|view|detail|read|uid=|idx=|seq=|bmode=view|bmode=read|post_view|board_view|content_view|page_id=|board_no=|num=|article|com_board_idx=|task=view|content\.php\?no=|/rules/\d+|/boards/[^/]+/\d+|/about_\d+/\d+|/regulations/[0-9a-f-]{8,})",
    re.I,
)
ONCLICK_URL_PAT = re.compile(r"(?:location\.href|window\.open)\s*[\(=]\s*['\"]([^'\"]+)['\"]", re.I)
FILEDOWNLOAD_FN_PAT = re.compile(r"filedownload\s*\(\s*['\"]?(\d+)['\"]?\s*\)", re.I)
GENERIC_SKIP_LABELS = {
    "다운로드", "다운받기", "자세히보기", "바로보기", "download", "보기", "열기", "규정",
    "korean", "english", "한글", "pdf", "hwp", "hwpx", "file", "파일", "첨부파일",
}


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
    """<a> 태그의 href 및 <button>/<a>의 onclick에서 다운로드 URL 후보를 추출합니다."""
    items: list[tuple[Any, str]] = []
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if GENERIC_DL_PAT.search(href) and not SKIP_IMAGE_EXT_PAT.search(href):
            items.append((a, href))
    for el in soup.find_all(["button", "a"], onclick=True):
        oc = el.get("onclick") or ""
        m = ONCLICK_URL_PAT.search(oc)
        if m and GENERIC_DL_PAT.search(m.group(1)) and not SKIP_IMAGE_EXT_PAT.search(m.group(1)):
            items.append((el, m.group(1).strip()))
    return items


def _infer_title_and_date(a_tag: Any, href: str) -> tuple[str, str | None]:
    """다운로드 태그, 상위 행(tr/li/div), URL 파일명에서 규정 제목과 날짜를 추론합니다."""
    atxt = a_tag.get_text(" ", strip=True)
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
    direct_candidates = _extract_direct_candidates_from_html(html, base_url, org_name, priority_keywords, max_files)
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
                "wr_id=", "uid=", "idx=", "nid=", "vid=", "mode=view", "mod=document",
                "bmode=view", "com_board_idx=", "content.php?no=", "view", "detail",
            )
        )
        if not is_explicit_view and any(skip in hlow for skip in ("login", "member", "page=", "sca=", "sfl=", "write", "rss")):
            continue

        title = a.get_text(" ", strip=True)
        if not title or len(title) < 2 or not re.search(r"[가-힣]{2,}", title):
            continue
        if title in ("목록", "이전", "다음", "처음", "마지막", "더보기", "전체", "정관·규정", "관련규정", "규정"):
            continue
        seen_posts.add(full_post_url)

        row = a.find_parent("tr") or a.find_parent("li")
        row_text = row.get_text(" ", strip=True) if row else title
        date_str = extract_date_yyyymmdd(title) or extract_date_yyyymmdd(row_text)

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
        m_base = re.search(r"""['"](/common/download/\?[^'"]*id=)['"]""", html, re.I)
        dl_prefix = m_base.group(1) if m_base else "/common/download/?pos=rules&id="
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
        except Exception:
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


def crawl_taekkyon_api(source: dict[str, Any], client: httpx.Client) -> list[RegulationCandidate]:
    """대한택견회 JSON API 전용 어댑터: GET /resources.json."""
    base_url = source["url"]
    resp = client.get(urljoin(base_url, "/resources.json"), headers={"Referer": base_url})
    resp.raise_for_status()
    items = resp.json()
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
}


def load_state(state_path: Path = STATE_PATH) -> dict[str, Any]:
    if state_path.exists():
        return json.loads(state_path.read_text(encoding="utf-8"))
    return {"updated_at": None, "files": {}}


def save_state(state: dict[str, Any], state_path: Path = STATE_PATH) -> None:
    state["updated_at"] = datetime.now().isoformat(timespec="seconds")
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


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


def _is_html_payload(data: bytes) -> bool:
    head = data[:256].lstrip().lower()
    return head.startswith((b"<!doctype", b"<html", b"<script", b"<meta", b"<?xml"))


def download_candidate(
    cand: RegulationCandidate,
    client: httpx.Client,
    state: dict[str, Any],
    raw_docs_dir: Path = RAW_DOCS_DIR,
    state_lock: threading.Lock | None = None,
) -> CrawlResult:
    raw_docs_dir.mkdir(parents=True, exist_ok=True)
    state_key = (
        f"{cand.download_url}#" + json.dumps(cand.post_data, sort_keys=True, ensure_ascii=False)
        if cand.post_data
        else cand.download_url
    )
    req_headers = {"Referer": cand.referer}
    if cand.extra_headers:
        req_headers.update(cand.extra_headers)
    try:
        if cand.post_data:
            resp = client.post(cand.download_url, data=cand.post_data, headers=req_headers)
        else:
            resp = client.get(cand.download_url, headers=req_headers)
        content = resp.content
        if (not cand.post_data) and (resp.status_code >= 400 or len(content) < 200 or _is_html_payload(content)) and re.search(r"[가-힣]", unquote(cand.download_url)):
            cp949_url = _encode_url_cp949(cand.download_url)
            if cp949_url != cand.download_url:
                resp2 = client.get(cp949_url, headers={"Referer": cand.referer})
                if resp2.status_code < 400 and len(resp2.content) >= 200 and not _is_html_payload(resp2.content):
                    resp = resp2
                    content = resp2.content

        resp.raise_for_status()
        if len(content) < 100 or _is_html_payload(content):
            raise ValueError(f"유효한 문서 바이너리가 아닙니다 (len={len(content)}, ct={resp.headers.get('content-type')})")
        if len(content) > MAX_FILE_SIZE_BYTES:
            raise ValueError(f"파일 크기 상한 초과로 스킵 ({len(content) // (1024 * 1024)}MB > {MAX_FILE_SIZE_BYTES // (1024 * 1024)}MB)")

        orig_name = decode_content_disposition_filename(resp.headers.get("content-disposition", ""))
        ext = detect_extension_from_bytes(content, orig_name or (cand.preferred_ext or ""))

        effective_date = (
            extract_date_yyyymmdd(orig_name)
            or cand.date_str
            or extract_date_yyyymmdd(cand.title)
        )
        if not effective_date and resp.headers.get("last-modified"):
            try:
                dt = parsedate_to_datetime(resp.headers["last-modified"])
                effective_date = dt.strftime("%Y%m%d")
            except Exception:
                pass
        if not effective_date:
            effective_date = "00000000"

        digest = sha256_bytes(content)

        # 일반 ZIP 압축 파일(HWPX 제외) 자동 해제
        if ext == ".bin" and content.startswith(b"PK\x03\x04"):
            extracted_files: list[str] = []
            with zipfile.ZipFile(io.BytesIO(content)) as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    member_name = _decode_zip_member_name(info.filename)
                    member_bytes = zf.read(info)
                    m_ext = detect_extension_from_bytes(member_bytes, member_name)
                    if m_ext not in (".hwp", ".hwpx", ".pdf"):
                        continue
                    m_date = extract_date_yyyymmdd(member_name) or effective_date
                    m_title = Path(member_name).stem
                    m_filename = normalize_filename(cand.org_name, m_title, m_date, m_ext)
                    (raw_docs_dir / m_filename).write_bytes(member_bytes)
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

        if ext not in (".hwp", ".hwpx", ".pdf"):
            raise ValueError(f"지원하지 않는 파일 포맷입니다 (ext={ext}, orig={orig_name})")

        eff_title = cand.title
        clean_eff = sanitize_token(eff_title)
        if (len(clean_eff) <= 3 or clean_eff in ("규정제", "규정개정", "제개정") or eff_title.strip() in GENERIC_SKIP_LABELS) and orig_name:
            eff_title = unicodedata.normalize("NFC", Path(orig_name).stem)
            eff_title = re.sub(r"^\d+(?:-\d+)?\.\s*[-_]?", "", eff_title).strip() or eff_title
        filename = normalize_filename(cand.org_name, eff_title, effective_date, ext)
        filepath = raw_docs_dir / filename

        def _check_and_resolve() -> tuple[dict[str, Any] | None, str, Path]:
            files_map = state.setdefault("files", {})
            prev_rec = files_map.get(state_key)
            if prev_rec and prev_rec.get("sha256") == digest and prev_rec.get("saved_filename"):
                prev_fp = raw_docs_dir / prev_rec["saved_filename"]
                if prev_fp.exists():
                    return prev_rec, prev_rec["saved_filename"], prev_fp
            # 서로 다른 state_key가 동일 파일명에 다른 바이너리를 쓰려는 경우 충돌 방지:
            # Content-Disposition 원본 파일명(orig_name)이 있으면 별도 규정명으로 저장해 병합·은폐 차단 (R02)
            fn = filename
            fp = filepath
            if fp.exists():
                existing_digest = sha256_bytes(fp.read_bytes())
                if existing_digest != digest:
                    if orig_name:
                        orig_stem = unicodedata.normalize("NFC", Path(orig_name).stem)
                        orig_stem = re.sub(r"^\d+(?:-\d+)?\.\s*[-_]?", "", orig_stem).strip()
                        if len(sanitize_token(orig_stem)) >= 2:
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

        if state_lock:
            with state_lock:
                prev, filename, filepath = _check_and_resolve()
        else:
            prev, filename, filepath = _check_and_resolve()

        if prev and prev.get("sha256") == digest and filepath.exists():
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
        filepath.write_bytes(content)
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


def _resolve_source_tls_verify(source: dict[str, Any]) -> bool:
    """소스별 TLS 인증서 검증 여부를 반환합니다 (기본 True, 명시적 verify_tls=False만 예외)."""
    if "verify_tls" in source:
        return bool(source["verify_tls"])
    return True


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
        for cand in candidates:
            org_results.append(download_candidate(cand, client, state, raw_docs_dir, state_lock=state_lock))
    return org_results


def run_crawler(
    sources_path: Path = SOURCES_PATH,
    raw_docs_dir: Path = RAW_DOCS_DIR,
    state_path: Path = STATE_PATH,
    max_workers: int = 8,
) -> list[CrawlResult]:
    config = json.loads(sources_path.read_text(encoding="utf-8"))
    state = load_state(state_path)
    state_lock = threading.Lock()
    enabled_sources = [s for s in config.get("sources", []) if s.get("enabled", True)]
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

    save_state(state, state_path)
    return results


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
