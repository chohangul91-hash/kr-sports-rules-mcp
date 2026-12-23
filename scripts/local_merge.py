"""GitHub 자동 갱신이 접속하지 못하는 단체를 이 컴퓨터에서 수집해 배포 DB에 합친다.

사용 예:
  # 1) 수집 → 변환 → 합치기 → 검사. 배포 DB는 바꾸지 않는다
  python scripts/local_merge.py

  # 2) 검사를 통과한 결과를 db-latest에 올리고 crawler_state.json·README를 고친다
  python scripts/local_merge.py --publish

  # 특정 단체만 다시 수집
  python scripts/local_merge.py --orgs 대한씨름협회,경기도체육회

  # 다시 수집하지 않고, 본문을 다시 읽은 문서(scripts/run_ocr_cache.py)만 배포 DB에서 바꾸기
  python scripts/local_merge.py --reread raw_docs/대한루지경기연맹_정관_20260609.pdf

대상 단체는 배포 DB에서 `이전 자료` 안내가 붙은 단체와 수집 기록에 실패로 남은 단체를 자동으로 고른다.
중간에 멈춰도 같은 명령을 다시 실행하면 이어서 한다. 작업 파일은 `.local_merge/`에 두며 지워도 된다.
변환은 과열을 막으려고 저전력으로 한 개씩 하므로, 처음에는 오래 걸리고 다음부터는 바뀐 문서만 변환한다.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import unicodedata
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import src.parser as parser_mod  # noqa: E402
from run_all import sync_compressed_db  # noqa: E402
from scripts import readme_sync  # noqa: E402
from scripts.check_db_diff import MAX_FILENAME_TITLES, audit_single_db  # noqa: E402
from src import crawler, db_builder, intl_crawler, kpc_crawler  # noqa: E402
from src.mcp_server import _decompress_and_validate_sqlite  # noqa: E402

WORK_DIR = BASE_DIR / ".local_merge"
STATE_FILE = "db/crawler_state.json"
RELEASE = "db-latest"
DB_GZ, DB_SHA = "sports_rules.db.gz", "sports_rules.db.gz.sha256"
PREV_GZ, PREV_SHA = "sports_rules.previous.db.gz", "sports_rules.previous.db.gz.sha256"
NOTICE_MARK = "이전 자료(마지막 확인:"
CRAWL_MAX_AGE = timedelta(hours=24)
HEAT_CHECK_SEC = 30
EXIT_HEAT = 3
SUPPORTED_EXTS = {".hwp", ".hwpx", ".pdf", ".html", ".htm"}
# 다시 시도하면 될 수 있는 연결 문제. 404나 문서가 아닌 응답은 다시 해도 같으므로 제외한다
RE_TRANSIENT = re.compile(r"time[d ]*out|connect|disconnect|reset|RemoteProtocol|ReadError|HTTPStatusError on|HTTP 5\d\d|Server error", re.I)


class Stop(Exception):
    """사용자에게 이유를 알리고 멈춥니다."""


def _run(cmd: list[str], **kw: Any) -> str:
    proc = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, **kw)
    if proc.returncode != 0:
        raise Stop(f"명령 실패({proc.returncode}): {' '.join(cmd[:4])} … {(proc.stderr or proc.stdout).strip()[-400:]}")
    return proc.stdout


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _open_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)


def _read_json(path: Path, default: Any = None) -> Any:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ---------------------------------------------------------------- 1. 기준 자료


def _remote_sha() -> str:
    out = _run(["gh", "release", "download", RELEASE, "-p", DB_SHA, "-O", "-"]).split()
    if not out or not re.fullmatch(r"[0-9a-f]{64}", out[0]):
        raise Stop("db-latest의 체크섬을 읽지 못했습니다.")
    return out[0]


def _remote_state() -> str:
    """주간 갱신이 main에 커밋한 최신 수집 기록. 로컬 사본은 오래됐을 수 있어 쓰지 않습니다."""
    _run(["git", "fetch", "-q", "origin", "main"])
    return _run(["git", "show", f"origin/main:{STATE_FILE}"])


def prepare_base(work: Path) -> dict[str, str]:
    """현재 배포 DB와 수집 기록을 내려받아 기준으로 삼습니다."""
    base = work / "base"
    base.mkdir(parents=True, exist_ok=True)
    sha, gz, db = _remote_sha(), base / DB_GZ, base / "sports_rules.db"
    if not gz.exists() or _sha256(gz) != sha or not db.exists():
        print("배포 DB 내려받는 중…", flush=True)
        _run(["gh", "release", "download", RELEASE, "-p", DB_GZ, "-D", str(base), "--clobber"])
        _decompress_and_validate_sqlite(gz, db, expected_sha256=sha)
    state = _remote_state()
    (base / "crawler_state.json").write_text(state, encoding="utf-8")
    return {"base_sha": sha, "base_state_sha": hashlib.sha256(state.encode()).hexdigest()}


def pick_targets(base_db: Path, state: dict[str, Any]) -> set[str]:
    conn = _open_ro(base_db)
    try:
        marked = {r[0] for r in conn.execute("SELECT DISTINCT org_name FROM regulations WHERE legacy_warning LIKE ?", [f"%{NOTICE_MARK}%"])}
    finally:
        conn.close()
    return marked | set(state.get("org_failures", {}))


# ---------------------------------------------------------------- 2. 수집


def _crawl_once(targets: set[str], work: Path, workers: int) -> dict[str, list[dict[str, Any]]]:
    raw, state = work / "raw", work / "crawler_state.json"
    sources: list[dict[str, Any]] = []
    for path in (crawler.SOURCES_PATH, crawler.REGIONAL_SOURCES_PATH, crawler.REGIONAL_MEMBER_SOURCES_PATH):
        sources += [s for s in _read_json(path)["sources"] if s["org_name"] in targets]
    intl = [i for i in _read_json(intl_crawler.INTL_SOURCES_PATH) if i["org_name"] in targets]
    res: dict[str, list[dict[str, Any]]] = {"dom": [], "kpc": [], "intl": []}
    if sources:
        _write_json(work / "sources.json", {"sources": sources})
        found = crawler.run_crawler(sources_path=work / "sources.json", raw_docs_dir=raw, state_path=state, max_workers=workers)
        res["dom"] = [{**asdict(r), "filepath": str(r.filepath)} for r in found]
    res["kpc"] = kpc_crawler.crawl_kpc_rules(raw_docs_dir=raw, state_path=state, max_workers=min(workers, 6), only_orgs=targets)
    if intl:
        _write_json(work / "intl_sources.json", intl)
        found = intl_crawler.crawl_international_rules(sources_path=work / "intl_sources.json", raw_docs_dir=raw, state_path=state)
        res["intl"] = [{"org_name": str(r["file"]).split("_")[0], **r} for r in found]
    return res


def transient_orgs(res: dict[str, list[dict[str, Any]]], targets: set[str]) -> set[str]:
    out: set[str] = set()
    for r in (*res["dom"], *res["kpc"], *res["intl"]):
        if r["status"] == "failed" and RE_TRANSIENT.search(str(r.get("error") or "")):
            out |= targets if r["org_name"] == "__KPC_ALL_MEMBERS__" else {r["org_name"]}
    return out & targets


def crawl(targets: set[str], work: Path) -> dict[str, list[dict[str, Any]]]:
    # 홈페이지에서 내려간 문서가 섞이지 않도록 원본은 매번 새로 받는다. 변환 결과는 원본 해시로 확인하고 재사용한다
    shutil.rmtree(work / "raw", ignore_errors=True)
    (work / "raw").mkdir(parents=True)
    shutil.copyfile(work / "base" / "crawler_state.json", work / "crawler_state.json")
    res = _crawl_once(targets, work, workers=8)
    if retry := transient_orgs(res, targets):
        print(f"연결 문제로 실패한 단체 {len(retry)}곳을 다시 시도합니다.", flush=True)
        again = _crawl_once(retry, work, workers=4)
        res = {k: [r for r in v if r["org_name"] not in retry] + again[k] for k, v in res.items()}
    return res


def print_crawl(res: dict[str, list[dict[str, Any]]]) -> None:
    rows = [*res["dom"], *res["kpc"], *res["intl"]]
    failed = [r for r in rows if r["status"] == "failed"]
    print(f"수집 결과 {len(rows)}건 중 실패 {len(failed)}건")
    for r in failed:
        reason = re.sub(r"\s+", " ", str(r.get("error") or ""))[:80]
        print(f"  실패 {r['org_name']} | {str(r.get('title') or r.get('file'))[:40]} | {reason}")


# ---------------------------------------------------------------- 3. 변환


def _heat_events() -> int:
    """macOS가 과열로 비상 잠자기에 들어간 횟수. 다른 운영체제에서는 0입니다."""
    if sys.platform != "darwin":
        return 0
    return subprocess.run(["pmset", "-g", "log"], capture_output=True, text=True, errors="replace").stdout.count("Thermal Emergency")


def _raw_files(work: Path) -> list[Path]:
    return sorted(p for p in (work / "raw").iterdir() if p.is_file() and p.suffix.lower() in SUPPORTED_EXTS)


def convert_worker(work: Path) -> int:
    """남은 문서를 한 개씩 변환합니다. 과열 기록이 새로 생기면 EXIT_HEAT로 멈춥니다."""
    parser_mod.CONVERTED_HWPX_DIR = work / "hwpx"
    parsed = work / "parsed"
    parsed.mkdir(exist_ok=True)
    todo = [f for f in _raw_files(work) if parser_mod._load_reusable_summary(f, parsed / f"{f.stem}.json") is None]
    print(f"변환할 문서 {len(todo)}개", flush=True)
    heat, last = _heat_events(), time.monotonic()
    for n, f in enumerate(todo, 1):
        started = time.monotonic()
        try:
            parser_mod.parse_single_file(f, parsed)
        except Exception as exc:  # noqa: BLE001 - 실패한 문서는 합칠 때 다시 모아 기존 내용을 유지한다
            print(f"  변환 실패 {f.name[:80]}: {str(exc)[:100]}", flush=True)
        time.sleep(min(0.3, (time.monotonic() - started) * 0.3))
        if time.monotonic() - last > HEAT_CHECK_SEC:
            last = time.monotonic()
            print(f"  {n} / {len(todo)}", flush=True)
            if _heat_events() > heat:
                return EXIT_HEAT
    return 0


def convert(work: Path) -> None:
    prefix = ["caffeinate", "-i", "taskpolicy", "-b"] if sys.platform == "darwin" else ["nice", "-n", "19"]
    code = subprocess.run([*prefix, sys.executable, str(Path(__file__).resolve()), "--work-dir", str(work), "--convert-worker"], cwd=BASE_DIR).returncode
    if code == EXIT_HEAT:
        raise Stop("컴퓨터가 과열돼 변환을 멈췄습니다. 덮개를 열고 식힌 뒤 같은 명령을 다시 실행하면 이어서 합니다.")
    if code != 0:
        raise Stop(f"변환이 비정상 종료했습니다(코드 {code}). 같은 명령을 다시 실행하면 이어서 합니다.")


# ---------------------------------------------------------------- 4. 합치기


def merge(targets: set[str], res: dict[str, list[dict[str, Any]]], work: Path) -> Path:
    parser_mod.CONVERTED_HWPX_DIR = work / "hwpx"
    summaries = parser_mod.parse_all_raw_docs(raw_docs_dir=work / "raw", parsed_json_dir=work / "parsed", max_workers=1)
    state, base_db, merged = work / "crawler_state.json", work / "base" / "sports_rules.db", work / "merged.db"
    dom = [crawler.CrawlResult(**{**r, "filepath": Path(r["filepath"])}) for r in res["dom"]]
    files, orgs = crawler.collect_failed_fallback_targets(dom, state_path=state, intl_results=res["intl"], kpc_results=res["kpc"])
    files += [str(s["source_file"]) for s in summaries if "error" in s and s.get("source_file")]
    conn = _open_ro(base_db)
    try:
        untouched = {r[0] for r in conn.execute("SELECT DISTINCT org_name FROM regulations")} - targets
    finally:
        conn.close()
    db_builder.build_database(
        parsed_json_dir=work / "parsed",
        db_path=merged,
        fallback_db_path=base_db,
        failed_source_files=files,
        failed_orgs=orgs,
        crawler_state_path=state,
        source_files=[str(s.get("source_file") or "") for s in summaries],
        untouched_orgs=untouched,
    )
    return merged


def _squeezed(text: str) -> str:
    """원본이 같은지 견줄 글자와 숫자만 남깁니다. 글머리표 같은 기호는 DB를 만들 때 바뀌어 빼고 봅니다."""
    return re.sub(r"[\W_]+", "", text)


def merge_reread(paths: list[Path], work: Path) -> tuple[Path, set[str], set[str]]:
    """배포본과 같은 원본에서 다시 읽은 문서만 바꿔 넣고 (합친 DB, 문서 파일명, 단체)를 돌려줍니다."""
    base_db, state_path, sub = work / "base" / "sports_rules.db", work / "crawler_state.json", work / "reread"
    shutil.copyfile(work / "base" / "crawler_state.json", state_path)
    known = {(name, v.get("sha256")) for v in _read_json(state_path)["files"].values() for name in str(v.get("saved_filename") or "").split(", ")}
    names = {unicodedata.normalize("NFC", p.name): p for p in paths}
    conn = _open_ro(base_db)
    try:
        org_of = dict(conn.execute("SELECT source_file, org_name FROM regulations"))
        title_of = dict(conn.execute("SELECT source_file, doc_type FROM regulations"))
        if bad := sorted(n for n, p in names.items() if n not in org_of or not p.is_file()):
            raise Stop(f"배포 DB에 실린 원본이 아닙니다: {', '.join(bad)}")
        # 국제 연맹 문서는 수집 기록에 해시가 없으므로, 읽은 글자가 배포본과 모두 같을 때만 같은 원본으로 봅니다.
        unproven = {n: "" for n, p in names.items() if (n, _sha256(p)) not in known}
        for n in unproven:
            rows = conn.execute("SELECT a.content FROM articles a JOIN regulations r ON r.id = a.regulation_id WHERE r.source_file = ? ORDER BY a.id", (n,))
            unproven[n] = _squeezed("".join(r[0] for r in rows))
    finally:
        conn.close()
    shutil.rmtree(sub / "raw", ignore_errors=True)
    (sub / "raw").mkdir(parents=True)
    (sub / "parsed").mkdir(exist_ok=True)
    for f in (sub / "parsed").iterdir():  # 이번 문서의 결과는 원본·파서 버전·보관 본문이 그대로면 다시 쓴다
        if unicodedata.normalize("NFC", f.stem) not in {Path(n).stem for n in names}:
            f.unlink()
    for name, path in names.items():
        shutil.copyfile(path, sub / "raw" / name)
    parser_mod.CONVERTED_HWPX_DIR = work / "hwpx"
    summaries = parser_mod.parse_all_raw_docs(raw_docs_dir=sub / "raw", parsed_json_dir=sub / "parsed", max_workers=1)
    if failed := [f"{s.get('source_file')}: {str(s['error'])[:120]}" for s in summaries if "error" in s]:
        raise Stop("읽지 못한 문서가 있습니다.\n  " + "\n  ".join(failed))
    texts = {}
    for f in (sub / "parsed").glob("*.json"):
        doc = _read_json(f)
        name = unicodedata.normalize("NFC", doc["source_file"])
        texts[name] = _squeezed("".join(c["content"] for c in doc["chunks"]))
        if doc["doc_type"] != title_of[name]:  # '(국제_영문판)'처럼 같은 단체의 다른 문서와 견줘 정한 규정명을 유지한다
            _write_json(f, {**doc, "doc_type": title_of[name]})
    if unlike := sorted(n for n, text in unproven.items() if texts.get(n) != text):
        raise Stop(f"배포 DB에 실린 원본과 같은 파일이 아닙니다: {', '.join(unlike)}")
    merged = work / "merged.db"
    db_builder.build_database(
        parsed_json_dir=sub / "parsed",
        db_path=merged,
        fallback_db_path=base_db,
        crawler_state_path=state_path,
        source_files=list(names),
        untouched_orgs=set(org_of.values()),
    )
    return merged, set(names), {org_of[n] for n in names}


# ---------------------------------------------------------------- 5. 검사


def _load_regs(db: Path) -> list[dict[str, Any]]:
    conn = _open_ro(db)
    try:
        if (ok := conn.execute("PRAGMA integrity_check").fetchone()[0]) != "ok":
            raise Stop(f"DB 무결성 검사 실패: {ok}")
        exact: dict[int, Any] = defaultdict(hashlib.md5)
        loose: dict[int, Any] = defaultdict(hashlib.md5)
        size: Counter[int] = Counter()
        for rid, text in conn.execute("SELECT regulation_id, content FROM articles ORDER BY id"):
            exact[rid].update((text or "").encode() + b"\0")
            loose[rid].update(re.sub(r"\s+", "", text or "").encode())
            size[rid] += len(text or "")
        cols = ("id", "org", "title", "date", "latest", "articles", "file", "warning")
        rows = conn.execute(
            "SELECT id, org_name, doc_type, effective_date, is_latest, article_count, source_file, COALESCE(legacy_warning, '') FROM regulations"
        ).fetchall()
    finally:
        conn.close()
    regs = [dict(zip(cols, r)) for r in rows]
    for r in regs:
        r.update(exact=exact[r["id"]].hexdigest(), body=loose[r["id"]].hexdigest(), size=size[r["id"]])
    return regs


def compare(base_db: Path, merged_db: Path, targets: set[str], allow: list[str] | None = None) -> tuple[list[str], list[str]]:
    """배포본과 비교해 (배포를 막을 문제, 사람이 볼 참고 사항)을 돌려줍니다."""
    old, new = _load_regs(base_db), _load_regs(merged_db)
    problems: list[str] = []
    notes: list[str] = []

    def by_org(regs: list[dict[str, Any]]) -> dict[str, Counter[tuple[Any, ...]]]:
        out: dict[str, Counter[tuple[Any, ...]]] = defaultdict(Counter)
        for r in regs:
            out[r["org"]][tuple(r[k] for k in ("title", "date", "latest", "articles", "file", "warning", "exact"))] += 1
        return out

    before, after = by_org(old), by_org(new)
    problems += [f"사라진 단체: {o}" for o in sorted(set(before) - set(after))]
    problems += [f"수집하지 않은 단체의 내용이 바뀜: {o}" for o in sorted(set(before) - targets) if o in after and before[o] != after[o]]

    latest_old, latest_new = ([r for r in regs if r["latest"]] for regs in (old, new))
    keys, bodies = defaultdict(set), defaultdict(set)
    for r in new:
        keys[r["org"]].add(db_builder._subject_key(r["title"]))
        bodies[r["org"]].add(r["body"])
    for r in latest_old:
        if db_builder._subject_key(r["title"]) in keys[r["org"]] or r["body"] in bodies[r["org"]]:
            continue
        label = f"{r['org']} {r['title']} ({r['date']}, {r['file']})"
        (notes if any(a in label for a in allow or []) else problems).append(f"사라진 현행 규정: {label}")

    audit = audit_single_db(merged_db)
    if audit["summary"]["empty_stub_total"]:
        problems.append(f"본문이 빈 조항 {audit['summary']['empty_stub_total']}건")
    problems += [f"겹치는 현행 규정: {d['org_name']} {d['doc_a']} / {d['doc_b']}" for d in audit["dup_latest_pairs"]]
    problems += [f"본문을 읽을 수 없는 현행 규정: {d['org_name']} {d['doc_type']} ({d['reason']})" for d in audit["unreadable_regs"]]
    if len(audit["filename_titles"]) > MAX_FILENAME_TITLES:
        problems += [f"파일명이 규정명이 됨: {d['org_name']} {d['doc_type']}" for d in audit["filename_titles"]]

    n_old, n_new = Counter(r["org"] for r in latest_old), Counter(r["org"] for r in latest_new)
    for org in sorted(n_old):
        if org in after and n_old[org] >= 10 and n_new[org] < n_old[org] * 0.7:
            problems.append(f"현행 규정 수 30% 이상 감소: {org} {n_old[org]} → {n_new[org]}")
        elif n_old[org] != n_new[org]:
            notes.append(f"현행 규정 수 변화: {org} {n_old[org]} → {n_new[org]}")

    old_keys, old_bodies = defaultdict(set), defaultdict(set)
    for r in old:
        old_keys[r["org"]].add(db_builder._subject_key(r["title"]))
        old_bodies[r["org"]].add(r["body"])
    same_body: dict[tuple[str, str], list[str]] = defaultdict(list)
    for r in latest_new:
        if r["org"] not in targets:
            continue
        if r["size"] > 300:
            same_body[(r["org"], r["body"])].append(r["title"])
        if db_builder.RE_BROKEN_TITLE.match(r["title"]):
            notes.append(f"규정명 확인 필요: {r['org']} {r['title']}")
        if db_builder._subject_key(r["title"]) not in old_keys[r["org"]] and r["body"] not in old_bodies[r["org"]]:
            kind = "새 규정" if r["articles"] else "새 문서(조문 없음, 공지 글인지 확인)"
            notes.append(f"{kind}: {r['org']} {r['title']} ({r['date']}, 조항 {r['articles']}개)")
    notes += [f"본문이 같은 현행 규정: {org} {' / '.join(t)}" for (org, _), t in sorted(same_body.items()) if len(t) > 1]

    marked = Counter(r["org"] for r in latest_new if NOTICE_MARK in r["warning"])
    was = sum(NOTICE_MARK in r["warning"] for r in latest_old)
    notes.append(f"`이전 자료` 안내가 붙은 현행 규정: {was:,} → {marked.total():,}건" + (f" ({', '.join(f'{o} {n}' for o, n in marked.most_common(8))})" if marked else ""))
    notes.append(f"전체: 규정 {len(old):,} → {len(new):,}건, 현행 {len(latest_old):,} → {len(latest_new):,}건")
    return problems, notes


def compare_reread(base_db: Path, merged_db: Path, files: set[str]) -> tuple[list[str], list[str]]:
    """다시 읽은 문서 말고는 배포본과 한 글자도 달라지지 않았는지 확인합니다."""
    old, new = _load_regs(base_db), _load_regs(merged_db)
    keys = ("org", "title", "date", "latest", "articles", "file", "warning", "exact")
    before, after = (Counter(tuple(r[k] for k in keys) for r in regs if r["file"] not in files) for regs in (old, new))
    problems = [f"다시 읽지 않은 문서가 바뀜: {org} {title} ({file})" for org, title, file in sorted({(k[0], k[1], k[5]) for k in (before - after) + (after - before)})]
    was, now = ({r["file"]: r for r in regs if r["file"] in files} for regs in (old, new))
    problems += [f"다시 읽은 문서가 빠짐: {f}" for f in sorted(files - set(now))]
    notes = []
    for f in sorted(files & set(now)):
        a, b = was[f], now[f]
        problems += [f"다시 읽은 문서의 {label}이 바뀜: {f} {a[k]} → {b[k]}" for k, label in (("title", "규정명"), ("date", "시행일"), ("latest", "현행")) if a[k] != b[k]]
        notes.append(f"다시 읽음: {b['org']} {b['title']} ({b['date']}) 조항 {a['articles']} → {b['articles']}개, {a['size']:,} → {b['size']:,}자")
    return problems, notes


def run_tests(merged_db: Path) -> list[str]:
    """PR 검사와 다음 주간 갱신이 이 DB로 테스트하므로, 올리기 전에 같은 검사를 통과해야 합니다."""
    env = {**os.environ, "SPORTS_RULES_DB_PATH": str(merged_db.resolve())}
    checks = (
        ("전체 테스트", ["-m", "pytest", "-q", "-p", "no:cacheprovider"]),
        ("검색 평가", ["-m", "tests.eval_harness"]),
        ("코드 게이트", ["gates/project_gate.py"]),
    )
    failed: list[str] = []
    with concurrent.futures.ThreadPoolExecutor(len(checks)) as pool:
        procs = pool.map(lambda c: subprocess.run([sys.executable, *c[1]], cwd=BASE_DIR, env=env, capture_output=True, text=True), checks)
        for (name, _), proc in zip(checks, procs):
            print(f"  {name}: {'통과' if proc.returncode == 0 else '실패'}", flush=True)
            if proc.returncode != 0:
                detail = re.findall(r"^(?:FAILED|ERROR) .*$", proc.stdout, re.M)[:10] or [(proc.stderr or proc.stdout).strip()[-600:]]
                failed += [f"{name} 실패: {d}" for d in detail]
    return failed


# ---------------------------------------------------------------- 6. 배포


def publish(work: Path) -> None:
    """검사를 통과한 DB를 올립니다. 그사이 배포본이나 수집 기록이 바뀌었으면 올리지 않습니다."""
    run, merged = _read_json(work / "run.json", {}), work / "merged.db"
    if not run.get("passed") or not merged.exists() or _sha256(merged) != run.get("merged_sha"):
        raise Stop("검사를 통과한 결과가 없습니다. 먼저 --publish 없이 실행하세요.")
    if _remote_sha() != run["base_sha"] or hashlib.sha256(_remote_state().encode()).hexdigest() != run["base_state_sha"]:
        raise Stop("그사이 배포 DB나 수집 기록이 바뀌었습니다. --publish 없이 다시 실행해 새 기준으로 합치세요.")
    if _run(["git", "status", "--porcelain", "--", STATE_FILE, "README.md"]).strip():
        raise Stop(f"{STATE_FILE}이나 README.md에 저장하지 않은 수정이 있습니다. 먼저 커밋하거나 되돌리세요.")
    if subprocess.run(["git", "merge-base", "--is-ancestor", "origin/main", "HEAD"], cwd=BASE_DIR).returncode != 0:
        raise Stop("로컬 저장소가 main보다 뒤처져 있습니다. git pull 후 다시 실행하세요.")
    try:  # README 형식 문제는 DB를 올리기 전에 드러나야 한다
        readme = readme_sync.render(readme_sync.README_PATH.read_text(encoding="utf-8"), merged, date.today())
    except ValueError as exc:
        raise Stop(f"README 수치를 만들지 못했습니다. {exc}") from exc

    up = work / "upload"
    shutil.rmtree(up, ignore_errors=True)
    up.mkdir()
    print("업로드 파일 만드는 중…", flush=True)
    sha = sync_compressed_db(merged, gz_path=up / DB_GZ, sha256_path=up / DB_SHA)["sha256"]
    (up / DB_SHA).write_text(f"{sha}  db/{DB_GZ}\n", encoding="utf-8")
    shutil.copyfile(work / "base" / DB_GZ, up / PREV_GZ)
    if (prev := _sha256(up / PREV_GZ)) != run["base_sha"]:
        raise Stop("백업할 이전 DB의 체크섬이 맞지 않습니다.")
    (up / PREV_SHA).write_text(f"{prev}  {PREV_GZ}\n", encoding="utf-8")

    conn = _open_ro(merged)
    try:
        orgs, latest = conn.execute("SELECT COUNT(DISTINCT org_name), SUM(is_latest) FROM regulations").fetchone()
        total = conn.execute("SELECT COUNT(*) FROM regulations").fetchone()[0]
        chunks = conn.execute("SELECT COUNT(*) FROM articles").fetchone()[0]
    finally:
        conn.close()
    print("이전 DB를 백업하고 새 DB를 올리는 중…", flush=True)
    _run(["gh", "release", "upload", RELEASE, str(up / PREV_GZ), str(up / PREV_SHA), "--clobber"])
    _run(["gh", "release", "upload", RELEASE, str(up / DB_GZ), str(up / DB_SHA), "--clobber"])
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M")
    _run(["gh", "release", "edit", RELEASE, "--notes", f"로컬 수집 병합 기준: {now} UTC | 단체 {orgs}개 · 최신 규정 {latest}건 · 청크 {chunks}개"])
    _run(["gh", "release", "download", RELEASE, "-p", DB_GZ, "-D", str(up / "check"), "--clobber"])
    if _remote_sha() != sha or _sha256(up / "check" / DB_GZ) != sha:
        raise Stop("올린 파일의 체크섬이 다릅니다. db-latest를 확인하세요. 이전 DB는 sports_rules.previous.db.gz에 있습니다.")

    shutil.copyfile(work / "crawler_state.json", BASE_DIR / STATE_FILE)
    readme_sync.README_PATH.write_text(readme, encoding="utf-8")
    print(
        f"\n올렸습니다: 단체 {orgs}개, 규정 {total:,}건, 현행 {latest:,}건\n"
        f"남은 일\n"
        f"  1. {STATE_FILE}과 README.md를 커밋해 main에 병합하세요. 병합돼야 운영 서버가 새 DB로 바뀝니다.\n"
        f"  2. 운영 서버가 바뀌면 저장소 소개 문구의 숫자를 단체 {orgs}개, 규정 {total:,}건으로 맞추세요."
    )


# ---------------------------------------------------------------- 실행


def _crawl_is_fresh(run: dict[str, Any], key: dict[str, Any]) -> bool:
    if not run.get("crawled_at") or any(run.get(k) != v for k, v in key.items()):
        return False
    return datetime.now() - datetime.fromisoformat(run["crawled_at"]) < CRAWL_MAX_AGE


def build(work: Path, orgs: set[str] | None, allow: list[str], recrawl: bool) -> bool:
    work.mkdir(parents=True, exist_ok=True)
    print("1/5. 배포 DB와 수집 기록 확인")
    base = prepare_base(work)
    base_state = _read_json(work / "base" / "crawler_state.json")
    targets = orgs or pick_targets(work / "base" / "sports_rules.db", base_state)
    if not targets:
        print("다시 수집할 단체가 없습니다. 배포 DB에 `이전 자료` 안내도, 수집 실패 기록도 없습니다.")
        return True
    print(f"대상 단체 {len(targets)}곳: {', '.join(sorted(targets)[:8])}{' …' if len(targets) > 8 else ''}")

    run, key = _read_json(work / "run.json", {}), {**base, "targets": sorted(targets)}
    if not recrawl and _crawl_is_fresh(run, key):
        print(f"2/5. {run['crawled_at'][:16]}에 수집한 결과를 이어서 씁니다")
        res = _read_json(work / "crawl.json")
    else:
        print("2/5. 규정 수집", flush=True)
        (work / "run.json").unlink(missing_ok=True)
        res = crawl(targets, work)
        _write_json(work / "crawl.json", res)
        run = {**key, "crawled_at": datetime.now().isoformat(timespec="seconds")}
    run = {k: v for k, v in run.items() if k not in ("passed", "merged_sha")}
    _write_json(work / "run.json", run)
    print_crawl(res)
    if not any(r["status"] != "failed" for v in res.values() for r in v):
        raise Stop("한 건도 받지 못했습니다. 단체명이나 인터넷 연결을 확인하세요.")

    print("3/5. 문서 변환(저전력, 한 개씩)", flush=True)
    convert(work)
    print("4/5. 배포 DB와 합치기", flush=True)
    merged = merge(targets, res, work)
    print("5/5. 검사", flush=True)
    problems, notes = compare(work / "base" / "sports_rules.db", merged, targets, allow)
    return _finish(work, run, merged, problems, notes)


def build_reread(work: Path, paths: list[Path]) -> bool:
    """단체를 다시 수집하지 않고, 본문을 다시 읽은 문서만 배포 DB에서 바꿉니다."""
    work.mkdir(parents=True, exist_ok=True)
    print("1/3. 배포 DB와 수집 기록 확인")
    run: dict[str, Any] = prepare_base(work)
    _write_json(work / "run.json", run)
    print(f"2/3. 다시 읽은 문서 {len(paths)}건을 배포 DB와 합치기", flush=True)
    merged, files, orgs = merge_reread(paths, work)
    print("3/3. 검사", flush=True)
    base_db = work / "base" / "sports_rules.db"
    problems, notes = compare(base_db, merged, orgs)
    more_problems, more_notes = compare_reread(base_db, merged, files)
    return _finish(work, run, merged, problems + more_problems, more_notes + notes)


def _finish(work: Path, run: dict[str, Any], merged: Path, problems: list[str], notes: list[str]) -> bool:
    problems = problems + run_tests(merged)
    print("\n[참고]", *notes, sep="\n  ")
    if problems:
        print("\n[배포하면 안 되는 문제]", *problems, sep="\n  ")
        print("\n배포 DB는 바꾸지 않았습니다. 규정이 실제로 폐지됐다면 --allow 규정명으로 허용할 수 있습니다.")
        return False
    _write_json(work / "run.json", {**run, "passed": True, "merged_sha": _sha256(merged)})
    print("\n검사를 통과했습니다. 배포 DB는 아직 바꾸지 않았습니다. 참고 내용을 확인한 뒤 올리려면:\n  python scripts/local_merge.py --publish")
    return True


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="자동 갱신이 접속하지 못하는 단체를 이 컴퓨터에서 수집해 배포 DB에 합친다")
    ap.add_argument("--orgs", help="대상 단체를 직접 지정(쉼표로 구분). 기본은 자동 선택")
    ap.add_argument("--allow", action="append", default=[], help="사라져도 되는 현행 규정(단체명·규정명·파일명 일부, 반복 가능)")
    ap.add_argument("--recrawl", action="store_true", help="하루 안에 받은 결과가 있어도 처음부터 다시 수집")
    ap.add_argument("--reread", nargs="+", type=Path, metavar="원본", help="다시 수집하지 않고, 본문을 다시 읽은 원본 문서만 배포 DB에서 바꾼다")
    ap.add_argument("--publish", action="store_true", help="검사를 통과한 결과를 db-latest에 올린다")
    ap.add_argument("--work-dir", type=Path, default=WORK_DIR, help=argparse.SUPPRESS)
    ap.add_argument("--convert-worker", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    logging.disable(logging.WARNING)  # 실패는 단계별 요약으로 보여 준다
    if args.convert_worker:
        return convert_worker(args.work_dir)
    orgs = {o.strip() for o in args.orgs.split(",") if o.strip()} if args.orgs else None
    try:
        if args.publish:
            publish(args.work_dir)
            return 0
        if args.reread:
            return 0 if build_reread(args.work_dir, args.reread) else 1
        return 0 if build(args.work_dir, orgs, args.allow, args.recrawl) else 1
    except Stop as exc:
        print(f"\n중단: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
