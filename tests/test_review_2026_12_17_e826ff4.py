"""리뷰(2026-12-17, e826ff4) R01~R06 구조적 수정 및 음성 가드 회귀 테스트."""

from __future__ import annotations

import ast
import json
import sqlite3
from pathlib import Path

from run_all import sync_compressed_db
from scripts.check_db_diff import main as check_db_diff_main
from src.db_builder import build_database, recover_doc_meta
from src.parser import _clean_shadow_repeats, chunk_regulation_blocks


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
# R01: 시행일 역추출(corroborated_older) — 미확정 00 일자, 변형 부칙, 인라인 개정일
# ---------------------------------------------------------------------------


def test_r01a_corroborated_older_must_not_roll_back_past_addendum_and_inline_dates() -> None:
    """R01(A): 부칙 번호형 개정 시행문구·인라인 <신설/개정> 날짜가 있을 때 제정일(19950101)로 역전시키면 안 된다."""
    chunks = [
        {"chunk_type": "preamble", "content": "심판위원회 규정\n제 정 1995. 1. 1."},
        {"chunk_type": "article", "content": "제1조(목적) 이 규정은 심판위원회의 운영을 목적으로 한다."},
        {
            "chunk_type": "addendum",
            "content": (
                "제12장 부칙 제49조\n"
                "01. 본 규정의 개정은 이사회 의결을 거쳐 2016년 1월 7일부터 시행한다.\n"
                "10. 본 규정의 개정은 이사회 의결을 거쳐 2022년 7월 11일부터 시행한다."
            ),
        },
        {"chunk_type": "annex", "content": "[별표 2] 심판 수당 기준 <신설 2023. 06. 19.>"},
    ]
    _, eff = recover_doc_meta(
        org_name="대한배드민턴협회",
        doc_type="심판위원회규정",
        effective_date="20240206",
        source_file="대한배드민턴협회_심판위원회규정_20240206.hwp",
        chunks=chunks,
        as_of="20261217",
    )
    assert eff >= "20220711", f"부칙(20220711)·신설(20230619)을 무시하고 제정일로 역전됨: {eff}"


def test_r01b_placeholder_00_day_revision_must_not_roll_back_to_old_enactment() -> None:
    """R01(B): '2026. 02. 00.'·'2025. 00. 00.'·'24.10.00' 미확정 일자 개정안이 있을 때 구 제정일로 후퇴하면 안 된다."""
    chunks_seoul = [
        {"chunk_type": "preamble", "content": "심판위원회 규정\n제 정 2019. 1. 1.\n개 정 2026. 02.00."},
        {"chunk_type": "article", "content": "제1조(목적) 이 규정은 심판위원회 운영을 목적으로 한다."},
        {
            "chunk_type": "addendum",
            "content": "부 칙\n제1조(시행일) 본 규정의 개정은 이사회에서 승인한 2026년 2월 00일부터 시행한다.",
        },
    ]
    _, eff_seoul = recover_doc_meta(
        org_name="서울특별시배드민턴협회",
        doc_type="심판위원회규정",
        effective_date="20260212",
        source_file="서울특별시배드민턴협회_심판위원회규정개정안_20260212.pdf",
        chunks=chunks_seoul,
        as_of="20261217",
    )
    assert eff_seoul >= "20260201", f"2026.02.00. 개정을 무시하고 제정일(20190101)로 후퇴함: {eff_seoul}"

    chunks_jeju = [
        {"chunk_type": "preamble", "content": "제주장애인스포츠센터운영규정\n개정 2023. 12. 27."},
        {"chunk_type": "article", "content": "제5조(이용료) 이용료 기준은 별표와 같다. <개정 2024. 9. 10.>"},
        {"chunk_type": "addendum", "content": "부 칙 <2023. 12. 27.>\n제1조(시행일) 의결된 날부터 시행한다.\n[별지 제1호 서식] <개정 2024. 9. 10.>"},
    ]
    _, eff_jeju = recover_doc_meta(
        org_name="제주특별자치도장애인체육회",
        doc_type="제주장애인스포츠센터운영규정",
        effective_date="20240911",
        source_file="제주특별자치도장애인체육회_제주장애인스포츠센터운영규정_20240911.pdf",
        chunks=chunks_jeju,
        as_of="20261217",
    )
    assert eff_jeju >= "20240910", f"2024.9.10. 개정 표기가 있는데 20231227로 강등됨: {eff_jeju}"

    chunks_nordic = [
        {"chunk_type": "preamble", "content": "노르딕스키 선수위원회 위원장 선거관리지침\n제정 2020. 9. 25."},
        {"chunk_type": "article", "content": "제3조(임기) 임기는 4년으로 한다. <개정, '24.10.00.>"},
        {"chunk_type": "addendum", "content": "부칙(2020. 9. 25.)\n제1조(시행일) 의결된 날부터 시행한다."},
    ]
    _, eff_nordic = recover_doc_meta(
        org_name="대한장애인노르딕스키연맹",
        doc_type="노르딕스키선수위원회위원장선거관리지침",
        effective_date="20241007",
        source_file="대한장애인노르딕스키연맹_노르딕스키선수위원회위원장선거관리지침_20241007.hwp",
        chunks=chunks_nordic,
        as_of="20261217",
    )
    assert eff_nordic == "20241007", f"'24.10.00. 개정이 있는데 구 제정일로 후퇴함: {eff_nordic}"

    chunks_gyeongnam = [
        {"chunk_type": "preamble", "content": "체육장학기금 특별회계 설치 및 관리·운용규정\n개정 2023. 5. 15.\n개정 2025. 00. 00."},
        {"chunk_type": "article", "content": "제1조(목적) 장학기금 운용을 목적으로 한다."},
        {"chunk_type": "addendum", "content": "부칙(신설 2025.00.00.)\n제1조(시행일) 이 규정은 이사회 의결일부터 시행한다."},
    ]
    _, eff_gn = recover_doc_meta(
        org_name="경상남도체육회",
        doc_type="체육장학기금특별회계설치및관리운용규정",
        effective_date="20250926",
        source_file="경상남도체육회_체육장학기금특별회계설치및관리운용규정_20250926.hwp",
        chunks=chunks_gyeongnam,
        as_of="20261217",
    )
    assert eff_gn == "20250926", f"2025.00.00. 개정이 있는데 20230515로 후퇴함: {eff_gn}"


def test_r01_negative_guards_blank_form_and_genuine_old_upload_still_roll_back() -> None:
    """R01 음성 가드: 별지 서식의 '2024년 00월 00일' 공란이나 0000.00.00 템플릿은 최신 개정으로 오인하지 않는다."""
    chunks_old_with_form = [
        {"chunk_type": "preamble", "content": "상벌위원회 규정\n개정 2017. 12. 21."},
        {"chunk_type": "article", "content": "제1조(목적) 상벌에 관한 사항을 규정한다. <개정 0000.00.00>"},
        {
            "chunk_type": "addendum",
            "content": (
                "부 칙\n제1조(시행일) 이 규정은 2017년 12월 21일부터 시행한다.\n"
                "[별지 제1호 서식]\n신청일: 2025년 00월 00일\n신청인 (서명)"
            ),
        },
    ]
    _, eff = recover_doc_meta(
        org_name="울산광역시장애인체육회",
        doc_type="상벌위원회규정",
        effective_date="20250217",
        source_file="울산광역시장애인체육회_상벌위원회규정_20250217.hwp",
        chunks=chunks_old_with_form,
        as_of="20261217",
    )
    assert eff == "20171221", f"구판 게시일이 별지 공란 때문에 교정되지 않음: {eff}"


# ---------------------------------------------------------------------------
# R02: in_attached_form 탈출 — 합본 후속 규정 복구 및 계약서·공란 양식 격리 유지
# ---------------------------------------------------------------------------


def test_r02a_compendium_reg_after_attached_form_must_not_be_swallowed() -> None:
    """R02(A): 계약서 서식 뒤 새 합본 규정('시행세칙')은 '이 규정은' 문구가 없어도 제1조~제3조가 본문 article로 분리되어야 한다."""
    blocks = [
        ("〈별표 4〉", False),
        ("대회사용구 등록 계약서", False),
        ("대한볼링협회(이하 “갑”이라 칭한다)와 업체(이하 “을”이라 칭한다) 간에 계약을 체결한다.", False),
        ("제1조 (대회사용구 등록계약의 목적) 볼링볼 등록을 목적으로 한다.", False),
        ("사단법인 대한볼링협회", False),
        ("공인경기장 및 공식경기장 선정 시행세칙", False),
        ("1996. 10.29.제정", False),
        ("1997. 10.21.개정", False),
        ("제1조 (목적) 사단법인 대한볼링협회(이하 “본 협회”)가 주최한 각종 대회가 공인규격 경기장에서 치루어져 건전한 볼링을 보급하는 데 그 목적이 있다.", False),
        ("제2조 (설치근거) 본 협회 경기용품공인 및 검정위원회 규정 제3조에 의거함.", False),
        ("제3조 (적용대상) 전국에 12레인 이상 설치된 정규규격 볼링경기장에 적용한다.", False),
    ]
    arts = [c.article_num for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    assert arts[:3] == ["제1조", "제2조", "제3조"], f"후속 합본 시행세칙 제1조~제3조가 [별표 4]에 흡수되어 소실됨: arts={arts}"


def test_r02b_multiline_first_article_after_form_table_must_exit_attached_form() -> None:
    """R02(B): 합본 서식 표 뒤 새 규정('업무분장규정')에서 '제 1 조 (목적)' 다음 줄에 '이 규정은'이 오는 경우에도 본문 article로 복귀해야 한다."""
    blocks = [
        ("[별표 2] 근로계약서 서식", False),
        ("| 갑 | 을 |\n| --- | --- |\n| 협회(이하 “갑”이라 한다) | 근로자(이하 “을”이라 한다) |", True),
        ("제1조 (계약기간) 계약기간은 1년으로 한다.", False),
        ("업무분장규정", False),
        ("제 1 조 (목적)\n이 규정은 협회의 업무 분장에 관한 내역과 범위를 정함을 목적으로 한다.", False),
        ("제 2 조 (적용범위)\n협회의 업무분장에 관한 사항은 다른 명문 규정이 없는 한 이 규정에 따른다.", False),
        ("제 3 조 (업무분장)\n업무를 분장함에 있어 다음 각 호의 사항은 전 팀에 공통 적용한다.", False),
    ]
    arts = [c.article_num for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    assert arts[:3] == ["제1조", "제2조", "제3조"], f"줄바꿈 '제 1 조 (목적)\\n이 규정은' 후속 규정이 별표에 흡수됨: arts={arts}"


def test_r02c_compendium_table_body_and_negative_contract_blank_template_guards() -> None:
    """R02(C): 표로 나뉜 후속 규정('회계규정')은 탈출하되, 계약서·공란 표준안('대회 규정(표준)')은 별표에 격리 유지."""
    compendium_blocks = [
        ("제1조(목적) 이 규정은 시설 운영을 목적으로 한다.", False),
        ("부 칙\n제1조(시행일) 이 규정은 2024년 1월 1일부터 시행한다.", False),
        ("[별지 제2호 서식] 사용 신청서", False),
        ("제1조(준수사항) 신청인은 시설을 성실히 사용한다.", False),
        ("회계규정", False),
        ("제1조(목적)", False),
        ("| 이 규정은 체육회의 예산·결산 및 회계에 관한 기본사항을 정함을 목적으로 한다. |", True),
        ("제2조(적용범위) 회계처리에 관하여는 이 규정에 따른다.", False),
    ]
    arts = [c.article_num for c in chunk_regulation_blocks(compendium_blocks) if c.chunk_type == "article"]
    assert arts == ["제1조", "제1조", "제2조"], f"표로 분리된 후속 회계규정이 별지에 흡수되거나 서식 조항이 누출됨: {arts}"

    template_blocks = [
        ("별첨 3", False),
        ("대회 규정(표준)", False),
        ("제1조 (명칭) 본 대회는 (    )당구대회라 칭한다.", False),
        ("제2조 (목적) 이 규정은 (    )대회의 운영을 목적으로 한다.", False),
    ]
    template_arts = [c for c in chunk_regulation_blocks(template_blocks) if c.chunk_type == "article"]
    assert not template_arts, f"별첨 표준안 공란 양식이 공식 article로 누출됨: {[c.article_num for c in template_arts]}"


# ---------------------------------------------------------------------------
# R03: 서식 서명란, WBSC 빈 스텁, 울산장애인 U+119E / [규정명 변경] 이중 최신본
# ---------------------------------------------------------------------------


def test_r03a_form_signature_paren_citation_must_not_create_bogus_article() -> None:
    """R03(A): 서식 서명란의 '제21조의2(심판의 기피)제3항에 따라'는 거부하되, 공백으로 분리된 정상 조항은 유지한다."""
    blocks = [
        ("[별표 3] 기피 신청에 대한 소명서", False),
        (
            "제21조의2(심판의 기피)제3항에 따라, 기피 신청에 대한 소명서를 제출합니다.\n"
            "위 사항은 사실과 다름이 없음을 확인합니다.\n"
            "신청인 성명 (서명 또는 인)",
            False,
        ),
    ]
    arts = [c for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    assert not arts, f"서식 서명란 인용이 공식 article로 오분리됨: {[c.article_num for c in arts]}"

    valid_blocks = [
        ("제13조(경기 부별의 취소) 제1항제1호에 따른 사유로 대회를 취소할 수 있다.", False),
    ]
    valid_arts = [c.article_num for c in chunk_regulation_blocks(valid_blocks) if c.chunk_type == "article"]
    assert valid_arts == ["제13조"], f"공백 뒤 제1항으로 시작하는 정상 조항이 탈락함: {valid_arts}"


def test_r03b_wbsc_bare_english_rule_stubs_must_not_be_indexed() -> None:
    """R03(B): 영문 대조표의 본문 없는 1줄 빈 'Rule 2.01' 스텁은 제거하되 유효 단문('t.2\\n…')은 보존한다."""
    blocks = [
        ("Rule 2.1 The Playing Field\nThe field shall be laid out according to the instructions below.", False),
        ("OLD RULE | NEW RULE\nRule 1.01\nRule 2.00\nRule 2.01\nRule 2.02", False),
    ]
    arts = [c for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    bare_stubs = [c.article_num for c in arts if c.content.strip() == c.article_num]
    assert not bare_stubs, f"본문 없는 영문 대조표 빈 조항 스텁이 article로 적재됨: {bare_stubs}"


def test_r03c_u119e_and_renamed_header_must_not_split_into_dual_latest(tmp_path: Path) -> None:
    """R03(C): U+119E(ᆞ)와 구 명칭 첫줄 때문에 동일 규정이 이중 [최신]으로 분리되지 않아야 한다."""
    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()
    _write_parsed_fixture(
        parsed_dir,
        "ulsan_join_hwp.json",
        "울산광역시장애인체육회",
        "가맹단체가맹,탈퇴규정",
        "20200724",
        "울산광역시장애인체육회_가맹단체가맹,탈퇴규정_20250217.hwp",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "가맹단체 가맹ㆍ탈퇴 규정\n개 정 2020. 7. 24.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 가맹 및 탈퇴 절차를 규정한다.", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "ulsan_join_pdf.json",
        "울산광역시장애인체육회",
        "가맹단체가맹,탈퇴규정",
        "20200724",
        "울산광역시장애인체육회_가맹단체가맹,탈퇴규정_20250402.pdf",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "경기단체 가맹ㆍ탈퇴 규정\n가맹단체 가맹\u119e탈퇴 규정\n[규정명 변경 2020. 7. 24.]\n개 정 2020. 7. 24.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 가맹 및 탈퇴 절차를 규정한다.", "has_table": False},
        ],
    )
    out_db = tmp_path / "r03c.db"
    build_database(parsed_json_dir=parsed_dir, db_path=out_db)
    conn = sqlite3.connect(out_db)
    latest_docs = [r[0] for r in conn.execute("SELECT doc_type FROM regulations WHERE org_name='울산광역시장애인체육회' AND is_latest=1").fetchall()]
    conn.close()
    assert len(latest_docs) == 1 and "경기단체가맹ㆍ탈퇴규정" not in latest_docs, f"이중 [최신] 회귀 발생: {latest_docs}"


# ---------------------------------------------------------------------------
# R04 & R05: 롱테일 구조적 해소 (줄바꿈 별표, 괄호 인용, 3x 그림자, 별첨, 원문자 부칙, 표지 목차, 구 단체명 접두)
# ---------------------------------------------------------------------------


def test_r04_longtail_wrapped_annex_and_byeolcheom_and_circled_addendum() -> None:
    """R04: 줄바꿈 '별표 2부터...', '제27조(심판배정) 등과 관련한', 3중 그림자 문자, '별첨 1' 공란 양식, 원문자 부칙 날짜."""
    blocks = [
        ("제5조(여비의 계산) 여비는 ｢공무원 여비 규정｣\n별표 2부터 별표 5까지의 규정을 준용하여 지급한다.", False),
        ("제6조(업무) 1) 배정\n제27조(심판배정) 등과 관련한 대회의 심판 배정\n2) 평가", False),
        ("제10조(기준) 기준은 별표 1,\n별표 2와 같다.", False),
    ]
    chunks = chunk_regulation_blocks(blocks)
    assert not [c for c in chunks if c.chunk_type == "annex"], "줄바꿈 별표 인용이 가짜 annex로 분리됨"
    assert "제27조" not in [c.article_num for c in chunks if c.chunk_type == "article"], "괄호 인용이 가짜 제27조로 분리됨"

    # 3중 그림자 중복 복원 (숫자 000·정상 반복 보호)
    assert _clean_shadow_repeats("전전전국국국규규규모모모 대대대회회회 승승승인인인 요요요청청청서서서") == "전국규모 대회 승인 요청서"
    assert _clean_shadow_repeats("금액 100,000원") == "금액 100,000원"

    # 별첨 1 + 3중 그림자 요청서 + 별첨 3 표준안 격리
    billiards_blocks = [
        ("제1조(목적) 이 규정은 전국규모대회의 운영을 목적으로 한다.", False),
        ("부 칙\n이 규정은 2024년 1월 1일부터 시행한다.", False),
        ("별첨 1\n전전전국국국규규규모모모 대대대회회회 승승승인인인 요요요청청청서서서", False),
        ("별첨 3\n대회 규정(표준)\n제1조(명칭) 본 대회는 ( )당구대회라 칭한다.\n제2조(목적) 이 규정은 대회의 운영을 목적으로 한다.", False),
    ]
    b_chunks = chunk_regulation_blocks(billiards_blocks)
    b_arts = [c.article_num for c in b_chunks if c.chunk_type == "article"]
    assert b_arts == ["제1조"], f"별첨 표준안 조항이 본문으로 누출됨: {b_arts}"

    _, eff_busan = recover_doc_meta(
        org_name="부산광역시검도회",
        doc_type="규정규칙",
        effective_date="20000921",
        source_file="부산광역시검도회_규정규칙_20000921.html",
        chunks=[
            {"chunk_type": "preamble", "content": "부산광역시검도회 규정규칙"},
            {"chunk_type": "article", "content": "제1조(목적) 운영을 목적으로 한다."},
            {"chunk_type": "addendum", "content": "부 칙\n⑩ 개정규정시행은 2020년도 1/4분기 이사회의 승인 받은 날부터 시행한다.(2020. 3. 1)"},
        ],
        as_of="20261217",
    )
    assert eff_busan == "20200301", f"원문자 부칙 시행일 누락: {eff_busan}"


def test_r05_longtail_cover_category_and_old_org_prefix_general_reg(tmp_path: Path) -> None:
    """R05: 표지 카테고리('사무운영규정') 건너뛰기 및 구 단체명 접두 일반규정 통합(국제/세계 접두 보호)."""
    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()
    _write_parsed_fixture(
        parsed_dir,
        "curling_old.json",
        "대한컬링연맹",
        "대한컬링경기연맹심판위원회규정",
        "20190508",
        "대한컬링연맹_대한컬링경기연맹심판위원회규정_20190508.pdf",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "심판위원회 규정\n개정 2019. 5. 8.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 2019 구판 본문", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "curling_new.json",
        "대한컬링연맹",
        "심판위원회규정",
        "20241119",
        "대한컬링연맹_심판위원회규정_20241119.pdf",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "심판위원회 규정\n개정 2024. 11. 19.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 2024 최신 본문", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "curling_world.json",
        "대한컬링연맹",
        "세계컬링연맹정관",
        "20230101",
        "대한컬링연맹_세계컬링연맹정관_20230101.pdf",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "세계컬링연맹 정관\n개정 2023. 1. 1.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "명칭", "chapter": "", "content": "제1조(명칭) 세계컬링연맹 정관", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "curling_statute.json",
        "대한컬링연맹",
        "정관",
        "20240101",
        "대한컬링연맹_정관_20240101.pdf",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "대한컬링연맹 정관\n개정 2024. 1. 1.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 대한컬링연맹 정관", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "ulsan_cover.json",
        "울산광역시장애인체육회",
        "이해충돌방지제도운영지침",
        "20230630",
        "울산광역시장애인체육회_이해충동방지제도운영지침_20250217.hwp",
        [
            {
                "chunk_type": "preamble",
                "article_num": "전문",
                "article_title": "",
                "chapter": "",
                "content": (
                    "규  정  집\n"
                    "사무 운영 규정\n"
                    "○ 직제규정\n"
                    "○ 처무규정\n"
                    "○ 이해충돌방지제도 운영지침\n"
                    "이해충돌방지제도 운영지침\n"
                    "제 정 : 2023. 6. 30."
                ),
                "has_table": False,
            },
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 이해충돌 방지", "has_table": False},
        ],
    )
    out_db = tmp_path / "r05.db"
    build_database(parsed_json_dir=parsed_dir, db_path=out_db)
    conn = sqlite3.connect(out_db)
    curling_latest = sorted(
        conn.execute("SELECT doc_type, effective_date FROM regulations WHERE org_name='대한컬링연맹' AND is_latest=1").fetchall()
    )
    ulsan_latest = conn.execute(
        "SELECT doc_type FROM regulations WHERE org_name='울산광역시장애인체육회' AND is_latest=1"
    ).fetchall()
    conn.close()

    assert ("심판위원회규정", "20241119") in curling_latest
    assert all(dt != "대한컬링경기연맹심판위원회규정" for dt, _ in curling_latest), f"구 단체명 접두가 병합되지 않음: {curling_latest}"
    assert ("세계컬링연맹정관", "20230101") in curling_latest, f"세계컬링연맹정관이 오병합됨: {curling_latest}"
    assert ulsan_latest == [("이해충돌방지제도운영지침",)], f"표지 카테고리(사무운영규정)로 덮어씌워짐: {ulsan_latest}"


def test_r02_numbered_draft_suffix_compendium_exits_attached_form() -> None:
    """R02 회귀: 표준 근로계약서(예시)는 격리하되, 뒤따르는 번호형 합본 제목('4. 민원사무처리규정(안)')은 본문으로 복귀한다."""
    blocks = [
        ("제1조(목적) 이 규정은 계약직 직원의 운영을 목적으로 한다.", False),
        ("부 칙 (2016. 07. 07.)\n제1조(시행일) 이 규정은 이사회의 승인을 받은 날로부터 시행한다.", False),
        ("표준 근로계약서(예시)\n대한장애인○○협회(이하 “사업주”라 한다)와 근로자(이하 “근로자”라 한다)는 계약을 체결한다.", False),
        ("제1조(목적) 근로자는 부여받은 업무를 담당한다.\n제2조(계약기간) 근로계약기간은 1년으로 한다.", False),
        ("4. 민원사무처리규정(안)\n제 정 : 2016. 07. 07.", False),
        ("제1조(목적) 이 규정은 민원사무를 신속·공정하게 처리함을 목적으로 한다.", False),
        ("제2조(정의) 이 규정에서 민원인이라 함은 협회에 특정행위를 요구하는 자를 말한다.", False),
    ]
    arts = [c.article_num for c in chunk_regulation_blocks(blocks) if c.chunk_type == "article"]
    assert arts == ["제1조", "제1조", "제2조"], f"표준 계약서 격리 또는 후속 '(안)' 합본 복구 실패: {arts}"


def test_r05_unanimous_preamble_title_corrects_single_char_filename_typo(tmp_path: Path) -> None:
    """R05 회귀: 동일 규정 충돌 그룹의 모든 파일이 전문에서 1글자 오타를 교정한 동일 정식 제목을 가리키면 정식 제목으로 통일한다."""
    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()
    _write_parsed_fixture(
        parsed_dir,
        "typo_hwp.json",
        "울산광역시장애인체육회",
        "이해충동방지제도운영지침",
        "20230630",
        "울산광역시장애인체육회_이해충동방지제도운영지침_20250217.hwp",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "규정집\n사무 운영 규정\n○ 사무규정\n○ 이해충돌방지제도 운영지침\n이해충돌방지제도 운영지침\n제 정 : 2023. 6. 30.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 이해충돌 방지", "has_table": False},
        ],
    )
    _write_parsed_fixture(
        parsed_dir,
        "typo_pdf.json",
        "울산광역시장애인체육회",
        "이해충동방지제도운영지침",
        "20230630",
        "울산광역시장애인체육회_이해충동방지제도운영지침_20250307.pdf",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "이해충돌방지제도 운영지침\n제 정 : 2023. 6. 30.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 이해충돌 방지", "has_table": False},
        ],
    )
    out_db = tmp_path / "r05_typo.db"
    build_database(parsed_json_dir=parsed_dir, db_path=out_db)
    conn = sqlite3.connect(out_db)
    rows = conn.execute("SELECT doc_type, is_latest FROM regulations ORDER BY is_latest DESC").fetchall()
    conn.close()
    assert rows == [("이해충돌방지제도운영지침", 1), ("이해충돌방지제도운영지침", 0)], f"1글자 오타 보정 실패: {rows}"


# ---------------------------------------------------------------------------
# R06: 구조 모듈화(chunk_regulation_blocks) 및 압축·단일 점검 파이프라인 통합 검증
# ---------------------------------------------------------------------------


def test_r06_chunk_regulation_blocks_modularized_and_pipeline_helpers(tmp_path: Path) -> None:
    """R06: chunk_regulation_blocks가 모듈화되어 150줄 이하이고, sync_compressed_db 및 check_db_diff --fail-on-issues가 동작한다."""
    parser_src = Path("src/parser.py").read_text(encoding="utf-8")
    tree = ast.parse(parser_src)
    fn_node = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "chunk_regulation_blocks")
    fn_lines = (fn_node.end_lineno or fn_node.lineno) - fn_node.lineno + 1
    assert fn_lines <= 150, f"chunk_regulation_blocks가 과도하게 깁니다: {fn_lines}줄"

    parsed_dir = tmp_path / "parsed_json"
    parsed_dir.mkdir()
    _write_parsed_fixture(
        parsed_dir,
        "sample.json",
        "테스트체육회",
        "운영규정",
        "20250101",
        "테스트체육회_운영규정_20250101.pdf",
        [
            {"chunk_type": "preamble", "article_num": "전문", "article_title": "", "chapter": "", "content": "운영규정\n제정 2025. 1. 1.", "has_table": False},
            {"chunk_type": "article", "article_num": "제1조", "article_title": "목적", "chapter": "", "content": "제1조(목적) 이 규정은 운영에 관한 사항을 정한다.", "has_table": False},
        ],
    )
    out_db = tmp_path / "sample.db"
    build_database(parsed_json_dir=parsed_dir, db_path=out_db)
    gz_info = sync_compressed_db(out_db)
    assert Path(gz_info["gz_path"]).exists()
    assert Path(gz_info["sha256_path"]).exists()
    assert len(gz_info["sha256"]) == 64
    assert check_db_diff_main(["--db", str(out_db), "--fail-on-issues"]) == 0
