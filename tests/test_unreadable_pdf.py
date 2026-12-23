"""글자가 깨지거나 본문이 그림인 PDF가 멀쩡한 규정을 덮어쓰지 못하게 막는 동작 테스트."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from types import SimpleNamespace

import pytest

from scripts import check_db_diff, run_ocr_cache
from src import parser
from src.db_builder import build_database

ORG = "한국도핑방지위원회"
GOOD = "제1조(목적) 이 규약은 선수의 건강을 보호하고 공정한 경기를 보장함을 목적으로 한다."
GARBLED = "제1조(목적) " + "(cid:19813)" * 6
DIGITLESS = "\n".join(["제1조(목적) 국가대표 지도자는 경기 지도경력 년 이상과 전문스포츠지도사 급 이상 자격이 있는 사람으로 한다."] * 4)


class _Pdf:
    """pdfplumber 대신 정해 둔 글자를 돌려주는 PDF."""

    def __init__(self, text: str) -> None:
        self.pages = [SimpleNamespace(extract_text=lambda: text)]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def pdf(monkeypatch, tmp_path):
    """기본 추출이 text를 돌려주고 PDFKit은 없는(Linux와 같은) 환경의 PDF를 만듭니다."""
    monkeypatch.setattr(parser, "OCR_CACHE_DIR", tmp_path / "ocr_cache")

    def no_pdfkit(_path):
        raise RuntimeError("PDFKit 폴백 바이너리가 없습니다")

    monkeypatch.setattr(parser, "_extract_blocks_via_pdfkit", no_pdfkit)

    def make(text: str, name: str = f"{ORG}_세계도핑방지규약_20260101.pdf") -> Path:
        path = tmp_path / "raw" / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(text.encode())
        monkeypatch.setattr(parser.pdfplumber, "open", lambda _p: _Pdf(text))
        monkeypatch.setattr(parser, "_iter_pages_releasing_cache", lambda pages: enumerate(pages))
        monkeypatch.setattr(parser, "_large_text", lambda _page, _size: "")
        monkeypatch.setattr(
            parser, "_extract_page_blocks", lambda page, clip_to_page: [(ln, False) for ln in page.extract_text().splitlines()]
        )
        return path

    return make


def _headings(n: int) -> str:
    return "\n".join(f"제{i}조(목적)" for i in range(1, n + 1))


@pytest.mark.parametrize("text", [GARBLED, _headings(6), DIGITLESS], ids=["깨진 글자", "제목만", "숫자 빠짐"])
def test_unreadable_pdf_is_a_parse_failure(pdf, tmp_path, text):
    path = pdf(text)
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    stale = parsed / f"{path.stem}.json"
    stale.write_text(json.dumps({"source_file": path.name, "parser_version": "옛 버전"}), encoding="utf-8")
    result = parser._parse_worker((path, parsed))
    assert "run_ocr_cache.py" in result["error"]
    assert not stale.exists()  # 예전에 만든 깨진 변환 결과가 다시 쓰이면 안 된다


@pytest.mark.parametrize("text", ["제1조(목적) (cid:1)(cid:2) " + GOOD, _headings(4)], ids=["낱글자", "조문 4개"])
def test_minor_defects_do_not_drop_a_document(pdf, tmp_path, text):
    assert parser.parse_single_file(pdf(text), tmp_path / "parsed")["article_count"] >= 1


def test_stored_text_is_used_without_pdfkit(pdf, tmp_path):
    path = pdf(GARBLED)
    parser.save_ocr_cache(path, GOOD)
    result = parser.parse_single_file(path, tmp_path / "parsed")
    assert result["chunks"][0]["content"] == GOOD


def test_correcting_the_stored_text_invalidates_the_parse_cache(pdf, tmp_path):
    path, parsed = pdf(GARBLED), tmp_path / "parsed"
    parser.save_ocr_cache(path, GOOD.replace("보호", "보오"))
    parser.parse_all_raw_docs(path.parent, parsed, max_workers=1)
    out = parsed / f"{path.stem}.json"
    assert parser._load_reusable_summary(path, out) is not None
    parser.save_ocr_cache(path, GOOD)
    assert parser._load_reusable_summary(path, out) is None
    parser.parse_all_raw_docs(path.parent, parsed, max_workers=1)
    assert json.loads(out.read_text(encoding="utf-8"))["chunks"][0]["content"] == GOOD


def test_previous_good_copy_survives_a_garbled_refresh(pdf, tmp_path):
    """자동 갱신에서 글자가 깨져도 배포 중이던 정상 본문이 남아야 한다."""
    path = pdf(GOOD)
    parser.parse_single_file(path, tmp_path / "old")
    base = tmp_path / "base.db"
    build_database(parsed_json_dir=tmp_path / "old", db_path=base)

    path = pdf(GARBLED)
    summaries = parser.parse_all_raw_docs(path.parent, tmp_path / "new", max_workers=1)
    failed = [s["source_file"] for s in summaries if "error" in s]
    assert failed == [path.name]
    (tmp_path / "new").mkdir(exist_ok=True)
    new = tmp_path / "new.db"
    build_database(parsed_json_dir=tmp_path / "new", db_path=new, fallback_db_path=base, failed_source_files=failed, source_files=failed)
    conn = sqlite3.connect(new)
    rows = conn.execute("SELECT content FROM articles").fetchall()
    conn.close()
    assert rows == [(GOOD,)]


@pytest.mark.parametrize(
    "articles, fmt, latest, reason",
    [
        ([GARBLED], ".pdf", 1, "깨진 글자 6개"),
        ([GOOD + "\ufffd" * 5], ".hwp", 1, "깨진 글자 5개"),
        ([GOOD + "(cid:1)" * 4], ".pdf", 1, None),
        ([GARBLED], ".pdf", 0, None),  # 옛 판은 막지 않는다
        (["제1조(목적)"] * 6, ".pdf", 1, "조문 6개에 본문 47자"),
        (["제1조(목적)"] * 6, ".hwp", 1, None),
        ([GOOD] * 6, ".pdf", 1, None),
        ([DIGITLESS], ".pdf", 1, "본문의 숫자가 빠짐"),
        ([DIGITLESS.replace(" 년 이상", " 5년 이상").replace(" 급 이상", " 2급 이상")], ".pdf", 1, None),
    ],
)
def test_audit_finds_unreadable_current_regulations(tmp_path, articles, fmt, latest, reason):
    db = tmp_path / "x.db"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE regulations (id INTEGER, org_name TEXT, doc_type TEXT, file_format TEXT, article_count INTEGER, is_latest INTEGER)")
    conn.execute("CREATE TABLE articles (regulation_id INTEGER, content TEXT)")
    conn.execute("INSERT INTO regulations VALUES (1, ?, '정관', ?, ?, ?)", [ORG, fmt, len(articles), latest])
    conn.executemany("INSERT INTO articles VALUES (1, ?)", [(a,) for a in articles])
    conn.commit()
    conn.close()
    assert [r["reason"] for r in check_db_diff.find_unreadable_regs(db)] == ([reason] if reason else [])


@pytest.mark.parametrize(
    "text, out, method, runs",
    [
        (GARBLED, GOOD, "text", [[]]),
        (_headings(6), GOOD, "ocr", [["--force-ocr", "--scale", s] for s in "432"]),
        (DIGITLESS, GOOD, "ocr", [["--force-ocr", "--scale", s] for s in "432"]),
        (GOOD * 2, "", "", []),
    ],
    ids=["깨진 글자", "제목만", "숫자 빠짐", "정상"],
)
def test_only_unreadable_pdfs_are_stored(pdf, monkeypatch, text, out, method, runs):
    path, calls = pdf(text), []

    def run(cmd, **_kw):
        calls.append(cmd[2:])
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(run_ocr_cache.subprocess, "run", run)
    assert run_ocr_cache.store_unreadable_pdf(path) == method
    assert calls == runs
    assert (parser.find_ocr_cache_file(path) is not None) is bool(method)


def test_still_garbled_text_is_not_stored(pdf, monkeypatch):
    path = pdf(GARBLED)
    monkeypatch.setattr(run_ocr_cache.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout=GARBLED * 3, stderr=""))
    with pytest.raises(RuntimeError, match="읽지 못했습니다"):
        run_ocr_cache.store_unreadable_pdf(path)
    assert parser.find_ocr_cache_file(path) is None


def test_readings_are_settled_by_majority():
    """해상도를 달리해 읽은 결과가 갈리면 숫자는 다수결로 정하고 사람이 볼 수 있게 알린다."""
    good = "제3조(설치) ① 협회는 위원회를 둔다.\n② 회장 임기만료일 전 40일까지 구성하여야 한다.\n③ 위원장은 호선한다."
    body, doubts = run_ocr_cache.merge_readings([good.replace("40일", "10일"), good, good])
    assert body == good
    assert len(doubts) == 1 and "40일" in doubts[0] and "10일" in doubts[0]
    assert run_ocr_cache.merge_readings([good] * 3) == (good, [])
    _, doubts = run_ocr_cache.merge_readings([good.splitlines()[0], good, good])
    assert [d for d in doubts if "40일" in d]  # 바탕으로 삼은 결과에서 통째로 빠진 줄도 알린다


@pytest.mark.parametrize(
    "read, expected",
    [
        ("의결로 정한다.<개정 2020.3.2.2", "의결로 정한다.<개정 2020.3.2.>"),
        ("<신설 2026. 4. 23.≥", "<신설 2026. 4. 23.>"),
        ("[본조신설 2026. 4. 23.1", "[본조신설 2026. 4. 23.]"),
        ("제9자 사무처", "제9장 사무처"),
        ("제 1잔 총칙", "제1장 총칙"),
        ("「국가기술자격법』 시행규칙과 『정관』", "「국가기술자격법」 시행규칙과 『정관』"),
        ("제1자총 칙", "제1장 총 칙"),
        ("제1자유형 경기", "제1자유형 경기"),
        ("2020. 3. 2. 25명", "2020. 3. 2. 25명"),
    ],
)
def test_only_unambiguous_misreads_are_fixed(read, expected):
    assert run_ocr_cache._fix_misread_marks(read) == expected


@pytest.mark.parametrize(
    "read, expected",
    [
        (["제5조(등록) ① 가", "4 나"], ["제5조(등록) ① 가", "4 나"]),
        (["제5조(등록) 1 가는", "② 나"], ["제5조(등록) ① 가는", "② 나"]),
        (["제5조(등록) 선수는", "등록한다.", "② 나"], ["제5조(등록) ① 선수는", "등록한다.", "② 나"]),
        (["제5조(등록) ① 가", "2 나는", "3 다는"], ["제5조(등록) ① 가", "② 나는", "③ 다는"]),
        (["제5조(제명) ① 재적대의원 3분의", "2 이상의 찬성"], ["제5조(제명) ① 재적대의원 3분의", "2 이상의 찬성"]),
        (["제5조(정의)", "① 가", "② 나"], ["제5조(정의)", "① 가", "② 나"]),
        (["제5조(등록) 선수는 등록한다.", "제6조(기타) ① 가", "② 나"], ["제5조(등록) 선수는 등록한다.", "제6조(기타) ① 가", "② 나"]),
    ],
)
def test_lost_paragraph_marks_are_restored_only_in_sequence(read, expected):
    assert run_ocr_cache._restore_paragraph_marks(read) == expected


def test_text_reader_that_loses_numbers_falls_back_to_ocr(pdf, monkeypatch):
    """글자는 복원되지만 숫자가 빠지는 PDF(경상북도태권도협회 도장심사공정위원회규정)는 OCR로 넘어간다."""
    path, calls = pdf(GARBLED), []

    def run(cmd, **_kw):
        calls.append(cmd[2:])
        return SimpleNamespace(returncode=0, stdout=GOOD if "--force-ocr" in cmd else DIGITLESS, stderr="")

    monkeypatch.setattr(run_ocr_cache.subprocess, "run", run)
    assert run_ocr_cache.store_unreadable_pdf(path) == "ocr"
    assert calls[0] == [] and len(calls) == 4
    assert parser.find_ocr_cache_file(path).read_text(encoding="utf-8").strip() == GOOD
