"""국내 체육 종목단체 규정 검색 핵심 업무 규칙·데이터 계층.

MCP 전송/등록 계층(`src/mcp_server.py`)과 분리된 순수 비즈니스 로직 모듈입니다.
- 입력 검증, 약칭·오타 자동 확장 및 재시도
- 외부 DB 텍스트 프롬프트 인젝션 완화(`<data>` 래핑 및 안내 접두어 무력화)
- 기계 판독 가능한 오류 코드(`[NOT_FOUND]`, `[INVALID_INPUT]`) 및 `is_error` 반환
- 도구 출력 끝 `>>> 다음:` 체이닝 안내 및 응답 크기 축약(`full=True` 재조회)
"""

from __future__ import annotations

import base64
import heapq
import json
import os
import re
import sqlite3
import time
from bisect import bisect_right
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = BASE_DIR / "db" / "sports_rules.db"

# 노출 도구 목록 (체이닝 안내 문구는 반드시 이 목록만 가리켜야 함)
EXPOSED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "list_available_regulations",
        "search_regulations",
        "get_exact_article",
        "compare_provisions",
    }
)

# 호출량·응답 크기 상한 (코드 게이트로 고정)
MAX_LIST_LIMIT = 50
DEFAULT_LIST_LIMIT = 20
MAX_SEARCH_LIMIT = 20
DEFAULT_SEARCH_LIMIT = 5
MAX_COMPARE_ORGS = 6

# 입력 길이 상한 (공개 인스턴스 CPU 고갈 방지, P1 3c)
MAX_QUERY_CHARS = 200
MAX_QUERY_TOKENS = 16
MAX_ORG_NAME_CHARS = 100
MAX_DOC_TYPE_CHARS = 200
MAX_ARTICLE_NUM_CHARS = 50
MAX_EVIDENCE_ID_CHARS = 64
MAX_KEYWORD_CHARS = 200
MAX_CATEGORY_CHARS = 50
MAX_AROUND_CHARS = 200
MAX_CURSOR_CHARS = 2048
# 도구 호출 1회당 검색 쿼리 시간 예산(초). 초과 시 sqlite progress handler로 중단한다.
QUERY_TIME_BUDGET_SECONDS = 8.0

SNIPPET_MAX_CHARS = 350
COMPARE_EXCERPT_MAX_CHARS = 300
ARTICLE_TRUNCATE_THRESHOLD = 1500
ARTICLE_HEAD_CHARS = 900
ARTICLE_TAIL_CHARS = 400
MAX_FULL_ARTICLE_CHARS = 30000
MAX_AMBIGUOUS_CANDIDATES = 20
MULTI_RETURN_MAX_CHARS = 6000

_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_FALSE_JEONGGWAN_RE = re.compile(r"(?<![검조공지산인판확측행])정관(?!리)")
# 단체 홈페이지·문서목록 분류번호 접두어(예: '111.기금관리규정', '1210.인사규정') 폴백 정규화용
_CATALOG_DOC_PREFIX_RE = re.compile(
    r"^(?!19\d\d\b|20\d\d\b)\d{1,5}(?:-\d{1,3})?[._\-]\s*(?=[가-힣]{2}|[A-Za-z]{3}|제\d{1,3}차)"
)

# 서버 전용 다음 호출 안내 접두어 (외부 데이터에서는 무력화함)
HINT_PREFIX = ">>> 다음:"

# 시·도체육회 17개 및 시·도장애인체육회 17개 정식 명칭 집합
REGIONAL_SPORTS_COUNCILS: frozenset[str] = frozenset(
    {
        "서울특별시체육회",
        "부산광역시체육회",
        "대구광역시체육회",
        "인천광역시체육회",
        "광주광역시체육회",
        "대전광역시체육회",
        "울산광역시체육회",
        "세종특별자치시체육회",
        "경기도체육회",
        "강원특별자치도체육회",
        "충청북도체육회",
        "충청남도체육회",
        "전북특별자치도체육회",
        "전라남도체육회",
        "경상북도체육회",
        "경상남도체육회",
        "제주특별자치도체육회",
    }
)

REGIONAL_PARA_COUNCILS: frozenset[str] = frozenset(
    {
        "서울특별시장애인체육회",
        "부산광역시장애인체육회",
        "대구광역시장애인체육회",
        "인천광역시장애인체육회",
        "광주광역시장애인체육회",
        "대전광역시장애인체육회",
        "울산광역시장애인체육회",
        "세종특별자치시장애인체육회",
        "경기도장애인체육회",
        "강원특별자치도장애인체육회",
        "충청북도장애인체육회",
        "충청남도장애인체육회",
        "전북특별자치도장애인체육회",
        "전라남도장애인체육회",
        "경상북도장애인체육회",
        "경상남도장애인체육회",
        "제주특별자치도장애인체육회",
    }
)


REGIONAL_FULL_PREFIXES: tuple[str, ...] = (
    "서울특별시",
    "부산광역시",
    "대구광역시",
    "인천광역시",
    "광주광역시",
    "대전광역시",
    "울산광역시",
    "세종특별자치시",
    "경기도",
    "강원특별자치도",
    "강원도",
    "충청북도",
    "충청남도",
    "전북특별자치도",
    "전라북도",
    "전라남도",
    "경상북도",
    "경상남도",
    "제주특별자치도",
    "제주도",
)

REGIONAL_SHORT_TO_FULL: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("서울시", ("서울특별시",)),
    ("서울", ("서울특별시",)),
    ("부산시", ("부산광역시",)),
    ("부산", ("부산광역시",)),
    ("대구시", ("대구광역시",)),
    ("대구", ("대구광역시",)),
    ("인천시", ("인천광역시",)),
    ("인천", ("인천광역시",)),
    ("광주시", ("광주광역시",)),
    ("광주", ("광주광역시",)),
    ("대전시", ("대전광역시",)),
    ("대전", ("대전광역시",)),
    ("울산시", ("울산광역시",)),
    ("울산", ("울산광역시",)),
    ("세종시", ("세종특별자치시",)),
    ("세종", ("세종특별자치시",)),
    ("경기", ("경기도",)),
    ("강원도", ("강원특별자치도", "강원도")),
    ("강원", ("강원특별자치도", "강원도")),
    ("충북", ("충청북도",)),
    ("충남", ("충청남도",)),
    ("전라북도", ("전북특별자치도", "전라북도")),
    ("전북도", ("전북특별자치도", "전라북도")),
    ("전북", ("전북특별자치도", "전라북도")),
    ("전남", ("전라남도",)),
    ("경북", ("경상북도",)),
    ("경남", ("경상남도",)),
    ("제주도", ("제주특별자치도", "제주도")),
    ("제주", ("제주특별자치도", "제주도")),
)


def _is_regional_member_org(name: str) -> bool:
    """시·도 회원종목단체(예: 서울특별시축구협회, 경기도태권도협회) 여부를 판별합니다."""
    if name in REGIONAL_SPORTS_COUNCILS or name in REGIONAL_PARA_COUNCILS:
        return False
    return name.startswith(REGIONAL_FULL_PREFIXES)


def _expand_regional_member_candidates(raw_key: str) -> list[str]:
    """'서울축구협회', '경기태권도협회' 같은 약칭을 정식 시·도종목단체명 후보로 확장합니다."""
    cands: list[str] = []
    for short_p, full_prefixes in REGIONAL_SHORT_TO_FULL:
        if raw_key.startswith(short_p) and len(raw_key) > len(short_p) + 1:
            rest = raw_key[len(short_p) :]
            if rest.startswith(("특별시", "광역시", "특별자치시", "특별자치도", "청북", "청남", "라북", "라남", "상북", "상남")):
                continue
            if rest.startswith("도") and short_p in ("경기", "강원", "제주"):
                continue
            for fp in full_prefixes:
                cand = f"{fp}{rest}"
                if cand not in cands:
                    cands.append(cand)
            break
    return cands

# 단체명 약칭·영문 약어 사전 (0건 시 자동 재시도 및 정규화용)
ORG_ALIASES: dict[str, str] = {
    "체육회": "대한체육회",
    "ksoc": "대한체육회",
    "장애인체육회": "대한장애인체육회",
    "대한장애인": "대한장애인체육회",
    "kpc": "대한장애인체육회",
    "골볼": "대한장애인골볼협회",
    "장애인골볼": "대한장애인골볼협회",
    "보치아": "대한장애인보치아연맹",
    "장애인보치아": "대한장애인보치아연맹",
    "론볼": "대한장애인론볼연맹",
    "장애인론볼": "대한장애인론볼연맹",
    "휠체어농구": "대한장애인농구협회",
    "장애인농구": "대한장애인농구협회",
    "좌식배구": "대한장애인배구협회",
    "장애인배구": "대한장애인배구협회",
    "휠체어테니스": "대한장애인테니스협회",
    "장애인테니스": "대한장애인테니스협회",
    "휠체어컬링": "대한장애인컬링협회",
    "장애인컬링": "대한장애인컬링협회",
    "휠체어럭비": "대한장애인럭비협회",
    "장애인럭비": "대한장애인럭비협회",
    "휠체어펜싱": "대한장애인펜싱협회",
    "장애인펜싱": "대한장애인펜싱협회",
    "파라아이스하키": "대한장애인아이스하키협회",
    "장애인아이스하키": "대한장애인아이스하키협회",
    "장애인수영": "대한장애인수영연맹",
    "장애인축구": "대한장애인축구협회",
    "장애인탁구": "대한장애인탁구협회",
    "장애인태권도": "대한장애인태권도협회",
    "장애인육상": "대한장애인육상연맹",
    "장애인사격": "대한장애인사격연맹",
    "장애인양궁": "대한장애인양궁협회",
    "장애인유도": "대한장애인유도협회",
    "장애인배드민턴": "대한장애인배드민턴협회",
    "장애인역도": "대한장애인역도연맹",
    "장애인사이클": "대한장애인사이클연맹",
    "장애인스키": "대한장애인스키협회",
    "장애인노르딕스키": "대한장애인노르딕스키연맹",
    "장애인골프": "대한장애인골프협회",
    "장애인볼링": "대한장애인볼링협회",
    "장애인당구": "대한장애인당구협회",
    "장애인조정": "대한장애인조정연맹",
    "장애인카누": "대한장애인카누협회",
    "장애인요트": "대한장애인요트연맹",
    "장애인승마": "대한장애인승마협회",
    "장애인댄스스포츠": "대한장애인댄스스포츠연맹",
    "장애인트라이애슬론": "대한장애인트라이애슬론연맹",
    "농아인스포츠": "한국농아인스포츠연맹",
    "데플림픽": "한국농아인스포츠연맹",
    "시각장애인스포츠": "한국시각장애인스포츠연맹",
    "검도": "대한검도회",
    "검도회": "대한검도회",
    "축구": "대한축구협회",
    "축구협회": "대한축구협회",
    "kfa": "대한축구협회",
    "야구": "대한야구소프트볼협회",
    "야구협회": "대한야구소프트볼협회",
    "소프트볼": "대한야구소프트볼협회",
    "kbsa": "대한야구소프트볼협회",
    "농구": "대한민국농구협회",
    "농구협회": "대한민국농구협회",
    "kba": "대한민국농구협회",
    "배구": "대한배구협회",
    "배구협회": "대한배구협회",
    "kva": "대한배구협회",
    "탁구": "대한탁구협회",
    "탁구협회": "대한탁구협회",
    "배드민턴": "대한배드민턴협회",
    "수영": "대한수영연맹",
    "수영연맹": "대한수영연맹",
    "유도": "대한유도회",
    "유도회": "대한유도회",
    "양궁": "대한양궁협회",
    "양궁협회": "대한양궁협회",
    "테니스": "대한테니스협회",
    "테니스협회": "대한테니스협회",
    "골프": "대한골프협회",
    "골프협회": "대한골프협회",
    "빙상": "대한빙상경기연맹",
    "빙상연맹": "대한빙상경기연맹",
    "스키": "대한스키스노보드협회",
    "스노보드": "대한스키스노보드협회",
    "체조": "대한체조협회",
    "체조협회": "대한체조협회",
    "하키": "대한하키협회",
    "핸드볼": "대한핸드볼협회",
    "육상": "대한육상연맹",
    "펜싱": "대한펜싱협회",
    "레슬링": "대한레슬링협회",
    "복싱": "대한복싱협회",
    "역도": "대한역도연맹",
    "사격": "대한사격연맹",
    "씨름": "대한씨름협회",
    "자전거": "대한사이클연맹",
    "자전거연맹": "대한사이클연맹",
    "사이클": "대한사이클연맹",
    "사이클연맹": "대한사이클연맹",
    "조정": "대한조정협회",
    "카누": "대한카누연맹",
    "컬링": "대한컬링연맹",
    "롤러": "대한롤러스포츠연맹",
    "파크골프": "대한파크골프협회",
    "족구": "대한민국족구협회",
    "댄스스포츠": "대한민국댄스스포츠연맹",
    "이스포츠": "한국이스포츠협회",
    "e스포츠": "한국이스포츠협회",
    "kespa": "한국이스포츠협회",
    "태권도": "대한태권도협회",
    "태권도협회": "대한태권도협회",
    "kta": "대한태권도협회",
    "카바디": "대한카바디협회",
    "치어리딩": "대한치어리딩협회",
    "체스": "대한체스연맹",
    "택견": "대한택견회",
    "택견회": "대한택견회",
    "산악": "대한산악연맹",
    "산악연맹": "대한산악연맹",
    "kspo": "국민체육진흥공단",
    "국민체육진흥공단": "국민체육진흥공단",
    "체육진흥공단": "국민체육진흥공단",
    "진흥공단": "국민체육진흥공단",
    "체육공단": "국민체육진흥공단",
    "스포츠윤리센터": "스포츠윤리센터",
    "윤리센터": "스포츠윤리센터",
    "ksec": "스포츠윤리센터",
    "k-sec": "스포츠윤리센터",
    "kusf": "한국대학스포츠협의회",
    "한국대학스포츠협의회": "한국대학스포츠협의회",
    "대학스포츠협의회": "한국대학스포츠협의회",
    "대학스포츠": "한국대학스포츠협의회",
    "fiba": "국제농구연맹(FIBA)",
    "국제농구연맹": "국제농구연맹(FIBA)",
    "fivb": "국제배구연맹(FIVB)",
    "국제배구연맹": "국제배구연맹(FIVB)",
    "ittf": "국제탁구연맹(ITTF)",
    "국제탁구연맹": "국제탁구연맹(ITTF)",
    "bwf": "세계배드민턴연맹(BWF)",
    "세계배드민턴연맹": "세계배드민턴연맹(BWF)",
    "worldathletics": "세계육상연맹(WorldAthletics)",
    "세계육상연맹": "세계육상연맹(WorldAthletics)",
    "itf": "국제테니스연맹(ITF)",
    "국제테니스연맹": "국제테니스연맹(ITF)",
    "worldarchery": "세계양궁연맹(WorldArchery)",
    "세계양궁연맹": "세계양궁연맹(WorldArchery)",
    "fie": "국제펜싱연맹(FIE)",
    "국제펜싱연맹": "국제펜싱연맹(FIE)",
    "ifab": "국제축구평의회(IFAB)",
    "국제축구평의회": "국제축구평의회(IFAB)",
    "ihf": "국제핸드볼연맹(IHF)",
    "국제핸드볼연맹": "국제핸드볼연맹(IHF)",
    "fih": "국제하키연맹(FIH)",
    "국제하키연맹": "국제하키연맹(FIH)",
    "worldrugby": "세계럭비연맹(WorldRugby)",
    "세계럭비연맹": "세계럭비연맹(WorldRugby)",
    "wbsc": "세계야구소프트볼연맹(WBSC)",
    "세계야구소프트볼연맹": "세계야구소프트볼연맹(WBSC)",
    "iihf": "국제아이스하키연맹(IIHF)",
    "국제아이스하키연맹": "국제아이스하키연맹(IIHF)",
    "worldcurling": "세계컬링연맹(WorldCurling)",
    "세계컬링연맹": "세계컬링연맹(WorldCurling)",
    "wsf": "세계스쿼시연맹(WSF)",
    "세계스쿼시연맹": "세계스쿼시연맹(WSF)",
    "wpa": "세계포켓볼협회(WPA)",
    "세계포켓볼협회": "세계포켓볼협회(WPA)",
    "ijf": "국제유도연맹(IJF)",
    "국제유도연맹": "국제유도연맹(IJF)",
    "uww": "세계레슬링연맹(UWW)",
    "세계레슬링연맹": "세계레슬링연맹(UWW)",
    "worldboxing": "세계복싱연맹(WorldBoxing)",
    "세계복싱연맹": "세계복싱연맹(WorldBoxing)",
    "wt": "세계태권도연맹(WT)",
    "세계태권도연맹": "세계태권도연맹(WT)",
    "fik": "국제검도연맹(FIK)",
    "국제검도연맹": "국제검도연맹(FIK)",
    "iwuf": "국제우슈연맹(IWUF)",
    "국제우슈연맹": "국제우슈연맹(IWUF)",
    "jjif": "국제주짓수연맹(JJIF)",
    "국제주짓수연맹": "국제주짓수연맹(JJIF)",
    "uipm": "국제근대5종연맹(UIPM)",
    "국제근대5종연맹": "국제근대5종연맹(UIPM)",
    "worldaquatics": "세계수영연맹(WorldAquatics)",
    "fina": "세계수영연맹(WorldAquatics)",
    "세계수영연맹": "세계수영연맹(WorldAquatics)",
    "worldrowing": "세계조정연맹(WorldRowing)",
    "세계조정연맹": "세계조정연맹(WorldRowing)",
    "worldsailing": "세계요트연맹(WorldSailing)",
    "세계요트연맹": "세계요트연맹(WorldSailing)",
    "cmas": "세계수중연맹(CMAS)",
    "세계수중연맹": "세계수중연맹(CMAS)",
    "iwwf": "국제수상스키웨이크보드연맹(IWWF)",
    "isu": "국제빙상연맹(ISU)",
    "국제빙상연맹": "국제빙상연맹(ISU)",
    "fis": "국제스키스노보드연맹(FIS)",
    "국제스키연맹": "국제스키스노보드연맹(FIS)",
    "ibu": "국제바이애슬론연맹(IBU)",
    "ibsf": "국제봅슬레이스켈레톤연맹(IBSF)",
    "worldtriathlon": "세계철인3종연맹(WorldTriathlon)",
    "r&a": "영국왕립골프협회(R&A)",
    "randa": "영국왕립골프협회(R&A)",
    "issf": "국제사격연맹(ISSF)",
    "국제사격연맹": "국제사격연맹(ISSF)",
    "uci": "국제사이클연맹(UCI)",
    "국제사이클연맹": "국제사이클연맹(UCI)",
    "fig": "국제체조연맹(FIG)",
    "국제체조연맹": "국제체조연맹(FIG)",
    "fei": "국제승마연맹(FEI)",
    "국제승마연맹": "국제승마연맹(FEI)",
    "ifsc": "국제스포츠클라이밍연맹(IFSC)",
    "worldskate": "세계롤러스포츠연맹(WorldSkate)",
    "ibf": "국제볼링연맹(IBF)",
    "istf": "국제소프트테니스연맹(ISTF)",
    "wdsf": "세계댄스스포츠연맹(WDSF)",
    "fai": "국제항공연맹(FAI)",
    "ipc": "국제패럴림픽위원회(IPC)",
    "국제패럴림픽위원회": "국제패럴림픽위원회(IPC)",
    "패럴림픽": "국제패럴림픽위원회(IPC)",
    "worldparaathletics": "세계장애인육상연맹(WorldParaAthletics)",
    "세계장애인육상연맹": "세계장애인육상연맹(WorldParaAthletics)",
    "wps": "세계장애인수영연맹(WPS)",
    "worldparaswimming": "세계장애인수영연맹(WPS)",
    "세계장애인수영연맹": "세계장애인수영연맹(WPS)",
    "wppo": "세계장애인역도연맹(WPPO)",
    "worldparapowerlifting": "세계장애인역도연맹(WPPO)",
    "세계장애인역도연맹": "세계장애인역도연맹(WPPO)",
    "wsps": "세계장애인사격연맹(WSPS)",
    "worldshootingparasport": "세계장애인사격연맹(WSPS)",
    "세계장애인사격연맹": "세계장애인사격연맹(WSPS)",
    "worldboccia": "세계보치아연맹(WorldBoccia)",
    "세계보치아연맹": "세계보치아연맹(WorldBoccia)",
    "ibsa": "국제시각장애인스포츠연맹(IBSA)",
    "국제시각장애인스포츠연맹": "국제시각장애인스포츠연맹(IBSA)",
    "iwbf": "국제휠체어농구연맹(IWBF)",
    "국제휠체어농구연맹": "국제휠체어농구연맹(IWBF)",
    "wwr": "세계휠체어럭비연맹(WWR)",
    "worldwheelchairrugby": "세계휠체어럭비연맹(WWR)",
    "세계휠체어럭비연맹": "세계휠체어럭비연맹(WWR)",
    "worldparavolley": "세계장애인배구연맹(WorldParaVolley)",
    "wpv": "세계장애인배구연맹(WorldParaVolley)",
    "세계장애인배구연맹": "세계장애인배구연맹(WorldParaVolley)",
    "wada": "세계반도핑기구(WADA)",
    "세계반도핑기구": "세계반도핑기구(WADA)",
    "세계도핑방지기구": "세계반도핑기구(WADA)",
    "도핑방지기구": "세계반도핑기구(WADA)",
    "kada": "한국도핑방지위원회",
    "한국도핑방지위원회": "한국도핑방지위원회",
    "도핑방지위원회": "한국도핑방지위원회",
    "한국도핑방지": "한국도핑방지위원회",
    "반도핑위원회": "한국도핑방지위원회",
    "fil": "국제루지연맹(FIL)",
    "국제루지연맹": "국제루지연맹(FIL)",
    "국제루지": "국제루지연맹(FIL)",
    "루지": "대한루지경기연맹",
    "루지연맹": "대한루지경기연맹",
    "isa": "국제서핑협회(ISA)",
    "국제서핑협회": "국제서핑협회(ISA)",
    "서핑": "국제서핑협회(ISA)",
    # 시·도체육회(17개) 약칭
    "서울시체육회": "서울특별시체육회",
    "서울체육회": "서울특별시체육회",
    "부산시체육회": "부산광역시체육회",
    "부산체육회": "부산광역시체육회",
    "대구시체육회": "대구광역시체육회",
    "대구체육회": "대구광역시체육회",
    "인천시체육회": "인천광역시체육회",
    "인천체육회": "인천광역시체육회",
    "광주시체육회": "광주광역시체육회",
    "광주체육회": "광주광역시체육회",
    "대전시체육회": "대전광역시체육회",
    "대전체육회": "대전광역시체육회",
    "울산시체육회": "울산광역시체육회",
    "울산체육회": "울산광역시체육회",
    "세종시체육회": "세종특별자치시체육회",
    "세종체육회": "세종특별자치시체육회",
    "경기체육회": "경기도체육회",
    "강원도체육회": "강원특별자치도체육회",
    "강원체육회": "강원특별자치도체육회",
    "충북체육회": "충청북도체육회",
    "충남체육회": "충청남도체육회",
    "전라북도체육회": "전북특별자치도체육회",
    "전북도체육회": "전북특별자치도체육회",
    "전북체육회": "전북특별자치도체육회",
    "전남체육회": "전라남도체육회",
    "경북체육회": "경상북도체육회",
    "경남체육회": "경상남도체육회",
    "제주도체육회": "제주특별자치도체육회",
    "제주체육회": "제주특별자치도체육회",
    # 시·도장애인체육회(17개) 약칭
    "서울시장애인체육회": "서울특별시장애인체육회",
    "서울장애인체육회": "서울특별시장애인체육회",
    "spsa": "서울특별시장애인체육회",
    "부산시장애인체육회": "부산광역시장애인체육회",
    "부산장애인체육회": "부산광역시장애인체육회",
    "대구시장애인체육회": "대구광역시장애인체육회",
    "대구장애인체육회": "대구광역시장애인체육회",
    "인천시장애인체육회": "인천광역시장애인체육회",
    "인천장애인체육회": "인천광역시장애인체육회",
    "광주시장애인체육회": "광주광역시장애인체육회",
    "광주장애인체육회": "광주광역시장애인체육회",
    "대전시장애인체육회": "대전광역시장애인체육회",
    "대전장애인체육회": "대전광역시장애인체육회",
    "울산시장애인체육회": "울산광역시장애인체육회",
    "울산장애인체육회": "울산광역시장애인체육회",
    "세종시장애인체육회": "세종특별자치시장애인체육회",
    "세종장애인체육회": "세종특별자치시장애인체육회",
    "경기장애인체육회": "경기도장애인체육회",
    "강원도장애인체육회": "강원특별자치도장애인체육회",
    "강원장애인체육회": "강원특별자치도장애인체육회",
    "충북장애인체육회": "충청북도장애인체육회",
    "충남장애인체육회": "충청남도장애인체육회",
    "전라북도장애인체육회": "전북특별자치도장애인체육회",
    "전북도장애인체육회": "전북특별자치도장애인체육회",
    "전북장애인체육회": "전북특별자치도장애인체육회",
    "전남장애인체육회": "전라남도장애인체육회",
    "경북장애인체육회": "경상북도장애인체육회",
    "경남장애인체육회": "경상남도장애인체육회",
    "제주도장애인체육회": "제주특별자치도장애인체육회",
    "제주장애인체육회": "제주특별자치도장애인체육회",
}

# 규정명 약칭 사전 (단일 대표 매핑 — 하위 호환)
DOC_ALIASES: dict[str, str] = {
    "공정위": "스포츠공정위원회",
    "공정위원회": "스포츠공정위원회",
    "스포츠공정위": "스포츠공정위원회",
    "징계규정": "스포츠공정위원회",
    "국대": "국가대표",
    "국대선발": "국가대표선발",
    "대표선발": "국가대표선발",
    "선거규정": "회장선거",
    "회장선거규정": "회장선거",
    "등록규정": "경기인등록",
    "선수등록": "경기인등록",
    "심판규정": "심판",
    "인권규정": "인권보호",
    "행동강령": "임직원행동강령",
}

# 규정명 약칭 다중 후보 (예: 대한축구협회 '공정위원회규정' 대응)
DOC_ALIAS_CANDIDATES: dict[str, tuple[str, ...]] = {
    "징계규정": ("스포츠공정위원회", "공정위원회"),
    "공정위": ("스포츠공정위원회", "공정위원회"),
    "공정위원회": ("스포츠공정위원회", "공정위원회"),
}

# 미수록 국내 단체에 대한 명시적 안내 (대체 가능한 국제연맹 포함)
UNAVAILABLE_ORG_HINTS: dict[str, tuple[str, str]] = {
    "대한서핑협회": (
        "대한서핑협회 국내 규정은 아직 미수록 상태입니다. 국제 서핑 경기규칙은 '국제서핑협회(ISA)'에서 조회할 수 있습니다.",
        'list_available_regulations(org_name="국제서핑협회(ISA)")',
    ),
}

# 검색어 약칭·동의어 확장 사전 (0건 시 자동 재시도)
QUERY_ALIASES: dict[str, str] = {
    "공정위": "스포츠공정위원회",
    "징계양정": "징계기준",
    "국대선발": "국가대표 선발",
    "국대": "국가대표",
    "선수폭력": "폭력",
    "성폭력": "성희롱",
    "도핑": "도핑방지",
    "승부조작": "승부",
    "이적": "이적동의",
}

# 국제규칙 한영 교차 검색 사전 (0건 시 한국어 경기 용어를 영문 키워드로 확장 재시도)
KO_EN_RULE_SYNONYMS: dict[str, str] = {
    "평영": "breaststroke",
    "자유형": "freestyle",
    "배영": "backstroke",
    "접영": "butterfly",
    "개인혼영": "individual medley",
    "계영": "relay",
    "오프사이드": "offside",
    "실격": "disqualification",
    "반칙": "foul",
    "파울": "foul",
    "경고": "warning",
    "퇴장": "red card",
    "부정출발": "false start",
    "도핑": "doping",
    "계체": "weigh-in",
    "서브": "service",
    "타임아웃": "timeout",
    "페널티": "penalty",
    "심판": "referee",
    "장비": "equipment",
    "복장": "uniform",
    "채점": "scoring",
    "연장전": "extra time",
    "교체": "substitution",
    "턴": "turn",
    "스타트": "start",
    "징계": "discipline",
    "항의": "protest",
    "이의신청": "protest",
    "등급분류": "classification",
    "장애등급": "classification",
    "휠체어": "wheelchair",
    "보치아": "boccia",
    "골볼": "goalball",
    "금지약물": "prohibited",
    "금지물질": "prohibited",
    "치료목적사용면책": "therapeutic use",
}


@dataclass(frozen=True)
class ServiceResult:
    """도구 실행 결과 (정상/오류 플래그 및 기계 판독 코드 포함)."""

    text: str
    is_error: bool = False
    error_code: str | None = None


def _today_kst_yyyymmdd(as_of: str | None = None) -> str:
    if as_of and re.fullmatch(r"\d{8}", as_of.strip()):
        return as_of.strip()
    return datetime.now(KST).strftime("%Y%m%d")


def _is_future_effective_date(effective_date: str | None, ref_date: str) -> bool:
    eff = (effective_date or "").strip()
    return bool(re.fullmatch(r"\d{8}", eff)) and eff > ref_date


def _has_current_edition(
    conn: sqlite3.Connection,
    org_name: str,
    doc_type: str,
    ref_date: str,
) -> bool:
    row = conn.execute(
        """
        SELECT 1 FROM regulations
        WHERE org_name = ? AND doc_type = ?
          AND effective_date != '00000000'
          AND effective_date <= ?
        LIMIT 1
        """,
        [org_name, doc_type, ref_date],
    ).fetchone()
    return row is not None


def _future_warning_text(effective_date: str, has_current: bool) -> str:
    if not has_current:
        return f"시행일({effective_date}) 도래 전 시행 예정 규정입니다(현행본 미수록 — 현행 규정은 공식 사이트에서 확인하세요)."
    return f"시행일({effective_date}) 도래 전 시행 예정 규정입니다."


def _latest_edition_date(
    conn: sqlite3.Connection,
    org_name: str,
    doc_type: str,
    latest_overrides: tuple[frozenset[int], frozenset[int]] | None,
) -> str:
    """동일 단체의 동일 규정 중 현재 최신 판본의 시행일을 반환합니다(없으면 빈 문자열)."""
    lat_cond, lat_params = _latest_filter_sql("is_latest", "id", latest_overrides)
    row = conn.execute(
        f"""
        SELECT effective_date FROM regulations
        WHERE org_name = ? AND doc_type = ? AND {lat_cond}
        ORDER BY effective_date DESC, id DESC
        LIMIT 1
        """,
        [org_name, doc_type, *lat_params],
    ).fetchone()
    return str(row["effective_date"] or "") if row else ""


def _superseded_warning_text(effective_date: str, latest_date: str = "") -> str:
    if latest_date and latest_date != "00000000" and latest_date != effective_date:
        return (
            f"이 조항은 과거 판본(시행일: {effective_date})입니다. "
            f"더 최신 판본(시행일: {latest_date})이 DB에 수록되어 있으니 현행 기준 확인 시 only_latest=True로 조회하세요."
        )
    return (
        f"이 조항은 과거 판본(시행일: {effective_date})입니다. "
        "현행 기준 확인 시 only_latest=True로 최신 판본을 조회하세요."
    )


def get_db_path() -> Path:
    return Path(os.environ.get("SPORTS_RULES_DB_PATH", str(DEFAULT_DB_PATH)))


_DB_VERSION_CACHE: dict[tuple[str, int, int], str] = {}
_DYNAMIC_LATEST_CACHE: dict[tuple[str, str], tuple[frozenset[int], frozenset[int]]] = {}


def _get_dynamic_latest_overrides(
    conn: sqlite3.Connection,
    db_ver: str,
    ref_date: str,
) -> tuple[frozenset[int], frozenset[int]]:
    """조회 기준일(ref_date) 기준으로 정적 is_latest와 달라지는 다중 판본 규정의 (승격 id, 강등 id) 집합을 반환합니다."""
    cache_key = (db_ver, ref_date)
    cached = _DYNAMIC_LATEST_CACHE.get(cache_key)
    if cached is not None:
        return cached

    reg_cols = {r[1] for r in conn.execute("PRAGMA table_info(regulations)").fetchall()}
    art_cnt_expr = "COALESCE(r.article_count, 0) AS article_count" if "article_count" in reg_cols else "0 AS article_count"
    rows = conn.execute(
        f"""
        SELECT r.id, r.org_name, r.doc_type, r.effective_date, r.is_latest,
               {art_cnt_expr},
               EXISTS (SELECT 1 FROM articles a WHERE a.regulation_id = r.id) AS has_arts
        FROM regulations r
        JOIN (
            SELECT org_name, doc_type
            FROM regulations
            GROUP BY org_name, doc_type
            HAVING COUNT(*) > 1
        ) m ON r.org_name = m.org_name AND r.doc_type = m.doc_type
        """
    ).fetchall()

    groups: dict[tuple[str, str], list[sqlite3.Row]] = {}
    for r in rows:
        groups.setdefault((r["org_name"], r["doc_type"]), []).append(r)

    promoted: set[int] = set()
    demoted: set[int] = set()
    for items in groups.values():
        winner = max(
            items,
            key=lambda x: (
                int(x["has_arts"]),
                1 if (str(x["effective_date"] or "") != "00000000" and str(x["effective_date"] or "") <= ref_date) else 0,
                str(x["effective_date"] or ""),
                int(x["article_count"]),
                int(x["id"]),
            ),
        )
        static_latest_ids = [int(x["id"]) for x in items if int(x["is_latest"]) == 1]
        win_id = int(winner["id"])
        if static_latest_ids != [win_id]:
            if win_id not in static_latest_ids:
                promoted.add(win_id)
            for sid in static_latest_ids:
                if sid != win_id:
                    demoted.add(sid)

    result = (frozenset(promoted), frozenset(demoted))
    if len(_DYNAMIC_LATEST_CACHE) > 64:
        _DYNAMIC_LATEST_CACHE.clear()
    _DYNAMIC_LATEST_CACHE[cache_key] = result
    return result


def _latest_filter_sql(
    is_latest_col: str,
    reg_id_col: str,
    overrides: tuple[frozenset[int], frozenset[int]] | None,
) -> tuple[str, list[int]]:
    if not overrides:
        return f"{is_latest_col} = 1", []
    promoted, demoted = overrides
    if not promoted and not demoted:
        return f"{is_latest_col} = 1", []
    parts: list[str] = []
    params: list[int] = []
    if demoted:
        ph = ",".join("?" for _ in demoted)
        parts.append(f"({is_latest_col} = 1 AND {reg_id_col} NOT IN ({ph}))")
        params.extend(sorted(demoted))
    else:
        parts.append(f"{is_latest_col} = 1")
    if promoted:
        ph = ",".join("?" for _ in promoted)
        parts.append(f"{reg_id_col} IN ({ph})")
        params.extend(sorted(promoted))
    return "(" + " OR ".join(parts) + ")", params


def _is_reg_latest(
    static_is_latest: Any,
    reg_id: int,
    overrides: tuple[frozenset[int], frozenset[int]] | None,
) -> bool:
    if overrides:
        promoted, demoted = overrides
        if reg_id in promoted:
            return True
        if reg_id in demoted:
            return False
    return bool(static_is_latest)


def _db_fingerprint(db_path: Path | None = None) -> str:
    """커서 무효화 검증용 내용 기반 DB 버전 지문을 반환합니다 (R07: mtime/경로 독립)."""
    path = db_path or get_db_path()
    try:
        st = path.stat()
    except OSError:
        return "missing"
    cache_key = (str(path.resolve()), st.st_size, st.st_mtime_ns)
    cached = _DB_VERSION_CACHE.get(cache_key)
    if cached is not None:
        return cached
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            reg_cnt = conn.execute("SELECT COUNT(*) FROM regulations").fetchone()[0]
            art_cnt = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
            meta_row = None
            try:
                meta_row = conn.execute(
                    "SELECT value FROM db_meta WHERE key = 'db_version' LIMIT 1"
                ).fetchone()
            except sqlite3.OperationalError:
                meta_row = None
            if meta_row and meta_row[0]:
                fp = f"v:{meta_row[0]}:{reg_cnt}:{art_cnt}"
            else:
                art_len = conn.execute("SELECT COALESCE(SUM(length(content)), 0) FROM articles").fetchone()[0]
                fp = f"c:{reg_cnt}:{art_cnt}:{art_len}"
        finally:
            conn.close()
    except sqlite3.Error:
        fp = f"s:{st.st_size}"
    if len(_DB_VERSION_CACHE) > 64:
        _DB_VERSION_CACHE.clear()
    _DB_VERSION_CACHE[cache_key] = fp
    return fp


def _encode_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(
    token: str,
    expected_kind: str | tuple[str, ...],
    db_ver: str,
    retry_hint: str,
) -> tuple[dict[str, Any] | None, ServiceResult | None]:
    cleaned = token.strip()
    if not cleaned:
        return None, _error_result("INVALID_INPUT", "비어 있는 cursor 값입니다.", retry_hint)
    try:
        pad = "=" * (-len(cleaned) % 4)
        data = json.loads(base64.urlsafe_b64decode(cleaned + pad).decode("utf-8"))
    except Exception:
        return None, _error_result("INVALID_INPUT", "유효하지 않은 cursor 형식입니다.", retry_hint)
    allowed_kinds = (expected_kind,) if isinstance(expected_kind, str) else expected_kind
    if not isinstance(data, dict) or data.get("k") not in allowed_kinds:
        return None, _error_result("INVALID_INPUT", "현재 도구에 맞지 않는 cursor 값입니다.", retry_hint)
    if data.get("v") != db_ver:
        return None, _error_result(
            "STALE_CURSOR",
            "DB가 갱신되어 이전 cursor를 사용할 수 없습니다. 처음부터 다시 조회하세요.",
            retry_hint,
        )
    offset = data.get("o")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        return None, _error_result("INVALID_INPUT", "cursor 위치 정보가 올바르지 않습니다.", retry_hint)
    return data, None


def _connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or get_db_path()
    if not path.exists():
        raise FileNotFoundError(f"규정 DB 파일을 찾을 수 없습니다: {path}")
    # 서비스 계층은 조회 전용이므로 mode=ro로 열어 실수로도 DB가 바뀌지 않게 합니다.
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _error_result(code: str, message: str, next_hint: str | None = None) -> ServiceResult:
    """기계 판독 가능한 오류 응답을 생성합니다 (추측 금지 경고 + 단일 수정 안내)."""
    lines = [
        f"[{code}] {message}",
        "경고: 확인되지 않은 규정 내용을 추측하거나 기억으로 생성하지 마세요.",
    ]
    if next_hint:
        lines.append(f"{HINT_PREFIX} {next_hint}")
    return ServiceResult(text="\n".join(lines), is_error=True, error_code=code)


class _QueryTimeoutError(Exception):
    """검색 쿼리가 시간 예산(QUERY_TIME_BUDGET_SECONDS)을 초과해 중단됐음을 알립니다."""


class _LikeScanTimeoutError(_QueryTimeoutError):
    """색인 검색은 끝났고(0건) LIKE 전수 스캔만 배정 시간을 넘겼음을 알립니다."""


def _query_tokens(text: str) -> list[str]:
    """FTS/LIKE 검색에 실제로 쓰이는 토큰 목록을 반환합니다."""
    return [t for t in re.findall(r"[0-9A-Za-z가-힣]+", text or "") if t]


def _validate_length(
    value: str | None,
    field_name: str,
    max_chars: int,
    next_hint: str,
) -> ServiceResult | None:
    """입력 문자열 길이 상한을 검사합니다 (초과 시 잘라내지 않고 안내 오류 반환)."""
    if value is None:
        return None
    cleaned = value.strip()
    if len(cleaned) > max_chars:
        return _error_result(
            "INVALID_INPUT",
            f"{field_name} 입력이 너무 깁니다 (최대 {max_chars}자, 요청: {len(cleaned)}자).",
            next_hint,
        )
    return None


def _validate_query_input(
    value: str,
    field_name: str,
    next_hint: str,
) -> ServiceResult | None:
    """검색어/주제 길이(200자)와 토큰 수(16개) 상한을 검사합니다."""
    length_err = _validate_length(value, field_name, MAX_QUERY_CHARS, next_hint)
    if length_err is not None:
        return length_err
    token_count = len(_query_tokens(value))
    if token_count > MAX_QUERY_TOKENS:
        return _error_result(
            "INVALID_INPUT",
            f"{field_name} 토큰이 너무 많습니다 (최대 {MAX_QUERY_TOKENS}개, 요청: {token_count}개). "
            "핵심 단어만 남겨 다시 호출하세요.",
            next_hint,
        )
    return None


# '</DATA>', '</data >', '< data foo>' 같은 변형까지 경계 태그로 간주
_DATA_TAG_RE = re.compile(r"<\s*/?\s*data\b[^<>]*>?", re.IGNORECASE)


def wrap_external_data(text: str) -> str:
    """외부 DB 규정 원문을 프롬프트 인젝션 완화 경계(`<data>`)로 감쌉니다.

    외부 문서 안에 서버 전용 체이닝 안내 접두어(`>>> 다음:`)나 `<data>` 닫는 태그가
    포함되어 있어도 일반 문자로 치환하여 모델이 지시문으로 오인하지 않게 합니다.
    """
    sanitized = (text or "").replace(HINT_PREFIX, "[다음]")
    sanitized = _DATA_TAG_RE.sub(lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"), sanitized)
    return f"<data>\n{sanitized}\n</data>"


def _inline_external(text: Any) -> str:
    """`<data>` 밖 제목 줄에 놓이는 수집 문자열(조항 제목 등)을 한 줄짜리 안전한 문자열로 바꿉니다."""
    flat = re.sub(r"\s*[\r\n]+\s*", " ", str(text or "")).strip().replace(HINT_PREFIX, "[다음]")
    return _DATA_TAG_RE.sub(lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"), flat)


def _article_title_part(row: sqlite3.Row) -> str:
    title = _inline_external(row["article_title"])
    return f"({title})" if title else ""


def _truncate_text(text: str, max_chars: int) -> tuple[str, bool]:
    if len(text) <= max_chars:
        return text, False
    return text[:max_chars].rstrip() + "\n...(생략)", True


def _extract_keyword_snippet(text: str, query: str, max_chars: int) -> tuple[str, bool]:
    """긴 본문에서도 검색어가 실제로 등장하는 구간을 중심으로 스니펫을 발췌합니다."""
    if len(text) <= max_chars:
        return text, False
    low_text = text.lower()
    q_clean = query.strip().lower()
    pos = low_text.find(q_clean) if q_clean else -1
    if pos == -1:
        tokens = sorted(
            [t.lower() for t in re.findall(r"[0-9A-Za-z가-힣]{2,}", query)],
            key=len,
            reverse=True,
        )
        for tok in tokens:
            idx = low_text.find(tok)
            if idx != -1:
                pos = idx
                break
    if pos == -1 or pos <= max_chars - 80:
        return _truncate_text(text, max_chars)
    start = max(0, pos - 90)
    end = min(len(text), start + max_chars)
    prefix = "..." if start > 0 else ""
    suffix = "\n...(생략)" if end < len(text) else ""
    return f"{prefix}{text[start:end].strip()}{suffix}", True


def _has_evidence_id_column(conn: sqlite3.Connection) -> bool:
    """구버전 DB 호환을 위해 articles 테이블에 evidence_id 열 존재 여부를 확인합니다."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(articles)").fetchall()}
    return "evidence_id" in cols


def _row_evidence_id(row: sqlite3.Row) -> str:
    """sqlite3.Row에서 evidence_id를 안전하게 꺼냅니다 (구버전 DB면 빈 문자열)."""
    if "evidence_id" in row.keys():
        return str(row["evidence_id"] or "")
    return ""


_SOURCE_URL_RE = re.compile(r"^https?://[^\s<>\"'`]+$", re.IGNORECASE)
SOURCE_URL_MAX_LEN = 2048
SOURCE_URL_LABEL = "원문 출처"


def _safe_source_url(url: Any) -> str:
    """출력 직전 원문 URL을 다시 검증합니다 (http(s) 절대 주소가 아니면 표시하지 않음)."""
    text = str(url or "").strip()
    if not text or len(text) > SOURCE_URL_MAX_LEN or not _SOURCE_URL_RE.match(text):
        return ""
    return text


def _collect_source_urls(conn: sqlite3.Connection, rows: Iterable[sqlite3.Row]) -> dict[int, str]:
    """조항 행들의 규정 id -> 원문 출처 URL 매핑을 조회합니다 (source_url 열이 없는 구버전 DB면 빈 매핑)."""
    reg_ids = sorted({int(r["regulation_id"]) for r in rows if "regulation_id" in r.keys()})
    if not reg_ids:
        return {}
    reg_cols = {r[1] for r in conn.execute("PRAGMA table_info(regulations)").fetchall()}
    if "source_url" not in reg_cols:
        return {}
    out: dict[int, str] = {}
    for i in range(0, len(reg_ids), 500):
        part = reg_ids[i : i + 500]
        for rid, url in conn.execute(
            f"SELECT id, source_url FROM regulations WHERE id IN ({','.join('?' * len(part))})",
            part,
        ).fetchall():
            safe = _safe_source_url(url)
            if safe:
                out[int(rid)] = safe
    return out


def _source_url_line(row: sqlite3.Row, source_urls: dict[int, str] | None) -> str:
    """원문 출처 URL 안내 줄(끝 줄바꿈 포함)을 만듭니다. URL이 없으면 빈 문자열."""
    if not source_urls or "regulation_id" not in row.keys():
        return ""
    url = source_urls.get(int(row["regulation_id"]), "")
    return f"{SOURCE_URL_LABEL}: {url}\n" if url else ""


def _q(val: str) -> str:
    """안내 호출 문자열의 인자를 안전한 Python/JSON 문자열 리터럴로 직렬화합니다."""
    return json.dumps(val, ensure_ascii=False)


def _build_exact_hint_call(
    row: sqlite3.Row,
    around: str | None = None,
    full: bool = False,
    only_latest: bool = True,
) -> str:
    """get_exact_article 후속 호출 문자열을 생성합니다 (evidence_id 우선)."""
    ev_id = _row_evidence_id(row)
    around_clean = around.strip()[:60] if around and around.strip() else ""
    parts: list[str] = []
    if ev_id:
        parts.append(f"evidence_id={_q(ev_id)}")
    else:
        parts.append(f"org_name={_q(row['org_name'])}")
        parts.append(f"doc_type={_q(row['doc_type'])}")
        parts.append(f"article_num={_q(row['article_num'])}")
        if not only_latest:
            parts.append("only_latest=False")
    if full:
        parts.append("full=True")
    if around_clean:
        parts.append(f"around={_q(around_clean)}")
    return f"get_exact_article({', '.join(parts)})"


def _find_around_pos(text: str, around: str | None) -> int:
    """본문에서 around 문구(없으면 가장 긴 2자 이상 토큰)의 시작 위치를 찾습니다."""
    if not around or not around.strip():
        return -1
    low_text = text.lower()
    q_clean = around.strip().lower()
    pos = low_text.find(q_clean)
    if pos != -1:
        return pos
    tokens = sorted(
        [t.lower() for t in re.findall(r"[0-9A-Za-z가-힣]{2,}", around)],
        key=len,
        reverse=True,
    )
    for tok in tokens:
        idx = low_text.find(tok)
        if idx != -1:
            return idx
    return -1


def _truncate_article_smart(text: str, around: str | None = None) -> tuple[str, bool]:
    """긴 조항·별표 원문을 축약합니다. around가 중간 구간에 있으면 해당 구간을 중심으로 발췌합니다."""
    if len(text) <= ARTICLE_TRUNCATE_THRESHOLD:
        return text, False
    pos = _find_around_pos(text, around)
    if pos >= ARTICLE_HEAD_CHARS - 100:
        window_len = ARTICLE_HEAD_CHARS + ARTICLE_TAIL_CHARS
        start = max(0, pos - 300)
        end = min(len(text), start + window_len)
        if end - start < window_len:
            start = max(0, end - window_len)
        prefix = f"...(앞 {start:,}자 생략)...\n\n" if start > 0 else ""
        suffix = (
            f"\n\n...(뒤 {len(text) - end:,}자 생략 — 전체 원문은 full=True로 재조회)..."
            if end < len(text)
            else ""
        )
        return f"{prefix}{text[start:end].strip()}{suffix}", True
    head = text[:ARTICLE_HEAD_CHARS].rstrip()
    tail = text[-ARTICLE_TAIL_CHARS:].lstrip()
    omitted = len(text) - ARTICLE_HEAD_CHARS - ARTICLE_TAIL_CHARS
    compact = f"{head}\n\n...(중간 {omitted}자 생략 — 전체 원문은 full=True로 재조회)...\n\n{tail}"
    return compact, True


def _resolve_org_alias(org_name: str | None) -> str | None:
    if not org_name:
        return None
    cleaned = org_name.strip()
    if not cleaned:
        return None
    key = re.sub(r"\s+", "", cleaned).lower()
    return ORG_ALIASES.get(key, cleaned)


def _escape_like(val: str) -> str:
    """SQLite LIKE 와일드카드(%, _, \\)를 리터럴 문자로 이스케이프합니다."""
    return val.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _has_searchable_token(text: str) -> bool:
    """검색어에 1글자 이상의 영숫자 또는 한글 토큰이 포함되어 있는지 확인합니다."""
    return bool(re.search(r"[0-9A-Za-z가-힣]", text or ""))


def _normalize_doc_raw(doc_type: str) -> str:
    return re.sub(r"\s+", "", doc_type.strip())


def _strip_catalog_doc_prefix(cleaned: str) -> str:
    stripped = _CATALOG_DOC_PREFIX_RE.sub("", cleaned, count=1).strip()
    return stripped if len(stripped) >= 2 else cleaned


def _resolve_doc_alias(doc_type: str) -> str:
    cleaned = _strip_catalog_doc_prefix(_normalize_doc_raw(doc_type))
    return DOC_ALIASES.get(cleaned, cleaned)


def _resolve_doc_alias_candidates(doc_type: str) -> list[str]:
    """원본 규정명에 대응하는 별칭·분류번호 제거 후보 목록(원본 제외, 중복 제거)을 반환합니다."""
    cleaned = _normalize_doc_raw(doc_type)
    stripped = _strip_catalog_doc_prefix(cleaned)
    raw_cands: list[str] = []
    if stripped != cleaned:
        raw_cands.append(stripped)
    for base in (cleaned, stripped):
        if base in DOC_ALIAS_CANDIDATES:
            raw_cands.extend(DOC_ALIAS_CANDIDATES[base])
        elif base in DOC_ALIASES:
            raw_cands.append(DOC_ALIASES[base])
    out: list[str] = []
    for c in raw_cands:
        if c and c != cleaned and c not in out:
            out.append(c)
    return out


def _expand_query_alias(query: str) -> str | None:
    cleaned = query.strip()
    compact = re.sub(r"\s+", "", cleaned)
    if compact in QUERY_ALIASES:
        return QUERY_ALIASES[compact]
    replaced = cleaned
    changed = False
    for alias, full in QUERY_ALIASES.items():
        if alias in replaced and full not in replaced:
            replaced = replaced.replace(alias, full)
            changed = True
    return replaced if changed else None


def _expand_ko_to_en_query(query: str) -> str | None:
    """한국어 경기규칙 용어를 영문 키워드로 변환해 국제규칙 교차 검색에 사용합니다."""
    if not re.search(r"[가-힣]", query):
        return None
    matched_en: list[str] = []
    for ko in sorted(KO_EN_RULE_SYNONYMS.keys(), key=len, reverse=True):
        if ko in query:
            en = KO_EN_RULE_SYNONYMS[ko]
            if en not in matched_en:
                matched_en.append(en)
    if not matched_en:
        return None
    ascii_tokens = re.findall(r"[A-Za-z0-9]+", query)
    return " ".join(ascii_tokens + matched_en)


def _lookup_org_alias_target(raw_org: str | None) -> str | None:
    if not raw_org:
        return None
    key = re.sub(r"\s+", "", raw_org.strip()).lower()
    return ORG_ALIASES.get(key)


def _is_repealed_warning(warning: str | None) -> bool:
    return bool(warning and "폐지된 규정" in warning)


def _unavailable_org_error(raw_org: str | None) -> ServiceResult | None:
    if not raw_org:
        return None
    key = re.sub(r"\s+", "", raw_org.strip()).lower()
    hit = UNAVAILABLE_ORG_HINTS.get(key)
    if not hit:
        alias_target = ORG_ALIASES.get(key)
        if alias_target:
            alias_key = re.sub(r"\s+", "", alias_target).lower()
            hit = UNAVAILABLE_ORG_HINTS.get(alias_key)
    if not hit:
        return None
    return _error_result("NOT_FOUND", hit[0], hit[1])


def _build_fts_query(query: str, operator: str = "AND") -> str:
    """FTS5 MATCH용 안전 쿼리 문자열을 생성합니다 (내부 확장 질의도 토큰 상한 적용)."""
    tokens = _query_tokens(query)[:MAX_QUERY_TOKENS]
    if not tokens:
        return ""
    return f" {operator} ".join(f'"{tok}"*' for tok in tokens)


# ---- 검색 순위 보정 (v0.7.13) ----
# FTS5 bm25 열 가중치: org_name, doc_type, article_num, article_title, content
_BM25_WEIGHTED = "bm25(articles_fts, 1.0, 2.0, 1.0, 3.0, 1.0)"
SEARCH_POOL_SIZE = 60
SEARCH_FAMILY_POOL_SIZE = 20
SEARCH_UMBRELLA_POOL_SIZE = 15
SEARCH_UMBRELLA_FAMILY_POOL_SIZE = 10
# 단체 미지정 주제어 질문에서 상위 기구 관할 규정 1건을 보장할 순위 (0이면 끔)
SEARCH_UMBRELLA_FAMILY_SLOT = 2
# 질문 주제를 관할하는 규정군(예: 징계 → 스포츠공정위원회규정)에 주는 가산 비율
SEARCH_FAMILY_BOOST = 0.8
# 단체를 지정하지 않은 검색에서 모든 회원단체에 적용되는 상위 기구 규정에 주는 가산 비율
SEARCH_UMBRELLA_BOOST = 0.6
# bm25 길이 정규화가 긴 조항·별표(징계기준표 등)를 과도하게 깎는 것을 일부 상쇄
SEARCH_LENGTH_REF_CHARS = 530
SEARCH_LENGTH_ALPHA = 0.3
SEARCH_LENGTH_COMP_CAP = 3.0
# 같은 규정·같은 단체 결과가 상위권을 독점하지 않도록 하는 상한 (초과분은 뒤로 보냄)
SEARCH_MAX_PER_REGULATION = 3
SEARCH_MAX_PER_ORG_UNSCOPED = 2
UMBRELLA_ORGS: tuple[str, ...] = ("대한체육회", "대한장애인체육회", "한국도핑방지위원회")
# (질문 속 주제어, 그 주제를 관할하는 규정명 패턴)
TOPIC_REGULATION_FAMILIES: tuple[tuple[tuple[str, ...], tuple[str, ...]], ...] = (
    (
        ("징계", "제재", "승부조작", "편파판정", "폭력", "폭행", "성폭력", "성희롱",
         "음주", "도박", "품위", "감경", "재심", "제명", "출전정지"),
        ("공정위원회", "상벌", "징계"),
    ),
    (("선발", "국가대표"), ("선발",)),
    (("등록", "이적"), ("등록",)),
    (("도핑", "금지약물", "금지물질", "치료목적", "doping"), ("도핑", "doping")),
    (("심판",), ("심판",)),
    (("선거",), ("선거",)),
    (("인권", "갑질", "피해자"), ("인권", "조사규정", "사건조사", "갑질")),
    (("진흥기금", "체육진흥기금"), ("국민체육진흥기금",)),
)
SPECIALIZED_UMBRELLA_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("스포츠윤리센터", ("조사규정", "사건조사", "인권보호", "인권윤리")),
    ("국민체육진흥공단", ("국민체육진흥기금", "체육인공제")),
)


def _is_specialized_umbrella_row(org_name: str, doc_type: str, fam_lower: list[str]) -> bool:
    if not fam_lower:
        return False
    dt_low = doc_type.lower()
    for spec_org, spec_pats in SPECIALIZED_UMBRELLA_RULES:
        if org_name == spec_org and any(sp in dt_low for sp in spec_pats):
            if any(sp in fp or fp in sp for fp in fam_lower for sp in spec_pats):
                return True
    return False


def _topic_family_patterns(query: str) -> list[str]:
    """질문에 들어 있는 주제어를 관할 규정명 패턴 목록으로 바꿉니다 (중복 제거, 순서 유지)."""
    tokens = [t.lower() for t in re.findall(r"[0-9A-Za-z가-힣]+", query) if t]
    pats: list[str] = []
    for triggers, families in TOPIC_REGULATION_FAMILIES:
        if any(trig in tok for tok in tokens for trig in triggers):
            for fam in families:
                if fam not in pats:
                    pats.append(fam)
    return pats


def _diversify_rows(rows: list[sqlite3.Row], cap: int, key: str) -> list[sqlite3.Row]:
    """같은 key(규정 id·단체명) 결과가 cap건을 넘으면 넘는 것만 뒤로 보냅니다 (결과는 버리지 않음)."""
    picked: list[sqlite3.Row] = []
    overflow: list[sqlite3.Row] = []
    counts: dict[Any, int] = {}
    for r in rows:
        k = r[key] if key in r.keys() else None
        if k is None or counts.get(k, 0) < cap:
            picked.append(r)
            if k is not None:
                counts[k] = counts.get(k, 0) + 1
        else:
            overflow.append(r)
    return picked + overflow


def _rerank_search_rows(
    rows: list[sqlite3.Row],
    family_pats: list[str],
    scoped: bool,
) -> list[sqlite3.Row]:
    """가중 bm25 점수에 주제 규정군·상위 기구·조항 길이 보정을 곱해 재정렬하고 결과 독점을 완화합니다."""
    fam_lower = [p.lower() for p in family_pats]
    scored: list[tuple[float, int, sqlite3.Row]] = []
    for r in rows:
        rel = -float(r["rank_score"] or 0.0)
        length = len(r["content"] or "")
        # 부칙(개정 이력·경과 조치)은 길어도 본문 근거가 아니므로 길이 보정에서 뺍니다
        is_addendum = str(r["article_num"] if "article_num" in r.keys() else "").startswith("부칙")
        if length > SEARCH_LENGTH_REF_CHARS and not is_addendum:
            rel *= min(SEARCH_LENGTH_COMP_CAP, (length / SEARCH_LENGTH_REF_CHARS) ** SEARCH_LENGTH_ALPHA)
        if fam_lower and any(p in str(r["doc_type"] or "").lower() for p in fam_lower):
            rel *= 1.0 + SEARCH_FAMILY_BOOST
        is_umb = (r["org_name"] in UMBRELLA_ORGS) or _is_specialized_umbrella_row(
            str(r["org_name"] or ""),
            str(r["doc_type"] or ""),
            fam_lower,
        )
        if not scoped and is_umb:
            rel *= 1.0 + SEARCH_UMBRELLA_BOOST
        scored.append((rel, int(r["id"]), r))
    scored.sort(key=lambda x: (-x[0], x[1]))
    ordered = [r for _, _, r in scored]
    if not scoped:
        ordered = _diversify_rows(ordered, SEARCH_MAX_PER_ORG_UNSCOPED, "org_name")
    ordered = _diversify_rows(ordered, SEARCH_MAX_PER_REGULATION, "regulation_id")
    # 단체 미지정 + 주제어 질문: 모든 회원단체에 적용되는 상위 기구의 관할 규정 중 가장 맞는 1건을
    # SEARCH_UMBRELLA_FAMILY_SLOT위 안에 보장합니다 (긴 징계기준표가 bm25 길이 정규화로 밀리는 문제 보완, v0.7.14)
    if not scoped and fam_lower and SEARCH_UMBRELLA_FAMILY_SLOT > 0:
        for idx, r in enumerate(ordered):
            is_umb = (r["org_name"] in UMBRELLA_ORGS) or _is_specialized_umbrella_row(
                str(r["org_name"] or ""),
                str(r["doc_type"] or ""),
                fam_lower,
            )
            if is_umb and any(p in str(r["doc_type"] or "").lower() for p in fam_lower):
                if idx >= SEARCH_UMBRELLA_FAMILY_SLOT:
                    ordered.insert(SEARCH_UMBRELLA_FAMILY_SLOT - 1, ordered.pop(idx))
                break
    return ordered


def _normalize_article_num(article_num: str) -> list[str]:
    """조항/별표 번호 입력을 DB 저장 형식 후보 목록으로 정규화합니다."""
    raw = article_num.strip().translate(_FULLWIDTH_DIGITS)
    compact = re.sub(r"\s+", "", raw)
    candidates: list[str] = [raw, compact]

    m_num = re.fullmatch(r"(\d+)(?:의(\d+))?", compact)
    if m_num:
        base = f"제{m_num.group(1)}조"
        if m_num.group(2):
            base += f"의{m_num.group(2)}"
        candidates.append(base)

    m_art = re.fullmatch(r"제(\d+)조(?:의(\d+))?", compact)
    if m_art:
        base = f"제{m_art.group(1)}조"
        if m_art.group(2):
            base += f"의{m_art.group(2)}"
        candidates.append(base)

    m_annex = re.fullmatch(r"[\[【<〈]?별표(\d*)(?:의(\d+))?[\]】>〉]?", compact)
    if m_annex:
        n1 = m_annex.group(1)
        n2 = m_annex.group(2)
        if n1:
            label = f"별표 {n1}" + (f"의{n2}" if n2 else "")
            candidates.extend([f"[{label}]", f"[별표{n1}]", label])
        else:
            candidates.extend(["[별표]", "별표"])

    m_app = re.fullmatch(r"[\[【<〈]?(부록|appendix|annex)([0-9A-Za-z]{1,5})[\]】>〉]?", compact, re.IGNORECASE)
    if m_app:
        label_num = m_app.group(2) if m_app.group(2).istitle() and len(m_app.group(2)) > 2 else m_app.group(2).upper()
        own = "부록" if m_app.group(1) == "부록" else m_app.group(1).capitalize()
        candidates.extend(f"[{kw} {label_num}]" for kw in dict.fromkeys([own, "부록", "Appendix", "Annex"]))

    if re.fullmatch(r"[\[<]?(?:용어의?정의|용어집|glossary)[\]>]?", compact, re.IGNORECASE):  # 규칙집 끝의 용어집
        candidates.extend(["[용어의 정의]", "[Glossary]"])

    if re.fullmatch(r"\d{1,3}(?:\.\d{1,3})+", compact):  # '5.10'처럼 번호로만 된 경기규칙
        candidates.extend(f"{kw} {compact}" for kw in ("Rule", "Article", "Section", "Law"))
    m_letter = re.fullmatch(r"(?:rule|규칙)?([a-z])(\d{1,2})", compact, re.IGNORECASE)  # 컬링 'R5', 'C9'
    if m_letter:
        candidates.append(f"{m_letter.group(1).upper()}{m_letter.group(2)}")

    m_en = re.fullmatch(r"(law|article|rule|section)\s*(\d+(?:[.:]\d+)*)", raw, re.IGNORECASE)
    if m_en:
        kw = m_en.group(1).capitalize()
        num = m_en.group(2)
        candidates.extend([f"{kw} {num}", f"{kw}{num}", f"{kw.lower()} {num}"])

    seen: set[str] = set()
    unique: list[str] = []
    for c in candidates:
        if c and c not in seen:
            seen.add(c)
            unique.append(c)
    return unique


def _suggest_orgs(conn: sqlite3.Connection, raw_org: str, limit: int = 3) -> list[str]:
    """입력과 유사한 등록 단체명을 최대 3개 추천합니다."""
    all_orgs = [
        r["org_name"]
        for r in conn.execute("SELECT DISTINCT org_name FROM regulations ORDER BY org_name ASC").fetchall()
    ]
    cleaned = re.sub(r"\s+", "", raw_org)
    if not cleaned:
        return all_orgs[:limit]
    # 부분 일치 우선, 없으면 2글자 이상 공통 토큰 기준
    exact_sub = [o for o in all_orgs if cleaned in o or o in cleaned]
    if exact_sub:
        return exact_sub[:limit]
    tokens = [t for t in re.findall(r"[가-힣A-Za-z0-9]{2,}", cleaned) if t not in {"대한", "협회", "연맹", "체육"}]
    scored: list[tuple[int, str]] = []
    for o in all_orgs:
        score = sum(1 for t in tokens if t in o)
        if score > 0:
            scored.append((score, o))
    scored.sort(key=lambda x: (-x[0], x[1]))
    return [o for _, o in scored[:limit]]


VALID_CATEGORIES: frozenset[str] = frozenset({"admin", "game_rule", "international_rule"})


def _normalize_category(category: str | None) -> str | None:
    if not category or not category.strip():
        return None
    raw = re.sub(r"\s+", "", category.strip()).lower()
    mapping = {
        "admin": "admin",
        "행정": "admin",
        "행정규정": "admin",
        "game_rule": "game_rule",
        "경기규칙": "game_rule",
        "경기규정": "game_rule",
        "international_rule": "international_rule",
        "국제": "international_rule",
        "국제규정": "international_rule",
        "국제경기규칙": "international_rule",
        "if": "international_rule",
    }
    return mapping.get(raw, raw)


def _resolve_exact_org(
    conn: sqlite3.Connection,
    raw_org: str,
) -> tuple[str, str | list[str]]:
    """비교·조회 전 단체를 확정합니다: 약칭 -> 정식 이름 완전 일치 -> 부분 일치(2곳 이상 모호)."""
    cleaned = raw_org.strip()
    key = re.sub(r"\s+", "", cleaned).lower()
    alias_target = ORG_ALIASES.get(key)
    if alias_target:
        row = conn.execute(
            "SELECT DISTINCT org_name FROM regulations WHERE org_name = ? LIMIT 1",
            [alias_target],
        ).fetchone()
        if row:
            return "exact", row["org_name"]

    exact_row = conn.execute(
        "SELECT DISTINCT org_name FROM regulations WHERE org_name = ? LIMIT 1",
        [cleaned],
    ).fetchone()
    if exact_row:
        return "exact", exact_row["org_name"]

    # 등록된 별칭이 가리키는 정식 단체가 DB에 미수록인 경우, 부분일치(LIKE)로
    # 다른 단체(예: 국제연맹)를 오응답하지 않도록 즉시 not_found로 차단 (R01)
    if alias_target:
        merged_suggestions = list(
            dict.fromkeys(
                [
                    *_suggest_orgs(conn, cleaned, limit=3),
                    *_suggest_orgs(conn, alias_target, limit=3),
                ]
            )
        )[:3]
        return "not_found", merged_suggestions

    for expanded_reg in _expand_regional_member_candidates(key):
        reg_row = conn.execute(
            "SELECT DISTINCT org_name FROM regulations WHERE org_name = ? LIMIT 1",
            [expanded_reg],
        ).fetchone()
        if reg_row:
            return "exact", reg_row["org_name"]

    sub_rows = conn.execute(
        "SELECT DISTINCT org_name FROM regulations WHERE org_name LIKE ? ESCAPE '\\' ORDER BY org_name ASC",
        [f"%{_escape_like(cleaned)}%"],
    ).fetchall()
    if len(sub_rows) == 1:
        return "exact", sub_rows[0]["org_name"]
    if len(sub_rows) >= 2:
        return "ambiguous", [r["org_name"] for r in sub_rows]
    return "not_found", _suggest_orgs(conn, cleaned, limit=3)


@dataclass(frozen=True)
class _RegulationIndex:
    """articles.id 구간 → 규정 속성 표. FTS 일치 행을 본문을 읽지 않고 메모리에서 거르는 데 씁니다."""

    starts: tuple[int, ...]
    ends: tuple[int, ...]
    reg_ids: tuple[int, ...]
    orgs: tuple[str, ...]
    doc_types: tuple[str, ...]
    categories: tuple[str, ...]
    is_latest: tuple[bool, ...]

    def locate(self, article_id: int) -> int:
        pos = bisect_right(self.starts, article_id) - 1
        return pos if pos >= 0 and article_id <= self.ends[pos] else -1


_REGULATION_INDEX_CACHE: dict[tuple[str, int, int], _RegulationIndex | None] = {}


def _load_regulation_index(conn: sqlite3.Connection) -> _RegulationIndex | None:
    """규정별 조항 id 구간표를 만들어 캐시합니다. 구간이 연속이 아니면 None(기존 JOIN 경로 사용)."""
    cache_key: tuple[str, int, int] | None = None
    db_file = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    if db_file:
        try:
            st = os.stat(db_file)
            cache_key = (str(db_file), st.st_size, st.st_mtime_ns)
        except OSError:
            cache_key = None
        if cache_key is not None and cache_key in _REGULATION_INDEX_CACHE:
            return _REGULATION_INDEX_CACHE[cache_key]

    index: _RegulationIndex | None = None
    try:
        spans = conn.execute(
            "SELECT regulation_id, MIN(id), MAX(id), COUNT(*) FROM articles GROUP BY regulation_id"
        ).fetchall()
        regs = {
            r[0]: r[1:]
            for r in conn.execute("SELECT id, org_name, doc_type, category, is_latest FROM regulations")
        }
        spans.sort(key=lambda r: r[1])
        if spans and all(r[0] in regs and r[2] - r[1] + 1 == r[3] for r in spans):
            index = _RegulationIndex(
                starts=tuple(r[1] for r in spans),
                ends=tuple(r[2] for r in spans),
                reg_ids=tuple(r[0] for r in spans),
                orgs=tuple(str(regs[r[0]][0] or "") for r in spans),
                doc_types=tuple(str(regs[r[0]][1] or "").lower() for r in spans),
                categories=tuple(str(regs[r[0]][2] or "") for r in spans),
                is_latest=tuple(bool(regs[r[0]][3]) for r in spans),
            )
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc).lower():
            raise
        index = None  # 구버전 스키마
    if cache_key is not None:
        if len(_REGULATION_INDEX_CACHE) > 16:
            _REGULATION_INDEX_CACHE.clear()
        _REGULATION_INDEX_CACHE[cache_key] = index
    return index


@dataclass(frozen=True)
class _SearchPool:
    """재정렬 전에 따로 모으는 후보군 하나의 조건(None이면 제한 없음)과 상한."""

    size: int
    orgs: tuple[str, ...] | None = None
    doc_patterns: tuple[str, ...] | None = None


def _build_search_pools(family_pats: list[str], org_name: str | None) -> list[_SearchPool]:
    """주 검색 + 주제 규정군 + 상위 기구 후보군을 정의합니다 (v0.7.13/v0.7.14)."""
    fam = tuple(family_pats)
    pools = [_SearchPool(SEARCH_POOL_SIZE)]
    if fam:
        pools.append(_SearchPool(SEARCH_FAMILY_POOL_SIZE, doc_patterns=fam))
    if org_name:
        return pools
    pools.append(_SearchPool(SEARCH_UMBRELLA_POOL_SIZE, orgs=UMBRELLA_ORGS))
    # 상위 기구의 주제 관할 규정(예: 대한체육회 스포츠공정위원회규정 징계기준표)은 긴 표라 bm25가 크게 깎여
    # 위 후보군에 못 드는 경우가 있어, 교집합을 따로 소수 수집합니다 (v0.7.14)
    if fam and SEARCH_UMBRELLA_FAMILY_POOL_SIZE > 0:
        pools.append(_SearchPool(SEARCH_UMBRELLA_FAMILY_POOL_SIZE, orgs=UMBRELLA_ORGS, doc_patterns=fam))
        fam_low = [p.lower() for p in fam]
        for spec_org, spec_pats in SPECIALIZED_UMBRELLA_RULES:
            if any(sp in fp or fp in sp for fp in fam_low for sp in spec_pats):
                pools.append(
                    _SearchPool(SEARCH_UMBRELLA_FAMILY_POOL_SIZE, orgs=(spec_org,), doc_patterns=spec_pats)
                )
    return pools


def _fts_candidates_by_index(
    conn: sqlite3.Connection,
    index: _RegulationIndex,
    fts_expr: str,
    pools: list[_SearchPool],
    *,
    org_name: str | None,
    exact_org: bool,
    category: str | None,
    only_latest: bool,
    latest_overrides: tuple[frozenset[int], frozenset[int]] | None,
) -> list[sqlite3.Row]:
    """FTS 색인을 한 번만 훑어 (id, 점수)를 얻고, 후보군별 상위 행만 본문을 읽어 반환합니다.

    후보군마다 articles를 JOIN하면 일치 행 수만큼 본문 페이지를 읽어 콜드 스타트 첫 검색이 느려집니다.
    """
    org_low = org_name.strip().lower() if org_name else ""

    def base_ok(i: int) -> bool:
        if only_latest and not _is_reg_latest(index.is_latest[i], index.reg_ids[i], latest_overrides):
            return False
        if org_name:
            if exact_org:
                if index.orgs[i] != org_name.strip():
                    return False
            elif org_low not in index.orgs[i].lower():
                return False
        return not category or index.categories[i] == category

    # 규정 단위로 소속 후보군을 미리 계산
    membership: list[tuple[int, ...]] = []
    pool_pats = [None if p.doc_patterns is None else [d.lower() for d in p.doc_patterns] for p in pools]
    for i in range(len(index.starts)):
        if not base_ok(i):
            membership.append(())
            continue
        doc = index.doc_types[i]
        membership.append(
            tuple(
                k
                for k, pool in enumerate(pools)
                if (pool.orgs is None or index.orgs[i] in pool.orgs)
                and (pool_pats[k] is None or any(d in doc for d in pool_pats[k] or ()))
            )
        )

    hits: list[list[tuple[float, int]]] = [[] for _ in pools]
    for rowid, score in conn.execute(
        f"SELECT rowid, {_BM25_WEIGHTED} FROM articles_fts WHERE articles_fts MATCH ?", [fts_expr]
    ):
        pos = index.locate(rowid)
        if pos < 0:
            continue
        for k in membership[pos]:
            hits[k].append((score, rowid))

    chosen: dict[int, float] = {}
    for k, pool in enumerate(pools):
        for score, rowid in heapq.nsmallest(pool.size, hits[k]):
            chosen[rowid] = score
    if not chosen:
        return []
    return conn.execute(
        """
        SELECT a.*, CAST(j.value AS REAL) AS rank_score
        FROM json_each(?) AS j
        CROSS JOIN articles AS a ON a.id = CAST(j.key AS INTEGER)
        """,
        [json.dumps({str(k): v for k, v in chosen.items()})],
    ).fetchall()


def _fts_candidates_by_join(
    conn: sqlite3.Connection,
    fts_expr: str,
    pools: list[_SearchPool],
    extra_where: str,
    base_params: list[Any],
) -> list[sqlite3.Row]:
    """조항 id 구간이 연속이 아닌 DB용 기존 JOIN 경로."""
    candidates: dict[int, sqlite3.Row] = {}
    for pool in pools:
        where_sql, params = extra_where, list(base_params)
        if pool.orgs is not None:
            where_sql += f" AND a.org_name IN ({','.join('?' * len(pool.orgs))})"
            params.extend(pool.orgs)
        if pool.doc_patterns is not None:
            where_sql += " AND (" + " OR ".join("a.doc_type LIKE ?" for _ in pool.doc_patterns) + ")"
            params.extend(f"%{p}%" for p in pool.doc_patterns)
        for row in conn.execute(
            f"""
            SELECT a.*, {_BM25_WEIGHTED} AS rank_score
            FROM articles_fts
            JOIN articles a ON a.id = articles_fts.rowid
            WHERE articles_fts MATCH ? {where_sql}
            ORDER BY rank_score ASC
            LIMIT ?
            """,
            [fts_expr, *params, pool.size],
        ).fetchall():
            candidates[row["id"]] = row
    return list(candidates.values())


def _hybrid_search_rows(
    conn: sqlite3.Connection,
    query: str,
    org_name: str | None = None,
    category: str | None = None,
    only_latest: bool = True,
    limit: int = DEFAULT_SEARCH_LIMIT,
    exact_org: bool = False,
    latest_overrides: tuple[frozenset[int], frozenset[int]] | None = None,
    deadline: float | None = None,
    like_budget: float | None = None,
) -> list[sqlite3.Row]:
    """시간 예산(progress handler)을 적용해 하이브리드 검색을 실행합니다.

    deadline은 도구 호출 단위로 공유되는 monotonic 마감 시각입니다. 초과 시
    sqlite가 쿼리를 중단하고 _QueryTimeoutError로 변환됩니다.
    like_budget을 주면 LIKE 전수 스캔에만 그 시간(초)을 배정하고, 초과 시 _LikeScanTimeoutError를 냅니다.
    """
    effective_deadline = deadline if deadline is not None else time.monotonic() + QUERY_TIME_BUDGET_SECONDS
    conn.set_progress_handler(lambda: 1 if time.monotonic() > effective_deadline else 0, 10000)
    try:
        return _hybrid_search_rows_inner(
            conn,
            query=query,
            org_name=org_name,
            category=category,
            only_latest=only_latest,
            limit=limit,
            exact_org=exact_org,
            latest_overrides=latest_overrides,
            deadline=effective_deadline,
            like_budget=like_budget,
        )
    except sqlite3.OperationalError as exc:
        if "interrupted" in str(exc).lower():
            raise _QueryTimeoutError(str(exc)) from exc
        raise
    finally:
        conn.set_progress_handler(None, 0)


def _hybrid_search_rows_inner(
    conn: sqlite3.Connection,
    query: str,
    org_name: str | None = None,
    category: str | None = None,
    only_latest: bool = True,
    limit: int = DEFAULT_SEARCH_LIMIT,
    exact_org: bool = False,
    latest_overrides: tuple[frozenset[int], frozenset[int]] | None = None,
    deadline: float | None = None,
    like_budget: float | None = None,
) -> list[sqlite3.Row]:
    """FTS5 전문 검색 + 한국어 합성어 대응 LIKE 하이브리드 검색."""
    q_clean = query.strip()
    if not q_clean:
        return []

    where_clauses: list[str] = []
    base_params: list[Any] = []
    if only_latest:
        lat_sql, lat_params = _latest_filter_sql("a.is_latest", "a.regulation_id", latest_overrides)
        where_clauses.append(lat_sql)
        base_params.extend(lat_params)
    if org_name:
        if exact_org:
            where_clauses.append("a.org_name = ?")
            base_params.append(org_name.strip())
        else:
            where_clauses.append("a.org_name LIKE ? ESCAPE '\\'")
            base_params.append(f"%{_escape_like(org_name.strip())}%")
    if category:
        where_clauses.append("a.category = ?")
        base_params.append(category)
    extra_where = (" AND " + " AND ".join(where_clauses)) if where_clauses else ""

    results: list[sqlite3.Row] = []
    seen_ids: set[int] = set()

    # 후보군(주 검색 + 주제 규정군 + 상위 기구)을 모은 뒤 _rerank_search_rows로 재정렬 (v0.7.13)
    family_pats = _topic_family_patterns(q_clean)
    pools = _build_search_pools(family_pats, org_name)
    index = _load_regulation_index(conn)

    for op in ("AND", "OR"):
        if len(results) >= limit:
            break
        fts_expr = _build_fts_query(q_clean, operator=op)
        if not fts_expr:
            break
        try:
            if index is not None:
                candidates = _fts_candidates_by_index(
                    conn,
                    index,
                    fts_expr,
                    pools,
                    org_name=org_name,
                    exact_org=exact_org,
                    category=category,
                    only_latest=only_latest,
                    latest_overrides=latest_overrides,
                )
            else:
                candidates = _fts_candidates_by_join(conn, fts_expr, pools, extra_where, base_params)
        except sqlite3.OperationalError:
            # 시간 예산 초과로 중단된 경우 삼키지 않고 상위로 전파한다
            if deadline is not None and time.monotonic() > deadline:
                raise
            candidates = []
        candidates = [r for r in candidates if r["id"] not in seen_ids]
        for row in _rerank_search_rows(candidates, family_pats, scoped=bool(org_name)):
            seen_ids.add(row["id"])
            results.append(row)

    if not results:
        # LIKE 폴백은 토큰마다 전수 스캔 조건이 늘어나므로 토큰 상한으로 패턴 수를 제한한다
        # (전체 질의 1개 + 토큰 최대 16개 = 패턴 최대 17개).
        tokens = _query_tokens(q_clean)[:MAX_QUERY_TOKENS]
        like_patterns = [f"%{_escape_like(q_clean)}%"] + [f"%{_escape_like(t)}%" for t in tokens if t != q_clean]
        like_conds = " OR ".join(
            "(a.article_title LIKE ? ESCAPE '\\' OR a.content LIKE ? ESCAPE '\\' OR a.doc_type LIKE ? ESCAPE '\\')"
            for _ in like_patterns
        )
        like_params: list[Any] = []
        for pat in like_patterns:
            like_params.extend([pat, pat, pat])

        esc_q = f"%{_escape_like(q_clean)}%"
        sql_like = f"""
            SELECT a.*, 0.0 AS rank_score
            FROM articles a
            WHERE ({like_conds}) {extra_where}
            ORDER BY
                CASE WHEN a.article_title LIKE ? ESCAPE '\\' THEN 0 ELSE 1 END,
                CASE WHEN a.content LIKE ? ESCAPE '\\' THEN 0 ELSE 1 END,
                a.effective_date DESC,
                a.id ASC
            LIMIT ?
        """
        if like_budget is not None:
            like_deadline = time.monotonic() + like_budget
            if deadline is not None:
                like_deadline = min(like_deadline, deadline)
            conn.set_progress_handler(lambda: 1 if time.monotonic() > like_deadline else 0, 10000)
        try:
            like_rows = conn.execute(
                sql_like,
                [*like_params, *base_params, esc_q, esc_q, limit * 2],
            ).fetchall()
        except sqlite3.OperationalError as exc:
            if like_budget is not None and "interrupted" in str(exc).lower():
                raise _LikeScanTimeoutError(str(exc)) from exc
            raise
        for row in like_rows:
            if row["id"] not in seen_ids:
                seen_ids.add(row["id"])
                results.append(row)

    return results[:limit]


def svc_list_available_regulations(
    org_name: str | None = None,
    keyword: str | None = None,
    category: str | None = None,
    only_latest: bool = True,
    limit: int = DEFAULT_LIST_LIMIT,
    cursor: str | None = None,
    db_path: Path | None = None,
    as_of: str | None = None,
) -> ServiceResult:
    """단체별 규정 요약 또는 조건별 규정 목록을 조회합니다.

    입력 상한: org_name 100자, keyword 200자, category 50자, cursor 2048자.
    """
    for length_err in (
        _validate_length(org_name, "org_name", MAX_ORG_NAME_CHARS, "list_available_regulations() 로 등록된 단체명을 확인하세요."),
        _validate_length(keyword, "keyword", MAX_KEYWORD_CHARS, 'list_available_regulations(keyword="정관") 처럼 짧은 키워드로 호출하세요.'),
        _validate_length(category, "category", MAX_CATEGORY_CHARS, 'list_available_regulations(category="international_rule") 처럼 호출하세요.'),
        _validate_length(cursor, "cursor", MAX_CURSOR_CHARS, "list_available_regulations() 로 처음부터 다시 조회하세요."),
    ):
        if length_err is not None:
            return length_err
    ref_date = _today_kst_yyyymmdd(as_of)
    clamped_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    org_input = org_name.strip() if org_name and org_name.strip() else None
    resolved_org = _resolve_org_alias(org_input)
    raw_kw = _normalize_doc_raw(keyword) if keyword and keyword.strip() else None
    alias_kws = _resolve_doc_alias_candidates(keyword) if keyword and keyword.strip() else []
    resolved_kw = raw_kw
    resolved_cat = _normalize_category(category)
    db_ver = _db_fingerprint(db_path)
    offset = 0
    if cursor and cursor.strip():
        cur_data, cur_err = _decode_cursor(
            cursor,
            expected_kind="list",
            db_ver=db_ver,
            retry_hint="list_available_regulations() 로 처음부터 다시 조회하세요.",
        )
        if cur_err is not None:
            return cur_err
        assert cur_data is not None
        offset = int(cur_data["o"])
        cur_org = str(cur_data.get("org") or "")
        cur_kw = str(cur_data.get("kw") or "")
        cur_cat = str(cur_data.get("cat") or "")
        cur_lat = bool(cur_data.get("lat", True))
        cur_mismatches: list[str] = []
        if resolved_org and resolved_org != cur_org:
            cur_mismatches.append(f"org_name(요청={resolved_org}, 커서={cur_org or '없음'})")
        if raw_kw and raw_kw != cur_kw and cur_kw not in alias_kws:
            cur_mismatches.append(f"keyword(요청={raw_kw}, 커서={cur_kw or '없음'})")
        if resolved_cat and resolved_cat != cur_cat:
            cur_mismatches.append(f"category(요청={resolved_cat}, 커서={cur_cat or '없음'})")
        if only_latest is False and cur_lat is True:
            cur_mismatches.append("only_latest(요청=False, 커서=True)")
        if cur_mismatches:
            return _error_result(
                "INVALID_INPUT",
                f"cursor가 현재 조회 조건과 일치하지 않습니다: {', '.join(cur_mismatches)}.",
                "list_available_regulations() 로 처음부터 다시 조회하거나 cursor만 전달하세요.",
            )
        if not resolved_org and cur_org:
            resolved_org = cur_org
            org_input = cur_org
        if cur_kw:
            resolved_kw = cur_kw
            alias_kws = _resolve_doc_alias_candidates(cur_kw)
        if not resolved_cat and cur_cat:
            resolved_cat = cur_cat
        if "lat" in cur_data and only_latest is True:
            only_latest = cur_lat
    if resolved_cat and resolved_cat not in VALID_CATEGORIES:
        return _error_result(
            "INVALID_INPUT",
            f"지원하지 않는 category 값입니다: '{category}' (허용값: admin, game_rule, international_rule).",
            'list_available_regulations(category="international_rule") 또는 category 없이 호출하세요.',
        )
    if resolved_kw and not _has_searchable_token(resolved_kw):
        return _error_result(
            "INVALID_INPUT",
            f"규정명 키워드('{keyword}')에 검색 가능한 문자(한글·영문·숫자)가 없습니다.",
            'list_available_regulations(keyword="정관") 처럼 유효한 키워드를 입력하세요.',
        )

    with closing(_connect(db_path)) as conn:
        latest_overrides = _get_dynamic_latest_overrides(conn, db_ver, ref_date)

        # 1) 필터 없이 호출된 경우: 컨텍스트 폭주 방지를 위해 단체별 요약만 반환
        if not resolved_org and not resolved_kw and not resolved_cat:
            if only_latest:
                lat_cond, lat_params = _latest_filter_sql("is_latest", "id", latest_overrides)
                latest_sql = f"WHERE {lat_cond}"
            else:
                latest_sql, lat_params = "", []
            org_rows = conn.execute(
                f"""
                SELECT org_name, COUNT(*) AS cnt,
                       SUM(CASE WHEN category = 'international_rule' THEN 1 ELSE 0 END) AS intl_cnt
                FROM regulations
                {latest_sql}
                GROUP BY org_name
                ORDER BY org_name ASC
                """,
                lat_params,
            ).fetchall()
            if not org_rows:
                return _error_result("NOT_FOUND", "DB에 등록된 규정이 없습니다.")

            def _is_kpc_org(name: str) -> bool:
                return name.startswith("대한장애인") or name in {"한국농아인스포츠연맹", "한국시각장애인스포츠연맹"}

            regional_sports = [
                r for r in org_rows if r["intl_cnt"] < r["cnt"] and r["org_name"] in REGIONAL_SPORTS_COUNCILS
            ]
            regional_para = [
                r for r in org_rows if r["intl_cnt"] < r["cnt"] and r["org_name"] in REGIONAL_PARA_COUNCILS
            ]
            regional_members = [
                r for r in org_rows if r["intl_cnt"] < r["cnt"] and _is_regional_member_org(r["org_name"])
            ]
            domestic = [
                r
                for r in org_rows
                if r["intl_cnt"] < r["cnt"]
                and not _is_kpc_org(r["org_name"])
                and r["org_name"] not in REGIONAL_SPORTS_COUNCILS
                and r["org_name"] not in REGIONAL_PARA_COUNCILS
                and not _is_regional_member_org(r["org_name"])
            ]
            para_orgs = [r for r in org_rows if r["intl_cnt"] < r["cnt"] and _is_kpc_org(r["org_name"])]
            intl = [r for r in org_rows if r["intl_cnt"] == r["cnt"]]
            total_regs = sum(r["cnt"] for r in org_rows)
            group_parts = [f"국내 {len(domestic)}"]
            if regional_sports:
                group_parts.append(f"시·도체육회 {len(regional_sports)}")
            if regional_members:
                group_parts.append(f"시·도종목단체 {len(regional_members)}")
            if para_orgs:
                group_parts.append(f"장애인체육 {len(para_orgs)}")
            if regional_para:
                group_parts.append(f"시·도장애인체육회 {len(regional_para)}")
            group_parts.append(f"국제 {len(intl)}")
            lines = [
                f"총 {len(org_rows)}개 단체({'·'.join(group_parts)}), {total_regs}건의 규정이 등록되어 있습니다"
                + (" (최신 기준)." if only_latest else " (전체 이력 기준).")
                + "\n"
            ]
            if domestic:
                lines.append("## 국내 체육단체")
                lines.append(", ".join(f"{r['org_name']}({r['cnt']})" for r in domestic))
            if regional_sports:
                lines.append("\n## 시·도체육회")
                lines.append(", ".join(f"{r['org_name']}({r['cnt']})" for r in regional_sports))
            if regional_members:
                lines.append("\n## 시·도종목단체")
                lines.append(", ".join(f"{r['org_name']}({r['cnt']})" for r in regional_members))
            if para_orgs:
                lines.append("\n## 국내 장애인체육단체")
                lines.append(", ".join(f"{r['org_name']}({r['cnt']})" for r in para_orgs))
            if regional_para:
                lines.append("\n## 시·도장애인체육회")
                lines.append(", ".join(f"{r['org_name']}({r['cnt']})" for r in regional_para))
            if intl:
                lines.append("\n## 국제연맹(IF)")
                lines.append(", ".join(f"{r['org_name']}({r['cnt']})" for r in intl))
            sample_org = "대한체육회" if any(r["org_name"] == "대한체육회" for r in org_rows) else org_rows[0]["org_name"]
            lines.append(
                f"\n{HINT_PREFIX} list_available_regulations(org_name=\"{sample_org}\") 로 특정 단체의 규정 목록을 확인하거나, "
                f"list_available_regulations(category=\"international_rule\") 로 국제연맹 경기규칙을 확인하세요."
            )
            return ServiceResult(text="\n".join(lines), is_error=False)

        # 2) 단체명 확정 (타 도구와 일관되게 _resolve_exact_org 사용 — 모호 단체 혼합 차단)
        canonical_org: str | None = None
        if org_input:
            org_status, org_resolved = _resolve_exact_org(conn, org_input)
            if org_status == "ambiguous":
                cands = list(org_resolved)
                return _error_result(
                    "AMBIGUOUS_ORG",
                    f"단체명 '{org_input}'이(가) 모호합니다({len(cands)}곳 일치: {', '.join(cands)}).",
                    f"list_available_regulations(org_name={_q(cands[0])}) 처럼 정식 명칭으로 다시 호출하세요.",
                )
            if org_status == "not_found":
                unavail = _unavailable_org_error(org_name)
                if unavail:
                    return unavail
                suggestions = list(org_resolved)
                alias_target = _lookup_org_alias_target(org_name)
                if alias_target:
                    msg = f"요청한 '{org_name}'({alias_target})의 규정은 현재 DB에 수록되어 있지 않습니다."
                else:
                    msg = f"조건에 일치하는 규정이 없습니다 (단체: {org_name}, 키워드: {keyword or '없음'}, 분류: {category or '전체'})."
                if suggestions:
                    return _error_result(
                        "NOT_FOUND",
                        msg,
                        f"list_available_regulations(org_name={_q(suggestions[0])}) (관련 수록 단체: {', '.join(suggestions)})",
                    )
                return _error_result(
                    "NOT_FOUND",
                    msg,
                    "list_available_regulations() 로 등록된 단체 목록을 먼저 확인하세요.",
                )
            canonical_org = str(org_resolved)
            resolved_org = canonical_org

        # 3) 규정명 키워드·카테고리 필터 조회
        # - 단체 지정 시: 원본 키워드 우선, 0건일 때만 DOC_ALIASES 후보 순차 폴백
        # - 전체 단체 탐색(org_name 없음) 시: 원본 키워드와 별칭 후보를 합집합 조회(원본 일치 상단 정렬)
        def _query_list_rows(kw_vals: list[str] | None) -> tuple[int, list[sqlite3.Row]]:
            where_clauses: list[str] = []
            params: list[Any] = []
            if only_latest:
                lat_cond, lat_params = _latest_filter_sql("is_latest", "id", latest_overrides)
                where_clauses.append(lat_cond)
                params.extend(lat_params)
            if canonical_org:
                where_clauses.append("org_name = ?")
                params.append(canonical_org)
            order_prefix = ""
            order_params: list[Any] = []
            if kw_vals:
                kw_or = " OR ".join("REPLACE(doc_type, ' ', '') LIKE ? ESCAPE '\\'" for _ in kw_vals)
                where_clauses.append(f"({kw_or})")
                for kv in kw_vals:
                    params.append(f"%{_escape_like(kv)}%")
                if len(kw_vals) > 1:
                    order_prefix = "CASE WHEN REPLACE(doc_type, ' ', '') LIKE ? ESCAPE '\\' THEN 0 ELSE 1 END, "
                    order_params.append(f"%{_escape_like(kw_vals[0])}%")
            if resolved_cat:
                where_clauses.append("category = ?")
                params.append(resolved_cat)
            where_sql = "WHERE " + " AND ".join(where_clauses)
            cnt = conn.execute(f"SELECT COUNT(*) FROM regulations {where_sql}", params).fetchone()[0]
            fetched = conn.execute(
                f"""
                SELECT id, org_name, doc_type, effective_date, category, article_count, annex_count, is_latest, legacy_warning
                FROM regulations
                {where_sql}
                ORDER BY {order_prefix}org_name ASC, doc_type ASC, effective_date DESC
                LIMIT ? OFFSET ?
                """,
                [*params, *order_params, clamped_limit, offset],
            ).fetchall()
            return cnt, fetched

        if resolved_kw and not canonical_org and alias_kws:
            total_matched, rows = _query_list_rows([resolved_kw, *alias_kws])
        else:
            total_matched, rows = _query_list_rows([resolved_kw] if resolved_kw else None)
            if not rows and offset == 0 and alias_kws:
                for akw in alias_kws:
                    total_matched, rows = _query_list_rows([akw])
                    if rows:
                        resolved_kw = akw
                        break

        if not rows:
            if offset > 0 and total_matched > 0:
                return _error_result(
                    "INVALID_INPUT",
                    f"요청한 cursor 위치({offset})가 전체 결과({total_matched}건) 범위를 벗어났습니다.",
                    "list_available_regulations() 로 처음부터 다시 조회하세요.",
                )
            unavail = _unavailable_org_error(org_name)
            if unavail:
                return unavail
            if resolved_org:
                suggestions = _suggest_orgs(conn, resolved_org)
                if suggestions:
                    return _error_result(
                        "NOT_FOUND",
                        f"조건에 일치하는 규정이 없습니다 (단체: {org_name}, 키워드: {keyword or '없음'}, 분류: {category or '전체'}).",
                        f"list_available_regulations(org_name={_q(suggestions[0])}) (유사 단체: {', '.join(suggestions)})",
                    )
            return _error_result(
                "NOT_FOUND",
                f"조건에 일치하는 규정이 없습니다 (단체: {org_name or '전체'}, 키워드: {keyword or '없음'}, 분류: {category or '전체'}).",
                "list_available_regulations() 로 등록된 단체 목록을 먼저 확인하세요.",
            )

        scope_parts = []
        if resolved_org:
            scope_parts.append(f"단체: {resolved_org}")
        if resolved_kw:
            scope_parts.append(f"키워드: {resolved_kw}")
        if resolved_cat:
            scope_parts.append(f"분류: {resolved_cat}")
        scope_str = ", ".join(scope_parts)

        if offset > 0:
            header = f"조건({scope_str}) 일치 규정 총 {total_matched}건 중 {offset + 1}~{offset + len(rows)}번째({len(rows)}건) 표시:\n"
        else:
            header = f"조건({scope_str}) 일치 규정 총 {total_matched}건 중 {len(rows)}건 표시:\n"
        lines = [header]
        for r in rows:
            legacy_warn = r["legacy_warning"] if "legacy_warning" in r.keys() else ""
            is_future = _is_future_effective_date(r["effective_date"], ref_date)
            if is_future:
                has_cur = _has_current_edition(conn, r["org_name"], r["doc_type"], ref_date)
                latest_tag = "[시행 예정]"
                warn_suffix = f" — 주의: {_future_warning_text(r['effective_date'], has_cur)}"
            elif legacy_warn:
                latest_tag = "[폐지]" if _is_repealed_warning(legacy_warn) else "[구버전 주의]"
                warn_suffix = f" — 주의: {legacy_warn}"
            else:
                eff_latest = _is_reg_latest(r["is_latest"], int(r["id"]), latest_overrides)
                latest_tag = "[최신]" if eff_latest else "[구버전]"
                warn_suffix = ""
            lines.append(
                f"- {latest_tag}[{r['category']}] {r['org_name']} | {r['doc_type']} "
                f"(시행일: {r['effective_date']}, 조항 {r['article_count']}개, 별표 {r['annex_count']}개){warn_suffix}"
            )

        next_offset = offset + len(rows)
        remaining = total_matched - next_offset
        if remaining > 0:
            cur_payload: dict[str, Any] = {"k": "list", "v": db_ver, "o": next_offset}
            if resolved_org:
                cur_payload["org"] = resolved_org
            if resolved_kw:
                cur_payload["kw"] = resolved_kw
            if resolved_cat:
                cur_payload["cat"] = resolved_cat
            if not only_latest:
                cur_payload["lat"] = False
            next_cur = _encode_cursor(cur_payload)
            next_parts: list[str] = []
            if resolved_org:
                next_parts.append(f"org_name={_q(resolved_org)}")
            if resolved_kw:
                next_parts.append(f"keyword={_q(resolved_kw)}")
            if resolved_cat:
                next_parts.append(f"category={_q(resolved_cat)}")
            if not only_latest:
                next_parts.append("only_latest=False")
            next_parts.append(f"limit={clamped_limit}")
            next_parts.append(f"cursor={_q(next_cur)}")
            next_list_call = f"list_available_regulations({', '.join(next_parts)})"
            lines.append(f"\n(남은 {remaining}건 — 다음 페이지: {next_list_call})")

        top = rows[0]
        first_art = None
        hint_reg = top
        for candidate in rows:
            art = conn.execute(
                """
                SELECT * FROM articles
                WHERE regulation_id = ?
                ORDER BY CASE WHEN chunk_type = 'article' THEN 0 ELSE 1 END, id ASC
                LIMIT 1
                """,
                [candidate["id"]],
            ).fetchone()
            if art is not None:
                first_art = art
                hint_reg = candidate
                break
        if first_art is not None:
            hint_latest = _is_reg_latest(hint_reg["is_latest"], int(hint_reg["id"]), latest_overrides)
            exact_hint = _build_exact_hint_call(first_art, only_latest=hint_latest)
        else:
            hint_latest = _is_reg_latest(top["is_latest"], int(top["id"]), latest_overrides)
            extra_latest = "" if hint_latest else ", only_latest=False"
            exact_hint = (
                f"get_exact_article(org_name={_q(top['org_name'])}, "
                f"doc_type={_q(top['doc_type'])}, article_num=\"제1조\"{extra_latest})"
            )
        sample_kw = _pick_executable_search_keyword(first_art, hint_reg["doc_type"], resolved_kw)
        kw_q = _q(sample_kw)
        org_q = _q(hint_reg["org_name"])
        search_latest_arg = "" if (only_latest or hint_latest) else ", only_latest=False"
        lines.append(
            f"\n{HINT_PREFIX} search_regulations(query={kw_q}, org_name={org_q}{search_latest_arg}) 또는 "
            f"{exact_hint}"
        )
        return ServiceResult(text="\n".join(lines), is_error=False)


def svc_search_regulations(
    query: str,
    org_name: str | None = None,
    category: str | None = None,
    only_latest: bool = True,
    limit: int = DEFAULT_SEARCH_LIMIT,
    db_path: Path | None = None,
    as_of: str | None = None,
) -> ServiceResult:
    """규정 조항 및 별표·경기규칙에서 키워드를 검색하고, 1순위 결과의 원문 조회 호출을 안내합니다.

    입력 상한: query 200자·토큰 16개, org_name 100자, category 50자.
    검색 쿼리 시간 예산은 호출당 8초입니다.
    """
    try:
        return _svc_search_regulations_impl(
            query=query,
            org_name=org_name,
            category=category,
            only_latest=only_latest,
            limit=limit,
            db_path=db_path,
            as_of=as_of,
        )
    except _QueryTimeoutError:
        return _error_result(
            "QUERY_TIMEOUT",
            f"검색이 시간 예산({QUERY_TIME_BUDGET_SECONDS:.0f}초)을 초과해 중단됐습니다.",
            'search_regulations(query="징계") 처럼 더 짧은 핵심 단어로 다시 호출하세요.',
        )


def _svc_search_regulations_impl(
    query: str,
    org_name: str | None = None,
    category: str | None = None,
    only_latest: bool = True,
    limit: int = DEFAULT_SEARCH_LIMIT,
    db_path: Path | None = None,
    as_of: str | None = None,
) -> ServiceResult:
    if not query or not query.strip():
        return _error_result(
            "INVALID_INPUT",
            "검색어(query)가 비어 있습니다.",
            'search_regulations(query="징계") 처럼 1글자 이상의 검색어를 입력하세요.',
        )
    query_err = _validate_query_input(
        query,
        "검색어(query)",
        'search_regulations(query="징계") 처럼 핵심 단어만 남겨 다시 호출하세요.',
    )
    if query_err is not None:
        return query_err
    for length_err in (
        _validate_length(org_name, "org_name", MAX_ORG_NAME_CHARS, "list_available_regulations() 로 등록된 단체명을 확인하세요."),
        _validate_length(category, "category", MAX_CATEGORY_CHARS, 'search_regulations(query="foul", category="international_rule") 처럼 호출하세요.'),
    ):
        if length_err is not None:
            return length_err
    if not _has_searchable_token(query):
        return _error_result(
            "INVALID_INPUT",
            f"검색어('{query.strip()}')에 검색 가능한 문자(한글·영문·숫자)가 없습니다.",
            'search_regulations(query="징계") 처럼 유효한 검색어를 입력하세요.',
        )

    resolved_cat = _normalize_category(category)
    if resolved_cat and resolved_cat not in VALID_CATEGORIES:
        return _error_result(
            "INVALID_INPUT",
            f"지원하지 않는 category 값입니다: '{category}' (허용값: admin, game_rule, international_rule).",
            'search_regulations(query="foul", category="international_rule") 처럼 호출하세요.',
        )

    clamped_limit = max(1, min(int(limit), MAX_SEARCH_LIMIT))
    org_input = org_name.strip() if org_name and org_name.strip() else None
    resolved_org: str | None = None
    effective_query = query.strip()
    retry_note = ""
    ref_date = _today_kst_yyyymmdd(as_of)
    db_ver = _db_fingerprint(db_path)
    deadline = time.monotonic() + QUERY_TIME_BUDGET_SECONDS

    with closing(_connect(db_path)) as conn:
        latest_overrides = _get_dynamic_latest_overrides(conn, db_ver, ref_date)
        search_overrides = latest_overrides if only_latest else None
        if org_input:
            org_status, org_resolved = _resolve_exact_org(conn, org_input)
            if org_status == "ambiguous":
                cands = list(org_resolved)
                return _error_result(
                    "AMBIGUOUS_ORG",
                    f"단체명 '{org_input}'이(가) 모호합니다({len(cands)}곳 일치: {', '.join(cands)}).",
                    f"search_regulations(query={_q(effective_query)}, org_name={_q(cands[0])}) 처럼 정식 명칭으로 다시 호출하세요.",
                )
            if org_status == "not_found":
                unavail = _unavailable_org_error(org_name)
                if unavail:
                    return unavail
                suggestions = list(org_resolved)
                alias_target = _lookup_org_alias_target(org_name)
                msg = (
                    f"요청한 '{org_name}'({alias_target})의 규정은 현재 DB에 수록되어 있지 않습니다."
                    if alias_target
                    else f"단체 '{org_name}'에 해당하는 규정이 DB에 없습니다."
                )
                if suggestions:
                    return _error_result(
                        "NOT_FOUND",
                        msg,
                        f"search_regulations(query={_q(effective_query)}, org_name={_q(suggestions[0])}) (관련 수록 단체: {', '.join(suggestions)})",
                    )
                return _error_result(
                    "NOT_FOUND",
                    msg,
                    "list_available_regulations() 로 등록된 단체명을 확인하세요.",
                )
            resolved_org = str(org_resolved)

        # 재시도할 확장어가 있으면 LIKE 전수 스캔이 예산을 모두 쓰지 못하게 절반만 배정합니다.
        expanded = _expand_query_alias(effective_query)
        has_retry = bool((expanded and expanded != effective_query) or _expand_ko_to_en_query(effective_query))
        scan_timeout: _LikeScanTimeoutError | None = None
        try:
            rows = _hybrid_search_rows(
                conn,
                query=effective_query,
                org_name=resolved_org,
                category=resolved_cat,
                only_latest=only_latest,
                limit=clamped_limit,
                exact_org=bool(resolved_org),
                latest_overrides=search_overrides,
                deadline=deadline,
                like_budget=QUERY_TIME_BUDGET_SECONDS / 2 if has_retry else None,
            )
        except _LikeScanTimeoutError as exc:
            rows, scan_timeout = [], exc

        # 0건 시 약칭/동의어 확장 및 한영 교차 검색 자동 재시도
        if not rows:
            if expanded and expanded != effective_query:
                rows = _hybrid_search_rows(
                    conn,
                    query=expanded,
                    org_name=resolved_org,
                    category=resolved_cat,
                    only_latest=only_latest,
                    limit=clamped_limit,
                    exact_org=bool(resolved_org),
                    latest_overrides=search_overrides,
                    deadline=deadline,
                )
                if rows:
                    retry_note = f" (자동 확장: '{effective_query}' -> '{expanded}')"
                    effective_query = expanded

        if not rows:
            en_expanded = _expand_ko_to_en_query(effective_query)
            if en_expanded:
                rows = _hybrid_search_rows(
                    conn,
                    query=en_expanded,
                    org_name=resolved_org,
                    category=resolved_cat,
                    only_latest=only_latest,
                    limit=clamped_limit,
                    exact_org=bool(resolved_org),
                    latest_overrides=search_overrides,
                    deadline=deadline,
                )
                if rows:
                    retry_note = f" (한영 교차 확장: '{effective_query}' -> '{en_expanded}')"
                    effective_query = en_expanded

        if not rows and scan_timeout is not None:
            raise scan_timeout  # 끝까지 찾아보지 못했으므로 '없음'으로 단정하지 않음
        if not rows:
            if resolved_org:
                return _error_result(
                    "NOT_FOUND",
                    f"'{resolved_org}' 규정에서 '{effective_query}' 검색 결과가 없습니다.",
                    f"search_regulations(query={_q(effective_query)}) 로 전체 단체에서 검색하거나 "
                    f"list_available_regulations(org_name={_q(resolved_org)}) 로 보유 규정을 확인하세요.",
                )
            return _error_result(
                "NOT_FOUND",
                f"전체 규정에서 '{effective_query}' 검색 결과가 없습니다.",
                "더 짧은 핵심 단어(예: '징계', '선발', '임원', 'foul', 'offside')로 search_regulations(query=...) 를 다시 호출하세요.",
            )

        future_notes: dict[tuple[str, str, str], str] = {}
        superseded_notes: dict[int, str] = {}
        for r in rows:
            if _is_future_effective_date(r["effective_date"], ref_date):
                k = (r["org_name"], r["doc_type"], r["effective_date"])
                if k not in future_notes:
                    has_cur = _has_current_edition(conn, r["org_name"], r["doc_type"], ref_date)
                    future_notes[k] = _future_warning_text(r["effective_date"], has_cur)
            elif "regulation_id" in r.keys():
                reg_id = int(r["regulation_id"])
                if not _is_reg_latest(r["is_latest"], reg_id, latest_overrides):
                    if reg_id not in superseded_notes:
                        lat_date = _latest_edition_date(conn, r["org_name"], r["doc_type"], latest_overrides)
                        superseded_notes[reg_id] = _superseded_warning_text(r["effective_date"], lat_date)
        source_urls = _collect_source_urls(conn, rows)

    scope_parts = []
    if resolved_org:
        scope_parts.append(f"단체: {resolved_org}")
    if resolved_cat:
        scope_parts.append(f"분류: {resolved_cat}")
    scope = f" ({', '.join(scope_parts)})" if scope_parts else ""
    blocks = [f"검색어 '{effective_query}' 결과 {len(rows)}건{scope}{retry_note}:\n"]
    shown_url_regs: set[int] = set()
    for idx, r in enumerate(rows, start=1):
        title_part = _article_title_part(r)
        ev_id = _row_evidence_id(r)
        ev_part = f" [evidence_id: {ev_id}]" if ev_id else ""
        snippet, _ = _extract_keyword_snippet(r["content"], effective_query, SNIPPET_MAX_CHARS)
        wrapped = wrap_external_data(snippet)
        legacy_warn = r["legacy_warning"] if "legacy_warning" in r.keys() else ""
        warn_lines: list[str] = []
        fut_note = future_notes.get((r["org_name"], r["doc_type"], r["effective_date"]))
        if fut_note:
            warn_lines.append(f"[시행 예정] {fut_note}")
        elif "regulation_id" in r.keys() and int(r["regulation_id"]) in superseded_notes:
            warn_lines.append(f"[구버전] {superseded_notes[int(r['regulation_id'])]}")
        if legacy_warn:
            warn_tag = "[폐지]" if _is_repealed_warning(legacy_warn) else "[구버전 주의]"
            warn_lines.append(f"{warn_tag} {legacy_warn}")
        warn_prefix = ("\n".join(warn_lines) + "\n") if warn_lines else ""
        url_line = ""
        if "regulation_id" in r.keys() and int(r["regulation_id"]) not in shown_url_regs:
            url_line = _source_url_line(r, source_urls)
            if url_line:
                shown_url_regs.add(int(r["regulation_id"]))
        blocks.append(
            f"### {idx}. [{r['org_name']}] {r['doc_type']} ({r['effective_date']}) - {r['article_num']}{title_part}{ev_part}\n"
            f"{url_line}{warn_prefix}{wrapped}\n"
        )

    top = rows[0]
    next_call = _build_exact_hint_call(top, around=effective_query[:60], only_latest=only_latest)
    blocks.append(f"{HINT_PREFIX} {next_call} 로 1순위 조항 전문을 확인하세요.")
    return ServiceResult(text="\n".join(blocks), is_error=False)


def _pick_executable_search_keyword(
    first_art: sqlite3.Row | None,
    doc_type: str,
    fallback_kw: str | None = None,
) -> str:
    """목록 안내의 search_regulations 후속 호출이 즉시 실행·적중할 수 있는 실제 키워드를 선택합니다."""
    if first_art is not None:
        title = (first_art["article_title"] or "").strip()
        for tok in re.findall(r"[가-힣]{2,}|[A-Za-z]{3,}", title):
            return tok
        content = (first_art["content"] or "").strip()
        for tok in re.findall(r"[가-힣]{2,}|[A-Za-z]{4,}", content):
            if not re.fullmatch(r"제\d+조", tok):
                return tok
    if fallback_kw and _has_searchable_token(fallback_kw):
        return fallback_kw
    for tok in re.findall(r"[가-힣]{2,}|[A-Za-z]{3,}", doc_type or ""):
        return tok
    return "목적"


_EN_ARTICLE_NUM_RE = re.compile(r"(Article|Rule|Section|Law)\s+(\d+(?:\.\d+)*)", re.IGNORECASE)
MAX_CHILD_HINTS = 20


def _is_heading_only_stub(row: sqlite3.Row) -> bool:
    """단일 줄의 짧은 표제(제목) 행인지 판별합니다."""
    content = (row["content"] or "").strip()
    if not content or "\n" in content or len(content) > 35:
        return False
    if "삭제" in content:
        return False
    if "has_table" in row.keys() and row["has_table"]:
        return False
    return True


def _collect_child_subarticles(
    conn: sqlite3.Connection,
    target_rows: list[sqlite3.Row],
    limit: int = MAX_CHILD_HINTS,
) -> dict[int, list[sqlite3.Row]]:
    """영문 번호 조항(예: Rule 1.3, Article 22)의 하위 조항(Rule 1.3.1, Rule 22.1)을 조회합니다.

    'Article 22' 아래 조항이 'Rule 22.1'로 저장된 문서도 있어 번호로만 비교합니다. 부(Part)마다 번호가 다시
    시작하는 규칙집에서 다른 부의 조항이 섞이지 않도록 바로 뒤에 이어진 구간을 보고, 단 편집으로 순서가 섞여
    이어진 조항이 없을 때만 제목 행에 한해 문서 전체에서 찾습니다.
    """
    out: dict[int, list[sqlite3.Row]] = {}
    for row in target_rows:
        m = _EN_ARTICLE_NUM_RE.fullmatch((row["article_num"] or "").strip())
        if m is None or "regulation_id" not in row.keys():
            continue
        prefix = f"{m.group(2)}."
        after = "SELECT * FROM articles WHERE regulation_id = ? AND id > ?"
        params: list[Any] = [int(row["regulation_id"]), int(row["id"])]
        children: list[sqlite3.Row] = []
        for r in conn.execute(f"{after} ORDER BY id LIMIT ?", [*params, limit * 10]):
            child = _EN_ARTICLE_NUM_RE.fullmatch((r["article_num"] or "").strip())
            if child is None or not child.group(2).startswith(prefix):
                break
            if not any(child.group(2).startswith(f"{c['article_num'].split()[-1]}.") for c in children):
                children.append(r)
        if not children and _is_heading_only_stub(row):
            children = conn.execute(f"{after} AND article_num LIKE ? ORDER BY id LIMIT ?", [*params, f"% {prefix}%", limit]).fetchall()
        if children:
            out[int(row["id"])] = children[:limit]
    return out


def _match_doc_type_tier(norm_query: str, norm_doc: str) -> int | None:
    """규정명 일치 우선순위(0: 완전일치, 1: 접미일치, 2: 안전 부분일치)를 반환합니다."""
    if not norm_query or not norm_doc:
        return None
    q_low = norm_query.lower()
    d_low = norm_doc.lower()
    if d_low == q_low:
        return 0
    if q_low == "정관":
        if not _FALSE_JEONGGWAN_RE.search(norm_doc):
            return None
        return 1 if norm_doc.endswith("정관") else 2
    if d_low.endswith(q_low):
        return 1
    if q_low in d_low:
        return 2
    return None


def _slice_full_article(
    text: str,
    around: str | None = None,
    start_offset: int | None = None,
) -> tuple[str, int, int, int]:
    """full=True 요청 시 원문을 MAX_FULL_ARTICLE_CHARS 단위로 무손실 분할합니다.

    반환값: (slice_text, start, end, total_len)
    """
    total = len(text)
    if start_offset is not None:
        start = max(0, min(start_offset, total))
        end = min(total, start + MAX_FULL_ARTICLE_CHARS)
        return text[start:end], start, end, total
    if total <= MAX_FULL_ARTICLE_CHARS:
        return text, 0, total, total
    pos = _find_around_pos(text, around)
    if pos >= MAX_FULL_ARTICLE_CHARS - 500:
        start = max(0, pos - 3000)
        end = min(total, start + MAX_FULL_ARTICLE_CHARS)
        if end - start < MAX_FULL_ARTICLE_CHARS:
            start = max(0, end - MAX_FULL_ARTICLE_CHARS)
        return text[start:end], start, end, total
    return text[:MAX_FULL_ARTICLE_CHARS], 0, MAX_FULL_ARTICLE_CHARS, total


def _format_exact_article_rows(
    rows: list[sqlite3.Row],
    full: bool,
    around: str | None,
    only_latest: bool,
    multi_header: str | None = None,
    ref_date: str | None = None,
    future_notes: dict[tuple[str, str, str], str] | None = None,
    superseded_notes: dict[int, str] | None = None,
    char_offset: int | None = None,
    db_ver: str | None = None,
    child_hints: dict[int, list[sqlite3.Row]] | None = None,
    source_urls: dict[int, str] | None = None,
) -> ServiceResult:
    """확정된 1~3건의 조항 행을 출력 문자열로 조립합니다."""
    eff_ref = ref_date or _today_kst_yyyymmdd()
    fnotes = future_notes or {}
    snotes = superseded_notes or {}
    chints = child_hints or {}
    parts: list[str] = []
    if multi_header:
        parts.append(multi_header)
    any_truncated = False
    truncated_rows: list[sqlite3.Row] = []
    next_page_hint: str | None = None
    first_child_row: sqlite3.Row | None = None
    for r in rows:
        title_part = _article_title_part(r)
        ev_id = _row_evidence_id(r)
        ev_part = f" [evidence_id: {ev_id}]" if ev_id else ""
        range_note = ""
        if full:
            body_text, start, end, total = _slice_full_article(
                r["content"], around=around, start_offset=char_offset
            )
            truncated = False
            if start > 0 or end < total:
                rem = total - end
                range_note = f"\n(구간 {start + 1:,}~{end:,}자 / 전체 {total:,}자, 남은 {rem:,}자)"
                if rem > 0 and db_ver:
                    cur_payload: dict[str, Any] = {"k": "art", "v": db_ver, "o": end}
                    if ev_id:
                        cur_payload["e"] = ev_id
                    else:
                        cur_payload["r"] = int(r["id"])
                    next_cur = _encode_cursor(cur_payload)
                    if ev_id:
                        next_call_str = f"get_exact_article(evidence_id={_q(ev_id)}, full=True, cursor={_q(next_cur)})"
                    else:
                        next_call_str = (
                            f"get_exact_article(org_name={_q(r['org_name'])}, "
                            f"doc_type={_q(r['doc_type'])}, article_num={_q(r['article_num'])}, "
                            f"full=True, cursor={_q(next_cur)})"
                        )
                    next_page_hint = f"{next_call_str} 로 다음 구간을 이어 읽으세요."
        else:
            body_text, truncated = _truncate_article_smart(r["content"], around=around)
        if truncated:
            any_truncated = True
            truncated_rows.append(r)
        wrapped = wrap_external_data(body_text)
        legacy_warn = r["legacy_warning"] if "legacy_warning" in r.keys() else ""
        warn_lines: list[str] = []
        k = (r["org_name"], r["doc_type"], r["effective_date"])
        if k in fnotes:
            warn_lines.append(f"[시행 예정] {fnotes[k]}")
        elif _is_future_effective_date(r["effective_date"], eff_ref):
            warn_lines.append(f"[시행 예정] {_future_warning_text(r['effective_date'], False)}")
        elif "regulation_id" in r.keys() and int(r["regulation_id"]) in snotes:
            warn_lines.append(f"[구버전] {snotes[int(r['regulation_id'])]}")
        if legacy_warn:
            warn_tag = "[폐지]" if _is_repealed_warning(legacy_warn) else "[구버전 주의]"
            warn_lines.append(f"{warn_tag} {legacy_warn}")
        warn_prefix = ("\n".join(warn_lines) + "\n") if warn_lines else ""
        child_note = ""
        row_children = chints.get(int(r["id"])) if "id" in r.keys() else None
        if row_children:
            if first_child_row is None:
                first_child_row = row_children[0]
            stub_note = "이 항목은 상위 제목(표제) 행입니다. " if _is_heading_only_stub(r) else ""
            child_lines = [f"※ {stub_note}하위 세부 조항:"]
            for ch in row_children:
                ch_title = _article_title_part(ch)
                ch_ev = _row_evidence_id(ch)
                ch_ev_part = f" [evidence_id: {ch_ev}]" if ch_ev else ""
                child_lines.append(f"- {ch['article_num']}{ch_title}{ch_ev_part}")
            child_note = "\n" + "\n".join(child_lines)
        parts.append(
            f"## [{r['org_name']}] {r['doc_type']} ({r['effective_date']}) - {r['article_num']}{title_part}{ev_part}\n"
            f"{_source_url_line(r, source_urls)}{warn_prefix}{wrapped}{range_note}{child_note}"
        )

    target_row = truncated_rows[0] if truncated_rows else rows[0]
    if next_page_hint:
        parts.append(f"{HINT_PREFIX} {next_page_hint}")
    elif any_truncated:
        if len(truncated_rows) > 1:
            extra_items: list[str] = []
            for tr in truncated_rows[1:]:
                tr_ev = _row_evidence_id(tr)
                tr_title = _article_title_part(tr)
                if tr_ev:
                    extra_items.append(
                        f"{tr['article_num']}{tr_title}: get_exact_article(evidence_id={_q(tr_ev)}, full=True)"
                    )
                else:
                    extra_items.append(f"{tr['article_num']}{tr_title}")
            parts.append(
                f"※ 본문이 생략된 항목이 총 {len(truncated_rows)}건입니다. 추가 생략 항목 전문 조회: "
                + " / ".join(extra_items)
            )
        next_call = _build_exact_hint_call(
            target_row,
            around=around,
            full=True,
            only_latest=only_latest,
        )
        parts.append(f"{HINT_PREFIX} {next_call} 로 생략된 전문 전체를 확인하세요.")
    elif first_child_row is not None:
        child_call = _build_exact_hint_call(first_child_row, only_latest=only_latest)
        parts.append(f"{HINT_PREFIX} {child_call} 로 첫 번째 하위 세부 조항 원문을 확인하세요.")
    return ServiceResult(text="\n\n".join(parts), is_error=False)


def _format_ambiguous_candidates(
    rows: list[sqlite3.Row],
    org_label: str,
    doc_label: str,
    article_num: str,
    offset: int = 0,
    db_ver: str | None = None,
    only_latest: bool = True,
    org_query: str = "",
    doc_query: str = "",
    ref_date: str | None = None,
    latest_overrides: tuple[frozenset[int], frozenset[int]] | None = None,
) -> ServiceResult:
    """여러 조항/판본이 일치할 때 [AMBIGUOUS]와 후보 목록(최대 20건, 판본 표지·cursor 이어 읽기 지원)을 반환합니다."""
    eff_ref = ref_date or _today_kst_yyyymmdd()
    total = len(rows)
    if offset >= total:
        return _error_result(
            "INVALID_INPUT",
            f"요청한 cursor 위치({offset})가 전체 후보({total}건) 범위를 벗어났습니다.",
            f"get_exact_article(org_name={_q(org_query or org_label)}, doc_type={_q(doc_query or doc_label)}, article_num={_q(article_num)}) 로 처음부터 다시 조회하세요.",
        )
    shown = rows[offset : offset + MAX_AMBIGUOUS_CANDIDATES]
    end_idx = offset + len(shown)
    if total > MAX_AMBIGUOUS_CANDIDATES:
        range_desc = f" ({offset + 1}~{end_idx}번째 표시)."
    else:
        range_desc = "."
    lines = [
        f"[AMBIGUOUS] '{org_label} {doc_label}'에서 '{article_num}'에 해당하는 후보가 총 {total}건입니다{range_desc}",
        "원하는 항목의 evidence_id를 지정해 다시 조회하세요.",
        "",
    ]
    preferred_row: sqlite3.Row | None = None
    for idx, r in enumerate(shown, start=offset + 1):
        ev_id = _row_evidence_id(r)
        title_part = _article_title_part(r)
        preview_raw = re.sub(r"\s+", " ", (r["content"] or "").strip())
        preview_clean = preview_raw.replace(HINT_PREFIX, "[다음]")[:80]
        if len(preview_raw) > 80:
            preview_clean += "..."
        ev_str = f"evidence_id={ev_id}" if ev_id else f"id={r['id']}"
        legacy_warn = r["legacy_warning"] if "legacy_warning" in r.keys() else ""
        is_future = _is_future_effective_date(r["effective_date"], eff_ref)
        reg_id = int(r["regulation_id"]) if "regulation_id" in r.keys() else -1
        eff_latest = _is_reg_latest(r["is_latest"], reg_id, latest_overrides)
        if is_future:
            edition_tag = "[시행 예정]"
        elif legacy_warn:
            edition_tag = "[폐지]" if _is_repealed_warning(legacy_warn) else "[구버전 주의]"
        elif eff_latest:
            edition_tag = "[최신]"
            if preferred_row is None:
                preferred_row = r
        else:
            edition_tag = "[구버전]"
        lines.append(
            f"{idx}. {edition_tag} [{r['org_name']}] {r['doc_type']} ({r['effective_date']}) "
            f"- {r['article_num']}{title_part} | {ev_str} | {preview_clean}"
        )

    remaining = total - end_idx
    if remaining > 0 and db_ver:
        q_org = org_query or org_label
        q_doc = doc_query or doc_label
        cur_payload: dict[str, Any] = {
            "k": "amb",
            "v": db_ver,
            "o": end_idx,
            "org": q_org,
            "doc": q_doc,
            "num": article_num,
        }
        if not only_latest:
            cur_payload["lat"] = False
        next_cur = _encode_cursor(cur_payload)
        next_parts = [
            f"org_name={_q(q_org)}",
            f"doc_type={_q(q_doc)}",
            f"article_num={_q(article_num)}",
        ]
        if not only_latest:
            next_parts.append("only_latest=False")
        next_parts.append(f"cursor={_q(next_cur)}")
        lines.append(f"\n(남은 {remaining}건 — 다음 페이지: get_exact_article({', '.join(next_parts)}))")

    first = preferred_row if preferred_row is not None else shown[0]
    first_call = _build_exact_hint_call(first, only_latest=False)
    lines.append("")
    lines.append(f"{HINT_PREFIX} {first_call} 처럼 원하는 후보의 evidence_id로 조회하세요.")
    return ServiceResult(text="\n".join(lines), is_error=True, error_code="AMBIGUOUS")


def _nearest_numbered_article(conn: sqlite3.Connection, reg_ids: list[int], article_num: str) -> tuple[str, str | None] | None:
    """영문 번호 규정에서 'Article 2.1'처럼 다른 이름으로 저장된 조항이나, 번호를 품은 상위 조항을 찾습니다.

    반환값: (저장된 조항번호, 상위 조항 안에서 그 번호로 시작하는 줄 또는 None)
    """
    m = re.fullmatch(r"(?:제|article|rule|section|law)?(\d+(?:\.\d+)*)(?:조|항)?", re.sub(r"\s+", "", article_num), re.IGNORECASE)
    if m is None:
        return None
    wanted = m.group(1)
    ph = ",".join("?" for _ in reg_ids)
    parts = wanted.split(".")
    for n in range(len(parts), 0, -1):
        num = ".".join(parts[:n])
        rows = conn.execute(
            f"SELECT article_num, content FROM articles WHERE regulation_id IN ({ph}) AND article_num IN (?, ?, ?, ?) ORDER BY id",
            [*reg_ids, *(f"{kw} {num}" for kw in ("Article", "Rule", "Section", "Law"))],
        ).fetchall()
        for row in rows:
            if num == wanted:
                return row["article_num"], None
            line = re.search(rf"(?m)^\s*({re.escape(wanted)}(?![\d.]*\d).{{0,40}})", row["content"] or "")
            if line:
                return row["article_num"], line.group(1).strip()
    return None


def svc_get_exact_article(
    org_name: str | None = None,
    doc_type: str | None = None,
    article_num: str | None = None,
    only_latest: bool = True,
    full: bool = False,
    evidence_id: str | None = None,
    around: str | None = None,
    cursor: str | None = None,
    db_path: Path | None = None,
    as_of: str | None = None,
) -> ServiceResult:
    """특정 단체의 규정에서 지정된 조항 또는 별표 원문을 정확히 조회합니다.

    evidence_id가 주어지면 해당 판본·위치를 우선 조회하며, 함께 전달한 org_name/doc_type/article_num과
    불일치하면 오류를 반환합니다.

    입력 상한: org_name 100자, doc_type 200자, article_num 50자,
    evidence_id 64자, around 200자, cursor 2048자.
    """
    for length_err in (
        _validate_length(org_name, "org_name", MAX_ORG_NAME_CHARS, "list_available_regulations() 로 등록된 단체명을 확인하세요."),
        _validate_length(doc_type, "doc_type", MAX_DOC_TYPE_CHARS, 'search_regulations(query="핵심키워드") 로 정확한 규정명을 확인하세요.'),
        _validate_length(article_num, "article_num", MAX_ARTICLE_NUM_CHARS, 'get_exact_article(article_num="제1조") 처럼 조항번호만 입력하세요.'),
        _validate_length(evidence_id, "evidence_id", MAX_EVIDENCE_ID_CHARS, 'search_regulations(query="핵심키워드") 로 evidence_id를 다시 확인하세요.'),
        _validate_length(around, "around", MAX_AROUND_CHARS, "around에는 핵심 단어만 입력해 다시 호출하세요."),
        _validate_length(cursor, "cursor", MAX_CURSOR_CHARS, 'search_regulations(query="핵심키워드") 로 처음부터 다시 조회하세요.'),
    ):
        if length_err is not None:
            return length_err
    ref_date = _today_kst_yyyymmdd(as_of)
    db_ver = _db_fingerprint(db_path)
    ev_clean = evidence_id.strip() if evidence_id and evidence_id.strip() else ""
    org_clean = org_name.strip() if org_name and org_name.strip() else ""
    doc_clean = doc_type.strip() if doc_type and doc_type.strip() else ""
    num_clean = article_num.strip() if article_num and article_num.strip() else ""
    char_offset: int | None = None
    cursor_row_id: int | None = None
    amb_offset = 0
    if cursor and cursor.strip():
        cur_data, cur_err = _decode_cursor(
            cursor,
            expected_kind=("art", "amb"),
            db_ver=db_ver,
            retry_hint='search_regulations(query="핵심키워드") 로 처음부터 다시 조회하세요.',
        )
        if cur_err is not None:
            return cur_err
        assert cur_data is not None
        if cur_data.get("k") == "amb":
            if ev_clean:
                return _error_result(
                    "INVALID_INPUT",
                    "후보 목록 cursor에는 evidence_id를 함께 지정할 수 없습니다.",
                    f"get_exact_article(evidence_id={_q(ev_clean)}) 로 cursor 없이 조회하세요.",
                )
            amb_offset = int(cur_data["o"])
            cur_org = str(cur_data.get("org") or "")
            cur_doc = str(cur_data.get("doc") or "")
            cur_num = str(cur_data.get("num") or "")
            cur_lat = bool(cur_data.get("lat", True))
            amb_mismatches: list[str] = []
            if org_clean and (_resolve_org_alias(org_clean) or org_clean) != (_resolve_org_alias(cur_org) or cur_org):
                amb_mismatches.append(f"org_name(요청={org_clean}, 커서={cur_org})")
            if doc_clean and (
                _normalize_doc_raw(doc_clean) != _normalize_doc_raw(cur_doc)
                and _resolve_doc_alias(doc_clean) != _resolve_doc_alias(cur_doc)
            ):
                amb_mismatches.append(f"doc_type(요청={doc_clean}, 커서={cur_doc})")
            if num_clean and num_clean.lower() != cur_num.lower():
                amb_mismatches.append(f"article_num(요청={num_clean}, 커서={cur_num})")
            if only_latest is False and cur_lat is True:
                amb_mismatches.append("only_latest(요청=False, 커서=True)")
            if amb_mismatches:
                return _error_result(
                    "INVALID_INPUT",
                    f"cursor가 현재 조회 조건과 일치하지 않습니다: {', '.join(amb_mismatches)}.",
                    f"get_exact_article(org_name={_q(org_clean or cur_org)}, doc_type={_q(doc_clean or cur_doc)}, article_num={_q(num_clean or cur_num)}) 로 처음부터 다시 조회하세요.",
                )
            if not org_clean and cur_org:
                org_clean = cur_org
            if not doc_clean and cur_doc:
                doc_clean = cur_doc
            if not num_clean and cur_num:
                num_clean = cur_num
            if "lat" in cur_data and only_latest is True:
                only_latest = cur_lat
        else:
            char_offset = int(cur_data["o"])
            full = True
            cur_ev = str(cur_data.get("e") or "")
            cur_rid = cur_data.get("r")
            if cur_ev:
                if ev_clean and ev_clean != cur_ev:
                    return _error_result(
                        "INVALID_INPUT",
                        f"cursor의 대상 evidence_id('{cur_ev}')와 요청한 evidence_id('{ev_clean}')가 일치하지 않습니다.",
                        f"get_exact_article(evidence_id={_q(ev_clean)}, full=True) 로 cursor 없이 처음부터 조회하세요.",
                    )
                ev_clean = cur_ev
            elif cur_rid is not None:
                if ev_clean:
                    return _error_result(
                        "INVALID_INPUT",
                        f"구버전 행 cursor에 다른 evidence_id('{ev_clean}')를 함께 지정할 수 없습니다.",
                        f"get_exact_article(evidence_id={_q(ev_clean)}, full=True) 로 cursor 없이 조회하세요.",
                    )
                cursor_row_id = int(cur_rid)

    if not ev_clean and cursor_row_id is None and (not org_clean or not doc_clean or not num_clean):
        return _error_result(
            "INVALID_INPUT",
            "evidence_id를 지정하거나 org_name, doc_type, article_num 세 인자를 모두 입력해야 합니다.",
            'search_regulations(query="찾을내용") 로 먼저 단체명·규정명·조항번호 또는 evidence_id를 확인하세요.',
        )

    def _validate_row_args(conn: sqlite3.Connection, row: sqlite3.Row) -> list[str]:
        mismatches: list[str] = []
        if org_clean:
            org_status_chk, org_resolved_chk = _resolve_exact_org(conn, org_clean)
            if org_status_chk != "exact" or str(org_resolved_chk) != row["org_name"]:
                mismatches.append(f"org_name(요청={org_clean}, 실제={row['org_name']})")
        if doc_clean:
            raw_doc_chk = _normalize_doc_raw(doc_clean)
            alias_doc_cands = _resolve_doc_alias_candidates(doc_clean)
            norm_actual_doc = re.sub(r"\s+", "", row["doc_type"])
            matched_doc = _match_doc_type_tier(raw_doc_chk, norm_actual_doc) is not None or any(
                _match_doc_type_tier(ac, norm_actual_doc) is not None for ac in alias_doc_cands
            )
            if not matched_doc:
                mismatches.append(f"doc_type(요청={doc_clean}, 실제={row['doc_type']})")
        if num_clean:
            norm_cands_lower = {c.lower() for c in _normalize_article_num(num_clean)}
            if row["article_num"].lower() not in norm_cands_lower:
                mismatches.append(f"article_num(요청={num_clean}, 실제={row['article_num']})")
        return mismatches

    def _collect_superseded(
        conn: sqlite3.Connection,
        target_rows: list[sqlite3.Row],
        overrides: tuple[frozenset[int], frozenset[int]] | None,
    ) -> dict[int, str]:
        notes: dict[int, str] = {}
        for tr in target_rows:
            if _is_future_effective_date(tr["effective_date"], ref_date):
                continue
            if "regulation_id" not in tr.keys():
                continue
            reg_id = int(tr["regulation_id"])
            if not _is_reg_latest(tr["is_latest"], reg_id, overrides):
                if reg_id not in notes:
                    lat_date = _latest_edition_date(conn, tr["org_name"], tr["doc_type"], overrides)
                    notes[reg_id] = _superseded_warning_text(tr["effective_date"], lat_date)
        return notes

    with closing(_connect(db_path)) as conn:
        has_ev_col = _has_evidence_id_column(conn)
        latest_overrides = _get_dynamic_latest_overrides(conn, db_ver, ref_date)

        # 경로 A: evidence_id 직접 조회
        if ev_clean:
            if not has_ev_col:
                if not (org_clean and doc_clean and num_clean):
                    return _error_result(
                        "STALE_REFERENCE",
                        f"현재 DB에는 evidence_id('{ev_clean}') 색인이 없습니다. 다시 검색해 주세요.",
                        'search_regulations(query="핵심키워드") 로 최신 근거를 다시 찾으세요.',
                    )
            else:
                row = conn.execute(
                    "SELECT * FROM articles WHERE evidence_id = ? LIMIT 1",
                    [ev_clean],
                ).fetchone()
                if row is None:
                    q_hint = num_clean or doc_clean or "핵심키워드"
                    if org_clean:
                        retry = f"search_regulations(query={_q(q_hint)}, org_name={_q(org_clean)})"
                    else:
                        retry = f"search_regulations(query={_q(q_hint)})"
                    return _error_result(
                        "STALE_REFERENCE",
                        f"evidence_id '{ev_clean}'에 해당하는 조항을 현재 DB에서 찾을 수 없습니다(자료 갱신으로 변경·삭제되었을 수 있습니다).",
                        f"{retry} 로 다시 검색해 최신 evidence_id를 확인하세요.",
                    )

                # 함께 전달된 org_name / doc_type / article_num 일치 여부 검증
                mismatches = _validate_row_args(conn, row)
                if mismatches:
                    ev_call = _build_exact_hint_call(row, around=around, full=full, only_latest=False)
                    return _error_result(
                        "INVALID_INPUT",
                        f"evidence_id '{ev_clean}'의 실제 조항 정보와 함께 입력한 인자가 일치하지 않습니다: {', '.join(mismatches)}.",
                        f"{ev_call} 로 evidence_id만 지정해 조회하세요.",
                    )
                if char_offset is not None and char_offset >= len(row["content"] or ""):
                    ev_call = _build_exact_hint_call(row, around=around, full=True, only_latest=False)
                    return _error_result(
                        "INVALID_INPUT",
                        f"요청한 cursor 위치({char_offset})가 본문 길이({len(row['content'] or '')}자) 범위를 벗어났습니다.",
                        f"{ev_call} 로 처음부터 다시 조회하세요.",
                    )

                fnotes: dict[tuple[str, str, str], str] = {}
                if _is_future_effective_date(row["effective_date"], ref_date):
                    has_cur = _has_current_edition(conn, row["org_name"], row["doc_type"], ref_date)
                    fnotes[(row["org_name"], row["doc_type"], row["effective_date"])] = _future_warning_text(
                        row["effective_date"], has_cur
                    )
                snotes = _collect_superseded(conn, [row], latest_overrides)
                chints = _collect_child_subarticles(conn, [row])
                eff_latest = _is_reg_latest(
                    row["is_latest"],
                    int(row["regulation_id"]) if "regulation_id" in row.keys() else -1,
                    latest_overrides,
                )
                return _format_exact_article_rows(
                    [row],
                    full=full,
                    around=around,
                    only_latest=eff_latest,
                    ref_date=ref_date,
                    future_notes=fnotes,
                    superseded_notes=snotes,
                    char_offset=char_offset,
                    db_ver=db_ver,
                    child_hints=chints,
                    source_urls=_collect_source_urls(conn, [row]),
                )

        # 경로 A2: 구버전 DB(evidence_id 열 없음) cursor_row_id 직접 조회
        if cursor_row_id is not None:
            row = conn.execute(
                "SELECT * FROM articles WHERE id = ? LIMIT 1",
                [cursor_row_id],
            ).fetchone()
            if row is None:
                return _error_result(
                    "STALE_REFERENCE",
                    "cursor가 가리키는 조항을 현재 DB에서 찾을 수 없습니다(자료 갱신으로 변경·삭제되었을 수 있습니다).",
                    'search_regulations(query="핵심키워드") 로 다시 검색해 조회하세요.',
                )
            mismatches = _validate_row_args(conn, row)
            if mismatches:
                ev_call = _build_exact_hint_call(row, around=around, full=True, only_latest=False)
                return _error_result(
                    "INVALID_INPUT",
                    f"cursor의 대상 조항과 함께 입력한 인자가 일치하지 않습니다: {', '.join(mismatches)}.",
                    f"{ev_call} 로 처음부터 다시 조회하세요.",
                )
            if char_offset is not None and char_offset >= len(row["content"] or ""):
                ev_call = _build_exact_hint_call(row, around=around, full=True, only_latest=False)
                return _error_result(
                    "INVALID_INPUT",
                    f"요청한 cursor 위치({char_offset})가 본문 길이({len(row['content'] or '')}자) 범위를 벗어났습니다.",
                    f"{ev_call} 로 처음부터 다시 조회하세요.",
                )
            fnotes_leg: dict[tuple[str, str, str], str] = {}
            if _is_future_effective_date(row["effective_date"], ref_date):
                has_cur = _has_current_edition(conn, row["org_name"], row["doc_type"], ref_date)
                fnotes_leg[(row["org_name"], row["doc_type"], row["effective_date"])] = _future_warning_text(
                    row["effective_date"], has_cur
                )
            snotes_leg = _collect_superseded(conn, [row], latest_overrides)
            chints_leg = _collect_child_subarticles(conn, [row])
            eff_latest_leg = _is_reg_latest(
                row["is_latest"],
                int(row["regulation_id"]) if "regulation_id" in row.keys() else -1,
                latest_overrides,
            )
            return _format_exact_article_rows(
                [row],
                full=True,
                around=around,
                only_latest=eff_latest_leg,
                ref_date=ref_date,
                future_notes=fnotes_leg,
                superseded_notes=snotes_leg,
                char_offset=char_offset,
                db_ver=db_ver,
                child_hints=chints_leg,
                source_urls=_collect_source_urls(conn, [row]),
            )

        # 경로 B: 단체·규정·조항번호 조회
        raw_doc = _normalize_doc_raw(doc_clean)
        alias_doc_cands = _resolve_doc_alias_candidates(doc_clean)
        num_candidates = _normalize_article_num(num_clean)
        num_candidates_lower = list(dict.fromkeys(c.lower() for c in num_candidates))

        # 1) 단체 먼저 확정 (약칭 -> 완전 일치 -> 단일 부분 일치, 2곳 이상이면 AMBIGUOUS_ORG)
        org_status, org_resolved = _resolve_exact_org(conn, org_clean)
        if org_status == "ambiguous":
            cands = list(org_resolved)
            return _error_result(
                "AMBIGUOUS_ORG",
                f"단체명 '{org_clean}'이(가) 모호합니다({len(cands)}곳 일치: {', '.join(cands)}).",
                f"get_exact_article(org_name={_q(cands[0])}, doc_type={_q(doc_clean)}, article_num={_q(num_clean)}) 처럼 정식 명칭으로 다시 호출하세요.",
            )
        if org_status == "not_found":
            unavail = _unavailable_org_error(org_clean)
            if unavail:
                return unavail
            suggestions = list(org_resolved)
            alias_target = _lookup_org_alias_target(org_clean)
            msg = (
                f"요청한 '{org_clean}'({alias_target})의 규정은 현재 DB에 수록되어 있지 않습니다."
                if alias_target
                else f"단체 '{org_clean}'을(를) 찾을 수 없습니다."
            )
            hint = (
                f"list_available_regulations(org_name={_q(suggestions[0])}) (관련 수록 단체: {', '.join(suggestions)})"
                if suggestions
                else "list_available_regulations() 로 등록된 단체명을 확인하세요."
            )
            return _error_result("NOT_FOUND", msg, hint)

        matched_orgs = [str(org_resolved)]
        org_ph = "?"
        if only_latest:
            lat_cond, lat_params = _latest_filter_sql("is_latest", "id", latest_overrides)
            latest_sql = f"AND {lat_cond}"
        else:
            latest_sql, lat_params = "", []

        # 2) 해당 단체 내에서 규정명 먼저 확정 (원본 규정명 우선 -> 0건일 때만 DOC_ALIASES 폴백)
        cand_regs = conn.execute(
            f"""
            SELECT id, org_name, doc_type, effective_date
            FROM regulations
            WHERE org_name IN ({org_ph}) {latest_sql}
            ORDER BY effective_date DESC, id DESC
            """,
            [*matched_orgs, *lat_params],
        ).fetchall()

        scored_regs: list[tuple[int, sqlite3.Row]] = []
        for reg in cand_regs:
            norm_doc = re.sub(r"\s+", "", reg["doc_type"])
            tier = _match_doc_type_tier(raw_doc, norm_doc)
            if tier is not None:
                scored_regs.append((tier, reg))
        if not scored_regs and alias_doc_cands:
            for alias_doc in alias_doc_cands:
                for reg in cand_regs:
                    norm_doc = re.sub(r"\s+", "", reg["doc_type"])
                    tier = _match_doc_type_tier(alias_doc, norm_doc)
                    if tier is not None:
                        scored_regs.append((tier, reg))
                if scored_regs:
                    break

        if not scored_regs:
            exact_org = matched_orgs[0]
            sample_docs = [
                r["doc_type"]
                for r in conn.execute(
                    "SELECT doc_type FROM regulations WHERE org_name = ? AND is_latest = 1 ORDER BY doc_type ASC LIMIT 5",
                    [exact_org],
                ).fetchall()
            ]
            return _error_result(
                "NOT_FOUND",
                f"'{exact_org}'에서 규정 '{doc_clean}'을(를) 찾을 수 없습니다. (보유 예시: {', '.join(sample_docs)})",
                f"list_available_regulations(org_name={_q(exact_org)}) 로 정확한 규정명을 확인하세요.",
            )

        best_tier = min(t for t, _ in scored_regs)
        best_regs = [reg for t, reg in scored_regs if t == best_tier]
        distinct_best_docs = list(dict.fromkeys(reg["doc_type"] for reg in best_regs))
        if best_tier > 0 and len(distinct_best_docs) > 1:
            exact_org = matched_orgs[0]
            sample_docs = distinct_best_docs[:5]
            extra_cnt = len(distinct_best_docs) - len(sample_docs)
            extra_note = f" 외 {extra_cnt}건" if extra_cnt > 0 else ""
            return _error_result(
                "AMBIGUOUS",
                f"'{exact_org}'에서 규정명 '{doc_clean}'에 해당하는 규정이 {len(distinct_best_docs)}건 일치해 모호합니다: {', '.join(sample_docs)}{extra_note}.",
                f"get_exact_article(org_name={_q(exact_org)}, doc_type={_q(sample_docs[0])}, article_num={_q(num_clean)}) 처럼 정확한 규정명을 지정하세요.",
            )
        reg_ids = [reg["id"] for reg in best_regs]

        # 3) 확정된 규정 내에서 전체 일치 조항 조회 (LIMIT 3 제거, 영문 대소문자 무관)
        reg_ph = ",".join("?" for _ in reg_ids)
        num_ph = ",".join("?" for _ in num_candidates_lower)
        rows = conn.execute(
            f"""
            SELECT *
            FROM articles
            WHERE regulation_id IN ({reg_ph})
              AND LOWER(article_num) IN ({num_ph})
            ORDER BY effective_date DESC, id ASC
            """,
            [*reg_ids, *num_candidates_lower],
        ).fetchall()

        if not rows:
            nearest = _nearest_numbered_article(conn, reg_ids, num_clean)
            if nearest is not None:
                stored_num, inner_line = nearest
                res = svc_get_exact_article(
                    org_name=org_clean,
                    doc_type=doc_clean,
                    article_num=stored_num,
                    only_latest=only_latest,
                    full=full,
                    around=around or inner_line,
                    db_path=db_path,
                    as_of=as_of,
                )
                if inner_line is None or res.is_error:
                    return res
                return replace(res, text=f"※ '{num_clean}'은(는) {stored_num}에 포함된 세부 번호라 해당 조항을 보여 줍니다.\n{res.text}")
            primary_reg = best_regs[0]
            sample_nums = [
                r["article_num"]
                for r in conn.execute(
                    "SELECT article_num FROM articles WHERE regulation_id = ? ORDER BY id ASC LIMIT 8",
                    [primary_reg["id"]],
                ).fetchall()
            ]
            return _error_result(
                "NOT_FOUND",
                f"'{primary_reg['org_name']} {primary_reg['doc_type']}'에서 '{num_clean}'을(를) 찾을 수 없습니다. (일부 조항 예시: {', '.join(sample_nums)})",
                f"search_regulations(query={_q(num_clean)}, org_name={_q(primary_reg['org_name'])}) 로 관련 조항을 검색하세요.",
            )

        fnotes_b: dict[tuple[str, str, str], str] = {}
        for r in rows:
            if _is_future_effective_date(r["effective_date"], ref_date):
                k = (r["org_name"], r["doc_type"], r["effective_date"])
                if k not in fnotes_b:
                    has_cur = _has_current_edition(conn, r["org_name"], r["doc_type"], ref_date)
                    fnotes_b[k] = _future_warning_text(r["effective_date"], has_cur)
        snotes_b = _collect_superseded(conn, rows, latest_overrides)
        chints_b = _collect_child_subarticles(conn, rows) if len(rows) <= 3 else {}
        surls_b = _collect_source_urls(conn, rows) if len(rows) <= 3 else {}

    # 1건이면 그대로 본문 반환
    if len(rows) == 1:
        return _format_exact_article_rows(
            rows,
            full=full,
            around=around,
            only_latest=only_latest,
            ref_date=ref_date,
            future_notes=fnotes_b,
            superseded_notes=snotes_b,
            char_offset=char_offset,
            db_ver=db_ver,
            child_hints=chints_b,
            source_urls=surls_b,
        )

    # 복수 건: 서로 다른 판본이면 건수와 무관하게 후보 목록 반환
    distinct_regs = {r["regulation_id"] for r in rows}
    total_chars = sum(len(r["content"] or "") for r in rows)
    if len(distinct_regs) == 1 and len(rows) <= 3 and total_chars <= MULTI_RETURN_MAX_CHARS:
        return _format_exact_article_rows(
            rows,
            full=full,
            around=around,
            only_latest=only_latest,
            multi_header=f"같은 판본 내 '{num_clean}' 일치 항목 총 {len(rows)}건:",
            ref_date=ref_date,
            future_notes=fnotes_b,
            superseded_notes=snotes_b,
            char_offset=char_offset,
            db_ver=db_ver,
            child_hints=chints_b,
            source_urls=surls_b,
        )

    primary = rows[0]
    return _format_ambiguous_candidates(
        rows,
        primary["org_name"],
        primary["doc_type"],
        num_clean,
        offset=amb_offset,
        db_ver=db_ver,
        only_latest=only_latest,
        org_query=org_clean,
        doc_query=doc_clean,
        ref_date=ref_date,
        latest_overrides=latest_overrides,
    )


def svc_compare_provisions(
    topic: str,
    org_list: list[str],
    only_latest: bool = True,
    db_path: Path | None = None,
    as_of: str | None = None,
) -> ServiceResult:
    """여러 체육 종목단체의 특정 주제 관련 조항을 나란히 비교합니다.

    입력 상한: topic 200자·토큰 16개, 단체명 각 100자, 단체 최대 6개.
    검색 쿼리 시간 예산은 호출당 8초입니다.
    """
    try:
        return _svc_compare_provisions_impl(
            topic=topic,
            org_list=org_list,
            only_latest=only_latest,
            db_path=db_path,
            as_of=as_of,
        )
    except _QueryTimeoutError:
        return _error_result(
            "QUERY_TIMEOUT",
            f"비교 검색이 시간 예산({QUERY_TIME_BUDGET_SECONDS:.0f}초)을 초과해 중단됐습니다.",
            'compare_provisions(topic="징계", org_list=["대한체육회"]) 처럼 주제와 단체를 줄여 다시 호출하세요.',
        )


def _svc_compare_provisions_impl(
    topic: str,
    org_list: list[str],
    only_latest: bool = True,
    db_path: Path | None = None,
    as_of: str | None = None,
) -> ServiceResult:
    if not topic or not topic.strip():
        return _error_result(
            "INVALID_INPUT",
            "비교 주제(topic)가 비어 있습니다.",
            'compare_provisions(topic="징계", org_list=["대한체육회", "대한검도회"]) 처럼 주제를 입력하세요.',
        )
    topic_err = _validate_query_input(
        topic,
        "비교 주제(topic)",
        'compare_provisions(topic="징계", org_list=["대한체육회", "대한검도회"]) 처럼 핵심 단어만 남겨 다시 호출하세요.',
    )
    if topic_err is not None:
        return topic_err
    if not _has_searchable_token(topic):
        return _error_result(
            "INVALID_INPUT",
            f"비교 주제('{topic.strip()}')에 검색 가능한 문자(한글·영문·숫자)가 없습니다.",
            'compare_provisions(topic="징계", org_list=["대한체육회", "대한검도회"]) 처럼 유효한 주제를 입력하세요.',
        )
    if not org_list:
        return _error_result(
            "INVALID_INPUT",
            "비교할 단체 목록(org_list)을 1개 이상 지정해 주세요.",
            'compare_provisions(topic="징계", org_list=["대한체육회", "대한검도회"])',
        )
    if any(not isinstance(o, str) or not o.strip() for o in org_list):
        return _error_result(
            "INVALID_INPUT",
            "org_list에 비어 있거나 공백만 있는 단체명이 포함되어 있습니다.",
            'compare_provisions(topic="징계", org_list=["대한체육회", "대한검도회"]) 처럼 유효한 단체명만 입력하세요.',
        )
    if len(org_list) > MAX_COMPARE_ORGS:
        return _error_result(
            "INVALID_INPUT",
            f"한 번에 비교할 수 있는 단체 수는 최대 {MAX_COMPARE_ORGS}개입니다 (요청: {len(org_list)}개).",
            f"compare_provisions(topic={_q(topic.strip())}, org_list={org_list[:MAX_COMPARE_ORGS]!r}) 처럼 나누어 호출하세요.",
        )
    for raw_org in org_list:
        org_err = _validate_length(
            raw_org,
            "org_list 단체명",
            MAX_ORG_NAME_CHARS,
            'compare_provisions(topic="징계", org_list=["대한체육회"]) 처럼 정식 단체명으로 호출하세요.',
        )
        if org_err is not None:
            return org_err

    ref_date = _today_kst_yyyymmdd(as_of)
    db_ver = _db_fingerprint(db_path)
    effective_topic = topic.strip()
    deadline = time.monotonic() + QUERY_TIME_BUDGET_SECONDS
    sections = [f"# '{effective_topic}' 주제 단체별 규정 비교\n"]
    found_orgs = 0
    first_hit: sqlite3.Row | None = None
    first_hit_query: str = effective_topic
    ambiguous_entries: list[tuple[str, list[str]]] = []
    missing_entries: list[str] = []

    with closing(_connect(db_path)) as conn:
        latest_overrides = _get_dynamic_latest_overrides(conn, db_ver, ref_date)
        search_overrides = latest_overrides if only_latest else None
        for raw_org in org_list:
            org_input = raw_org.strip()
            status, resolved = _resolve_exact_org(conn, org_input)

            if status == "ambiguous":
                cands = list(resolved)
                ambiguous_entries.append((org_input, cands))
                sections.append(f"## {org_input}")
                sections.append(
                    f"- [AMBIGUOUS_ORG] '{org_input}'에 해당하는 단체가 {len(cands)}곳입니다. "
                    f"정식 명칭으로 다시 지정하세요: {', '.join(cands)}\n"
                )
                continue

            if status == "not_found":
                suggestions = list(resolved)
                alias_target = _lookup_org_alias_target(org_input)
                missing_entries.append(org_input)
                sections.append(f"## {org_input}")
                sugg_note = f" (관련 수록 단체: {', '.join(suggestions)})" if suggestions else ""
                if alias_target:
                    sections.append(f"- [NOT_FOUND] 요청한 '{org_input}'({alias_target})의 규정은 현재 DB에 수록되어 있지 않습니다{sugg_note}.\n")
                else:
                    sections.append(f"- [NOT_FOUND] 단체 '{org_input}'을(를) DB에서 찾을 수 없습니다{sugg_note}.\n")
                continue

            canonical_org = str(resolved)
            rows = _hybrid_search_rows(
                conn,
                query=effective_topic,
                org_name=canonical_org,
                only_latest=only_latest,
                limit=2,
                exact_org=True,
                latest_overrides=search_overrides,
                deadline=deadline,
            )
            snippet_query = effective_topic
            if not rows:
                expanded = _expand_query_alias(effective_topic)
                if expanded and expanded != effective_topic:
                    rows = _hybrid_search_rows(
                        conn,
                        query=expanded,
                        org_name=canonical_org,
                        only_latest=only_latest,
                        limit=2,
                        exact_org=True,
                        latest_overrides=search_overrides,
                        deadline=deadline,
                    )
                    if rows:
                        snippet_query = expanded
            if not rows:
                en_expanded = _expand_ko_to_en_query(effective_topic)
                if en_expanded:
                    rows = _hybrid_search_rows(
                        conn,
                        query=en_expanded,
                        org_name=canonical_org,
                        only_latest=only_latest,
                        limit=2,
                        exact_org=True,
                        latest_overrides=search_overrides,
                        deadline=deadline,
                    )
                    if rows:
                        snippet_query = en_expanded

            sections.append(f"## {canonical_org}")
            if not rows:
                missing_entries.append(canonical_org)
                sections.append(f"- [NOT_FOUND] '{effective_topic}' 관련 조항을 찾지 못했습니다.\n")
                continue

            found_orgs += 1
            if first_hit is None:
                first_hit = rows[0]
                first_hit_query = snippet_query
            cmp_urls = _collect_source_urls(conn, rows)
            cmp_url_regs: set[int] = set()
            for r in rows:
                title_part = _article_title_part(r)
                ev_id = _row_evidence_id(r)
                ev_part = f" [evidence_id: {ev_id}]" if ev_id else ""
                excerpt, _ = _extract_keyword_snippet(r["content"], snippet_query, COMPARE_EXCERPT_MAX_CHARS)
                wrapped = wrap_external_data(excerpt)
                legacy_warn = r["legacy_warning"] if "legacy_warning" in r.keys() else ""
                warn_lines: list[str] = []
                if _is_future_effective_date(r["effective_date"], ref_date):
                    has_cur = _has_current_edition(conn, r["org_name"], r["doc_type"], ref_date)
                    warn_lines.append(f"[시행 예정] {_future_warning_text(r['effective_date'], has_cur)}")
                elif "regulation_id" in r.keys():
                    reg_id = int(r["regulation_id"])
                    if not _is_reg_latest(r["is_latest"], reg_id, latest_overrides):
                        lat_date = _latest_edition_date(conn, r["org_name"], r["doc_type"], latest_overrides)
                        warn_lines.append(f"[구버전] {_superseded_warning_text(r['effective_date'], lat_date)}")
                if legacy_warn:
                    warn_tag = "[폐지]" if _is_repealed_warning(legacy_warn) else "[구버전 주의]"
                    warn_lines.append(f"{warn_tag} {legacy_warn}")
                warn_prefix = ("\n".join(warn_lines) + "\n") if warn_lines else ""
                cmp_url_line = ""
                if "regulation_id" in r.keys() and int(r["regulation_id"]) not in cmp_url_regs:
                    cmp_url_line = _source_url_line(r, cmp_urls)
                    if cmp_url_line:
                        cmp_url_regs.add(int(r["regulation_id"]))
                sections.append(
                    f"### [{r['org_name']}] {r['doc_type']} ({r['effective_date']}) - {r['article_num']}{title_part}{ev_part}\n"
                    f"{cmp_url_line}{warn_prefix}{wrapped}\n"
                )

    if found_orgs == 0:
        if ambiguous_entries and not missing_entries:
            amb_summary = "; ".join(f"{k} -> {', '.join(v)}" for k, v in ambiguous_entries)
            first_cand = ambiguous_entries[0][1][0]
            return _error_result(
                "AMBIGUOUS_ORG",
                f"단체명이 모호하여 비교할 수 없습니다: {amb_summary}.",
                f"compare_provisions(topic={_q(effective_topic)}, org_list=[{_q(first_cand)}]) 처럼 정식 명칭으로 다시 호출하세요.",
            )
        return _error_result(
            "NOT_FOUND",
            f"지정한 단체({', '.join(org_list)}) 모두에서 '{effective_topic}' 관련 조항을 찾지 못했습니다.",
            f"search_regulations(query={_q(effective_topic)}) 로 전체 단체에서 먼저 검색하세요.",
        )

    if ambiguous_entries or missing_entries:
        notes: list[str] = []
        if ambiguous_entries:
            notes.append("모호한 단체: " + ", ".join(k for k, _ in ambiguous_entries))
        if missing_entries:
            notes.append("누락/미발견 단체: " + ", ".join(missing_entries))
        sections.append(f"※ 일부 항목 제외됨 — {' / '.join(notes)}\n")

    if first_hit is not None:
        next_call = _build_exact_hint_call(
            first_hit,
            around=first_hit_query[:60],
            only_latest=only_latest,
        )
        sections.append(f"{HINT_PREFIX} {next_call} 로 대표 조항 전문을 확인하세요.")
    return ServiceResult(text="\n".join(sections), is_error=False)
