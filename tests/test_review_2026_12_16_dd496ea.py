"""리뷰(2026-12-16, dd496ea) R01-R04 구조적 수정 및 회귀 방지 테스트 (고정 자료 기반)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from src.db_builder import (
    _extract_preamble_reg_title,
    build_database,
    normalize_doc_type,
    recover_doc_title,
)
from src.parser import chunk_regulation_blocks


def _write_parsed_fixture(
    parsed_dir: Path, fname: str, org: str, doc_type: str, eff: str, source_file: str, chunks: list[dict]
) -> None:
    (parsed_dir / fname).write_text(
        json.dumps(
            {
                "org_name": org,
                "doc_type": doc_type,
                "effective_date": eff,
                "source_file": source_file,
                "file_format": "pdf",
                "article_count": sum(1 for c in chunks if c["chunk_type"] == "article"),
                "annex_count": 0,
                "chunks": chunks,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


def test_r01_spaced_and_newline_article_citations_not_split() -> None:
    """R01: 공백 뒤 조항 인용과 단독 조항번호 줄바꿈은 새 조항으로 오분리되지 않아야 한다."""
    # 1) 괄호 제목 뒤 공백 + 접속사/항 인용
    blocks_a = [
        ("제23조(징계처분) 이 법의 위반행위자에 대한 징계처분은 스포츠공정위원회 규정", False),
        ("제31조(징계의 정도 결정) 또는 인사규정 제35조(징계)에 따라 처리해야 한다.", False),
        ("제24조(보칙) 기타 필요한 사항은 회장이 정한다.", False),
        ("제6조(선거인) 제1항에 의한 선거인은 임기시작 전이라도 자격을 유지한다.", False),
    ]
    arts_a = {c.article_num: c.content for c in chunk_regulation_blocks(blocks_a) if c.chunk_type == "article"}
    assert "제31조" not in arts_a, f"공백 뒤 접속사 인용 '제31조(...) 또는'이 오분리됨: {arts_a}"
    assert "제6조" not in arts_a, f"공백 뒤 항 인용 '제6조(...) 제1항에 의한'이 오분리됨: {arts_a}"
    assert "인사규정 제35조" in arts_a.get("제23조", ""), f"제23조 본문이 절단됨: {arts_a.get('제23조')}"

    # 2) 무제목 제N조 뒤 공백 + ①항 / 규정에 따라 / 중 “...”
    blocks_b = [
        ("제1조(설치근거) 본 위원회는 정관", False),
        ("제31조 ①항에 따라서 설치·운영하며, 위원회라 칭한다.", False),
        ("제22조(설치의무) 연맹체는 ‘연맹체 규정’", False),
        ("제47조 규정에 따라 위원회를 설치할 수 있다.", False),
        ("제23조(인용) 기존 규정의", False),
        ('제15조 중 "임원"을 "이사"로 변경한다.', False),
    ]
    arts_b = {c.article_num: c.content for c in chunk_regulation_blocks(blocks_b) if c.chunk_type == "article"}
    assert "제31조" not in arts_b and "제47조" not in arts_b and "제15조" not in arts_b, (
        f"무제목 공백 인용이 오분리됨: {list(arts_b)}"
    )
    assert "설치·운영하며" in arts_b.get("제1조", "")
    assert "설치할 수 있다" in arts_b.get("제22조", "")
    assert "변경한다" in arts_b.get("제23조", "")

    # 3) 단독 제N조 직후 줄바꿈 + 제1항에 따라 / 에 근거하여
    blocks_c = [
        ("제1조(설치근거) 이 규정은 정관", False),
        ("제37조", False),
        ("제1항에 따라 설치 운영하며 위원회라 한다.", False),
        ("제2조(기능) 위원회는 정관", False),
        ("제40조", False),
        ("에 근거하여 심판 업무를 관장한다.", False),
    ]
    arts_c = {c.article_num: c.content for c in chunk_regulation_blocks(blocks_c) if c.chunk_type == "article"}
    assert "제37조" not in arts_c and "제40조" not in arts_c, (
        f"단독 조항번호 줄바꿈 인용이 오분리됨: {arts_c}"
    )
    assert "설치 운영하며" in arts_c.get("제1조", "")
    assert "관장한다" in arts_c.get("제2조", "")


def test_r01_legitimate_articles_preserved() -> None:
    """R01 회귀 방지: 중첩 괄호 제목, 정상 공백 본문, 무제목 원문자 항, 단독 조항번호+원문자 항은 정상 분리되어야 한다."""
    blocks = [
        ("제3조 규정 제정 및 개정은 이사회 의결을 거친다.", False),
        ("제11조(총회의결 제척사유) 의장 또는 대의원이 본인에 관한 사항을 의결할 때에는 참여하지 못한다.", False),
        ("제12조(선거 위반사항 등에 대한 신고등 방법) 규정에 따라 위원회에 신고할 수 있다.", False),
        ("제15조(승단심사 신청(발급) 및 연령 구분) ① 승단심사는 연 2회 실시한다.", False),
        ("제20조", False),
        ("① 위원장은 회장이 임명한다.", False),
    ]
    arts = {c.article_num: c.content for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"}
    assert set(arts.keys()) == {"제3조", "제11조", "제12조", "제15조", "제20조"}, f"정상 조항 누락: {list(arts)}"


def test_r02a_compendium_old_edition_not_resplit_as_latest(tmp_path: Path) -> None:
    """R02(A): 300조 이상 합본 규정집 구판이 재분리되어 [최신]으로 공존하지 않아야 한다."""
    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()

    def _mk_compendium(tag: str, n: int) -> list[dict]:
        return [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": f"{tag}\n규 정 집\n인 천 광 역 시 장 애 인 체 육 회", "has_table": False},
            *[
                {"chunk_type": "article", "article_num": f"제{i}조", "article_title": "조항", "chapter": "", "content": f"제{i}조 {tag} 본문 {i}", "has_table": False}
                for i in range(1, n + 1)
            ],
        ]

    sf_2016 = "인천광역시장애인체육회_인천장애인체육회규정_20161107.pdf"
    sf_2017 = "인천광역시장애인체육회_인천장애인체육회규정_20170717.pdf"
    sf_2018 = "인천광역시장애인체육회_인천장애인체육회규정_20180213.pdf"
    _write_parsed_fixture(parsed_dir, "ic_2016.json", "인천광역시장애인체육회", "인천장애인체육회규정", "20161107", sf_2016, _mk_compendium("2016", 310))
    _write_parsed_fixture(parsed_dir, "ic_2017.json", "인천광역시장애인체육회", "인천장애인체육회규정", "20170717", sf_2017, _mk_compendium("2017", 308))
    _write_parsed_fixture(parsed_dir, "ic_2018.json", "인천광역시장애인체육회", "인천장애인체육회규정", "20180213", sf_2018, _mk_compendium("2018", 305))

    state_path = tmp_path / "crawler_state.json"
    state_path.write_text(
        json.dumps(
            {
                "files": {
                    "url_2016": {"org_name": "인천광역시장애인체육회", "title": "인천장애인체육회 규정(2016. 11. 7)", "original_filename": "인천장애인체육회규정(2016.11.7).pdf", "saved_filename": sf_2016},
                    "url_2017": {"org_name": "인천광역시장애인체육회", "title": "인천장애인체육회 규정 개정(2017. 7. 17)", "original_filename": "인천장애인체육회규정집(2017. 7. 17).pdf", "saved_filename": sf_2017},
                    "url_2018": {"org_name": "인천광역시장애인체육회", "title": "인천장애인체육회 규정 개정(2018. 2. 13)", "original_filename": "인천장애인체육회규정집2018. 2. 13.pdf", "saved_filename": sf_2018},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    out_db = tmp_path / "test_r02a.db"
    build_database(parsed_json_dir=parsed_dir, db_path=out_db, crawler_state_path=state_path)
    conn = sqlite3.connect(out_db)
    ic_latest = conn.execute(
        "SELECT doc_type, effective_date FROM regulations WHERE org_name='인천광역시장애인체육회' AND is_latest=1 ORDER BY effective_date"
    ).fetchall()
    conn.close()
    assert ic_latest == [("규정집", "20180213")], f"2016 구판 합본 규정집이 [최신]으로 공존함: {ic_latest}"


def test_r02b_distinct_same_day_reg_not_swallowed_into_parent_reg(tmp_path: Path) -> None:
    """R02(B): 별도 독립 규정(모범선수단상 규정)이 동일일 본 규정(도민체육대회규정)에 흡수·강등되지 않되, 정상 접미사 생략 판본(K3.K4리그)은 계속 통합되어야 한다."""
    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()

    sf_award = "강원특별자치도체육회_강원특별자치도민체육대회_20260313.hwp"
    sf_main = "강원특별자치도체육회_강원특별자치도민체육대회규정_20260313.hwpx"
    _write_parsed_fixture(
        parsed_dir,
        "gw_award.json",
        "강원특별자치도체육회",
        "강원특별자치도민체육대회",
        "20260313",
        sf_award,
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "강원특별자치도민체육대회 모범선수단상 규정\n제정 2016.03.15.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "취지", "chapter": "", "content": "제1조(취지) 모범선수단상 취지이다.", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "gw_main.json",
        "강원특별자치도체육회",
        "강원특별자치도민체육대회규정",
        "20260313",
        sf_main,
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "강원특별자치도민체육대회 규정\n제정 2000.01.01.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 도민체육대회 운영 목적이다.", "has_table": False},
            {"chunk_type": "article", "article_num": "제2조", "article_title": "주최", "chapter": "", "content": "제2조(주최) 체육회가 주최한다.", "has_table": False},
        ],
    )

    # 회귀 방지: K3.K4리그(구판) -> K3K4리그규정(신판) 정상 통합 유지
    sf_k3_old = "대한축구협회_K3.K4리그_20240101.pdf"
    sf_k3_new = "대한축구협회_K3K4리그규정_20250101.pdf"
    _write_parsed_fixture(
        parsed_dir,
        "k3_old.json",
        "대한축구협회",
        "K3.K4리그",
        "20240101",
        sf_k3_old,
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "K3·K4리그 규정\n2024 개정", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 구판", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "k3_new.json",
        "대한축구협회",
        "K3K4리그규정",
        "20250101",
        sf_k3_new,
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "K3·K4리그 규정\n2025 개정", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 신판", "has_table": False},
        ],
    )

    state_path = tmp_path / "crawler_state.json"
    state_path.write_text(
        json.dumps(
            {
                "files": {
                    "url_award": {"org_name": "강원특별자치도체육회", "title": "강원특별자치도민체육대회", "original_filename": "강원특별자치도민체육대회 모범선수단상 규정.hwp", "saved_filename": sf_award},
                    "url_main": {"org_name": "강원특별자치도체육회", "title": "강원특별자치도민체육대회 규정", "original_filename": "강원특별자치도민체육대회 규정.hwp", "saved_filename": sf_main},
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    out_db = tmp_path / "test_r02b.db"
    build_database(parsed_json_dir=parsed_dir, db_path=out_db, crawler_state_path=state_path)
    conn = sqlite3.connect(out_db)
    gw_latest = conn.execute(
        "SELECT doc_type, source_file FROM regulations WHERE org_name='강원특별자치도체육회' AND is_latest=1"
    ).fetchall()
    kfa_latest = conn.execute(
        "SELECT doc_type, effective_date FROM regulations WHERE org_name='대한축구협회' AND is_latest=1"
    ).fetchall()
    conn.close()
    assert len(gw_latest) == 2 and any(sf == sf_award for _, sf in gw_latest), (
        f"독립 규정(모범선수단상 규정)이 본 규정에 흡수·강등됨: {gw_latest}"
    )
    assert kfa_latest == [("K3K4리그규정", "20250101")], f"정상 판본 통합(K3.K4리그) 회귀: {kfa_latest}"


def test_r03_variant_addendum_headers_keep_enforcement_articles_in_addendum() -> None:
    """R03: 대괄호·전각꺾쇠·하이픈·줄바꿈·단일행 표 부칙 헤더 뒤의 제1조(시행일)은 본문 article이 아니라 addendum에 귀속되어야 한다."""
    blocks = [
        ("제1조(목적) 이 규정은 조직 운영을 목적으로 한다.", False),
        ("제2조(적용) 이 규정은 임직원에게 적용한다.", False),
        ("부  칙[2022. 2. 14.]", False),
        ("제1조(시행일) 이 규정은 의결한 날부터 시행한다.", False),
        ("- 부 칙 -", False),
        ("제1조(시행일) 이 개정 규정은 2023년 1월 1일부터 시행한다.", False),
        ("부 칙(", False),
        ("'24. 3. 1.)", False),
        ("제1조(시행일) 이 규정은 승인을 받은 날부터 시행한다.", False),
        ("부   칙 〈개정 2024. 12. 05.〉", False),
        ("제1조(시행일) 이 규정은 공포한 날부터 시행한다.", False),
        ("| 부칙 <제2024-12호, 2024.07.25. | > |\n| --- | --- |", True),
        ("제1조(시행일) 이 규정은 2024년 8월 1일부터 시행한다.", False),
        ("부칙(2022. 01. 18.)<신설2023.01.18.>", False),
        ("제1조(시행일) 이 개정 규정은 2023년 1월 18일부터 시행한다.", False),
    ]
    chunks = chunk_regulation_blocks(blocks)
    je1_articles = [c for c in chunks if c.chunk_type == "article" and c.article_num == "제1조"]
    assert len(je1_articles) == 1 and je1_articles[0].article_title == "목적", (
        f"변형 부칙 헤더 뒤의 시행일 조항이 본문 제1조로 누수됨: {[(c.article_num, c.article_title) for c in je1_articles]}"
    )


def test_r04_broken_and_ui_polluted_doc_titles_recovered() -> None:
    """R04: 미상규정·단체명 동일 제목·체육회관 어중 절단·조사 절단·H인기글 접미어가 정상 규정명으로 복원·정규화되어야 한다."""
    # 1) 미상규정 + 2글자 '규약'
    assert (
        recover_doc_title(
            "경상북도태권도협회",
            "미상규정",
            [{"chunk_type": "preamble", "content": "경상북도태권도협회 규약\n제정 2016.05.01."}],
        )
        == "규약"
    )
    assert _extract_preamble_reg_title("경상북도태권도협회 규약\n제정 2016.05.01.", "경상북도태권도협회") == "규약"

    # 2) doc_type == org_name
    assert (
        recover_doc_title(
            "서울특별시체육회",
            "서울특별시체육회",
            [{"chunk_type": "preamble", "content": "회장선거관리규정\n제정 2019.10.01."}],
        )
        == "회장선거관리규정"
    )

    # 3) 체육회관 어중 절단 방지 ('관관리규정' 금지) 및 기존 '관관리규정' 복원 (관리단체운영규정은 유지)
    recovered_hall = recover_doc_title(
        "부산광역시체육회",
        "PDF",
        [{"chunk_type": "preamble", "content": "부산광역시체육회관 관리규정\n제정 2020.01.01."}],
    )
    assert recovered_hall == "체육회관관리규정", f"체육회관 어중 절단 발생: {recovered_hall!r}"
    assert (
        recover_doc_title(
            "경상북도체육회",
            "관관리규정",
            [{"chunk_type": "preamble", "content": "경상북도체육회관 관리규정\n제정 2020.01.01."}],
        )
        == "체육회관관리규정"
    )
    assert (
        recover_doc_title(
            "경상북도체육회",
            "관리단체운영규정",
            [{"chunk_type": "preamble", "content": "관리단체 운영규정\n제정 2020.01.01."}],
        )
        == "관리단체운영규정"
    )

    # 4) 조사/접속사 절단 제목 복원
    assert (
        recover_doc_title(
            "서울특별시체육회",
            "각종위원회의",
            [{"chunk_type": "preamble", "content": "각종위원회의 설치 및 운영에 관한 규정\n제정 2022.02.14."}],
        )
        == "각종위원회의설치및운영에관한규정"
    )
    assert (
        recover_doc_title(
            "대한축구협회",
            "축구인윤리헌장및",
            [{"chunk_type": "preamble", "content": "축구인 윤리 헌장 및 실천 강령\n2023.12.19 이사회 승인"}],
        )
        == "축구인윤리헌장및실천강령"
    )

    # 5) 게시판 UI 접미어 'H인기글' 제거 및 말미 가운뎃점 정리
    assert normalize_doc_type("충청북도검도회", "충북검도회강습회규정H인기글", 6) == "충북검도회강습회규정"
    assert (
        recover_doc_title(
            "경상북도태권도협회",
            "미상규정",
            [{"chunk_type": "preamble", "content": "경상북도태권도협회 도장심사공정위원회 규정·\n제정 2019.05.23."}],
        )
        == "도장심사공정위원회규정"
    )
