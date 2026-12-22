"""수집 -> 파싱 -> DB 재구축 -> 회귀 Diff 점검 -> 압축·체크섬 동기화 일괄 실행 스크립트."""

from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

from scripts.check_db_diff import audit_single_db, diff_databases
from src.crawler import (
    REGIONAL_MEMBER_SOURCES_PATH,
    REGIONAL_SOURCES_PATH,
    SOURCES_PATH,
    STATE_PATH,
    collect_failed_fallback_targets,
    run_crawler,
)
from src.db_builder import DB_PATH, build_database
from src.intl_crawler import crawl_international_rules
from src.kpc_crawler import crawl_kpc_rules
from src.mcp_server import _decompress_and_validate_sqlite
from src.parser import parse_all_raw_docs


def _load_org_names(path: Path) -> set[str]:
    if not path.exists():
        return set()
    cfg = json.loads(path.read_text(encoding="utf-8"))
    return {str(s.get("org_name") or "").strip() for s in cfg.get("sources", []) if s.get("org_name")}


def sync_compressed_db(
    db_path: Path = DB_PATH,
    *,
    gz_path: Path | None = None,
    sha256_path: Path | None = None,
    compresslevel: int = 6,
) -> dict[str, Any]:
    """SQLite DB를 gzip 압축하고 SHA-256 체크섬 및 해제 무결성을 검증합니다."""
    target_gz = gz_path or db_path.with_name(f"{db_path.name}.gz")
    target_sha = sha256_path or target_gz.with_name(f"{target_gz.name}.sha256")

    tmp_gz = target_gz.with_name(f"{target_gz.name}.tmp")
    try:
        with open(db_path, "rb") as src, gzip.open(tmp_gz, "wb", compresslevel=compresslevel) as dst:
            shutil.copyfileobj(src, dst)
        sha = hashlib.sha256(tmp_gz.read_bytes()).hexdigest()
        with tempfile.TemporaryDirectory() as td:
            _decompress_and_validate_sqlite(tmp_gz, Path(td) / "verify.db", expected_sha256=sha)
        os.replace(tmp_gz, target_gz)
    finally:
        if tmp_gz.exists():
            tmp_gz.unlink(missing_ok=True)

    try:
        display_name = str(target_gz.resolve().relative_to(Path.cwd().resolve()))
    except ValueError:
        display_name = target_gz.name
    target_sha.write_text(f"{sha}  {display_name}\n", encoding="utf-8")
    return {
        "gz_path": str(target_gz),
        "sha256_path": str(target_sha),
        "size_bytes": target_gz.stat().st_size,
        "sha256": sha,
    }


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="체육 규정 수집·파싱·DB 재구축·회귀 점검 일괄 파이프라인")
    ap.add_argument(
        "--strict-diff",
        action="store_true",
        help="직전 DB 대비 예상 외 회귀가 1건 이상이면 종료 코드 1로 중단",
    )
    ap.add_argument(
        "--skip-gz",
        action="store_true",
        help="db/sports_rules.db.gz 및 .sha256 동기화를 생략 (CI 별도 검증 단계 사용 시)",
    )
    ap.add_argument(
        "--allow",
        action="append",
        default=[],
        help="회귀 Diff 허용 패턴(단체명/규정명/파일명, 반복 지정 가능)",
    )
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logger = logging.getLogger("run_all")

    logger.info("1/4. 국내 중앙·시·도체육회·시·도종목단체·장애인체육·국제연맹 규정 파일 수집 시작")
    crawl_results = run_crawler(include_regional=True, include_regional_members=True)
    for r in crawl_results:
        logger.info("  [%s] %s | %s (%d bytes)", r.status, r.org_name, r.filename, r.size_bytes)

    central_orgs = _load_org_names(SOURCES_PATH)
    regional_council_orgs = _load_org_names(REGIONAL_SOURCES_PATH)
    regional_member_orgs = _load_org_names(REGIONAL_MEMBER_SOURCES_PATH)
    for label, org_set in (
        ("중앙 종목단체", central_orgs),
        ("시·도체육회·장애인체육회", regional_council_orgs),
        ("시·도종목단체", regional_member_orgs),
    ):
        grp = [r for r in crawl_results if r.org_name in org_set]
        ok_cnt = sum(1 for r in grp if r.status in ("downloaded", "updated", "skipped"))
        fail_cnt = sum(1 for r in grp if r.status == "failed")
        logger.info("  [%s] 총 %d건 (정상 %d · 실패 %d)", label, len(grp), ok_cnt, fail_cnt)

    kpc_results = crawl_kpc_rules()
    kpc_ok = sum(1 for r in kpc_results if r.get("status") in ("downloaded", "updated", "skipped"))
    logger.info("  [KPC] %d/%d건 수집 완료", kpc_ok, len(kpc_results))

    intl_results = crawl_international_rules()
    for r in intl_results:
        logger.info(
            "  [IF:%s] %s (%d bytes)",
            r.get("status", "unknown"),
            r.get("file", ""),
            int(r.get("size", 0)),
        )

    logger.info("2/4. 규정 문서 파싱 시작")
    parsed_results = parse_all_raw_docs()
    failed_files: list[str] = []
    for p in parsed_results:
        if "error" in p:
            failed_files.append(p.get("source_file", "unknown"))
            logger.warning("  [파싱실패] %s -> %s", p.get("source_file", "unknown"), p["error"])
            continue
        logger.info(
            "  %s -> 조항 %d, 별표 %d, 표 청크 %d (kordoc=%s)",
            p["source_file"],
            p["article_count"],
            p["annex_count"],
            p["table_chunk_count"],
            p["kordoc_converted"],
        )
    if failed_files:
        logger.warning("파싱 실패 건수: %d/%d건 (나머지 정상 문서로 DB 구축 진행)", len(failed_files), len(parsed_results))

    dl_failed_files, dl_failed_orgs = collect_failed_fallback_targets(
        crawl_results,
        state_path=STATE_PATH,
        intl_results=intl_results,
        kpc_results=kpc_results,
    )
    combined_failed_files = list(dict.fromkeys([*dl_failed_files, *failed_files]))
    if dl_failed_files or dl_failed_orgs:
        logger.warning(
            "수집 실패 폴백 대상: 파일 %d건, 목록 실패 단체 %d곳",
            len(dl_failed_files),
            len(dl_failed_orgs),
        )

    logger.info("3/4. SQLite(FTS5) DB 재구축 시작")
    fb_env = os.environ.get("FALLBACK_DB_PATH", "").strip()
    temp_prev_dir: tempfile.TemporaryDirectory[str] | None = None
    prev_db_for_diff: Path | None = None
    if fb_env and Path(fb_env).exists():
        fallback_db: Path | None = Path(fb_env)
        prev_db_for_diff = fallback_db
    elif DB_PATH.exists():
        temp_prev_dir = tempfile.TemporaryDirectory(prefix="sports_rules_prev_")
        prev_snapshot = Path(temp_prev_dir.name) / "prev_sports_rules.db"
        shutil.copy2(DB_PATH, prev_snapshot)
        fallback_db = prev_snapshot
        prev_db_for_diff = prev_snapshot
    else:
        fallback_db = None

    try:
        summary = build_database(
            fallback_db_path=fallback_db,
            failed_source_files=combined_failed_files,
            failed_orgs=dl_failed_orgs,
            source_files=[str(p.get("source_file") or "") for p in parsed_results],
        )

        logger.info("4/4. DB 구조·회귀 Diff 점검 및 압축본 동기화")
        single_audit = audit_single_db(DB_PATH)
        s_meta = single_audit["summary"]
        logger.info(
            "  [단일 점검] empty_stubs=%d, dup_latest_pairs=%d, annex_with_seq=%d",
            s_meta["empty_stub_total"],
            s_meta["dup_latest_pair_count"],
            single_audit["annex_with_seq_articles_count"],
        )
        summary["single_audit"] = {
            "empty_stub_total": s_meta["empty_stub_total"],
            "dup_latest_pair_count": s_meta["dup_latest_pair_count"],
            "annex_with_seq_articles_count": single_audit["annex_with_seq_articles_count"],
        }

        if prev_db_for_diff is not None and prev_db_for_diff.exists():
            diff_res = diff_databases(prev_db_for_diff, DB_PATH, allow_patterns=args.allow)
            bucket_counts = {k: len(v) for k, v in diff_res["regressions"].items() if v}
            logger.info(
                "  [전후 Diff] unexpected=%d, allowed=%d, info=%d %s",
                diff_res["unexpected_total"],
                diff_res["allowed_total"],
                diff_res["info_count"],
                bucket_counts or "",
            )
            summary["diff_audit"] = {
                "unexpected_total": diff_res["unexpected_total"],
                "allowed_total": diff_res["allowed_total"],
                "bucket_counts": bucket_counts,
            }
            if args.strict_diff and diff_res["unexpected_total"] > 0:
                logger.error("예상 외 DB 회귀 %d건이 탐지되어 중단합니다: %s", diff_res["unexpected_total"], bucket_counts)
                raise SystemExit(1)

        if not args.skip_gz:
            gz_info = sync_compressed_db(DB_PATH)
            logger.info(
                "  [압축 동기화] %s (%d bytes, sha256=%s)",
                gz_info["gz_path"],
                gz_info["size_bytes"],
                gz_info["sha256"][:12],
            )
            summary["compressed_db"] = gz_info
    finally:
        if temp_prev_dir is not None:
            temp_prev_dir.cleanup()

    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
