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
import unicodedata
import urllib.parse
from collections.abc import Collection, Iterable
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
SOURCES_PATH = BASE_DIR / "db" / "sources.json"
REGIONAL_SOURCES_PATH = BASE_DIR / "db" / "regional_sources.json"
REGIONAL_MEMBER_SOURCES_PATH = BASE_DIR / "db" / "regional_member_sources.json"
CRAWLER_STATE_PATH = BASE_DIR / "db" / "crawler_state.json"

RE_INTL_ORG = re.compile(
    r"^(?:국제|세계|영국왕립)|\((?:FIBA|FIVB|ITTF|BWF|WorldAthletics|ITF|WorldArchery|FIE|IFAB|IHF|FIH|WorldRugby|WBSC|IIHF|WorldCurling|WSF|WPA|IJF|UWW|WorldBoxing|WT|FIK|IWUF|JJIF|IWF|UIPM|WorldAquatics|WorldRowing|WorldSailing|CMAS|IWWF|ISU|FIS|IBU|IBSF|WorldTriathlon|R&A|ISSF|UCI|FIG|FEI|IFSC|WorldSkate|IBF|ISTF|WDSF|IFBB|FAI|IPC|WorldParaAthletics|WPS|WPPO|WSPS|WorldBoccia|IBSA|IWBF|WWR|WorldParaVolley|WADA|FIL|ISA)\)"
)
RE_INTL_DOC = re.compile(
    r"국제경기규정|국제수영연맹|WDSF|LawsOf|Official.*Rules|TechnicalRules|RulesOfTennis|TargetArchery"
)
RE_GAME_RULE_DOC = re.compile(
    r"경기규칙|경기규정|대회규칙|경기운영요령|경기장공인|용기구|장비규칙|심판규칙|채점규칙"
)

# 조문 수와 무관하게 명백히 규정이 아닌 공지·대회결과·서식·교재·안내문
NON_REG_UNCONDITIONAL_KW = (
    "대회종료", "대회결과", "개최요강", "대회요강", "대진표", "경기일정",
    "기권확인서", "사업계획안", "이사회결과", "총회결과건",
    "필기교재", "필기예상문제", "자료요구서", "일자리창출사업",
    "후보자공모안내", "후보자추천안내", "참가신청안내", "등록절차안내",
    "협조요청사항안내", "유예안내", "공식적안내", "수정안내",
    "결과보고안내", "양식안내", "개인정보처리방침", "기본동작",
    "설명자료", "교육자료", "사례집",
    "별지목록", "규정집목록", "올림픽스포츠를향한도전!",
)
RE_FORM_ONLY_HEAD = re.compile(
    r"^\s*(?:\[\s*별지\s*제?\s*\d+호\s*서식\s*\]|\[\s*별첨\s*\d+\s*\]|\(대회명\)\s*단체전\s*대진표)"
)
RE_REDLINE_TABLE_HEAD = re.compile(r"\|\s*현\s*행\s*\|\s*개\s*정\s*안\s*\|")
# 공시·공고·안내·신청서·회의록 등 비규정 문서 필터 (조항 5개 미만 문서에만 적용)
NON_REG_STRONG_KW = (
    "경영공시", "일반현황", "예산집행내역", "예산결산총괄표", "세입세출결산서",
    "감사보고서", "재무제표", "운영성과표", "외부평가", "혁신평가", "징계처분결과", "징게처분결과",
    "징계제도운영현황", "회의록", "회의결과", "의사록", "이사회초록", "대의원총회초록",
    "채용공고", "입찰공고", "등록공고", "당선인공고", "일정공고", "모집공고", "통합공고문", "선거공고",
    "입사지원서", "자기소개서", "개인정보활용동의서", "개인정보수집이용", "서약서",
    "신청서", "지원서", "입관원서", "이적동의서", "취소요청서", "신고서", "등록서류일체",
    "요청방법", "인준동의요청", "참여제한확인서", "확인서", "제출서류", "개최알림", "신청알림", "계획알림", "수정알림",
    "시험안내", "시험응시안내", "일정안내", "참가안내", "모집안내", "포상안내", "변경안내",
    "선정안내", "캠프안내", "교육안내", "장려금안내", "이용권안내", "동시신청안내",
    "챌린지안내", "검정안내", "안전매뉴얼안내", "공모안내", "추천안내", "개정안내",
    "수상자선정결과", "지원사업안내",
    "강사모집", "심판변경", "어르신페스티벌",
    "강습회", "워크숍", "랭킹목록", "선수권대회", "AmateurLatin", "필기교재",
    "코드목록", "불소사용금지관련정보", "안전관리대책", "설명자료", "교육자료", "사례집",
    "배치지원계획", "확약서", "대회개요", "시간표",
)
NON_REG_ALWAYS_KW = ("신구조문대비표", "대조표")
# 게시글 제목만으로 규정이 아님이 분명한 결산서·모집·신청 안내·연구보고서 (제목이 규정·지침 등으로 끝나면 제외하지 않음)
RE_NON_REG_POST = re.compile(
    r"경영공시|결산및.*예산|사업계획서|(?:지원|신청|절차|지원금|사유|실시|선거)안내|개정(?:알림|안내)|인력모집|(?:방안|효과|실태)(?:에관한)?연구"
)
RE_NOTICE_POST = re.compile(r"(?:안내|알림|공모)$")  # 규정 전문이 첨부된 안내 글도 있어 조문이 거의 없을 때만 적용
NON_REG_EXACT = frozenset({"보고서", "회의록", "경영공시", "제0차OOOO택견회선거관리위원회", "경기일정", "검색영역열기"})
RE_BROKEN_TITLE = re.compile(
    r"^(?:PDF|HWPX?|DOCX?|FILE|DOCUMENT|DOWNLOAD|ATTACHMENT|한글\s*File|한글\s*다운|"
    r"파일|첨부|첨부파일|다운로드|문서|해당문서|원문|본문|자료|게시물|미상규정)(?:\s*\d+)?$"
    r"|^(?:.+_PDF_\d{8}_[0-9a-f]+|admin_\d+|규정제)$"
    r"|^(?:인사총무팀|각종위원회|사무처|위원회|현행규정|규정|복지|상벌)$"  # 게시판 메뉴·부서명이 제목으로 들어온 경우
    r"|^.*관련.*(?:규정|정관|세칙)(?:및|과|와)(?:정관|세칙|규정)(?:등)?(?:안내)?$"  # '선거관련규정및세칙등안내'
    r"|^.*(?:규정|세칙|정관),.*(?:규정|세칙),.*(?:규정|세칙|정관)$"  # 여러 규정을 쉼표로 묶은 게시글 제목
    r"|^(?:협회규정)?사무처관련규정$"  # 복무·여비규정 등을 묶어 올린 게시글 제목
    r"|^이사회\s*제정.*개정$"
    r"|.*강습회.*공고\.*$"  # 강습회 공고 글에 규칙 전문이 첨부된 경우 (조문이 없으면 앞 단계에서 이미 제외됨)
    r"|^\d{4}년\s*\d{1,2}월\s*\d{1,2}일$"
    r"|^\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}\.?$"
    r"|^(?:\d+(?:-\d+)?\.)?\s*\d{4}[.\-/]\d{1,2}[.\-/]\d{1,2}\.?\s*"
    r"(?:문체부|대한체육회|체육회|시체육회|도체육회|이사회|총회)?\s*"
    r"(?:승인|개정|제정|시행|공포|전문|현행)$"
    r"|^[a-z]{1,10}[_\-]?(?:rule|doc|reg|file|board|bbs)[_\-]?\d+(?:[_\-][a-z0-9]{1,2})?$"  # 'kd_rule_1_e'
    r"|^[a-z]{1,2}_\d{4}$",  # 'g_2025'
    re.IGNORECASE,
)
RE_TRUNCATED_PARTICLE_TITLE = re.compile(r"(?:의|및|와|과|에|을|를|(?:에관한|관한)규)$")
RE_COVER_NOISE = re.compile(r"!|https?://|www\.", re.IGNORECASE)  # 표지의 구호·홈페이지 주소
RE_DATE_ONLY_LINE = re.compile(r"^[\d.\-\s/]+$")
RE_TITLE_SUFFIX = re.compile(r"(?:규정|규약|정관|세칙|지침|규칙|내규|강령|요강|요령|매뉴얼|기준|준칙|별지목록)$")
RE_CORP_PREFIX = re.compile(r"^(?:\(?\s*[사재]\s*\)|사단법인|재단법인)\s*")
RE_AGENDA_PREFIX = re.compile(
    r"^\s*[\[\(（<【]?(?:심의\s*사항|보고\s*사항|의결\s*사항|심의\s*안건|의결\s*안건|보고\s*안건|회의\s*안건|안건|의안)(?:\s*\d+)?[\]\)）>】]?"
)
_BRACKET_PAIRS: tuple[tuple[str, str], ...] = (
    ("(", ")"),
    ("（", "）"),
    ("[", "]"),
    ("［", "］"),
    ("<", ">"),
    ("〈", "〉"),
    ("『", "』"),
    ("「", "」"),
    ("【", "】"),
)
_SUB_REG_DISAMBIG_KEYWORDS = ("소프트볼", "별칙", "출장정지", "강화훈련", "상임심판", "여비", "복무", "심판운영")
RE_TRAILING_EXT = re.compile(r"\.(?:hwpx?|pdf|docx?)$", re.IGNORECASE)
RE_CTRL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
RE_PUA_CHARS = re.compile(r"[\uE000-\uF8FF\U000F0000-\U000FFFFD]")
# 글꼴에 대응표가 없는 합자: 소문자 앞은 ti(time, competition), 영단어 끝은 ft(left)
RE_ASCII_FFFD_LIGATURE = re.compile(r"(?<![^\sA-Za-z\ufffd(\"'“‘\-])\ufffd(?=\ufffd*[a-z])")
RE_ASCII_FFFD_WORD_END = re.compile(r"(?<=[a-z])\ufffd(?![A-Za-z\ufffd])")
RE_EVENT_NONREG = re.compile(r"^제\d+회.*대회$")

_REGION_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("서울", ("서울",)),
    ("부산", ("부산",)),
    ("대구", ("대구",)),
    ("인천", ("인천",)),
    ("광주", ("광주",)),
    ("대전", ("대전",)),
    ("울산", ("울산",)),
    ("세종", ("세종",)),
    ("경기", ("경기",)),
    ("강원", ("강원",)),
    ("충청북", ("충청북", "충북")),
    ("충북", ("충청북", "충북")),
    ("충청남", ("충청남", "충남")),
    ("충남", ("충청남", "충남")),
    ("전북", ("전북", "전라북")),
    ("전라북", ("전북", "전라북")),
    ("전라남", ("전라남", "전남")),
    ("전남", ("전라남", "전남")),
    ("경상북", ("경상북", "경북")),
    ("경북", ("경상북", "경북")),
    ("경상남", ("경상남", "경남")),
    ("경남", ("경상남", "경남")),
    ("제주", ("제주",)),
)
RE_CENTRAL_ORG_MENTION = re.compile(r"(?:대한|대한민국)[가-힣A-Za-z0-9·]{2,20}(?:체육회|협회|연맹)")


def sanitize_chunk_text(text: str) -> str:
    """비정상 제어문자·PUA 특수기호·영문 PDF 합자 깨짐(U+FFFD)을 정리합니다."""
    if not text:
        return text
    cleaned = RE_CTRL_CHARS.sub("", text)
    cleaned = RE_PUA_CHARS.sub("•", cleaned)
    if "\ufffd" in cleaned:
        cleaned = RE_ASCII_FFFD_LIGATURE.sub("ti", cleaned)
        cleaned = RE_ASCII_FFFD_WORD_END.sub("ft", cleaned)
    return cleaned


RE_UI_TRAILING_LABEL = re.compile(
    r"(?:자세히\s*보기|바로\s*보기|미리\s*보기|원문\s*보기|다운로드(?:\s*하기)?|파일다운(?:\s*하기)?"
    r"|[\s_]*H?인기글"
    r"|[\s_]*[\(\[［]?\s*(?:HWPX?|PDF|DOCX?|XLSX?)\s*\d+(?:\.\d+)?\s*[KMGT]?B\s*[\)\]］]?)+$",
    re.IGNORECASE,
)
RE_UI_TRAILING_CONFIRM = re.compile(
    r"(?<=(?:규정|규약|정관|규칙|세칙|지침|내규|강령|요강|요령))확인$"
)
RE_BOARD_POLITE_SUFFIX = re.compile(
    r"(?:[\s_]*(?:안내|공지|알림))?[\s_]*(?:입니다|드립니다|합니다|바랍니다)[.!?\s]*$"
)
RE_UI_TRAILING_BOARD_NOTICE = re.compile(
    r"(?<=(?:규정|규약|정관|규칙|세칙|지침|내규|강령|요강|요령|기준|준칙))"
    r"(?:[\s._\-]*(?:\d{2,4}년도?)?[\s._\-]*(?:안내(?!서)|공지용|공지|게시용|게시|알림))+$"
)
_TITLE_KIND = r"(?:규정|규약|정관|규칙|세칙|지침|내규|강령|요강|요령|기준|준칙)"
# '정관_현행', '경기인등록규정전문251211', '정관+1', '심판위원회규정260730_수정', '회장선거관리규정241028체육회승인'
RE_TRAILING_EDITION_TAG = re.compile(
    rf"^(.*{_TITLE_KIND})(?:전문)?"
    r"(?:[\s_]*(?:현행|수정본?|최종본?|개정판|\+\d{1,2}|(?:20)?\d{6}(?:개정분?|수정)?|(?:시|도)?체육회승인(?:규정)?))+$"
)
RE_LEADING_CATEGORY_NO = re.compile(rf"^(?:기본규정|위원회규정)_?\d{{3}}_?(?=.{{2,}}{_TITLE_KIND}$)")
RE_CATEGORY_WRAPPED_TITLE = re.compile(rf"^제규정_*\.*\((.{{2,}}{_TITLE_KIND})\)$")
RE_REPEALED_SUFFIX = re.compile(
    r"(?:[\s_]+폐지|[\s_]*[\(\[［]\s*폐지\s*[\)\]］])+$"
)
RE_REPEALED_SOURCE_MARKER = re.compile(
    r"(?:_폐지|[\(\[［]\s*폐지\s*[\)\]］])(?:_\d{8})?$"
)
RE_UI_LEADING_ATTACH = re.compile(r"^(?:첨부파일|첨부|붙임\s*\d*[._]?|별첨\s*\d*[._]?)[\s_\-]*")
RE_UI_LEADING_BOARD_PREFIX = re.compile(
    r"^(?:\[(?:공지|필독|고정|상단고정|안내|규정|중요)\]\s*|"
    r"(?:상단\s*고정\s*공지|상단\s*고정|고정\s*공지|공지\s*사항|필독\s*공지)[\s_\-]*)+"
    r"(?:(?:협회\s*규정|연맹\s*규정|규정\s*자료실|자료실)[\s_\-]*)?"
)
RE_UI_LEADING_CATEGORY_PREFIX = re.compile(
    r"^(?:협회\s*규정|연맹\s*규정|규정\s*자료실|자료실)[\s_\-]*"
    r"(?=.{3,}(?:규정|정관|규약|규칙|세칙|지침|내규|강령|요강|요령|기준|준칙)$)"
)


def is_repealed_regulation(raw_doc_type: str, source_file: str = "") -> bool:
    """규정명 또는 원본 파일명 표기상 폐지된 규정 판본인지 판별합니다 (R04)."""
    dt = unicodedata.normalize("NFC", raw_doc_type or "").strip()
    if RE_REPEALED_SUFFIX.search(dt):
        return True
    stem = Path(unicodedata.normalize("NFC", source_file or "")).stem
    return bool(stem and RE_REPEALED_SOURCE_MARKER.search(stem))


def _repealed_warning_text(effective_date: str) -> str:
    date_part = f"(폐지 기준일: {effective_date})" if effective_date and effective_date != "00000000" else ""
    return f"폐지된 규정입니다{date_part}. 현행 규정이 아니므로 적용 시 주의하세요."


def _strip_edition_tags(org_name: str, title: str) -> str:
    """제목 앞뒤에 붙은 판본·분류 표시를 떼어 같은 규정의 여러 판이 한 제목으로 묶이게 합니다."""
    if m := RE_CATEGORY_WRAPPED_TITLE.match(title):
        title = m.group(1)
    title = RE_LEADING_CATEGORY_NO.sub("", title)
    if org_name and title.endswith("_" + org_name):
        title = title[: -len(org_name) - 1]
    if m := RE_TRAILING_EDITION_TAG.match(title):
        title = m.group(1)
    return title


def normalize_doc_type(org_name: str, doc_type: str, article_count: int) -> str:
    """확장자 잔존·선행 밑줄·웹페이지 UI/게시판 문구·폐지 표기·대형 합본 규정집 변형 제목을 정규화합니다."""
    dt = unicodedata.normalize("NFC", doc_type or "").strip()
    dt = RE_TRAILING_EXT.sub("", dt)
    dt = dt.lstrip("_").strip()
    stripped_polite = RE_BOARD_POLITE_SUFFIX.sub("", dt).strip(" _-")
    if len(stripped_polite) >= 2:
        dt = stripped_polite
    stripped_board = RE_UI_LEADING_BOARD_PREFIX.sub("", dt).strip()
    if len(stripped_board) >= 2:
        dt = stripped_board
    stripped_cat = RE_UI_LEADING_CATEGORY_PREFIX.sub("", dt).strip()
    if len(stripped_cat) >= 2:
        dt = stripped_cat
    stripped_lead = RE_UI_LEADING_ATTACH.sub("", dt).strip()
    if len(stripped_lead) >= 2:
        dt = stripped_lead
    stripped_tail = RE_UI_TRAILING_LABEL.sub("", dt).strip()
    if len(stripped_tail) >= 2:
        dt = stripped_tail
    stripped_confirm = RE_UI_TRAILING_CONFIRM.sub("", dt).strip()
    if len(stripped_confirm) >= 2:
        dt = stripped_confirm
    stripped_notice = RE_UI_TRAILING_BOARD_NOTICE.sub("", dt).strip(" _-")
    if len(stripped_notice) >= 2:
        dt = stripped_notice
    stripped_repealed = RE_REPEALED_SUFFIX.sub("", dt).strip(" _-")
    if len(stripped_repealed) >= 2:
        dt = stripped_repealed
    dt = _strip_edition_tags(org_name, dt)
    # 300조 이상 초대형 합본 규정집은 동일 doc_type('규정집')으로 통일해 최신 판본만 활성화
    if article_count >= 300:
        short_org = re.sub(r"(특별시|광역시|특별자치시|특별자치도|도)", "", org_name)
        if dt in {
            "규정", "규정집", "정관,규정", "정관,규정전문", "정관및규정", "정관및규정전문",
            org_name, f"{org_name}규정", f"{org_name}규정집", short_org, f"{short_org}규정", f"{short_org}규정집",
        }:
            return "규정집"
    return dt or doc_type


def is_regional_central_copy(org_name: str, chunks: list[dict[str, Any]]) -> bool:
    """시·도 단체가 중앙단체 규정을 수정 없이 원문 그대로 올려둔 문서를 판별합니다."""
    own_tokens: tuple[str, ...] | None = None
    for prefix, aliases in _REGION_PREFIXES:
        if org_name.startswith(prefix):
            own_tokens = aliases
            break
    if own_tokens is None or not chunks:
        return False
    head = " ".join(str(c.get("content", "")) for c in chunks[:3])[:1500]
    if not RE_CENTRAL_ORG_MENTION.search(head):
        return False
    if any(tok in head for tok in own_tokens):
        return False
    if any(k in head for k in ("시체육회", "도체육회", "시·도체육회", "시·도", "시장애인체육회", "도장애인체육회")):
        return False
    return True


def is_non_regulation_doc(
    doc_type: str,
    article_count: int,
    orig_filename: str = "",
    chunks: list[dict[str, Any]] | None = None,
    post_title: str = "",
) -> bool:
    """경영공시·예산·감사보고서·공고·안내·신청서·설명자료·신구조문대비표 등 비규정 문서를 판별합니다."""
    dt = RE_TRAILING_EXT.sub("", doc_type.strip())
    # 안내 글에 규정 전문이 첨부된 경우가 있으므로, 첨부 파일명까지 규정이 아닐 때만 제외
    if not RE_TITLE_SUFFIX.search(dt) and not RE_TITLE_SUFFIX.search(_clean_reg_title_candidate(orig_filename, "")):
        if any(RE_NON_REG_POST.search(re.sub(r"\s+", "", t)) for t in (dt, unicodedata.normalize("NFC", post_title))):
            return True
        if article_count < 5 and RE_NOTICE_POST.search(re.sub(r"\s+", "", dt)):
            return True
    if dt in NON_REG_EXACT:
        return True
    if any(kw in dt for kw in NON_REG_ALWAYS_KW) or any(kw in dt for kw in NON_REG_UNCONDITIONAL_KW):
        return True
    if orig_filename:
        norm_orig_always = re.sub(r"[\s\-_.+각]+", "", unicodedata.normalize("NFC", orig_filename))
        if any(kw in norm_orig_always for kw in NON_REG_ALWAYS_KW) or any(
            kw in norm_orig_always for kw in NON_REG_UNCONDITIONAL_KW
        ):
            return True
    if RE_EVENT_NONREG.match(dt) and not RE_TITLE_SUFFIX.search(dt):
        return True
    if article_count >= 5:
        return False
    if any(kw in dt for kw in NON_REG_STRONG_KW):
        return True
    if orig_filename:
        norm_orig = re.sub(r"[\s\-_.+]+", "", unicodedata.normalize("NFC", orig_filename))
        if any(kw in norm_orig for kw in NON_REG_STRONG_KW):
            return True
    if article_count == 0 and chunks:
        head = (chunks[0].get("content", "") or "")[:400]
        if (
            ("청탁방지담당관 지정" in head and "청탁금지법 교육" in head)
            or ("공무원 행동강령" in head and "부패방지 및 국민권익위원회" in head)
            or "접근성 품질인증서" in head
            or "Tee Times" in head
            or bool(RE_FORM_ONLY_HEAD.search(head))
            or bool(RE_REDLINE_TABLE_HEAD.search(head))
            or ("폐지이유" in head and "폐지" in head[:120])
            or "규정집 목록" in head[:120]
            or any(
                tok in head
                for tok in ("신구조문표", "신·구 비교표", "신·구대조표", "신․구대조표", "신구 대조표", "신구대조표")
            )
        ):
            return True
    return False


def _load_crawler_state_meta(state_path: Path = CRAWLER_STATE_PATH) -> dict[str, dict[str, str]]:
    """crawler_state.json에서 saved_filename -> {title, original_filename, crawl_date} 메타를 읽습니다."""
    if not state_path.exists():
        return {}
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    meta: dict[str, dict[str, str]] = {}
    for rec in (raw.get("files") or {}).values():
        if not isinstance(rec, dict):
            continue
        sf = str(rec.get("saved_filename") or "").strip()
        if not sf:
            continue
        meta[sf] = {
            "title": unicodedata.normalize("NFC", str(rec.get("title") or "").strip()),
            "original_filename": unicodedata.normalize("NFC", str(rec.get("original_filename") or "").strip()),
            "crawl_date": str(rec.get("updated_at") or "")[:10].replace("-", ""),
        }
    return meta


_SOURCE_URL_RE = re.compile(r"^https?://[^\s<>\"'`]+$", re.IGNORECASE)
SOURCE_URL_MAX_LEN = 2048


def clean_source_url(url: Any) -> str:
    """원문 출처 URL을 http(s) 절대 주소만 허용해 정리합니다.

    공백·한글·따옴표 등은 퍼센트 인코딩해 그대로 클릭 가능한 링크로 만들고(기존 %XX는 유지),
    http(s)가 아니거나 너무 길면 폐기합니다.
    """
    text = str(url or "").strip()
    if not text.lower().startswith(("http://", "https://")):
        return ""
    text = urllib.parse.quote(text, safe=":/?#[]@!$&()*+,;=%~-._")
    if len(text) > SOURCE_URL_MAX_LEN or not _SOURCE_URL_RE.match(text):
        return ""
    return text


def _prefer_post_page_url(url: str) -> str:
    """그누보드 첨부 다운로드 주소(bbs/download.php?bo_table=..&wr_id=..)를 게시글 주소(board.php)로 바꿉니다.

    다운로드 주소는 세션·리퍼러·만료 토큰(nonce)을 확인해 직접 열면 '잘못된 접근' 화면이 뜨는 경우가 많아,
    첨부파일이 걸린 원 게시글을 원문 출처로 안내하는 편이 오래 유효합니다.
    """
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    query = urllib.parse.parse_qs(parts.query)
    # 워드프레스 KBoard 첨부(action=kboard_file_download&...-nonce=) -> 게시글 보기(mod=document)
    if (query.get("action") or [""])[0] == "kboard_file_download" and query.get("uid"):
        kb_query = {"page_id": (query.get("page_id") or [""])[0], "uid": query["uid"][0], "mod": "document"}
        kb_query = {k: v for k, v in kb_query.items() if v}
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(kb_query), ""))
    if not parts.path.endswith("/download.php"):
        return url
    bo_table = (query.get("bo_table") or [""])[0]
    wr_id = (query.get("wr_id") or [""])[0]
    if not bo_table or not wr_id:
        return url
    view_path = parts.path[: -len("download.php")] + "board.php"
    view_query = urllib.parse.urlencode({"bo_table": bo_table, "wr_id": wr_id})
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, view_path, view_query, ""))


def _load_source_url_map(
    state_path: Path | None,
    intl_sources_path: Path | None = None,
) -> dict[str, str]:
    """수집 기록에서 원본 파일명(saved_filename) -> 원문 다운로드 URL 매핑을 만듭니다.

    - 게시글 1건에서 여러 파일을 받은 경우 saved_filename이 ", "로 이어져 있으므로 파일별로 나눕니다.
    - 국제 규칙은 파일명이 키이고 URL이 source_url 필드에 있으므로 이를 우선 사용합니다.
    - 같은 파일명이 여러 기록에 있으면 가장 최근 updated_at 기록의 URL을 씁니다.
    """
    url_map: dict[str, tuple[str, str]] = {}

    def _put(filename: str, url: str, ts: str) -> None:
        fn = unicodedata.normalize("NFC", filename.strip())
        clean = clean_source_url(url)
        if clean:
            clean = clean_source_url(_prefer_post_page_url(clean))
        if not fn or not clean:
            return
        prev = url_map.get(fn)
        if prev is None or ts >= prev[1]:
            url_map[fn] = (clean, ts)

    if state_path and state_path.exists():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
        except Exception:
            raw = {}
        for key, rec in (raw.get("files") or {}).items():
            if not isinstance(rec, dict):
                continue
            key_str = str(key or "")
            url = str(rec.get("source_url") or "") or (key_str if key_str.lower().startswith(("http://", "https://")) else "")
            if not url:
                continue
            ts = str(rec.get("updated_at") or "")
            saved = str(rec.get("saved_filename") or "")
            names = [n for n in saved.split(", ") if n.strip()] if saved else [key_str]
            for name in names:
                _put(name, url, ts)

    if intl_sources_path and intl_sources_path.exists():
        try:
            items = json.loads(intl_sources_path.read_text(encoding="utf-8"))
        except Exception:
            items = []
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            org, dt, eff = item.get("org_name"), item.get("doc_type"), item.get("effective_date")
            if org and dt and eff and item.get("url"):
                fn = unicodedata.normalize("NFC", f"{org}_{dt}_{eff}.pdf")
                if fn not in url_map:
                    _put(fn, str(item["url"]), "")

    return {fn: url for fn, (url, _) in url_map.items()}


_ORG_STEM_PREFIXES: tuple[str, ...] = (
    "대한민국", "대한", "한국",
    "서울특별시", "부산광역시", "대구광역시", "인천광역시", "광주광역시", "대전광역시", "울산광역시",
    "세종특별자치시", "경기도", "강원특별자치도", "강원도", "충청북도", "충청남도", "전북특별자치도",
    "전라북도", "전라남도", "경상북도", "경상남도", "제주특별자치도",
)
_GENERIC_ORG_STEMS = frozenset({"", "체육회", "장애인체육회"})


def _org_stem(org: str) -> str:
    """'대한보디빌딩협회'·'전라남도보디빌딩협회' -> '보디빌딩협회'처럼 지역·국가 접두어를 뗀 종목 단체 이름."""
    text = unicodedata.normalize("NFC", str(org or "")).strip()
    for pre in sorted(_ORG_STEM_PREFIXES, key=len, reverse=True):
        if text.startswith(pre):
            return text[len(pre):]
    return text


def _load_org_board_url_map(paths: Iterable[Path]) -> dict[str, str]:
    """소스 레지스트리 JSON들에서 단체명 -> 게시판 기본 URL 매핑을 로드합니다."""
    board_urls: dict[str, str] = {}
    for p in paths:
        if not p.exists():
            continue
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        items = raw.get("sources", []) if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        for item in items:
            if not isinstance(item, dict):
                continue
            org = unicodedata.normalize("NFC", str(item.get("org_name") or "").strip())
            clean = clean_source_url(item.get("url") or item.get("homepage") or "")
            if org and clean and org not in board_urls:
                board_urls[org] = clean
    return board_urls


def _assign_source_urls(
    conn: sqlite3.Connection,
    url_map: dict[str, str],
    org_board_urls: dict[str, str] | None = None,
) -> int:
    """원문 URL이 비어 있는 규정에 수집 기록의 URL을 채우고 채운 건수를 반환합니다.

    파일명이 정확히 같지 않으면, 같은 종목의 다른 단체(예: 대한보디빌딩협회 ↔ 전라남도보디빌딩협회)가
    같은 게시판을 공유해 수집 기록이 그 단체 이름으로 덮어써진 경우에 한해, 단체명 접두어를 뺀
    나머지(분류번호·규정명·날짜)가 같고 URL이 하나로만 이어질 때 그 URL을 씁니다.
    종목이 다른 단체의 우연히 같은 규정명·날짜 파일(예: 정관_20260415)은 잇지 않습니다.
    org_board_urls가 주어지면 위 매칭이 모두 실패한 레거시 파일에 한해 단체 공식 규정 게시판 URL로 폴백합니다.
    """
    if not url_map and not org_board_urls:
        return 0
    suffix_cands: dict[str, set[tuple[str, str]]] = {}
    for fn, url in url_map.items():
        if "_" in fn:
            org_part, rest = fn.split("_", 1)
            suffix_cands.setdefault(rest, set()).add((_org_stem(org_part), url))
    assigned = 0
    rows = conn.execute("SELECT id, org_name, source_file FROM regulations WHERE source_url = ''").fetchall()
    for rid, org_name, source_file in rows:
        sf = unicodedata.normalize("NFC", str(source_file or ""))
        url = url_map.get(sf, "")
        if not url and "_" in sf:
            stem = _org_stem(org_name)
            if stem not in _GENERIC_ORG_STEMS:
                urls = {u for s_stem, u in suffix_cands.get(sf.split("_", 1)[1], set()) if s_stem == stem}
                if len(urls) == 1:
                    url = next(iter(urls))
        if not url and org_board_urls:
            norm_org = unicodedata.normalize("NFC", str(org_name or "").strip())
            url = org_board_urls.get(norm_org, "")
        if url:
            conn.execute("UPDATE regulations SET source_url = ? WHERE id = ?", [url, rid])
            assigned += 1
    return assigned


_IGNORE_QUALIFIER_RE = re.compile(
    r"^(?:\d{4,8}|(?:\d{2}|\d{4})\s*[.\-/]\s*\d{1,2}(?:\s*[.\-/]\s*\d{1,2})?\.?|"
    r"(?:일부|전부|전면|신규|최종|부분)?(?:개정|제정|수정|시행|승인|공포|확정|변경).*|"
    r"현행|안|해설|원문|국문|영문|한글|국문,\s*영문|영문,\s*국문|pdf|hwp|hwpx|"
    r"제?\d+차.*|=.*|\d{2,4}년.*)$",
    re.IGNORECASE,
)
_QUALIFIER_EMBEDDED_DATE_RE = re.compile(
    r"(?:\d{4}\s*[.\-/]\s*\d{1,2}(?:\s*[.\-/]\s*\d{1,2})?|"
    r"(?<!\d)\d{2}\s*[.\-/]\s*\d{1,2}\s*[.\-/]\s*\d{1,2}(?!\d)|"
    r"\d{4}\s*년|\d{6,8})"
)
_QUALIFIER_AMEND_WORD_RE = re.compile(
    r"(?:일부개정|전부개정|전면개정|개정|제정|시행|승인|공포|수정|확정|현행)"
)


def _extract_title_qualifiers(title: str) -> list[str]:
    """게시글 제목의 괄호 속 의미 있는 구분자(예: '(노르딕복합)', '(초등부 저학년)')를 추출합니다.

    공백 포함 날짜('(2024. 12. 06.)'), 2자리 연도('(21. 5. 7.)'), 개정이력('(일부개정 2026.03.13.)',
    '(2025.05.27. 개정)') 등은 독립 규정 구분자가 아니므로 제외합니다 (R01).
    """
    if not title:
        return []
    quals: list[str] = []
    for raw_inner in re.findall(r"\(([^()]{2,30})\)", unicodedata.normalize("NFC", title)):
        inner = raw_inner.strip()
        # '(스키점프/국문, 영문)' -> '스키점프'
        if "/" in inner:
            head_part = inner.split("/", 1)[0].strip()
            if (
                head_part
                and not _IGNORE_QUALIFIER_RE.match(head_part)
                and not _QUALIFIER_EMBEDDED_DATE_RE.search(head_part)
            ):
                inner = head_part
        if (
            _IGNORE_QUALIFIER_RE.match(inner)
            or _QUALIFIER_EMBEDDED_DATE_RE.search(inner)
            or _QUALIFIER_AMEND_WORD_RE.search(inner)
        ):
            continue
        clean = re.sub(r"[\s,/·]+", "", inner)
        clean = re.sub(r"[^\w가-힣]", "", clean)
        if not clean or clean.isdigit():
            continue
        if 2 <= len(clean) <= 22:
            quals.append(clean)
    return quals


def _has_unbalanced_brackets(text: str) -> bool:
    """괄호/꺾쇠/낫표 쌍의 균형이 깨져 있는지 판별합니다."""
    for open_ch, close_ch in _BRACKET_PAIRS:
        depth = 0
        for ch in text:
            if ch == open_ch:
                depth += 1
            elif ch == close_ch:
                depth -= 1
                if depth < 0:
                    return True
        if depth != 0:
            return True
    return False


def _strip_matching_outer_brackets(text: str) -> str:
    """양끝에 대칭으로 감싼 외곽 괄호만 안전하게 벗겨냅니다."""
    s = text.strip()
    changed = True
    while changed and len(s) >= 2:
        changed = False
        for open_ch, close_ch in _BRACKET_PAIRS:
            if s.startswith(open_ch) and s.endswith(close_ch):
                inner = s[1:-1].strip()
                if not _has_unbalanced_brackets(inner):
                    s = inner
                    changed = True
                    break
    return s


def _strip_org_prefix_safely(compact: str, org_name: str) -> str:
    """단체명 접두어를 제거하되 '체육회관'·'협회장' 같은 합성어 어중 절단을 방지합니다 (R04)."""
    if not org_name or not compact.startswith(org_name) or len(compact) <= len(org_name):
        return compact
    rest = compact[len(org_name):]
    if org_name.endswith("체육회") and rest.startswith("관"):
        return "체육회" + rest
    for tail in ("체육회", "협회", "연맹"):
        if org_name.endswith(tail) and rest.startswith(("장배", "장기", "관", "원")):
            return tail + rest
    return rest


def _org_name_variants(org_name: str) -> list[str]:
    """단체명과 시·도 약칭('경상남도장애인체육회' → '경남장애인체육회')을 긴 순서로 돌려줍니다."""
    names = {org_name}
    m = re.match(r"^(.+?)(?:특별자치시|특별자치도|특별시|광역시|도)(.+)$", org_name)
    if m:
        for prefix, aliases in _REGION_PREFIXES:
            if m.group(1) == prefix:
                names.update(alias + m.group(2) for alias in aliases)
    return sorted(names, key=len, reverse=True)


def _strip_own_org_prefix(title: str, org_name: str) -> str:
    """'대한사이클연맹정관'처럼 자기 단체명이 앞에 붙은 규정명에서 단체명을 뗍니다. 판본이 서로 다른 규정으로 갈라지지 않게 합니다."""
    if title.endswith("정관") and 2 <= len(title) - 2 and org_name in (f"대한{title[:-2]}{t}" for t in ("연맹", "협회", "회")):
        return "정관"  # '역도정관'
    for name in _org_name_variants(org_name):
        if name and title.startswith(name):
            rest = _strip_org_prefix_safely(title, name).strip("_ ")
            if rest.startswith(("협회", "연맹")):  # '…협회 원로복지…'인지 '…협회원 …'인지 알 수 없으면 그대로 둔다
                return title
            if RE_TITLE_SUFFIX.search(rest) and (len(rest) >= 4 or rest in ("정관", "규약")):  # '규정'만 남으면 뜻을 잃는다
                return rest
    return title


def _complete_truncated_title(
    org_name: str,
    doc_type: str,
    chunks: list[dict[str, Any]],
    orig_filename: str,
    sibling_keys: Collection[str] = (),
) -> str:
    """'부산광역시체육회실업팀설치및운'처럼 뒤가 잘린 제목을 본문 첫머리나 원본 파일명의 온전한 규정명으로 바꿉니다.

    같은 단체에 '제목+규정'인 문서(sibling_keys)가 있으면 그 규정의 다른 판본이므로 그대로 두어 판본 통합에 맡깁니다.
    """
    if RE_TITLE_SUFFIX.search(doc_type) or doc_type.endswith(("규정집", "규칙집", "규칙서")) or not re.search(r"[가-힣]", doc_type):
        return doc_type
    key = _subject_key(doc_type)
    if any(key + kind in sibling_keys for kind in ("규정", "규칙", "규약", "지침", "세칙", "내규")):  # 'K3.K4리그' ↔ 'K3K4리그규정'
        return doc_type
    for name in _org_name_variants(org_name):
        if name and key.startswith(name) and len(key) > len(name):
            key = key[len(name):]
            break
    stem = key[:-1] if len(key) >= 5 else key  # 바이트 단위로 잘리면 마지막 글자가 깨져 있다
    if len(stem) < 3:
        return doc_type
    options: list[str] = []
    if chunks and chunks[0].get("chunk_type") == "preamble":
        lines = [ln.strip() for ln in str(chunks[0].get("content", "")).splitlines() if ln.strip()][:4]
        options += lines + ["".join(lines[i:i + 2]) for i in range(len(lines) - 1)]
    options.append(re.sub(rf"({_TITLE_KIND})\s*(?:제정|개정)?\s*\(?\d.*$", r"\1", orig_filename))  # '…시행세칙26.06.15..pdf'
    for raw in options:
        cand = _strip_own_org_prefix(_clean_reg_title_candidate(raw, org_name), org_name)
        cand_key = _subject_key(cand)
        if RE_TITLE_SUFFIX.search(cand) and len(cand) <= 45 and cand_key.startswith(stem) and cand_key.count(stem) == 1:
            return cand
    return doc_type


def _clean_reg_title_candidate(raw: str, org_name: str) -> str:
    """원본 파일명이나 본문 첫 줄에서 정규화된 규정명 후보를 추출합니다."""
    s = unicodedata.normalize("NFC", raw or "").strip()
    if not s or RE_AGENDA_PREFIX.match(s):
        return ""
    s = re.sub(r"\.(?:pdf|hwpx?|docx?|html?)$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"^\d+(?:-\d+)?\.\s*[-_]?", "", s)
    s = RE_CORP_PREFIX.sub("", s)
    s = re.sub(r"^(?:별칙|벌칙)\.\s*", "별칙_", s)
    # 말미 날짜·버전·현행 표시 제거 (괄호 내부 공백 포함 날짜 '2017. 7. 17' 지원)
    s = re.sub(r"[\s_\-]*(?:VER\.?\s*[\d.]+|현행|제정|개정|전면개정|전부개정).*$", "", s, flags=re.IGNORECASE)
    s = re.sub(r"[\s_\-]*\(?\s*20\d{2}\s*[.\-/]\s*\d{1,2}\s*[.\-/]\s*\d{1,2}\.?\s*\)?.*$", "", s)
    s = re.sub(r"[\s_\-]*\(?20\d{2}[.\-/]?\d{1,2}[.\-/]?\d{1,2}\)?.*$", "", s)
    s = re.sub(r"[\s_\-]*\d{6,8}.*$", "", s)
    compact = re.sub(r"[\s\-_]+", "", s)
    compact = _strip_matching_outer_brackets(compact)
    if _has_unbalanced_brackets(compact):
        return ""
    if compact.startswith(org_name) and len(compact) > len(org_name) + 1:
        compact = _strip_org_prefix_safely(compact, org_name)
    compact = re.sub(r"^별칙", "별칙_", compact)
    compact = compact.strip("_·․•･.,;:-")
    return compact


_RE_TITLE_RENAME_TAG = re.compile(
    r"^[\[<〈(（]\s*(?:규정명|명칭|제명)\s*(?:변경|개정)"
)
_RE_TOC_BULLET_LINE = re.compile(r"^[○●◎◦▪▫■□•‣▸◆▶]")


def _extract_preamble_reg_title(first_content: str, org_name: str) -> str:
    """규정 첫 청크(전문) 상단에서 실제 규정 제목을 추출합니다.

    - '[규정명 변경 ...]' 태그가 직후에 붙은 개정 명칭을 구 명칭보다 우선합니다 (R03).
    - 합본/규정집 표지 분류명 뒤에 2줄 이상 목차 불릿('○...')이 이어지면 목차 블록을 건너뛰고
      실제 본문 제목을 추출합니다 (R05).
    """
    if not first_content:
        return ""
    lines = [
        _collapse_shadow_repeats(unicodedata.normalize("NFC", ln.strip()))
        for ln in first_content.splitlines()
        if ln.strip() and re.search(r"[가-힣A-Za-z]", ln)
    ]

    first_cand = ""
    i = 0
    scan_limit = min(len(lines), 30)
    while i < scan_limit:
        line = lines[i]
        if RE_DATE_ONLY_LINE.match(line) or line.startswith("|") or "---|" in line:
            i += 1
            continue
        if RE_AGENDA_PREFIX.match(line) or _RE_TITLE_RENAME_TAG.match(line):
            i += 1
            continue
        if line.startswith(("제정", "개정", "전면개정", "전부개정", "목 차", "목차", "제1장", "제 1장", "제1조")):
            break
        if _RE_TOC_BULLET_LINE.match(line):
            i += 1
            continue
        cand = _clean_reg_title_candidate(line, org_name)
        if not cand or cand == org_name:
            i += 1
            continue
        if RE_TITLE_SUFFIX.search(cand) and (3 <= len(cand) <= 45 or cand in {"정관", "규약"}):
            # 직후 2줄 이상 목차 불릿('○...')이 이어지면 표지 분류 헤더로 보고 목차 블록을 건너뜀 (R05)
            if (
                i + 2 < len(lines)
                and _RE_TOC_BULLET_LINE.match(lines[i + 1])
                and _RE_TOC_BULLET_LINE.match(lines[i + 2])
            ):
                j = i + 1
                while j < scan_limit and _RE_TOC_BULLET_LINE.match(lines[j]):
                    j += 1
                i = j
                continue
            # 직후에 '[규정명 변경 ...]' 태그가 있으면 변경된 최신 규정명을 즉시 채택 (R03)
            if i + 1 < len(lines) and _RE_TITLE_RENAME_TAG.match(lines[i + 1]):
                return cand
            if not first_cand:
                first_cand = cand
                # 바로 다음 줄이 새 명칭 + '[규정명 변경]' 쌍인지 최대 2줄까지만 확인
                if i + 2 < len(lines) and _RE_TITLE_RENAME_TAG.match(lines[i + 2]):
                    i += 1
                    continue
                return first_cand
        i += 1
    return first_cand


RE_DOC_PUNCT = re.compile(r"[\s._\-·․•ㆍ･∙‧\u119e,]+")


def _subject_key(doc_title: str) -> str:
    """동일 규정의 판본/표기 변형을 하나로 묶기 위한 정규화 비교 키."""
    s = unicodedata.normalize("NFC", doc_title or "").strip()
    s = re.sub(r"_?현행$", "", s)
    s = re.sub(r"^20\d{2}년도?", "", s)
    s = re.sub(r"\(해설\)", "", s)
    s = s.replace("자격검증", "자격검정")
    s = re.sub(r"[\s_\-.,·․•ㆍ･∙‧\u119e()]+", "", s)
    return s.lower()


def _disambiguate_colliding_doc_types(
    conn: sqlite3.Connection,
    state_meta: dict[str, dict[str, str]],
    settled_orgs: Iterable[str] = (),
) -> int:
    """동일 (org_name, doc_type)으로 충돌한 서로 다른 독립 규정들을 자동 분리합니다 (R02).

    동일 규정의 연도별 개정이력(예: 대한태권도협회 겨루기경기규칙, 대한체육회 정관)은 건드리지 않습니다.
    settled_orgs는 기존 DB에서 통째로 옮긴 단체입니다. 이전 구축에서 분리와 판본 통합이 모두 끝났으므로,
    다시 나누면 통합해 둔 옛 판본이 별개의 현행 규정으로 떨어져 나옵니다.
    """
    settled = set(settled_orgs)
    groups = conn.execute(
        """
        SELECT org_name, doc_type
        FROM regulations
        GROUP BY org_name, doc_type
        HAVING COUNT(*) > 1
        """
    ).fetchall()
    renamed_count = 0

    for org_name, shared_doc_type in groups:
        if org_name in settled:
            continue
        # 초대형 합본 규정집('규정집')은 normalize_doc_type이 의도적으로 통합한 판본군이므로 재분리 제외 (R02)
        if shared_doc_type == "규정집":
            continue
        rows = conn.execute(
            """
            SELECT r.id, r.source_file, r.effective_date, r.article_count,
                   (SELECT a.content FROM articles a WHERE a.regulation_id = r.id ORDER BY a.id ASC LIMIT 1) AS first_content
            FROM regulations r
            WHERE r.org_name = ? AND r.doc_type = ?
            ORDER BY r.effective_date DESC, r.id DESC
            """,
            [org_name, shared_doc_type],
        ).fetchall()
        if rows and all((r[3] or 0) >= 300 for r in rows):
            continue

        # 1) 게시글 제목의 괄호 구분자(종목/부별: 노르딕복합, 초등부저학년 등)가 2종 이상 다르면 괄호 구분자 부여
        qual_by_id: dict[int, str] = {}
        for r_id, sf, _, _, _ in rows:
            rec = state_meta.get(sf, {})
            quals = [q for q in _extract_title_qualifiers(rec.get("title", "")) if not q.isdigit() and not re.search(r"\d{4,}", q)]
            if quals:
                qual_by_id[r_id] = quals[0]
        distinct_quals = {q.lower() for q in qual_by_id.values()}
        if len(distinct_quals) >= 2 and len(qual_by_id) >= len(rows) - 1:
            for r_id, sf, _, _, _ in rows:
                q = qual_by_id.get(r_id)
                if not q:
                    continue
                new_doc = f"{shared_doc_type}({q})"
                new_cat = classify_regulation_category(org_name, new_doc)
                conn.execute(
                    "UPDATE regulations SET doc_type = ?, category = ? WHERE id = ?",
                    [new_doc, new_cat, r_id],
                )
                conn.execute(
                    "UPDATE articles SET doc_type = ?, category = ? WHERE regulation_id = ?",
                    [new_doc, new_cat, r_id],
                )
                renamed_count += 1
            continue

        # 2) 본문 첫 줄 제목 또는 원본 파일명에서 실제 독립 규정명이 2종 이상 구분되면 분리
        cand_by_id: dict[int, str] = {}
        for r_id, sf, _, _, first_content in rows:
            rec = state_meta.get(sf, {})
            pre_title = _extract_preamble_reg_title(first_content or "", org_name)
            orig_title = _clean_reg_title_candidate(rec.get("original_filename", ""), org_name)
            # 원본 파일명에 유효한 규정 접미사나 종목 괄호((야구)/(소프트볼))가 있으면 보조 참조
            if pre_title:
                chosen = pre_title
            elif orig_title and (RE_TITLE_SUFFIX.search(orig_title) or "(" in orig_title):
                chosen = orig_title
            else:
                chosen = ""
            if chosen:
                cand_by_id[r_id] = chosen

        distinct_subjects = {_subject_key(t) for t in cand_by_id.values() if _subject_key(t)}
        if len(distinct_subjects) < 2:
            # 그룹 내 모든 파일이 본문 전문에서 동일한 정식 제목을 가리키고 파일명과 1글자 오타만 다르면 정식 제목으로 통일
            if len(distinct_subjects) == 1 and len(cand_by_id) == len(rows):
                pre_titles = {
                    _extract_preamble_reg_title(first_content or "", org_name)
                    for _, _, _, _, first_content in rows
                }
                pre_titles.discard("")
                if len(pre_titles) == 1:
                    unanimous = next(iter(pre_titles))
                    if (
                        len(unanimous) == len(shared_doc_type) >= 8
                        and sum(a != b for a, b in zip(unanimous, shared_doc_type)) == 1
                    ):
                        existing_docs = {
                            r[0]
                            for r in conn.execute(
                                "SELECT DISTINCT doc_type FROM regulations WHERE org_name = ?",
                                [org_name],
                            ).fetchall()
                        }
                        if unanimous not in existing_docs:
                            new_cat = classify_regulation_category(org_name, unanimous)
                            for r_id, _, _, _, _ in rows:
                                conn.execute(
                                    "UPDATE regulations SET doc_type = ?, category = ? WHERE id = ?",
                                    [unanimous, new_cat, r_id],
                                )
                                conn.execute(
                                    "UPDATE articles SET doc_type = ?, category = ? WHERE regulation_id = ?",
                                    [unanimous, new_cat, r_id],
                                )
                                renamed_count += 1
            continue

        shared_key = _subject_key(shared_doc_type)
        # 기존 (org_name, doc_type)과 충돌하지 않도록 현재 단체의 규정명 집합 확인
        existing_docs = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT doc_type FROM regulations WHERE org_name = ?",
                [org_name],
            ).fetchall()
        }
        for r_id, sf, _, _, first_content in rows:
            cand = cand_by_id.get(r_id)
            if not cand:
                continue
            cand_key = _subject_key(cand)
            # 그룹 대표 규정명과 본질적으로 같은 주 규정은 원래 doc_type 유지(기존 호출 호환)
            if cand_key == shared_key:
                continue
            # 예: '제107회전국체육대회(일반부·18세이하부)운영규정'처럼 shared_doc_type 핵심을 그대로 포함하면서
            # 소프트볼 등 이질 키워드가 아닌 경우 주 규정으로 유지
            if shared_key in cand_key and not any(k in cand for k in _SUB_REG_DISAMBIG_KEYWORDS):
                continue
            # 본문 상단(첫 5줄)에 이미 그룹 대표 규정명이 명시되어 있으면 동일 규정의 판본으로 유지
            head_key = _subject_key(" ".join((first_content or "").splitlines()[:5]))
            if len(shared_key) >= 4 and shared_key in head_key and not any(k in cand for k in _SUB_REG_DISAMBIG_KEYWORDS):
                continue
            new_doc = cand
            if new_doc in existing_docs and new_doc != shared_doc_type:
                continue
            new_cat = classify_regulation_category(org_name, new_doc)
            conn.execute(
                "UPDATE regulations SET doc_type = ?, category = ? WHERE id = ?",
                [new_doc, new_cat, r_id],
            )
            conn.execute(
                "UPDATE articles SET doc_type = ?, category = ? WHERE regulation_id = ?",
                [new_doc, new_cat, r_id],
            )
            existing_docs.add(new_doc)
            renamed_count += 1

    return renamed_count


def _collapse_shadow_repeats(text: str) -> str:
    """PDF 그림자/볼드 중복 렌더링(예: '대대대...한한한...')을 단일 문자로 축약."""
    return re.sub(r"(.)\1{4,}", r"\1", text)


def recover_doc_title(org_name: str, doc_type: str, chunks: list[dict[str, Any]]) -> str:
    """'PDF'·'미상규정'·단체명 동일 제목·어중 절단('관...')·조사 절단처럼 깨진 규정 제목을 본문에서 복원합니다 (R04)."""
    dt = unicodedata.normalize("NFC", doc_type or "").strip()
    if not chunks or not dt:
        return doc_type

    first = chunks[0]
    first_content = first.get("content", "") or ""
    compact_dt = re.sub(r"\s+", "", dt)
    compact_org = re.sub(r"\s+", "", unicodedata.normalize("NFC", org_name or ""))
    is_broken = bool(RE_BROKEN_TITLE.match(dt))
    is_eq_org = bool(compact_org and compact_dt == compact_org)
    is_trunc_particle = bool(RE_TRUNCATED_PARTICLE_TITLE.search(compact_dt))
    is_unbalanced = _has_unbalanced_brackets(compact_dt)
    head_compact = re.sub(r"\s+", "", "".join(first_content.splitlines()[:3]))
    is_orphan_hall = (
        compact_org.endswith("체육회")
        and compact_dt.startswith("관")
        and not compact_dt.startswith("관리단체")  # '체육회 관리단체…'를 '체육회관 …'의 절단으로 오인하지 않도록
        and (f"{compact_org}관" in head_compact or "체육회관" in head_compact)
    )
    if not (is_broken or is_eq_org or is_trunc_particle or is_unbalanced or is_orphan_hall):
        return doc_type

    lines = [
        _collapse_shadow_repeats(line.strip())
        for line in first_content.splitlines()
        if line.strip()
    ]

    # 조문이 없는 홍보물은 구호가 제목에 남아야 뒤 단계에서 비규정으로 걸러지므로, 조문이 있을 때만 구호 줄을 건너뛴다
    has_articles = any(c.get("chunk_type") == "article" for c in chunks)
    if first.get("chunk_type") == "preamble":
        candidates: list[str] = []
        for line in lines[:6]:
            if "---|" in line:
                continue
            if line.startswith("|") and line.endswith("|"):
                raw_cells = [c.strip() for c in line.strip("|").split("|")]
                if (
                    len(raw_cells) == 1
                    and raw_cells[0]
                    and "<br>" not in raw_cells[0].lower()
                    and not re.fullmatch(r"[-:\s]+", raw_cells[0])
                ):
                    line = raw_cells[0]
                else:
                    continue
            elif line.startswith("|"):
                continue
            if RE_DATE_ONLY_LINE.match(line) or RE_AGENDA_PREFIX.match(line) or (has_articles and RE_COVER_NOISE.search(line)):
                continue
            if line.startswith(("제정", "개정", "전면개정", "전부개정", "(명칭개정")):
                break
            if re.sub(r"[\W_]+", "", line).startswith("목차"):  # '목 차', '◇ 목차 ◇'
                break
            compact = re.sub(r"\s+", "", line)
            compact = RE_CORP_PREFIX.sub("", compact)
            compact = _strip_matching_outer_brackets(compact)
            compact = compact.strip("_·․•･.,;:-")
            if not compact or compact == org_name or _has_unbalanced_brackets(compact):
                continue
            compact = _strip_org_prefix_safely(compact, org_name)
            if not candidates or candidates[-1] != compact:
                candidates.append(compact)
            if RE_TITLE_SUFFIX.search(compact):
                break
        if candidates:
            merged = (
                "".join(candidates[:2])
                if (len(candidates) >= 2 and not RE_TITLE_SUFFIX.search(candidates[0]))
                else candidates[0]
            )
            if 2 <= len(merged) <= 45 and (not is_trunc_particle or bool(RE_TITLE_SUFFIX.search(merged))):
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


def _fix_language_label(doc_type: str, chunks: list[dict[str, Any]]) -> str:
    """영문 원문에 '한글판' 제목이 붙은 경우 '영문판'으로 고칩니다. 한글판과 제목이 같으면 한쪽이 구판으로 표시됩니다."""
    if "한글판" not in doc_type:
        return doc_type
    text = "".join(str(c.get("content") or "") for c in chunks)
    if len(text) >= 1_000 and len(re.findall(r"[가-힣]", text)) < len(text) * 0.02:
        return doc_type.replace("한글판", "영문판")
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
    legacy_warning TEXT NOT NULL DEFAULT '',
    source_url TEXT NOT NULL DEFAULT ''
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
-- 규정별 조항 존재 확인·조회(판본 동적 최신 판정 등)가 articles 전체를 스캔하지 않도록 (v0.7.13)
CREATE INDEX idx_articles_regulation ON articles(regulation_id);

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
_RE_FUTURE_DATE_PAT = r"(20\d{2})\s*[.\-년/]\s*(\d{1,2})\s*[.\-월/]\s*(\d{1,2})\s*\.?\s*일?"
_RE_DOC_SUBJECT_PAT = r"(?:이|본|동)\s*(?:규정|정관|규약|규칙|세칙|지침|내규|요강|요령|기준|준칙)(?:은|는)"
RE_FUTURE_EFFECTIVE_DATE = re.compile(
    r"(?:"
    + _RE_DOC_SUBJECT_PAT
    + r"\s*|제\s*\d+\s*조\s*\(\s*시행일\s*\)\s*(?:①\s*)?(?:"
    + _RE_DOC_SUBJECT_PAT
    + r"\s*)?)"
    + _RE_FUTURE_DATE_PAT
    + r"\s*(?:부터|로부터)?\s*시행"
)
_RE_PROVISO_PREFIX = re.compile(r"(?:다만|단\s*,)\s*$")
_EN_MONTHS = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
_EN_MONTH_PAT = "|".join(_EN_MONTHS.keys())
_EN_EFF_LABEL_PAT = (
    r"(?:in\s+force|effective\s+(?:date|from)|valid\s+from|"
    r"comes?\s+into\s+force(?:\s+on)?|entry\s+into\s+force)"
)
RE_EN_FUTURE_DMY_SLASH = re.compile(
    _EN_EFF_LABEL_PAT + r"\s*:?\s*(\d{1,2})[/.\-](\d{1,2})[/.\-](20\d{2})\b",
    re.IGNORECASE,
)
RE_EN_FUTURE_ISO = re.compile(
    _EN_EFF_LABEL_PAT + r"\s*:?\s*(20\d{2})[/.\-](\d{1,2})[/.\-](\d{1,2})\b",
    re.IGNORECASE,
)
RE_EN_FUTURE_DMY_WORD = re.compile(
    _EN_EFF_LABEL_PAT + r"\s*:?\s*(\d{1,2})(?:st|nd|rd|th)?\s+(" + _EN_MONTH_PAT + r")\s+(20\d{2})\b",
    re.IGNORECASE,
)
RE_EN_FUTURE_MDY_WORD = re.compile(
    _EN_EFF_LABEL_PAT + r"\s*:?\s*(" + _EN_MONTH_PAT + r")\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(20\d{2})\b",
    re.IGNORECASE,
)
RE_EN_DATE_DMY = re.compile(
    r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(19\d{2}|20\d{2})\b",
    re.IGNORECASE,
)
RE_EN_DATE_MY = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(19\d{2}|20\d{2})\b",
    re.IGNORECASE,
)


def _valid_yyyymmdd(y: int, m: int, d: int) -> str | None:
    """달력상 유효한 날짜만 YYYYMMDD 문자열로 반환합니다."""
    try:
        datetime(y, m, d)
    except ValueError:
        return None
    return f"{y:04d}{m:02d}{d:02d}"


def _extract_future_effective_dates(
    chunks: list[dict[str, Any]],
    bound_date: str,
    future_max: str,
) -> list[str]:
    """부칙(국문) 및 표지·전문(영문 국제규정)에서 문서 전체의 미래 시행일을 추출합니다.

    경과조치나 '다만, 제○조는 ...' 같은 일부 조항 예외는 제외합니다.
    """
    found: list[str] = []

    # 1) 국문 부칙의 문서 전체 시행일 조항
    for c in chunks:
        if c.get("chunk_type") != "addendum":
            continue
        t = str(c.get("content", "") or "")
        for m in RE_FUTURE_EFFECTIVE_DATE.finditer(t):
            prefix_ctx = t[max(0, m.start() - 15) : m.start()]
            if _RE_PROVISO_PREFIX.search(prefix_ctx):
                continue
            cand = _valid_yyyymmdd(int(m.group(1)), int(m.group(2)), int(m.group(3)))
            if cand and bound_date < cand <= future_max:
                found.append(cand)

    # 2) 영문 국제규정 표지·전문의 명시적 시행일 ('In Force: DD/MM/YYYY', 'Effective Date: ...')
    front_texts = [str(c.get("content", "") or "")[:2500] for c in chunks if c.get("chunk_type") == "preamble"]
    if chunks and chunks[0].get("chunk_type") != "preamble":
        front_texts.append(str(chunks[0].get("content", "") or "")[:2500])

    for t in front_texts:
        for d_s, m_s, y_s in RE_EN_FUTURE_DMY_SLASH.findall(t):
            a, b, y = int(d_s), int(m_s), int(y_s)
            # 국제 스포츠 연맹 표준은 DD/MM/YYYY; 두 번째 수가 12 초과이면 MM/DD/YYYY 폴백
            cand = _valid_yyyymmdd(y, b, a) if b <= 12 else _valid_yyyymmdd(y, a, b)
            if cand and bound_date < cand <= future_max:
                found.append(cand)
        for y_s, m_s, d_s in RE_EN_FUTURE_ISO.findall(t):
            cand = _valid_yyyymmdd(int(y_s), int(m_s), int(d_s))
            if cand and bound_date < cand <= future_max:
                found.append(cand)
        for d_s, mon_s, y_s in RE_EN_FUTURE_DMY_WORD.findall(t):
            cand = _valid_yyyymmdd(int(y_s), _EN_MONTHS[mon_s.lower()], int(d_s))
            if cand and bound_date < cand <= future_max:
                found.append(cand)
        for mon_s, d_s, y_s in RE_EN_FUTURE_MDY_WORD.findall(t):
            cand = _valid_yyyymmdd(int(y_s), _EN_MONTHS[mon_s.lower()], int(d_s))
            if cand and bound_date < cand <= future_max:
                found.append(cand)

    return found


def _extract_dates_from_text(text: str, max_date: str | None = None) -> list[str]:
    """텍스트에서 유효한 YYYYMMDD 날짜 후보를 추출합니다."""
    effective_max = max_date or _today_kst_yyyymmdd()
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


_RE_EXTERNAL_LAW_LINE = re.compile(
    r"(?:국민체육진흥법|민법|상법|형법|근로기준법|공직자윤리법|청탁금지법|이해충돌방지법|"
    r"국가공무원법|지방공무원법|공공기관의\s*운영에\s*관한\s*법률|법률\s*제\d+호|대통령령\s*제\d+호|문화체육관광부령)"
)
_RE_PREAMBLE_REV_CUE = re.compile(
    r"(?:제\s*정|개\s*정|전\s*면\s*개\s*정|전\s*부\s*개\s*정|일\s*부\s*개\s*정|"
    r"최\s*종\s*개\s*정|명칭\s*개정|승\s*인|공\s*포|의\s*결|시\s*행)"
)
_RE_ADDENDUM_HEADER_DATE = re.compile(
    r"부\s*칙\s*[<〈\[【(（][^>〉\]】)）\n]{0,45}"
    r"(19\d{2}|20\d{2})\s*[.\-년/]\s*(\d{1,2})\s*[.\-월/]\s*(\d{1,2})"
)
_RE_ADDENDUM_ENACT_LINE = re.compile(
    r"(?:(?:이|본|동)\s*(?:규정|정관|규약|규칙|세칙|지침|내규|요강|요령|기준|준칙|강령)"
    r"(?:의\s*(?:제정|개정|시행))?[은는][^\n]{0,60}(?:시행|적용)|"
    r"개정\s*(?:규정|정관|규약|규칙|세칙|지침|내규|요강|요령|기준|준칙)\s*시행[은는][^\n]{0,70}(?:시행|적용)|"
    r"^(?:제\s*정|개\s*정|전\s*면\s*개\s*정|전\s*부\s*개\s*정|일\s*부\s*개\s*정|부\s*칙))"
)
_RE_PROVISO_OR_SUNSET = re.compile(r"(?:까지\s*효력|유예|다만|단\s*,)")
_RE_INLINE_AMEND_TAG = re.compile(
    r"[<〈\[(]\s*(?:개\s*정|전\s*부\s*개\s*정|일\s*부\s*개\s*정|전\s*문\s*개\s*정|신\s*설|본조신설|제목개정|규정명\s*변경)"
    r"\s*[:：,]?\s*([^>〉\]\)\n]{4,60})[>〉\]\)]"
)
_RE_FORM_START_IN_ADDENDUM = re.compile(
    r"^\s*(?:[\[<〈(（]\s*)?(?:별\s*지\s*(?:제\s*)?\d*\s*호?\s*서식|서식\s*\d+|별\s*지\s*제?\s*\d+\s*호)"
)
_RE_PLACEHOLDER_REV_DATE = re.compile(
    r"(?:(20\d{2})\s*[.\-년/]\s*(?:(0?[1-9]|1[0-2])\s*[.\-월/]\s*00|00\s*[.\-월/]\s*00)"
    r"|[‘’'＇]\s*(\d{2})\s*[.\-년/]\s*(?:(0?[1-9]|1[0-2])\s*[.\-월/]\s*00|00\s*[.\-월/]\s*00))"
)
_RE_BLANK_TEMPLATE_DATE = re.compile(r"(?:0000\s*[.\-년/]\s*00|0000\s*년)")


def _extract_preamble_revision_dates(chunks: list[dict[str, Any]], max_date: str) -> list[str]:
    """전문(첫 청크 상단 2,500자)의 명시적 제정·개정·승인·시행 연혁 줄에서 유효한 YYYYMMDD 날짜를 추출합니다."""
    if not chunks:
        return []
    head = str(chunks[0].get("content", "") or "")[:2500]
    max_year = int(max_date[:4])
    found: list[str] = []
    for raw_ln in head.splitlines():
        s = raw_ln.strip()
        if not s or len(s) > 140:
            continue
        if _RE_EXTERNAL_LAW_LINE.search(s) or _RE_PROVISO_OR_SUNSET.search(s):
            continue
        if not _RE_PREAMBLE_REV_CUE.search(s):
            continue
        for y_s, m_s, d_s in RE_KO_DATE.findall(s):
            y, m, d = int(y_s), int(m_s), int(d_s)
            if 1990 <= y <= max_year:
                cand = _valid_yyyymmdd(y, m, d)
                if cand and cand <= max_date:
                    found.append(cand)
    return found


def _extract_addendum_revision_dates(chunks: list[dict[str, Any]], max_date: str) -> list[str]:
    """부칙 청크의 헤더 날짜(<YYYY.M.D.>) 및 문서 전체 시행·개정 줄에서 유효한 YYYYMMDD 날짜를 추출합니다."""
    max_year = int(max_date[:4])
    found: list[str] = []
    for c in chunks:
        if c.get("chunk_type") != "addendum":
            continue
        text = str(c.get("content", "") or "")
        for y_s, m_s, d_s in _RE_ADDENDUM_HEADER_DATE.findall(text):
            y, m, d = int(y_s), int(m_s), int(d_s)
            if 1990 <= y <= max_year:
                cand = _valid_yyyymmdd(y, m, d)
                if cand and cand <= max_date:
                    found.append(cand)
        for raw_ln in text.splitlines():
            s = raw_ln.strip()
            if not s or len(s) > 160:
                continue
            if _RE_EXTERNAL_LAW_LINE.search(s) or _RE_PROVISO_OR_SUNSET.search(s):
                continue
            if not _RE_ADDENDUM_ENACT_LINE.search(s):
                continue
            for y_s, m_s, d_s in RE_KO_DATE.findall(s):
                y, m, d = int(y_s), int(m_s), int(d_s)
                if 1990 <= y <= max_year:
                    cand = _valid_yyyymmdd(y, m, d)
                    if cand and cand <= max_date:
                        found.append(cand)
    return found


def _extract_inline_revision_dates(chunks: list[dict[str, Any]], max_date: str) -> list[str]:
    """본문 조항·별표의 인라인 개정·신설 태그('<개정 2024. 9. 10.>', '<신설 2023. 06. 19.>')에서 최신 개정일을 추출합니다 (R01)."""
    max_year = int(max_date[:4])
    found: list[str] = []
    for c in chunks:
        if c.get("chunk_type") not in ("article", "annex"):
            continue
        text = str(c.get("content", "") or "")
        if not text or _RE_BLANK_TEMPLATE_DATE.search(text):
            continue
        for m_tag in _RE_INLINE_AMEND_TAG.finditer(text):
            inner = m_tag.group(1)
            for y_s, m_s, d_s in RE_KO_DATE.findall(inner):
                y, m, d = int(y_s), int(m_s), int(d_s)
                if 1990 <= y <= max_year:
                    cand = _valid_yyyymmdd(y, m, d)
                    if cand and cand <= max_date:
                        found.append(cand)
    return found


def _extract_placeholder_revision_ym(chunks: list[dict[str, Any]]) -> list[tuple[int, int]]:
    """전문 연혁 줄·부칙(별지 서식 시작 이전)·본문 인라인 개정 태그에서 미기입 '00'일/월 개정일(예: '2025. 00. 00.', '‘24. 10. 00.')의 (연, 월)을 추출합니다 (R01).

    별지 서식 내 빈 날짜 칸('2024 년 00 월 00 일')이나 예시 템플릿('2000. 00. 00', '0000.00.00')은 제외합니다.
    """
    found: list[tuple[int, int]] = []

    def _scan_line(s: str) -> None:
        if _RE_BLANK_TEMPLATE_DATE.search(s):
            return
        for m in _RE_PLACEHOLDER_REV_DATE.finditer(s):
            if m.group(1):
                py = int(m.group(1))
                pm = int(m.group(2)) if m.group(2) else 0
            else:
                yy = int(m.group(3))
                if not (5 <= yy <= 35):
                    continue
                py = 2000 + yy
                pm = int(m.group(4)) if m.group(4) else 0
            if py >= 2005:
                found.append((py, pm))

    if chunks:
        head = str(chunks[0].get("content", "") or "")[:2500]
        for raw_ln in head.splitlines():
            s = raw_ln.strip()
            if not s or len(s) > 140:
                continue
            if _RE_FORM_START_IN_ADDENDUM.match(s):
                break
            if _RE_PREAMBLE_REV_CUE.search(s) or "부칙" in s.replace(" ", ""):
                _scan_line(s)

    for c in chunks:
        ctype = c.get("chunk_type")
        text = str(c.get("content", "") or "")
        if not text:
            continue
        if ctype == "addendum":
            for raw_ln in text.splitlines():
                s = raw_ln.strip()
                if not s:
                    continue
                if _RE_FORM_START_IN_ADDENDUM.match(s):
                    break
                if len(s) <= 160:
                    _scan_line(s)
        elif ctype in ("article", "annex"):
            for m_tag in _RE_INLINE_AMEND_TAG.finditer(text):
                _scan_line(m_tag.group(1))

    return found


def recover_doc_meta(
    org_name: str,
    doc_type: str,
    effective_date: str,
    source_file: str,
    chunks: list[dict[str, Any]],
    crawl_date: str = "",
    as_of: str | None = None,
) -> tuple[str, str]:
    """해시 접미사 파일명 정리 및 본문 부칙/개정연혁 기반 시행일 역추출.

    crawl_date는 파일을 받은 날(YYYYMMDD)로, DB를 다른 날 다시 만들어도 수집일을 시행일로 굳히지 않게 합니다.
    """
    clean_doc = doc_type
    clean_date = effective_date

    # 1) 파일명 끝 해시 접미사(단체명_규정명_YYYYMMDD_hash.ext) 복구
    m_hash = RE_HASH_SOURCE_FILE.match(source_file)
    if m_hash:
        if clean_date == "00000000":
            clean_date = m_hash.group(3)
        if clean_doc.startswith(f"{org_name}_") and m_hash.group(3) in clean_doc:
            clean_doc = m_hash.group(2)

    # 2) 시행일 역추출:
    #    - 문서 전체 미래 시행일(부칙 시행일 / 영문 표지 In Force 등)은 파일명에 게시일·업로드일이 있더라도 항상 우선 반영
    #    - 수집일 대체(crawl_placeholder_dates) 경로는 부칙·전문 개정연혁·본문 인라인 개정 태그를 합산해 최신 개정일 누락 차단 (R01)
    #    - 비-수집일 파일명 날짜도 본문 전문·부칙·인라인 개정일과 대조해 더 최신 개정일이나
    #      전문·부칙이 교차 확인하는 구판의 게시일 역전을 차단하되, 미기입 '00'일/월 최신 개정 표기가 있으면 후퇴 금지 (R01)
    today_str = _today_kst_yyyymmdd(as_of)
    crawl_placeholder_dates = {"00000000", "20261213"}
    if as_of is None:
        crawl_placeholder_dates.add(today_str)
    if crawl_date:
        crawl_placeholder_dates.add(crawl_date)

    if chunks:
        bound_date = today_str if clean_date == "00000000" else max(clean_date, today_str)
        future_max = f"{int(today_str[:4]) + 2}1231"
        future_eff_dates: list[str] = []
        if clean_date in crawl_placeholder_dates or clean_date <= today_str:
            future_eff_dates = _extract_future_effective_dates(chunks, bound_date=bound_date, future_max=future_max)

        if future_eff_dates:
            clean_date = max(future_eff_dates)
        elif clean_date in crawl_placeholder_dates:
            addendum_texts = [c.get("content", "") for c in chunks if c.get("chunk_type") == "addendum"]
            all_dates: list[str] = []
            for t in addendum_texts:
                all_dates.extend(_extract_dates_from_text(t, max_date=bound_date))
            # 부칙에 과거 제정일만 남아 있더라도 전문 개정연혁 및 본문 인라인 개정일을 항상 함께 반영
            all_dates.extend(_extract_preamble_revision_dates(chunks, max_date=bound_date))
            all_dates.extend(_extract_inline_revision_dates(chunks, max_date=bound_date))
            if not all_dates:
                fallback_texts = [
                    chunks[0].get("content", "")[:2000],
                    chunks[-1].get("content", "")[-2000:] if len(chunks) > 1 else "",
                ]
                for t in fallback_texts:
                    all_dates.extend(_extract_dates_from_text(t, max_date=bound_date))

            if all_dates:
                if clean_date != "00000000":
                    if clean_date not in all_dates:
                        past = [d for d in all_dates if d < clean_date]
                        if past:
                            clean_date = max(past)
                        elif clean_date in crawl_placeholder_dates:
                            clean_date = "00000000"
                else:
                    clean_date = max(all_dates)
            elif clean_date != "00000000":
                clean_date = "00000000"
        elif clean_date <= today_str:
            pre_rev = _extract_preamble_revision_dates(chunks, max_date=today_str)
            add_rev = _extract_addendum_revision_dates(chunks, max_date=today_str)
            inline_rev = _extract_inline_revision_dates(chunks, max_date=today_str)
            doc_rev = pre_rev + add_rev + inline_rev
            if doc_rev:
                max_rev = max(doc_rev)
                if max_rev > clean_date:
                    clean_date = max_rev
                elif max_rev < clean_date:
                    has_addendum = any(c.get("chunk_type") == "addendum" for c in chunks)
                    corroborated_older = bool(pre_rev and add_rev) or (
                        bool(pre_rev) and has_addendum and (int(clean_date[:4]) - int(max_rev[:4]) >= 2)
                    )
                    if corroborated_older:
                        scan_pool = [str(chunks[0].get("content", "") or "")[:2500]] + [
                            str(c.get("content", "") or "")
                            for c in chunks
                            if c.get("chunk_type") == "addendum"
                        ]
                        any_newer_or_eq = any(
                            d >= clean_date
                            for t in scan_pool
                            for d in _extract_dates_from_text(t, max_date=today_str)
                        )
                        max_rev_ym = (int(max_rev[:4]), int(max_rev[4:6]))
                        clean_y, clean_m = int(clean_date[:4]), int(clean_date[4:6])
                        has_newer_placeholder_rev = any(
                            (py, pm if pm else 12) > max_rev_ym
                            and (
                                (pm == 0 and py == clean_y)
                                or (pm > 0 and (py, pm) <= (clean_y, clean_m))
                            )
                            for py, pm in _extract_placeholder_revision_ym(chunks)
                        )
                        if not any_newer_or_eq and not has_newer_placeholder_rev:
                            clean_date = max_rev

    clean_doc, clean_date = _normalize_edition_doc_type(clean_doc, clean_date)
    return clean_doc, clean_date


RE_EDITION_CYCLE_PREFIX = re.compile(r"^((?:19|20)\d{2})((?:19|20)\d{2})(?=[가-힣A-Za-z])")
RE_EDITION_CATALOG_PREFIX = re.compile(
    r"^(?!19\d\d\b|20\d\d\b)\d{1,5}(?:-\d{1,3})?[._\-]\s*(?=[가-힣]{2}|[A-Za-z]{3}|제\d{1,3}차)"
)
RE_EDITION_ORDINAL_PREFIX = re.compile(r"^제\d{1,3}차_?(?=[가-힣A-Za-z])")
RE_EDITION_ORDINAL_SUFFIX = re.compile(r"(?<=(?:정관|규정|규칙|지침|세칙|내규|요강|규약))_?제?\d{1,3}차$")
RE_EDITION_REV_SUFFIX = re.compile(
    r"(?:_?최종|(?<!\d)\d{4}년(?:\d{1,2}월)?(?:일부|전부|전면)?개정본|"
    r"_?(?:일부|전부|전면)?개정안(?:_?전문)?(?:_?문체부_?승인)?[\d.\-_]*)$"
)
RE_EDITION_AMEND_CHARTER = re.compile(r"^개정(정관)_?전문[\d.\-_]*$")
RE_LEADING_YEAR_PREFIX = re.compile(r"^(?:(?:19|20)\d{2}(?:년도?)?|[‘’'＇]\d{2}년(?:도)?)(?=[가-힣])")
RE_EDITION_LEADING_KO_DATE = re.compile(
    r"^((?:19|20)\d{2})\s*년\s*(\d{1,2})\s*월\s*(\d{1,2})\s*일[\s._\-]*(?=[가-힣]{2})"
)
RE_EDITION_LEADING_MD_PREFIX = re.compile(
    r"^(?:1[0-2]|0?[1-9])\.(?:3[01]|[12]\d|0?[1-9])[\s._\-]*(?=(?:협회|연맹|체육회)?(?:정관|규약|규정|규칙|세칙|지침|내규))"
)
RE_EDITION_BRACKET_HIST = re.compile(
    r"[\s_]*[\(\[［][^()\[\]［］]*(?:제정|개정|시행|승인|공포|수정|확정|현행|\d{2,4}[.\-/]\d{1,2}[.\-/]\d{1,2})[^()\[\]［］]*[\)\]］]$"
)
RE_EDITION_TRAILING_DOT_DATE = re.compile(
    r"[\s._\-]*((?:19|20)?\d{2})\.\s*(\d{1,2})\.\s*(\d{1,2})\.?"
    r"(?:[\s._\-]*(?:(?:일부|전부|전면|신규|부분)?(?:개정|제정|수정|시행|승인|공포|확정|변경)(?:본|안|공고)?|"
    r"(?:대한|시도|시·도)?체육회\s*승인|문체부\s*승인|게시용|공고|전문|\d{1,2}))*$"
)
RE_EDITION_TRAILING_COMPACT_DATE = re.compile(
    r"(?<!\d)[\s._\-]*((?:19|20)\d{2})(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])"
    r"(?:[\s._\-]*(?:(?:일부|전부|전면)?(?:개정|제정|수정|시행|승인)(?:본|안)?|게시용|공고))*$"
)
RE_EDITION_TRAILING_META_AFTER_SUFFIX = re.compile(
    r"(?<=(?:정관|규정|규칙|지침|세칙|내규|요강|요령|규약|기준|준칙|강령))"
    r"(?:[\s._\-]*(?:제?\d{1,3}차|전문|일부개정|전부개정|전면개정|개정본|개정안|개정|제정|수정본|최종|홈페이지|공고|\d{1,2}게시용|게시용))+$"
)


def _normalize_edition_doc_type(doc_type: str, effective_date: str) -> tuple[str, str]:
    """규정명 앞뒤에 붙은 판본·차수·분류번호·개정본·개정안·날짜·괄호 이력 표기와 선두 연도 주기를 정규화합니다."""
    dt = unicodedata.normalize("NFC", doc_type or "").strip()
    eff = effective_date
    if not dt:
        return dt, eff

    # 말미에 붙은 UI 파일크기·게시판 어미·폐지 꼬리표가 단독 호출 시에도 먼저 제거되도록 보장
    for pre_pat in (RE_BOARD_POLITE_SUFFIX, RE_UI_TRAILING_LABEL, RE_UI_TRAILING_BOARD_NOTICE, RE_REPEALED_SUFFIX):
        stripped_pre = pre_pat.sub("", dt).strip(" _-")
        if len(stripped_pre) >= 2:
            dt = stripped_pre

    m_charter = RE_EDITION_AMEND_CHARTER.match(dt)
    if m_charter:
        dt = m_charter.group(1)

    # 규정집 편제/분류번호 접두사 제거 (예: '111.기금관리규정' -> '기금관리규정', '160-생활체육위원회규정' -> '생활체육위원회규정')
    stripped_catalog = RE_EDITION_CATALOG_PREFIX.sub("", dt).strip(" _-")
    if stripped_catalog and len(stripped_catalog) >= 2 and not stripped_catalog.isdigit():
        dt = stripped_catalog

    stripped_ord_prefix = RE_EDITION_ORDINAL_PREFIX.sub("", dt).strip(" _-")
    if stripped_ord_prefix and len(stripped_ord_prefix) >= 2:
        dt = stripped_ord_prefix

    m_lead_ko_date = RE_EDITION_LEADING_KO_DATE.match(dt)
    if m_lead_ko_date:
        rest = dt[m_lead_ko_date.end():].strip(" _-")
        if len(rest) >= 2:
            parsed_eff = _valid_yyyymmdd(
                int(m_lead_ko_date.group(1)),
                int(m_lead_ko_date.group(2)),
                int(m_lead_ko_date.group(3)),
            )
            dt = rest
            if parsed_eff and eff == "00000000":
                eff = parsed_eff

    m_lead_md = RE_EDITION_LEADING_MD_PREFIX.match(dt)
    if m_lead_md:
        rest = dt[m_lead_md.end():].strip(" _-")
        if len(rest) >= 2:
            dt = rest

    for _ in range(6):
        prev = dt
        for pat in (
            RE_EDITION_REV_SUFFIX,
            RE_EDITION_ORDINAL_SUFFIX,
            RE_EDITION_BRACKET_HIST,
            RE_EDITION_TRAILING_META_AFTER_SUFFIX,
            RE_UI_TRAILING_BOARD_NOTICE,
            RE_REPEALED_SUFFIX,
        ):
            cand = pat.sub("", dt).strip(" _-")
            if len(cand) >= 2 and not cand.isdigit():
                dt = cand

        m_dot = RE_EDITION_TRAILING_DOT_DATE.search(dt)
        if m_dot:
            cand = dt[: m_dot.start()].strip(" _-")
            if len(cand) >= 2 and not cand.isdigit():
                y_raw, m_raw, d_raw = int(m_dot.group(1)), int(m_dot.group(2)), int(m_dot.group(3))
                y_full = (2000 + y_raw) if y_raw < 100 else y_raw
                parsed_eff = _valid_yyyymmdd(y_full, m_raw, d_raw)
                if parsed_eff:
                    dt = cand
                    if eff == "00000000":
                        eff = parsed_eff

        m_cmp = RE_EDITION_TRAILING_COMPACT_DATE.search(dt)
        if m_cmp:
            cand = dt[: m_cmp.start()].strip(" _-")
            if len(cand) >= 2 and not cand.isdigit():
                parsed_eff = _valid_yyyymmdd(int(m_cmp.group(1)), int(m_cmp.group(2)), int(m_cmp.group(3)))
                if parsed_eff:
                    dt = cand
                    if eff == "00000000":
                        eff = parsed_eff

        if dt == prev:
            break

    m_cycle = RE_EDITION_CYCLE_PREFIX.match(dt)
    if m_cycle:
        start_year = int(m_cycle.group(1))
        end_year = int(m_cycle.group(2))
        if 1990 <= start_year <= end_year <= start_year + 10:
            rest = dt[m_cycle.end():].strip(" _-")
            if len(rest) >= 2:
                dt = rest
                if eff == "00000000":
                    eff = f"{start_year:04d}0101"

    return dt, eff


_RE_OLD_ORG_PREFIX_END = re.compile(r"(?:경기연맹|총협회|연합회|연맹|협회|체육회|위원회)$")
_RE_NON_SELF_ORG_PREFIX = re.compile(r"^(?:세계|국제|아시아|시군|회원시군|구군|회원|시도|전국)")


def _org_sport_stem(org: str) -> str:
    """단체명에서 법인·접두·접미어를 떼어낸 핵심 종목/지역 어간을 추출합니다."""
    s = re.sub(r"^(?:사단법인|재단법인)?(?:대한장애인|대한|한국|대한민국)", "", org)
    s = re.sub(r"(?:경기연맹|총협회|연합회|연맹|협회|체육회|회)$", "", s)
    return s.strip()


_ANNUAL_SERIES_ALIASES: tuple[tuple[str, str], ...] = (
    ("기금지원사업성과평가편람", "국민체육진흥기금지원사업성과평가편람"),
    ("법인예산및기금운용계획안편성지침", "법인예산및기금운용계획편성지침"),
)


def _merge_edition_year_prefixed_docs(
    conn: sqlite3.Connection,
    state_meta: dict[str, dict[str, str]] | None = None,
) -> int:
    """같은 단체에 표준 기본 규정명이 이미 있을 때 선두 연도·구명칭 접두·구두점 변형 판본을 하나로 통합합니다 (R01/R02/R05)."""
    rows = conn.execute("SELECT id, org_name, doc_type, source_file FROM regulations").fetchall()
    existing_by_org: dict[str, set[str]] = {}
    year_base_counts: dict[tuple[str, str], int] = {}
    for _, org_name, doc_type, _ in rows:
        existing_by_org.setdefault(org_name, set()).add(doc_type)
        m_yr = RE_LEADING_YEAR_PREFIX.match(doc_type)
        if m_yr:
            base_yr = doc_type[m_yr.end():].strip(" _-")
            if base_yr and base_yr != doc_type and len(base_yr) >= 4:
                year_base_counts[(org_name, base_yr)] = year_base_counts.get((org_name, base_yr), 0) + 1
    meta_map = state_meta or {}

    merged = 0
    for r_id, org_name, doc_type, source_file in rows:
        org_docs = existing_by_org.get(org_name, set())
        target_doc: str | None = None

        # 1) 선두 연도 판본 ('2024가맹기구규약준수국제표준' -> '가맹기구규약준수국제표준', 다년도 연례 편람·지침 포함)
        m = RE_LEADING_YEAR_PREFIX.match(doc_type)
        if m:
            base_doc = doc_type[m.end():].strip(" _-")
            if (
                base_doc
                and base_doc != doc_type
                and (base_doc in org_docs or (len(base_doc) >= 4 and year_base_counts.get((org_name, base_doc), 0) >= 2))
            ):
                target_doc = base_doc
                org_docs.add(base_doc)

        # 2) 동일 단체의 구 명칭/종목 접두 판본 통합 (정관 및 일반 규정 공통; 세계/국제/시군구 규정은 제외) (R05)
        if target_doc is None:
            stem = _org_sport_stem(org_name)
            if doc_type != "정관" and doc_type.endswith("정관") and "정관" in org_docs:
                prefix = doc_type[:-2].strip(" _-")
                if prefix and not _RE_NON_SELF_ORG_PREFIX.match(prefix):
                    if stem and len(stem) >= 2 and stem in prefix:
                        target_doc = "정관"
            if target_doc is None and stem and len(stem) >= 2:
                matching_bases = [
                    base
                    for base in org_docs
                    if base != doc_type
                    and len(base) >= 4
                    and RE_TITLE_SUFFIX.search(base)
                    and doc_type.endswith(base)
                ]
                for base in sorted(matching_bases, key=len, reverse=True):
                    prefix = doc_type[: -len(base)].strip(" _-·")
                    if (
                        prefix
                        and _RE_OLD_ORG_PREFIX_END.search(prefix)
                        and not _RE_NON_SELF_ORG_PREFIX.match(prefix)
                        and stem in prefix
                    ):
                        target_doc = base
                        break

        # 3) 구두점(유니코드 가운뎃점 U+2024·아래아 U+119E 등 포함)/접미사('규정')만 다른 동일 규정명 ('K3.K4리그' -> 'K3K4리그규정')
        # 단, 접미사 '규정' 추정 병합 전에 전문·원본 파일명을 양쪽 모두 대조해 실제 별도 독립 규정(예: 모범선수단상 규정)일 때만 분리하고,
        # 양쪽 전문 제목이 동일 규정(예: 클럽라이선스규정)이면 정상 병합한다 (R02/R04)
        if target_doc is None:
            compact = RE_DOC_PUNCT.sub("", doc_type)
            # 구두점 종류만 다른 동일 키 문서(예: U+2024 '․' vs U+00B7 '·' vs U+119E 'ᆞ' vs 무구두점) 중 가장 깔끔한 표기로 통합
            if compact and compact not in org_docs:
                punct_peers = [
                    d for d in org_docs
                    if d != doc_type and RE_DOC_PUNCT.sub("", d) == compact
                ]
                if punct_peers:
                    all_peers = [doc_type, *punct_peers]
                    canonical_peer = min(
                        all_peers,
                        key=lambda d: (1 if re.search(r"[․•ㆍ･∙‧\u119e,]", d) else 0, len(d), d),
                    )
                    if canonical_peer != doc_type:
                        target_doc = canonical_peer
            if target_doc is None:
                for cand in (compact, f"{compact}규정"):
                    if cand != doc_type and cand in org_docs:
                        if cand == f"{compact}규정":
                            first_row = conn.execute(
                                "SELECT content FROM articles WHERE regulation_id = ? ORDER BY id ASC LIMIT 1",
                                [r_id],
                            ).fetchone()
                            first_content = first_row[0] if first_row else ""
                            rec = meta_map.get(source_file or "", {})
                            pre_title = _extract_preamble_reg_title(first_content, org_name)
                            orig_title = _clean_reg_title_candidate(rec.get("original_filename", ""), org_name)
                            real_title = pre_title or (
                                orig_title if (orig_title and RE_TITLE_SUFFIX.search(orig_title)) else ""
                            )
                            if real_title and _subject_key(real_title) != _subject_key(cand):
                                cand_rows = conn.execute(
                                    """
                                    SELECT r.source_file,
                                           (SELECT a.content FROM articles a WHERE a.regulation_id = r.id ORDER BY a.id ASC LIMIT 1)
                                    FROM regulations r
                                    WHERE r.org_name = ? AND r.doc_type = ?
                                    """,
                                    [org_name, cand],
                                ).fetchall()
                                cand_real_keys: set[str] = set()
                                for c_sf, c_first in cand_rows:
                                    c_rec = meta_map.get(c_sf or "", {})
                                    c_pre = _extract_preamble_reg_title(c_first or "", org_name)
                                    c_orig = _clean_reg_title_candidate(c_rec.get("original_filename", ""), org_name)
                                    c_real = c_pre or (
                                        c_orig if (c_orig and RE_TITLE_SUFFIX.search(c_orig)) else ""
                                    )
                                    if c_real:
                                        cand_real_keys.add(_subject_key(c_real))
                                if _subject_key(real_title) not in cand_real_keys:
                                    if real_title != doc_type and real_title not in org_docs:
                                        target_doc = real_title
                                        org_docs.add(real_title)
                                    break
                        target_doc = cand
                        break

        if target_doc:
            new_cat = classify_regulation_category(org_name, target_doc)
            conn.execute(
                "UPDATE regulations SET doc_type = ?, category = ? WHERE id = ?",
                [target_doc, new_cat, r_id],
            )
            conn.execute(
                "UPDATE articles SET doc_type = ?, category = ? WHERE regulation_id = ?",
                [target_doc, new_cat, r_id],
            )
            merged += 1

    # 2차 패스: 동일 단체 내 연례 시리즈 약식 명칭을 대표 시리즈명으로 통합
    alias_rows = conn.execute("SELECT id, org_name, doc_type FROM regulations").fetchall()
    alias_docs_by_org: dict[str, set[str]] = {}
    for _, org_name, doc_type in alias_rows:
        alias_docs_by_org.setdefault(org_name, set()).add(doc_type)
    for r_id, org_name, doc_type in alias_rows:
        org_docs = alias_docs_by_org.get(org_name, set())
        for short_name, full_name in _ANNUAL_SERIES_ALIASES:
            if doc_type == short_name and full_name in org_docs:
                new_cat = classify_regulation_category(org_name, full_name)
                conn.execute(
                    "UPDATE regulations SET doc_type = ?, category = ? WHERE id = ?",
                    [full_name, new_cat, r_id],
                )
                conn.execute(
                    "UPDATE articles SET doc_type = ?, category = ? WHERE regulation_id = ?",
                    [full_name, new_cat, r_id],
                )
                merged += 1
                break
    return merged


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


def _fallback_chunks(fb: sqlite3.Connection, reg_id: int) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in fb.execute(
            "SELECT chunk_type, article_num, content FROM articles WHERE regulation_id = ? ORDER BY id ASC", [reg_id]
        )
    ]


def _body_fingerprint(contents: Iterable[str]) -> str:
    """파일명·제목이 달라도 같은 본문인지 알아보는 지문입니다. 본문이 없으면 빈 문자열입니다."""
    body = re.sub(r"\s+", "", "".join(contents))
    return hashlib.sha256(body.encode("utf-8")).hexdigest() if body else ""


def _normalize_fallback_title(org_name: str, doc_type: str, chunks: list[dict[str, Any]]) -> str:
    """기존 DB의 제목에도 새로 적재하는 문서와 같은 정리를 적용해, 옛 제목이 별도 규정으로 되살아나지 않게 합니다."""
    title = re.sub(r"(?<=[가-힣])\+(?=[가-힣]|$)", "", doc_type)  # '이사회+운영+규정'
    title = recover_doc_title(org_name, title, chunks)
    return _strip_own_org_prefix(_complete_truncated_title(org_name, title, chunks, ""), org_name)


def _copy_fallback_regulation(
    conn: sqlite3.Connection,
    fb: sqlite3.Connection,
    reg: sqlite3.Row,
    checked_date: str | None = None,
    doc_type: str | None = None,
) -> bool:
    """기존 DB의 규정 1건과 조항을 신규 DB로 복사합니다. 같은 원본 파일이 이미 있으면 건너뜁니다."""
    reg_data = {k: reg[k] for k in reg.keys() if k != "id"}
    reg_data["is_latest"] = 0
    if doc_type:
        reg_data["doc_type"] = doc_type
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
        art_data.update(
            regulation_id=new_reg_id,
            doc_type=reg_data["doc_type"],
            is_latest=0,
            evidence_id="",
            legacy_warning=warn_val,
        )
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
    untouched_orgs: Iterable[str] = (),
) -> list[str]:
    """신규 빌드에서 누락된 단체의 규정·조항을 기존 DB에서 보존 병합합니다.

    untouched_orgs는 이번에 일부러 수집하지 않은 단체로, 수집 실패가 아니므로 안내 없이 그대로 옮깁니다.
    일부 문서만 새로 읽은 단체도 넣을 수 있으며, 그때는 새로 읽은 문서만 빼고 옮깁니다.
    """
    if not fallback_db_path.exists():
        return []
    current_orgs = {
        r[0] for r in conn.execute("SELECT DISTINCT org_name FROM regulations").fetchall()
    }
    untouched = set(untouched_orgs)
    checked_date = _fallback_checked_date(fallback_db_path)
    fb = _open_fallback(fallback_db_path)
    preserved_orgs: list[str] = []
    try:
        for reg in fb.execute("SELECT * FROM regulations ORDER BY org_name ASC, id ASC").fetchall():
            org = reg["org_name"]
            if org in untouched:
                if _copy_fallback_regulation(conn, fb, reg) and org not in preserved_orgs:
                    preserved_orgs.append(org)
                continue
            if org in current_orgs:
                continue
            chunks = _fallback_chunks(fb, reg["id"])
            title = _normalize_fallback_title(org, reg["doc_type"], chunks)
            if is_non_regulation_doc(title, reg["article_count"], chunks=chunks):
                continue
            if _copy_fallback_regulation(conn, fb, reg, checked_date, title) and org not in preserved_orgs:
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
    bodies: dict[str, set[str]] = {}  # 단체별로 새 DB에 이미 있는 본문

    def _has_same_body(org: str, chunks: list[dict[str, Any]]) -> bool:
        if org not in bodies:
            contents: dict[int, list[str]] = {}
            for reg_id, content in conn.execute(
                """
                SELECT a.regulation_id, a.content FROM articles a JOIN regulations r ON r.id = a.regulation_id
                WHERE r.org_name = ? ORDER BY a.id ASC
                """,
                [org],
            ):
                contents.setdefault(reg_id, []).append(content)
            bodies[org] = {_body_fingerprint(c) for c in contents.values()}
        return _body_fingerprint(c["content"] for c in chunks) in bodies[org]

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
            chunks = _fallback_chunks(fb, reg["id"])
            title = _normalize_fallback_title(reg["org_name"], reg["doc_type"], chunks)
            if is_non_regulation_doc(title, reg["article_count"], chunks=chunks):
                continue
            if source_file not in empty_ids and _has_same_body(reg["org_name"], chunks):
                continue  # 파일명이나 제목만 바뀐 같은 문서
            if source_file not in target_files and doc_key not in target_docs and (reg["org_name"], title) in existing_docs:
                continue  # 목록 일부 실패로 살피는 문서인데 정리한 제목의 규정이 이미 수집됨
            if source_file in empty_ids:
                conn.execute("DELETE FROM regulations WHERE id = ?", [empty_ids[source_file]])
            if _copy_fallback_regulation(conn, fb, reg, checked_date, title):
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


def _tag_latest_editions(conn: sqlite3.Connection, ref_date: str) -> None:
    """(단체, 규정명)마다 본문이 있고 이미 시행된 판본 중 가장 새것 하나에 is_latest=1을 매깁니다."""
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


def _reassign_orphan_editions(
    conn: sqlite3.Connection,
    removed_to_kept: dict[int, int],
    preambles: dict[int, str],
) -> int:
    """중복으로 지울 최신본과 같은 규정명을 쓰는 구판본의 규정명을 남는 규정의 이름으로 옮깁니다.

    최신본만 지우면 구판본이 '최신본 없는 규정'으로 남아 목록·검색에서 사라집니다. 구판본 전문에 자기 규정명이
    실제로 적혀 있으면 독립 규정이므로 이름을 두고, 이후 최신본 재판정에서 최신본이 됩니다.
    """
    moved = 0
    for removed_id, kept_id in removed_to_kept.items():
        org, doc_type = conn.execute("SELECT org_name, doc_type FROM regulations WHERE id = ?", [removed_id]).fetchone()
        kept_doc, kept_cat = conn.execute("SELECT doc_type, category FROM regulations WHERE id = ?", [kept_id]).fetchone()
        siblings = conn.execute(
            "SELECT id FROM regulations WHERE org_name = ? AND doc_type = ? AND id != ?", [org, doc_type, removed_id]
        ).fetchall()
        for (rid,) in siblings:
            if rid in removed_to_kept or doc_type in preambles.get(rid, ""):
                continue
            conn.execute("UPDATE regulations SET doc_type = ?, category = ? WHERE id = ?", [kept_doc, kept_cat, rid])
            conn.execute("UPDATE articles SET doc_type = ?, category = ? WHERE regulation_id = ?", [kept_doc, kept_cat, rid])
            moved += 1
    return moved


def build_database(
    parsed_json_dir: Path = PARSED_JSON_DIR,
    db_path: Path = DB_PATH,
    fallback_db_path: Path | None = None,
    failed_source_files: Iterable[str] = (),
    failed_orgs: Iterable[str] = (),
    as_of: str | None = None,
    crawler_state_path: Path | None = None,
    source_files: Iterable[str] | None = None,
    untouched_orgs: Iterable[str] = (),
) -> dict[str, Any]:
    """parsed_json 디렉터리의 JSON을 읽어 SQLite(FTS5) DB를 재구축합니다.

    source_files를 주면 그 원본에서 나온 JSON만 적재합니다. 파싱 결과를 캐시해 재사용할 때, 공식 사이트에서
    내려간 문서의 옛 JSON이 다시 실리는 것을 막습니다. untouched_orgs는 일부 단체만 새로 수집해 합칠 때,
    수집하지 않은 단체를 기존 DB에서 안내 문구 없이 그대로 옮기기 위한 목록입니다.
    """
    allowed_sources = set(source_files) if source_files is not None else None
    db_path.parent.mkdir(parents=True, exist_ok=True)
    json_files = sorted(parsed_json_dir.glob("*.json"))
    eff_state_path = (
        crawler_state_path
        if crawler_state_path is not None
        else (CRAWLER_STATE_PATH if parsed_json_dir.resolve() == PARSED_JSON_DIR.resolve() else None)
    )
    state_meta = _load_crawler_state_meta(eff_state_path) if eff_state_path else {}

    tmp_db_path = db_path.with_suffix(db_path.suffix + ".build.tmp")
    if tmp_db_path.exists():
        tmp_db_path.unlink(missing_ok=True)

    conn = sqlite3.connect(str(tmp_db_path))
    built_ok = False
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
        skipped_empty = 0
        skipped_central_copy = 0
        deduped_same_org = 0
        recovered_titles = 0
        recovered_dates = 0

        # 1차 로드: 중앙단체 정규화 전문 해시를 먼저 수집해 시·도 단체의 중앙 규정 원문 복제본을 정밀 차단
        loaded_docs: list[dict[str, Any]] = []
        org_title_keys: dict[str, set[str]] = {}
        empty_source_files: list[str] = []
        central_full_hashes: set[str] = set()
        for jf in json_files:
            data = json.loads(jf.read_text(encoding="utf-8"))
            if allowed_sources is not None and data.get("source_file") not in allowed_sources:
                continue
            article_count = int(data.get("article_count", 0))
            raw_doc_type = data["doc_type"]
            chunks = data.get("chunks", [])
            rec_meta = state_meta.get(data.get("source_file", ""), {})
            orig_fn = rec_meta.get("original_filename", "")
            if is_non_regulation_doc(
                raw_doc_type, article_count, orig_filename=orig_fn, chunks=chunks, post_title=rec_meta.get("title", "")
            ):
                skipped_non_reg += 1
                continue

            raw_chunks = data.get("chunks", [])
            chunks = [c for c in raw_chunks if str(c.get("content", "")).strip()]
            if not chunks:
                skipped_empty += 1
                if data.get("source_file"):
                    empty_source_files.append(str(data["source_file"]))
                continue

            org_name = data["org_name"]
            compact_full = re.sub(r"\s+", "", "".join(str(c.get("content", "")) for c in chunks))
            full_hash = hashlib.md5(compact_full.encode("utf-8")).hexdigest() if len(compact_full) >= 100 else ""
            prefix_hash = hashlib.md5(compact_full[:2000].encode("utf-8")).hexdigest() if len(compact_full) >= 2000 else ""
            if full_hash and not any(org_name.startswith(p) for p, _ in _REGION_PREFIXES):
                central_full_hashes.add(full_hash)

            org_title_keys.setdefault(org_name, set()).add(_subject_key(raw_doc_type))
            # 본문은 2차 적재 때 파일에서 다시 읽어, 수천 건의 본문을 한꺼번에 메모리에 올리지 않습니다.
            loaded_docs.append({
                "path": jf,
                "full_hash": full_hash,
                "prefix_hash": prefix_hash,
            })

        reg_full_hashes: dict[int, str] = {}
        reg_prefix_hashes: dict[int, str] = {}
        reg_preambles: dict[int, str] = {}

        for item in loaded_docs:
            data = json.loads(item["path"].read_text(encoding="utf-8"))
            chunks = [c for c in data.get("chunks", []) if str(c.get("content", "")).strip()]
            full_hash = item["full_hash"]
            prefix_hash = item["prefix_hash"]
            org_name = data["org_name"]
            article_count = int(data.get("article_count", 0))
            raw_doc_type = data["doc_type"]

            # 시·도 단체가 중앙단체 규정을 원문 그대로 올려둔 중복본 제거
            is_regional = any(org_name.startswith(p) for p, _ in _REGION_PREFIXES)
            if is_regional and ((full_hash and full_hash in central_full_hashes) or is_regional_central_copy(org_name, chunks)):
                skipped_central_copy += 1
                continue

            cleaned_doc, effective_date = recover_doc_meta(
                org_name,
                raw_doc_type,
                data["effective_date"],
                data["source_file"],
                chunks,
                crawl_date=state_meta.get(data["source_file"], {}).get("crawl_date", ""),
                as_of=as_of,
            )
            if effective_date != data["effective_date"]:
                recovered_dates += 1
            is_repealed = is_repealed_regulation(raw_doc_type, data["source_file"]) or is_repealed_regulation(cleaned_doc)
            doc_type = recover_doc_title(org_name, cleaned_doc, chunks)
            if not RE_TITLE_SUFFIX.search(doc_type) and len(cleaned_doc) >= 35:
                state_title = _clean_reg_title_candidate(
                    state_meta.get(data["source_file"], {}).get("title", ""),
                    org_name,
                )
                if (
                    RE_DOC_PUNCT.sub("", state_title).startswith(RE_DOC_PUNCT.sub("", cleaned_doc))
                    and RE_TITLE_SUFFIX.search(state_title)
                    and len(state_title) <= 65
                ):
                    doc_type = state_title
            if is_repealed_regulation(doc_type):
                is_repealed = True
            src_meta = state_meta.get(data["source_file"], {})
            if RE_BROKEN_TITLE.match(doc_type):  # 본문에 제목이 없는 PDF는 게시글 제목을 사용
                board_title = _clean_reg_title_candidate(src_meta.get("title", ""), org_name)
                if RE_TITLE_SUFFIX.search(board_title):
                    doc_type = board_title
            doc_type = normalize_doc_type(org_name, doc_type, article_count)  # '_현행' 등을 먼저 떼야 잘린 제목인지 알 수 있다
            doc_type = _complete_truncated_title(
                org_name, doc_type, chunks, src_meta.get("original_filename", ""), org_title_keys.get(org_name, ())
            )
            doc_type = _fix_language_label(_strip_own_org_prefix(doc_type, org_name), chunks)
            doc_type, effective_date = _normalize_edition_doc_type(doc_type, effective_date)
            if doc_type != raw_doc_type:
                recovered_titles += 1
            if is_non_regulation_doc(doc_type, article_count, chunks=chunks):
                skipped_non_reg += 1
                continue

            category = classify_regulation_category(org_name, doc_type)
            legacy_warning = legacy_map.get((org_name, doc_type), "")
            if is_repealed:
                repeal_msg = _repealed_warning_text(effective_date)
                legacy_warning = f"{repeal_msg} / {legacy_warning}" if legacy_warning else repeal_msg
            cur = conn.execute(
                """
                INSERT INTO regulations (
                    org_name, doc_type, effective_date, category, source_file,
                    file_format, kordoc_converted, article_count, annex_count, is_latest, legacy_warning
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    org_name,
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
            reg_id = int(cur.lastrowid)
            total_regs += 1
            if full_hash:
                reg_full_hashes[reg_id] = full_hash
            if prefix_hash:
                reg_prefix_hashes[reg_id] = prefix_hash
            reg_preambles[reg_id] = re.sub(r"\s+", "", str(chunks[0].get("content", ""))[:200])

            for chunk in chunks:
                raw_article_num = str(chunk.get("article_num", "")).translate(
                    str.maketrans("０１２３４５６７８９", "0123456789")
                )
                clean_content = sanitize_chunk_text(str(chunk.get("content", "")))
                conn.execute(
                    """
                    INSERT INTO articles (
                        regulation_id, org_name, doc_type, effective_date, category, is_latest, legacy_warning,
                        chunk_type, article_num, article_title, chapter, content, has_table
                    ) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        reg_id,
                        org_name,
                        doc_type,
                        effective_date,
                        category,
                        legacy_warning,
                        chunk.get("chunk_type", "article"),
                        raw_article_num,
                        chunk.get("article_title", ""),
                        chunk.get("chapter", ""),
                        clean_content,
                        1 if chunk.get("has_table") else 0,
                    ),
                )
                total_chunks += 1

        preserved_fallback_orgs: list[str] = []
        preserved_fallback_regs: list[str] = []
        if fallback_db_path and fallback_db_path.exists() and fallback_db_path.resolve() != tmp_db_path.resolve():
            preserved_fallback_orgs = _merge_missing_orgs_from_fallback(conn, fallback_db_path, untouched_orgs)
            if preserved_fallback_orgs:
                logger.warning(
                    "신규 크롤링에서 누락된 %d개 단체를 기존 DB에서 보존 병합했습니다: %s",
                    len(preserved_fallback_orgs),
                    ", ".join(preserved_fallback_orgs),
                )
            combined_failed_files = [*failed_source_files, *empty_source_files]
            preserved_fallback_regs = _merge_failed_regulations_from_fallback(
                conn, fallback_db_path, combined_failed_files, failed_orgs
            )
            if preserved_fallback_regs:
                logger.warning(
                    "수집·파싱 실패·빈 본문 규정 %d건을 기존 DB에서 보존 병합했습니다: %s",
                    len(preserved_fallback_regs),
                    ", ".join(preserved_fallback_regs),
                )

        # 충돌하는 (org_name, doc_type) 그룹 중 서로 다른 독립 규정 자동 분리 (R02)
        disambiguated_regs = _disambiguate_colliding_doc_types(conn, state_meta, settled_orgs=preserved_fallback_orgs)
        if disambiguated_regs:
            logger.info("충돌 규정명 분리 완료: %d건", disambiguated_regs)

        # 선두 연도 판본(예: '2024가맹기구규약준수국제표준')을 동일 단체 기본 규정명으로 통합
        merged_year_docs = _merge_edition_year_prefixed_docs(conn, state_meta=state_meta)
        if merged_year_docs:
            logger.info("연도 접두 판본 규정 통합 완료: %d건", merged_year_docs)

        # 동일 (org_name, doc_type) 중 본문 청크가 존재하고 이미 시행된(effective_date <= 기준일) 최신 판본을 우선 is_latest=1 태깅
        ref_date = _today_kst_yyyymmdd(as_of)
        _tag_latest_editions(conn, ref_date)

        # 동일 기관 내 서로 다른 doc_type으로 중복 적재된 완전 동일 전문(100% 해시 일치) 정리
        latest_rows = conn.execute(
            "SELECT id, org_name, doc_type, effective_date FROM regulations WHERE is_latest = 1 ORDER BY id ASC"
        ).fetchall()
        by_org_hash: dict[tuple[str, str], list[tuple[int, str, str]]] = {}
        for rid, org, dt, eff in latest_rows:
            fh = reg_full_hashes.get(rid, "")
            if fh:
                by_org_hash.setdefault((org, fh), []).append((rid, dt, eff))
        dup_delete_ids: dict[int, int] = {}  # 지울 id → 남길 id
        for (_, _), group in by_org_hash.items():
            if len(group) <= 1:
                continue
            def _rank_canonical(entry: tuple[int, str, str]) -> tuple[int, int, int, int, int, int]:
                rid, dt, eff = entry
                pre = reg_preambles.get(rid, "")
                title_in_pre = 0 if (dt and dt in pre) else 1
                has_digits = 1 if re.search(r"\d", dt) else 0
                eff_num = -int(eff) if eff.isdigit() else 0
                cut_title = 0 if RE_TITLE_SUFFIX.search(dt) else 1  # 잘린 제목보다 온전한 규정명을 남긴다
                return (cut_title, title_in_pre, has_digits, len(dt), eff_num, rid)
            ranked = sorted(group, key=_rank_canonical)
            for rid, _, _ in ranked[1:]:
                dup_delete_ids[rid] = ranked[0][0]
        if dup_delete_ids:
            _reassign_orphan_editions(conn, dup_delete_ids, reg_preambles)
            conn.executemany("DELETE FROM regulations WHERE id = ?;", [(rid,) for rid in dup_delete_ids])
            deduped_same_org = len(dup_delete_ids)

        # 동일 기관 내 선두 2,000자(공백 제외)가 일치하는 근사 중복 중 본문 전문과 제목이 불일치하는 오표기 규정 제거
        rem_latest_rows = conn.execute(
            "SELECT id, org_name, doc_type, effective_date FROM regulations WHERE is_latest = 1 ORDER BY id ASC"
        ).fetchall()
        by_org_prefix: dict[tuple[str, str], list[tuple[int, str, str]]] = {}
        for rid, org, dt, eff in rem_latest_rows:
            ph = reg_prefix_hashes.get(rid, "")
            if ph:
                by_org_prefix.setdefault((org, ph), []).append((rid, dt, eff))
        near_dup_delete_ids: dict[int, int] = {}
        for (_, _), group in by_org_prefix.items():
            if len(group) <= 1:
                continue
            matched = [e for e in group if e[1] and e[1] in reg_preambles.get(e[0], "")]
            unmatched = [e for e in group if not (e[1] and e[1] in reg_preambles.get(e[0], ""))]
            if matched and unmatched:
                for rid, _, _ in unmatched:
                    near_dup_delete_ids[rid] = matched[0][0]
        if near_dup_delete_ids:
            _reassign_orphan_editions(conn, near_dup_delete_ids, reg_preambles)
            conn.executemany("DELETE FROM regulations WHERE id = ?;", [(rid,) for rid in near_dup_delete_ids])
            deduped_same_org += len(near_dup_delete_ids)

        # 동일 기관 내 두 최신 규정의 doc_type과 본문 전문(preamble)이 상호 교차된 경우 자동 교정
        swap_rows = conn.execute(
            "SELECT id, org_name, doc_type FROM regulations WHERE is_latest = 1 ORDER BY id ASC"
        ).fetchall()
        by_org_latest: dict[str, list[tuple[int, str]]] = {}
        for rid, org, dt in swap_rows:
            by_org_latest.setdefault(org, []).append((rid, dt))
        swapped_ids: set[int] = set()
        for org, items in by_org_latest.items():
            for i in range(len(items)):
                rid_a, dt_a = items[i]
                if rid_a in swapped_ids or len(dt_a) < 4:
                    continue
                pre_a = reg_preambles.get(rid_a, "")
                if dt_a in pre_a:
                    continue
                for j in range(i + 1, len(items)):
                    rid_b, dt_b = items[j]
                    if rid_b in swapped_ids or dt_a == dt_b or len(dt_b) < 4:
                        continue
                    pre_b = reg_preambles.get(rid_b, "")
                    if dt_b in pre_b:
                        continue
                    if dt_b in pre_a and dt_a in pre_b:
                        cat_a = classify_regulation_category(org, dt_b)
                        cat_b = classify_regulation_category(org, dt_a)
                        conn.execute(
                            "UPDATE regulations SET doc_type = ?, category = ? WHERE id = ?;",
                            (dt_b, cat_a, rid_a),
                        )
                        conn.execute(
                            "UPDATE articles SET doc_type = ?, category = ? WHERE regulation_id = ?;",
                            (dt_b, cat_a, rid_a),
                        )
                        conn.execute(
                            "UPDATE regulations SET doc_type = ?, category = ? WHERE id = ?;",
                            (dt_a, cat_b, rid_b),
                        )
                        conn.execute(
                            "UPDATE articles SET doc_type = ?, category = ? WHERE regulation_id = ?;",
                            (dt_a, cat_b, rid_b),
                        )
                        swapped_ids.add(rid_a)
                        swapped_ids.add(rid_b)
                        recovered_titles += 2
                        break

        # 중복 제거·규정명 교정으로 판본 묶음이 바뀌었으므로 최신본을 다시 판정
        _tag_latest_editions(conn, ref_date)

        conn.execute(
            """
            UPDATE articles
            SET is_latest = (
                SELECT is_latest FROM regulations WHERE regulations.id = articles.regulation_id
            );
            """
        )

        # 원문 출처 URL 부여 (폴백 복사본 중 URL이 비어 있는 규정 포함)
        use_org_board_fallback = (
            crawler_state_path is None
            and parsed_json_dir.resolve() == PARSED_JSON_DIR.resolve()
        )
        org_board_urls = (
            _load_org_board_url_map((SOURCES_PATH, REGIONAL_SOURCES_PATH, REGIONAL_MEMBER_SOURCES_PATH))
            if use_org_board_fallback
            else None
        )
        source_url_count = _assign_source_urls(
            conn,
            _load_source_url_map(eff_state_path, INTL_SOURCES_PATH if eff_state_path else None),
            org_board_urls=org_board_urls,
        )

        # 모든 규정(폴백 복사 포함) 적재 완료 후 evidence_id 일괄 부여 및 유일성 검증
        _assign_evidence_ids(conn)

        # 내용 기반 결정론적 db_version 계산 및 db_meta 저장 (R07)
        h_ver = hashlib.sha256()
        for row in conn.execute(
            "SELECT org_name, doc_type, effective_date, is_latest, legacy_warning, source_url FROM regulations ORDER BY org_name, doc_type, effective_date, id"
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

        # FTS5 인덱스 구축 및 교체 전 무결성 검증 (R01)
        conn.execute("INSERT INTO articles_fts(articles_fts) VALUES('rebuild');")
        conn.commit()
        qc = conn.execute("PRAGMA quick_check;").fetchone()
        if not qc or str(qc[0]).lower() != "ok":
            raise RuntimeError(f"신규 DB 무결성 검사 실패: {qc}")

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
            "skipped_empty_count": skipped_empty,
            "skipped_central_copy_count": skipped_central_copy,
            "deduped_same_org_count": deduped_same_org,
            "recovered_title_count": recovered_titles,
            "recovered_date_count": recovered_dates,
            "preserved_fallback_orgs": preserved_fallback_orgs,
            "preserved_fallback_regulations": preserved_fallback_regs,
            "latest_by_category": dict(cat_rows),
            "source_url_count": source_url_count,
            "latest_source_url_count": conn.execute(
                "SELECT COUNT(*) FROM regulations WHERE is_latest = 1 AND source_url != ''"
            ).fetchone()[0],
        }
        built_ok = True
    finally:
        conn.close()
        if built_ok:
            tmp_db_path.replace(db_path)
        else:
            tmp_db_path.unlink(missing_ok=True)
            for suffix in ("-wal", "-shm"):
                Path(str(tmp_db_path) + suffix).unlink(missing_ok=True)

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


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    info = build_database()
    print(json.dumps(info, ensure_ascii=False, indent=2))
