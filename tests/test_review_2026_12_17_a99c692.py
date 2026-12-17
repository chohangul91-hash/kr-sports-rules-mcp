"""리뷰(2026-12-17, a99c692) R01-R04 구조적 수정 및 회귀 방지 테스트.

주간 갱신이나 외부 네트워크에 의존하지 않도록 고정 픽스처 단위 테스트와
로컬 DB(SPORTS_RULES_DB_PATH) 검증 테스트를 함께 제공합니다.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src import rules_service
from src.db_builder import build_database, recover_doc_meta
from src.parser import _detect_column_gutters, chunk_regulation_blocks


def _write_parsed_fixture(
    parsed_dir: Path,
    fname: str,
    org: str,
    doc_type: str,
    eff: str,
    source_file: str,
    chunks: list[dict],
) -> None:
    (parsed_dir / fname).write_text(
        json.dumps(
            {
                "org_name": org,
                "doc_type": doc_type,
                "effective_date": eff,
                "source_file": source_file,
                "file_format": Path(source_file).suffix.lstrip(".") or "pdf",
                "article_count": sum(1 for c in chunks if c["chunk_type"] == "article"),
                "annex_count": 0,
                "chunks": chunks,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )


# ---------------------------------------------------------------------------
# R01 [P0]: 시행일 역추출(전문+부칙 병행) 및 게시일 역전 차단
# ---------------------------------------------------------------------------


def test_r01a_stale_filename_date_must_not_invert_latest_edition(tmp_path: Path) -> None:
    """R01(A): 구판이 늦게 게시되어 파일명 날짜가 더 크더라도 본문 개정·부칙일이 더 최신인 판본이 is_latest=1이 되어야 한다."""
    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()

    # 2017년 구판 HWP가 2025-04-01(신판 개정일 2025-02-27보다도 뒤!)에 업로드된 극단 사례까지 검증
    _write_parsed_fixture(
        parsed_dir,
        "old_2017.json",
        "울산광역시장애인체육회",
        "상벌위원회규정",
        "20250401",
        "울산광역시장애인체육회_상벌위원회규정_20250401.hwp",
        [
            {
                "chunk_type": "preamble",
                "article_num": "전문",
                "article_title": "",
                "chapter": "",
                "content": "상벌위원회 규정\n제 정 2008. 4. 8.\n개 정 2017. 2. 14.",
                "has_table": False,
            },
            {
                "chunk_type": "article",
                "article_num": "제12조",
                "article_title": "징계양정의 기준",
                "chapter": "",
                "content": "제12조(징계양정의 기준) 구판 단일 항 본문이다.",
                "has_table": False,
            },
            {
                "chunk_type": "addendum",
                "article_num": "부칙",
                "article_title": "부칙",
                "chapter": "",
                "content": "부 칙 <2017. 2. 14.>\n제1조(시행일) 이 규정은 의결된 날부터 시행한다.",
                "has_table": False,
            },
        ],
    )
    # 2025-02-27 개정 신판 PDF가 2025-01-04 게시일로 저장됨
    _write_parsed_fixture(
        parsed_dir,
        "new_2025.json",
        "울산광역시장애인체육회",
        "상벌위원회규정",
        "20250104",
        "울산광역시장애인체육회_상벌위원회규정_20250104.pdf",
        [
            {
                "chunk_type": "preamble",
                "article_num": "전문",
                "article_title": "",
                "chapter": "",
                "content": "상벌위원회 규정\n제 정 2008. 4. 8.\n개 정 2017. 2. 14.\n개 정 2025. 2. 27.",
                "has_table": False,
            },
            {
                "chunk_type": "article",
                "article_num": "제12조",
                "article_title": "징계양정의 기준",
                "chapter": "",
                "content": "제12조(징계양정의 기준) ① 구판 항 본문.\n② 동일 위반행위 2배 이상 가중. <신설 2025.2.27.>",
                "has_table": False,
            },
            {
                "chunk_type": "addendum",
                "article_num": "부칙",
                "article_title": "부칙",
                "chapter": "",
                "content": "부 칙 <2025. 2. 27.>\n제1조(시행일) 이 규정은 이사회에서 의결된 날부터 시행한다.",
                "has_table": False,
            },
        ],
    )

    out_db = tmp_path / "r01a.db"
    build_database(parsed_json_dir=parsed_dir, db_path=out_db, as_of="20261217")
    conn = sqlite3.connect(out_db)
    rows = conn.execute(
        "SELECT source_file, effective_date, is_latest FROM regulations WHERE org_name='울산광역시장애인체육회' ORDER BY effective_date"
    ).fetchall()
    conn.close()
    assert rows == [
        ("울산광역시장애인체육회_상벌위원회규정_20250401.hwp", "20170214", 0),
        ("울산광역시장애인체육회_상벌위원회규정_20250104.pdf", "20250227", 1),
    ], f"구판/신판 시행일 복구 또는 최신본 선정 오류: {rows}"


def test_r01b_recover_doc_meta_must_use_newer_preamble_revision_date_when_addendum_exists() -> None:
    """R01(B): 부칙에 과거 제정일만 남아 있더라도 전문 개정연혁의 최신 개정일을 함께 반영해야 한다."""
    chunks = [
        {
            "chunk_type": "preamble",
            "content": "법제·상벌위원회규정\n제 정 2011. 01. 28.\n전면개정 2022. 02. 16.\n개 정 2024. 09. 06.",
        },
        {
            "chunk_type": "article",
            "content": "제1조(목적) 이 규정은 법제·상벌위원회 운영을 목적으로 한다.",
        },
        {
            "chunk_type": "addendum",
            "content": "부 칙 <2011. 01. 28.>\n제1조(시행일) 이 규정은 승인받은 날부터 시행한다.",
        },
    ]
    _, eff = recover_doc_meta(
        org_name="대한장애인사격연맹",
        doc_type="법제상벌위원회규정",
        effective_date="20261213",
        source_file="대한장애인사격연맹_법제상벌위원회규정_20261213.pdf",
        chunks=chunks,
        as_of="20261217",
    )
    assert eff == "20240906", f"전문 최신 개정일(20240906)을 누락하고 부칙 구일자를 채택함: {eff}"


def test_r01c_external_statute_date_in_preamble_not_adopted() -> None:
    """R01 회귀 방지: 전문에 인용된 외부 법률(국민체육진흥법 등) 개정일은 규정 시행일로 오채택되지 않아야 한다."""
    chunks = [
        {
            "chunk_type": "preamble",
            "content": (
                "장학금지급규정\n"
                "제정 2020. 03. 10.\n"
                "국민체육진흥법 개정 2026. 05. 01. 에 따른 참고 안내\n"
            ),
        },
        {
            "chunk_type": "addendum",
            "content": "부 칙 <2020. 03. 10.>\n제1조(시행일) 이 규정은 의결된 날부터 시행한다.",
        },
    ]
    _, eff = recover_doc_meta(
        org_name="테스트협회",
        doc_type="장학금지급규정",
        effective_date="20200310",
        source_file="테스트협회_장학금지급규정_20200310.pdf",
        chunks=chunks,
        as_of="20261217",
    )
    assert eff == "20200310"


# ---------------------------------------------------------------------------
# R02 [P0]: 부속 계약서·서식 및 신·구조문대비표의 본문 article 누수 차단
# ---------------------------------------------------------------------------


def test_r02a_post_addendum_contract_clauses_must_not_leak_as_articles() -> None:
    """R02(A): 부칙·별표 뒤에 첨부된 위·수탁계약서 및 근로계약서 서식 조항은 본문 article로 누수되지 않아야 한다."""
    blocks = [
        ("제1조(목적) 이 내규는 전국체전 종목단체 관리자 지원 기준을 정한다.", False),
        ("제6조(지원금 정산) 지원금은 대회 종료 후 정산한다.", False),
        ("부 칙", False),
        ("제1조(시행일) 이 내규는 의결한 날부터 시행한다.", False),
        ("[별지 제1호 서식]", False),
        ("근 로 계 약 서", False),
        ('갑과 을은 아래와 같이 위·수탁계약(이하 "본계약"이라 한다)을 체결하고 약정한다.', False),
        ("제1조(목적) 본 계약은 관리자 위탁 업무에 관한 사항을 정한다.", False),
        ("제7조(위탁자와 수탁자의 지위 등) 수탁자는 선량한 관리자의 의무를 다한다.", False),
        ("제8조(금지사항 및 책임) 수탁자는 권리를 양도할 수 없다.", False),
    ]
    arts = [c.article_num for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    assert "제7조" not in arts and "제8조" not in arts and arts.count("제1조") == 1, (
        f"부속 계약서 조항이 규정 본문 article로 누수됨: {arts}"
    )


def test_r02a_agreement_after_annex_and_compendium_transition_preserved() -> None:
    """R02 회귀 방지: 별표 뒤 합의서·계약서 조항은 차단하되 합본 규정집 내 다음 규정의 제1조(목적)는 정상 분리되어야 한다."""
    blocks = [
        ("제1조(목적) 이 규정은 사무처 운영에 관한 사항을 정한다.", False),
        ("부 칙", False),
        ("제1조(시행일) 이 규정은 공포한 날부터 시행한다.", False),
        ("[별표 제1호] 경조사 휴가일수", False),
        ("보상휴가제 합의서", False),
        ("제1조(적용대상) 보상휴가제 적용 대상은 직원이다.", False),
        ("제4조(보상휴가 사용) 본 합의서에 따라 사용한다.", False),
        ("인사관리규정", False),
        ("제1조(목적) 이 규정은 직원의 인사에 관한 사항을 정함을 목적으로 한다.", False),
        ("제2조(적용범위) 이 규정은 전 직원에게 적용한다.", False),
    ]
    arts = [(c.article_num, c.article_title) for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    assert ("제4조", "보상휴가 사용") not in arts
    assert ("제1조", "적용대상") not in arts
    assert arts == [("제1조", "목적"), ("제1조", "목적"), ("제2조", "적용범위")]


def test_r02b_amendment_comparison_table_stubs_must_not_leak_as_articles() -> None:
    """R02(B): 문서 앞머리 신·구조문대비표의 '생략'/'현행과 같음' 조각은 본문 article로 적재되지 않아야 한다."""
    blocks = [
        ("「계약규정」 일부 개정", False),
        ("신·구조문대비표", False),
        ('제8조의2(수의계약의 체결 제한)\n① "생략"\n1.~3. "생략"\n<신설>\n② "생략"', False),
        ("제11조(보증금의 면제)\n① 현행과 같음", False),
        ("부칙<'26.9.1.>", False),
        ("제1조(시행일) 이 규정은 승인을 받은 날부터 시행한다.", False),
        ("계약규정", False),
        ("제정 2021. 12. 15.", False),
        ("제1조(목적) 이 규정은 계약 업무의 기준을 정한다.", False),
        ("제8조의2(수의계약의 체결 제한) ① 회계책임원은 수의계약을 제한한다.", False),
        ("제11조(보증금의 면제) ① 입찰보증금을 면제할 수 있다.", False),
    ]
    arts = [c for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    art_8_2 = [c for c in arts if c.article_num == "제8조의2"]
    art_11 = [c for c in arts if c.article_num == "제11조"]
    assert len(art_8_2) == 1 and "생략" not in art_8_2[0].content, (
        f"신·구조문대비표 조각이 본문 article로 누수됨: {[(c.article_num, c.content[:40]) for c in art_8_2]}"
    )
    assert len(art_11) == 1 and "현행과 같음" not in art_11[0].content


def test_r02b_substantive_article_with_partial_omission_preserved() -> None:
    """R02 회귀 방지: 본문에 유일하게 존재하며 실질 항(④)이 함께 있는 조항은 오삭제되지 않아야 한다."""
    blocks = [
        ("제1조(목적) 이 지침은 마일리지 관리를 목적으로 한다.", False),
        (
            '제3조(여비의 지급구분) ① ~ ③ "생략"\n'
            "④ 임직원이 공무상 여행으로 적립한 항공마일리지를 활용하여 항공권을 확보할 수 있는 경우에는 여비를 감액한다.",
            False,
        ),
    ]
    arts = [c for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    assert [c.article_num for c in arts] == ["제1조", "제3조"]


# ---------------------------------------------------------------------------
# R03 [P0]: 2단 편집 PDF 상단 전폭 배너 표의 거터 감지 차단 해소
# ---------------------------------------------------------------------------


def test_r03_full_width_header_table_must_not_disable_two_column_gutter_detection() -> None:
    """R03: 2단 편집 페이지 상단의 얇은 전폭 제목 표(| 규 칙 | 세 칙 |)가 중앙 거터 감지를 차단하지 않아야 한다."""
    words: list[dict] = []
    # 좌단(x: 60..220) 규칙 본문, 우단(x: 252..410) 세칙 본문 (페이지 폭 472pt, 10행 병렬)
    for row in range(10):
        top = 150.0 + row * 18.0
        words.append({"text": f"제{row + 1}조", "x0": 60.0, "x1": 95.0, "top": top, "bottom": top + 10.0})
        words.append({"text": "경기장의", "x0": 100.0, "x1": 150.0, "top": top, "bottom": top + 10.0})
        words.append({"text": "규격기준", "x0": 155.0, "x1": 215.0, "top": top, "bottom": top + 10.0})
        words.append({"text": f"세칙{row + 1}", "x0": 252.0, "x1": 292.0, "top": top, "bottom": top + 10.0})
        words.append({"text": "외측여유", "x0": 298.0, "x1": 350.0, "top": top, "bottom": top + 10.0})
        words.append({"text": "원칙한다", "x0": 355.0, "x1": 408.0, "top": top, "bottom": top + 10.0})

    # 상단 전폭 헤더 박스(높이 36pt, y: 100..136) — 본문 y(150..330)와 겹치지 않음
    header_banner_bbox = [(59.0, 100.0, 405.0, 136.0)]
    gutters = _detect_column_gutters(words, page_width=472.0, table_bboxes=header_banner_bbox)
    assert len(gutters) == 1 and 220.0 <= gutters[0] <= 252.0, (
        f"상단 단일 헤더 표 때문에 2단 거터 감지가 차단됨: gutters={gutters}"
    )

    # 회귀 방지: 본문 영역을 덮는 대형 전폭 표(y: 120..320)는 여전히 다단 분할을 차단해야 한다
    large_body_table_bbox = [(59.0, 120.0, 405.0, 320.0)]
    assert _detect_column_gutters(words, page_width=472.0, table_bboxes=large_body_table_bbox) == []


def test_r03_parallel_rules_and_bylaws_untitled_articles_split_cleanly() -> None:
    """R03: 2단 규칙·세칙 병기 문서에서 좌단 규칙 뒤에 이어지는 우단 세칙 무제목 조항(제1조 규칙 제2조...)은 좌단 조항에 흡수되지 않아야 한다."""
    blocks = [
        ("제1조 이 규칙은 공명정대하게 경기를 진행하는 것을 목적으로 한다.", False),
        ("제2조 경기장의 규격은 다음과 같으며 마루의 재질은 나무를 원칙으로 한다.", False),
        ("각 선의 길이 또는 개시선 간의 거리는 세칙에서 정한다.", False),
        ("제1조 규칙 제2조(경기장)는 다음과 같다.", False),
        ("1. 경기장의 외측에 1.5m 이상의 여지가 있는 것을 원칙으로 한다.", False),
        ("(경기 시간)", False),
        ("제5조(별표) 기준은 별표1과 같다.", False),
        ("제6조 경기 시간은 5분을 기준으로 한다.", False),
        ("제7조(준용사항)", False),
        ("제5조 별표1에서 규정하지 아니한 사항은 상위 규정을 준용한다.", False),
    ]
    arts = [(c.article_num, c.content) for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    art_2 = [txt for num, txt in arts if num == "제2조"]
    assert len(art_2) == 1 and "제1조 규칙 제2조" not in art_2[0], f"세칙 제1조가 규칙 제2조에 흡수됨: {art_2}"
    assert any(num == "제1조" and "규칙 제2조(경기장)" in txt for num, txt in arts)
    assert any(num == "제6조" and "5분을 기준" in txt for num, txt in arts)
    # 회귀 방지: 본문 인용문('제5조 별표1에서...')은 여전히 제7조 본문에 흡수되어야 한다
    art_7 = [txt for num, txt in arts if num == "제7조"]
    assert len(art_7) == 1 and "제5조 별표1에서" in art_7[0]


# ---------------------------------------------------------------------------
# R04 [P0]: 동일 전문 제목 판본 통합(K3.K4리그) 및 유니코드 가운뎃점 정규화
# ---------------------------------------------------------------------------


def test_r04a_kfa_same_preamble_title_editions_must_merge_not_split_dual_latest(tmp_path: Path) -> None:
    """R04(A): 동일 전문 제목을 가진 K3.K4리그(2025)와 K3K4리그규정(2026)은 단일 규정의 구판/최신판으로 통합되어야 한다."""
    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()

    _write_parsed_fixture(
        parsed_dir,
        "kfa_2025.json",
        "대한축구협회",
        "K3.K4리그",
        "20250902",
        "대한축구협회_K3.K4리그_20250902.pdf",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "K3·K4리그\n클럽라이선스 규정\n2025. 9. 2.", "has_table": False},
            {"chunk_type": "article", "article_num": "제6조", "article_title": "스포츠기준 설명", "chapter": "", "content": "제6조 2025 구판 본문", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "kfa_2026.json",
        "대한축구협회",
        "K3K4리그규정",
        "20260721",
        "대한축구협회_K3K4리그규정_20260721.pdf",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "K3·K4리그\n클럽라이선스 규정\n2026. 7. 21.", "has_table": False},
            {"chunk_type": "article", "article_num": "제6조", "article_title": "스포츠기준 설명", "chapter": "", "content": "제6조 2026 최신 본문 (개정)", "has_table": False},
        ],
    )

    out_db = tmp_path / "r04a.db"
    build_database(parsed_json_dir=parsed_dir, db_path=out_db)
    conn = sqlite3.connect(out_db)
    latest = conn.execute(
        "SELECT doc_type, effective_date FROM regulations WHERE org_name='대한축구협회' AND is_latest=1"
    ).fetchall()
    conn.close()
    assert len(latest) == 1 and latest[0][1] == "20260721", (
        f"2025 구판 K3.K4리그가 별도 [최신]으로 분리 공존함: {latest}"
    )


def test_r04b_unicode_one_dot_leader_title_must_merge_not_duplicate_latest(tmp_path: Path) -> None:
    """R04(B): U+2024(․) 가운뎃점 유무만 다른 동일 규정은 중복 [최신]으로 공존하지 않아야 한다."""
    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()

    _write_parsed_fixture(
        parsed_dir,
        "dot_plain.json",
        "인천광역시장애인체육회",
        "부패행위신고접수처리및신고자보호등에관한운영지침",
        "20150911",
        "인천광역시장애인체육회_부패행위신고접수처리및신고자보호등에관한운영지침_20150911.hwp",
        [
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 지침 본문 A", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "dot_u2024.json",
        "인천광역시장애인체육회",
        "부패행위신고접수\u2024처리및신고자보호등에관한운영지침",
        "20150911",
        "인천광역시장애인체육회_부패행위신고접수\u2024처리및신고자보호등에관한운영지침_20150911.pdf",
        [
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 지침 본문 B (PDF)", "has_table": False},
        ],
    )

    out_db = tmp_path / "r04b.db"
    build_database(parsed_json_dir=parsed_dir, db_path=out_db)
    conn = sqlite3.connect(out_db)
    latest = conn.execute(
        "SELECT doc_type, effective_date FROM regulations WHERE org_name='인천광역시장애인체육회' AND is_latest=1"
    ).fetchall()
    conn.close()
    assert len(latest) == 1, f"U+2024 가운뎃점 차이로 동일 규정이 중복 [최신]으로 공존함: {latest}"


# ---------------------------------------------------------------------------
# 실 DB 통합 회귀 검증 (SPORTS_RULES_DB_PATH 준수)
# ---------------------------------------------------------------------------


def test_live_db_r01_to_r04_resolved() -> None:
    """재구축된 DB에서 R01~R04 핵심 사례가 모두 해소되고 기존 유지 동작이 보존됨을 확인한다."""
    db_file = rules_service.get_db_path()
    if not db_file.exists():
        pytest.skip("sports_rules.db 없음")

    # R01: 울산광역시장애인체육회 상벌위원회규정 제12조(20250227 신설 ②·③항) & 규약 제54조(20250304 삭제 반영)
    r_ulsan_disc = rules_service.svc_get_exact_article(
        org_name="울산광역시장애인체육회", doc_type="상벌위원회규정", article_num="제12조", db_path=db_file
    )
    assert r_ulsan_disc.is_error is False
    assert "(20250227)" in r_ulsan_disc.text
    assert "②" in r_ulsan_disc.text and "2배" in r_ulsan_disc.text

    r_ulsan_bylaw = rules_service.svc_get_exact_article(
        org_name="울산광역시장애인체육회", doc_type="규약", article_num="제54조", db_path=db_file
    )
    assert r_ulsan_bylaw.is_error is False
    assert "(20250304)" in r_ulsan_bylaw.text
    assert "삭제" in r_ulsan_bylaw.text

    with sqlite3.connect(f"file:{db_file}?mode=ro", uri=True) as conn:
        for org, doc, expected_eff in [
            ("대한장애인사격연맹", "법제상벌위원회규정", "20240906"),
            ("대한장애인론볼연맹", "정관", "20240425"),
            ("대한골프협회", "장학금지급규정", "20240604"),
        ]:
            row = conn.execute(
                "SELECT effective_date FROM regulations WHERE org_name=? AND doc_type=? AND is_latest=1",
                [org, doc],
            ).fetchone()
            assert row is not None and row[0] == expected_eff, f"{org}/{doc}: expected {expected_eff}, got {row}"

        # R04: 대한축구협회 K3K4리그규정 단일 최신본(20260721) & 인천광역시장애인체육회 가운뎃점 중복 0
        kfa_k3 = conn.execute(
            "SELECT doc_type, effective_date FROM regulations "
            "WHERE org_name='대한축구협회' AND (doc_type LIKE '%K3%K4%' OR doc_type='클럽라이선스규정') AND is_latest=1"
        ).fetchall()
        assert kfa_k3 == [("K3K4리그규정", "20260721")], f"K3/K4 최신본 분리 잔존: {kfa_k3}"

        ic_dup = conn.execute(
            "SELECT doc_type FROM regulations "
            "WHERE org_name='인천광역시장애인체육회' AND doc_type LIKE '부패행위신고접수%' AND is_latest=1"
        ).fetchall()
        assert len(ic_dup) == 1, f"인천광역시장애인체육회 가운뎃점 중복 잔존: {ic_dup}"

        # R02 회귀 방지: 인천광역시장애인체육회 합본 규정집 조항 수 유지
        ic_comp = conn.execute(
            "SELECT article_count FROM regulations WHERE org_name='인천광역시장애인체육회' AND doc_type='규정집' AND is_latest=1"
        ).fetchone()
        assert ic_comp is not None and ic_comp[0] >= 700, f"합본 규정집 조항 수 과도 감소: {ic_comp}"

    # R02: 부속 계약서·신구조문대비표 누수 차단
    r_gn = rules_service.svc_get_exact_article(
        org_name="경상남도체육회", doc_type="전국체전종목단체관리자지원내규", article_num="제7조", db_path=db_file
    )
    assert r_gn.is_error is True and r_gn.error_code == "NOT_FOUND"

    r_bi = rules_service.svc_get_exact_article(
        org_name="대한바이애슬론연맹", doc_type="사무처처무규정", article_num="제6조", db_path=db_file
    )
    assert r_bi.is_error is False and "연차유급휴가" not in r_bi.text

    r_billiard = rules_service.svc_get_exact_article(
        org_name="대한장애인당구협회", doc_type="계약직운영규정", article_num="제10조", db_path=db_file
    )
    assert r_billiard.is_error is True and r_billiard.error_code == "NOT_FOUND"

    r_kpc_c = rules_service.svc_get_exact_article(
        org_name="대한장애인체육회", doc_type="계약규정", article_num="제8조의2", db_path=db_file
    )
    assert r_kpc_c.is_error is False and '"생략"' not in r_kpc_c.text and "현행과 같음" not in r_kpc_c.text

    # R03: 대한검도회 2단 PDF 규칙/세칙 비혼합
    r_kumdo = rules_service.svc_get_exact_article(
        org_name="대한검도회", doc_type="검도경기운영요령_안내서", article_num="제2조", db_path=db_file
    )
    assert r_kumdo.is_error is False
    assert "제1조 규칙 제2조" not in r_kumdo.text
