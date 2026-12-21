"""v0.8.0 릴리스 회귀 테스트: 별칭·전문 상위기구 라우팅·HTML 레이아웃 표 언래핑·판본/제목 정제."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from src.db_builder import (
    _normalize_edition_doc_type,
    build_database,
    normalize_doc_type,
)
from src.parser import chunk_regulation_blocks, extract_blocks_from_html
from src.rules_service import (
    _lookup_org_alias_target,
    _rerank_search_rows,
    _topic_family_patterns,
    _unavailable_org_error,
    get_db_path,
    svc_list_available_regulations,
    svc_search_regulations,
)


def test_v080_org_aliases_and_unavailable_hints() -> None:
    assert _lookup_org_alias_target("루지") == "대한루지경기연맹"
    assert _lookup_org_alias_target("루지연맹") == "대한루지경기연맹"
    assert _lookup_org_alias_target("FIL") == "국제루지연맹(FIL)"
    assert _lookup_org_alias_target("국제루지") == "국제루지연맹(FIL)"
    assert _lookup_org_alias_target("KSPO") == "국민체육진흥공단"
    assert _lookup_org_alias_target("체육진흥공단") == "국민체육진흥공단"
    assert _lookup_org_alias_target("KUSF") == "한국대학스포츠협의회"
    assert _lookup_org_alias_target("윤리센터") == "스포츠윤리센터"
    assert _lookup_org_alias_target("KSEC") == "스포츠윤리센터"
    assert _lookup_org_alias_target("K-SEC") == "스포츠윤리센터"
    assert _lookup_org_alias_target("택견") == "대한택견회"
    assert _lookup_org_alias_target("산악") == "대한산악연맹"

    assert _unavailable_org_error("대한루지경기연맹") is None
    surfing_err = _unavailable_org_error("대한서핑협회")
    assert surfing_err is not None and surfing_err.is_error is True
    assert "국제서핑협회(ISA)" in surfing_err.text


def _make_rows(specs: list[dict]) -> list[sqlite3.Row]:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    out = []
    for s in specs:
        out.append(
            conn.execute(
                "SELECT ? AS id, ? AS regulation_id, ? AS org_name, ? AS doc_type, "
                "? AS article_num, ? AS content, ? AS rank_score",
                [
                    s["id"],
                    s.get("reg", s["id"]),
                    s["org"],
                    s["doc"],
                    s.get("num", "제1조"),
                    s.get("content", "본문"),
                    s["score"],
                ],
            ).fetchone()
        )
    return out


def test_v080_specialized_umbrella_routing_and_ksoc_guarantee() -> None:
    # 인권/조사 무범위 질문 -> 스포츠윤리센터 관할 규정 상위 2위 보장
    hr_pats = _topic_family_patterns("체육인 인권침해 조사")
    hr_rows = _make_rows(
        [
            {"id": 1, "org": "광주광역시체육회", "doc": "체육인인권보호규정", "score": -10.0},
            {"id": 2, "org": "충청남도체육회", "doc": "체육인인권규정", "score": -9.5},
            {"id": 3, "org": "전라남도체육회", "doc": "체육인인권규정", "score": -9.2},
            {"id": 4, "org": "스포츠윤리센터", "doc": "조사규정", "score": -2.0},
        ]
    )
    hr_out = [r["id"] for r in _rerank_search_rows(hr_rows, hr_pats, scoped=False)]
    assert hr_out.index(4) < 2

    # 진흥기금 무범위 질문 -> 국민체육진흥공단 기금 규정 상위 2위 보장
    fund_pats = _topic_family_patterns("국민체육진흥기금 보조금")
    fund_rows = _make_rows(
        [
            {"id": 1, "org": "한국대학스포츠협의회", "doc": "국민체육진흥기금보조금사용및정산지침", "score": -10.0},
            {"id": 2, "org": "인천광역시장애인체육회", "doc": "국민체육진흥기금사용및정산지침", "score": -9.5},
            {"id": 3, "org": "경기도체육회", "doc": "국민체육진흥기금정산지침", "score": -9.1},
            {"id": 4, "org": "국민체육진흥공단", "doc": "국민체육진흥기금지원규정", "score": -2.0},
        ]
    )
    fund_out = [r["id"] for r in _rerank_search_rows(fund_rows, fund_pats, scoped=False)]
    assert fund_out.index(4) < 2

    # 기존 징계 주제 -> 스포츠윤리센터가 없어도 대한체육회 스포츠공정위원회규정 상위 2위 보장 불변
    disc_pats = _topic_family_patterns("승부조작")
    disc_rows = _make_rows(
        [
            {"id": 1, "org": "전라남도장애인체육회", "doc": "징계규정", "score": -10.0},
            {"id": 2, "org": "경기도체육회", "doc": "징계의양정에관한규정", "score": -9.9},
            {"id": 3, "org": "대한체육회", "doc": "스포츠공정위원회규정", "score": -1.5},
        ]
    )
    disc_out = [r["id"] for r in _rerank_search_rows(disc_rows, disc_pats, scoped=False)]
    assert disc_out.index(3) < 2


def test_v080_html_single_cell_layout_table_unwraps_preserving_data_table(tmp_path: Path) -> None:
    html_file = tmp_path / "sample.html"
    html_file.write_text(
        """<!DOCTYPE html><html lang="ko"><body>
        <table width="960">
          <tr><td></td><td></td><td></td></tr>
          <tr>
            <td></td>
            <td>제1조(목적)<br>이 규정은 테스트 목적이다.<br>제2조(적용범위)<br>모든 회원에게 적용한다.</td>
            <td></td>
          </tr>
          <tr><td></td><td></td><td></td></tr>
        </table>
        <table>
          <tr><th>항목</th><th>기준</th></tr>
          <tr><td>인원</td><td>10명</td></tr>
        </table>
        </body></html>""",
        encoding="utf-8",
    )
    blocks = extract_blocks_from_html(html_file)
    assert any(is_tbl and "항목" in txt and "10명" in txt for txt, is_tbl in blocks)
    assert not any(is_tbl and "제1조(목적)" in txt for txt, is_tbl in blocks)
    chunks = chunk_regulation_blocks(blocks)
    art_nums = [c.article_num for c in chunks if c.chunk_type == "article"]
    assert "제1조" in art_nums and "제2조" in art_nums


def test_v080_title_date_compendium_and_annual_series_normalization(tmp_path: Path) -> None:
    assert normalize_doc_type("대전광역시체육회", "정관,규정전문다운로드하기", 940) == "규정집"
    assert _normalize_edition_doc_type("2021년1월29일경기력향상위원회규정", "20160905")[0] == "경기력향상위원회규정"
    assert _normalize_edition_doc_type("2021년1월29일경기력향상위원회규정", "00000000")[1] == "20210129"
    assert _normalize_edition_doc_type("1.29협회정관", "20210129")[0] == "협회정관"

    parsed = tmp_path / "parsed_json"
    parsed.mkdir()
    state_path = tmp_path / "crawler_state.json"
    docs = [
        (
            "국민체육진흥공단",
            "2016년도국민체육진흥기금지원사업성과평가편람",
            "20161229",
            "국민체육진흥공단_2016년도국민체육진흥기금지원사업성과평가편람_20161229.pdf",
            "2016년도 성과평가 편람 본문",
        ),
        (
            "국민체육진흥공단",
            "2018년도기금지원사업성과평가편람",
            "20190117",
            "국민체육진흥공단_2018년도기금지원사업성과평가편람_20190117.pdf",
            "2018년도 성과평가 편람 본문",
        ),
        (
            "국민체육진흥공단",
            "2021년도기금지원사업성과평가편람",
            "20210409",
            "국민체육진흥공단_2021년도기금지원사업성과평가편람_20210409.pdf",
            "2021년도 성과평가 편람 본문",
        ),
        (
            "국민체육진흥공단",
            "2024년도국민체육진흥기금지원사업성과평가편람",
            "20240417",
            "국민체육진흥공단_2024년도국민체육진흥기금지원사업성과평가편람_20240417.pdf",
            "2024년도 성과평가 편람 본문",
        ),
        (
            "국민체육진흥공단",
            "2019년도법인예산및기금운용계획안편성지침",
            "20180409",
            "국민체육진흥공단_2019년도법인예산및기금운용계획안편성지침_20180409.pdf",
            "2019년도 편성지침 본문",
        ),
        (
            "국민체육진흥공단",
            "2020년법인예산및기금운용계획안편성지침",
            "20190527",
            "국민체육진흥공단_2020년법인예산및기금운용계획안편성지침_20190527.pdf",
            "2020년 편성지침 본문",
        ),
        (
            "국민체육진흥공단",
            "2021년도법인예산및기금운용계획편성지침",
            "20200507",
            "국민체육진흥공단_2021년도법인예산및기금운용계획편성지침_20200507.pdf",
            "2021년도 편성지침 본문",
        ),
        (
            "국민체육진흥공단",
            "'23년법인예산및기금운용계획편성지침",
            "20220503",
            "국민체육진흥공단_'23년법인예산및기금운용계획편성지침_20220503.pdf",
            "2023년 편성지침 본문",
        ),
        (
            "대한산악연맹",
            "「체육시설의설치이용에관한법률」에따른인공암벽장업안전관리요원교육및자격에관한규",
            "20241011",
            "대한산악연맹_trunc_20241011.hwp",
            "제1조(목적) 안전관리요원 교육",
        ),
    ]
    for idx, (org, dt, eff, sf, body) in enumerate(docs):
        (parsed / f"doc_{idx}.json").write_text(
            json.dumps(
                {
                    "org_name": org,
                    "doc_type": dt,
                    "effective_date": eff,
                    "source_file": sf,
                    "file_format": Path(sf).suffix,
                    "article_count": 1,
                    "annex_count": 0,
                    "chunks": [
                        {
                            "chunk_type": "article",
                            "article_num": "제1조",
                            "article_title": "목적",
                            "chapter": "",
                            "content": body,
                            "has_table": False,
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
    state_path.write_text(
        json.dumps(
            {
                "files": {
                    "https://example.test/mountain": {
                        "saved_filename": "대한산악연맹_trunc_20241011.hwp",
                        "title": "「체육시설의 설치·이용에 관한 법률」에 따른 인공암벽장업 안전관리요원 교육 및 자격에 관한 규정",
                        "updated_at": "2026-12-20T00:00:00",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    db = tmp_path / "v080.db"
    build_database(parsed_json_dir=parsed, db_path=db, crawler_state_path=state_path, as_of="20261221")
    conn = sqlite3.connect(db)
    try:
        kspo_latest = conn.execute(
            "SELECT doc_type, effective_date FROM regulations WHERE org_name='국민체육진흥공단' AND is_latest=1 ORDER BY doc_type"
        ).fetchall()
        assert kspo_latest == [
            ("국민체육진흥기금지원사업성과평가편람", "20240417"),
            ("법인예산및기금운용계획편성지침", "20220503"),
        ]
        mt_latest = conn.execute(
            "SELECT doc_type FROM regulations WHERE org_name='대한산악연맹' AND is_latest=1"
        ).fetchall()
        assert mt_latest == [("「체육시설의설치·이용에관한법률」에따른인공암벽장업안전관리요원교육및자격에관한규정",)]
    finally:
        conn.close()


def test_real_db_v080_aliases_and_ranking() -> None:
    db = get_db_path()
    if not db.exists():
        pytest.skip("실DB 없음")
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        has_luge = conn.execute("SELECT 1 FROM regulations WHERE org_name='대한루지경기연맹' AND is_latest=1 LIMIT 1").fetchone()
        has_kspo = conn.execute("SELECT 1 FROM regulations WHERE org_name='국민체육진흥공단' AND is_latest=1 LIMIT 1").fetchone()
        has_ksec = conn.execute("SELECT 1 FROM regulations WHERE org_name='스포츠윤리센터' AND is_latest=1 LIMIT 1").fetchone()
    finally:
        conn.close()
    if has_luge:
        res_luge = svc_list_available_regulations(org_name="루지", db_path=db)
        assert res_luge.is_error is False and "대한루지경기연맹" in res_luge.text
    if has_kspo:
        res_kspo = svc_list_available_regulations(org_name="KSPO", db_path=db)
        assert res_kspo.is_error is False and "국민체육진흥공단" in res_kspo.text
    if has_ksec:
        res_hr = svc_search_regulations(query="체육인 인권침해 조사", db_path=db)
        assert res_hr.is_error is False
        top2 = [ln for ln in res_hr.text.splitlines() if ln.startswith("### ")][:2]
        assert any("[스포츠윤리센터]" in h for h in top2), res_hr.text[:800]


def test_v080_convert_hwp_to_hwpx_reuses_sha256_cache_across_newer_mtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import os
    import subprocess
    import time
    import zipfile

    import src.parser as parser_mod

    cache_dir = tmp_path / "converted_hwpx"
    cache_dir.mkdir()
    monkeypatch.setattr(parser_mod, "CONVERTED_HWPX_DIR", cache_dir)
    monkeypatch.setattr(parser_mod, "_find_node_and_kordoc_cli", lambda: ("node", "kordoc"))

    hwp_path = tmp_path / "sample.hwp"
    original_bytes = b"HWP-SAMPLE-BYTES-V1"
    hwp_path.write_bytes(original_bytes)
    expected_hwpx = cache_dir / "sample.hwpx"
    with zipfile.ZipFile(expected_hwpx, "w") as zf:
        zf.writestr("Contents/section0.xml", "<root/>")
    sidecar = cache_dir / "sample.hwpx.sha256"
    sidecar.write_text(hashlib.sha256(original_bytes).hexdigest(), encoding="utf-8")

    # 원본 .hwp mtime을 캐시보다 미래로 바꿔도 SHA-256이 같으면 재변환 없이 캐시를 재사용해야 함
    future = time.time() + 3600
    os.utime(hwp_path, (future, future))

    calls = 0

    def _fake_run(cmd, capture_output=True, text=True, timeout=120):
        nonlocal calls
        calls += 1
        out_idx = cmd.index("-o") + 1
        out_file = Path(cmd[out_idx])
        with zipfile.ZipFile(out_file, "w") as zf:
            zf.writestr("Contents/section0.xml", "<rebuilt/>")
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    out_cached, meta_cached = parser_mod.convert_hwp_to_hwpx(hwp_path)
    assert out_cached == expected_hwpx
    assert meta_cached == {"cached_hwpx": True}
    assert calls == 0

    # 원본 .hwp 바이트가 바뀌면 캐시를 무효화해 kordoc 재변환을 수행하고 사이드카를 갱신해야 함
    updated_bytes = b"HWP-SAMPLE-BYTES-V2"
    hwp_path.write_bytes(updated_bytes)
    out_rebuilt, meta_rebuilt = parser_mod.convert_hwp_to_hwpx(hwp_path)
    assert out_rebuilt == expected_hwpx
    assert "cached_hwpx" not in meta_rebuilt
    assert calls == 1
    assert sidecar.read_text(encoding="utf-8").strip() == hashlib.sha256(updated_bytes).hexdigest()
