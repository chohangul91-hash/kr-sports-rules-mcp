"""SQLite + FTS5 규정 데이터베이스 구축기.

- parsed_json/*.json 파일을 읽어 db/sports_rules.db에 적재
- 공시·공고·안내·신청서·회의록 등 비규정 문서 자동 제외
- 'PDF'·'admin_...' 등 파일명이 깨진 실제 규정의 제목을 본문에서 자동 복원
- 동일 (org_name, doc_type) 그룹 중 최신 시행일(effective_date)에 is_latest=1 자동 태깅
- category(admin | game_rule | international_rule) 자동 분류
- FTS5 전문 검색 인덱스(articles_fts) 구축
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))


def _today_kst_yyyymmdd(as_of: str | None = None) -> str:
    if as_of and re.fullmatch(r"\d{8}", as_of.strip()):
        return as_of.strip()
    return datetime.now(KST).strftime("%Y%m%d")

logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
PARSED_JSON_DIR = BASE_DIR / "parsed_json"
DB_PATH = BASE_DIR / "db" / "sports_rules.db"

INTL_SOURCES_PATH = BASE_DIR / "db" / "intl_sources.json"

RE_INTL_ORG = re.compile(
    r"^(?:국제|세계|영국왕립)|\((?:FIBA|FIVB|ITTF|BWF|WorldAthletics|ITF|WorldArchery|FIE|IFAB|IHF|FIH|WorldRugby|WBSC|IIHF|WorldCurling|WSF|WPA|IJF|UWW|WorldBoxing|WT|FIK|IWUF|JJIF|IWF|UIPM|WorldAquatics|WorldRowing|WorldSailing|CMAS|IWWF|ISU|FIS|IBU|IBSF|WorldTriathlon|R&A|ISSF|UCI|FIG|FEI|IFSC|WorldSkate|IBF|ISTF|WDSF|IFBB|FAI|IPC|WorldParaAthletics|WPS|WPPO|WSPS|WorldBoccia|IBSA|IWBF|WWR|WorldParaVolley|WADA|FIL|ISA)\)"
)
RE_INTL_DOC = re.compile(
    r"국제경기규정|국제수영연맹|WDSF|LawsOf|Official.*Rules|TechnicalRules|RulesOfTennis|TargetArchery"
)
RE_GAME_RULE_DOC = re.compile(
    r"경기규칙|경기규정|대회규칙|경기운영요령|경기장공인|용기구|장비규칙|심판규칙|채점규칙"
)

# 공시·공고·안내·신청서·회의록 등 비규정 문서 필터 (조항 5개 미만 문서에만 적용)
NON_REG_STRONG_KW = (
    "경영공시", "일반현황", "예산집행내역", "예산결산총괄표", "세입세출결산서",
    "감사보고서", "재무제표", "운영성과표", "외부평가", "혁신평가", "징계처분결과", "징게처분결과",
    "징계제도운영현황", "회의록", "회의결과", "의사록", "이사회초록", "대의원총회초록",
    "채용공고", "입찰공고", "등록공고", "당선인공고", "일정공고", "모집공고", "통합공고문",
    "입사지원서", "자기소개서", "개인정보활용동의서", "개인정보수집이용", "서약서",
    "신청서", "지원서", "입관원서", "이적동의서", "취소요청서", "신고서", "등록서류일체",
    "요청방법", "인준동의요청", "참여제한확인서", "개최알림", "신청알림", "계획알림",
    "시험안내", "시험응시안내", "일정안내", "참가안내", "모집안내", "포상안내", "변경안내",
    "선정안내", "캠프안내", "교육안내", "장려금안내", "이용권안내", "동시신청안내",
    "챌린지안내", "검정안내", "안전매뉴얼안내", "강사모집", "심판변경", "어르신페스티벌",
    "강습회", "워크숍", "랭킹목록", "선수권대회", "AmateurLatin", "필기교재",
    "코드목록", "불소사용금지관련정보", "안전관리대책",
)
NON_REG_EXACT = frozenset({"보고서", "회의록", "경영공시", "제0차OOOO택견회선거관리위원회"})
RE_BROKEN_TITLE = re.compile(r"^(?:PDF|.+_PDF_\d{8}_[0-9a-f]+|admin_\d+)$", re.IGNORECASE)
RE_DATE_ONLY_LINE = re.compile(r"^[\d.\-\s/]+$")
RE_TITLE_SUFFIX = re.compile(r"(?:규정|정관|세칙|지침|규칙|내규|강령|요강|요령|매뉴얼|별지목록)$")


def is_non_regulation_doc(doc_type: str, article_count: int) -> bool:
    """경영공시·예산·감사보고서·공고·안내·신청서 등 비규정 문서를 판별합니다."""
    dt = doc_type.strip()
    if dt in NON_REG_EXACT:
        return True
    if article_count >= 5:
        return False
    return any(kw in dt for kw in NON_REG_STRONG_KW)


def _collapse_shadow_repeats(text: str) -> str:
    """PDF 그림자/볼드 중복 렌더링(예: '대대대...한한한...')을 단일 문자로 축약."""
    return re.sub(r"(.)\1{4,}", r"\1", text)


def recover_doc_title(org_name: str, doc_type: str, chunks: list[dict[str, Any]]) -> str:
    """'PDF' 또는 'admin_...'처럼 파일명이 깨진 실제 규정의 제목을 본문에서 복원합니다."""
    if not RE_BROKEN_TITLE.match(doc_type.strip()) or not chunks:
        return doc_type

    first = chunks[0]
    first_content = first.get("content", "") or ""
    lines = [
        _collapse_shadow_repeats(line.strip())
        for line in first_content.splitlines()
        if line.strip()
    ]

    if first.get("chunk_type") == "preamble":
        candidates: list[str] = []
        for line in lines[:5]:
            if RE_DATE_ONLY_LINE.match(line) or line.startswith("|") or "---|" in line:
                continue
            if line.startswith(("제정", "개정", "목 차", "목차", "(명칭개정")):
                break
            compact = re.sub(r"\s+", "", line)
            compact = re.sub(r"^(?:사단법인|재단법인)?", "", compact)
            compact = compact.strip("『』「」[]() ")
            if not compact or compact == org_name:
                continue
            if compact.startswith(org_name) and len(compact) > len(org_name):
                compact = compact[len(org_name):]
            candidates.append(compact)
            if RE_TITLE_SUFFIX.search(compact):
                break
        if candidates:
            merged = (
                "".join(candidates[:2])
                if (len(candidates) >= 2 and not RE_TITLE_SUFFIX.search(candidates[0]))
                else candidates[0]
            )
            if 2 <= len(merged) <= 45:
                return merged

    head_text = " ".join(
        f"{c.get('chapter', '')} {c.get('content', '')[:80]}" for c in chunks[:3]
    )
    if "근거 및 명칭" in head_text and "목적 및 지위" in head_text:
        return "정관"
    if "심판 임무" in head_text or "심판위원회" in head_text:
        return "심판규정"
    if "전국대회에 관한 권리" in head_text:
        return "전국대회운영규정"

    return doc_type


def classify_regulation_category(org_name: str, doc_type: str) -> str:
    """단체명과 규정명을 기반으로 admin / game_rule / international_rule 분류."""
    if RE_INTL_ORG.search(org_name) or RE_INTL_DOC.search(doc_type):
        return "international_rule"
    if RE_GAME_RULE_DOC.search(doc_type):
        return "game_rule"
    return "admin"


SCHEMA_SQL = """
DROP TABLE IF EXISTS articles_fts;
DROP TABLE IF EXISTS articles;
DROP TABLE IF EXISTS regulations;
DROP TABLE IF EXISTS db_meta;

CREATE TABLE db_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE regulations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    org_name TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    effective_date TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'admin',
    source_file TEXT NOT NULL UNIQUE,
    file_format TEXT NOT NULL,
    kordoc_converted INTEGER NOT NULL DEFAULT 0,
    article_count INTEGER NOT NULL DEFAULT 0,
    annex_count INTEGER NOT NULL DEFAULT 0,
    is_latest INTEGER NOT NULL DEFAULT 0,
    legacy_warning TEXT NOT NULL DEFAULT ''
);

CREATE TABLE articles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    regulation_id INTEGER NOT NULL REFERENCES regulations(id) ON DELETE CASCADE,
    org_name TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    effective_date TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'admin',
    is_latest INTEGER NOT NULL DEFAULT 0,
    legacy_warning TEXT NOT NULL DEFAULT '',
    chunk_type TEXT NOT NULL,
    article_num TEXT NOT NULL,
    article_title TEXT NOT NULL DEFAULT '',
    chapter TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    has_table INTEGER NOT NULL DEFAULT 0,
    evidence_id TEXT NOT NULL DEFAULT ''
);

CREATE INDEX idx_regulations_org_doc ON regulations(org_name, doc_type, effective_date);
CREATE INDEX idx_regulations_category ON regulations(category, is_latest);
CREATE INDEX idx_articles_org_doc ON articles(org_name, doc_type, is_latest);
CREATE INDEX idx_articles_category ON articles(category, is_latest);
CREATE INDEX idx_articles_num ON articles(article_num);

CREATE VIRTUAL TABLE articles_fts USING fts5(
    org_name,
    doc_type,
    article_num,
    article_title,
    content,
    content='articles',
    content_rowid='id',
    tokenize='unicode61'
);
"""


RE_HASH_SOURCE_FILE = re.compile(r"^([^_]+)_(.+)_(\d{8})_[0-9a-fA-F]{5,12}\.[^.]+$")
RE_KO_DATE = re.compile(r"(19\d{2}|20\d{2})\s*[.\-년/]\s*(\d{1,2})\s*[.\-월/]\s*(\d{1,2})")
_EN_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
RE_EN_DATE_DMY = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(19\d{2}|20\d{2})\b",
    re.IGNORECASE,
)
RE_EN_DATE_MY = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(19\d{2}|20\d{2})\b",
    re.IGNORECASE,
)


def _extract_dates_from_text(text: str, max_date: str | None = None) -> list[str]:
    """텍스트에서 유효한 YYYYMMDD 날짜 후보를 추출합니다."""
    effective_max = max_date or datetime.now().strftime("%Y%m%d")
    max_year = int(effective_max[:4])
    found: list[str] = []
    for y_s, m_s, d_s in RE_KO_DATE.findall(text):
        y, m, d = int(y_s), int(m_s), int(d_s)
        if 1990 <= y <= max_year and 1 <= m <= 12 and 1 <= d <= 31:
            cand = f"{y:04d}{m:02d}{d:02d}"
            if cand <= effective_max:
                found.append(cand)
    for d_s, mon_s, y_s in RE_EN_DATE_DMY.findall(text):
        y, m, d = int(y_s), _EN_MONTHS[mon_s.lower()], int(d_s)
        if 1990 <= y <= max_year and 1 <= d <= 31:
            cand = f"{y:04d}{m:02d}{d:02d}"
            if cand <= effective_max:
                found.append(cand)
    if not found:
        for mon_s, y_s in RE_EN_DATE_MY.findall(text):
            y, m = int(y_s), _EN_MONTHS[mon_s.lower()]
            if 1990 <= y <= max_year:
                cand = f"{y:04d}{m:02d}01"
                if cand <= effective_max:
                    found.append(cand)
    return found


def recover_doc_meta(
    org_name: str,
    doc_type: str,
    effective_date: str,
    source_file: str,
    chunks: list[dict[str, Any]],
) -> tuple[str, str]:
    """해시 접미사 파일명 정리 및 본문 부칙/개정일 기반 시행일 역추출."""
    clean_doc = doc_type
    clean_date = effective_date

    # 1) 파일명 끝 해시 접미사(단체명_규정명_YYYYMMDD_hash.ext) 복구
    m_hash = RE_HASH_SOURCE_FILE.match(source_file)
    if m_hash:
        if clean_date == "00000000":
            clean_date = m_hash.group(3)
        if clean_doc.startswith(f"{org_name}_") and m_hash.group(3) in clean_doc:
            clean_doc = m_hash.group(2)

    # 2) 시행일 미상(00000000) 또는 수집일 대체(당일/초기 수집일)인 경우 본문에서 실제 시행/개정일 역추출
    today_str = datetime.now().strftime("%Y%m%d")
    crawl_placeholder_dates = {"00000000", "20261213", today_str}
    if clean_date in crawl_placeholder_dates and chunks:
        addendum_texts = [c.get("content", "") for c in chunks if c.get("chunk_type") == "addendum"]
        scan_texts = addendum_texts if addendum_texts else [
            chunks[0].get("content", "")[:2000],
            chunks[-1].get("content", "")[-2000:] if len(chunks) > 1 else "",
        ]
        bound_date = today_str if clean_date == "00000000" else max(clean_date, today_str)
        all_dates: list[str] = []
        for t in scan_texts:
            all_dates.extend(_extract_dates_from_text(t, max_date=bound_date))
        if not all_dates and addendum_texts:
            all_dates.extend(_extract_dates_from_text(chunks[0].get("content", "")[:2000], max_date=bound_date))

        if all_dates:
            if clean_date != "00000000":
                if clean_date not in all_dates:
                    past = [d for d in all_dates if d < clean_date]
                    if past:
                        clean_date = max(past)
                    elif clean_date == "20261213":
                        clean_date = "00000000"
            else:
                clean_date = max(all_dates)
        elif clean_date == "20261213":
            clean_date = "00000000"

    return clean_doc, clean_date


RE_SOURCE_DOC_KEY = re.compile(r"^([^_]+)_(.+?)_\d{8}(?:_[0-9a-fA-F]{5,12})?\.[^.]+$")


def _fallback_checked_date(fallback_db_path: Path) -> str:
    """폴백 DB의 실제 마지막 확인일(db_meta.built_at 우선, 없으면 mtime KST YYYY-MM-DD)을 반환합니다."""
    try:
        fb = sqlite3.connect(f"file:{fallback_db_path}?mode=ro", uri=True)
        try:
            row = fb.execute("SELECT value FROM db_meta WHERE key = 'built_at' LIMIT 1").fetchone()
            if row and row[0] and re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(row[0]).strip()):
                return str(row[0]).strip()
        finally:
            fb.close()
    except sqlite3.Error:
        pass
    try:
        mtime = fallback_db_path.stat().st_mtime
        return datetime.fromtimestamp(mtime, tz=KST).strftime("%Y-%m-%d")
    except OSError:
        return datetime.now(KST).strftime("%Y-%m-%d")


def _with_fallback_notice(existing_warning: str, checked_date: str) -> str:
    """폴백으로 보존된 규정에 이전 자료 안내 문구를 덧붙입니다."""
    notice = f"이전 자료(마지막 확인: {checked_date}) — 최근 수집 실패로 기존 DB 자료를 유지했습니다."
    base = (existing_warning or "").strip()
    if not base:
        return notice
    if "이전 자료(마지막 확인:" in base:
        return base
    return f"{base} / {notice}"


def _copy_fallback_regulation(
    conn: sqlite3.Connection,
    fb: sqlite3.Connection,
    reg: sqlite3.Row,
    checked_date: str | None = None,
) -> bool:
    """기존 DB의 규정 1건과 조항을 신규 DB로 복사합니다. 같은 원본 파일이 이미 있으면 건너뜁니다."""
    reg_data = {k: reg[k] for k in reg.keys() if k != "id"}
    reg_data["is_latest"] = 0
    warn_val = str(reg_data.get("legacy_warning") or "")
    if checked_date:
        warn_val = _with_fallback_notice(warn_val, checked_date)
    reg_data["legacy_warning"] = warn_val
    cols = list(reg_data)
    cur = conn.execute(
        f"INSERT OR IGNORE INTO regulations ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
        [reg_data[c] for c in cols],
    )
    if cur.rowcount == 0:
        return False
    new_reg_id = cur.lastrowid
    for art in fb.execute("SELECT * FROM articles WHERE regulation_id = ? ORDER BY id ASC", [reg["id"]]):
        art_data = {k: art[k] for k in art.keys() if k != "id"}
        art_data.update(regulation_id=new_reg_id, is_latest=0, evidence_id="", legacy_warning=warn_val)
        art_cols = list(art_data)
        conn.execute(
            f"INSERT INTO articles ({', '.join(art_cols)}) VALUES ({', '.join('?' * len(art_cols))})",
            [art_data[c] for c in art_cols],
        )
    return True


def _open_fallback(fallback_db_path: Path) -> sqlite3.Connection:
    fb = sqlite3.connect(f"file:{fallback_db_path}?mode=ro", uri=True)
    fb.row_factory = sqlite3.Row
    return fb


def _merge_missing_orgs_from_fallback(
    conn: sqlite3.Connection,
    fallback_db_path: Path,
) -> list[str]:
    """신규 빌드에서 누락된 단체의 규정·조항을 기존 DB에서 보존 병합합니다."""
    if not fallback_db_path.exists():
        return []
    current_orgs = {
        r[0] for r in conn.execute("SELECT DISTINCT org_name FROM regulations").fetchall()
    }
    checked_date = _fallback_checked_date(fallback_db_path)
    fb = _open_fallback(fallback_db_path)
    preserved_orgs: list[str] = []
    try:
        for reg in fb.execute("SELECT * FROM regulations ORDER BY org_name ASC, id ASC").fetchall():
            org = reg["org_name"]
            if org in current_orgs:
                continue
            if _copy_fallback_regulation(conn, fb, reg, checked_date=checked_date) and org not in preserved_orgs:
                preserved_orgs.append(org)
    finally:
        fb.close()
    return preserved_orgs


def _merge_failed_regulations_from_fallback(
    conn: sqlite3.Connection,
    fallback_db_path: Path,
    failed_source_files: Iterable[str] = (),
    failed_orgs: Iterable[str] = (),
) -> list[str]:
    """수집·파싱에 실패했거나 본문이 비어 있는 규정을 기존 DB의 정상본으로 보존합니다.

    단체 홈페이지에서 실제로 내려간(폐지된) 규정까지 되살리지 않도록 실패 근거가 있는 규정·단체만 대상으로 합니다.
    """
    if not fallback_db_path.exists():
        return []
    target_files = set(failed_source_files)
    target_orgs = {o.strip() for o in failed_orgs if o and o.strip()}
    target_docs = {m.groups() for f in target_files if (m := RE_SOURCE_DOC_KEY.match(f))}
    empty_ids: dict[str, int] = {}
    for reg_id, org, doc_type, source_file in conn.execute(
        """
        SELECT id, org_name, doc_type, source_file FROM regulations r
        WHERE NOT EXISTS (SELECT 1 FROM articles a WHERE a.regulation_id = r.id)
        """
    ).fetchall():
        empty_ids[source_file] = reg_id
        target_files.add(source_file)
        target_docs.add((org, doc_type))
    if not target_files and not target_orgs:
        return []

    existing_docs = {
        (r[0], r[1]) for r in conn.execute("SELECT DISTINCT org_name, doc_type FROM regulations").fetchall()
    }
    checked_date = _fallback_checked_date(fallback_db_path)
    fb = _open_fallback(fallback_db_path)
    preserved: list[str] = []
    try:
        fb_regs = fb.execute(
            """
            SELECT * FROM regulations r
            WHERE EXISTS (SELECT 1 FROM articles a WHERE a.regulation_id = r.id)
            ORDER BY org_name ASC, id ASC
            """
        ).fetchall()
        for reg in fb_regs:
            source_file = reg["source_file"]
            doc_key = (reg["org_name"], reg["doc_type"])
            in_failed_org = reg["org_name"] in target_orgs and doc_key not in existing_docs
            if source_file not in target_files and doc_key not in target_docs and not in_failed_org:
                continue
            if source_file in empty_ids:
                conn.execute("DELETE FROM regulations WHERE id = ?", [empty_ids[source_file]])
            if _copy_fallback_regulation(conn, fb, reg, checked_date=checked_date):
                preserved.append(source_file)
    finally:
        fb.close()
    return preserved


def compute_evidence_id(
    org_name: str,
    doc_type: str,
    effective_date: str,
    article_num: str,
    content: str,
    dup_seq: int = 0,
) -> str:
    """조항의 판본·내용 기반 결정론적 16자 evidence_id를 계산합니다.

    행 번호(id)나 문서 내 순서를 포함하지 않아 앞 조항이 추가되어도 값이 유지됩니다.
    """
    payload = "\x1f".join(
        [org_name, doc_type, effective_date, article_num, content, str(dup_seq)]
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _assign_evidence_ids(conn: sqlite3.Connection) -> int:
    """articles 전체 행에 evidence_id를 일괄 부여하고 유일성 색인을 생성합니다."""
    rows = conn.execute(
        """
        SELECT id, org_name, doc_type, effective_date, article_num, content
        FROM articles
        ORDER BY id ASC
        """
    ).fetchall()
    seen_tuple: dict[tuple[str, str, str, str, str], int] = {}
    used_ids: set[str] = set()
    updates: list[tuple[str, int]] = []

    for row_id, org_name, doc_type, effective_date, article_num, content in rows:
        key = (org_name, doc_type, effective_date, article_num, content)
        dup_seq = seen_tuple.get(key, 0)
        seen_tuple[key] = dup_seq + 1
        ev_id = compute_evidence_id(org_name, doc_type, effective_date, article_num, content, dup_seq)
        if ev_id in used_ids:
            raise RuntimeError(
                f"evidence_id 중복 감지: {ev_id} (id={row_id}, org={org_name}, doc={doc_type}, num={article_num})"
            )
        used_ids.add(ev_id)
        updates.append((ev_id, row_id))

    conn.execute("DROP INDEX IF EXISTS idx_articles_evidence_id;")
    conn.executemany("UPDATE articles SET evidence_id = ? WHERE id = ?;", updates)
    conn.execute("CREATE UNIQUE INDEX idx_articles_evidence_id ON articles(evidence_id);")
    return len(updates)


def backfill_evidence_ids(db_path: Path = DB_PATH) -> int:
    """기존 DB의 원본 규정을 바꾸지 않고 evidence_id 열과 유일 색인만 채웁니다."""
    conn = sqlite3.connect(str(db_path))
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(articles)").fetchall()}
        if "evidence_id" not in cols:
            conn.execute("ALTER TABLE articles ADD COLUMN evidence_id TEXT NOT NULL DEFAULT '';")
        count = _assign_evidence_ids(conn)
        conn.commit()
        return count
    finally:
        conn.close()


def build_database(
    parsed_json_dir: Path = PARSED_JSON_DIR,
    db_path: Path = DB_PATH,
    fallback_db_path: Path | None = None,
    failed_source_files: Iterable[str] = (),
    failed_orgs: Iterable[str] = (),
    as_of: str | None = None,
) -> dict[str, Any]:
    """parsed_json 디렉터리의 모든 JSON을 읽어 SQLite(FTS5) DB를 재구축합니다."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    json_files = sorted(parsed_json_dir.glob("*.json"))

    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.executescript(SCHEMA_SQL)

        legacy_map: dict[tuple[str, str], str] = {}
        if INTL_SOURCES_PATH.exists():
            try:
                for item in json.loads(INTL_SOURCES_PATH.read_text(encoding="utf-8")):
                    if item.get("is_legacy_edition"):
                        note = item.get("legacy_note") or (
                            f"최신 개정판 공식 PDF가 없어 구버전({item.get('effective_date', '')[:4]}년판)이 수록되어 있습니다."
                        )
                        legacy_map[(item["org_name"], item["doc_type"])] = note
            except Exception:
                pass

        total_regs = 0
        total_chunks = 0
        skipped_non_reg = 0
        recovered_titles = 0
        recovered_dates = 0

        for jf in json_files:
            data = json.loads(jf.read_text(encoding="utf-8"))
            article_count = int(data.get("article_count", 0))
            raw_doc_type = data["doc_type"]
            if is_non_regulation_doc(raw_doc_type, article_count):
                skipped_non_reg += 1
                continue

            chunks = data.get("chunks", [])
            cleaned_doc, effective_date = recover_doc_meta(
                data["org_name"],
                raw_doc_type,
                data["effective_date"],
                data["source_file"],
                chunks,
            )
            if effective_date != data["effective_date"]:
                recovered_dates += 1
            doc_type = recover_doc_title(data["org_name"], cleaned_doc, chunks)
            if doc_type != raw_doc_type:
                recovered_titles += 1

            category = classify_regulation_category(data["org_name"], doc_type)
            legacy_warning = legacy_map.get((data["org_name"], doc_type), "")
            cur = conn.execute(
                """
                INSERT INTO regulations (
                    org_name, doc_type, effective_date, category, source_file,
                    file_format, kordoc_converted, article_count, annex_count, is_latest, legacy_warning
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    data["org_name"],
                    doc_type,
                    effective_date,
                    category,
                    data["source_file"],
                    data.get("file_format", ""),
                    1 if data.get("kordoc_converted") else 0,
                    article_count,
                    int(data.get("annex_count", 0)),
                    legacy_warning,
                ),
            )
            reg_id = cur.lastrowid
            total_regs += 1

            for chunk in chunks:
                raw_article_num = str(chunk.get("article_num", "")).translate(
                    str.maketrans("０１２３４５６７８９", "0123456789")
                )
                conn.execute(
                    """
                    INSERT INTO articles (
                        regulation_id, org_name, doc_type, effective_date, category, is_latest, legacy_warning,
                        chunk_type, article_num, article_title, chapter, content, has_table
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        reg_id,
                        data["org_name"],
                        doc_type,
                        effective_date,
                        category,
                        legacy_warning,
                        chunk.get("chunk_type", "article"),
                        raw_article_num,
                        chunk.get("article_title", ""),
                        chunk.get("chapter", ""),
                        chunk.get("content", ""),
                        1 if chunk.get("has_table") else 0,
                    ),
                )
                total_chunks += 1

        preserved_fallback_orgs: list[str] = []
        preserved_fallback_regs: list[str] = []
        if fallback_db_path and fallback_db_path.resolve() != db_path.resolve():
            preserved_fallback_orgs = _merge_missing_orgs_from_fallback(conn, fallback_db_path)
            if preserved_fallback_orgs:
                logger.warning(
                    "신규 크롤링에서 누락된 %d개 단체를 기존 DB에서 보존 병합했습니다: %s",
                    len(preserved_fallback_orgs),
                    ", ".join(preserved_fallback_orgs),
                )
            preserved_fallback_regs = _merge_failed_regulations_from_fallback(
                conn, fallback_db_path, failed_source_files, failed_orgs
            )
            if preserved_fallback_regs:
                logger.warning(
                    "수집·파싱 실패·빈 본문 규정 %d건을 기존 DB에서 보존 병합했습니다: %s",
                    len(preserved_fallback_regs),
                    ", ".join(preserved_fallback_regs),
                )

        # 동일 (org_name, doc_type) 중 본문 청크가 존재하고 이미 시행된(effective_date <= 기준일) 최신 판본을 우선 is_latest=1 태깅
        ref_date = _today_kst_yyyymmdd(as_of)
        conn.execute("UPDATE regulations SET is_latest = 0;")
        conn.execute(
            """
            UPDATE regulations
            SET is_latest = 1
            WHERE id IN (
                SELECT id FROM (
                    SELECT r.id,
                           ROW_NUMBER() OVER (
                               PARTITION BY r.org_name, r.doc_type
                               ORDER BY
                                   CASE WHEN EXISTS (SELECT 1 FROM articles a WHERE a.regulation_id = r.id) THEN 1 ELSE 0 END DESC,
                                   CASE WHEN r.effective_date != '00000000' AND r.effective_date <= ? THEN 1 ELSE 0 END DESC,
                                   r.effective_date DESC,
                                   r.article_count DESC,
                                   r.id DESC
                           ) AS rn
                    FROM regulations r
                )
                WHERE rn = 1
            );
            """,
            [ref_date],
        )

        conn.execute(
            """
            UPDATE articles
            SET is_latest = (
                SELECT is_latest FROM regulations WHERE regulations.id = articles.regulation_id
            );
            """
        )

        # 모든 규정(폴백 복사 포함) 적재 완료 후 evidence_id 일괄 부여 및 유일성 검증
        _assign_evidence_ids(conn)

        # 내용 기반 결정론적 db_version 계산 및 db_meta 저장 (R07)
        h_ver = hashlib.sha256()
        for row in conn.execute(
            "SELECT org_name, doc_type, effective_date, is_latest, legacy_warning FROM regulations ORDER BY org_name, doc_type, effective_date, id"
        ):
            h_ver.update(("\x1f".join(str(x) for x in row) + "\n").encode("utf-8"))
        for row in conn.execute(
            "SELECT evidence_id, is_latest FROM articles ORDER BY evidence_id ASC"
        ):
            h_ver.update(f"{row[0]}:{row[1]}\n".encode("utf-8"))
        db_version = h_ver.hexdigest()[:16]
        built_at = f"{ref_date[:4]}-{ref_date[4:6]}-{ref_date[6:8]}"
        conn.execute(
            "INSERT OR REPLACE INTO db_meta (key, value) VALUES ('db_version', ?)",
            [db_version],
        )
        conn.execute(
            "INSERT OR REPLACE INTO db_meta (key, value) VALUES ('built_at', ?)",
            [built_at],
        )

        # FTS5 인덱스 구축
        conn.execute("INSERT INTO articles_fts(articles_fts) VALUES('rebuild');")
        conn.commit()

        final_regs = conn.execute("SELECT COUNT(*) FROM regulations;").fetchone()[0]
        final_chunks = conn.execute("SELECT COUNT(*) FROM articles;").fetchone()[0]
        latest_count = conn.execute("SELECT COUNT(*) FROM regulations WHERE is_latest = 1;").fetchone()[0]
        cat_rows = conn.execute(
            "SELECT category, COUNT(*) FROM regulations WHERE is_latest = 1 GROUP BY category"
        ).fetchall()
        summary = {
            "db_path": str(db_path),
            "db_version": db_version,
            "regulations_count": final_regs,
            "latest_regulations_count": latest_count,
            "chunks_count": final_chunks,
            "skipped_non_regulation_count": skipped_non_reg,
            "recovered_title_count": recovered_titles,
            "recovered_date_count": recovered_dates,
            "preserved_fallback_orgs": preserved_fallback_orgs,
            "preserved_fallback_regulations": preserved_fallback_regs,
            "latest_by_category": dict(cat_rows),
        }
        logger.info(
            "DB 구축 완료: %s (규정 %d건, 최신 %d건, 총 청크 %d건, 비규정 제외 %d건, 제목 복원 %d건, 시행일 복구 %d건, 폴백 보존 %d단체, 분류=%s)",
            db_path,
            final_regs,
            latest_count,
            final_chunks,
            skipped_non_reg,
            recovered_titles,
            recovered_dates,
            len(preserved_fallback_orgs),
            dict(cat_rows),
        )
        return summary
    finally:
        conn.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    info = build_database()
    print(json.dumps(info, ensure_ascii=False, indent=2))
