"""대한장애인체육회(KPC) 본회 및 산하 가맹단체 공식 규정 자동 수집기.

- 본회 규정: https://psp.koreanpc.kr/api/psp/v1/nmbr/ioh/iohRuleList?service_cd=
  (관련법령/law.go.kr 외부 링크 제외, 규정관리시스템 HTML 전문 수집)
- 산하 가맹단체(34개):
  1) 단체 목록: https://psp.koreanpc.kr/api/psp/v1/nmbr/kikPwdbsAthInfoSidoHmpgPcndMbr?service_cd=
  2) 경영공시(Ⅰ-7. 정관 및 모든 규정):
     https://psp.koreanpc.kr/api/psp/v1/nmbr/selectKikMngmPblnt?search_grp_cd=<grp_cd>&pblnt_yr=<yr>&service_cd=
- 규정관리시스템 HTML 본문:
  lawPortalView.do / lawPortalGroupView.do -> <select id="p_sel"> 시행일 추출 +
  <iframe id="lawFullContent"> 본문 HTML 다운로드 -> raw_docs/{단체명}_{규정명}_{YYYYMMDD}.html 저장
- SHA-256 해시 기반 변경 감지(db/crawler_state.json)
"""

from __future__ import annotations

import concurrent.futures
import logging
import re
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from src.crawler import (
    DEFAULT_HEADERS,
    RAW_DOCS_DIR,
    STATE_PATH,
    extract_date_yyyymmdd,
    load_state,
    normalize_filename,
    save_state,
    sha256_bytes,
)

logger = logging.getLogger(__name__)

KPC_API_BASE = "https://psp.koreanpc.kr/api/psp/v1/nmbr"
KPC_LAW_PORTAL_BASE = "https://www.koreanpc.kr/service/law"
KPC_PBLNT_YEARS = ("2026", "2025", "2024")


@dataclass
class KpcRuleJob:
    org_name: str
    title: str
    portal_url: str
    hint_date: str | None = None


def _clean_org_name(name: str) -> str:
    """단체명 앞의 법인 표기('(사)' 등)와 불필요한 공백을 제거합니다."""
    cleaned = re.sub(r"^\s*\(사\)\s*", "", (name or "").strip())
    return re.sub(r"\s+", "", cleaned)


def _encode_portal_url(raw_url: str) -> str:
    """한글 lawname 쿼리 파라미터를 안전하게 UTF-8 퍼센트 인코딩하고 구 도메인을 보정합니다."""
    parts = urlsplit(raw_url.strip())
    scheme = parts.scheme or "https"
    netloc = parts.netloc
    if netloc.lower() == "rule.koreanpc.kr":
        scheme = "https"
        netloc = "www.koreanpc.kr"
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    encoded_query = urlencode(pairs, encoding="utf-8", quote_via=quote)
    encoded_path = quote(unquote(parts.path), safe="/:@!$&'()*+,;=-._~")
    return urlunsplit((scheme, netloc, encoded_path, encoded_query, ""))


def _collect_kpc_jobs_with_failures(
    client: httpx.Client,
) -> tuple[list[KpcRuleJob], list[dict[str, Any]]]:
    """대한장애인체육회 본회 및 산하 가맹단체 규정 수집 작업 목록과 목록 조회 실패 기록을 함께 반환합니다."""
    jobs: list[KpcRuleJob] = []
    list_failures: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    # 1) 대한장애인체육회 본회 규정 (IohRule)
    try:
        r_ioh = client.get(f"{KPC_API_BASE}/ioh/iohRuleList", params={"service_cd": ""})
        r_ioh.raise_for_status()
        ioh_data = r_ioh.json()
        for group in ioh_data.get("list") or []:
            se_nm = (group.get("rule_se_nm") or "").strip()
            if "관련법령" in se_nm:
                continue
            for item in group.get("items") or []:
                url_addr = (item.get("url_addr") or "").strip()
                rule_nm = (item.get("rule_nm") or "").strip()
                if not url_addr or not rule_nm or "law.go.kr" in url_addr.lower():
                    continue
                if url_addr.startswith("http"):
                    portal_url = url_addr
                elif url_addr.startswith("/service/law/"):
                    portal_url = urljoin("https://www.koreanpc.kr", url_addr)
                else:
                    portal_url = f"{KPC_LAW_PORTAL_BASE}/{url_addr.lstrip('/')}"
                enc_url = _encode_portal_url(portal_url)
                if enc_url in seen_urls:
                    continue
                seen_urls.add(enc_url)
                jobs.append(
                    KpcRuleJob(
                        org_name="대한장애인체육회",
                        title=rule_nm,
                        portal_url=enc_url,
                        hint_date=extract_date_yyyymmdd(item.get("rcnt_rvsn_day")),
                    )
                )
        logger.info("대한장애인체육회 본회 규정 %d건 수집 대상 확보", len(jobs))
    except Exception as exc:
        logger.error("본회 규정 목록 조회 실패: %s", exc)
        list_failures.append(
            {
                "org_name": "대한장애인체육회",
                "title": "(목록 조회 실패)",
                "file": "",
                "ext": "",
                "size": 0,
                "status": "failed",
                "error": f"iohRuleList 조회 실패: {exc}",
                "state_key": "",
            }
        )

    # 2) 산하 가맹단체 목록 조회 (34개 단체)
    member_orgs: list[tuple[str, str]] = []
    try:
        r_mbr = client.get(f"{KPC_API_BASE}/kikPwdbsAthInfoSidoHmpgPcndMbr", params={"service_cd": ""})
        r_mbr.raise_for_status()
        for org in r_mbr.json().get("list") or []:
            grp_cd = str(org.get("grp_cd") or "").strip()
            grp_nm = _clean_org_name(org.get("grp_nm") or "")
            if grp_cd and grp_nm:
                member_orgs.append((grp_cd, grp_nm))
        logger.info("가맹단체 %d개 목록 확보", len(member_orgs))
    except Exception as exc:
        logger.error("가맹단체 목록 조회 실패: %s", exc)
        list_failures.append(
            {
                "org_name": "__KPC_ALL_MEMBERS__",
                "title": "(목록 조회 실패)",
                "file": "",
                "ext": "",
                "size": 0,
                "status": "failed",
                "error": f"가맹단체 목록 조회 실패: {exc}",
                "state_key": "",
            }
        )

    # 3) 가맹단체별 경영공시(Ⅰ-7. 정관 및 모든 규정) 조회
    def _fetch_org_rules(item: tuple[str, str]) -> tuple[str, list[KpcRuleJob], str | None]:
        grp_cd, org_name = item
        org_jobs: list[KpcRuleJob] = []
        last_err: str | None = None
        any_http_ok = False
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=20.0, verify=True) as sub_client:
            for yr in KPC_PBLNT_YEARS:
                try:
                    rp = sub_client.get(
                        f"{KPC_API_BASE}/selectKikMngmPblnt",
                        params={"search_grp_cd": grp_cd, "pblnt_yr": yr, "service_cd": ""},
                    )
                    if rp.status_code >= 400:
                        last_err = f"HTTP {rp.status_code} ({yr})"
                        continue
                    any_http_ok = True
                    rule_list = rp.json().get("rule_list") or []
                    if not rule_list:
                        continue
                    for rule in rule_list:
                        raw_url = (rule.get("url") or "").strip()
                        if not raw_url or "law.go.kr" in raw_url.lower():
                            continue
                        qparams = dict(parse_qsl(urlsplit(raw_url).query))
                        lawname = (qparams.get("lawname") or "").strip()
                        if not lawname:
                            continue
                        org_jobs.append(
                            KpcRuleJob(
                                org_name=org_name,
                                title=lawname,
                                portal_url=_encode_portal_url(raw_url),
                                hint_date=None,
                            )
                        )
                    break
                except Exception as exc:
                    last_err = str(exc)
                    logger.debug("경영공시 조회 실패 (%s %s): %s", org_name, yr, exc)
                    continue
        if not org_jobs and not any_http_ok and last_err:
            return org_name, [], last_err
        return org_name, org_jobs, None

    if member_orgs:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            for org_name, org_jobs, org_err in pool.map(_fetch_org_rules, member_orgs):
                if org_err:
                    list_failures.append(
                        {
                            "org_name": org_name,
                            "title": "(목록 조회 실패)",
                            "file": "",
                            "ext": "",
                            "size": 0,
                            "status": "failed",
                            "error": f"경영공시 조회 실패: {org_err}",
                            "state_key": "",
                        }
                    )
                    continue
                for job in org_jobs:
                    if job.portal_url not in seen_urls:
                        seen_urls.add(job.portal_url)
                        jobs.append(job)

    return jobs, list_failures


def _collect_kpc_jobs(client: httpx.Client) -> list[KpcRuleJob]:
    """하위 호환 래퍼: 수집 대상 작업 목록만 반환합니다."""
    jobs, _ = _collect_kpc_jobs_with_failures(client)
    return jobs


def _extract_pdf_bytes(
    wrap_url: str,
    iframe_src: str,
    client: httpx.Client,
    viewer_html: str | None = None,
) -> bytes:
    """PDF.js 뷰어 또는 scontent03 iframe에서 실제 PDF 바이너리(/downloadPDF.do)를 내려받습니다."""
    q_iframe = dict(parse_qsl(urlsplit(iframe_src).query))
    q_wrap = dict(parse_qsl(urlsplit(wrap_url).query))
    law_seq = q_iframe.get("lawSeq") or q_wrap.get("seq") or q_wrap.get("lawSeq") or ""
    history_seq = q_iframe.get("historySeq") or q_wrap.get("historySeq") or "1"

    if (not law_seq) and viewer_html:
        m_law = re.search(r"lawSeq\s*=\s*['\"](\d+)['\"]", viewer_html)
        m_hist = re.search(r"seqHistory\s*=\s*['\"](\d+)['\"]", viewer_html)
        if m_law:
            law_seq = m_law.group(1)
        if m_hist:
            history_seq = m_hist.group(1)

    if not law_seq:
        raise ValueError("PDF 다운로드용 lawSeq 파라미터를 찾지 못했습니다")

    pdf_url = urljoin(wrap_url, f"/downloadPDF.do?historySeq={history_seq}&lawSeq={law_seq}")
    r_pdf = client.get(pdf_url, headers={"Referer": wrap_url})
    r_pdf.raise_for_status()
    pdf_bytes = r_pdf.content
    if not pdf_bytes.startswith(b"%PDF") or len(pdf_bytes) < 500:
        raise ValueError(f"유효한 PDF 바이너리가 아닙니다 (len={len(pdf_bytes)}, head={pdf_bytes[:12]!r})")
    return pdf_bytes


def _fetch_law_portal_doc(job: KpcRuleJob, client: httpx.Client) -> tuple[bytes, str, str]:
    """규정관리시스템 래퍼 페이지에서 시행일과 본문(HTML 또는 PDF)을 추출합니다."""
    candidate_urls = [job.portal_url]
    if "%3F" in job.portal_url or "%3f" in job.portal_url:
        for dot in ("ㆍ", "·"):
            candidate_urls.append(re.sub(r"%3[fF]", quote(dot), job.portal_url))

    soup = None
    wrap_url = job.portal_url
    wrap_text = ""
    iframe = None
    for url in candidate_urls:
        r_wrap = client.get(url, headers={"Referer": "https://www.koreanpc.kr/"})
        r_wrap.raise_for_status()
        wrap_url = str(r_wrap.url)
        wrap_text = r_wrap.text
        soup = BeautifulSoup(wrap_text, "html.parser")
        iframe = (
            soup.find("iframe", id="lawFullContent")
            or soup.find("iframe", attrs={"name": "lawFullContent"})
            or soup.find("iframe", attrs={"name": "scontent03"})
            or soup.find("iframe", src=re.compile(r"lawFullScreenContent\.do", re.I))
        )
        if iframe and iframe.get("src"):
            break

    if not soup or not iframe or not iframe.get("src"):
        raise ValueError("규정 본문 iframe(lawFullContent/scontent03)을 찾지 못했습니다")

    # 1) 시행일 추출 (<select id="p_sel"> 선택 옵션 우선)
    effective_date = job.hint_date
    sel = soup.find("select", id="p_sel")
    if sel:
        opt = sel.find("option", selected=True) or sel.find("option")
        if opt:
            parsed_date = extract_date_yyyymmdd(opt.get_text(" ", strip=True))
            if parsed_date:
                effective_date = parsed_date

    iframe_src = iframe["src"].strip().rstrip("#")
    iframe_name = (iframe.get("name") or "").lower()

    # 2) PDF 뷰어(scontent03 / pdfPage / PDF보기)인 경우 /downloadPDF.do로 원본 PDF 다운로드
    if iframe_name == "scontent03" or "pdfpage=" in iframe_src.lower() or "PDF보기" in wrap_text:
        pdf_bytes = _extract_pdf_bytes(wrap_url, iframe_src, client)
        if not effective_date:
            effective_date = extract_date_yyyymmdd(job.title) or "00000000"
        return pdf_bytes, effective_date, ".pdf"

    # 3) HTML 본문 iframe 다운로드
    content_url = urljoin(wrap_url, iframe_src)
    r_body = client.get(content_url, headers={"Referer": wrap_url})
    r_body.raise_for_status()
    if r_body.content.startswith(b"%PDF"):
        if not effective_date:
            effective_date = extract_date_yyyymmdd(job.title) or "00000000"
        return r_body.content, effective_date, ".pdf"

    if "/pdfjs/" in r_body.text:
        pdf_bytes = _extract_pdf_bytes(wrap_url, iframe_src, client, viewer_html=r_body.text)
        if not effective_date:
            effective_date = extract_date_yyyymmdd(job.title) or "00000000"
        return pdf_bytes, effective_date, ".pdf"

    body_bytes = r_body.content
    if len(body_bytes) < 150:
        raise ValueError(f"본문 HTML이 너무 짧습니다 (len={len(body_bytes)})")

    if not effective_date:
        effective_date = extract_date_yyyymmdd(r_body.text[:3000]) or "00000000"

    return body_bytes, effective_date, ".html"


def _save_kpc_doc(
    job: KpcRuleJob,
    state: dict[str, Any],
    state_lock: threading.Lock,
    raw_docs_dir: Path,
) -> dict[str, Any]:
    state_key = job.portal_url
    try:
        with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=25.0, verify=True) as client:
            body_bytes, effective_date, ext = _fetch_law_portal_doc(job, client)

        digest = sha256_bytes(body_bytes)
        filename = normalize_filename(job.org_name, job.title, effective_date, ext)
        filepath = raw_docs_dir / filename

        with state_lock:
            files_map = state.setdefault("files", {})
            prev = files_map.get(state_key)
            if prev and prev.get("sha256") == digest and prev.get("saved_filename"):
                prev_fp = raw_docs_dir / prev["saved_filename"]
                if prev_fp.exists() and sha256_bytes(prev_fp.read_bytes()) == digest:  # 다른 문서가 같은 이름을 쓸 수 있다
                    return {
                        "org_name": job.org_name,
                        "title": job.title,
                        "file": prev["saved_filename"],
                        "ext": ext,
                        "size": len(body_bytes),
                        "status": "skipped",
                    }
            if filepath.exists() and sha256_bytes(filepath.read_bytes()) != digest:
                filename = f"{filepath.stem}_{digest[:6]}{filepath.suffix}"
                filepath = raw_docs_dir / filename

            filepath.write_bytes(body_bytes)
            status = "updated" if prev else "downloaded"
            files_map[state_key] = {
                "org_name": job.org_name,
                "title": job.title,
                "original_filename": f"{job.title}{ext}",
                "saved_filename": filename,
                "effective_date": effective_date,
                "ext": ext,
                "size_bytes": len(body_bytes),
                "sha256": digest,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }

        return {
            "org_name": job.org_name,
            "title": job.title,
            "file": filename,
            "ext": ext,
            "size": len(body_bytes),
            "status": status,
            "state_key": state_key,
        }
    except Exception as exc:
        logger.warning("KPC 수집 실패 (%s - %s): %s", job.org_name, job.title, exc)
        return {
            "org_name": job.org_name,
            "title": job.title,
            "file": "",
            "ext": "",
            "size": 0,
            "status": "failed",
            "error": str(exc),
            "state_key": state_key,
        }


def crawl_kpc_rules(
    raw_docs_dir: Path = RAW_DOCS_DIR,
    state_path: Path = STATE_PATH,
    max_workers: int = 8,
    only_orgs: set[str] | None = None,
) -> list[dict[str, Any]]:
    """대한장애인체육회 본회 및 산하 가맹단체 규정을 병렬 수집합니다. only_orgs를 주면 그 단체만 받습니다."""
    raw_docs_dir.mkdir(parents=True, exist_ok=True)
    state = load_state(state_path)
    state_lock = threading.Lock()

    with httpx.Client(headers=DEFAULT_HEADERS, follow_redirects=True, timeout=25.0, verify=True) as client:
        jobs, list_failures = _collect_kpc_jobs_with_failures(client)
    if only_orgs is not None:
        jobs = [j for j in jobs if j.org_name in only_orgs]
        list_failures = [f for f in list_failures if f["org_name"] in only_orgs or f["org_name"] == "__KPC_ALL_MEMBERS__"]

    logger.info("KPC 전체 수집 대상: %d건 (목록 장애 %d건)", len(jobs), len(list_failures))
    results: list[dict[str, Any]] = list(list_failures)
    try:
        if jobs:
            with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
                futs = [pool.submit(_save_kpc_doc, job, state, state_lock, raw_docs_dir) for job in jobs]
                for idx, fut in enumerate(concurrent.futures.as_completed(futs), 1):
                    results.append(fut.result())
                    if idx % 50 == 0 or idx == len(jobs):
                        ok_now = sum(1 for r in results if r["status"] != "failed")
                        logger.info("진행률: %d/%d (성공 %d, 실패 %d)", idx, len(jobs), ok_now, idx - ok_now)
    finally:
        save_state(state, state_path)
    return results


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    res = crawl_kpc_rules()
    by_org: dict[str, int] = {}
    ok = 0
    failed = 0
    html_cnt = 0
    pdf_cnt = 0
    for r in res:
        if r["status"] in ("downloaded", "updated", "skipped"):
            ok += 1
            by_org[r["org_name"]] = by_org.get(r["org_name"], 0) + 1
            if r.get("ext") == ".pdf":
                pdf_cnt += 1
            else:
                html_cnt += 1
        else:
            failed += 1
    print(f"KPC 수집 완료: 성공 {ok}건 (HTML {html_cnt} / PDF {pdf_cnt}) / 실패 {failed}건 / 단체 {len(by_org)}개")
    for org, cnt in sorted(by_org.items()):
        print(f"  - {org}: {cnt}건")
