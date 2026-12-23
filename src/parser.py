"""규정 문서 파서 (kordoc HWP->HWPX 변환 + HWPX XML / PDF 표·조항 청킹).

- .hwp: kordoc CLI(`to-hwpx`)로 .hwpx 변환 후 XML 파싱
- .hwpx: ZIP 내부 Contents/section*.xml 직접 파싱 (문단/표 순서 보존, 병합 셀 처리)
- .pdf: pdfplumber 기반 텍스트+표 bbox 분리 및 y좌표 읽기 순서 결합
- 청킹: 제O조, 제O조의O, [별표 O], 부칙 단위로 구조화하여 parsed_json/에 저장
"""

from __future__ import annotations

import concurrent.futures
import concurrent.futures.process
import hashlib
import json
import logging
import multiprocessing
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
import zipfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

import pdfplumber
from bs4 import (  # type: ignore[attr-defined]
    BeautifulSoup,
    CData,
    Comment,
    Declaration,
    Doctype,
    NavigableString,
    ProcessingInstruction,
    Tag,
)

logger = logging.getLogger(__name__)

PARSER_VERSION = "2026-12-23.2"

BASE_DIR = Path(__file__).resolve().parent.parent
RAW_DOCS_DIR = BASE_DIR / "raw_docs"
PARSED_JSON_DIR = BASE_DIR / "parsed_json"
CONVERTED_HWPX_DIR = BASE_DIR / "db" / "converted_hwpx"
OCR_CACHE_DIR = BASE_DIR / "db" / "ocr_cache"
OCR_INDEX_NAME = "index.json"

_IGNORED_BS4_NODES = (Comment, Doctype, ProcessingInstruction, Declaration, CData)


@dataclass
class ParsedChunk:
    chunk_type: str  # "preamble" | "article" | "annex" | "addendum"
    article_num: str
    article_title: str
    chapter: str
    content: str
    has_table: bool


def _find_node_and_kordoc_cli() -> tuple[str, str]:
    """Node 실행 파일과 kordoc CLI(dist/cli.js) 경로를 탐색합니다."""
    home = Path.home()
    node_candidates = [
        os.environ.get("KORDOC_NODE"),
        shutil.which("node"),
        str(home / ".local" / "node" / "bin" / "node"),
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
    ]
    node = next((c for c in node_candidates if c and Path(c).exists()), None)
    cli_candidates = [
        os.environ.get("KORDOC_CLI"),
        shutil.which("kordoc"),
        str(home / ".local" / "kordoc-engine" / "node_modules" / "kordoc" / "dist" / "cli.js"),
        str(BASE_DIR / "node_modules" / "kordoc" / "dist" / "cli.js"),
    ]
    cli = next((c for c in cli_candidates if c and Path(c).exists()), None)
    if not node:
        raise RuntimeError("Node 실행 파일을 찾을 수 없습니다. KORDOC_NODE 환경변수를 설정하세요.")
    if not cli:
        raise RuntimeError("kordoc CLI를 찾을 수 없습니다. `npm i kordoc` 후 KORDOC_CLI를 설정하세요.")
    return node, cli


def convert_hwp_to_hwpx(hwp_path: Path, output_hwpx: Path | None = None) -> tuple[Path, dict[str, Any]]:
    """kordoc CLI(`to-hwpx`)를 사용해 .hwp 파일을 .hwpx로 변환합니다."""
    use_default_cache = output_hwpx is None
    if output_hwpx is None:
        CONVERTED_HWPX_DIR.mkdir(parents=True, exist_ok=True)
        output_hwpx = CONVERTED_HWPX_DIR / f"{hwp_path.stem}.hwpx"
    else:
        output_hwpx.parent.mkdir(parents=True, exist_ok=True)

    # 동일 .hwp에 대한 유효한 변환 캐시가 이미 있으면 재사용 (CI 복원 캐시 호환을 위해 SHA-256 사이드카 우선 확인)
    sha_sidecar = output_hwpx.with_name(f"{output_hwpx.name}.sha256")
    hwp_sha = hashlib.sha256(hwp_path.read_bytes()).hexdigest() if use_default_cache else ""
    if (
        use_default_cache
        and output_hwpx.exists()
        and output_hwpx.stat().st_size > 0
        and zipfile.is_zipfile(output_hwpx)
    ):
        if sha_sidecar.exists():
            try:
                if sha_sidecar.read_text(encoding="utf-8").strip() == hwp_sha:
                    return output_hwpx, {"cached_hwpx": True}
            except OSError:
                pass
        elif output_hwpx.stat().st_mtime >= hwp_path.stat().st_mtime:
            try:
                sha_sidecar.write_text(hwp_sha, encoding="utf-8")
            except OSError:
                pass
            return output_hwpx, {"cached_hwpx": True}

    node, cli = _find_node_and_kordoc_cli()

    # kordoc to-hwpx는 대상 파일이 이미 있으면 덮어쓰지 않고 중단하므로 기존 파일 제거
    if output_hwpx.exists():
        output_hwpx.unlink()

    cmd = [node, cli, "to-hwpx", str(hwp_path), "-o", str(output_hwpx), "--json"]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0 or not output_hwpx.exists():
        raise RuntimeError(
            f"kordoc to-hwpx 변환 실패 ({hwp_path.name}): rc={proc.returncode}, stderr={proc.stderr.strip()}"
        )

    if use_default_cache and hwp_sha:
        try:
            sha_sidecar.write_text(hwp_sha, encoding="utf-8")
        except OSError:
            pass

    meta: dict[str, Any] = {}
    try:
        meta = json.loads(proc.stdout.strip())
    except json.JSONDecodeError:
        meta = {"raw_stdout": proc.stdout.strip()}
    return output_hwpx, meta


def _local_tag(tag: str) -> str:
    return tag.split("}", 1)[-1] if "}" in tag else tag


def _clean_cell_text(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln]
    joined = "<br>".join(lines)
    return joined.replace("|", "\\|")


def rows_to_markdown_table(rows: list[list[str]]) -> str:
    """2차원 문자열 배열을 깨지지 않는 GFM Markdown 표로 변환합니다."""
    if not rows:
        return ""
    # 완전히 빈 행 제거
    non_empty = [r for r in rows if any(c.strip() for c in r)]
    if not non_empty:
        return ""
    max_cols = max(len(r) for r in non_empty)
    if max_cols == 0:
        return ""

    norm_rows: list[list[str]] = []
    for r in non_empty:
        padded = [_clean_cell_text(c) for c in r] + [""] * (max_cols - len(r))
        norm_rows.append(padded)

    header = norm_rows[0]
    sep = ["---"] * max_cols
    body = norm_rows[1:]

    md_lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join(sep) + " |",
    ]
    for row in body:
        md_lines.append("| " + " | ".join(row) + " |")
    return "\n".join(md_lines)


def _extract_hwpx_t_text(t_elem: ET.Element, deleting: list[bool]) -> str:
    """<hp:t> 내부 텍스트와 인라인 태그(<hp:lineBreak/>, <hp:tab/> 등) 뒤 tail 본문을 추출합니다.

    변경 추적 삭제 구간(<hp:deleteBegin/>~<hp:deleteEnd/>)은 제외하며,
    deleting 상태를 문단 단위로 관리해 짝 없는 deleteBegin의 전파를 차단합니다.
    """
    out: list[str] = []
    if t_elem.text and not deleting[0]:
        out.append(t_elem.text)
    for child in t_elem:
        clt = _local_tag(child.tag)
        if clt == "deleteBegin":
            deleting[0] = True
        elif clt == "deleteEnd":
            deleting[0] = False
        elif not deleting[0]:
            if clt == "lineBreak":
                out.append("\n")
            elif clt in ("tab", "fwSpace", "nbSpace"):
                out.append(" ")
            elif clt == "hypen":
                out.append("-")
        if child.tail and not deleting[0]:
            out.append(child.tail)
    return "".join(out)


def _extract_hwpx_p_inline_text(p_elem: ET.Element) -> str:
    """단일 <hp:p> 내부의 모든 <hp:t> 텍스트를 삭제 추적 제외·인라인 tail 보존 상태로 추출합니다."""
    deleting = [False]
    parts: list[str] = []
    for elem in p_elem.iter():
        if _local_tag(elem.tag) == "t":
            txt = _extract_hwpx_t_text(elem, deleting)
            if txt:
                parts.append(txt)
    return "".join(parts).strip()


def _extract_text_from_cell(tc_elem: ET.Element) -> str:
    """표 셀(<hp:tc>) 내부의 문단 텍스트를 추출합니다(중첩 표 포함)."""
    parts: list[str] = []
    for elem in tc_elem.iter():
        if _local_tag(elem.tag) == "p":
            line = _extract_hwpx_p_inline_text(elem)
            if line:
                parts.append(line)
    # 중복 중첩 문단 제거 (상위 p와 하위 p가 동시에 iter되는 경우 방지)
    # subList 직계 p만 다시 수집
    direct_parts: list[str] = []
    for child in tc_elem:
        if _local_tag(child.tag) == "subList":
            for p in child:
                if _local_tag(p.tag) == "p":
                    line = _extract_hwpx_p_inline_text(p)
                    if line:
                        direct_parts.append(line)
    return "\n".join(direct_parts if direct_parts else parts)


def _extract_table_from_hwpx_elem(tbl_elem: ET.Element) -> tuple[str, bool]:
    """HWPX <hp:tbl> 요소를 Markdown 표(또는 1x1 박스 텍스트)로 변환합니다."""
    grid: dict[tuple[int, int], str] = {}
    max_row = 0
    max_col = 0

    tr_elems = [c for c in tbl_elem if _local_tag(c.tag) == "tr"]
    for r_idx, tr in enumerate(tr_elems):
        c_cursor = 0
        for tc in tr:
            if _local_tag(tc.tag) != "tc":
                continue
            col_addr = None
            row_addr = None
            col_span = 1
            row_span = 1
            for child in tc:
                lt = _local_tag(child.tag)
                if lt == "cellAddr":
                    col_addr = int(child.attrib.get("colAddr", c_cursor))
                    row_addr = int(child.attrib.get("rowAddr", r_idx))
                elif lt == "cellSpan":
                    col_span = max(1, int(child.attrib.get("colSpan", 1)))
                    row_span = max(1, int(child.attrib.get("rowSpan", 1)))

            r0 = row_addr if row_addr is not None else r_idx
            c0 = col_addr if col_addr is not None else c_cursor
            while (r0, c0) in grid:
                c0 += 1

            cell_text = _extract_text_from_cell(tc)
            for dr in range(row_span):
                for dc in range(col_span):
                    # 병합 셀은 시작 셀에만 값을 넣고 나머지는 빈 문자열(단, 1행 헤더 구분용)
                    grid[(r0 + dr, c0 + dc)] = cell_text if (dr == 0 and dc == 0) else ""
                    max_row = max(max_row, r0 + dr + 1)
                    max_col = max(max_col, c0 + dc + 1)
            c_cursor = c0 + col_span

    if max_row == 0 or max_col == 0:
        return "", False

    # 1x1 레이아웃 박스는 표 대신 일반 텍스트로 반환
    if max_row == 1 and max_col == 1:
        return grid.get((0, 0), "").strip(), False

    matrix = [[grid.get((r, c), "") for c in range(max_col)] for r in range(max_row)]
    return rows_to_markdown_table(matrix), True


_RE_BODY_ARTICLE_LINE = re.compile(
    r"(?m)^\s*(?:제\s*\d+\s*조(?:\s*의\s*\d+)?\s*[(\[<]|(?:Article|Rule|Law)\s+\d+)"
)


def _is_single_column_layout_table(tbl_elem: ET.Element) -> bool:
    """모든 행이 1열(단일 셀)인 외곽 레이아웃/테두리 표인지 판별합니다."""
    tr_elems = [c for c in tbl_elem if _local_tag(c.tag) == "tr"]
    if not tr_elems:
        return True
    for tr in tr_elems:
        tcs = [tc for tc in tr if _local_tag(tc.tag) == "tc"]
        if len(tcs) > 1:
            return False
    return True


def _is_hwpx_layout_container_table(tbl_elem: ET.Element) -> bool:
    """본문 조항 전체를 단일 병합 셀 안에 감싸는 외곽 레이아웃 컨테이너 표인지 판별합니다.

    1열 외곽 표뿐 아니라, 상단 헤더 행은 2열 이상(예: '전부개정 | 2024년 02월 06일')이지만
    본문 행은 단일 병합 셀에 다수의 조항이 들어있는 규정 서식 표도 컨테이너로 판정합니다.
    """
    if _is_single_column_layout_table(tbl_elem):
        return True
    tr_elems = [c for c in tbl_elem if _local_tag(c.tag) == "tr"]
    row_texts: list[list[str]] = []
    total_chars = 0
    for tr in tr_elems:
        tcs = [tc for tc in tr if _local_tag(tc.tag) == "tc"]
        texts = [_extract_text_from_cell(tc) for tc in tcs]
        row_texts.append(texts)
        total_chars += sum(len(t) for t in texts)
    if total_chars == 0:
        return True
    for texts in row_texts:
        if len(texts) == 1:
            cell_txt = texts[0]
            if (
                len(cell_txt) >= 400
                and (len(cell_txt) / total_chars) >= 0.70
                and len(_RE_BODY_ARTICLE_LINE.findall(cell_txt)) >= 2
            ):
                return True
    return False


def _walk_hwpx_paragraph(p_elem: ET.Element, blocks: list[tuple[str, bool]]) -> None:
    """문단(<hp:p>) 내부의 텍스트와 내장 표(<hp:tbl>)를 순서대로 추출합니다.

    외곽 레이아웃/컨테이너 표는 본문과 중첩 표를 감싸는 서식 틀이므로
    단일 셀 행은 <hp:p>를 재귀적으로 펼쳐 조항과 중첩 표를 보존하고,
    다열 헤더 행(개정일 등)은 일반 텍스트 행으로 평탄화합니다.
    """
    buf: list[str] = []
    deleting = [False]

    def flush_buf() -> None:
        text = "".join(buf).strip()
        if text:
            blocks.append((text, False))
        buf.clear()

    def walk(node: ET.Element) -> None:
        lt = _local_tag(node.tag)
        if lt == "tbl":
            flush_buf()
            if _is_hwpx_layout_container_table(node):
                for tr in node:
                    if _local_tag(tr.tag) != "tr":
                        continue
                    tcs = [tc for tc in tr if _local_tag(tc.tag) == "tc"]
                    if len(tcs) == 1:
                        for sub in tcs[0]:
                            if _local_tag(sub.tag) == "subList":
                                for sub_p in sub:
                                    if _local_tag(sub_p.tag) == "p":
                                        _walk_hwpx_paragraph(sub_p, blocks)
                    else:
                        parts = [_extract_text_from_cell(tc).strip() for tc in tcs]
                        joined = " ".join(p for p in parts if p)
                        if joined:
                            blocks.append((joined, False))
            else:
                tbl_text, is_tbl = _extract_table_from_hwpx_elem(node)
                if tbl_text:
                    blocks.append((tbl_text, is_tbl))
            return
        if lt == "t":
            txt = _extract_hwpx_t_text(node, deleting)
            if txt:
                buf.append(txt)
            return
        if lt == "deleteBegin":
            deleting[0] = True
            return
        if lt == "deleteEnd":
            deleting[0] = False
            return
        if lt in ("lineBreak", "tab"):
            if not deleting[0]:
                buf.append("\n" if lt == "lineBreak" else " ")
            return
        for child in node:
            walk(child)

    walk(p_elem)
    flush_buf()


def extract_blocks_from_hwpx(hwpx_path: Path) -> list[tuple[str, bool]]:
    """HWPX 파일에서 (텍스트/마크다운표, is_table) 블록 목록을 순서대로 추출합니다."""
    blocks: list[tuple[str, bool]] = []
    with zipfile.ZipFile(hwpx_path, "r") as zf:
        section_files = sorted(
            [n for n in zf.namelist() if re.match(r"Contents/section\d+\.xml$", n)],
            key=lambda s: int(re.search(r"(\d+)", s).group(1)),
        )
        for sec in section_files:
            root = ET.fromstring(zf.read(sec))
            for child in root:
                if _local_tag(child.tag) == "p":
                    _walk_hwpx_paragraph(child, blocks)
    return blocks


_FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９（）［］【】＜＞：",
    "0123456789()[][]<>:",
)
_SHADOW_4PLUS_RE = re.compile(r"([가-힣A-Za-z])\1{3,}")
_SHADOW_3X_TOKEN_RE = re.compile(r"([가-힣A-Za-z0-9().,·\-])\1\1")
_SHADOW_3X_RUN_RE = re.compile(r"(?:([가-힣A-Za-z0-9().,·\-])\1\1){3,}")
_SHADOW_2X_TOKEN_RE = re.compile(r"([가-힣A-Za-z0-9().,·\-])\1")
_SHADOW_2X_RUN_RE = re.compile(r"(?:([가-힣A-Za-z0-9().,·\-])\1){3,}")


def _dedup_3x_triples(token: str) -> str:
    """그림자 볼드 3중 중복('전전전국국국', '규규규정정정')을 안전하게 1회 문자로 축약합니다."""
    out: list[str] = []
    i = 0
    n = len(token)
    while i < n:
        if i + 2 < n and token[i] == token[i + 1] == token[i + 2]:
            out.append(token[i])
            i += 3
        else:
            out.append(token[i])
            i += 1
    return "".join(out)


def _dedup_2x_pairs(token: str) -> str:
    """그림자 볼드 2중 중복('제제66조조', '위원원회회')을 안전하게 1회 문자로 축약합니다."""
    out: list[str] = []
    i = 0
    n = len(token)
    while i < n:
        if i + 1 < n and token[i] == token[i + 1]:
            out.append(token[i])
            i += 2
        else:
            out.append(token[i])
            i += 1
    return "".join(out)


def _clean_shadow_repeats(text: str) -> str:
    """PDF 그림자 볼드 중복 렌더링(2중 '제제66조조', 3중 '전전전국국국규규규모모모')을 복구합니다.

    일반 단어('조조훈련', '구제제도', '문제제기', '2022', '10000', '000', 'ㅋㅋㅋ', 'bookkeeper')는 건드리지 않습니다.
    """
    if not text or len(text) < 4:
        return text
    if not re.search(r"[가-힣]", text):
        return text
    if not _SHADOW_2X_TOKEN_RE.search(text):
        return text
    s = _SHADOW_4PLUS_RE.sub(r"\1", text)

    # 1) 3중 중복 먼저 검사 (3중 중복은 2중 패턴에도 걸리므로 선행 처리)
    non_space = re.sub(r"\s+", "", s)
    if len(non_space) >= 9 and _SHADOW_3X_TOKEN_RE.search(non_space):
        tripled_matches = list(_SHADOW_3X_TOKEN_RE.finditer(non_space))
        triple_chars = sum(3 for _ in tripled_matches)
        distinct_ko_triples = {m.group(1) for m in tripled_matches if "가" <= m.group(1) <= "힣"}
        if triple_chars / len(non_space) >= 0.75 and len(distinct_ko_triples) >= 2:
            return re.sub(r"\S+", lambda m: _dedup_3x_triples(m.group(0)), s)

    def _repl_run_3x(m: re.Match[str]) -> str:
        seg = m.group(0)
        if not re.search(r"[가-힣]", seg):
            return seg
        if len(set(seg)) <= 1:
            return seg
        return _dedup_3x_triples(seg)

    if _SHADOW_3X_RUN_RE.search(s):
        s = _SHADOW_3X_RUN_RE.sub(_repl_run_3x, s)
        non_space = re.sub(r"\s+", "", s)

    # 2) 줄 전체의 공백 제외 문자 중 75% 이상이 2중 중복 쌍이면 줄 단위 복구 ('근근대대55종종 영영웅웅 규규정정')
    if len(non_space) >= 6:
        pair_chars = sum(2 for _ in _SHADOW_2X_TOKEN_RE.finditer(non_space))
        if pair_chars / len(non_space) >= 0.75:
            return re.sub(r"\S+", lambda m: _dedup_2x_pairs(m.group(0)), s)

    # 3) 일반 줄 안에 3쌍(6자) 이상 연속 2중 중복(한글 포함, 단일 문자 반복 제외) 구간 복구 ('제제66조조')
    def _repl_run(m: re.Match[str]) -> str:
        seg = m.group(0)
        if not re.search(r"[가-힣]", seg):
            return seg
        if len(set(seg)) <= 1:
            return seg
        return _dedup_2x_pairs(seg)

    return _SHADOW_2X_RUN_RE.sub(_repl_run, s)


def _normalize_line_chars(text: str) -> str:
    """널 바이트 제거, 전각 숫자·괄호 정규화 및 그림자 볼드 중복 렌더링 복구."""
    norm = text.replace("\x00", " ").translate(_FULLWIDTH_TRANS)
    return _clean_shadow_repeats(norm)


def _extract_blocks_via_textutil(filepath: Path) -> list[tuple[str, bool]]:
    """macOS textutil을 이용해 .hwp 확장자로 위장된 MS Word(.doc) 등에서 텍스트를 추출합니다."""
    if not shutil.which("textutil"):
        raise RuntimeError("textutil을 사용할 수 없습니다.")
    proc = subprocess.run(
        ["textutil", "-convert", "txt", "-stdout", str(filepath)],
        capture_output=True,
        timeout=60,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"textutil 변환 실패 ({filepath.name}): rc={proc.returncode}")
    text = _normalize_line_chars(proc.stdout.decode("utf-8", errors="replace"))
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return [(ln, False) for ln in lines]


class UnreadableDocumentError(RuntimeError):
    """글자·숫자가 깨지거나 본문이 그림이라, 그대로 실으면 안 되는 문서 (PDFKit이 없는 Linux에서 주로 발생)."""


MAX_GARBLED_CHARS = 5
UNREADABLE_HINT = "PDF라면 macOS에서 scripts/run_ocr_cache.py --pdf로 본문을 저장소에 보관하세요."


def is_heading_only(article_count: int, total_chars: int) -> bool:
    """조문 제목만 글자이고 본문은 그림인 문서(대한루지경기연맹 정관 등)를 판별합니다."""
    return article_count >= 5 and total_chars < article_count * 30


_RE_MISSING_NUMBER = re.compile(
    r"[가-힣,)(]\s+(?:년|개월|일|명|인|회|급|분의|퍼센트|세|시간|점) ?(?:이상|이하|이내|미만|전까지|이전|의 찬성|을 초과)"
    r"|제\s*(?:항|호|조)(?=[에의을및 ])"
)
_RE_NUMBER_WITH_UNIT = re.compile(r"[0-9０-９]+\s*(?:년|개월|일|명|인|회|급|세|시간|점|%)|제\s*[0-9０-９]+\s*(?:항|호|조)")


def has_missing_numbers(text: str) -> bool:
    """'지도경력 년 이상'처럼 숫자만 통째로 빠진 본문인지 판별합니다.

    숫자 글꼴에만 글자 정보가 없는 PDF(대한민국농구협회 국가대표선발및운영규정 등)는 오류 없이 숫자가 사라진다.
    """
    missing = len(_RE_MISSING_NUMBER.findall(text))
    return missing >= 5 and missing * 2 > len(_RE_NUMBER_WITH_UNIT.findall(text))


def unreadable_reason(file_format: str, article_count: int, body: str) -> str:
    """그대로 실으면 안 되는 본문이면 이유를, 정상이면 ''을 돌려줍니다. 파싱과 배포 전 점검이 같은 기준을 씁니다."""
    garbled = body.count("(cid:") + body.count("\ufffd")
    if garbled >= MAX_GARBLED_CHARS:
        return f"깨진 글자 {garbled}개"
    if file_format == ".pdf" and is_heading_only(article_count, len(body)):
        return f"조문 {article_count}개에 본문 {len(body)}자"
    return "본문의 숫자가 빠짐" if has_missing_numbers(body) else ""


def _extract_blocks_via_pdfkit(pdf_path: Path) -> list[tuple[str, bool]]:
    """pdfplumber/pdfminer가 폰트 딕셔너리 오류 등으로 실패할 때 macOS PDFKit 바이너리로 폴백합니다."""
    helper = BASE_DIR / "scripts" / "pdf_vision_extract"
    if not helper.exists():
        raise RuntimeError(f"PDFKit 폴백 바이너리가 없습니다: {helper}")
    proc = subprocess.run([str(helper), str(pdf_path)], capture_output=True, text=True, timeout=120)
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"PDFKit 추출 실패 ({pdf_path.name}): rc={proc.returncode}, {proc.stderr.strip()}")
    lines = [_normalize_line_chars(ln).strip() for ln in proc.stdout.splitlines()]
    return [(ln, False) for ln in lines if ln and not re.fullmatch(r"[-–—\s]*\d+[-–—\s]*", ln)]


def _load_ocr_index() -> dict[str, str]:
    """원본 PDF의 SHA-256 -> OCR 캐시 파일명(NFC 정규화) 색인을 읽습니다."""
    index_path = OCR_CACHE_DIR / OCR_INDEX_NAME
    if not index_path.exists():
        return {}
    raw = json.loads(index_path.read_text(encoding="utf-8"))
    return {k: unicodedata.normalize("NFC", str(v)) for k, v in raw.items()}


def _resolve_ocr_cache_path(cache_name: str) -> Path | None:
    """macOS APFS(NFD)와 Linux/Git(NFC) 파일명 차이를 모두 허용해 OCR 캐시 경로를 찾습니다."""
    for form in ("NFC", "NFD"):
        cand = OCR_CACHE_DIR / unicodedata.normalize(form, cache_name)
        try:
            if cand.exists():
                return cand
        except OSError:  # Linux는 파일명이 255바이트를 넘으면 조회만 해도 오류를 낸다 (한글 NFD는 글자당 6~9바이트)
            continue
    return None


def find_ocr_cache_file(pdf_path: Path) -> Path | None:
    """파일명에 수집일이 섞여도 찾을 수 있도록 OCR 캐시를 원본 내용(SHA-256)으로 조회합니다."""
    index = _load_ocr_index()
    cache_name = index.get(hashlib.sha256(pdf_path.read_bytes()).hexdigest())
    if cache_name is None:
        # 색인에 등록된 캐시는 내용이 다른 PDF이므로, 파일명 일치는 미등록 캐시에만 허용
        cache_name = unicodedata.normalize("NFC", f"{pdf_path.name}.txt")
        if cache_name in index.values():
            return None
    return _resolve_ocr_cache_path(cache_name)


def save_ocr_cache(pdf_path: Path, text: str) -> Path:
    """OCR 결과를 저장하고 원본 SHA-256 색인(NFC 정규화 파일명)을 갱신합니다."""
    OCR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    norm_name = unicodedata.normalize("NFC", f"{pdf_path.name}.txt")
    cache_file = OCR_CACHE_DIR / norm_name
    cache_file.write_text(text.strip() + "\n", encoding="utf-8")
    index = {k: v for k, v in _load_ocr_index().items() if v != norm_name}
    index[hashlib.sha256(pdf_path.read_bytes()).hexdigest()] = norm_name
    (OCR_CACHE_DIR / OCR_INDEX_NAME).write_text(
        json.dumps(index, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return cache_file


# 표지형 조항 제목(아래 _find_title_page_headings)을 청킹 단계로 넘기는 표식: 표식 + 번호 + 구분자 + 제목
HEADING_MARK = "\x1e"
HEADING_SEP = "\x1f"
RE_TITLE_PAGE_NUM = re.compile(r"^(Law|Rule|Article|Chapter)\s+(\d{1,3})(?:\s+\2)?$", re.IGNORECASE)
RE_KO_TITLE_NUM = re.compile(r"^제\d{1,3}조$")


def _iter_pages_releasing_cache(pages: list[Any]) -> Iterator[tuple[int, Any]]:
    """(순번, 페이지)를 차례로 내고 다음으로 넘어갈 때 글자·표 캐시를 비웁니다.

    pdfplumber는 한 번 읽은 페이지의 글자 객체를 문서가 닫힐 때까지 들고 있어, 600쪽대 규칙집 하나가 약 4GB를
    차지했습니다(CI 러너 중단 원인). 페이지마다 비우면 같은 결과를 약 180MB로 얻습니다.
    """
    for i, page in enumerate(pages):
        try:
            yield i, page
        finally:
            close = getattr(page, "close", None)
            if callable(close):
                close()


def _large_text(
    page: Any,
    min_size: float,
    max_size: float = float("inf"),
    split_columns: bool = False,
) -> str:
    """페이지 안에 실제로 보이는 지정 크기 글자를 읽기 순서대로 이어 붙입니다."""
    if not any(min_size <= c["size"] < max_size for c in page.chars):
        return ""
    words = [
        w
        for w in page.extract_words(extra_attrs=["size"])
        if min_size <= w["size"] < max_size and 0 <= (w["x0"] + w["x1"]) / 2 <= page.width
    ]
    if split_columns and words:
        mid = float(page.width) / 2.0
        left = [w for w in words if (w["x0"] + w["x1"]) / 2.0 < mid]
        right = [w for w in words if (w["x0"] + w["x1"]) / 2.0 >= mid]
        left.sort(key=lambda w: (round(w["top"] / 4.0), w["x0"]))
        right.sort(key=lambda w: (round(w["top"] / 4.0), w["x0"]))
        left_txt = _normalize_line_chars(" ".join(w["text"] for w in left)).strip()
        right_txt = _normalize_line_chars(" ".join(w["text"] for w in right)).strip()
        if left_txt and right_txt:
            return f"{left_txt} / {right_txt}"
        return left_txt or right_txt
    words.sort(key=lambda w: (round(w["top"]), w["x0"]))
    return _normalize_line_chars(" ".join(w["text"] for w in words)).strip()


def _find_title_page_headings(
    pages: list[Any], big: dict[int, str] | None = None
) -> dict[int, tuple[str, str]]:
    """조항마다 표지 페이지('Law' + 초대형 숫자)를 둔 규정집의 {페이지 순번: (번호, 제목)}을 찾습니다.

    1번부터 빠짐없이 이어지는 표지가 5개 이상일 때만 적용해 다른 문서에는 영향을 주지 않습니다.
    영한 대역본('Law 11 11' + '규칙 | 제11조')도 함께 인식합니다.
    """
    if big is None:
        big = {i: text for i, page in _iter_pages_releasing_cache(pages) if (text := _large_text(page, 40))}
    numbered = {i: m for i, text in big.items() if (m := RE_TITLE_PAGE_NUM.match(text))}
    if len(numbered) < 5 or [int(m.group(2)) for m in numbered.values()] != list(range(1, len(numbered) + 1)):
        return {}
    headings: dict[int, tuple[str, str]] = {}
    texts = list(big.values())
    for i, text in big.items():
        if m := numbered.get(i):
            is_ko_bilingual = (
                len(text.split()) >= 3
                and "규칙" in _large_text(pages[i], 18, 40)
            )
            if is_ko_bilingual:
                title = _large_text(pages[i + 1], 24, 40, split_columns=True) if i + 1 < len(pages) else ""
                headings[i] = (f"제{m.group(2)}조", title)
            else:
                title = _large_text(pages[i + 1], 28, 40) if i + 1 < len(pages) else ""
                headings[i] = (f"{m.group(1).capitalize()} {m.group(2)}", title)
        elif texts.count(text) == 1:  # 앞뒤 표지처럼 반복되는 책 제목은 제외
            headings[i] = (text, "")
    return headings


def _words_to_lines(words: list[dict[str, Any]]) -> list[tuple[float, str]]:
    """단어 목록을 같은 y라인(tolerance 4pt) 단위로 묶고 x0 기준 좌->우 정렬합니다."""
    lines: list[tuple[float, list[tuple[float, str]]]] = []
    for w in sorted(words, key=lambda item: (round(float(item["top"]) / 4.0), float(item["x0"]))):
        top = float(w["top"])
        x0 = float(w["x0"])
        text = _normalize_line_chars(w["text"])
        if lines and abs(lines[-1][0] - top) <= 4.0:
            lines[-1][1].append((x0, text))
        else:
            lines.append((top, [(x0, text)]))

    result: list[tuple[float, str]] = []
    for top, token_pairs in lines:
        token_pairs.sort(key=lambda p: p[0])
        line_str = " ".join(tok for _, tok in token_pairs).strip()
        if re.fullmatch(r"[-–—\s]*\d+[-–—\s]*", line_str):
            continue
        if line_str:
            result.append((top, line_str))
    return result


_LONE_HANGUL_RE = re.compile(r"^[가-힣]{1,2}$")


def _is_substantive_row_segment(seg: list[dict[str, Any]], min_span: float) -> bool:
    """단 내 한 y행 조각이 자간 제목('부')이 아니라 실제 문장/본문 줄인지 판정합니다."""
    if not seg:
        return False
    span = max(float(w["x1"]) for w in seg) - min(float(w["x0"]) for w in seg)
    char_cnt = sum(len(str(w.get("text", "")).strip()) for w in seg)
    if span >= min_span and char_cnt >= 4:
        return True
    if len(seg) >= 2 and char_cnt >= 6:
        return True
    return char_cnt >= 10


def _validate_gutter_pair(
    left_words: list[dict[str, Any]],
    right_words: list[dict[str, Any]],
    min_span: float,
) -> tuple[bool, int]:
    """인접한 두 단 사이에 실제 병렬 본문 행이 충분하고 자간 제목('부   칙') 오분할이 아닌지 검사합니다."""
    left_rows: dict[int, list[dict[str, Any]]] = {}
    right_rows: dict[int, list[dict[str, Any]]] = {}
    for w in left_words:
        left_rows.setdefault(round(float(w["top"]) / 4.0), []).append(w)
    for w in right_words:
        right_rows.setdefault(round(float(w["top"]) / 4.0), []).append(w)

    if len(left_rows) < 4 or len(right_rows) < 4:
        return False, 0

    left_sub = sum(1 for seg in left_rows.values() if _is_substantive_row_segment(seg, min_span))
    right_sub = sum(1 for seg in right_rows.values() if _is_substantive_row_segment(seg, min_span))
    if left_sub < 3 or right_sub < 3:
        return False, 0

    left_ys = [min(float(w["top"]) for w in seg) for seg in left_rows.values()]
    right_ys = [min(float(w["top"]) for w in seg) for seg in right_rows.values()]
    overlap_y = min(max(left_ys), max(right_ys)) - max(min(left_ys), min(right_ys))
    if overlap_y < 35.0:
        return False, 0

    paired_substantive = 0
    paired_non_label = 0
    spaced_label_rows = 0
    for r_key, l_seg in left_rows.items():
        r_seg = right_rows.get(r_key) or right_rows.get(r_key - 1) or right_rows.get(r_key + 1)
        if not r_seg:
            continue
        l_is_sub = _is_substantive_row_segment(l_seg, min_span)
        r_is_sub = _is_substantive_row_segment(r_seg, min_span)
        if l_is_sub and r_is_sub:
            paired_substantive += 1
            paired_non_label += 1
        else:
            l_rightmost = max(l_seg, key=lambda w: float(w["x1"]))
            r_leftmost = min(r_seg, key=lambda w: float(w["x0"]))
            l_txt = str(l_rightmost.get("text", "")).strip()
            r_txt = str(r_leftmost.get("text", "")).strip()
            if _LONE_HANGUL_RE.match(l_txt) and (_LONE_HANGUL_RE.match(r_txt) or len(l_seg) == 1):
                spaced_label_rows += 1
            elif l_is_sub or r_is_sub:
                paired_non_label += 1

    has_enough_pairs = paired_substantive >= 3 or (
        paired_substantive >= 2 and paired_non_label >= 3 and spaced_label_rows == 0
    )
    if not has_enough_pairs:
        return False, 0
    if spaced_label_rows > 0 and spaced_label_rows >= paired_substantive:
        return False, 0
    return True, paired_substantive


def _detect_column_gutters(
    words: list[dict[str, Any]],
    page_width: float,
    table_bboxes: list[tuple[float, float, float, float]],
) -> list[float]:
    """페이지가 3단 또는 2단 편집인지 판별하고 단 사이 여백(gutter) x좌표 목록을 반환합니다.

    - 본문 면적의 상당 부분(>35%)을 차지하거나 본문 행과 수직으로 겹치는 넓은 표가 여백을 가로지르면 단 분할 제외
    - 상단 배너·구분선처럼 얇고 본문과 겹치지 않는 표는 전폭 앵커(_order_multicolumn_page)로 보존하고 다단 분할 유지
    - 자간 제목('부   칙')이나 1단 세로 문서는 병렬 본문 행 검사로 오분할 차단
    - 3단 편집(좌/중/우)과 2단 편집(좌/우)을 모두 지원
    """
    if len(words) < 20 or page_width <= 0:
        return []

    half_gap = max(2.5, page_width * 0.006)
    words_y_min = min(float(w["top"]) for w in words)
    words_y_max = max(float(w.get("bottom", float(w["top"]) + 10.0)) for w in words)
    all_y_min = min([words_y_min] + [ty0 for _, ty0, _, _ in table_bboxes])
    all_y_max = max([words_y_max] + [ty1 for _, _, _, ty1 in table_bboxes])
    content_y_span = max(1.0, all_y_max - all_y_min)

    def _eval_single_gutter(x: float) -> tuple[list[float], list[dict[str, Any]], list[dict[str, Any]]] | None:
        crossing_tables = [
            (tx0, ty0, tx1, ty1)
            for tx0, ty0, tx1, ty1 in table_bboxes
            if tx0 < x + half_gap and tx1 > x - half_gap
        ]
        if crossing_tables:
            crossing_tbl_h = sum(max(0.0, ty1 - ty0) for _, ty0, _, ty1 in crossing_tables)
            overlap_rows = {
                round(float(w["top"]) / 4.0)
                for w in words
                if any(ty0 - 2.0 <= float(w["top"]) <= ty1 + 2.0 for _, ty0, _, ty1 in crossing_tables)
            }
            if crossing_tbl_h / content_y_span > 0.35 or len(overlap_rows) >= 2:
                return None
        cross_y: list[float] = []
        left_w: list[dict[str, Any]] = []
        right_w: list[dict[str, Any]] = []
        for w in words:
            wx0, wx1, wtop = float(w["x0"]), float(w["x1"]), float(w["top"])
            if wx0 < x + half_gap and wx1 > x - half_gap:
                if re.fullmatch(r"[-–—]*\d+[-–—]*", str(w.get("text", "")).strip()):
                    continue
                if not any(abs(wtop - cy) <= 4.0 for cy in cross_y):
                    cross_y.append(wtop)
            elif wx1 <= x - half_gap:
                left_w.append(w)
            elif wx0 >= x + half_gap:
                right_w.append(w)
        return cross_y, left_w, right_w

    # 1) 3단 편집 먼저 탐색 (g1 in [0.24W, 0.42W], g2 in [0.56W, 0.76W])
    best_3: list[float] = []
    best_3_score: tuple[int, float] | None = None
    g1_candidates: list[tuple[float, int]] = []
    g2_candidates: list[tuple[float, int]] = []

    for x_int in range(int(page_width * 0.24), int(page_width * 0.43) + 1, 4):
        ev = _eval_single_gutter(float(x_int))
        if ev is not None and len(ev[0]) <= 3 and len(ev[1]) >= 8 and len(ev[2]) >= 16:
            g1_candidates.append((float(x_int), len(ev[0])))
    for x_int in range(int(page_width * 0.56), int(page_width * 0.77) + 1, 4):
        ev = _eval_single_gutter(float(x_int))
        if ev is not None and len(ev[0]) <= 3 and len(ev[1]) >= 16 and len(ev[2]) >= 8:
            g2_candidates.append((float(x_int), len(ev[0])))

    min_span_3 = page_width * 0.10
    for g1, _ in g1_candidates:
        for g2, _ in g2_candidates:
            if g2 - g1 < page_width * 0.20:
                continue
            cross_y: list[float] = []
            c0: list[dict[str, Any]] = []
            c1: list[dict[str, Any]] = []
            c2: list[dict[str, Any]] = []
            for w in words:
                wx0, wx1, wtop = float(w["x0"]), float(w["x1"]), float(w["top"])
                if (wx0 < g1 + half_gap and wx1 > g1 - half_gap) or (wx0 < g2 + half_gap and wx1 > g2 - half_gap):
                    if not any(abs(wtop - cy) <= 4.0 for cy in cross_y):
                        cross_y.append(wtop)
                elif wx1 <= g1 - half_gap:
                    c0.append(w)
                elif wx0 >= g1 + half_gap and wx1 <= g2 - half_gap:
                    c1.append(w)
                elif wx0 >= g2 + half_gap:
                    c2.append(w)
            if len(cross_y) > 4:
                continue
            ok01, p01 = _validate_gutter_pair(c0, c1, min_span_3)
            if not ok01:
                continue
            ok12, p12 = _validate_gutter_pair(c1, c2, min_span_3)
            if not ok12:
                continue
            total_col_rows = len({round(float(w["top"]) / 4.0) for w in c0 + c1 + c2})
            if total_col_rows > 0 and len(cross_y) / (total_col_rows + len(cross_y)) > 0.15:
                continue
            sym_err = abs(g1 - page_width / 3.0) + abs(g2 - 2.0 * page_width / 3.0)
            score = (len(cross_y), -(p01 + p12), sym_err)
            if best_3_score is None or score < best_3_score:
                best_3_score = score
                best_3 = [g1, g2]

    if best_3:
        return best_3

    # 2) 2단 편집 탐색 (g in [0.36W, 0.64W])
    best_x: float | None = None
    best_score: tuple[int, int, float] | None = None
    center = page_width * 0.5
    min_span_2 = page_width * 0.14

    for x_int in range(int(page_width * 0.36), int(page_width * 0.64) + 1, 2):
        x = float(x_int)
        ev = _eval_single_gutter(x)
        if ev is None:
            continue
        cross_y, left_w, right_w = ev
        if len(cross_y) > 4:
            continue
        ok, paired = _validate_gutter_pair(left_w, right_w, min_span_2)
        if not ok:
            continue
        total_lines = len({round(float(w["top"]) / 4.0) for w in left_w}) + len(
            {round(float(w["top"]) / 4.0) for w in right_w}
        ) + len(cross_y)
        if total_lines > 0 and len(cross_y) / total_lines > 0.15:
            continue
        score = (len(cross_y), -paired, abs(x - center))
        if best_score is None or score < best_score:
            best_score = score
            best_x = x

    return [best_x] if best_x is not None else []


def _detect_two_column_gutter(
    words: list[dict[str, Any]],
    page_width: float,
    table_bboxes: list[tuple[float, float, float, float]],
) -> float | None:
    """하위 호환 래퍼: 2단 페이지의 중앙 여백 x좌표를 반환합니다."""
    gutters = _detect_column_gutters(words, page_width, table_bboxes)
    return gutters[0] if len(gutters) == 1 else None


def _order_multicolumn_page(
    words: list[dict[str, Any]],
    table_items: list[tuple[float, float, float, str, bool]],
    gutters: list[float],
    page_width: float,
) -> list[tuple[str, bool]]:
    """다단(2단·3단) 페이지를 전폭 줄·표 기준 수평 대역으로 나눈 뒤 각 대역 안에서 단 순서대로 정렬합니다.

    중간 전폭 제목은 원래 Y 위치(위쪽 다단 블록과 아래쪽 다단 블록 사이)에 보존됩니다.
    """
    num_cols = len(gutters) + 1

    # 각 y행 단위로 전폭 줄인지 판별 (단어·표 박스가 거터 x를 실제로 가로지를 때만 전폭으로 판정)
    y_buckets: dict[int, list[dict[str, Any]]] = {}
    for w in words:
        y_buckets.setdefault(round(float(w["top"]) / 4.0), []).append(w)

    spanning_words: list[dict[str, Any]] = []
    col_words: list[dict[str, Any]] = []
    for seg in y_buckets.values():
        crosses = any(
            float(w["x0"]) < g and float(w["x1"]) > g
            for w in seg
            for g in gutters
        )
        if crosses:
            spanning_words.extend(seg)
        else:
            col_words.extend(seg)

    span_anchors: list[tuple[float, str, bool]] = [
        (top, line_str, False) for top, line_str in _words_to_lines(spanning_words)
    ]
    col_tables: list[tuple[float, int, str, bool]] = []
    for top, tx0, tx1, text, is_tbl in table_items:
        crosses_tbl = any(tx0 < g and tx1 > g for g in gutters)
        if crosses_tbl:
            span_anchors.append((top, text, is_tbl))
        else:
            cx = (tx0 + tx1) / 2.0
            col_idx = 0
            for g in gutters:
                if cx >= g:
                    col_idx += 1
            col_tables.append((top, col_idx, text, is_tbl))

    span_anchors.sort(key=lambda item: item[0])

    # N-up(예: 3x3, 2x2) 다단 시트의 전폭 빈 수평 틈(>=25pt, 위아래 모두 2개 이상 단 존재)도 대역 경계로 추가
    all_y_intervals: list[tuple[float, float]] = [
        (float(w["top"]), float(w.get("bottom", w["top"]))) for w in words
    ] + [(top, top + 12.0) for top, _, _, _, _ in table_items]
    all_y_intervals.sort()
    merged_y: list[tuple[float, float]] = []
    for t, b in all_y_intervals:
        if merged_y and t <= merged_y[-1][1] + 2.0:
            merged_y[-1] = (merged_y[-1][0], max(merged_y[-1][1], b))
        else:
            merged_y.append((t, b))

    def _col_index(cx: float) -> int:
        idx = 0
        for g in gutters:
            if cx >= g:
                idx += 1
        return idx

    grid_cuts: list[float] = []
    if len(gutters) >= 2:
        for i in range(len(merged_y) - 1):
            gap_top = merged_y[i][1]
            gap_bot = merged_y[i + 1][0]
            if gap_bot - gap_top < 25.0:
                continue
            mid_y = (gap_top + gap_bot) / 2.0
            # 이미 인접한 span_anchor가 있으면 중복 컷 생략
            if any(abs(a[0] - mid_y) < 20.0 for a in span_anchors):
                continue
            above_cols = {
                _col_index((float(w["x0"]) + float(w["x1"])) / 2.0)
                for w in col_words
                if float(w["top"]) < mid_y
            } | {tc for top, tc, _, _ in col_tables if top < mid_y}
            below_cols = {
                _col_index((float(w["x0"]) + float(w["x1"])) / 2.0)
                for w in col_words
                if float(w["top"]) >= mid_y
            } | {tc for top, tc, _, _ in col_tables if top >= mid_y}
            if len(above_cols) >= 2 and len(below_cols) >= 2:
                grid_cuts.append(mid_y)

    # 수평 대역 경계 계산 (span_anchors 및 N-up grid_cuts 사이마다 독립 다단 대역)
    def _emit_band(band_words: list[dict[str, Any]], band_tables: list[tuple[float, int, str, bool]]) -> list[tuple[str, bool]]:
        out: list[tuple[str, bool]] = []
        col_w: list[list[dict[str, Any]]] = [[] for _ in range(num_cols)]
        for w in band_words:
            cx = (float(w["x0"]) + float(w["x1"])) / 2.0
            col_w[_col_index(cx)].append(w)
        for c_idx in range(num_cols):
            items: list[tuple[float, str, bool]] = [
                (top, ln, False) for top, ln in _words_to_lines(col_w[c_idx])
            ]
            for top, tc_idx, text, is_tbl in band_tables:
                if tc_idx == c_idx:
                    items.append((top, text, is_tbl))
            items.sort(key=lambda it: it[0])
            for _, text, is_tbl in items:
                out.append((text, is_tbl))
        return out

    boundaries: list[tuple[float, str | None, bool]] = [
        (top, text, is_tbl) for top, text, is_tbl in span_anchors
    ] + [(y, None, False) for y in grid_cuts]
    boundaries.sort(key=lambda b: b[0])

    result: list[tuple[str, bool]] = []
    prev_y = float("-inf")
    for b_top, b_text, b_is_tbl in boundaries:
        band_w = [w for w in col_words if prev_y <= float(w["top"]) < b_top]
        band_t = [t for t in col_tables if prev_y <= t[0] < b_top]
        result.extend(_emit_band(band_w, band_t))
        if b_text is not None:
            result.append((b_text, b_is_tbl))
        prev_y = b_top

    tail_w = [w for w in col_words if float(w["top"]) >= prev_y]
    tail_t = [t for t in col_tables if t[0] >= prev_y]
    result.extend(_emit_band(tail_w, tail_t))
    return result


def _flatten_header_banner_table(clean_rows: list[list[str]]) -> str | None:
    """WT 등 조항 제목 배너 표(1~2행, 예: 'Article 1 Purpose / 제 1조 목적')를 일반 텍스트 헤더로 평탄화합니다."""
    non_empty = [r for r in clean_rows if any(c.strip() for c in r)]
    if not non_empty or len(non_empty) > 2:
        return None
    if len(non_empty) == 1:
        cells = [re.sub(r"\s+", " ", c).strip() for c in non_empty[0] if c.strip()]
        if not cells or len(cells) > 4:
            return None
        joined = " ".join(cells)
        if len(joined) > 120:
            return None
        if len(cells) == 1:
            return joined
        hdr = _detect_chunk_header(joined)
        if hdr and hdr[0] == "article":
            return joined
        return None
    # 2행 배너 표: 1행과 2행 모두 같은 조항 번호의 영/한 대역 헤더인 경우 1줄로 결합
    r0_cells = [re.sub(r"\s+", " ", c).strip() for c in non_empty[0] if c.strip()]
    r1_cells = [re.sub(r"\s+", " ", c).strip() for c in non_empty[1] if c.strip()]
    if not r0_cells or not r1_cells or len(r0_cells) > 4 or len(r1_cells) > 4:
        return None
    r0 = " ".join(r0_cells)
    r1 = " ".join(r1_cells)
    if len(r0) > 120 or len(r1) > 120:
        return None
    h0 = _detect_chunk_header(r0)
    h1 = _detect_chunk_header(r1)
    if h0 and h1 and h0[0] == "article" and h1[0] == "article":
        n0 = re.search(r"\d+(?:[.:]\d+)*", h0[1])
        n1 = re.search(r"\d+(?:[.:]\d+)*", h1[1])
        if n0 and n1 and n0.group(0) == n1.group(0):
            return f"{r0} / {r1}"
    return None


def _bbox_contains(
    outer: tuple[float, float, float, float],
    inner: tuple[float, float, float, float],
    tol: float = 2.0,
) -> bool:
    """outer bbox가 inner bbox를 면적상 엄격히 감싸는지 판별합니다."""
    ox0, otop, ox1, obot = outer
    ix0, itop, ix1, ibot = inner
    outer_area = max(0.0, ox1 - ox0) * max(0.0, obot - otop)
    inner_area = max(0.0, ix1 - ix0) * max(0.0, ibot - itop)
    if outer_area <= inner_area + 1.0:
        return False
    return (
        ox0 - tol <= ix0
        and otop - tol <= itop
        and ox1 + tol >= ix1
        and obot + tol >= ibot
    )


def _is_pdf_layout_container_table(
    bbox: tuple[float, float, float, float],
    clean_rows: list[list[str]],
    all_bboxes: list[tuple[float, float, float, float]],
) -> bool:
    """PDF 페이지 테두리·1열 박스·본문 포괄 컨테이너 표인지 판별합니다."""
    non_empty_rows = [r for r in clean_rows if any(c.strip() for c in r)]
    if not non_empty_rows:
        return True
    if any(other != bbox and _bbox_contains(bbox, other) for other in all_bboxes):
        return True
    max_cols = max(len(r) for r in non_empty_rows)
    if max_cols <= 1:
        return True
    total_chars = sum(len(c) for r in non_empty_rows for c in r if c.strip())
    if total_chars >= 400:
        for r in non_empty_rows:
            non_empty_cells = [c for c in r if c.strip()]
            if len(non_empty_cells) == 1:
                cell_txt = non_empty_cells[0]
                if (
                    len(cell_txt) >= 400
                    and (len(cell_txt) / total_chars) >= 0.70
                    and len(_RE_BODY_ARTICLE_LINE.findall(cell_txt)) >= 2
                ):
                    return True
    return False


def _extract_page_blocks(page: Any, clip_to_page: bool) -> list[tuple[str, bool]]:
    """PDF 한 쪽의 표와 텍스트를 시각적 읽기 순서로 추출합니다."""
    blocks: list[tuple[str, bool]] = []
    table_items: list[tuple[float, float, float, str, bool]] = []
    try:
        tables = page.find_tables() or []
    except Exception:
        tables = []
    all_table_bboxes = [t.bbox for t in tables]
    table_bboxes: list[tuple[float, float, float, float]] = []

    for tbl in tables:
        try:
            raw_rows = tbl.extract() or []
        except Exception:
            continue
        clean_rows = [[_normalize_line_chars((c or "").strip()) for c in row] for row in raw_rows]
        if _is_pdf_layout_container_table(tbl.bbox, clean_rows, all_table_bboxes):
            # 외곽 테두리/1열 컨테이너 표는 table_bboxes에서도 제외하여
            # 내부 일반 텍스트는 extract_words로, 중첩된 실제 표는 마크다운 표로 추출
            continue
        banner = _flatten_header_banner_table(clean_rows)
        if banner:
            table_bboxes.append(tbl.bbox)
            table_items.append((tbl.bbox[1], tbl.bbox[0], tbl.bbox[2], banner, False))
        else:
            md = rows_to_markdown_table(clean_rows)
            if md:
                table_bboxes.append(tbl.bbox)
                table_items.append((tbl.bbox[1], tbl.bbox[0], tbl.bbox[2], md, True))

    def not_inside_tables(obj: dict[str, Any]) -> bool:
        if "x0" not in obj or "top" not in obj:
            return True
        cx = (obj["x0"] + obj.get("x1", obj["x0"])) / 2.0
        cy = (obj["top"] + obj.get("bottom", obj["top"])) / 2.0
        for x0, top, x1, bottom in table_bboxes:
            if x0 - 1 <= cx <= x1 + 1 and top - 1 <= cy <= bottom + 1:
                return False
        return True

    fallback_items: list[tuple[float, str, bool]] = []
    try:
        filtered_page = page.filter(not_inside_tables) if table_bboxes else page
        # use_text_flow=False로 시각적 (top, x0) 순서를 유지하여 한컴 PDF 숫자 꼬임('제 조 목적 1') 방지
        words = filtered_page.extract_words(use_text_flow=False, keep_blank_chars=False) or []
        if clip_to_page:  # 펼침면 PDF에서 화면 밖에 겹쳐 있는 옆 페이지 글자 제외
            words = [w for w in words if 0 <= (w["x0"] + w["x1"]) / 2 <= page.width]
    except Exception:
        fallback_txt = _normalize_line_chars(page.extract_text() or "")
        for idx, ln in enumerate(fallback_txt.splitlines()):
            ln = ln.strip()
            if ln:
                fallback_items.append((float(idx), ln, False))
        words = []

    gutters = _detect_column_gutters(words, float(page.width), table_bboxes) if words else []
    if gutters:
        blocks.extend(_order_multicolumn_page(words, table_items, gutters, float(page.width)))
    else:
        page_items: list[tuple[float, str, bool]] = [
            (top, text, is_tbl) for top, _, _, text, is_tbl in table_items
        ]
        page_items.extend(fallback_items)
        for top, line_str in _words_to_lines(words):
            page_items.append((top, line_str, False))
        page_items.sort(key=lambda item: item[0])
        for _, text, is_tbl in page_items:
            blocks.append((text, is_tbl))
    return blocks


def extract_blocks_from_pdf(pdf_path: Path) -> list[tuple[str, bool]]:
    """PDF 파일에서 표와 일반 텍스트를 시각적 (y, x) 읽기 순서대로 추출합니다."""
    # 스캔 이미지 PDF 또는 본문 이미지·윤곽선 PDF는 db/ocr_cache(SHA-256 매칭) 우선 사용 (CI/Linux 호환)
    cache_file = find_ocr_cache_file(pdf_path)
    if cache_file is not None:
        cached_lines = [
            _normalize_line_chars(ln).strip()
            for ln in cache_file.read_text(encoding="utf-8").splitlines()
        ]
        cached_blocks = [
            (ln, False)
            for ln in cached_lines
            if ln and not re.fullmatch(r"[-–—\s]*\d+[-–—\s]*", ln)
        ]
        if cached_blocks:
            return cached_blocks

    try:
        with pdfplumber.open(pdf_path) as pdf:
            # 조항 표지가 있는 규정집은 드물어, 큰 글자 수집과 본문 추출을 한 번에 마치고 표지가 확인될 때만 다시 읽음
            per_page: list[list[tuple[str, bool]]] = []
            big_text: dict[int, str] | None = {}
            for page_index, page in _iter_pages_releasing_cache(pdf.pages):
                if big_text is not None:
                    try:
                        if text := _large_text(page, 40):
                            big_text[page_index] = text
                    except Exception:  # 일부 손상 페이지 때문에 기존 추출 경로까지 막히지 않도록 함
                        big_text = None
                per_page.append(_extract_page_blocks(page, clip_to_page=False))
            try:
                headings = _find_title_page_headings(pdf.pages, big_text) if big_text else {}
            except Exception:
                headings = {}
            if headings:
                for page_index, page in _iter_pages_releasing_cache(pdf.pages):
                    if page_index in headings:
                        num, title = headings[page_index]
                        per_page[page_index] = [(f"{HEADING_MARK}{num}{HEADING_SEP}{title}", False)]
                    else:
                        per_page[page_index] = _extract_page_blocks(page, clip_to_page=True)
            blocks = [blk for page_blocks in per_page for blk in page_blocks]
    except Exception:
        return _extract_blocks_via_pdfkit(pdf_path)

    # pdfminer 폰트 매핑 깨짐((cid:12345))이 5건 이상 발생하면 macOS PDFKit으로 폴백 (R06)
    cid_hits = sum(text.count("(cid:") for text, _ in blocks)
    if cid_hits >= MAX_GARBLED_CHARS:
        try:
            pdfkit_blocks = _extract_blocks_via_pdfkit(pdf_path)
            if pdfkit_blocks:
                return pdfkit_blocks
        except Exception:
            pass

    return blocks


_HTML_BLOCK_TAGS = frozenset(
    {"p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "dt", "dd", "pre", "blockquote", "section", "article"}
)


def _extract_table_from_html_elem(table_tag: Tag) -> tuple[str, bool]:
    """HTML <table> 요소를 병합 셀(colspan/rowspan)을 보존해 Markdown 표로 변환합니다."""
    grid: dict[tuple[int, int], str] = {}
    max_row = 0
    max_col = 0

    tr_list = table_tag.find_all("tr")
    for r_idx, tr in enumerate(tr_list):
        if tr.find_parent("table") is not table_tag:
            continue
        c_cursor = 0
        for cell in tr.find_all(["th", "td"], recursive=False):
            while (r_idx, c_cursor) in grid:
                c_cursor += 1
            try:
                col_span = max(1, int(cell.get("colspan") or 1))
            except (ValueError, TypeError):
                col_span = 1
            try:
                row_span = max(1, int(cell.get("rowspan") or 1))
            except (ValueError, TypeError):
                row_span = 1

            for br in cell.find_all("br"):
                br.replace_with("\n")
            cell_text = _normalize_line_chars(cell.get_text("", strip=False)).strip()
            for dr in range(row_span):
                for dc in range(col_span):
                    grid[(r_idx + dr, c_cursor + dc)] = cell_text if (dr == 0 and dc == 0) else ""
                    max_row = max(max_row, r_idx + dr + 1)
                    max_col = max(max_col, c_cursor + dc + 1)
            c_cursor += col_span

    if max_row == 0 or max_col == 0:
        return "", False
    if max_row == 1:
        parts = [
            re.sub(r"[ \t]+", " ", grid.get((0, c), "")).strip()
            for c in range(max_col)
            if grid.get((0, c), "").strip()
        ]
        return " ".join(parts), False
    if max_col == 1:
        parts = [
            re.sub(r"[ \t]+", " ", grid.get((r, 0), "")).strip()
            for r in range(max_row)
            if grid.get((r, 0), "").strip()
        ]
        return "\n".join(parts), False

    non_empty_cells = [
        grid.get((r, c), "").strip()
        for r in range(max_row)
        for c in range(max_col)
        if grid.get((r, c), "").strip()
    ]
    if len(non_empty_cells) == 1:
        lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in non_empty_cells[0].splitlines() if ln.strip()]
        return "\n".join(lines), False

    matrix = [[grid.get((r, c), "") for c in range(max_col)] for r in range(max_row)]
    return rows_to_markdown_table(matrix), True


_HTML_CHROME_ID_CLASS_RE = re.compile(
    r"(?:^|[\s_-])(sh_hd|top_nav|gnb|lnb|snb|sh_ft|footer|header|quick_menu|sitemap|breadcrumb|location)(?:$|[\s_-])",
    re.IGNORECASE,
)


# 브라우저에서는 '제13조'로 보이지만 HTML 원문에는 '제⏎13⏎조'로 줄이 나뉜 조항 번호
_RE_HTML_SPLIT_ARTICLE_NUM = re.compile(r"제(?=[^\S\n]*\n|[^\S\n]*\d+[^\S\n]*\n)\s*(\d+)\s*조")


def extract_blocks_from_html(html_path: Path) -> list[tuple[str, bool]]:
    """규정관리시스템 및 시·도 단체 HTML 파일에서 웹 껍데기를 제거하고 본문 문단·표를 추출합니다."""
    raw_bytes = html_path.read_bytes()
    html_text = ""
    for enc in ("utf-8", "cp949", "euc-kr"):
        try:
            html_text = raw_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not html_text:
        html_text = raw_bytes.decode("utf-8", errors="replace")

    soup = BeautifulSoup(html_text, "html.parser")
    for tag in soup.find_all(["script", "style", "noscript", "head", "title", "caption", "header", "nav", "footer", "aside"]):
        tag.decompose()
    for tag in list(soup.find_all(True)):
        if tag.attrs is None:
            continue
        classes = " ".join(tag.get("class") or []).lower()
        el_id = str(tag.get("id") or "").lower()
        style = (tag.get("style") or "").replace(" ", "").lower()
        if (
            any(k in classes for k in ("blind", "skip", "sr-only"))
            or "display:none" in style
            or _HTML_CHROME_ID_CLASS_RE.search(el_id)
            or _HTML_CHROME_ID_CLASS_RE.search(classes)
        ):
            tag.decompose()

    # 일반 홈페이지 HTML은 본문 컨테이너(.cont_wrap, #sh_content, main, article)를 우선 선택
    root = soup.body or soup
    for selector in (".cont_wrap", "#sh_content", "main", "article"):
        cand = root.select_one(selector)
        if cand is not None and len(cand.get_text(strip=True)) >= 300:
            root = cand
            break

    blocks: list[tuple[str, bool]] = []
    inline_buf: list[str] = []

    def flush_inline() -> None:
        if not inline_buf:
            return
        joined = _RE_HTML_SPLIT_ARTICLE_NUM.sub(r"제\1조", _normalize_line_chars("".join(inline_buf)))
        for raw_ln in joined.splitlines():
            ln = re.sub(r"[ \t]+", " ", raw_ln).strip()
            if not ln or ln.lower().startswith("oncontextmenu"):
                continue
            blocks.append((ln, False))
        inline_buf.clear()

    def walk(node: Any) -> None:
        if isinstance(node, _IGNORED_BS4_NODES):
            return
        if isinstance(node, NavigableString):
            text = str(node)
            if text:
                inline_buf.append(text)
            return
        if not isinstance(node, Tag):
            return
        name = (node.name or "").lower()
        if name == "br":
            inline_buf.append("\n")
            return
        if name == "table":
            flush_inline()
            tbl_text, is_tbl = _extract_table_from_html_elem(node)
            if tbl_text:
                if is_tbl:
                    blocks.append((tbl_text, True))
                else:
                    for ln in tbl_text.splitlines():
                        if ln.strip():
                            blocks.append((ln.strip(), False))
            return
        if name in _HTML_BLOCK_TAGS:
            flush_inline()
            for child in node.children:
                walk(child)
            flush_inline()
            return
        for child in node.children:
            walk(child)

    walk(root)
    flush_inline()
    return blocks


# 조항/별표/장/부칙 및 국제연맹·경기규칙 정규식
RE_CHAPTER = re.compile(
    r"^(?:제\s*\d+\s*장(?:\s+.*)?|(?:CHAPTER|PART|BOOK)\s+[0-9IVX]+(?:\b.*)?|RULE\s+(?:ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE|TEN)\b.*)$",
    re.IGNORECASE,
)
RE_CHAPTER_ADDENDUM = re.compile(r"부\s*칙(?:\s*[<(（].*[>)）])?$")
RE_ARTICLE = re.compile(
    r"^(제\s*\d+\s*조(?:\s*의\s*\d+)?)(?:\s*(?:\(([^()]*(?:\([^()]*\)[^()]*)*)\)|\[([^\]]+)\]|<([^>]+)>|:\s*([^①②③\n]{1,30})))?(.*)$"
)
# 본문 참조 오탐 방지: 제O조 뒤에 공백 없이 조사/어미가 붙으면 본문 참조로 판정
RE_ARTICLE_REF_SUFFIX = re.compile(
    r"^(?:에|의|를|을|과|와|은|는|이|가|로|으로|부터|까지|(?:항|호|목)(?![가-힣])|내지|및|또는|"
    r"규정(?![가-힣])|관련\b|참조\b|제\s*\d+\s*(?:항|호|목)|"
    r"[A-Za-z](?:\s*,\s*[A-Za-z])*\s*항|"
    r"\d+\s*[~～\-]\s*\d+\s*(?:항|호|목)|"
    r"\d+\s*(?:항|호|목)(?:에|의|을|를|은|는|이|가|과|와|부터|까지|및|또는|따라|\s*(?:제?\d+\s*(?:호|목)|각\s*호|및|또는|참조|관련))|"
    r"~|-|,|\.|;|\)|\]|）|】|」|』|>|〉|»|\"|'|’|”)"
)
# 공백 뒤에 이어지는 경우: '제12조 이 규정에서...' 같은 무제목 조항 본문은 살리고, 명백한 참조 패턴과 띄어쓴 단독 조사('제53조 의 규정에')를 제외 (R02/R01/R03)
RE_ARTICLE_SPACED_REF_SUFFIX = re.compile(
    r"^(?:(?:항|호|목)(?![가-힣])|내지\b|및\b|또는\b|참조\b|"
    r"(?:의(?!\s*\d)|을|를|은|는|과|와|으로|로|에서|에서는|에서도|에게|부터|까지|까지는|까지도|"
    r"에(?:는|도|만|서|게)?|가(?!\.)|로서|로서의|으로써|로부터)(?=\s+\S|[.,])|"
    r"관련(?:\s*(?:조항|규정|법령|조문)?\s*(?:에|을|를|은|는|참조)|$)|"
    r"제\s*\d+\s*(?:항|호|목)|"
    r"[①-⑳ⓛ]\s*항(?:에|의|을|를|은|는|이|가|과|와|부터|까지|(?![가-힣]))|"
    r"규정(?:에\s*(?:따라|의거|의하)|에서\s*정하)|"
    r"중\s*[“\"「『'‘]|"
    r"에\s*(?:따라|의거|의하|근거|관한|대한)|"
    r"[A-Za-z](?:\s*,\s*[A-Za-z])*\s*항|"
    r"\d+\s*[~～\-]\s*\d+\s*(?:항|호|목)|"
    r"\d+\s*(?:항|호|목)(?:에|의|을|를|은|는|이|가|과|와|부터|까지|및|또는|따라|\s*(?:제?\d+\s*(?:호|목)|각\s*호|및|또는|참조|관련))|"
    r"~|-|,|\.|;|\)|\]|）|】|」|』|>|〉|»|\"|'|’|”)"
)
# 괄호 제목 직후 공백 없이 한국어 조사/닫힘 괄호/제N항·호·목이 이어지면 본문 인용(예: '제31조(지정)에 따라', '제11조(의무)제1항')
RE_TITLE_PARTICLE_SUFFIX = re.compile(
    r"^(?:에|의|를|을|과|와|은|는|로|으로|부터|까지|항|호|목|내지|및|또는|규정|"
    r"제\s*\d+\s*(?:항|호|목)|"
    r"~|-|,|\.|;|\)|\]|）|】|」|』|>|〉|»|\"|'|’|”)"
)
# 괄호 제목 뒤 공백을 두고 접속사·단독 조사·'등과/등에'·항 인용이 이어지는 본문 인용(예: '제31조(징계) 또는 ...', '제27조(심판배정) 등과 관련한')
RE_TITLE_SPACED_REF_SUFFIX = re.compile(
    r"^(?:(?:또는|및)(?![가-힣])|"
    r"(?:의(?!\s*\d)|을|를|은|는|과|와|으로|로|에서|에서는|에서도|에게|부터|까지|까지는|까지도|"
    r"에(?:는|도|만|서|게)?|가(?!\.)|로서|로서의|으로써|로부터)(?=\s+\S|[.,])|"
    r"등(?:과|에|의|을|를|은|는|으로|로)(?=\s+\S|[.,]|$)|"
    r"제\s*\d+\s*(?:항|호|목)(?:에\s*(?:따라|의한|의거|규정)|\s*(?:및|또는|부터|까지))|"
    r"[①-⑳ⓛ]\s*항(?:에|의|을|를|은|는|이|가|과|와|부터|까지|(?![가-힣])))"
)
# 단독 조항번호 줄('제37조') 직후 다음 줄이 조사·항 인용으로 이어지면 본문 인용의 줄바꿈(R01)
RE_BARE_KO_ARTICLE_NUM = re.compile(r"^제\s*\d+\s*조(?:\s*의\s*\d+)?$")
RE_NEXTLINE_ARTICLE_REF_CONT = re.compile(
    r"^(?:(?:에|의|를|을|과|와|은|는|로|으로|부터|까지)(?:따라|의거|의하|근거|관한|대한|\s|$)|"
    r"(?:또는|및|내지)(?![가-힣])|"
    r"제\s*\d+\s*(?:항|호|목)(?:에|의|을|를|은|는|이|가|과|와|부터|까지|\s*(?:및|또는|규정|에\s*따라|에\s*의))|"
    r"[①-⑳ⓛ]\s*항(?:에|의|을|를|은|는|이|가|과|와|부터|까지|(?![가-힣]))|"
    r"규정(?:에\s*(?:따라|의거|의하)|에서\s*정하)|"
    r"중\s*[“\"「『'‘])"
)
RE_TOC_LINE = re.compile(r"(?:(?:\.\s*){3,}\s*\d+|(?:…{2,}|·{3,})\.?\s*\d*)\s*$")
RE_TOC_LEADER_PREFIX = re.compile(r"^(?:…{3,}|·{4,}|\.{4,})(?:\s*(?:[tom]\.\d+|\d+))?\s*$")
RE_TOC_PLAIN_PAGE = re.compile(r"(?:[A-Za-z가-힣\)）\]]\s+|/\s*)(\d{1,3})\s*$")
_OCR_TOC_NOISE_CHARS = frozenset("ecsrinvtoas.:,·…-_")
_RE_OCR_TOC_DOTS_TAIL = re.compile(r"(?:\.{3,}|…{2,}|·{3,})[A-Za-z0-9\.\s:·…\-_]{0,120}$")
_RE_OCR_TOC_QUAD_REPEAT = re.compile(r"([ecsrnvi\.])\1{3,}")
_RE_OCR_TOC_REPEAT_PAIR = re.compile(r"([ecsrnv])\1{2,}|(?:ce|ec|es|se){2,}")
_OCR_TOC_SHORT_NOISE = frozenset(
    {"c", "ce", "cc", "cs", "sc", "se", "es", "ee", "ss", "wi", "vi", "vo", "vse", "ve", "wo", "nse", "enc", "cnc", "vce", "vec", "nee"}
)


def _is_ocr_garbled_toc_line(line: str) -> bool:
    """OCR이 목차 점선 리더와 쪽번호를 영문자 반복 노이즈(예: 'sessssscerseses... L4O')로 오인식한 줄인지 판정합니다."""
    s = line.strip()
    if len(s) < 18:
        return False
    m_dots = _RE_OCR_TOC_DOTS_TAIL.search(s)
    if m_dots:
        tail_tokens = m_dots.group(0).strip().split()
        if tail_tokens and len(tail_tokens[-1]) <= 4 and re.fullmatch(r"[0-9A-Za-z:]+", tail_tokens[-1]):
            body_part = re.sub(r"\s+", "", " ".join(tail_tokens[:-1]))
            if body_part and sum(ch.lower() in _OCR_TOC_NOISE_CHARS for ch in body_part) / len(body_part) >= 0.85:
                return True
    tokens = s.split()
    if len(tokens) < 3:
        return False
    if not (1 <= len(tokens[-1]) <= 4 and re.fullmatch(r"[0-9A-Za-z]+", tokens[-1])):
        return False
    noise_chars = 0
    has_strong_repeat = False
    for tok in reversed(tokens[:-1]):
        low = tok.lower()
        ratio = sum(ch in _OCR_TOC_NOISE_CHARS for ch in low) / len(low)
        is_noise_tok = (
            (len(low) >= 12 and ratio >= 0.85 and (len(set(low)) <= 5 or bool(_RE_OCR_TOC_QUAD_REPEAT.search(low))))
            or (len(low) >= 4 and ratio == 1.0 and bool(_RE_OCR_TOC_REPEAT_PAIR.search(low)))
            or (len(low) <= 3 and low in _OCR_TOC_SHORT_NOISE)
        )
        if is_noise_tok:
            noise_chars += len(low)
            if len(low) >= 12 and (len(set(low)) <= 5 or _RE_OCR_TOC_QUAD_REPEAT.search(low)):
                has_strong_repeat = True
        else:
            break
    return has_strong_repeat and noise_chars >= 14
RE_EN_CAPS_RULE = re.compile(r"^(\d{1,2})\.\s+([A-Z][A-Z0-9\s,&/\-()]{2,65})$")
RE_ADDENDUM_ART_TITLE = re.compile(
    r"(?:시행|경과|적용|효력|폐지|개정|유효|특례|준용|승계|임기|존속|처분|다른\s*규정|부\s*칙)"
)
RE_ADDENDUM_STRICT_TITLE = re.compile(
    r"^(?:시행(?:일|시기|일시)?|경과\s*조치|적용\s*례|효력|폐지|다른\s*규정(?:의\s*(?:폐지|개정))?|유효\s*기간|부\s*칙)$"
)
RE_ADDENDUM_ENFORCEMENT_BODY = re.compile(
    r"(?:(?:이|본)\s*(?:규정|정관|규약|규칙|세칙|지침|내규|기준|요강|요령|강령|준칙)[은는]\s*"
    r"[^\n]{0,120}(?:시행한다|효력을\s*발생한다|적용한다|폐지한다)|"
    r"시행\s*당시\s*[^\n]{0,80}(?:본다|따른다|적용한다|유지한다|효력을)|"
    r"종전(?:의)?\s*(?:규정|정관|규약|규칙|세칙|지침|내규|기준)[^\n]{0,80}(?:폐지한다|본다|따른다))"
)
RE_ADDENDUM_SPLIT_CHIK = re.compile(
    r"^칙(?:\s*[<〈\[【(（][^>〉\]】)）\n]{0,50}[>〉\]】)）]?)?$"
)
RE_NEW_REG_TITLE_CUE = re.compile(
    r"^(?!.*(?:별지\s*(?:제\s*)?\d*\s*호?\s*서식|계약서|협약서|약정서|서약서|합의서|"
    r"\(\s*(?:표준|표준안|예시|서식)\s*\)|표준\s*(?:규정|정관|규약|규칙|세칙)|요청서|신청서|계획서))"
    r"(?:별지\s*\d+(?!\s*호\s*서식)|제\s*정\s*\d{4}|전부개정\s*\d{4}|.{2,45}(?:규정|세칙|지침|내규|요강|정관|규칙|준칙)(?:\s*[/(（][^)\n]{1,25}[)）]?|\s*/\s*[^\n]{1,25})?)$"
)
RE_ANNEX_BRACKET = re.compile(r"^[\[【<〈]\s*(별\s*(?:표|첨)\s*\d*(?:\s*[-의]\s*\d+)?)\s*[\]】>〉]\s*(.*)$")
RE_ANNEX_PLAIN = re.compile(r"^(별\s*표\s*\d+(?:\s*의\s*\d+)?)\s*[:：\-]?\s*(.*)$")
RE_ANNEX_ATTACH_PLAIN = re.compile(r"^(별\s*첨\s*\d+(?:\s*[-의]\s*\d+)?)(?:\s*([<〈\[][^>〉\]\n]{1,80}[>〉\]](?:\s*,\s*[<〈\[][^>〉\]\n]{1,80}[>〉\]])*))?$")
RE_ANNEX_REF_PREFIX = re.compile(
    r"^(?:과|와|에|을|를|은|는|이|가|의|및|또는|부터|까지|참조\b|"
    r",\s*(?:\d+|[\[<〈(（]?\s*별\s*(?:표|지|첨)|제\s*\d+)|"
    r"제\s*\d+\s*[조항호목])"
)
RE_ADDENDUM = re.compile(
    r"^(?:[\-–—*·=~\s]+)?(?:(?:제정|개정|일부개정|전부개정|전면개정)\s+)?"
    r"(?:[<〈\[【「『(（]\s*)?부\s*칙(?:\s*[>〉\]】」』)）])?"
    r"(?:\s*(?:(?P<note>[<〈\[【(（][^>〉\]】)）\n]{0,50}[>〉\]】)）]?)(?P<extra>\s*[<〈\[【(（][^>〉\]】)）\n]{1,65}[>〉\]】)）])?|[\-–—*·=~\s]+))?$"
)
RE_ADDENDUM_UNCLOSED_DATE = re.compile(r"^[\s\d.\-/'년월일제개정전부일부전문시행승인공포의결호,]*$")
RE_ADDENDUM_BAD_NOTE = re.compile(r"(?:별지|서식|한다|하여야|따라|불구하고|비고)")
RE_KO_ART_NUM_ORD = re.compile(r"^제(\d+)조(?:의(\d+))?$")
RE_EN_NUM_PREFIX = re.compile(r"^Rule\s+(\d+(?:\.\d+)+)$")


def _parse_ko_article_ord(article_num: str) -> tuple[int, int] | None:
    m = RE_KO_ART_NUM_ORD.match(article_num)
    if not m:
        return None
    return int(m.group(1)), int(m.group(2) or 0)


def _parse_en_num_tuple(article_num: str) -> tuple[int, ...] | None:
    m = RE_EN_NUM_PREFIX.match(article_num)
    if not m:
        return None
    return tuple(int(p) for p in m.group(1).split("."))


def _is_header_only_ko_article_line(line: str) -> bool:
    s = _normalize_line_chars(line).strip()
    m = RE_ARTICLE.match(s)
    if not m:
        return False
    return not (m.group(6) or "").strip()


def _is_addendum_article_header(title: str, line: str, *, strict: bool = False) -> bool:
    clean_title = re.sub(r"\s+", "", title or "")
    if strict:
        if clean_title and RE_ADDENDUM_STRICT_TITLE.match(clean_title):
            return True
    else:
        if title and RE_ADDENDUM_ART_TITLE.search(title):
            return True
    return bool(RE_ADDENDUM_ENFORCEMENT_BODY.search(line))


def _is_addendum_header(line: str) -> bool:
    """대괄호·전각 꺾쇠·하이픈 장식·PDF 줄바꿈 미완결 괄호·개정태그 동반 부칙 헤더를 판별합니다 (R03)."""
    s = _normalize_line_chars(line).strip()
    if not s or len(s) > 105:
        return False
    m = RE_ADDENDUM.match(s)
    if not m:
        return False
    note = m.group("note") or ""
    extra = m.group("extra") or ""
    if note:
        if RE_ADDENDUM_BAD_NOTE.search(note):
            return False
        # 여는 괄호로 시작했는데 닫힘 기호가 없는 줄바꿈 단편('부 칙(', '부칙(2017.')은 날짜/개정 문구만 허용
        if note[-1] not in ">〉]】)）":
            inner = note[1:].strip()
            if len(inner) > 30 or not RE_ADDENDUM_UNCLOSED_DATE.match(inner):
                return False
    if extra and RE_ADDENDUM_BAD_NOTE.search(extra):
        return False
    return True

# 국제연맹(IF) 및 종목별 경기규칙 전용 헤더 정규식
# 공백이 섞인 하위번호('Article 18 .1 .1') 지원 및 문장 끝 단독 참조('Rule 28.', 'Article 13.') 차단 (R03)
RE_EN_BARE_DOT_REF = re.compile(
    r"^(?:Article|ARTICLE|Art\.|Rule|RULE|Law|LAW|Section|SECTION)\s+\d+(?:\s*[.:]\d+)*\.\s*$"
)
RE_EN_PROSE_TITLE = re.compile(
    r"^(?:If|When|Where|Unless|Before|After|During|While|Since|Although|However|Therefore|Thus|"
    r"Note\s+that|See\s+(?:also\s+)?(?:Rule|Article|Law|Section))\b.*,\s",
    re.IGNORECASE,
)
RE_EN_ARTICLE = re.compile(
    r"^(?:Article|ARTICLE|Art\.)\s+(\d+(?:\s*[.:]\d+)*)(?![A-Za-z0-9]|:\d|\.\d)(?:\s*[:.\-–]\s*|\s+|$)(.*)$"
)
RE_EN_RULE = re.compile(
    r"^(?:Rule|RULE|Law|LAW)\s+(\d+(?:\s*[.:]\d+)*)(?![A-Za-z0-9]|:\d|\.\d)(?:\s*[:.\-–]\s*|\s+|$)(.*)$"
)
RE_EN_SECTION = re.compile(
    r"^(?:Section|SECTION)\s+(\d+(?:\s*[.:]\d+)*)(?![A-Za-z0-9]|:\d|\.\d)(?:\s*[:.\-–]\s*|\s+|$)(.*)$"
)
RE_EN_DUP_LAW = re.compile(r"\b(?:LAW|Law)\s+(\d+(?:\s*[.:]\d+)*)\s+(.*)$")
RE_EN_HEADER_KEY = re.compile(
    r"^(?:(Law|Rule|Article|Section)\s+|(TR|CR|SW|OW|DV|AS|WP|GR|BL|FR)\s*)(\d+)([.:]\d+)*$"
)
RE_WA_RULE = re.compile(r"^((?:TR|CR|SW|OW|DV|AS|WP|GR|BL|FR)\s*\d+(?:\.\d+)*|D\s+\d+(?:\.\d+)*)\b\s*[:.\-–]?\s*(.*)$")
RE_FIE_RULE = re.compile(r"^([tom]\.\d+(?:\.\d+)*)(?![A-Za-z0-9./)\],;\-–])(?:\s*[:–]\s*|\s+|$)(.*)$")
RE_FIE_RANGE_ONLY = re.compile(r"^[tom]\.\d+(?:\.\d+)*\s*[–\-]\s*\d+\s*$")
RE_EN_NUM_HEADING = re.compile(r"^(\d+(?:\.\d+)+)\s+([A-Z][A-Za-z0-9\s,&/\-()]{2,70})$")
RE_EN_REF_BODY = re.compile(
    r"^(?:[)\];,\.]|of\b|in\b|to\b|and\b|or\b|is\b|are\b|shall\b|may\b|must\b|was\b|were\b|"
    r"has\b|have\b|had\b|will\b|would\b|should\b|does\b|do\b|did\b|can\b|cannot\b|"
    r"for\b|by\b|if\b|when\b|where\b|that\b|which\b|with\b|from\b|as\b|at\b|on\b|not\b|only\b|also\b|et\b|&|"
    r"above\b|below\b|under\b|applies\b|apply\b|sets\b|provides\b|states\b|requires\b|"
    r"defines\b|describes\b|explains\b|governs\b|means\b|refers\b|specifies\b|contains\b|"
    r"covers\b|deals\b|establishes\b|includes\b|lists\b|outlines\b|prohibits\b|regulates\b|relates\b)"
)


def _is_en_ref_title(title: str, *, reject_lowercase: bool = False) -> bool:
    """영문 조항 헤더 뒤 꼬리가 본문 인용·닫힘 괄호 단편인지 판별합니다."""
    if not title:
        return False
    if RE_EN_REF_BODY.match(title) or RE_EN_PROSE_TITLE.match(title):
        return True
    if title.count(")") > title.count("(") or title.count("]") > title.count("["):
        return True
    if reject_lowercase and title[0].islower():
        return True
    return False
RE_KO_RULE = re.compile(r"^(규칙\s*[A-Z]?\s*\.?\s*\d+(?:\.\d+)?)\s*(?:\(([^)]+)\)|[:.\-–]?\s*(.*))$")
RE_NUM_PAREN_TITLE = re.compile(r"^(\d+\s*\.\s*\d+)\s*\(([^)]{1,30})\)\s*$")
RE_KO_BODY_CUE = re.compile(r"(?:한다\.|하여야|할\s*수\s*있다|말한다|따른다|정한다|①|②|1\.|다만,)")
RE_KO_SENTENCE_END = re.compile(r"(?:한다|된다|있다|없다|본다|않는다|못한다|말한다|따른다|정한다|요한다|진다|같다)\.$")
RE_PAREN_SUBHEADING = re.compile(r"^\([가-힣A-Za-z0-9·ㆍ․.,\s/\-]{1,25}\)$")
RE_BACKWARD_REF_BODY = re.compile(r"^제\s*\d+\s*조(?:\s*의\s*\d+)?\s+(?:각\s*호|별표|삭제\b|\d+\s*항\b)")
RE_PARALLEL_BYLAW_ART = re.compile(r"^제\s*\d+\s*조(?:\s*의\s*\d+)?\s+(?:규칙|정관|규약|규정)\s*제\s*\d+\s*조")


def _parse_en_header_key(article_num: str) -> tuple[str, str, bool] | None:
    """영문/국제연맹 조항 번호에서 (접두어, 주번호, 최상위여부)를 추출합니다 (R03)."""
    m = RE_EN_HEADER_KEY.match(article_num.strip())
    if not m:
        return None
    prefix = m.group(1) or m.group(2)
    major = m.group(3)
    is_top_level = m.group(4) is None
    return (prefix, major, is_top_level)


def _detect_chunk_header(line: str) -> tuple[str, str, str] | None:
    """한 줄이 새 청크(article/annex/addendum)의 시작인지 판별합니다.

    Returns:
        (chunk_type, article_num, article_title) 또는 None
    """
    s = _normalize_line_chars(line).strip()
    if not s:
        return None
    if RE_TOC_LINE.search(s) or _is_ocr_garbled_toc_line(s):
        return None

    # 1. 별표·별첨 (대괄호/꺾쇠 포함 우선)
    m_ab = RE_ANNEX_BRACKET.match(s)
    if m_ab and len(s) <= 200:
        num = re.sub(r"\s+", " ", m_ab.group(1)).strip()
        title = m_ab.group(2).strip()
        if not RE_ANNEX_REF_PREFIX.match(title):
            return ("annex", f"[{num}]", title)

    m_ap = RE_ANNEX_PLAIN.match(s)
    if m_ap and len(s) <= 60:
        num = re.sub(r"\s+", " ", m_ap.group(1)).strip()
        title = m_ap.group(2).strip()
        if not RE_ANNEX_REF_PREFIX.match(title):
            return ("annex", f"[{num}]", title)

    m_at = RE_ANNEX_ATTACH_PLAIN.match(s)
    if m_at and len(s) <= 120:
        num = re.sub(r"\s+", " ", m_at.group(1)).strip()
        title = (m_at.group(2) or "").strip()
        return ("annex", f"[{num}]", title)

    # 2. 부칙
    if _is_addendum_header(s):
        return ("addendum", "부칙", s)

    # 3. 제O조 / 제O조의O (괄호·대괄호·콜론·무괄호 제목 모두 지원)
    m_art = RE_ARTICLE.match(s)
    if m_art:
        raw_num = re.sub(r"\s+", "", m_art.group(1))
        has_delimited_title = bool(m_art.group(2) or m_art.group(3) or m_art.group(4))
        title = (m_art.group(2) or m_art.group(3) or m_art.group(4) or m_art.group(5) or "").strip()
        raw_rest = m_art.group(6) or ""
        rest = raw_rest.strip()
        if title:
            if has_delimited_title and raw_rest:
                if not raw_rest[0].isspace():
                    if RE_TITLE_PARTICLE_SUFFIX.match(raw_rest):
                        return None
                elif (
                    title.count("(") == title.count(")")
                    and title.count("[") == title.count("]")
                    and title.count("（") == title.count("）")
                    and RE_TITLE_SPACED_REF_SUFFIX.match(rest)
                ):
                    return None
            return ("article", raw_num, title)
        after_num = s[len(m_art.group(1)):]
        if after_num and not after_num[0].isspace():
            if RE_ARTICLE_REF_SUFFIX.match(after_num):
                return None
        if not rest:
            return ("article", raw_num, "")
        if not RE_ARTICLE_SPACED_REF_SUFFIX.match(rest):
            m_inline = re.match(r"^([가-힣A-Za-z0-9·]{2,15})\s+(?:①|②|1\.|이\s|본\s|대한|위원회|협회|연맹)", rest)
            if m_inline:
                return ("article", raw_num, m_inline.group(1))
            return ("article", raw_num, "")

    # 4. 국제연맹(IF) 및 경기규칙 전용 헤더 (Article/Rule/Law/Section/SW/TR/FIE/N.N/규칙 N)
    if RE_EN_BARE_DOT_REF.match(s):
        return None

    m_en_art = RE_EN_ARTICLE.match(s)
    if m_en_art and len(s) <= 120:
        norm_num = re.sub(r"\s*([.:])\s*", r"\1", m_en_art.group(1))
        num = f"Article {norm_num}"
        title = m_en_art.group(2).strip()
        if (
            not RE_EN_REF_BODY.match(title)
            and not RE_EN_PROSE_TITLE.match(title)
            and title.count(")") <= title.count("(")
        ):
            return ("article", num, title[:80])

    m_en_rule = RE_EN_RULE.match(s)
    if m_en_rule and len(s) <= 120:
        prefix = "Law" if s[:3].lower() == "law" else "Rule"
        norm_num = re.sub(r"\s*([.:])\s*", r"\1", m_en_rule.group(1))
        num = f"{prefix} {norm_num}"
        title = m_en_rule.group(2).strip()
        if prefix == "Law":
            m_dup_law = RE_EN_DUP_LAW.search(title)
            if m_dup_law:
                norm_num = re.sub(r"\s*([.:])\s*", r"\1", m_dup_law.group(1))
                num = f"Law {norm_num}"
                title = m_dup_law.group(2).strip()
        if (
            not RE_EN_REF_BODY.match(title)
            and not RE_EN_PROSE_TITLE.match(title)
            and title.count(")") <= title.count("(")
        ):
            return ("article", num, title[:80])

    m_en_sec = RE_EN_SECTION.match(s)
    if m_en_sec and len(s) <= 120:
        norm_num = re.sub(r"\s*([.:])\s*", r"\1", m_en_sec.group(1))
        num = f"Section {norm_num}"
        title = m_en_sec.group(2).strip()
        if not RE_EN_REF_BODY.match(title) and not RE_EN_PROSE_TITLE.match(title):
            return ("article", num, title[:80])

    m_wa = RE_WA_RULE.match(s)
    if m_wa and len(s) <= 120:
        num = re.sub(r"\s+", " ", m_wa.group(1)).strip()
        if re.match(r"^(?:TR|CR)\s+\d+", num):
            num = num.replace(" ", "")
        title = m_wa.group(2).strip()
        if not _is_en_ref_title(title):
            return ("article", num, title[:80])

    if not RE_FIE_RANGE_ONLY.match(s):
        m_fie = RE_FIE_RULE.match(s)
        if m_fie and len(s) <= 180:
            fie_title = m_fie.group(2).strip()
            if not _is_en_ref_title(fie_title, reject_lowercase=True):
                return ("article", m_fie.group(1), fie_title[:60])

    m_en_num = RE_EN_NUM_HEADING.match(s)
    if m_en_num and not s.endswith("."):
        title = m_en_num.group(2).strip()
        if not re.search(r"\s\d{1,3}$", title) and len(title.split()) <= 10:
            return ("article", f"Rule {m_en_num.group(1)}", title[:80])

    m_ko_rule = RE_KO_RULE.match(s)
    if m_ko_rule and len(s) <= 100:
        num = re.sub(r"\s+", " ", m_ko_rule.group(1)).strip()
        title = (m_ko_rule.group(2) or m_ko_rule.group(3) or "").strip()
        if not re.match(r"^(?:에|의|을|를|과|와|은|는|이|가)", title):
            return ("article", num, title[:60])

    m_np = RE_NUM_PAREN_TITLE.match(s)
    if m_np:
        num = re.sub(r"\s+", "", m_np.group(1))
        return ("article", f"규정 {num}", m_np.group(2).strip())

    return None


_RE_DOUBLE_PAREN_TITLE = re.compile(r"^(제\s*\d+\s*조(?:\s*의\s*\d+)?\s*\([^()\n]{1,60}\))\)(?=\s*$|\s+[①가-힣A-Za-z0-9])(.*)$")


def _detect_double_paren_header(line: str, prev_ord: tuple[int, int] | None) -> tuple[str, str, str] | None:
    """'제4조(위원회의 설치))'처럼 닫는 괄호가 하나 더 찍힌 오타 제목을 직전 조항의 다음 번호일 때만 인정합니다."""
    if prev_ord is None:
        return None
    m = _RE_DOUBLE_PAREN_TITLE.match(_normalize_line_chars(line).strip())
    if not m or RE_TITLE_SPACED_REF_SUFFIX.match(m.group(2).strip()):
        return None
    header = _detect_chunk_header(m.group(1))
    if header is None or _parse_ko_article_ord(header[1]) != (prev_ord[0] + 1, 0):
        return None
    return header


def _is_toc_gap_line(ln: str) -> bool:
    """목차 항목 사이에 끼어 있는 짧은 하위항목·장제목·쪽번호·구분선·머리글 줄인지 판정합니다."""
    if re.fullmatch(r"[\s_\-=—–·.*]+", ln):
        return True
    # 긴 점선 목차 구분줄(예: ISU 'B. Tracks and Venue ........ 9' 158자)은 길이 상한보다 먼저 허용 (R03)
    if RE_TOC_LINE.search(ln) or _is_ocr_garbled_toc_line(ln) or RE_TOC_LEADER_PREFIX.match(ln):
        return True
    if len(ln) > 110:
        return False
    if RE_TOC_PLAIN_PAGE.search(ln):
        return True
    if RE_CHAPTER.match(ln):
        return True
    # 본문 문장(마침표로 끝나는 긴 서술문)은 목차 보조줄로 보지 않음
    if len(ln) > 75 and ln.endswith("."):
        return False
    return True


def _scan_toc_and_promoted_rules(
    blocks: list[tuple[str, bool]],
) -> tuple[set[tuple[int, int]], dict[tuple[int, int], tuple[str, str, str]]]:
    """점선·줄바꿈·혼합·무쪽번호 목차 줄을 식별해 청크 오분리를 막고, 대응 본문 Rule 헤더를 찾습니다."""
    flat: list[tuple[int, int, str]] = []
    for bi, (block_text, is_table) in enumerate(blocks):
        if is_table:
            continue
        for li, raw_line in enumerate(block_text.split("\n")):
            ln = _normalize_line_chars(raw_line).strip()
            if ln:
                flat.append((bi, li, ln))

    # 모든 줄의 헤더 판정을 1회 선계산
    flat_hdrs: list[tuple[str, str, str] | None] = [_detect_chunk_header(ln) for _, _, ln in flat]

    toc_positions: set[tuple[int, int]] = set()
    has_rule_toc = False
    last_toc_flat_idx = -1

    # Pass 0: 2~3줄 줄바꿈 점선 목차 탐지 (FIK·WADA·FIG·FIE·KADA 등) (R03)
    for idx, (bi, li, ln) in enumerate(flat):
        hdr = flat_hdrs[idx]
        if not hdr or hdr[0] not in ("article", "annex"):
            continue
        if len(ln) > 130 or RE_KO_BODY_CUE.search(ln):
            continue
        if re.search(r"구비서류|지원서|신청서|서약서", ln):
            continue
        for off in (1, 2):
            if idx + off >= len(flat):
                break
            if off == 2:
                mid_ln = flat[idx + 1][2]
                if flat_hdrs[idx + 1] is not None or len(mid_ln) > 110 or RE_KO_BODY_CUE.search(mid_ln):
                    break
            nxt = flat[idx + off][2]
            if RE_TOC_LINE.search(nxt) or RE_TOC_LEADER_PREFIX.match(nxt):
                toc_positions.add((bi, li))
                last_toc_flat_idx = max(last_toc_flat_idx, idx)
                break

    # Pass 1: 말미 쪽번호(또는 '/ N')·혼합 점선·2줄 줄바꿈 쪽번호 목차 군집 탐지 (하위항목 최대 25줄 끼임 허용)
    cand_indices: list[int] = []
    cand_is_rule: dict[int, bool] = {}
    for idx, (bi, li, ln) in enumerate(flat):
        if RE_TOC_LINE.search(ln) or _is_ocr_garbled_toc_line(ln) or (bi, li) in toc_positions:
            cand_indices.append(idx)
            hdr = flat_hdrs[idx]
            cand_is_rule[idx] = bool(hdr and hdr[1].startswith("Rule "))
            continue
        if len(ln) > 120:
            continue
        hdr = flat_hdrs[idx]
        if not hdr or hdr[0] not in ("article", "annex"):
            continue
        has_plain_page = bool(RE_TOC_PLAIN_PAGE.search(ln))
        has_wrapped_page = (
            not has_plain_page
            and not ln.endswith(".")
            and idx + 1 < len(flat)
            and flat_hdrs[idx + 1] is None
            and len(flat[idx + 1][2]) <= 120
            and bool(RE_TOC_PLAIN_PAGE.search(flat[idx + 1][2]))
        )
        if has_plain_page or has_wrapped_page:
            cand_indices.append(idx)
            cand_is_rule[idx] = hdr[1].startswith("Rule ")

    i = 0
    while i < len(cand_indices):
        run = [cand_indices[i]]
        j = i + 1
        while j < len(cand_indices):
            prev_idx = run[-1]
            curr_idx = cand_indices[j]
            gap = curr_idx - prev_idx - 1
            if gap <= 25 and all(_is_toc_gap_line(flat[k][2]) for k in range(prev_idx + 1, curr_idx)):
                run.append(curr_idx)
                j += 1
            else:
                break
        if len(run) >= 3:
            for r_idx in run:
                bi, li, _ = flat[r_idx]
                toc_positions.add((bi, li))
                if cand_is_rule.get(r_idx):
                    has_rule_toc = True
                last_toc_flat_idx = max(last_toc_flat_idx, r_idx)
            # 군집 내부 사이에 끼인 하위 Rule/조항 헤더도 목차로 함께 표시
            for mid_idx in range(run[0] + 1, run[-1]):
                mh = flat_hdrs[mid_idx]
                if mh and mh[0] in ("article", "annex") and len(flat[mid_idx][2]) <= 120:
                    bi, li, _ = flat[mid_idx]
                    toc_positions.add((bi, li))
                    last_toc_flat_idx = max(last_toc_flat_idx, mid_idx)
        i = j

    # Pass 2: 점선·쪽번호가 모두 없는 목차 군집 탐지 (본문 뒤쪽에서 동일 조항 번호가 실제 본문과 함께 재등장할 때만)
    all_hdr_positions: list[int] = [idx for idx, hdr in enumerate(flat_hdrs) if hdr is not None]
    next_any_hdr: dict[int, int] = {}
    for pos_i, h_idx in enumerate(all_hdr_positions):
        next_any_hdr[h_idx] = all_hdr_positions[pos_i + 1] if pos_i + 1 < len(all_hdr_positions) else len(flat)

    art_positions: list[int] = [
        idx for idx, hdr in enumerate(flat_hdrs)
        if hdr and hdr[0] == "article" and (flat[idx][0], flat[idx][1]) not in toc_positions
    ]
    # 각 조항 헤더가 가진 본문 길이(다음 헤더까지의 글자 수·본문 단서) 산출
    substantive_later_idx: dict[str, int] = {}
    bodyless_indices: list[int] = []
    for f_idx in art_positions:
        hdr = flat_hdrs[f_idx]
        assert hdr is not None
        num = hdr[1]
        ln = flat[f_idx][2]
        next_f_idx = next_any_hdr.get(f_idx, len(flat))
        span_body = [flat[k][2] for k in range(f_idx + 1, min(next_f_idx, f_idx + 12))]
        total_len = len(ln) + sum(len(s) for s in span_body)
        # OCR 목차 페이지 경계(머리글/로고/절 제목만 5~7줄 끼임)는 본문 단서가 없으므로 bodyless로 유지 (R03)
        only_short_meta = (
            len(span_body) <= 7
            and all(
                len(s) <= 55
                and not RE_KO_BODY_CUE.search(s)
                and not (len(s) >= 25 and s.endswith((".", "다")))
                for s in span_body
            )
        )
        has_sentence_body = bool(RE_KO_SENTENCE_END.search(ln)) or any(
            RE_KO_SENTENCE_END.search(s) for s in span_body
        )
        has_body_lines = bool(span_body) and (has_sentence_body or (total_len >= 65 and not only_short_meta))
        has_inline_body = len(ln) >= 65 or bool(RE_KO_BODY_CUE.search(ln)) or bool(RE_KO_SENTENCE_END.search(ln))
        if has_body_lines or has_inline_body:
            substantive_later_idx[num] = max(substantive_later_idx.get(num, -1), f_idx)
        elif len(ln) <= 65 and not RE_KO_BODY_CUE.search(ln) and not has_sentence_body:
            bodyless_indices.append(f_idx)

    # 뒤쪽에 실재하는 부칙 위치 사전 수집 (목차 말미 '부칙' 1줄 오분리 방지)
    addendum_indices = [idx for idx, hdr in enumerate(flat_hdrs) if hdr and hdr[0] == "addendum"]

    # 연속된 본문 없는 조항 헤더 3개 이상 군집 중 과반수(최소 2개)가 뒤쪽 본문에 실재하면 목차로 확정
    bi_ptr = 0
    while bi_ptr < len(bodyless_indices):
        run = [bodyless_indices[bi_ptr]]
        bj = bi_ptr + 1
        while bj < len(bodyless_indices):
            prev_idx = run[-1]
            curr_idx = bodyless_indices[bj]
            gap = curr_idx - prev_idx - 1
            if gap <= 8 and all(
                len(flat[k][2]) <= 65 and not RE_KO_BODY_CUE.search(flat[k][2])
                for k in range(prev_idx + 1, curr_idx)
            ):
                run.append(curr_idx)
                bj += 1
            else:
                break
        if len(run) >= 3:
            run_nums = [flat_hdrs[r_idx][1] for r_idx in run if flat_hdrs[r_idx]]
            later_hits = sum(
                1 for r_idx in run
                if flat_hdrs[r_idx] and substantive_later_idx.get(flat_hdrs[r_idx][1], -1) > r_idx
            )
            if later_hits >= 2 and later_hits >= len(run_nums) * 0.5:
                for r_idx in run:
                    b_i, l_i, _ = flat[r_idx]
                    toc_positions.add((b_i, l_i))
                    last_toc_flat_idx = max(last_toc_flat_idx, r_idx)
                # 목차 군집 직후(3줄 이내) 따라오는 '부칙' 항목도 뒤쪽에 실제 부칙이 있으면 목차로 흡수
                for tail_idx in range(run[-1] + 1, min(len(flat), run[-1] + 4)):
                    th = flat_hdrs[tail_idx]
                    if th and th[0] == "addendum" and any(a_idx > tail_idx + 5 for a_idx in addendum_indices):
                        b_i, l_i, _ = flat[tail_idx]
                        toc_positions.add((b_i, l_i))
                        last_toc_flat_idx = max(last_toc_flat_idx, tail_idx)
        bi_ptr = bj

    promoted_rules: dict[tuple[int, int], tuple[str, str, str]] = {}
    if has_rule_toc and last_toc_flat_idx >= 0:
        seq: list[tuple[int, int, int, str]] = []
        expected_min = 1
        for idx in range(last_toc_flat_idx + 1, len(flat)):
            bi, li, ln = flat[idx]
            if len(seq) >= 5 and re.match(r"^APPENDIX\b", ln, re.IGNORECASE):
                break
            m = RE_EN_CAPS_RULE.match(ln)
            if not m:
                continue
            n = int(m.group(1))
            title = m.group(2).strip()
            if not seq:
                if n == 1:
                    seq.append((bi, li, n, title))
                    expected_min = 2
            else:
                if n < seq[-1][2] and len(seq) >= 5:
                    break
                if expected_min <= n <= seq[-1][2] + 2:
                    seq.append((bi, li, n, title))
                    expected_min = n + 1
        if len(seq) >= 5:
            for bi, li, n, title in seq:
                promoted_rules[(bi, li)] = ("article", f"Rule {n}", title[:80])

    return toc_positions, promoted_rules


RE_ATTACHED_FORM_HEADING = re.compile(
    r"^(?:[\[<〈(（])?별지(?:제)?\d*(?:호(?:의\d+)?)?서식(?![에의를을은는과와으로로이가])"
)
RE_ATTACHED_FORM_PARTY_DEF = re.compile(
    r"(?:(?:위[·ㆍ․.]?수탁계약|근로계약|본계약|본합의|본협약)\(?이하[“\"'‘『「]?(?:본계약|계약|갑|을|근로자|수탁자|위탁자|사업주)|"
    r"이하[“\"'‘『「]?(?:갑|을|사업주|근로자|사용자|위탁자|수탁자|계약상대자)[”\"'’』」]?(?:이)?라(?:한다|칭한다)|"
    r"갑과을은|사용자\(갑\)|근로자\(을\)|위탁자\(갑\)|수탁자\(을\))"
)
RE_ATTACHED_FORM_TITLE_COMPACT = re.compile(
    r"^(?:[\[<〈(（][^\]>〉)）]{1,20}[\]>〉)）])?"
    r"[가-힣A-Za-z0-9·ㆍ․.\-/()]{0,28}(?:계약서|협약서|약정서|서약서|합의서)(?:\([^)]{1,12}\))?$"
)
RE_ATTACHED_FORM_TEMPLATE_TITLE = re.compile(
    r"^(?:[\[<〈(（][^\]>〉)）]{1,20}[\]>〉)）])?"
    r"[가-힣A-Za-z0-9·ㆍ․.\-/()]{0,28}(?:규정|정관|규약|세칙|지침|내규|규칙)\(\s*(?:표준|표준안|예시|서식)\s*\)$"
)
RE_ATTACHED_FORM_ARTICLE_LINE = re.compile(
    r"(?:본\s*계약(?:서)?[은는의에를]|이\s*계약(?:서)?[은는의에를]|"
    r"본\s*합의(?:서)?[은는의에를]|본\s*협약(?:서)?[은는의에를]|"
    r"[“\"'‘](?:갑|을|근로자|사업주|수탁자|위탁자)[”\"'’])"
)
RE_COMPARISON_TABLE_HEADER = re.compile(
    r"^(?:(?:[\[<〈(（][^\]>〉)）]{0,20}[\]>〉)）])?"
    r"(?:[가-힣A-Za-z0-9·ㆍ․.\-/()]{0,24})?"
    r"(?:신[·ㆍ․.•\-]?구(?:조문)?(?:대비표|대조표|비교표)|개정조문(?:대비표|대조표))(?:\([^)]{1,12}\))?|"
    r"현행(?:규정)?(?:개정(?:안|\(안\))?|변경(?:안|\(안\))?)(?:비고|개정사유|사유)?|"
    r"개정전개정후(?:비고|개정사유|사유)?)$"
)
RE_COMPARISON_STUB_MARKER = re.compile(
    r"(?:[\"“”'‘’]\s*(?:생략|현행과\s*같음)\s*[\"“”'‘’]|현행과\s*같음)"
)
RE_REAL_REG_BODY_CUE = re.compile(
    r"(?:이|본)\s*(?:규정|정관|규약|규칙|세칙|지침|내규|요강|요령|강령|준칙)[은는]"
)
RE_COMPENDIUM_REG_BODY_CUE = re.compile(
    r"(?:(?:이|본)\s*(?:[가-힣A-Za-z0-9·ㆍ\s]{0,24})?(?:규정|정관|규약|규칙|세칙|지침|내규|요강|요령|강령|준칙)[은는]|"
    r"(?:정관|규약|규정|내규)\s*제?\s*\d+\s*조[^\n]{0,30}(?:따라|의거|근거)|"
    r"본\s*위원회[은는])"
)
RE_COMPENDIUM_TITLE_LINE = re.compile(
    r"^(?!.*(?:별지\s*(?:제\s*)?\d*\s*호?\s*서식|계약서|협약서|약정서|서약서|합의서|"
    r"\(\s*(?:표준|표준안|예시|서식)\s*\)|표준\s*(?:규정|정관|규약|규칙|세칙)|"
    r"요청서|신청서|계획서|○○|○\s*○|〇〇|0000|제\s*\d+\s*조|한다\.|따른다\.|의한다\.))"
    r"(?:\d{1,2}\.\s*)?[가-힣A-Za-z0-9·ㆍ․\s/\-()]{2,50}(?:규정|세칙|지침|내규|요강|정관|규칙|준칙)"
    r"(?:\s*[/(（][^)\n]{1,20}[)）]?)?$"
)
_RE_BLANK_TEMPLATE_CUE = re.compile(
    r"(?:0000|○○|○\s*○|〇〇|\(\s*표준(?:안)?\s*\)|표준\s*(?:규정|정관|규약)|"
    r"\(\s*\)\s*[가-힣]{1,10}대회|20\s+년\s+월\s+일|……)"
)
_RE_CONTRACT_GUARD = re.compile(
    r"(?:계약서|협약서|약정서|서약서|합의서|본\s*계약|이\s*계약|"
    r"[“\"'‘](?:갑|을)[”\"'’]|갑과\s*을|위\s*임\s*일\s*반\s*조\s*건)"
)
_RE_FORM_AFTER_TITLE_GUARD = re.compile(
    r"(?:별지\s*(?:제\s*)?\d*\s*호?\s*서식|귀\s*중|\(\s*서\s*명\s*\)|\(\s*인\s*\)|210mm\s*[×xX*]\s*297mm)"
)
_RE_LEADING_BULLET_PREFIX = re.compile(r"^[■●▪◆▶※★☆○◎□△▽\-·•]+|\d+\.")


def _line_signals_attached_form(line: str) -> bool:
    """별지 서식·표준 계약서·협약서·표준규정 양식·당사자 정의(갑/을) 등 부속 서식 문맥을 판별합니다 (R02/R04)."""
    compact = re.sub(r"\s+", "", _normalize_line_chars(line))
    if not compact:
        return False
    if RE_ATTACHED_FORM_PARTY_DEF.search(compact):
        return True
    stripped = _RE_LEADING_BULLET_PREFIX.sub("", compact)
    if not stripped:
        return False
    if RE_ATTACHED_FORM_HEADING.match(stripped):
        return True
    if len(stripped) <= 32 and (
        RE_ATTACHED_FORM_TITLE_COMPACT.match(stripped)
        or RE_ATTACHED_FORM_TEMPLATE_TITLE.match(stripped)
    ):
        return True
    return False


def _table_signals_attached_form(block_text: str) -> bool:
    """마크다운 표 블록에 부속 서식 헤더·당사자 정의가 포함되어 있는지 판별합니다."""
    compact = re.sub(r"\s+", "", _normalize_line_chars(block_text))
    if RE_ATTACHED_FORM_PARTY_DEF.search(compact):
        return True
    for raw_ln in block_text.splitlines():
        for cell in raw_ln.split("|"):
            cell_s = cell.strip()
            if cell_s and not re.fullmatch(r"[:\-]+", cell_s) and _line_signals_attached_form(cell_s):
                return True
    return False


def _has_attached_form_context(lines: list[str]) -> bool:
    """최근 누적 줄(최대 20줄)에 부속 계약서·별지 서식 문맥이 있는지 확인합니다."""
    for ln in lines[-20:]:
        if "|" in ln:
            if _table_signals_attached_form(ln):
                return True
        elif _line_signals_attached_form(ln):
            return True
    return False


def _exits_attached_form_to_compendium_reg(
    cur_lines: list[str],
    line: str,
    lookahead_lines: list[str],
    new_num: str,
) -> bool:
    """부속 서식(별지·계약서) 뒤에 합본 규정집의 다음 독립 규정 제1조가 시작되는지 판별합니다 (R02).

    - 직전 누적 줄에서 독립 규정 제목을 찾고, 그 제목 이후에 서식/계약서/빈 양식('0000', '○○○', '(표준)') 단서가 없으며,
    - 제1조 본문(현재 줄 + 최대 4줄 미리보기)에 실제 규정 본문 단서('이/본 ... 규정은', '정관 제N조에 의거', '본 위원회는')가
      존재할 때만 부속 서식 상태를 안전하게 해제합니다.
    """
    if new_num != "제1조":
        return False

    flat_tail: list[str] = []
    for raw_entry in cur_lines[-25:]:
        for sub_ln in raw_entry.splitlines():
            s = sub_ln.strip()
            if not s or re.fullmatch(r"[|\s:\-]+", s):
                continue
            if "|" in s:
                s = re.sub(r"\s+", " ", s.replace("|", " ")).strip()
            if s:
                flat_tail.append(s)
    flat_tail = flat_tail[-40:]
    if not flat_tail:
        return False

    title_idx = -1
    for idx in range(len(flat_tail) - 1, -1, -1):
        cand = flat_tail[idx]
        if 4 <= len(cand) <= 55 and RE_COMPENDIUM_TITLE_LINE.match(cand):
            title_idx = idx
            break
    if title_idx < 0:
        return False

    reg_header_slice = flat_tail[title_idx:]
    if any(_RE_FORM_AFTER_TITLE_GUARD.search(ln) for ln in reg_header_slice[1:]):
        return False

    header_text = "\n".join(reg_header_slice)
    body_text = "\n".join([line, *lookahead_lines])
    combined = f"{header_text}\n{body_text}"
    if _RE_BLANK_TEMPLATE_CUE.search(combined) or _RE_CONTRACT_GUARD.search(combined):
        return False

    return bool(RE_COMPENDIUM_REG_BODY_CUE.search(body_text))


def _is_comparison_table_header(line: str) -> bool:
    """신·구조문대비표 및 현행/개정안 대비표 헤더 줄을 판별합니다 (R02)."""
    compact = re.sub(r"\s+", "", _normalize_line_chars(line))
    if not compact or len(compact) > 45:
        return False
    compact = _RE_LEADING_BULLET_PREFIX.sub("", compact)
    return bool(RE_COMPARISON_TABLE_HEADER.match(compact))


def _is_comparison_stub_article(text: str) -> bool:
    """조항 본문이 실질 내용 없이 '생략'·'현행과 같음' 등 대비표 스텁으로만 채워졌는지 판별합니다 (R02)."""
    if not RE_COMPARISON_STUB_MARKER.search(text):
        return False
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    body_lines = list(lines)
    m_art = RE_ARTICLE.match(_normalize_line_chars(body_lines[0]))
    if m_art:
        body_lines[0] = (m_art.group(6) or "").strip()
    rest = " ".join(body_lines)
    rest = RE_COMPARISON_STUB_MARKER.sub(" ", rest)
    rest = re.sub(r"[①-⑳\d\.\(\)\[\]<>〈〉「」『』\"“”'‘’·ㆍ․,~:\-–—/\s]", "", rest)
    return len(rest) < 15


@dataclass
class _ChunkerState:
    """chunk_regulation_blocks의 청킹 진행 상태를 캡슐화합니다 (R06)."""

    chunks: list[ParsedChunk] = field(default_factory=list)
    current_chapter: str = ""
    cur_type: str = "preamble"
    cur_num: str = "전문"
    cur_title: str = ""
    cur_lines: list[str] = field(default_factory=list)
    cur_has_table: bool = False
    in_annex_or_addendum: bool = False
    addendum_saw_new_reg_cue: bool = False
    addendum_saw_first_art: bool = False
    addendum_sub_count: int = 0
    annex_sub_mode: bool = False
    annex_saw_new_reg_cue: bool = False
    in_attached_form: bool = False
    in_comparison_table: bool = False
    comparison_saw_new_reg_cue: bool = False
    active_en_parent: tuple[str, str] | None = None
    active_en_parent_title: str = ""
    seen_ko_body_articles: set[str] = field(default_factory=set)
    cur_ko_ord: tuple[int, int] | None = None
    active_en_num_tuple: tuple[int, ...] | None = None
    seen_en_num_majors_in_scope: set[int] = field(default_factory=set)
    seen_en_num_articles_in_scope: set[str] = field(default_factory=set)
    ord_before_addendum_chapter: tuple[int, int] | None = None

    def flush(self) -> None:
        text = "\n".join(self.cur_lines).strip()
        if text:
            self.chunks.append(
                ParsedChunk(
                    chunk_type=self.cur_type,
                    article_num=self.cur_num,
                    article_title=self.cur_title,
                    chapter=self.current_chapter,
                    content=text,
                    has_table=self.cur_has_table,
                )
            )
        self.cur_lines = []
        self.cur_has_table = False

    def reset_en_scope(self) -> None:
        self.active_en_num_tuple = None
        self.seen_en_num_majors_in_scope.clear()
        self.seen_en_num_articles_in_scope.clear()

    def enter_addendum(
        self,
        title: str,
        first_line: str,
        *,
        first_art: bool = False,
        sub_count: int = 0,
        reset_en: bool = True,
    ) -> None:
        self.flush()
        self.cur_type = "addendum"
        self.cur_num = "부칙"
        self.cur_title = title
        self.in_annex_or_addendum = True
        self.addendum_saw_new_reg_cue = False
        self.addendum_saw_first_art = first_art
        self.addendum_sub_count = sub_count
        self.annex_sub_mode = False
        self.annex_saw_new_reg_cue = False
        self.in_attached_form = False
        self.in_comparison_table = False
        self.comparison_saw_new_reg_cue = False
        self.cur_ko_ord = None
        if reset_en:
            self.reset_en_scope()
        self.cur_lines.append(first_line)

    def enter_annex_form(self, first_line: str) -> None:
        self.flush()
        self.cur_type = "annex"
        self.cur_num = "[별지 서식]"
        self.cur_title = ""
        self.in_annex_or_addendum = True
        self.in_attached_form = True
        self.annex_sub_mode = True
        self.annex_saw_new_reg_cue = False
        self.addendum_saw_new_reg_cue = False
        self.addendum_saw_first_art = False
        self.addendum_sub_count = 0
        self.cur_ko_ord = None
        self.reset_en_scope()
        self.cur_lines.append(first_line)

    def start_new_chunk(
        self,
        new_type: str,
        new_num: str,
        new_title: str,
        line: str,
        new_ko_ord: tuple[int, int] | None,
        new_en_num_tuple: tuple[int, ...] | None,
    ) -> None:
        self.flush()
        self.cur_type = new_type
        self.cur_num = new_num
        self.cur_title = new_title
        self.in_attached_form = False
        self.in_comparison_table = False
        self.comparison_saw_new_reg_cue = False
        self.addendum_saw_new_reg_cue = False
        self.addendum_saw_first_art = False
        self.addendum_sub_count = 0
        self.annex_sub_mode = False
        self.annex_saw_new_reg_cue = False
        if new_type in ("annex", "addendum"):
            self.in_annex_or_addendum = True
            self.cur_ko_ord = None
            self.reset_en_scope()
        else:
            self.in_annex_or_addendum = False
            if new_ko_ord is not None:
                self.seen_ko_body_articles.add(new_num)
                self.cur_ko_ord = new_ko_ord
            else:
                self.cur_ko_ord = None
            if new_en_num_tuple is not None:
                if (
                    self.active_en_num_tuple is not None
                    and new_en_num_tuple[0] == 1
                    and self.active_en_num_tuple[0] > 1
                ):
                    self.seen_en_num_majors_in_scope.clear()
                    self.seen_en_num_articles_in_scope.clear()
                self.active_en_num_tuple = new_en_num_tuple
                self.seen_en_num_majors_in_scope.add(new_en_num_tuple[0])
                self.seen_en_num_articles_in_scope.add(new_num)
        self.cur_lines.append(line)


def _peek_next_nonempty_with_table(
    blocks: list[tuple[str, bool]], cur_bi: int, cur_lines_in_blk: list[str], cur_li: int
) -> tuple[str, bool]:
    for nxt_raw in cur_lines_in_blk[cur_li + 1 :]:
        nxt = _normalize_line_chars(nxt_raw).strip()
        if nxt:
            return nxt, False
    for nxt_bi in range(cur_bi + 1, len(blocks)):
        nxt_text, nxt_is_table = blocks[nxt_bi]
        if nxt_is_table:
            return "", True
        for nxt_raw in nxt_text.split("\n"):
            nxt = _normalize_line_chars(nxt_raw).strip()
            if nxt:
                return nxt, False
    return "", False


def _peek_next_nonempty_line(
    blocks: list[tuple[str, bool]], cur_bi: int, cur_lines_in_blk: list[str], cur_li: int
) -> str:
    nxt, _ = _peek_next_nonempty_with_table(blocks, cur_bi, cur_lines_in_blk, cur_li)
    return nxt


def _peek_lookahead_lines(
    blocks: list[tuple[str, bool]],
    cur_bi: int,
    cur_lines_in_blk: list[str],
    cur_li: int,
    limit: int = 4,
) -> list[str]:
    """현재 줄 직후 최대 limit개의 비어 있지 않은 줄(표 행은 파이프 제거)을 미리 수집합니다."""
    out: list[str] = []
    for nxt_raw in cur_lines_in_blk[cur_li + 1 :]:
        nxt = _normalize_line_chars(nxt_raw).strip()
        if nxt:
            out.append(nxt)
            if len(out) >= limit:
                return out
    for nxt_bi in range(cur_bi + 1, len(blocks)):
        nxt_text, nxt_is_table = blocks[nxt_bi]
        for nxt_raw in nxt_text.split("\n"):
            nxt = _normalize_line_chars(nxt_raw).strip()
            if not nxt or (nxt_is_table and re.fullmatch(r"[|\s:\-]+", nxt)):
                continue
            if nxt_is_table:
                nxt = re.sub(r"\s+", " ", nxt.replace("|", " ")).strip()
            if nxt:
                out.append(nxt)
                if len(out) >= limit:
                    return out
    return out


def _peek_next_substantive_en_line(
    blocks: list[tuple[str, bool]], cur_bi: int, cur_lines_in_blk: list[str], cur_li: int
) -> tuple[str, bool]:
    """PDF 쪽 번호·바닥글(Page X of Y, © ...)을 건너뛰고 다음 실질 줄이나 표를 탐색합니다."""
    def _is_footer(s: str) -> bool:
        return bool(
            re.search(r"(?:^©|\bPage\s+\d+\s+of\s+\d+\b|^\d{1,3}\s*/\s*\d{1,3}$)", s, re.IGNORECASE)
        )

    for nxt_raw in cur_lines_in_blk[cur_li + 1 :]:
        nxt = _normalize_line_chars(nxt_raw).strip()
        if nxt and not _is_footer(nxt):
            return nxt, False
    for nxt_bi in range(cur_bi + 1, len(blocks)):
        nxt_text, nxt_is_table = blocks[nxt_bi]
        if nxt_is_table:
            return "", True
        for nxt_raw in nxt_text.split("\n"):
            nxt = _normalize_line_chars(nxt_raw).strip()
            if nxt and not _is_footer(nxt):
                return nxt, False
    return "", False


def _handle_table_block(state: _ChunkerState, block_text: str) -> None:
    """표 블록을 처리합니다. 단일 행 부칙 헤더 표는 부칙 청크로 전환하고, 부속 서식 표를 감지합니다."""
    tbl_data_lines = [
        ln.strip()
        for ln in block_text.splitlines()
        if ln.strip() and not re.fullmatch(r"[|\s:\-]+", ln.strip())
    ]
    if len(tbl_data_lines) == 1:
        flat_tbl = re.sub(r"\s+", " ", tbl_data_lines[0].replace("|", " ")).strip()
        flat_tbl = re.sub(r"\s+([>〉\]】)）\.])", r"\1", flat_tbl)
        if _is_addendum_header(flat_tbl):
            state.enter_addendum(flat_tbl, flat_tbl)
            return
    if state.in_annex_or_addendum and _table_signals_attached_form(block_text):
        state.in_attached_form = True
    state.cur_lines.append("\n" + block_text + "\n")
    state.cur_has_table = True


def _handle_chapter_line(state: _ChunkerState, line: str) -> bool:
    """장(Chapter) 헤더 줄을 처리합니다. 처리했으면 True를 반환합니다."""
    if not RE_CHAPTER.match(line):
        return False
    state.current_chapter = line
    state.active_en_parent = None
    state.active_en_parent_title = ""
    state.reset_en_scope()
    state.in_comparison_table = False
    state.comparison_saw_new_reg_cue = False
    state.in_attached_form = False
    if RE_CHAPTER_ADDENDUM.search(line):
        last_ord = state.cur_ko_ord if state.cur_type == "article" else None
        state.enter_addendum(line, line, reset_en=False)
        state.ord_before_addendum_chapter = last_ord
        return True
    if state.in_annex_or_addendum:
        state.in_annex_or_addendum = False
        state.addendum_saw_new_reg_cue = False
        state.addendum_saw_first_art = False
        state.addendum_sub_count = 0
        state.annex_sub_mode = False
        state.annex_saw_new_reg_cue = False
        state.seen_ko_body_articles.clear()
        state.cur_ko_ord = None
    return True


def _handle_split_addendum_line(
    state: _ChunkerState,
    line: str,
    blocks: list[tuple[str, bool]],
    bi: int,
    raw_lines_in_blk: list[str],
    li: int,
) -> bool:
    """PDF 줄바꿈으로 '부' / '칙'이 분리되거나 단독 '칙'만 남은 부칙 헤더를 복원합니다 (R02)."""
    if state.cur_type == "preamble":
        return False
    if line == "부":
        nxt_line = _peek_next_nonempty_line(blocks, bi, raw_lines_in_blk, li)
        if nxt_line and RE_ADDENDUM_SPLIT_CHIK.match(nxt_line):
            state.enter_addendum(f"부{nxt_line}", line)
            return True
    if RE_ADDENDUM_SPLIT_CHIK.match(line):
        if state.cur_type == "addendum":
            state.cur_lines.append(line)
            return True
        nxt_line = _peek_next_nonempty_line(blocks, bi, raw_lines_in_blk, li)
        nxt_hdr = _detect_chunk_header(nxt_line) if nxt_line else None
        if (
            nxt_hdr
            and nxt_hdr[0] == "article"
            and _is_addendum_article_header(nxt_hdr[2], nxt_line, strict=False)
        ):
            state.enter_addendum(f"부{line}", line)
            return True
    return False


def _handle_comparison_table_line(
    state: _ChunkerState,
    line: str,
    header: tuple[str, str, str] | None,
    blocks: list[tuple[str, bool]],
    bi: int,
    raw_lines_in_blk: list[str],
    li: int,
) -> bool:
    """신·구조문대비표 내부 줄을 흡수하고, 실제 후속 규정 시작 시 대비표 상태를 해제합니다. 흡수 시 True 반환."""
    if header:
        cmp_type, cmp_num, cmp_title = header
        if cmp_type == "annex":
            state.in_comparison_table = False
            state.comparison_saw_new_reg_cue = False
            return False
        if cmp_type == "article":
            nxt_cmp = _peek_next_nonempty_line(blocks, bi, raw_lines_in_blk, li)
            is_real_post_comparison_reg = (
                cmp_num == "제1조"
                and not RE_COMPARISON_STUB_MARKER.search(line)
                and not (nxt_cmp and RE_COMPARISON_STUB_MARKER.search(nxt_cmp))
                and (
                    state.comparison_saw_new_reg_cue
                    or cmp_title == "목적"
                    or bool(RE_REAL_REG_BODY_CUE.search(line))
                    or bool(nxt_cmp and RE_REAL_REG_BODY_CUE.search(nxt_cmp))
                )
            )
            if is_real_post_comparison_reg:
                state.in_comparison_table = False
                state.comparison_saw_new_reg_cue = False
                return False
        state.cur_lines.append(line)
        return True
    if len(line) <= 60 and RE_NEW_REG_TITLE_CUE.match(line):
        state.comparison_saw_new_reg_cue = True
    state.cur_lines.append(line)
    return True


def _should_absorb_en_backward_ref(
    state: _ChunkerState,
    line: str,
    new_num: str,
    new_en_num_tuple: tuple[int, ...] | None,
    blocks: list[tuple[str, bool]],
    bi: int,
    raw_lines_in_blk: list[str],
    li: int,
) -> bool:
    """영문 번호형(N.M Title) 본문 내 역행 참조 목록을 현재 본문에 흡수할지 판정합니다 (R05)."""
    if new_en_num_tuple is None or state.cur_type != "article" or state.active_en_num_tuple is None:
        return False
    is_backward_major = (
        new_en_num_tuple[0] < state.active_en_num_tuple[0]
        and new_en_num_tuple[0] in state.seen_en_num_majors_in_scope
    )
    is_backward_same_major = (
        new_en_num_tuple[0] == state.active_en_num_tuple[0]
        and new_en_num_tuple < state.active_en_num_tuple
        and new_num in state.seen_en_num_articles_in_scope
    )
    if not (is_backward_major or is_backward_same_major):
        return False
    nxt_en_line, nxt_is_tbl = _peek_next_substantive_en_line(blocks, bi, raw_lines_in_blk, li)
    nxt_is_heading_or_eof = (not nxt_is_tbl) and (
        not nxt_en_line
        or bool(RE_EN_NUM_HEADING.match(nxt_en_line))
        or bool(re.match(r"^(?:\d{1,3}\.\d{1,3}(?:\.\d{1,3})*|\d{1,2}\.)\s+\S", nxt_en_line))
        or bool(RE_CHAPTER.match(nxt_en_line))
        or bool(RE_EN_RULE.match(nxt_en_line))
        or bool(RE_EN_ARTICLE.match(nxt_en_line))
        or bool(RE_EN_SECTION.match(nxt_en_line))
    )
    prev_is_same_backward_ref = False
    if is_backward_major and len(state.cur_lines) >= 2:
        for prev_ln in reversed(state.cur_lines[1:]):
            ps = prev_ln.strip()
            if not ps or re.search(
                r"(?:^©|\bPage\s+\d+\s+of\s+\d+\b|^\d{1,3}\s*/\s*\d{1,3}$)",
                ps,
                re.IGNORECASE,
            ):
                continue
            m_prev = re.match(r"^(\d{1,3})\.\d{1,3}(?:\.\d{1,3})*\s+\S", ps)
            if m_prev and int(m_prev.group(1)) == new_en_num_tuple[0]:
                prev_is_same_backward_ref = True
            break
    return nxt_is_heading_or_eof or prev_is_same_backward_ref


def _check_en_running_header(
    state: _ChunkerState,
    new_type: str,
    new_num: str,
    new_title: str,
) -> tuple[bool, str]:
    """영문/국제연맹 PDF 페이지 반복 머리글을 억제합니다 (R03). (흡수 여부, 정규화 제목) 반환."""
    en_key = _parse_en_header_key(new_num) if new_type == "article" else None
    if en_key is None:
        state.active_en_parent = None
        state.active_en_parent_title = ""
        return False, new_title
    en_prefix, en_major, en_is_top = en_key
    clean_en_title = re.sub(r"\s+\d{1,3}$", "", new_title).strip()
    is_pure_page_title = bool(re.fullmatch(r"\d{1,3}", new_title))
    if en_is_top and state.cur_type == "article" and state.active_en_parent == (en_prefix, en_major):
        is_same_parent_title = bool(
            clean_en_title
            and state.active_en_parent_title
            and (
                clean_en_title.lower() == state.active_en_parent_title.lower()
                or (
                    len(clean_en_title) >= 15
                    and clean_en_title[:25].lower() == state.active_en_parent_title[:25].lower()
                )
            )
        )
        if not new_title or is_pure_page_title or is_same_parent_title:
            return True, new_title
    if en_is_top:
        state.active_en_parent = (en_prefix, en_major)
        state.active_en_parent_title = "" if is_pure_page_title else clean_en_title
        if is_pure_page_title:
            new_title = ""
    elif state.active_en_parent != (en_prefix, en_major):
        state.active_en_parent = (en_prefix, en_major)
        state.active_en_parent_title = ""
    return False, new_title


def _should_absorb_ko_backward_ref(
    state: _ChunkerState,
    line: str,
    new_num: str,
    new_title: str,
    new_ko_ord: tuple[int, int] | None,
    blocks: list[tuple[str, bool]],
    bi: int,
    raw_lines_in_blk: list[str],
    li: int,
) -> bool:
    """한국어 본문 내 무제목 역행 조항 인용문을 흡수할지 판정합니다 (R03)."""
    if not (
        state.cur_type == "article"
        and not state.in_annex_or_addendum
        and state.cur_ko_ord is not None
        and new_ko_ord is not None
        and not new_title
        and new_ko_ord < state.cur_ko_ord
        and new_num in state.seen_ko_body_articles
        and not _is_addendum_article_header(new_title, line, strict=False)
    ):
        return False
    prev_nonempty = next((p.strip() for p in reversed(state.cur_lines) if p.strip()), "")
    nxt_ko = _peek_next_nonempty_line(blocks, bi, raw_lines_in_blk, li)
    nxt_ko_hdr = _detect_chunk_header(nxt_ko) if nxt_ko else None
    has_own_body = bool(
        RE_KO_BODY_CUE.search(line)
        or RE_KO_SENTENCE_END.search(line)
        or (nxt_ko and nxt_ko_hdr is None and not RE_TOC_LINE.search(nxt_ko))
    )
    is_standalone_parallel_art = (
        not RE_BACKWARD_REF_BODY.match(line)
        and has_own_body
        and (
            bool(RE_PARALLEL_BYLAW_ART.match(line))
            or bool(RE_PAREN_SUBHEADING.match(prev_nonempty))
            or (
                len(state.cur_lines) >= 2
                and prev_nonempty.endswith((".", "다.", "한다.", "된다.", "있다.", "없다."))
            )
        )
    )
    return not is_standalone_parallel_art


def _handle_addendum_article_transition(
    state: _ChunkerState,
    line: str,
    new_num: str,
    new_title: str,
    lookahead_lines: list[str],
) -> bool:
    """부칙(addendum) 상태에서 조항 헤더를 만났을 때 흡수/전환을 처리합니다. 흡수 시 True 반환."""
    # '제10장 부 칙'(보칙의 오기)처럼 장 제목 바로 뒤에 본문의 다음 조항 번호가 제목과 함께 이어지면 본문으로 되돌립니다.
    before, state.ord_before_addendum_chapter = state.ord_before_addendum_chapter, None
    new_ord = _parse_ko_article_ord(new_num)
    if (
        before is not None
        and new_ord is not None
        and new_title
        and len(state.cur_lines) == 1
        and new_ord > before
        and new_ord[0] - before[0] <= 1
        and not _is_addendum_article_header(new_title, line, strict=False)
    ):
        state.in_annex_or_addendum = False
        state.cur_ko_ord = before
        state.cur_type = "article"
        state.cur_lines.clear()
        return False

    form_ctx = (
        state.in_attached_form
        or _has_attached_form_context(state.cur_lines)
        or bool(RE_ATTACHED_FORM_ARTICLE_LINE.search(line))
    )
    if form_ctx:
        if _exits_attached_form_to_compendium_reg(state.cur_lines, line, lookahead_lines, new_num):
            state.in_attached_form = False
            state.in_annex_or_addendum = False
            state.seen_ko_body_articles.clear()
            state.cur_ko_ord = None
            return False
        state.in_attached_form = True
        state.cur_lines.append(line)
        state.addendum_sub_count += 1
        if new_num == "제1조":
            state.addendum_saw_first_art = True
        return True

    is_std_addendum_art = _is_addendum_article_header(new_title, line, strict=False)
    tail_ctx = " ".join(state.cur_lines[-4:])
    is_embedded_crime_criteria = (
        "이 기준은" in line and ("고발" in line or "범죄" in line or "고발" in tail_ctx)
    ) or (state.addendum_sub_count >= 1 and "고발" in tail_ctx and "이 기준은" in "\n".join(state.cur_lines))
    starts_new_reg = (
        not is_embedded_crime_criteria
        and (
            (new_num == "제1조" and not is_std_addendum_art and (state.addendum_saw_new_reg_cue or state.addendum_saw_first_art))
            or (new_num == "제1조" and bool(new_title) and not is_std_addendum_art and len(state.cur_lines) >= 2)
            or (not is_std_addendum_art and state.addendum_sub_count >= 5)
        )
    )
    if not starts_new_reg:
        state.cur_lines.append(line)
        state.addendum_sub_count += 1
        if new_num == "제1조":
            state.addendum_saw_first_art = True
        return True
    state.in_annex_or_addendum = False
    state.in_attached_form = False
    state.seen_ko_body_articles.clear()
    state.cur_ko_ord = None
    return False


def _handle_annex_article_transition(
    state: _ChunkerState,
    line: str,
    new_num: str,
    new_title: str,
    lookahead_lines: list[str],
) -> bool:
    """별표·별첨(annex) 상태에서 조항 헤더를 만났을 때 흡수/부칙 전환/새 규정 분리를 처리합니다. 소비 시 True 반환."""
    form_ctx = (
        state.in_attached_form
        or _has_attached_form_context(state.cur_lines)
        or bool(RE_ATTACHED_FORM_ARTICLE_LINE.search(line))
    )
    if form_ctx:
        if _exits_attached_form_to_compendium_reg(state.cur_lines, line, lookahead_lines, new_num):
            state.in_attached_form = False
            state.annex_sub_mode = False
            state.in_annex_or_addendum = False
            state.annex_saw_new_reg_cue = False
            state.seen_ko_body_articles.clear()
            state.cur_ko_ord = None
            return False
        state.in_attached_form = True
        state.annex_sub_mode = True
        state.cur_lines.append(line)
        return True

    # 별표 직후 줄바꿈으로 떨어져 나온 관련 조문 표기(예: '[별표 1]\n제47조의2\n... (관련)')는 별표 머리로 유지 (R02)
    if (
        not state.annex_saw_new_reg_cue
        and len(state.cur_lines) <= 4
        and not new_title
        and new_num != "제1조"
        and len(line) <= 15
    ):
        state.cur_lines.append(line)
        return True

    if (
        not state.annex_saw_new_reg_cue
        and (new_num in ("제1조", "제2조") or new_num in state.seen_ko_body_articles)
        and _is_addendum_article_header(new_title, line, strict=True)
    ):
        state.enter_addendum(new_title or "부칙", line, first_art=(new_num == "제1조"), sub_count=1)
        return True

    annex_head = " ".join(state.cur_lines[:6])
    is_embedded_annex_rule = (
        state.annex_sub_mode
        or (
            new_num == "제1조"
            and not state.annex_saw_new_reg_cue
            and (
                ("고발" in annex_head and "기준" in annex_head)
                or "계약서" in annex_head
                or "이 기준은" in line
                or "본 계약은" in line
            )
        )
    )
    if is_embedded_annex_rule and not state.annex_saw_new_reg_cue:
        state.cur_lines.append(line)
        state.annex_sub_mode = True
        return True

    was_new_reg_cue = state.annex_saw_new_reg_cue
    state.in_annex_or_addendum = False
    state.annex_sub_mode = False
    state.annex_saw_new_reg_cue = False
    state.in_attached_form = False
    if was_new_reg_cue or new_num == "제1조":
        state.seen_ko_body_articles.clear()
        state.cur_ko_ord = None
    return False


def _process_detected_header(
    state: _ChunkerState,
    line: str,
    header: tuple[str, str, str],
    blocks: list[tuple[str, bool]],
    bi: int,
    raw_lines_in_blk: list[str],
    li: int,
    promoted_rules: dict[tuple[int, int], tuple[str, str, str]],
) -> None:
    """탐지된 청크 헤더(article/annex/addendum)에 대해 인용 흡수, 서식·부칙 전환, 새 청크 개시를 수행합니다."""
    new_type, new_num, new_title = header

    is_bare_en_num = bool(
        new_type == "article"
        and (bi, li) not in promoted_rules
        and RE_EN_NUM_HEADING.match(line)
    )
    new_en_num_tuple = _parse_en_num_tuple(new_num) if is_bare_en_num else None
    if _should_absorb_en_backward_ref(state, line, new_num, new_en_num_tuple, blocks, bi, raw_lines_in_blk, li):
        state.cur_lines.append(line)
        return

    absorb_en_hdr, new_title = _check_en_running_header(state, new_type, new_num, new_title)
    if absorb_en_hdr:
        state.cur_lines.append(line)
        return

    # 인접한 동일 조항 제목 중복 줄 병합: 앞 줄이 실제 제목 전용(본문 없음)일 때만 교체 (R04/R03)
    if (
        new_type == "article"
        and state.cur_type == "article"
        and new_num == state.cur_num
        and len(state.cur_lines) == 1
        and len(state.cur_lines[0]) <= 50
        and len(line) >= len(state.cur_lines[0])
        and not RE_KO_BODY_CUE.search(state.cur_lines[0])
        and _is_header_only_ko_article_line(state.cur_lines[0])
    ):
        state.cur_lines[0] = line
        if new_title:
            state.cur_title = new_title
        return

    new_ko_ord = _parse_ko_article_ord(new_num) if new_type == "article" else None
    if _should_absorb_ko_backward_ref(state, line, new_num, new_title, new_ko_ord, blocks, bi, raw_lines_in_blk, li):
        state.cur_lines.append(line)
        return

    if state.in_annex_or_addendum and state.cur_type == "addendum" and new_type == "article":
        lookahead = _peek_lookahead_lines(blocks, bi, raw_lines_in_blk, li) if new_num == "제1조" else []
        if _handle_addendum_article_transition(state, line, new_num, new_title, lookahead):
            return

    if state.in_annex_or_addendum and state.cur_type == "annex" and new_type == "article":
        lookahead = _peek_lookahead_lines(blocks, bi, raw_lines_in_blk, li) if new_num == "제1조" else []
        if _handle_annex_article_transition(state, line, new_num, new_title, lookahead):
            return

    # 부칙 헤더 없이 본문 마지막 조항 직후 별지 서식·계약서가 이어지고 제1조가 재등장하면 별지(annex)로 전환 (R02)
    if (
        state.cur_type == "article"
        and not state.in_annex_or_addendum
        and new_type == "article"
        and new_num == "제1조"
        and "제1조" in state.seen_ko_body_articles
        and not RE_REAL_REG_BODY_CUE.search(line)
        and (_has_attached_form_context(state.cur_lines) or bool(RE_ATTACHED_FORM_ARTICLE_LINE.search(line)))
    ):
        state.enter_annex_form(line)
        return

    # 부칙 헤더가 누락·병합된 채 본문에 이미 등장한 조항 번호가 부칙 시행 조항으로 재등장하면 부칙 청크로 전환 (R02)
    if (
        state.cur_type == "article"
        and not state.in_annex_or_addendum
        and new_type == "article"
        and new_num in state.seen_ko_body_articles
        and _is_addendum_article_header(new_title, line, strict=True)
    ):
        state.enter_addendum(new_title or "부칙", line, first_art=(new_num == "제1조"), sub_count=1)
        return

    state.start_new_chunk(new_type, new_num, new_title, line, new_ko_ord, new_en_num_tuple)


def chunk_regulation_blocks(blocks: list[tuple[str, bool]]) -> list[ParsedChunk]:
    """추출된 텍스트/표 블록을 조항(제O조) 및 별표([별표 O]) 단위로 청킹합니다."""
    state = _ChunkerState()
    has_title_pages = any(text.startswith(HEADING_MARK) for text, _ in blocks)
    toc_positions: set[tuple[int, int]] = set()
    promoted_rules: dict[tuple[int, int], tuple[str, str, str]] = {}
    if not has_title_pages:
        toc_positions, promoted_rules = _scan_toc_and_promoted_rules(blocks)

    for bi, (block_text, is_table) in enumerate(blocks):
        if is_table:
            _handle_table_block(state, block_text)
            continue

        if has_title_pages:
            # 조항 표지가 있는 규정집은 본문의 'Law 3 ...' 같은 참조 문장으로 나누지 않음
            if block_text.startswith(HEADING_MARK):
                state.flush()
                state.cur_num, state.cur_title = block_text[len(HEADING_MARK) :].split(HEADING_SEP, 1)
                state.cur_type = (
                    "article"
                    if (RE_TITLE_PAGE_NUM.match(state.cur_num) or RE_KO_TITLE_NUM.match(state.cur_num))
                    else "annex"
                )
                state.cur_lines.append(f"{state.cur_num} – {state.cur_title}" if state.cur_title else state.cur_num)
            else:
                state.cur_lines.extend(ln for raw in block_text.split("\n") if (ln := raw.strip()))
            continue

        raw_lines_in_blk = block_text.split("\n")
        for li, raw_line in enumerate(raw_lines_in_blk):
            line = _normalize_line_chars(raw_line).strip()
            if not line:
                continue

            if _handle_chapter_line(state, line):
                continue
            if _handle_split_addendum_line(state, line, blocks, bi, raw_lines_in_blk, li):
                continue
            if (bi, li) in toc_positions:
                state.cur_lines.append(line)
                continue
            if _is_comparison_table_header(line):
                state.in_comparison_table = True
                state.comparison_saw_new_reg_cue = False
                state.cur_lines.append(line)
                continue

            header = (
                promoted_rules.get((bi, li))
                or _detect_chunk_header(line)
                or _detect_double_paren_header(line, state.cur_ko_ord)
            )
            if (
                header
                and header[0] == "article"
                and not header[2]
                and state.cur_type != "preamble"
                and RE_BARE_KO_ARTICLE_NUM.fullmatch(line)
            ):
                nxt_line = _peek_next_nonempty_line(blocks, bi, raw_lines_in_blk, li)
                if nxt_line and RE_NEXTLINE_ARTICLE_REF_CONT.match(nxt_line):
                    state.cur_lines.append(line)
                    continue

            if state.in_comparison_table and _handle_comparison_table_line(
                state, line, header, blocks, bi, raw_lines_in_blk, li
            ):
                continue

            if header:
                _process_detected_header(state, line, header, blocks, bi, raw_lines_in_blk, li, promoted_rules)
            else:
                if state.in_annex_or_addendum:
                    if _line_signals_attached_form(line):
                        state.in_attached_form = True
                    if len(state.cur_lines) >= 2:
                        if state.cur_type == "addendum":
                            if len(line) <= 60 and RE_NEW_REG_TITLE_CUE.match(line):
                                state.addendum_saw_new_reg_cue = True
                            elif "(시행일)" in line:
                                state.addendum_saw_first_art = True
                        elif state.cur_type == "annex":
                            if len(line) <= 60 and RE_NEW_REG_TITLE_CUE.match(line):
                                state.annex_saw_new_reg_cue = True
                state.cur_lines.append(line)

    state.flush()
    return _refine_english_numbering(_split_oversized_articles(_drop_header_only_duplicate_stubs(state.chunks)))


# ---- 초대형 조항 재분리 ----
# 국제연맹 규칙집은 부록(APPENDIX)과 문장형 번호 조항('16.8.027 Races shall be for:')이 조항 머리로 인식되지 않아
# 마지막으로 인식된 조항 하나에 수만~수십만 자가 붙는 일이 있습니다. 이 단계는 비정상적으로 긴 조항에만 적용해
# 다른 문서의 청킹 결과를 바꾸지 않습니다.
OVERSIZED_ARTICLE_CHARS = 15_000
_MIN_ANNEX_SEGMENT_CHARS = 120
_MIN_RESTART_CHAIN = 8
_MIN_CLAUSE_MEDIAN_CHARS = 45
_RE_APPENDIX_HEADING = re.compile(
    r"^(APPENDIX|ANNEX|Appendix|Annex|부\s*록)\s*[-–—]?\s*"
    r"(\d{1,2}(?:[A-Z]\d{0,2})?|[IVX]{1,5}|[A-Z]\d{0,2}|One|Two|Three|Four|Five|Six|Seven|Eight|Nine|Ten)"
    r"(?![A-Za-z0-9가-힣.)\]])\s*(.*)$"
)
_RE_APPENDIX_TITLE_REJECT = re.compile(
    r"^(?:[,;)\]]|(?:and|or|of|to|in|for|is|are|shall|must|may|will|the|which|that|as|on|at|by|with|has|have|does|do)\b|"
    r"(?:은|는|의|에|를|을|이|가|과|와|로|으로|및|또는|참조)(?:\s|$)|에\s*따)"
)
_RE_CLAUSE_LINE = re.compile(r"^(\d{1,3}(?:\.\d{1,3})+)\.?(?:\s+(.*))?$")
_Clause = tuple[int, str, tuple[int, ...], str]  # (줄 번호, 번호 문자열, 번호 튜플, 나머지 글자)
_RE_PAGE_MARK = re.compile(r"^[\s․·∙•|\-–—]*\d{1,4}[\s․·∙•|\-–—]*$")
_MIN_RUNNING_HEADERS = 3
_RE_CLAUSE_REST_REJECT = re.compile(
    r"^(?:[,;:)\]–\-~%]|(?:and|or|of|to|above|below|mm|cm|m|kg|g|km|sec|seconds?|points?|for)\b|"
    r"(?:은|는|의|에|를|을|이|가|과|와|로|으로|및|또는|항|호|점|초|분|미터)(?:\s|$))"
)


def _appendix_heading(line: str) -> tuple[str, str] | None:
    """줄이 부록 제목이면 (표시 번호, 제목)을 반환합니다. 본문 속 부록 언급·목차 줄은 None."""
    s = _normalize_line_chars(line).strip()
    if len(s) > 110 or RE_TOC_LINE.search(s):
        return None
    m = _RE_APPENDIX_HEADING.match(s)
    if not m:
        return None
    label = "부록" if m.group(1).startswith("부") else m.group(1).capitalize()
    title = re.sub(r"^[:.\-–—]\s*", "", m.group(3)).strip()
    if _RE_APPENDIX_TITLE_REJECT.match(title) or re.search(r"[,;]$|다\.?$", title):
        return None
    if len(title) > 60 and title.endswith("."):
        return None
    if re.fullmatch(r"\d{1,3}", title):  # 'Appendix I 12' 같은 쪽 머리글
        title = ""
    return f"[{label} {m.group(2)}]", title


def _split_at_appendices(lines: list[str]) -> list[tuple[int, str, str]]:
    """부록 시작 줄 목록 [(줄 번호, 표시 번호, 제목)]을 찾습니다.

    같은 부록 제목은 쪽 머리글·목록·상호 참조로 여러 번 나오므로, 번호별로 뒤에 가장 긴 본문이 이어지는
    묶음 하나만 실제 시작 위치로 봅니다.
    """
    groups: list[tuple[int, str, str]] = []
    for i, ln in enumerate(lines):
        hit = _appendix_heading(ln)
        if hit and (not groups or groups[-1][1] != hit[0]):
            groups.append((i, *hit))
        elif hit and hit[1] and not groups[-1][2]:
            groups[-1] = (groups[-1][0], hit[0], hit[1])
    best: dict[str, tuple[int, tuple[int, str, str]]] = {}
    for k, g in enumerate(groups):
        end = groups[k + 1][0] if k + 1 < len(groups) else len(lines)
        size = sum(len(x) + 1 for x in lines[g[0] + 1 : end])
        if size >= _MIN_ANNEX_SEGMENT_CHARS and size > best.get(g[1], (0, g))[0]:
            best[g[1]] = (size, g)
    return sorted(g for _, g in best.values())


def _follows_page_mark(lines: list[str], i: int) -> bool:
    prev = next((t for ln in reversed(lines[max(0, i - 3) : i]) if (t := ln.strip())), "")
    return bool(_RE_PAGE_MARK.match(prev))


def _find_running_headers(lines: list[str], cands: list[_Clause]) -> frozenset[str]:
    """쪽마다 맨 위에 되풀이 인쇄되는 조항 제목(예: 야구규칙의 '5.10 선수교체·마운드 방문')을 찾습니다.

    머리글은 그 쪽 중간에서 시작하는 조항을 미리 적어 두므로, 조항 시작으로 보면 앞 조항의 본문이 다음 조항
    번호로 잘못 붙습니다. 쪽 번호 바로 뒤에 같은 줄이 여러 번 나오는 문서에만 적용합니다.
    """
    top = [c for c in cands if _follows_page_mark(lines, c[0])]
    repeats = Counter((c[1], c[3]) for c in top)
    if not any(n >= _MIN_RUNNING_HEADERS for n in repeats.values()):
        return frozenset()
    top_lines = {c[0] for c in top}
    in_body = {c[1] for c in cands if c[0] not in top_lines}
    return frozenset(lines[c[0]].strip() for c in top if c[1] in in_body)


def _drop_running_headers(lines: list[str], cands: list[_Clause], headers: frozenset[str]) -> list[_Clause]:
    return [c for c in cands if not (lines[c[0]].strip() in headers and _follows_page_mark(lines, c[0]))]


def _is_next_clause(prev: tuple[int, ...], cur: tuple[int, ...], max_depth: int) -> bool:
    """cur가 prev 바로 다음 순번의 조항 번호인지 판정합니다 (한 칸 건너뜀까지 허용, 하위 번호는 1부터)."""
    if not 2 <= len(cur) <= max_depth:
        return False
    for k in range(min(len(prev), len(cur))):
        if cur[k] != prev[k]:
            return cur[k] - prev[k] in (1, 2) and all(x == 1 for x in cur[k + 1 :])
    return False


def _clause_candidates(lines: list[str], *, footnoted: bool = False) -> list[_Clause]:
    """번호 조항으로 볼 수 있는 줄 [(줄 번호, 번호 문자열, 번호 튜플, 나머지 글자)]을 모읍니다.

    footnoted면 '… or a Prohibited Method 9'처럼 각주 번호로 끝나 목차의 쪽 번호와 구별되지 않는 제목도,
    바로 다음 줄이 목차 줄이 아니면 받아들입니다.
    """
    out: list[_Clause] = []
    for i, ln in enumerate(lines):
        hit = _RE_CLAUSE_LINE.match(_normalize_line_chars(ln).strip())
        if not hit:
            continue
        rest = (hit.group(2) or "").strip()
        if _RE_CLAUSE_REST_REJECT.match(rest) or RE_TOC_LINE.search(rest):
            continue
        if RE_TOC_PLAIN_PAGE.search(rest):
            following = next((t for x in lines[i + 1 : i + 4] if (t := _normalize_line_chars(x).strip())), "")
            if not footnoted or not following or RE_TOC_PLAIN_PAGE.search(following) or RE_TOC_LINE.search(following):
                continue
        out.append((i, hit.group(1), tuple(int(x) for x in hit.group(1).split(".")), rest))
    return out


def _follow_clauses(
    cands: list[_Clause],
    prev: tuple[int, ...],
    max_depth: int,
) -> list[_Clause]:
    chain: list[_Clause] = []
    for cand in cands:
        new_part = cand[1].endswith(".00") and cand[2][0] - prev[0] in (1, 2)  # 야구규칙의 '2.00 용어의 정의'
        if new_part or _is_next_clause(prev, cand[2], max_depth):
            chain.append(cand)
            prev = cand[2]
    return chain


def _restart_chain(
    cands: list[_Clause], after: int
) -> list[_Clause] | None:
    """after 줄 뒤에서 충분히 길게 이어지는 첫 'N.N' 번호 연쇄를 찾습니다.

    시작 번호가 다시 나오면 목차가 끝나고 본문이 시작되었거나 새 편이 시작된 것이므로 거기서 끊습니다.
    """
    tail = [c for c in cands if c[0] > after]
    for k, c in enumerate(tail):
        if len(c[2]) != 2:
            continue
        stop = next((n for n in range(k + 1, len(tail)) if tail[n][2] == c[2]), len(tail))
        run = [c, *_follow_clauses(tail[k + 1 : stop], c[2], 2)]
        if len(run) >= _MIN_RESTART_CHAIN:
            return run
    return None


def _split_at_clauses(
    lines: list[str], article_num: str, headers: frozenset[str] = frozenset()
) -> list[tuple[int, str, str]]:
    """'Rule 16.8.026' 뒤에 이어지는 '16.8.027 …'처럼 순번이 이어지는 번호 조항의 시작 줄을 찾습니다.

    새 편(PART)이 시작되거나 중간 번호가 빠져 연쇄가 끊기면, 뒤의 번호가 충분히 길게 이어질 때만 새 연쇄로 받아들입니다.
    """
    m = re.fullmatch(r"(.*?)(\d+(?:\.\d+)*)", article_num)
    if not m or article_num.startswith("제"):
        return []
    own = tuple(int(x) for x in m.group(2).split("."))
    prefix = m.group(1) if len(own) >= 2 else "Rule "
    cands = [c for c in _clause_candidates(lines) if c[0] > 0]
    cands = _drop_running_headers(lines, cands, headers or _find_running_headers(lines, cands))
    chain = _follow_clauses(cands, own, max(len(own), 2)) if len(own) >= 2 else []
    while restart := _restart_chain(cands, chain[-1][0] if chain else 0):
        chain.extend(restart)
    if not chain and len(own) >= 2:  # 형제 조항이 없으면 하위 번호(22.3 → 22.3.1, 22.3.2 …)로 나눔
        chain = _follow_clauses(cands, (*own, 0), len(own) + 1)
    return [(i, f"{prefix}{num}", _clause_title(rest)) for i, num, _, rest in chain]


def _clause_title(rest: str) -> str:
    return rest if 2 <= len(rest) <= 70 and not rest.endswith((".", ",", ";")) else ""


_RE_LETTERED_RULE = re.compile(r"^([A-Z])(\d{1,2})\.\s+(\S.{1,70})$")


def _split_at_lettered_rules(lines: list[str]) -> list[tuple[int, str, str]]:
    """컬링 규칙의 'R1. SHEET', 'C1. GENERAL'처럼 글자+번호로 이어지는 조항의 시작 줄을 찾습니다."""
    marks: list[tuple[int, str, str]] = []
    run: list[tuple[int, str, str]] = []
    prev: tuple[str, int] | None = None
    for i, ln in enumerate(lines):
        s = _normalize_line_chars(ln).strip()
        m = _RE_LETTERED_RULE.match(s)
        if not m or RE_TOC_LINE.search(s) or RE_TOC_PLAIN_PAGE.search(s):
            continue
        cur = (m.group(1), int(m.group(2)))
        if prev and cur[0] == prev[0] and cur[1] - prev[1] in (1, 2):
            run.append((i, f"{cur[0]}{cur[1]}", m.group(3).strip()))
        elif cur[1] == 1:
            if len(run) >= _MIN_RESTART_CHAIN:
                marks.extend(run)
            run = [(i, f"{cur[0]}{cur[1]}", m.group(3).strip())]
        else:
            continue
        prev = cur
    if len(run) >= _MIN_RESTART_CHAIN:
        marks.extend(run)
    return marks


_RE_GLOSSARY_HEADING = re.compile(r"^(?:용어의정의|용어해설|glossary(?:ofterms)?|definitions?(?:ofterms)?)$", re.IGNORECASE)
_MIN_GLOSSARY_CHARS = 1_000


def _split_rulebook_tail(c: ParsedChunk, headers: frozenset[str]) -> list[ParsedChunk]:
    """마지막 규칙 뒤에 이어지는 용어집·부록을 떼어 냅니다. 그대로 두면 용어 정의가 마지막 규칙 번호로 인용됩니다."""
    lines = c.content.split("\n")
    marks = [(i, num, title) for i, num, title in _split_at_appendices(lines) if i > 0]
    for i, ln in enumerate(lines[1:], start=1):
        if _RE_GLOSSARY_HEADING.match(re.sub(r"[\s<>〈〉《》\[\]【】「」『』]+", "", ln)) and sum(map(len, lines[i:])) >= _MIN_GLOSSARY_CHARS:
            label = "[용어의 정의]" if re.search(r"[가-힣]", ln) else "[Glossary]"
            marks = sorted([*marks, (i, label, "")])
            break
    if not marks:
        return _split_oversized_article(c, 1, headers) if len(c.content) > OVERSIZED_ARTICLE_CHARS else [c]
    out: list[ParsedChunk] = []
    head = "\n".join(lines[: marks[0][0]]).strip()
    body = replace(c, content=head, has_table="| --- |" in head)
    out.extend(_split_oversized_article(body, 1, headers) if len(head) > OVERSIZED_ARTICLE_CHARS else [body])
    for k, (start, num, title) in enumerate(marks):
        text = "\n".join(lines[start : marks[k + 1][0] if k + 1 < len(marks) else len(lines)]).strip()
        out.append(
            replace(c, chunk_type="annex", article_num=num, article_title=title, content=text, has_table="| --- |" in text)
        )
    return out


def _precedes_toc_lines(lines: list[str], i: int) -> bool:
    """바로 다음 두 줄이 점선·쪽번호 목차 줄이면 이 줄도 목차 속 편 제목입니다."""
    following = [t for ln in lines[i + 1 : i + 6] if (t := _normalize_line_chars(ln).strip())][:2]
    return len(following) == 2 and all(RE_TOC_LINE.search(t) for t in following)


def _split_numbered_preamble(c: ParsedChunk) -> list[ParsedChunk]:
    """'제N조'가 없고 '5.10', 'R5.'처럼 번호로만 된 경기규칙이 전문 한 덩어리로 남은 것을 조항으로 나눕니다."""
    lines = c.content.split("\n")
    cands = [x for x in _clause_candidates(lines) if not _precedes_toc_lines(lines, x[0])]
    headers = _find_running_headers(lines, cands)
    cands = _drop_running_headers(lines, cands, headers)
    chain: list[_Clause] = []
    after = -1
    while restart := _restart_chain(cands, after):
        after = restart[-1][0]
        gaps = sorted(sum(map(len, lines[a[0] : b[0]])) for a, b in zip(restart, restart[1:]))
        if gaps[len(gaps) // 2] >= _MIN_CLAUSE_MEDIAN_CHARS:  # 제목만 이어지는 목차 구간은 나누지 않음
            chain.extend(restart)
    marks = [(i, f"Rule {num}", _clause_title(rest)) for i, num, _, rest in chain] or _split_at_lettered_rules(lines)
    if not marks:
        return [c]
    out: list[ParsedChunk] = []
    head = "\n".join(lines[: marks[0][0]]).strip()
    if head:
        out.append(replace(c, content=head, has_table="| --- |" in head))
    for k, (start, num, title) in enumerate(marks):
        text = "\n".join(lines[start : marks[k + 1][0] if k + 1 < len(marks) else len(lines)]).strip()
        piece = ParsedChunk(
            chunk_type="article",
            article_num=num,
            article_title=title,
            chapter=c.chapter,
            content=text,
            has_table="| --- |" in text,
        )
        if k + 1 == len(marks):
            out.extend(_split_rulebook_tail(piece, headers))
        else:
            out.extend(_split_oversized_article(piece, 1, headers) if len(text) > OVERSIZED_ARTICLE_CHARS else [piece])
    return out


def _split_oversized_articles(chunks: list[ParsedChunk]) -> list[ParsedChunk]:
    """비정상적으로 긴 조항을 부록과 후속 번호 조항으로 다시 나눕니다. 본문은 한 글자도 버리지 않습니다."""
    out: list[ParsedChunk] = []
    for c in chunks:
        if c.chunk_type == "article" and len(c.content) > OVERSIZED_ARTICLE_CHARS:
            out.extend(_split_oversized_article(c))
        elif c.chunk_type == "preamble" and len(c.content) > OVERSIZED_ARTICLE_CHARS:
            out.extend(_split_numbered_preamble(c))
        else:
            out.append(c)
    return out


def _split_oversized_article(
    c: ParsedChunk, depth: int = 0, headers: frozenset[str] = frozenset()
) -> list[ParsedChunk]:
    lines = c.content.split("\n")
    annexes = [a for a in _split_at_appendices(lines) if a[0] > 0]
    body_end = annexes[0][0] if annexes else len(lines)
    marks = [(0, c.article_num, c.article_title, "article")]
    marks += [(i, num, title, "article") for i, num, title in _split_at_clauses(lines[:body_end], c.article_num, headers)]
    marks += [(i, num, title, "annex") for i, num, title in annexes]
    if len(marks) == 1:
        return [c]
    # 앞부분에 조항 번호만 남으면 빈 조항이 되므로 뒤 조각에 붙인다 (예: 'Article 25' 바로 다음 줄이 'APPENDIX 1')
    head = re.sub(r"\s+", " ", "\n".join(lines[: marks[1][0]])).strip()
    if head.lower() == re.sub(r"\s+", " ", c.article_num).lower():
        marks = [(0, *marks[1][1:]), *marks[2:]]
    out: list[ParsedChunk] = []
    for k, (start, num, title, kind) in enumerate(marks):
        end = marks[k + 1][0] if k + 1 < len(marks) else len(lines)
        text = "\n".join(lines[start:end]).strip()
        if not text:
            continue
        piece = ParsedChunk(
            chunk_type=kind,
            article_num=num,
            article_title=title,
            chapter=c.chapter,
            content=text,
            has_table="| --- |" in text,
        )
        if kind == "article" and len(text) > OVERSIZED_ARTICLE_CHARS and depth < 2:
            out.extend(_split_oversized_article(piece, depth + 1, headers))
        else:
            out.append(piece)
    return out


# ---- 영문 번호 조항 보정 ----
# 세계도핑방지규약의 '2.1 Presence of a Prohibited Substance … in an Athlete’s Sample'처럼 제목이 긴 번호 조항은
# 머리로 인식되지 않아 앞 조항에 묻히고, 문장 중간에서 줄이 바뀐 'Article 2.1 anti-doping …'은 조항으로 오인됩니다.
_RE_EN_NUMBERED = re.compile(r"^(Article|Rule|Section|Law)\s+(\d+(?:\.\d+)*)$")
_RE_EN_CONTENTS_LINE = re.compile(r"[.·]{6,}[\s-]*\d{1,4}[\s-]*$")
_RE_EN_KEYWORD_HEAD = re.compile(r"^(?:Article|Rule|Section|Law)s?\s+\d", re.IGNORECASE)
_RE_EN_WRAPPED_REF = re.compile(r"^(?:Article|Rule|Section|Law)s?\s+\d+(?:\.\d+)*\.?\s+[a-z]")
_RE_DANGLING_END = re.compile(
    r"(?:\b(?:of|to|in|with|by|under|from|per|and|or|the|see|as|for|on|at|than|that|this|Code|Articles?|Rule|Sections?|Law)|[,(–-])$"
)
_RE_SENTENCE_END = re.compile(r"[.:;!?)\]”\"]\d{0,3}$")
_RE_FILL_START = re.compile(r"^(?:[a-z]\)\s*)?[A-Z\"“‘]")
_RE_FILL_PROSE = re.compile(r"\b(?:shall|must|may|will|should|is|are|was|were|has|have)\b|[.,;:]$")
_Numbers = tuple[int, ...]


def _last_line(text: str) -> str:
    return next((t for ln in reversed(text.split("\n")) if (t := ln.strip())), "")


def _is_wrapped_reference(c: ParsedChunk, prev: ParsedChunk) -> bool:
    """문장 중간에서 줄이 바뀐 'Article 2.1 anti-doping …' 같은 참조나 목차 줄이 조항으로 갈라진 것인지 봅니다."""
    num, before = _en_numbers(c), _en_numbers(prev)
    if num is not None and prev.chunk_type == "preamble" and _RE_EN_CONTENTS_LINE.search(c.content.split("\n", 1)[0]):
        return True  # '8.1. Authority ........ 29' 같은 목차 줄
    if num is None or not _RE_EN_KEYWORD_HEAD.match(c.content):
        return False
    tail = _last_line(prev.content)
    if _RE_DANGLING_END.search(tail):
        # 앞 조항도 'Article N' 꼴이고 번호가 바로 이어지면, 앞 조항의 끝이 우연히 끊긴 진짜 조항입니다.
        return not (before and _RE_EN_KEYWORD_HEAD.match(prev.content) and num[:-1] == before[:-1] and num[-1] == before[-1] + 1)
    return "." in c.article_num and bool(_RE_EN_WRAPPED_REF.match(c.content)) and not _RE_SENTENCE_END.search(tail)


def _fold_wrapped_references(chunks: list[ParsedChunk]) -> list[ParsedChunk]:
    out: list[ParsedChunk] = []
    for c in chunks:
        if out and _is_wrapped_reference(c, out[-1]):
            text = f"{out[-1].content}\n{c.content}"
            out[-1] = replace(out[-1], content=text, has_table=out[-1].has_table or c.has_table)
        else:
            out.append(c)
    return out


def _en_numbers(c: ParsedChunk | None) -> _Numbers | None:
    m = _RE_EN_NUMBERED.match(c.article_num) if c is not None and c.chunk_type == "article" else None
    return tuple(int(x) for x in m.group(2).split(".")) if m else None


def _follows(prev: _Numbers, cur: _Numbers) -> int:
    """cur가 prev 바로 다음 번호면 0, 하나 건너뛴 번호면 1, 이어지지 않으면 -1. 두 번호의 깊이는 같습니다."""
    if cur[:-1] == prev[:-1]:
        step = cur[-1] - prev[-1]
    elif len(cur) == 2 and cur[1] in (0, 1):
        step = cur[0] - prev[0]
    else:
        return -1
    return step - 1 if step in (1, 2) else -1


def _bridge(cands: list[_Clause], own: _Numbers | None, nxt: _Numbers | None) -> list[_Clause]:
    """own과 nxt 사이를 빠짐없이 잇는 번호 줄의 연쇄를 찾습니다. own이 없으면(전문) 'N.1'에서 시작해야 합니다.

    뒤에 이미 인식된 조항 번호까지 이어져야 인정하므로, 본문의 참조나 항 번호가 조항으로 갈라지지 않습니다.
    뒤 번호를 모르면(nxt=None) own과 앞자리가 같은 번호가 건너뛰지 않고 둘 이상 이어질 때만 인정합니다.
    """
    best: list[tuple[int, int] | None] = []  # 각 후보에서 끝나는 연쇄의 (점수, 직전 후보)
    for i, (_, _, num, _) in enumerate(cands):
        score, back = -1, -1
        if own is None:
            score = 0 if num[-1] == 1 else -1
        elif (gap := _follows(own, num)) >= 0:
            score = 2 - gap
        for j in range(i):
            if best[j] is not None and (gap := _follows(cands[j][2], num)) >= 0 and best[j][0] + 2 - gap >= score:
                score, back = best[j][0] + 2 - gap, j
        best.append((score, back) if score >= 0 else None)
    depth = len(cands[0][2]) if cands else 0
    ends = []
    for i, b in enumerate(best):
        num = cands[i][2]
        if b is None:
            continue
        if nxt is None:
            if own is not None and num[0] == own[0] and b[0] == 2 * (num[-1] - own[-1]) >= 4:
                ends.append((b[0], i))
            continue
        gap = -1 if num == nxt[:depth] and len(nxt) > depth else _follows(num, nxt[:depth])  # '4.2' 다음이 '4.2.1'
        if gap >= 0 or num == nxt[:depth]:
            ends.append((b[0] - gap, i))
    if not ends:
        return []
    chain, k = [], max(ends)[1]
    while k >= 0:
        chain.append(cands[k])
        k = best[k][1]
    return chain[::-1]


def _fill_title(rest: str, following: str) -> str:
    """번호 뒤의 글자가 제목이면 각주 번호를 떼어 돌려주고, 문장의 첫 줄이면 빈 문자열을 돌려줍니다."""
    if len(rest) > 120 or _RE_FILL_PROSE.search(rest):
        return ""
    if len(rest) > 60 and re.match(r"(?:If|When|Where|Each|Every|Any|All|An?|The|In|For|Unless|At|By|As|It|This)\b", rest):
        return ""
    words = [w for w in re.findall(r"[A-Za-z][\w’'-]*", rest) if len(w) > 3]
    if re.match(r"\s*[a-z]", following) and sum(w[0].isupper() for w in words) * 2 < len(words):
        return ""
    return re.sub(r"\s+\d{1,3}$", "", rest)


def _numbering_span(own: _Numbers | None, nxt: _Numbers | None) -> tuple[int, _Numbers | None, _Numbers | None]:
    """앞뒤 조항 번호에서 (찾을 번호의 깊이, 시작 번호, 끝 번호)를 정합니다."""
    if own is None:
        return 2, None, nxt if nxt and len(nxt) > 1 else None
    if nxt and 1 < len(nxt) == len(own) and own[:-1] == nxt[:-1]:
        return len(own), own, nxt
    lower = (*own, 0)[:2]
    if nxt and len(nxt) == 1:
        nxt = (*nxt, 0) if nxt[0] == own[0] + 1 else None
    return 2, lower, nxt if nxt and nxt[:2] > lower else None


def _fill_numbering_gaps(chunks: list[ParsedChunk]) -> list[ParsedChunk]:
    """앞뒤 조항 번호 사이에 빠진 번호 조항(2.1~2.8 등)을 앞 조항의 본문에서 떼어 냅니다. 글자는 버리지 않습니다."""
    out: list[ParsedChunk] = []
    for c, nxt_chunk in zip(chunks, [*chunks[1:], None]):
        own, nxt = _en_numbers(c), _en_numbers(nxt_chunk)
        depth, lower, upper = _numbering_span(own, nxt)
        if (own is None and c.chunk_type != "preamble") or (lower is None and upper is None):
            out.append(c)
            continue
        lines = c.content.split("\n")
        following = nxt_chunk.content.split("\n", 1)[0] if nxt_chunk else ""
        cands = [
            x
            for x in _clause_candidates([*lines, following], footnoted=True)
            if 0 < x[0] < len(lines)
            and len(x[2]) == depth
            and _RE_FILL_START.match(x[3])
            # 앞줄이 문장 중간에서 끊겼으면 참조입니다. 조항의 제목 줄('… of the Code') 바로 다음은 예외입니다.
            and (x[0] == 1 or not _RE_DANGLING_END.search(_last_line("\n".join(lines[max(0, x[0] - 3) : x[0]]))))
        ]
        chain = _bridge(cands, lower, upper)
        # 'Article 2' 아래의 '2.1 …'은 이미 갈라진 이웃('Rule 2.9')과 같은 이름을 씁니다.
        kind = (nxt_chunk if nxt and len(nxt) > 1 and not _RE_EN_KEYWORD_HEAD.match(following) else c).article_num.split()[0]
        if own is not None and len(own) == 1 and kind == "Article":
            kind = "Rule"
        head = "\n".join(lines[: chain[0][0]] if chain else lines).strip()
        out.append(replace(c, content=head, has_table="| --- |" in head) if chain else c)
        for (start, num, _, rest), end in zip(chain, [*(x[0] for x in chain[1:]), len(lines)]):
            text = "\n".join(lines[start:end]).strip()
            title = _fill_title(rest, lines[start + 1] if start + 1 < end else "")
            out.append(ParsedChunk("article", f"{kind} {num}", title, c.chapter, text, "| --- |" in text))
    return out


def _refine_english_numbering(chunks: list[ParsedChunk]) -> list[ParsedChunk]:
    if sum(_en_numbers(c) is not None for c in chunks) < 5:
        return chunks
    return _fill_numbering_gaps(_fold_wrapped_references(chunks))


_RE_STUB_BODY_WORD = re.compile(
    r"(?:한다\.|하여야|할\s*수\s*있다|말한다|따른다|정한다|①|②|삭제|생략|\b(?:shall|must|may|will|should|means|includes|applies)\b)",
    re.IGNORECASE,
)


def _drop_header_only_duplicate_stubs(chunks: list[ParsedChunk]) -> list[ParsedChunk]:
    """같은 문서에 본문이 있는 동일 조항 번호가 존재할 때 제목만 있는 1줄 목차 스텁 청크,
    조항 번호만 단독으로 남은 빈 스텁('Rule 4.01', 'AS 18.3'),
    신·구조문대비표 스텁('생략'·'현행과 같음') 조각을 제거합니다 (R03/R04/R02)."""
    max_len_by_num: dict[str, int] = {}
    clean_article_nums: set[str] = set()
    for c in chunks:
        if c.chunk_type == "article":
            text = (c.content or "").strip()
            cur_len = len(text)
            if cur_len > max_len_by_num.get(c.article_num, 0):
                max_len_by_num[c.article_num] = cur_len
            if cur_len >= 30 and not RE_COMPARISON_STUB_MARKER.search(text):
                clean_article_nums.add(c.article_num)

    cleaned: list[ParsedChunk] = []
    seen_short_stubs: set[tuple[str, str]] = set()
    for c in chunks:
        if c.chunk_type == "article" and not c.has_table:
            text = (c.content or "").strip()
            # 조항 번호 문자열만 단독으로 남고 본문이 전무한 100% 빈 스텁은 무조건 제거 (R03)
            if re.sub(r"\s+", " ", text).lower() == re.sub(r"\s+", " ", c.article_num).lower():
                continue
            if RE_COMPARISON_STUB_MARKER.search(text):
                if c.article_num in clean_article_nums or _is_comparison_stub_article(text):
                    continue
            is_header_only_stub = (
                "\n" not in text
                and len(text) < 110
                and not _RE_STUB_BODY_WORD.search(text)
            )
            if is_header_only_stub:
                if max_len_by_num.get(c.article_num, 0) >= len(text) + 40:
                    continue
                stub_key = (c.article_num, re.sub(r"\s+", " ", text).lower())
                if stub_key in seen_short_stubs:
                    continue
                seen_short_stubs.add(stub_key)
        cleaned.append(c)
    return cleaned


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def parse_filename_metadata(filepath: Path) -> tuple[str, str, str]:
    """정규화 파일명(단체명_규정명_시행일[_해시].확장자)에서 메타데이터를 추출합니다."""
    parts = filepath.stem.split("_")
    if (
        len(parts) >= 4
        and re.fullmatch(r"\d{8}", parts[-2])
        and re.fullmatch(r"[0-9a-fA-F]{5,12}", parts[-1])
    ):
        org_name = parts[0]
        effective_date = parts[-2]
        doc_type = "_".join(parts[1:-2])
        return org_name, doc_type, effective_date
    if len(parts) >= 3 and re.fullmatch(r"\d{8}", parts[-1]):
        org_name = parts[0]
        effective_date = parts[-1]
        doc_type = "_".join(parts[1:-1])
        return org_name, doc_type, effective_date
    return parts[0] if parts else "미상", filepath.stem, "00000000"


def parse_single_file(filepath: Path, parsed_json_dir: Path = PARSED_JSON_DIR) -> dict[str, Any]:
    """단일 규정 파일(.hwp/.hwpx/.pdf)을 파싱하고 JSON으로 저장합니다."""
    ext = filepath.suffix.lower()
    org_name, doc_type, effective_date = parse_filename_metadata(filepath)
    kordoc_converted = False
    kordoc_meta: dict[str, Any] = {}

    if ext == ".hwp":
        try:
            hwpx_path, kordoc_meta = convert_hwp_to_hwpx(filepath)
            kordoc_converted = True
            blocks = extract_blocks_from_hwpx(hwpx_path)
        except Exception as kordoc_exc:
            # .hwp 확장자로 업로드된 MS Word(.doc) 등 OLE2 문서 폴백
            blocks = _extract_blocks_via_textutil(filepath)
            kordoc_converted = False
            kordoc_meta = {"fallback": "textutil", "kordoc_error": str(kordoc_exc)}
    elif ext == ".hwpx":
        blocks = extract_blocks_from_hwpx(filepath)
    elif ext == ".pdf":
        blocks = extract_blocks_from_pdf(filepath)
    elif ext in (".html", ".htm"):
        blocks = extract_blocks_from_html(filepath)
    else:
        raise ValueError(f"지원하지 않는 파일 형식입니다: {ext}")

    chunks = chunk_regulation_blocks(blocks)
    article_count = sum(1 for c in chunks if c.chunk_type == "article")
    annex_count = sum(1 for c in chunks if c.chunk_type == "annex")
    table_chunk_count = sum(1 for c in chunks if c.has_table)
    # 깨진 본문을 실으면 멀쩡하던 규정까지 못 쓰게 된다. 파싱 실패로 처리하면 기존 DB의 정상본이 유지된다
    if reason := unreadable_reason(ext, article_count, "\n".join(c.content for c in chunks)):
        raise UnreadableDocumentError(f"읽을 수 없는 문서({reason}). {UNREADABLE_HINT}")

    source_sha256 = _file_sha256(filepath)
    result: dict[str, Any] = {
        "parser_version": PARSER_VERSION,
        "org_name": org_name,
        "doc_type": doc_type,
        "effective_date": effective_date,
        "source_file": filepath.name,
        "source_sha256": source_sha256,
        "ocr_cache_sha256": _ocr_cache_digest(source_sha256) if ext == ".pdf" else "",
        "file_format": ext,
        "kordoc_converted": kordoc_converted,
        "kordoc_meta": kordoc_meta,
        "total_chunks": len(chunks),
        "article_count": article_count,
        "annex_count": annex_count,
        "table_chunk_count": table_chunk_count,
        "chunks": [asdict(c) for c in chunks],
    }

    parsed_json_dir.mkdir(parents=True, exist_ok=True)
    out_path = parsed_json_dir / f"{filepath.stem}.json"
    # 동일 스템(.hwp/.pdf 등) 병행 존재 시 같은 PARSER_VERSION의 더 풍부한 결과를 빈/소수 결과로 덮어쓰지 않음
    should_write = True
    if out_path.exists():
        try:
            prev = json.loads(out_path.read_text(encoding="utf-8"))
            if (
                prev.get("parser_version") == PARSER_VERSION
                and prev.get("source_file") != filepath.name
                and (
                    int(prev.get("article_count", 0)) > article_count
                    or (
                        int(prev.get("article_count", 0)) == article_count
                        and int(prev.get("total_chunks", 0)) > len(chunks)
                    )
                )
            ):
                should_write = False
                result = prev
        except Exception:
            pass
    if should_write:
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    logger.info(
        "파싱 완료: %s -> 조항 %d, 별표 %d, 표 포함 청크 %d (kordoc=%s)",
        filepath.name,
        article_count,
        annex_count,
        table_chunk_count,
        kordoc_converted,
    )
    return result


def _summarize_parsed(result: dict[str, Any]) -> dict[str, Any]:
    """조항 본문을 뺀 파싱 요약. 수천 건의 본문을 메모리에 쌓지 않도록 결과 목록에는 요약만 담습니다."""
    return {k: v for k, v in result.items() if k != "chunks"}


def _ocr_cache_digest(source_sha256: str) -> str:
    """이 원본에 쓰는 보관 본문(db/ocr_cache)의 해시. 보관본을 새로 넣거나 고치면 예전 변환 결과를 버리기 위한 값입니다."""
    name = _load_ocr_index().get(source_sha256)
    path = _resolve_ocr_cache_path(name) if name else None
    return _file_sha256(path) if path else ""


def _load_reusable_summary(raw_path: Path, out_path: Path) -> dict[str, Any] | None:
    """원본과 파서 버전이 그대로인 기존 파싱 결과의 요약을 반환합니다.

    수정 시각이 원본보다 앞서도(CI에서 원본을 새로 내려받은 경우) 원본 SHA-256이 같으면 재사용합니다.
    """
    if not out_path.exists():
        return None
    try:
        cached = json.loads(out_path.read_text(encoding="utf-8"))
        if cached.get("parser_version") != PARSER_VERSION:
            return None
        if cached.get("ocr_cache_sha256", "") != _ocr_cache_digest(str(cached.get("source_sha256") or "")):
            return None
        if out_path.stat().st_mtime >= raw_path.stat().st_mtime:
            return _summarize_parsed(cached)
        if cached.get("source_file") == raw_path.name and cached.get("source_sha256") == _file_sha256(raw_path):
            return _summarize_parsed(cached)
    except (OSError, ValueError):
        pass
    return None


def _drop_stale_parse(raw_path: Path, parsed_json_dir: Path) -> None:
    """읽을 수 없다고 판정한 원본의 예전 변환 결과(깨진 본문)가 DB 구축에 다시 쓰이지 않게 지웁니다."""
    out_path = parsed_json_dir / f"{raw_path.stem}.json"
    try:
        if json.loads(out_path.read_text(encoding="utf-8")).get("source_file") == raw_path.name:
            out_path.unlink()
    except (OSError, ValueError):
        pass


def _parse_worker(args: tuple[Path, Path]) -> dict[str, Any]:
    f, parsed_json_dir = args
    try:
        return _summarize_parsed(parse_single_file(f, parsed_json_dir))
    except Exception as exc:
        logger.error("파싱 실패 (%s): %s", f.name, exc)
        if isinstance(exc, UnreadableDocumentError):
            _drop_stale_parse(f, parsed_json_dir)
        return {
            "source_file": f.name,
            "error": str(exc),
            "article_count": 0,
            "annex_count": 0,
            "table_chunk_count": 0,
            "kordoc_converted": False,
        }


_PROCESS_POOL_MIN_FILES = 20
_PROCESS_POOL_BATCH = 400


def _group_by_output(items: list[tuple[Path, Path]]) -> list[list[tuple[Path, Path]]]:
    """같은 JSON에 쓰는 동일 이름의 .hwp/.pdf는 한 작업으로 묶어 동시에 쓰지 않게 합니다."""
    groups: dict[str, list[tuple[Path, Path]]] = {}
    for item in items:
        groups.setdefault(item[0].stem, []).append(item)
    return list(groups.values())


def _parse_group(group: list[tuple[Path, Path]]) -> list[dict[str, Any]]:
    return [_parse_worker(item) for item in group]


def _parse_in_processes(items: list[tuple[Path, Path]], workers: int) -> list[dict[str, Any]]:
    """묶음마다 프로세스 풀을 새로 만들어 파싱합니다.

    작업 프로세스 교체에 max_tasks_per_child를 쓰면 Python 3.12에서 상한에 닿은 뒤 풀이 멈추므로(전체 재파싱에서
    6개 프로세스 × 100건 = 600건째에 정지 확인), 풀 자체를 주기적으로 새로 만들어 메모리를 돌려줍니다.
    """
    groups = _group_by_output(items)
    results: list[dict[str, Any]] = []
    for start in range(0, len(groups), _PROCESS_POOL_BATCH):
        batch = groups[start : start + _PROCESS_POOL_BATCH]
        done: list[list[dict[str, Any]] | None] = [None] * len(batch)
        try:
            with concurrent.futures.ProcessPoolExecutor(
                max_workers=workers, mp_context=multiprocessing.get_context("spawn")
            ) as pool:
                futures = {pool.submit(_parse_group, g): i for i, g in enumerate(batch)}
                for fut in concurrent.futures.as_completed(futures):
                    done[futures[fut]] = fut.result()
        except concurrent.futures.process.BrokenProcessPool:
            logger.warning("파싱 작업 프로세스가 비정상 종료되어 이 묶음의 남은 문서는 한 건씩 처리합니다.")
        for i, group in enumerate(batch):
            finished = done[i]
            results.extend(finished if finished is not None else _parse_group(group))
        logger.info("파싱 진행: %d/%d묶음", min(start + _PROCESS_POOL_BATCH, len(groups)), len(groups))
    return results


def parse_all_raw_docs(
    raw_docs_dir: Path = RAW_DOCS_DIR,
    parsed_json_dir: Path = PARSED_JSON_DIR,
    force: bool = False,
    max_workers: int | None = None,
) -> list[dict[str, Any]]:
    """raw_docs의 모든 문서를 파싱해 parsed_json에 저장하고 문서별 요약(본문 제외)을 반환합니다.

    PDF 파싱은 CPU 작업이라 프로세스로 나눠 처리하고, 작업 프로세스는 주기적으로 새로 띄워 메모리를 돌려줍니다.
    """
    results: list[dict[str, Any]] = []
    supported = {".hwp", ".hwpx", ".pdf", ".html", ".htm"}
    files = sorted(p for p in raw_docs_dir.iterdir() if p.is_file() and p.suffix.lower() in supported)
    to_parse: list[tuple[Path, Path]] = []
    for f in files:
        out_path = parsed_json_dir / f"{f.stem}.json"
        if not force and (summary := _load_reusable_summary(f, out_path)) is not None:
            results.append(summary)
            continue
        to_parse.append((f, parsed_json_dir))

    if to_parse:
        workers = max_workers if max_workers is not None else min(4, os.cpu_count() or 1)
        if workers > 1 and len(to_parse) >= _PROCESS_POOL_MIN_FILES:
            results.extend(_parse_in_processes(to_parse, workers))
        else:
            for item in to_parse:
                results.append(_parse_worker(item))
    return results


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    res = parse_all_raw_docs()
    for r in res:
        print(
            f"{r['source_file']} | articles={r['article_count']} | annexes={r['annex_count']} "
            f"| tables={r['table_chunk_count']} | kordoc={r['kordoc_converted']}"
        )
