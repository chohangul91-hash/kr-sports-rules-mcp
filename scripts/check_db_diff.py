"""구 DB와 신 DB를 전수 비교해 수정 패치의 회귀 부작용을 자동 차단하는 게이트 스크립트.

사용 예:
  # 1) 수정 전후 DB 회귀 비교 (예상 외 회귀 1건 이상이면 종료 코드 1)
  python scripts/check_db_diff.py --old /tmp/prev/sports_rules.db --new db/sports_rules.db

  # 2) 의도적으로 수정한 단체·규정·파일은 허용 목록으로 분리
  python scripts/check_db_diff.py --old /tmp/prev/sports_rules.db --new db/sports_rules.db \
      --allow 대한배드민턴협회 --allow 대한볼링협회

  # 3) 단일 DB 구조 점검 (비교 대상 구 DB가 없을 때)
  python scripts/check_db_diff.py --db db/sports_rules.db
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import unicodedata
from collections import defaultdict
from datetime import date
from pathlib import Path
from typing import Any

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:  # python scripts/check_db_diff.py로 직접 실행할 때
    sys.path.insert(0, str(BASE_DIR))

from src.parser import unreadable_reason  # noqa: E402

RE_DOC_PUNCT = re.compile(r"[\s._\-·․•ㆍ･∙‧\u119e,()]+")
RE_ART1 = re.compile(r"(?:^|\n)\s*제\s*1\s*조\b")
RE_ART2 = re.compile(r"(?:^|\n)\s*제\s*2\s*조\b")
RE_ORG_SUFFIX_PREFIX = re.compile(r"(?:연맹|협회|체육회|위원회)$")
RE_EXCLUDED_SUB_PREFIX = re.compile(r"^(?:세계|국제|아시아|시군|회원시군|구군)")


def _open_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _parse_yyyymmdd(val: str | None) -> date | None:
    if not val or not re.fullmatch(r"\d{8}", val) or val == "00000000":
        return None
    try:
        return date(int(val[:4]), int(val[4:6]), int(val[6:8]))
    except ValueError:
        return None


def _norm_key(text: str) -> str:
    s = unicodedata.normalize("NFC", text or "").strip()
    return RE_DOC_PUNCT.sub("", s).lower()


def _matches_allow(item: dict[str, Any], allow_patterns: list[str]) -> bool:
    if not allow_patterns:
        return False
    haystack = " ".join(
        str(item.get(k, "") or "")
        for k in ("org_name", "doc_type", "old_doc_type", "new_doc_type", "source_file", "old_source_file", "new_source_file")
    )
    return any(pat in haystack for pat in allow_patterns)


def _load_db_snapshot(db_path: Path) -> dict[str, Any]:
    conn = _open_ro(db_path)
    try:
        meta: dict[str, str] = {}
        try:
            for row in conn.execute("SELECT key, value FROM db_meta").fetchall():
                meta[str(row["key"])] = str(row["value"])
        except sqlite3.OperationalError:
            pass

        regs = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, org_name, doc_type, effective_date, category,
                       source_file, article_count, annex_count, is_latest
                FROM regulations
                """
            ).fetchall()
        ]

        # Regulation별 annex 요약 (총 길이 및 제1조+제2조 순차 포함 여부)
        annex_by_reg: dict[int, dict[str, Any]] = {}
        for row in conn.execute(
            """
            SELECT regulation_id, content
            FROM articles
            WHERE chunk_type = 'annex'
            """
        ):
            rid = int(row["regulation_id"])
            content = str(row["content"] or "")
            entry = annex_by_reg.setdefault(rid, {"total_chars": 0, "has_seq_articles": False, "chunk_count": 0})
            entry["total_chars"] += len(content)
            entry["chunk_count"] += 1
            if RE_ART1.search(content) and RE_ART2.search(content):
                entry["has_seq_articles"] = True

        # 최신본 빈 조항 스텁 (trim(content) == trim(article_num)) 집계
        empty_stubs: dict[tuple[str, str], int] = {}
        for row in conn.execute(
            """
            SELECT r.org_name, r.doc_type, COUNT(*) AS cnt
            FROM articles a
            JOIN regulations r ON a.regulation_id = r.id
            WHERE r.is_latest = 1
              AND a.chunk_type = 'article'
              AND length(trim(a.content)) <= 30
              AND lower(trim(a.content)) = lower(trim(a.article_num))
            GROUP BY r.org_name, r.doc_type
            """
        ):
            empty_stubs[(str(row["org_name"]), str(row["doc_type"]))] = int(row["cnt"])

        chunk_counts: dict[str, int] = {}
        for row in conn.execute("SELECT chunk_type, COUNT(*) AS cnt FROM articles GROUP BY chunk_type"):
            chunk_counts[str(row["chunk_type"])] = int(row["cnt"])
    finally:
        conn.close()

    by_source: dict[tuple[str, str], dict[str, Any]] = {}
    latest_by_doc: dict[tuple[str, str], dict[str, Any]] = {}
    latest_docs_by_org: dict[str, set[str]] = defaultdict(set)

    for reg in regs:
        rid = int(reg["id"])
        reg["annex_info"] = annex_by_reg.get(rid, {"total_chars": 0, "has_seq_articles": False, "chunk_count": 0})
        org = str(reg["org_name"])
        sf = str(reg["source_file"] or "")
        dt = str(reg["doc_type"] or "")
        if sf:
            by_source[(org, sf)] = reg
        if int(reg["is_latest"] or 0) == 1:
            latest_by_doc[(org, dt)] = reg
            latest_docs_by_org[org].add(dt)

    # 동일 단체 내 중복 의심 [최신] 쌍 (구두점 무시 동일 키 또는 구 단체명 접두 포함)
    dup_latest_pairs: set[tuple[str, str, str]] = set()
    for org, doc_set in latest_docs_by_org.items():
        docs = sorted(doc_set)
        by_norm: dict[str, list[str]] = defaultdict(list)
        for d in docs:
            by_norm[_norm_key(d)].append(d)
        for group in by_norm.values():
            if len(group) > 1:
                for i in range(len(group)):
                    for j in range(i + 1, len(group)):
                        dup_latest_pairs.add((org, group[i], group[j]))
        for i, d1 in enumerate(docs):
            for d2 in docs[i + 1 :]:
                short, long_ = (d1, d2) if len(d1) < len(d2) else (d2, d1)
                if len(short) >= 4 and long_.endswith(short):
                    prefix = long_[: -len(short)].strip(" _-·")
                    if prefix and RE_ORG_SUFFIX_PREFIX.search(prefix) and not RE_EXCLUDED_SUB_PREFIX.match(prefix):
                        dup_latest_pairs.add((org, short, long_))

    summary = {
        "db_version": meta.get("db_version", ""),
        "built_at": meta.get("built_at", ""),
        "orgs": len({str(r["org_name"]) for r in regs}),
        "regulations": len(regs),
        "latest_regulations": sum(1 for r in regs if int(r["is_latest"] or 0) == 1),
        "chunks": sum(chunk_counts.values()),
        "chunk_counts": chunk_counts,
        "empty_stub_total": sum(empty_stubs.values()),
        "dup_latest_pair_count": len(dup_latest_pairs),
    }
    return {
        "summary": summary,
        "by_source": by_source,
        "latest_by_doc": latest_by_doc,
        "empty_stubs": empty_stubs,
        "dup_latest_pairs": dup_latest_pairs,
    }


# 'kd_rule_1_e'·'g_2025'·'이사회+운영+규정'처럼 내려받은 파일명이 규정명으로 들어온 경우
_FILENAME_TITLE_RE = re.compile(r"^[a-z]{1,10}(?:_[a-z0-9]{1,6}){1,4}$|[가-힣]\+|\+[가-힣]|\.(?:hwpx?|pdf|docx?)$")
MAX_FILENAME_TITLES = 3  # 낱개는 경고로 두고, 수집 규칙이 깨졌을 때만 배포를 막는다


def find_unreadable_regs(db_path: Path) -> list[dict[str, Any]]:
    """글자가 깨졌거나(5자 이상) 숫자가 빠졌거나 조문 제목만 있고 본문이 없는 최신본을 찾습니다.

    2026-12-22 자동 갱신에서 세계도핑방지규약 등 8건이 깨진 채 배포됐지만 기존 점검에는 걸리지 않았다.
    """
    conn = _open_ro(db_path)
    try:
        rows = conn.execute(
            """
            SELECT r.org_name, r.doc_type, r.file_format, r.article_count, GROUP_CONCAT(a.content, char(10)) AS body
            FROM regulations r JOIN articles a ON a.regulation_id = r.id
            WHERE r.is_latest = 1
            GROUP BY r.id
            ORDER BY r.org_name, r.doc_type
            """
        ).fetchall()
    finally:
        conn.close()
    return [
        {"org_name": r["org_name"], "doc_type": r["doc_type"], "reason": reason}
        for r in rows
        if (reason := unreadable_reason(r["file_format"], r["article_count"], r["body"] or ""))
    ]


def audit_single_db(db_path: Path) -> dict[str, Any]:
    """단일 DB의 구조적 이상 지표(빈 스텁·중복 최신본·별표 내 순차 조항)를 요약합니다."""
    snap = _load_db_snapshot(db_path)
    annex_with_seq = [
        {
            "org_name": reg["org_name"],
            "doc_type": reg["doc_type"],
            "source_file": reg["source_file"],
            "annex_chars": reg["annex_info"]["total_chars"],
            "article_count": reg["article_count"],
        }
        for reg in snap["latest_by_doc"].values()
        if reg["annex_info"]["has_seq_articles"]
    ]
    return {
        "mode": "single_audit",
        "summary": snap["summary"],
        "empty_stubs": [
            {"org_name": k[0], "doc_type": k[1], "count": v}
            for k, v in sorted(snap["empty_stubs"].items(), key=lambda kv: (-kv[1], kv[0]))
        ],
        "dup_latest_pairs": [
            {"org_name": org, "doc_a": a, "doc_b": b}
            for org, a, b in sorted(snap["dup_latest_pairs"])
        ],
        "filename_titles": [
            {"org_name": org, "doc_type": dt} for org, dt in sorted(snap["latest_by_doc"]) if _FILENAME_TITLE_RE.search(dt)
        ],
        "unreadable_regs": find_unreadable_regs(db_path),
        "annex_with_seq_articles_count": len(annex_with_seq),
        "annex_with_seq_articles_sample": sorted(annex_with_seq, key=lambda x: -x["annex_chars"])[:20],
    }


def diff_databases(
    old_path: Path,
    new_path: Path,
    *,
    allow_patterns: list[str] | None = None,
    rollback_days: int = 30,
    article_drop_ratio: float = 0.15,
    article_drop_min: int = 3,
    article_spike_ratio: float = 0.25,
    article_spike_min: int = 5,
    annex_growth_chars: int = 500,
    crawl_placeholder_dates: set[str] | None = None,
) -> dict[str, Any]:
    """구 DB와 신 DB를 비교해 6가지 회귀 불변량 위반을 탐지합니다."""
    allow = list(allow_patterns or [])
    old_snap = _load_db_snapshot(old_path)
    new_snap = _load_db_snapshot(new_path)

    placeholders = set(crawl_placeholder_dates or {"00000000", "20261213"})
    old_built = re.sub(r"[^0-9]", "", old_snap["summary"].get("built_at", ""))
    if len(old_built) == 8:
        placeholders.add(old_built)

    regressions: dict[str, list[dict[str, Any]]] = {
        "effective_date_rollback": [],
        "latest_edition_rollback": [],
        "article_count_drop_or_spike": [],
        "annex_swallowed_articles": [],
        "doc_type_drift_or_dual_latest": [],
        "empty_stub_increase": [],
    }
    allowed_hits: dict[str, list[dict[str, Any]]] = {k: [] for k in regressions}
    info_notes: list[dict[str, Any]] = []

    def _record(bucket: str, item: dict[str, Any]) -> None:
        if _matches_allow(item, allow):
            allowed_hits[bucket].append(item)
        else:
            regressions[bucket].append(item)

    # 0) 전체 규모 급감 검사
    old_s, new_s = old_snap["summary"], new_snap["summary"]
    if new_s["orgs"] < old_s["orgs"]:
        _record(
            "doc_type_drift_or_dual_latest",
            {
                "kind": "org_count_drop",
                "old_orgs": old_s["orgs"],
                "new_orgs": new_s["orgs"],
            },
        )
    if old_s["latest_regulations"] > 0 and new_s["latest_regulations"] < int(old_s["latest_regulations"] * 0.98):
        _record(
            "doc_type_drift_or_dual_latest",
            {
                "kind": "latest_regulation_count_drop",
                "old_latest": old_s["latest_regulations"],
                "new_latest": new_s["latest_regulations"],
            },
        )

    # 1~4) 동일 (org_name, source_file) 기준 비교
    for key, old_reg in old_snap["by_source"].items():
        new_reg = new_snap["by_source"].get(key)
        if new_reg is None:
            continue
        org, sf = key

        # (1) 시행일 후퇴 검사
        old_eff = str(old_reg["effective_date"] or "")
        new_eff = str(new_reg["effective_date"] or "")
        d_old = _parse_yyyymmdd(old_eff)
        d_new = _parse_yyyymmdd(new_eff)
        if d_old and d_new and d_new < d_old:
            gap_days = (d_old - d_new).days
            if old_eff in placeholders:
                info_notes.append(
                    {
                        "kind": "crawl_placeholder_date_resolved",
                        "org_name": org,
                        "doc_type": new_reg["doc_type"],
                        "source_file": sf,
                        "old_effective_date": old_eff,
                        "new_effective_date": new_eff,
                    }
                )
            elif gap_days >= rollback_days:
                _record(
                    "effective_date_rollback",
                    {
                        "org_name": org,
                        "doc_type": new_reg["doc_type"],
                        "source_file": sf,
                        "old_effective_date": old_eff,
                        "new_effective_date": new_eff,
                        "rollback_days": gap_days,
                        "is_latest_new": int(new_reg["is_latest"] or 0),
                    },
                )

        # (2) 조항 수 급감/급증 검사
        old_cnt = int(old_reg["article_count"] or 0)
        new_cnt = int(new_reg["article_count"] or 0)
        delta = new_cnt - old_cnt
        drop_thresh = max(article_drop_min, int(old_cnt * article_drop_ratio))
        spike_thresh = max(article_spike_min, int(old_cnt * article_spike_ratio))
        if (old_cnt > 0 and new_cnt == 0) or (delta <= -drop_thresh) or (delta >= spike_thresh):
            _record(
                "article_count_drop_or_spike",
                {
                    "org_name": org,
                    "doc_type": new_reg["doc_type"],
                    "source_file": sf,
                    "old_article_count": old_cnt,
                    "new_article_count": new_cnt,
                    "delta": delta,
                },
            )

        # (3) 별표 비대화 + 조항 과잉 흡수 검사
        old_ax = old_reg["annex_info"]
        new_ax = new_reg["annex_info"]
        ax_growth = int(new_ax["total_chars"]) - int(old_ax["total_chars"])
        newly_seq = bool(new_ax["has_seq_articles"]) and not bool(old_ax["has_seq_articles"])
        if ax_growth >= annex_growth_chars and (newly_seq or (new_ax["has_seq_articles"] and new_cnt < old_cnt)):
            _record(
                "annex_swallowed_articles",
                {
                    "org_name": org,
                    "doc_type": new_reg["doc_type"],
                    "source_file": sf,
                    "old_annex_chars": old_ax["total_chars"],
                    "new_annex_chars": new_ax["total_chars"],
                    "annex_growth_chars": ax_growth,
                    "old_article_count": old_cnt,
                    "new_article_count": new_cnt,
                },
            )

        # (4-a) 동일 원본 파일의 규정명(doc_type) 치환 감지
        old_dt = str(old_reg["doc_type"] or "")
        new_dt = str(new_reg["doc_type"] or "")
        if old_dt != new_dt:
            _record(
                "doc_type_drift_or_dual_latest",
                {
                    "kind": "doc_type_changed",
                    "org_name": org,
                    "source_file": sf,
                    "old_doc_type": old_dt,
                    "new_doc_type": new_dt,
                },
            )

    # (4-b) 신규 이중 [최신] 쌍 감지
    new_dup_pairs = sorted(new_snap["dup_latest_pairs"] - old_snap["dup_latest_pairs"])
    for org, doc_a, doc_b in new_dup_pairs:
        _record(
            "doc_type_drift_or_dual_latest",
            {
                "kind": "new_duplicate_latest_pair",
                "org_name": org,
                "doc_type": f"{doc_a} <> {doc_b}",
                "doc_a": doc_a,
                "doc_b": doc_b,
            },
        )

    # (5) 최신본 역전 검사 (동일 (org, doc_type)의 is_latest=1이 과거 판본 파일로 교체됨)
    for key, old_lat in old_snap["latest_by_doc"].items():
        new_lat = new_snap["latest_by_doc"].get(key)
        if new_lat is None:
            continue
        if old_lat["source_file"] != new_lat["source_file"]:
            d_old = _parse_yyyymmdd(str(old_lat["effective_date"] or ""))
            d_new = _parse_yyyymmdd(str(new_lat["effective_date"] or ""))
            if d_old and d_new and d_new < d_old and str(old_lat["effective_date"]) not in placeholders:
                _record(
                    "latest_edition_rollback",
                    {
                        "org_name": key[0],
                        "doc_type": key[1],
                        "old_source_file": old_lat["source_file"],
                        "new_source_file": new_lat["source_file"],
                        "old_effective_date": old_lat["effective_date"],
                        "new_effective_date": new_lat["effective_date"],
                    },
                )

    # (6) 빈 조항 스텁 신규 증가 검사
    for key, new_stub_cnt in sorted(new_snap["empty_stubs"].items()):
        old_stub_cnt = old_snap["empty_stubs"].get(key, 0)
        if new_stub_cnt > old_stub_cnt:
            _record(
                "empty_stub_increase",
                {
                    "org_name": key[0],
                    "doc_type": key[1],
                    "old_empty_stubs": old_stub_cnt,
                    "new_empty_stubs": new_stub_cnt,
                    "delta": new_stub_cnt - old_stub_cnt,
                },
            )

    # 새 DB에서 사라진 최신 규정. 공식 사이트에서 내려갔거나 중복 정리된 경우도 있어 차단하지 않고 목록으로 알립니다.
    new_files = {sf for _, sf in new_snap["by_source"]}
    missing_latest = [
        {"org_name": org, "doc_type": doc, "source_file": reg["source_file"], "effective_date": reg["effective_date"]}
        for (org, doc), reg in sorted(old_snap["latest_by_doc"].items())
        if (org, doc) not in new_snap["latest_by_doc"] and reg["source_file"] not in new_files
    ]

    unexpected_total = sum(len(v) for v in regressions.values())
    allowed_total = sum(len(v) for v in allowed_hits.values())
    return {
        "mode": "diff",
        "old_summary": old_s,
        "new_summary": new_s,
        "unexpected_total": unexpected_total,
        "allowed_total": allowed_total,
        "regressions": regressions,
        "allowed": allowed_hits,
        "info_count": len(info_notes),
        "info": info_notes[:30],
        "missing_latest": missing_latest,
    }


def _print_report(result: dict[str, Any], max_items: int) -> None:
    if result["mode"] == "single_audit":
        s = result["summary"]
        print(
            f"[SINGLE AUDIT] db_version={s['db_version']} built_at={s['built_at']} "
            f"orgs={s['orgs']} regs={s['regulations']} latest={s['latest_regulations']} chunks={s['chunks']}"
        )
        print(
            f"  empty_stubs={s['empty_stub_total']} dup_latest_pairs={s['dup_latest_pair_count']} "
            f"annex_with_seq_articles={result['annex_with_seq_articles_count']} filename_titles={len(result['filename_titles'])} "
            f"unreadable={len(result['unreadable_regs'])}"
        )
        for item in result["unreadable_regs"][:max_items]:
            print(f"  - [UNREADABLE] {item['org_name']} / {item['doc_type']}: {item['reason']}")
        for item in result["filename_titles"][:max_items]:
            print(f"  - [FILENAME_TITLE] {item['org_name']} / {item['doc_type']}")
        for item in result["empty_stubs"][:max_items]:
            print(f"  - [EMPTY_STUB] {item['org_name']} / {item['doc_type']}: {item['count']}건")
        for item in result["dup_latest_pairs"][:max_items]:
            print(f"  - [DUP_LATEST] {item['org_name']}: {item['doc_a']} <> {item['doc_b']}")
        return

    old_s, new_s = result["old_summary"], result["new_summary"]
    print(
        f"[DB DIFF] old={old_s['db_version']}({old_s['latest_regulations']} latest, {old_s['chunks']} chunks) -> "
        f"new={new_s['db_version']}({new_s['latest_regulations']} latest, {new_s['chunks']} chunks)"
    )
    print(
        f"  unexpected_regressions={result['unexpected_total']} "
        f"allowed_changes={result['allowed_total']} info={result['info_count']}"
    )
    for bucket, items in result["regressions"].items():
        if not items:
            continue
        print(f"\n[REGRESSION: {bucket}] ({len(items)}건)")
        for item in items[:max_items]:
            print("  -", json.dumps(item, ensure_ascii=False))
        if len(items) > max_items:
            print(f"  ... 외 {len(items) - max_items}건 생략")

    missing = result.get("missing_latest", [])
    if missing:
        print(f"\n[MISSING LATEST] 새 DB에서 사라진 최신 규정 ({len(missing)}건, 차단하지 않음)")
        for item in missing[:max_items]:
            print("  -", json.dumps(item, ensure_ascii=False))
        if len(missing) > max_items:
            print(f"  ... 외 {len(missing) - max_items}건 생략")

    if result["allowed_total"] > 0:
        print(f"\n[ALLOWED CHANGES] ({result['allowed_total']}건)")
        for bucket, items in result["allowed"].items():
            for item in items[:max_items]:
                print(f"  - ({bucket})", json.dumps(item, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="sports_rules.db 전후 회귀 Diff 게이트")
    ap.add_argument("--old", type=Path, help="비교 기준 구 DB 경로")
    ap.add_argument("--new", type=Path, help="신규 생성 DB 경로")
    ap.add_argument("--db", type=Path, help="단일 DB 구조 점검 경로 (--old/--new 없이 사용)")
    ap.add_argument(
        "--allow",
        action="append",
        default=[],
        help="의도된 변경 대상 부분 문자열(단체명/규정명/파일명, 반복 지정 가능)",
    )
    ap.add_argument("--rollback-days", type=int, default=30, help="시행일 후퇴 경고 기준 일수 (기본 30일)")
    ap.add_argument("--max-items", type=int, default=30, help="항목별 콘솔 출력 상한")
    ap.add_argument("--json-out", type=Path, help="JSON 결과 저장 경로")
    ap.add_argument("--warn-only", action="store_true", help="회귀가 있어도 종료 코드 0 반환")
    ap.add_argument(
        "--fail-on-issues",
        action="store_true",
        help="단일 DB 점검(--db)에서 빈 조항 스텁, 중복 [최신] 쌍, 글자·숫자가 깨지거나 본문이 없는 최신본, 파일명이 그대로 규정명이 된 문서(3건 초과)가 있으면 종료 코드 1 반환",
    )
    args = ap.parse_args(argv)

    if args.db and not args.old and not args.new:
        result = audit_single_db(args.db)
        _print_report(result, args.max_items)
        if args.json_out:
            args.json_out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        if args.fail_on_issues:
            s = result["summary"]
            too_many_filename_titles = len(result["filename_titles"]) > MAX_FILENAME_TITLES
            if s["empty_stub_total"] > 0 or s["dup_latest_pair_count"] > 0 or too_many_filename_titles or result["unreadable_regs"]:
                return 1
        return 0

    if not args.old or not args.new:
        ap.error("--old와 --new를 함께 지정하거나, 단일 점검 시 --db를 지정하세요.")

    result = diff_databases(
        args.old,
        args.new,
        allow_patterns=args.allow,
        rollback_days=args.rollback_days,
    )
    _print_report(result, args.max_items)
    if args.json_out:
        args.json_out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    if result["unexpected_total"] > 0 and not args.warn_only:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
