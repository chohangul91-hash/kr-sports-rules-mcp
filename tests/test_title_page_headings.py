"""조항마다 표지 페이지를 둔 규정집(IFAB 경기규칙) 청킹 회귀 테스트."""

from __future__ import annotations

from typing import Any

from src.parser import (
    HEADING_MARK,
    HEADING_SEP,
    _find_title_page_headings,
    chunk_regulation_blocks,
)


class _Page:
    width = 400

    def __init__(self, *words: tuple[str, float, float, float]) -> None:
        self._words = [
            {"text": t, "size": size, "x0": x, "x1": x + 10, "top": top} for t, size, x, top in words
        ]
        self.chars = [{"size": w["size"]} for w in self._words]

    def extract_words(self, **_: Any) -> list[dict[str, Any]]:
        return [dict(w) for w in self._words]


def _book(numbers: list[int]) -> list[_Page]:
    pages = []
    for n in numbers:
        pages.append(_Page(("Law", 45, 120, 320), (str(n), 232, 110, 350)))
        pages.append(_Page(("Title", 33, 57, 64), (str(n), 33, 120, 64), ("Offpage", 33, -300, 64), ("body", 9, 57, 120)))
    return pages


def test_title_pages_are_found_only_for_complete_sequences() -> None:
    headings = _find_title_page_headings(_book([1, 2, 3, 4, 5]))
    assert list(headings.values()) == [(f"Law {n}", f"Title {n}") for n in range(1, 6)]
    assert _find_title_page_headings(_book([1, 2, 3])) == {}
    assert _find_title_page_headings(_book([1, 2, 4, 5, 6])) == {}


def test_references_inside_body_do_not_split_title_page_books() -> None:
    chunks = chunk_regulation_blocks([
        (f"{HEADING_MARK}Law 7{HEADING_SEP}The Duration of the Match", False),
        ("1. Periods of play", False),
        ("Law 3 – The Players", False),
        (f"{HEADING_MARK}Glossary{HEADING_SEP}", False),
        ("Law 11 Offside", False),
    ])
    assert [(c.chunk_type, c.article_num, c.article_title) for c in chunks] == [
        ("article", "Law 7", "The Duration of the Match"),
        ("annex", "Glossary", ""),
    ]
    assert "Law 3 – The Players" in chunks[0].content
    # 표지가 없는 일반 문서는 기존 방식대로 나뉨
    plain = chunk_regulation_blocks([("Law 3 – The Players", False), ("body", False), ("Law 4 – Equipment", False)])
    assert [c.article_num for c in plain] == ["Law 3", "Law 4"]


def test_ifab_laws_of_the_game_law_1_to_17_unique_in_db() -> None:
    """실제 DB의 IFAB LawsOfTheGame에서 Law 1~Law 17이 각 1건씩 온전하게 존재해야 한다 (R05)."""
    import sqlite3
    from src.rules_service import get_db_path, svc_get_exact_article

    conn = sqlite3.connect(f"file:{get_db_path()}?mode=ro", uri=True)
    counts = dict(
        conn.execute(
            """
            SELECT article_num, COUNT(*) FROM articles
            WHERE org_name = '국제축구평의회(IFAB)' AND doc_type = 'LawsOfTheGame' AND is_latest = 1
            GROUP BY article_num
            """
        ).fetchall()
    )
    conn.close()
    for n in range(1, 18):
        assert counts.get(f"Law {n}") == 1, f"IFAB Law {n} 건수 이상: {counts.get(f'Law {n}')}"
    r11 = svc_get_exact_article("국제축구평의회(IFAB)", "LawsOfTheGame", "Law 11")
    assert not r11.is_error and "Offside" in r11.text
