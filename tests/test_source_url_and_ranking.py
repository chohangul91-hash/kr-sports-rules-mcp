"""v0.7.13: 원문 출처 URL 제공과 검색 순위 보정(주제 규정군·상위 기구·조항 길이·결과 독점 완화) 회귀 테스트."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src.db_builder import _load_source_url_map, _prefer_post_page_url, build_database, clean_source_url
from src.rules_service import (
    SOURCE_URL_LABEL,
    _rerank_search_rows,
    _topic_family_patterns,
    get_db_path,
    svc_compare_provisions,
    svc_get_exact_article,
    svc_search_regulations,
)


# ---------------------------------------------------------------------------
# 공통 도우미
# ---------------------------------------------------------------------------
def _write_doc(parsed_dir: Path, org: str, doc_type: str, eff: str, chunks: list[tuple[str, str, str]]) -> str:
    source_file = f"{org}_{doc_type}_{eff}.pdf"
    doc = {
        "org_name": org,
        "doc_type": doc_type,
        "effective_date": eff,
        "source_file": source_file,
        "file_format": ".pdf",
        "kordoc_converted": False,
        "article_count": len(chunks),
        "annex_count": 0,
        "chunks": [
            {
                "chunk_type": "article",
                "article_num": num,
                "article_title": title,
                "chapter": "",
                "content": body,
                "has_table": False,
            }
            for num, title, body in chunks
        ],
    }
    (parsed_dir / f"{org}_{doc_type}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    return source_file


def _write_state(path: Path, files: dict[str, dict]) -> Path:
    path.write_text(json.dumps({"updated_at": "2026-12-18T00:00:00", "files": files}, ensure_ascii=False), encoding="utf-8")
    return path


def _rows(specs: list[dict]) -> list[sqlite3.Row]:
    """재정렬 함수 단위 테스트용 sqlite3.Row 목록을 만듭니다."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    out = []
    for s in specs:
        out.append(
            conn.execute(
                "SELECT ? AS id, ? AS regulation_id, ? AS org_name, ? AS doc_type, ? AS article_num, ? AS content, ? AS rank_score",
                [
                    s["id"],
                    s.get("reg", s["id"]),
                    s.get("org", "대한검도회"),
                    s.get("doc", "인사규정"),
                    s.get("num", "제1조"),
                    s.get("content", "x"),
                    s["score"],
                ],
            ).fetchone()
        )
    return out


# ---------------------------------------------------------------------------
# 원문 출처 URL: 수집 기록 매핑
# ---------------------------------------------------------------------------
def test_clean_source_url_accepts_only_http_urls() -> None:
    assert clean_source_url(" https://www.sports.or.kr/file.do?id=1 ") == "https://www.sports.or.kr/file.do?id=1"
    assert clean_source_url("https://a.kr/f?n=%ED%95%9C") == "https://a.kr/f?n=%ED%95%9C"  # 기존 인코딩 유지
    assert clean_source_url("https://a.kr/x y") == "https://a.kr/x%20y"
    assert clean_source_url('https://a.kr/"onload') == "https://a.kr/%22onload"
    assert clean_source_url("javascript:alert(1)") == ""
    assert clean_source_url("ftp://a.kr/f") == ""
    assert clean_source_url("https://a.kr/" + "a" * 3000) == ""
    assert clean_source_url("") == ""


def test_board_attachment_links_point_to_post_page() -> None:
    """만료 토큰·리퍼러 확인으로 직접 열리지 않는 게시판 첨부 주소는 원 게시글 주소로 바꿔야 한다."""
    assert (
        _prefer_post_page_url("http://www.kfd.or.kr/bbs/download.php?bo_table=rule&wr_id=1&no=0&nonce=abc")
        == "http://www.kfd.or.kr/bbs/board.php?bo_table=rule&wr_id=1"
    )
    assert (
        _prefer_post_page_url(
            "https://kiha.or.kr/?page_id=5927&uid=691&pageid=1&action=kboard_file_download&kboard-file-download-nonce=5f&file=file1"
        )
        == "https://kiha.or.kr/?page_id=5927&uid=691&mod=document"
    )
    assert _prefer_post_page_url("https://a.kr/download.php?id=3") == "https://a.kr/download.php?id=3"
    assert _prefer_post_page_url("https://a.kr/rules.pdf") == "https://a.kr/rules.pdf"


def test_source_url_map_splits_multi_file_posts_and_reads_intl_keys(tmp_path: Path) -> None:
    """게시글 1건에 묶인 여러 파일은 같은 URL로, 파일명 키 기록은 source_url 필드로 매핑해야 한다."""
    state = _write_state(
        tmp_path / "state.json",
        {
            "https://org.kr/download?id=7": {
                "saved_filename": "대한A협회_정관_20260101.hwp, 대한A협회_인사규정_20250101.hwp",
                "updated_at": "2026-12-14T10:00:00",
            },
            "국제B연맹(BB)_Rules_20260101.pdf": {
                "source_url": "https://bb.org/rules.pdf",
                "updated_at": "2026-12-14T10:00:00",
            },
            "https://old.kr/f?id=1": {"saved_filename": "대한C회_규약_20200101.hwp", "updated_at": "2026-12-01T00:00:00"},
            "https://new.kr/f?id=2": {"saved_filename": "대한C회_규약_20200101.hwp", "updated_at": "2026-12-14T00:00:00"},
            "javascript:void(0)": {"saved_filename": "대한D회_정관_20200101.hwp", "updated_at": "2026-12-14T00:00:00"},
        },
    )
    m = _load_source_url_map(state)
    assert m["대한A협회_정관_20260101.hwp"] == "https://org.kr/download?id=7"
    assert m["대한A협회_인사규정_20250101.hwp"] == "https://org.kr/download?id=7"
    assert m["국제B연맹(BB)_Rules_20260101.pdf"] == "https://bb.org/rules.pdf"
    assert m["대한C회_규약_20200101.hwp"] == "https://new.kr/f?id=2"
    assert "대한D회_정관_20200101.hwp" not in m


def test_build_database_assigns_source_url_with_unique_suffix_fallback(tmp_path: Path) -> None:
    """정확한 파일명 매핑과, 같은 게시판을 공유해 단체명 접두어만 다른 기록의 유일 매핑을 모두 반영해야 한다."""
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    sf_exact = _write_doc(parsed, "대한검도회", "정관", "20260101", [("제1조", "목적", "이 정관은 대한검도회의 운영을 정한다.")])
    sf_suffix = _write_doc(parsed, "대한보디빌딩협회", "회계규정", "20250527", [("제1조", "목적", "이 규정은 회계를 정한다.")])
    sf_none = _write_doc(parsed, "대한궁도협회", "홍보규정", "20240101", [("제1조", "목적", "이 규정은 홍보를 정한다.")])
    sf_other_sport = _write_doc(parsed, "대한궁도협회", "정관", "20260415", [("제1조", "목적", "이 정관은 궁도 단체를 정한다.")])
    state = _write_state(
        tmp_path / "state.json",
        {
            "https://kumdo.org/rule?id=1": {"saved_filename": sf_exact, "updated_at": "2026-12-14T00:00:00"},
            "https://cdn.example.com/acc.pdf": {
                "saved_filename": "전라남도보디빌딩협회_회계규정_20250527.pdf",
                "updated_at": "2026-12-14T00:00:00",
            },
            # 종목이 다른 단체의 '정관_20260415' 파일: 궁도협회 정관에 잇지 않아야 한다
            "https://swim.example.com/bylaws.hwp": {
                "saved_filename": "대한수영연맹_정관_20260415.hwp",
                "updated_at": "2026-12-14T00:00:00",
            },
            "https://www.kyungkum.org/doc/스포츠공정위원회 규정(2026년).hwp": {
                "saved_filename": sf_none,
                "updated_at": "2026-12-14T00:00:00",
            },
        },
    )
    db = tmp_path / "t.db"
    summary = build_database(parsed_json_dir=parsed, db_path=db, crawler_state_path=state, as_of="20261218")
    conn = sqlite3.connect(db)
    urls = dict(conn.execute("SELECT source_file, source_url FROM regulations").fetchall())
    idx = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    conn.close()
    assert urls[sf_exact] == "https://kumdo.org/rule?id=1"
    assert urls[sf_suffix] == "https://cdn.example.com/acc.pdf"
    # 공백·한글이 든 원본 주소는 버리지 않고 퍼센트 인코딩해 클릭 가능한 링크로 둔다
    assert urls[sf_none].startswith("https://www.kyungkum.org/doc/%EC%8A%A4")
    assert " " not in urls[sf_none] and urls[sf_none].endswith(".hwp")
    assert urls[sf_other_sport] == ""
    assert summary["source_url_count"] == 3
    assert "idx_articles_regulation" in idx


# ---------------------------------------------------------------------------
# 원문 출처 URL: 도구 응답 표시 및 구버전 DB 호환
# ---------------------------------------------------------------------------
def _build_url_db(tmp_path: Path) -> Path:
    parsed = tmp_path / "parsed"
    parsed.mkdir()
    sf1 = _write_doc(
        parsed,
        "대한검도회",
        "스포츠공정위원회규정",
        "20260101",
        [("제1조", "목적", "이 규정은 징계 절차를 정한다."), ("제2조", "징계", "폭력 행위자는 징계한다.")],
    )
    sf2 = _write_doc(parsed, "대한궁도협회", "스포츠공정위원회규정", "20260101", [("제1조", "징계", "폭력 행위자는 징계한다.")])
    state = _write_state(
        tmp_path / "state.json",
        {
            "https://kumdo.org/rule?id=9": {"saved_filename": sf1, "updated_at": "2026-12-14T00:00:00"},
            "https://archery.or.kr/f?id=3": {"saved_filename": sf2, "updated_at": "2026-12-14T00:00:00"},
        },
    )
    db = tmp_path / "u.db"
    build_database(parsed_json_dir=parsed, db_path=db, crawler_state_path=state, as_of="20261218")
    return db


def test_tools_show_source_url_once_per_regulation(tmp_path: Path) -> None:
    db = _build_url_db(tmp_path)
    res = svc_search_regulations(query="징계", org_name="대한검도회", db_path=db, as_of="20261218")
    assert res.is_error is False
    assert res.text.count(f"{SOURCE_URL_LABEL}: https://kumdo.org/rule?id=9") == 1

    ex = svc_get_exact_article(
        org_name="대한검도회", doc_type="스포츠공정위원회규정", article_num="제2조", db_path=db, as_of="20261218"
    )
    assert ex.is_error is False
    assert f"{SOURCE_URL_LABEL}: https://kumdo.org/rule?id=9" in ex.text

    cmp = svc_compare_provisions(topic="폭력", org_list=["대한검도회", "대한궁도협회"], db_path=db, as_of="20261218")
    assert cmp.is_error is False
    assert "https://kumdo.org/rule?id=9" in cmp.text and "https://archery.or.kr/f?id=3" in cmp.text


def test_tools_work_on_legacy_db_without_source_url_column(tmp_path: Path) -> None:
    """source_url 열이 없는 이전 DB(db-latest 구버전)에서도 오류 없이 URL 줄만 생략해야 한다."""
    db = _build_url_db(tmp_path)
    conn = sqlite3.connect(db)
    conn.execute("ALTER TABLE regulations DROP COLUMN source_url")
    conn.commit()
    conn.close()
    res = svc_search_regulations(query="징계", org_name="대한검도회", db_path=db, as_of="20261218")
    assert res.is_error is False and SOURCE_URL_LABEL not in res.text
    ex = svc_get_exact_article(
        org_name="대한검도회", doc_type="스포츠공정위원회규정", article_num="제2조", db_path=db, as_of="20261218"
    )
    assert ex.is_error is False and SOURCE_URL_LABEL not in ex.text


# ---------------------------------------------------------------------------
# 검색 순위 보정: 단위 테스트
# ---------------------------------------------------------------------------
def test_topic_family_patterns() -> None:
    assert "공정위원회" in _topic_family_patterns("승부조작 징계")
    assert "공정위원회" in _topic_family_patterns("선수 음주운전")
    assert _topic_family_patterns("국가대표 선발") == ["선발"]
    assert "doping" in _topic_family_patterns("doping test")
    assert _topic_family_patterns("offside") == []


def test_rerank_prefers_topic_regulation_family() -> None:
    rows = _rows(
        [
            {"id": 1, "doc": "인사규정", "score": -5.0},
            {"id": 2, "doc": "스포츠공정위원회규정", "score": -4.0},
        ]
    )
    out = _rerank_search_rows(rows, _topic_family_patterns("음주운전 징계"), scoped=True)
    assert [r["id"] for r in out] == [2, 1]


def test_rerank_softens_length_penalty_for_long_tables() -> None:
    rows = _rows(
        [
            {"id": 1, "score": -5.0, "content": "가" * 300},
            {"id": 2, "score": -4.0, "content": "가" * 5300},
        ]
    )
    out = _rerank_search_rows(rows, [], scoped=True)
    assert [r["id"] for r in out] == [2, 1]


def test_rerank_does_not_boost_long_addenda() -> None:
    """부칙(개정 이력)은 길어도 길이 보정을 받지 않아 본문 조항을 앞지르지 않아야 한다."""
    rows = _rows(
        [
            {"id": 1, "score": -5.0, "num": "제23조", "content": "가" * 300},
            {"id": 2, "score": -4.0, "num": "부칙", "content": "가" * 5300},
        ]
    )
    assert [r["id"] for r in _rerank_search_rows(rows, [], scoped=True)] == [1, 2]


def test_rerank_umbrella_boost_only_when_org_not_specified() -> None:
    specs = [
        {"id": 1, "org": "대한검도회", "score": -5.0},
        {"id": 2, "org": "대한체육회", "score": -4.0},
    ]
    assert [r["id"] for r in _rerank_search_rows(_rows(specs), [], scoped=False)] == [2, 1]
    assert [r["id"] for r in _rerank_search_rows(_rows(specs), [], scoped=True)] == [1, 2]


def test_rerank_guarantees_umbrella_governing_rule_slot_when_unscoped() -> None:
    """단체 미지정 주제어 질문에서는 상위 기구의 관할 규정 1건이 2위 안에 와야 하고, 단체 지정 시에는 적용하지 않는다."""
    specs = [
        {"id": 1, "reg": 1, "org": "전라남도장애인체육회", "doc": "징계규정", "score": -10.0},
        {"id": 2, "reg": 2, "org": "경기도체육회", "doc": "징계의양정에관한규정", "score": -9.9},
        {"id": 3, "reg": 3, "org": "제주특별자치도체육회", "doc": "징계내규", "score": -9.8},
        {"id": 4, "reg": 4, "org": "대한체육회", "doc": "스포츠공정위원회규정", "score": -1.0},
    ]
    pats = _topic_family_patterns("음주운전")
    out = [r["id"] for r in _rerank_search_rows(_rows(specs), pats, scoped=False)]
    assert out.index(4) == 1 and out[0] == 1 and len(out) == 4
    # 주제어가 없으면 보장하지 않음
    out_nofam = [r["id"] for r in _rerank_search_rows(_rows(specs), [], scoped=False)]
    assert out_nofam.index(4) == 3
    # 이미 1위면 그대로
    specs_top = [{**specs[3], "score": -30.0}, *specs[:3]]
    assert [r["id"] for r in _rerank_search_rows(_rows(specs_top), pats, scoped=False)][0] == 4


def test_rerank_limits_single_regulation_and_org_dominance() -> None:
    same_reg = [{"id": i, "reg": 100, "score": -10.0 + i * 0.1} for i in range(1, 6)]
    other = [{"id": 9, "reg": 200, "score": -1.0}]
    out = _rerank_search_rows(_rows(same_reg + other), [], scoped=True)
    assert [r["id"] for r in out][:4] == [1, 2, 3, 9]
    assert len(out) == 6  # 넘친 결과는 버리지 않고 뒤로 보냄

    multi_org = [{"id": i, "reg": i, "org": "대한검도회", "score": -10.0 + i * 0.1} for i in range(1, 4)]
    multi_org.append({"id": 8, "reg": 8, "org": "대한궁도협회", "score": -1.0})
    out2 = _rerank_search_rows(_rows(multi_org), [], scoped=False)
    assert [r["id"] for r in out2][:3] == [1, 2, 8]


# ---------------------------------------------------------------------------
# 검색 순위 보정: 실제 DB 회귀 (전제 데이터가 없으면 건너뜀)
# ---------------------------------------------------------------------------
def _real_db() -> Path | None:
    path = get_db_path()
    return path if path.exists() else None


def _real_has(path: Path, org: str, doc_type: str, term: str) -> bool:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT 1 FROM articles WHERE org_name=? AND doc_type=? AND is_latest=1 AND content LIKE ? LIMIT 1",
            [org, doc_type, f"%{term}%"],
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def _top_doc_types(res_text: str) -> list[str]:
    out = []
    for line in res_text.splitlines():
        if line.startswith("### "):
            out.append(line.split("] ", 1)[1].split(" (", 1)[0])
    return out


@pytest.mark.parametrize(
    ("query", "within"),
    [("음주운전 징계", 3), ("음주운전", 5), ("승부조작", 5), ("선수 음주운전", 2)],
)
def test_real_db_discipline_queries_surface_sports_fairness_rules(query: str, within: int) -> None:
    """대한체육회 징계 관련 질문에서 선수 징계 근거인 스포츠공정위원회규정이 상위권에 있어야 한다."""
    db = _real_db()
    term = query.split()[-1] if query != "음주운전 징계" else "음주운전"
    if db is None or not _real_has(db, "대한체육회", "스포츠공정위원회규정", term):
        pytest.skip("실제 DB 또는 전제 조항 없음")
    res = svc_search_regulations(query=query, org_name="대한체육회", db_path=db)
    assert res.is_error is False
    assert "스포츠공정위원회규정" in _top_doc_types(res.text)[:within], res.text[:600]


@pytest.mark.parametrize("query", ["승부조작", "음주운전", "편파판정", "출전정지 기간"])
def test_real_db_unscoped_discipline_queries_surface_ksoc_standard(query: str) -> None:
    """단체 미지정 징계 주제 질문에서 모든 회원단체에 적용되는 대한체육회 스포츠공정위원회규정이 2위 안에 있어야 한다."""
    db = _real_db()
    if db is None or not _real_has(db, "대한체육회", "스포츠공정위원회규정", query.split()[0]):
        pytest.skip("실제 DB 또는 전제 조항 없음")
    res = svc_search_regulations(query=query, db_path=db)
    assert res.is_error is False
    heads = [ln for ln in res.text.splitlines() if ln.startswith("### ")][:2]
    assert any("[대한체육회] 스포츠공정위원회규정" in h for h in heads), res.text[:800]


def test_real_db_existing_good_rankings_are_kept() -> None:
    db = _real_db()
    if db is None or not _real_has(db, "국제축구평의회(IFAB)", "LawsOfTheGame", "offside"):
        pytest.skip("실제 DB 또는 전제 조항 없음")
    off = svc_search_regulations(query="오프사이드", org_name="IFAB", db_path=db)
    assert "Law 11" in off.text.split("### 2.")[0]
    if _real_has(db, "대한태권도협회", "국가대표선발규정", "선발"):
        tkd = svc_search_regulations(query="국가대표 선발", org_name="태권도", db_path=db)
        assert _top_doc_types(tkd.text)[0] == "국가대표선발규정"
