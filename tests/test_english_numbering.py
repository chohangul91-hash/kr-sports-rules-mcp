"""영문 번호 조항 나누기: 제목이 긴 조항, 줄이 바뀐 참조, 목차, 조항 조회."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from src import parser
from src.db_builder import build_database
from src.rules_service import svc_get_exact_article

ORG, DOC = "한국도핑방지위원회", "세계도핑방지규약"
CODE = """The Code
2.1. Presence of a Prohibited Substance ······· 14
2.2. Use or Attempted Use ······· 14
ARTICLE 2 ANTI-DOPING RULE VIOLATIONS
The purpose of Article 2 is to specify the circumstances.
2.1 Presence of a Prohibited Substance or its Metabolites or Markers in an Athlete’s Sample
2.1.1 It is the Athletes’ personal duty to ensure that no Prohibited Substance enters their bodies.
2.1.2 Sufficient proof is established where the Anti-Doping Organization notifies the Athlete of an
Article 2.1 anti-doping rule violation charge. If after such notice the Athlete admits it.
2.2 Use or Attempted Use by an Athlete of a Prohibited Substance or a Prohibited Method 9
The success or failure of the Use is not material.
2.3 Evading, Refusing or Failing to Submit to Sample Collection by an Athlete
Evading Sample collection without compelling justification.
2.4 Whereabouts Failures
Any combination of three missed tests, as set out in
Article 5.3 of the International Standard for Results Management.
2.5 Possession
Possession by an Athlete.
ARTICLE 3 PROOF OF DOPING
3.1 Burdens and Standards of Proof
The burden is on the Anti-Doping Organization.
3.2 Methods of Establishing Facts
Facts may be established by any reliable means.
ARTICLE 9 AUTOMATIC DISQUALIFICATION OF INDIVIDUAL RESULTS
A violation automatically leads to Disqualification.
ARTICLE 22 INVOLVEMENT OF GOVERNMENTS
Each government’s commitment will be evidenced by its signature.
22.1 Each government should take all actions necessary to comply with the UNESCO Convention.
22.2 Each government should put in place legislation for cooperation.
22.3 Each government should encourage timely sharing of information.
ARTICLE 23 Interpretation of the Code
23.1 The official text of the Code shall be maintained by WADA.
23.2 The comments annotating various provisions shall be used to interpret the Code.
"""


def _chunks(text: str) -> dict[str, parser.ParsedChunk]:
    chunks = parser.chunk_regulation_blocks([(text, False)])
    nums = [c.article_num for c in chunks if c.chunk_type == "article"]
    assert len(nums) == len(set(nums)), nums
    squeezed = "".join("".join(c.content.split()) for c in chunks)
    assert squeezed == "".join(text.split()), "나누는 과정에서 글자가 사라지거나 늘어남"
    return {c.article_num: c for c in chunks}


def test_long_titles_and_unnumbered_neighbours_become_articles() -> None:
    got = _chunks(CODE)
    assert [n for n in got if n.split()[-1].startswith("2")] == [
        "Article 2", "Rule 2.1", "Rule 2.2", "Rule 2.3", "Rule 2.4", "Rule 2.5", "Article 22", "Rule 22.1", "Rule 22.2", "Rule 22.3",
        "Article 23", "Rule 23.1", "Rule 23.2",
    ]  # fmt: skip
    assert got["Rule 2.1"].article_title.startswith("Presence of a Prohibited Substance")
    assert got["Rule 2.2"].article_title.endswith("Prohibited Method"), "각주 번호 9는 제목이 아님"
    assert got["Rule 22.1"].article_title == "", "문장의 첫 줄은 제목이 아님"


def test_wrapped_references_stay_in_the_sentence() -> None:
    got = _chunks(CODE)
    assert "Article 2.1" not in got and "Article 5.3" not in got
    assert "Article 2.1 anti-doping rule violation charge" in got["Rule 2.1"].content
    assert "Article 5.3 of the International Standard" in got["Rule 2.4"].content


def test_paragraph_numbers_that_do_not_match_the_article_are_not_split() -> None:
    body = "\n".join(
        f"Article {n} Horses\nGeneral provisions apply.\n1.1 Horses must be registered.\n1.2 Horses must be fit.\n1.3 Horses must be clean." for n in range(100, 107)
    )
    chunks = parser.chunk_regulation_blocks([(body, False)])
    assert [c.article_num for c in chunks] == [f"Article {n}" for n in range(100, 107)]


def test_genuine_heading_after_a_dangling_line_is_kept() -> None:
    body = "\n".join(f"Article {n} Topic\nSubject to the General Regulations and" for n in range(1, 8))
    assert [c.article_num for c in parser.chunk_regulation_blocks([(body, False)])] == [f"Article {n}" for n in range(1, 8)]


@pytest.fixture
def code_db(tmp_path: Path) -> Path:
    chunks = [asdict(c) for c in parser.chunk_regulation_blocks([(CODE, False)])]
    doc = dict(org_name=ORG, doc_type=DOC, effective_date="20220609", source_file=f"{ORG}_{DOC}_20220609.pdf", file_format=".pdf",
               kordoc_converted=False, article_count=len(chunks), annex_count=0, chunks=chunks)  # fmt: skip
    (tmp_path / "parsed").mkdir()
    (tmp_path / "parsed" / "code.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    db = tmp_path / "rules.db"
    build_database(parsed_json_dir=tmp_path / "parsed", db_path=db)
    return db


def _get(db: Path, num: str) -> str:
    res = svc_get_exact_article(org_name=ORG, doc_type=DOC, article_num=num, db_path=db)
    assert not res.is_error, res.text
    return res.text


@pytest.mark.parametrize("num", ["2.1", "Article 2.1", "Rule 2.1", "제2.1조"])
def test_lookup_accepts_every_way_of_writing_the_number(code_db: Path, num: str) -> None:
    assert "Presence of a Prohibited Substance" in _get(code_db, num)


def test_lookup_of_an_inner_number_shows_the_parent_article(code_db: Path) -> None:
    text = _get(code_db, "2.1.2")
    assert "Rule 2.1에 포함된 세부 번호" in text and "2.1.2 Sufficient proof" in text
    missing = svc_get_exact_article(org_name=ORG, doc_type=DOC, article_num="2.1.9", db_path=code_db)
    assert missing.is_error and missing.error_code == "NOT_FOUND"


def test_parent_article_lists_its_sub_articles(code_db: Path) -> None:
    text = _get(code_db, "제22조")
    assert "하위 세부 조항" in text and "Rule 22.1" in text and "Rule 22.3" in text
