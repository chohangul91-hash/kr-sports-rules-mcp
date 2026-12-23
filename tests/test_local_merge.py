"""막힌 단체를 로컬에서 수집해 배포 DB에 합치는 스크립트와 README 수치 갱신 테스트."""

from __future__ import annotations

import json
import sqlite3
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from scripts import local_merge as lm
from scripts import readme_sync
from src import intl_crawler, kpc_crawler
from src.db_builder import build_database

A, B, C = "대한씨름협회", "경기도체육회", "대한축구협회"


def _build(tmp_path: Path, name: str, docs: list[tuple[str, str, str, str]], **kwargs) -> Path:
    parsed = tmp_path / name
    parsed.mkdir()
    for i, (org, title, day, body) in enumerate(docs):
        chunks = [dict(chunk_type="article", article_num="제1조", article_title="목적", chapter="", content=body, has_table=False)]
        doc = dict(org_name=org, doc_type=title, effective_date=day, source_file=f"{org}_{title}_{day}.hwp", file_format=".hwp",
                   kordoc_converted=True, article_count=1, annex_count=0, chunks=chunks)
        (parsed / f"{i}.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    db = tmp_path / f"{name}.db"
    build_database(parsed_json_dir=parsed, db_path=db, **kwargs)
    return db


def _warnings(db: Path) -> dict[str, str]:
    conn = sqlite3.connect(db)
    try:
        return dict(conn.execute("SELECT org_name, legacy_warning FROM regulations").fetchall())
    finally:
        conn.close()


BASE_DOCS = [(A, "정관", "20250101", "씨름 정관 본문"), (B, "정관", "20250101", "도체육회 정관 본문"), (C, "정관", "20250101", "축구 정관 본문")]


def test_only_uncollected_orgs_are_copied_without_notice(tmp_path):
    base = _build(tmp_path, "base", BASE_DOCS)
    new = _build(tmp_path, "new", [(A, "정관", "20260101", "씨름 개정 정관")], fallback_db_path=base, untouched_orgs=[C])
    w = _warnings(new)
    assert w[A] == "" and w[C] == ""
    assert lm.NOTICE_MARK in w[B]  # 수집을 시도했지만 못 받은 단체는 안내가 붙는다


def test_copied_orgs_keep_merged_editions(tmp_path):
    """판본으로 묶어 둔 옛 지침이 다시 합칠 때 별개의 현행 규정으로 떨어져 나오지 않아야 한다."""
    org, title = "국민체육진흥공단", "법인예산및기금운용계획편성지침"
    base = _build(tmp_path, "base", [
        (org, title, "20180409", "2019년도 법인예산 및\n기금운용계획안 편성지침\n국민체육진흥공단"),
        (org, title, "20220503", "법인예산 및 기금운용계획 편성지침\n국민체육진흥공단"),
        *BASE_DOCS,
    ])
    conn = sqlite3.connect(base)  # 배포본처럼 옛 판본이 같은 규정명으로 묶인 상태로 맞춘다
    conn.execute("UPDATE regulations SET doc_type = ?, is_latest = effective_date = '20220503' WHERE org_name = ?", [title, org])
    conn.execute("UPDATE articles SET doc_type = ? WHERE org_name = ?", [title, org])
    conn.commit()
    conn.close()

    def rows(db: Path) -> list[tuple]:
        conn = sqlite3.connect(db)
        try:
            return conn.execute("SELECT doc_type, effective_date, is_latest FROM regulations WHERE org_name = ? ORDER BY 2", [org]).fetchall()
        finally:
            conn.close()

    assert rows(base) == [(title, "20180409", 0), (title, "20220503", 1)]
    for name, kwargs in (("merge", {"untouched_orgs": [org, B, C]}), ("sync", {})):  # 로컬 병합과 주간 갱신 모두
        new = _build(tmp_path, name, [(A, "정관", "20260101", "개정 정관")], fallback_db_path=base, **kwargs)
        assert rows(new) == rows(base)


def _reread_setup(tmp_path: Path, monkeypatch, parsed_body: str | None) -> tuple[Path, Path]:
    """배포본에 A 단체 문서 2건이 있고, 그중 정관의 원본만 로컬에 있는 상태."""
    work = tmp_path / "work"
    (work / "base").mkdir(parents=True)
    base = _build(tmp_path, "base", [*BASE_DOCS, (A, "등록규정", "20250101", "씨름 등록규정 본문")])
    base.rename(work / "base" / "sports_rules.db")
    pdf = tmp_path / f"{A}_정관_20250101.hwp"
    pdf.write_bytes(b"original")
    files = {"u": {"org_name": A, "saved_filename": pdf.name, "sha256": lm._sha256(pdf)}}
    (work / "base" / "crawler_state.json").write_text(json.dumps({"files": files}), encoding="utf-8")

    def parse(raw_docs_dir, parsed_json_dir, max_workers):
        if parsed_body is None:
            return [{"source_file": pdf.name, "error": "본문의 숫자가 빠짐"}]
        parsed_json_dir.mkdir(exist_ok=True)
        chunks = [dict(chunk_type="article", article_num="제1조", article_title="목적", chapter="", content=parsed_body, has_table=False)]
        doc = dict(org_name=A, doc_type="정관", effective_date="20250101", source_file=pdf.name, file_format=".hwp",
                   kordoc_converted=True, article_count=1, annex_count=0, chunks=chunks)
        (parsed_json_dir / "a.json").write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
        return [doc]

    monkeypatch.setattr(lm.parser_mod, "parse_all_raw_docs", parse)
    return work, pdf


def test_reread_replaces_only_the_given_document(tmp_path, monkeypatch):
    work, pdf = _reread_setup(tmp_path, monkeypatch, "다시 읽은 씨름 정관 본문")
    merged, files, orgs = lm.merge_reread([pdf], work)
    assert files == {pdf.name} and orgs == {A}
    base = work / "base" / "sports_rules.db"
    problems, notes = lm.compare_reread(base, merged, files)
    assert problems == [] and len(notes) == 1 and "정관" in notes[0]
    conn = sqlite3.connect(merged)
    body = dict(conn.execute("SELECT r.org_name || r.doc_type, a.content FROM regulations r JOIN articles a ON a.regulation_id = r.id WHERE r.is_latest = 1"))
    assert len(body) == 4 and "다시 읽은" in body[f"{A}정관"] and body[f"{A}등록규정"] == "씨름 등록규정 본문"
    assert not any(_warnings(merged).values())

    conn.execute("UPDATE regulations SET is_latest = 0 WHERE source_file = ?", [pdf.name])
    conn.execute("UPDATE articles SET content = '몰래 바뀜' WHERE content = '씨름 등록규정 본문'")
    conn.commit()
    conn.close()
    problems = lm.compare_reread(base, merged, files)[0]
    assert any("등록규정" in p for p in problems) and any("현행이 바뀜" in p for p in problems)


def test_reread_keeps_the_deployed_title(tmp_path, monkeypatch):
    """'(국제_영문판)' 같은 규정명은 다른 문서와 견줘 붙으므로, 한 건만 다시 읽어도 배포본 이름을 유지한다."""
    work, pdf = _reread_setup(tmp_path, monkeypatch, "다시 읽은 본문")
    with sqlite3.connect(work / "base" / "sports_rules.db") as conn:
        conn.execute("UPDATE regulations SET doc_type = '정관(국제_영문판)' WHERE source_file = ?", [pdf.name])
        conn.execute("UPDATE articles SET doc_type = '정관(국제_영문판)' WHERE org_name = ? AND doc_type = '정관'", [A])
    merged, files, _ = lm.merge_reread([pdf], work)
    assert lm.compare_reread(work / "base" / "sports_rules.db", merged, files)[0] == []


def test_reread_refuses_a_different_original_and_unreadable_text(tmp_path, monkeypatch):
    work, pdf = _reread_setup(tmp_path, monkeypatch, None)
    with pytest.raises(lm.Stop, match="읽지 못한 문서"):
        lm.merge_reread([pdf], work)
    (tmp_path / "newer").mkdir()
    work, pdf = _reread_setup(tmp_path / "newer", monkeypatch, "개정된 정관 본문")
    pdf.write_bytes(b"newer edition")
    with pytest.raises(lm.Stop, match="같은 파일이 아닙니다"):
        lm.merge_reread([pdf], work)


def test_reread_accepts_an_unrecorded_original_only_when_the_text_is_identical(tmp_path, monkeypatch):
    """국제 연맹 문서는 수집 기록에 해시가 없어, 배포본과 글자가 모두 같은지로 원본을 확인한다."""
    same = next(d[3] for d in BASE_DOCS if d[:2] == (A, "정관"))
    work, pdf = _reread_setup(tmp_path, monkeypatch, same.replace(" ", "\n"))
    (work / "base" / "crawler_state.json").write_text(json.dumps({"files": {}}), encoding="utf-8")
    assert lm.merge_reread([pdf], work)[1] == {pdf.name}


def test_targets_come_from_notice_and_failed_crawls(tmp_path):
    base = _build(tmp_path, "base", BASE_DOCS)
    new = _build(tmp_path, "new", [(A, "정관", "20260101", "씨름 개정 정관")], fallback_db_path=base, untouched_orgs=[C])
    assert lm.pick_targets(new, {"org_failures": {"부산광역시축구협회": {}}}) == {B, "부산광역시축구협회"}


def test_compare_passes_clean_merge_and_blocks_loss_or_side_effects(tmp_path):
    base = _build(tmp_path, "base", [*BASE_DOCS, (A, "회계규정", "20240101", "씨름 회계규정 본문")])
    good = _build(tmp_path, "good", [(A, "정관", "20260101", "개정 정관"), (A, "회계규정", "20240101", "씨름 회계규정 본문"),
                                     (A, "등록규정", "20260915", "새 등록규정")], fallback_db_path=base, untouched_orgs=[B, C])
    problems, notes = lm.compare(base, good, {A})
    assert problems == [] and any("새 규정: 대한씨름협회 등록규정" in n for n in notes)

    lost = _build(tmp_path, "lost", [(A, "정관", "20260101", "개정 정관")], fallback_db_path=base, untouched_orgs=[B, C])
    problems, _ = lm.compare(base, lost, {A})
    assert len(problems) == 1 and "사라진 현행 규정: 대한씨름협회 회계규정" in problems[0]
    assert lm.compare(base, lost, {A}, allow=["회계규정"])[0] == []

    changed = _build(tmp_path, "changed", [*BASE_DOCS[:2], (C, "정관", "20250101", "달라진 본문"), (A, "회계규정", "20240101", "씨름 회계규정 본문")])
    assert lm.compare(base, changed, {A, B})[0] == [f"수집하지 않은 단체의 내용이 바뀜: {C}"]


@pytest.mark.parametrize("error, retried", [
    ("search '규정' ReadTimeout", True), ("The read operation timed out", True), ("[Errno 54] Connection reset by peer", True),
    ("Server error '503 Service Unavailable' for url", True), ("Client error '404 Not Found' for url", False),
    ("유효한 문서 바이너리가 아닙니다 (len=5463, ct=text/html)", False),
])
def test_only_connection_failures_are_retried(error, retried):
    res = {"dom": [dict(org_name=A, status="failed", error=error), dict(org_name=B, status="downloaded", error=None)], "kpc": [], "intl": []}
    assert lm.transient_orgs(res, {A, B}) == ({A} if retried else set())


def test_retry_replaces_only_the_failed_org(tmp_path, monkeypatch):
    (tmp_path / "base").mkdir()
    (tmp_path / "base/crawler_state.json").write_text("{}", encoding="utf-8")
    calls = []

    def fake(targets, work, workers):
        calls.append(set(targets))
        first = len(calls) == 1
        rows = [dict(org_name=o, title="정관", status="failed" if first and o == A else "downloaded", error="ReadTimeout" if first else None) for o in sorted(targets)]
        return {"dom": rows, "kpc": [], "intl": []}

    monkeypatch.setattr(lm, "_crawl_once", fake)
    res = lm.crawl({A, B}, tmp_path)
    assert calls == [{A, B}, {A}] and sorted((r["org_name"], r["status"]) for r in res["dom"]) == [(B, "downloaded"), (A, "downloaded")]


def test_crawl_result_is_reused_only_for_same_base_within_a_day():
    key = {"base_sha": "a", "base_state_sha": "b", "targets": [A]}
    now = datetime.now()
    assert lm._crawl_is_fresh({**key, "crawled_at": now.isoformat()}, key)
    assert not lm._crawl_is_fresh({**key, "crawled_at": (now - timedelta(hours=25)).isoformat()}, key)
    assert not lm._crawl_is_fresh({**key, "base_sha": "x", "crawled_at": now.isoformat()}, key)
    assert not lm._crawl_is_fresh({}, key)


def test_convert_worker_stops_when_the_machine_overheats(tmp_path, monkeypatch):
    (tmp_path / "raw").mkdir()
    for i in range(3):
        (tmp_path / "raw" / f"{i}.pdf").write_bytes(b"%PDF")
    done, heat = [], iter([5, 6])
    monkeypatch.setattr(lm.parser_mod, "CONVERTED_HWPX_DIR", tmp_path)
    monkeypatch.setattr(lm.parser_mod, "parse_single_file", lambda f, out: done.append(f.name))
    monkeypatch.setattr(lm, "_heat_events", lambda: next(heat))
    monkeypatch.setattr(lm, "HEAT_CHECK_SEC", -1)
    assert lm.convert_worker(tmp_path) == lm.EXIT_HEAT and done == ["0.pdf"]

    monkeypatch.setattr(lm.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=lm.EXIT_HEAT))
    with pytest.raises(lm.Stop, match="과열"):
        lm.convert(tmp_path)


def _ready(tmp_path: Path, monkeypatch) -> tuple[Path, list[list[str]]]:
    """검사를 통과한 작업 폴더와, 실제로 올리지 않고 명령만 기록하는 가짜 실행기."""
    work = tmp_path / "work"
    (work / "base").mkdir(parents=True)
    (work / "base" / lm.DB_GZ).write_bytes(b"old")
    (work / "merged.db").write_bytes(_build(tmp_path, "merged", BASE_DOCS).read_bytes())
    (work / "crawler_state.json").write_text('{"files": {}}', encoding="utf-8")
    base_sha = lm._sha256(work / "base" / lm.DB_GZ)
    state_sha = lm.hashlib.sha256(b"state").hexdigest()
    lm._write_json(work / "run.json", {"passed": True, "merged_sha": lm._sha256(work / "merged.db"), "base_sha": base_sha, "base_state_sha": state_sha})

    repo = tmp_path / "repo"
    (repo / "db").mkdir(parents=True)
    (repo / "README.md").write_text("옛 README", encoding="utf-8")
    calls: list[list[str]] = []
    live = {"sha": base_sha}

    def run(cmd, **_):
        calls.append(cmd)
        if cmd[:3] == ["gh", "release", "upload"] and cmd[4].endswith(lm.DB_GZ):
            live["sha"] = lm._sha256(Path(cmd[4]))
        if cmd[:3] == ["gh", "release", "download"]:
            out = Path(cmd[cmd.index("-D") + 1])
            out.mkdir(exist_ok=True)
            (out / lm.DB_GZ).write_bytes((work / "upload" / lm.DB_GZ).read_bytes())
        return ""

    monkeypatch.setattr(lm, "BASE_DIR", repo)
    monkeypatch.setattr(lm, "_run", run)
    monkeypatch.setattr(lm, "_remote_sha", lambda: live["sha"])
    monkeypatch.setattr(lm, "_remote_state", lambda: "state")
    monkeypatch.setattr(lm.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setattr(lm.readme_sync, "README_PATH", repo / "README.md")
    monkeypatch.setattr(lm.readme_sync, "render", lambda text, db, day: "새 README")
    monkeypatch.setenv("SPORTS_RULES_MIN_REGS", "1")
    return work, calls


def test_publish_backs_up_the_live_db_before_uploading(tmp_path, monkeypatch):
    work, calls = _ready(tmp_path, monkeypatch)
    lm.publish(work)
    uploads = [[Path(p).name for p in c[4:6]] for c in calls if c[:3] == ["gh", "release", "upload"]]
    assert uploads == [[lm.PREV_GZ, lm.PREV_SHA], [lm.DB_GZ, lm.DB_SHA]]
    assert (work / "upload" / lm.PREV_GZ).read_bytes() == b"old"
    sha, name = (work / "upload" / lm.DB_SHA).read_text(encoding="utf-8").split()
    assert name == "db/sports_rules.db.gz" and sha == lm._sha256(work / "upload" / lm.DB_GZ)
    assert (lm.BASE_DIR / "README.md").read_text(encoding="utf-8") == "새 README" and (lm.BASE_DIR / lm.STATE_FILE).exists()


@pytest.mark.parametrize("case, message", [
    ("not_passed", "검사를 통과한 결과가 없습니다"), ("db_modified", "검사를 통과한 결과가 없습니다"),
    ("release_changed", "그사이 배포 DB"), ("state_changed", "그사이 배포 DB"), ("dirty", "저장하지 않은 수정"),
    ("behind", "뒤처져"), ("readme", "README 수치"),
])
def test_publish_refuses_before_uploading_anything(tmp_path, monkeypatch, case, message):
    work, calls = _ready(tmp_path, monkeypatch)
    if case == "not_passed":
        lm._write_json(work / "run.json", {"merged_sha": lm._sha256(work / "merged.db")})
    elif case == "db_modified":
        (work / "merged.db").write_bytes(b"changed")
    elif case == "release_changed":
        monkeypatch.setattr(lm, "_remote_sha", lambda: "f" * 64)
    elif case == "state_changed":
        monkeypatch.setattr(lm, "_remote_state", lambda: "새 기록")
    elif case == "dirty":
        monkeypatch.setattr(lm, "_run", lambda cmd, **_: calls.append(cmd) or (" M README.md" if cmd[1] == "status" else ""))
    elif case == "behind":
        monkeypatch.setattr(lm.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=1))
    else:
        monkeypatch.setattr(lm.readme_sync, "render", lambda *a: (_ for _ in ()).throw(ValueError("표에 없는 단체")))
    with pytest.raises(lm.Stop, match=message):
        lm.publish(work)
    assert not [c for c in calls if c[:3] == ["gh", "release", "upload"]]


def test_kpc_crawl_can_be_limited_to_orgs(tmp_path, monkeypatch):
    jobs = [kpc_crawler.KpcRuleJob(org_name=o, title="정관", portal_url=f"https://e.kr/{i}", hint_date=None) for i, o in enumerate(("대한장애인체육회", "대한장애인조정연맹"))]
    lists = [dict(org_name=o, status="failed", title="(목록 조회 실패)") for o in ("대한장애인육상연맹", "대한장애인조정연맹")]
    monkeypatch.setattr(kpc_crawler, "_collect_kpc_jobs_with_failures", lambda client: (jobs, lists))
    monkeypatch.setattr(kpc_crawler, "_save_kpc_doc", lambda job, *a: dict(org_name=job.org_name, status="downloaded"))
    got = kpc_crawler.crawl_kpc_rules(tmp_path, tmp_path / "state.json", only_orgs={"대한장애인조정연맹"})
    assert [(r["org_name"], r["status"]) for r in got] == [("대한장애인조정연맹", "failed"), ("대한장애인조정연맹", "downloaded")]


def test_international_crawl_writes_to_the_given_state_file(tmp_path, monkeypatch):
    real = httpx.Client
    monkeypatch.setattr(intl_crawler.httpx, "Client", lambda **k: real(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"%PDF-1.7"))))
    monkeypatch.setattr(intl_crawler, "STATE_PATH", tmp_path / "must_not_exist.json")
    (tmp_path / "s.json").write_text(json.dumps([dict(org_name="세계연맹", doc_type="Rules", effective_date="20260101", url="https://e.org/r.pdf")]), encoding="utf-8")
    intl_crawler.crawl_international_rules(tmp_path / "s.json", tmp_path / "raw", state_path=tmp_path / "state.json")
    assert "세계연맹_Rules_20260101.pdf" in json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["files"]
    assert not (tmp_path / "must_not_exist.json").exists()


def test_readme_numbers_follow_the_db_and_unknown_org_is_reported(tmp_path):
    """실제 README 형식이 바뀌면 수치를 갱신할 수 없으므로 현재 README로 확인합니다."""
    text = readme_sync.README_PATH.read_text(encoding="utf-8")
    db = _build(tmp_path, "db", [(C, "정관", "20250101", "축구 정관"), (C, "정관", "20260101", "축구 개정 정관"), (A, "정관", "20250101", "씨름 정관")])
    out = readme_sync.render(text, db, date(2026, 12, 23))
    assert "총 **2개 단체**, 규정 **3건**(최신본 2건)" in out and "2026년 12월 23일 기준입니다." in out
    assert "|  | **합계** | **2** | **2** | **0** | **0** |" in out
    assert readme_sync.render(out, db, date(2026, 12, 23)) == out

    other = _build(tmp_path, "other", [("새로운협회", "정관", "20250101", "본문")])
    with pytest.raises(ValueError, match="새로운협회"):
        readme_sync.render(text, other, date(2026, 12, 23))
