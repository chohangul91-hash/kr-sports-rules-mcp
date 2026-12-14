"""v0.6.0(79f0996) 리뷰 실패 테스트 (R01~R08)."""

from __future__ import annotations

import gzip
import json
import os
import re
import shutil
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from src import rules_service as svc


def _pdf(path: Path, items: list[tuple[int, int, str]], width: int = 842, height: int = 595) -> None:
    """(x, y, 글) 목록으로 한 쪽짜리 PDF를 만든다."""
    body = "".join(f"BT /F1 9 Tf {x} {y} Td ({t}) Tj ET\n" for x, y, t in items).encode()
    objs = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[3 0 R]/Count 1>>",
        f"<</Type/Page/Parent 2 0 R/MediaBox[0 0 {width} {height}]/Contents 4 0 R/Resources<</Font<</F1 5 0 R>>>>>>".encode(),
        b"<</Length %d>>\nstream\n%s\nendstream" % (len(body), body),
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica>>",
    ]
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(b"%010d 00000 n \n" % o for o in offs)
    path.write_bytes(out + b"trailer<</Size 6/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF" % xref)


def test_r01_two_column_page_is_read_column_by_column(tmp_path):
    from src.parser import chunk_regulation_blocks, extract_blocks_from_pdf

    items = []
    for col, (x, first) in enumerate(((60, 1), (460, 3))):
        for k in range(2):
            items.append((x, 540 - k * 220, f"Article {first + k} Title{first + k}"))
            items += [
                (x, 525 - k * 220 - n * 15, f"text of article{first + k} line {n} with some more words")
                for n in range(12)
            ]
    _pdf(tmp_path / "two.pdf", items)
    chunks = chunk_regulation_blocks(extract_blocks_from_pdf(tmp_path / "two.pdf"))
    assert [c.article_num for c in chunks] == ["Article 1", "Article 2", "Article 3", "Article 4"]
    for c in chunks:
        n = c.article_num.split()[1]
        assert set(re.findall(r"of article(\d)", c.content)) == {n}


def test_r01_article_does_not_contain_the_next_article():
    r16 = svc.svc_get_exact_article("대한보디빌딩협회", "1210.인사규정", "제16조", full=True)
    r17 = svc.svc_get_exact_article("대한보디빌딩협회", "1210.인사규정", "제17조", full=True)
    assert "채용 구비서류" not in r16.text
    assert not r17.is_error and "채용 구비서류" in r17.text


@pytest.mark.parametrize(
    "line,num",
    [
        ("SW 10.4 In all events, a swimmer when turning shall make physical contact", "SW 10.4"),
        ("SW 13.4 To determine the relative order of finish", "SW 13.4"),
        ("D 1.5.3 In the Front, Back, Reverse and Inward groups", "D 1.5.3"),
        ("Rule 6: To Score a Point, To Win a Set, and the Match", "Rule 6"),
        ("LAW 21: IN-GOAL", "Law 21"),
    ],
)
def test_r02_real_rule_heading_is_kept(line, num):
    from src.parser import _detect_chunk_header

    found = _detect_chunk_header(line)
    assert found is not None and found[1] == num


def test_r03_failed_kpc_download_is_preserved(tmp_path):
    import src.kpc_crawler as kpc
    from src.crawler import collect_failed_fallback_targets

    url, saved = "https://example.invalid/rule", "대한장애인볼링협회_경기규정_20240215.html"
    state = {"files": {url: {"saved_filename": saved}}}
    state_path = tmp_path / "state.json"
    state_path.write_text(json.dumps(state), encoding="utf-8")
    job = kpc.KpcRuleJob(org_name="대한장애인볼링협회", title="경기규정", portal_url=url)
    with patch.object(kpc, "_fetch_law_portal_doc", side_effect=TimeoutError("t")):
        result = kpc._save_kpc_doc(job, state, threading.Lock(), tmp_path)
    files, _ = collect_failed_fallback_targets([], state_path=state_path, kpc_results=[result])
    assert files == [saved]


def test_r04_pr_workflow_installs_parser_dependency():
    text = Path(".github/workflows/pr_check.yml").read_text(encoding="utf-8")
    assert "pdfplumber" in text or "pyproject.toml" in text or "pip install ." in text


def test_r06_missing_checksum_does_not_replace_db(tmp_path, monkeypatch):
    from src.mcp_server import _ensure_db_ready

    gz = tmp_path / "new.db.gz"
    with open(svc.get_db_path(), "rb") as a, gzip.open(gz, "wb", 1) as b:
        shutil.copyfileobj(a, b)
    current = tmp_path / "current.db"
    current.write_bytes(b"OLD")
    monkeypatch.setenv("SPORTS_RULES_DB_PATH", str(current))
    monkeypatch.setenv("SPORTS_RULES_DB_URL", gz.as_uri())
    try:
        _ensure_db_ready(force_download=True)
    except Exception:
        pass
    assert current.read_bytes() == b"OLD"


def test_r07_cursor_survives_redeploy_of_same_db(tmp_path):
    db = tmp_path / "same.db"
    shutil.copy2(svc.get_db_path(), db)
    first = svc.svc_list_available_regulations(org_name="대한체육회", limit=10, db_path=db)
    cursor = re.search(r'cursor="([^"]+)"', first.text).group(1)
    os.utime(db, (1, 1))  # 내용은 같고 파일 시각만 다른 재배포
    assert not svc.svc_list_available_regulations(cursor=cursor, db_path=db).is_error


def test_r08_all_ambiguous_candidates_are_reachable():
    r = svc.svc_get_exact_article("대한스쿼시연맹", "내규및지침", "부칙")
    total = int(re.search(r"총 (\d+)건", r.text).group(1))
    shown = len(re.findall(r"evidence_id=[0-9a-f]{16}", r.text))
    assert shown == total or "cursor=" in r.text
