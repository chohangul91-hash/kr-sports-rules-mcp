"""README의 단체·규정·청크 수치와 단체별 표를 규정 DB 기준으로 다시 만든다.

사용 예:
  python scripts/readme_sync.py db/sports_rules.db            # 달라지는 내용만 출력
  python scripts/readme_sync.py db/sports_rules.db --write    # README.md에 저장

테스트 개수(`pytest **N / N**`)는 DB와 무관하므로 바꾸지 않는다.
"""

from __future__ import annotations

import argparse
import difflib
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path

README_PATH = Path(__file__).resolve().parent.parent / "README.md"
CENTRAL, PARA, INTL, SIDO, SIDO_PARA, SIDO_MEMBER = GROUPS = (
    "국내 중앙·공공", "장애인체육", "국제연맹·기구", "시·도체육회", "시·도장애인체육회", "시·도 종목단체",
)
KINDS = ("admin", "game_rule", "international_rule")


def _org_groups(text: str) -> dict[str, str]:
    """README 표는 분류 순서대로 적혀 있으므로, 분류별 단체 수로 잘라 단체의 분류를 읽습니다."""
    head = re.search(r"^\| 단체 \| (.+?) \|$", text, re.M)
    orgs = re.findall(r"^\| \d+ \| (.+?) \| \*\*[\d,]+\*\* \|", text, re.M)
    if not head or not orgs:
        raise ValueError("README에서 단체 수 줄이나 단체별 표를 찾지 못했습니다.")
    groups: dict[str, str] = {}
    start = 0
    for name in GROUPS:
        m = re.search(rf"(?:^|\+ ){re.escape(name)} \*\*(\d+)(?:개|곳)\*\*", head.group(1))
        if not m:
            raise ValueError(f"README 단체 수 줄에 '{name}' 분류가 없습니다.")
        end = start + int(m.group(1))
        groups.update(dict.fromkeys(orgs[start:end], name))
        start = end
    if start != len(orgs):
        raise ValueError(f"README 분류별 단체 수 합계({start})와 표의 단체 수({len(orgs)})가 다릅니다.")
    return groups


def render(text: str, db_path: Path, day: date) -> str:
    """DB 수치를 반영한 README 본문을 돌려줍니다. 형식이 예상과 다르면 ValueError를 냅니다."""
    groups = _org_groups(text)
    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    try:
        counts: dict[str, Counter[str]] = defaultdict(Counter)
        for org, kind, n in conn.execute(
            "SELECT org_name, category, COUNT(*) FROM regulations WHERE is_latest = 1 GROUP BY 1, 2"
        ):
            counts[org][kind] = n
        total, latest = conn.execute("SELECT COUNT(*), SUM(is_latest) FROM regulations").fetchone()
        chunk = dict(conn.execute("SELECT chunk_type, COUNT(*) FROM articles GROUP BY 1").fetchall())
        tables = conn.execute("SELECT COUNT(*) FROM articles WHERE has_table = 1").fetchone()[0]
        formats = Counter(
            {str(k).lstrip(".").upper(): n for k, n in conn.execute("SELECT file_format, COUNT(*) FROM regulations GROUP BY 1")}
        )
        split = conn.execute("SELECT COUNT(*) FROM regulations WHERE is_latest = 1 AND article_count > 0").fetchone()[0]
    finally:
        conn.close()

    if unknown := sorted(set(counts) - set(groups)):
        raise ValueError(f"README 표에 없는 단체입니다. 분류를 정해 표에 먼저 넣어 주세요: {', '.join(unknown)}")
    kinds = Counter()
    for c in counts.values():
        kinds.update(c)
    if extra := set(kinds) - set(KINDS):
        raise ValueError(f"알 수 없는 규정 분류입니다: {extra}")

    size = Counter(groups[o] for o in counts)
    regional = size[SIDO] + size[SIDO_PARA] + size[SIDO_MEMBER]
    chunks = sum(chunk.values())
    kday = f"{day.year}년 {day.month}월 {day.day}일"

    def cell(n: int) -> str:
        return f"{n:,}" if n else "-"

    order = [o for g in GROUPS for o in sorted((o for o in counts if groups[o] == g), key=lambda o: (-counts[o].total(), o))]
    rows = [
        f"| {i} | {o} | **{counts[o].total():,}** | " + " | ".join(cell(counts[o][k]) for k in KINDS) + " |"
        for i, o in enumerate(order, 1)
    ]
    rows.append(f"|  | **합계** | **{latest:,}** | " + " | ".join(f"**{kinds[k]:,}**" for k in KINDS) + " |")

    subs = (
        (r"^- 🏅 .*$",
         f"- 🏅 **{CENTRAL} {size[CENTRAL]}개 + {PARA} {size[PARA]}개 + 지역 체육·종목단체 {regional}개 + {INTL} {size[INTL]}곳**: "
         f"총 **{len(counts)}개 단체**, 규정 **{total:,}건**(최신본 {latest:,}건)"),
        (r"나눈 \*\*[\d,]+개 청크\*\*", f"나눈 **{chunks:,}개 청크**"),
        (r"^\d+년 \d+월 \d+일 기준입니다\.", f"{kday} 기준입니다."),
        (r"^\| 단체 \| 국내 .*$",
         f"| 단체 | {CENTRAL} **{size[CENTRAL]}개** + {PARA} **{size[PARA]}개** + {SIDO} **{size[SIDO]}개** + "
         f"{SIDO_PARA} **{size[SIDO_PARA]}개** + {SIDO_MEMBER} **{size[SIDO_MEMBER]}개** + {INTL} **{size[INTL]}곳** (총 **{len(counts)}개**) |"),
        (r"^\| 규정 \| .*$", f"| 규정 | **{total:,}건** (최신본 {latest:,}건) |"),
        (r"^\| 최신본 분류 \| .*$",
         f"| 최신본 분류 | 행정 규정 {kinds['admin']:,}건 · 경기규칙 {kinds['game_rule']:,}건 · 국제 규칙 {kinds['international_rule']:,}건 |"),
        (r"^\| 청크 \| .*$",
         f"| 청크 | **{chunks:,}개** (조항 {chunk.get('article', 0):,}개 · 별표 {chunk.get('annex', 0):,}개 · 표 포함 {tables:,}개) |"),
        (r"^\| 원본 형식 \| .*$", "| 원본 형식 | " + " · ".join(f"{k} {n:,}건" for k, n in formats.most_common()) + " |"),
        (r"^\| 조항 단위로 나뉜 최신본 \| .*$",
         f"| 조항 단위로 나뉜 최신본 | **{split:,} / {latest:,}건 · {split / latest * 100:.1f}%** |"),
        (r"<b>\d+개 단체의 규정 수 펼쳐 보기</b>", f"<b>{len(counts)}개 단체의 규정 수 펼쳐 보기</b>"),
        (r"순으로 적었습니다\. \(\d+년 \d+월 \d+일\)", f"순으로 적었습니다. ({kday})"),
        (r"^\| 1 \| (?:.*\n)+?\|  \| \*\*합계\*\*.*$", "\n".join(rows)),
    )
    for pattern, repl in subs:
        text, n = re.subn(pattern, lambda _m, r=repl: r, text, flags=re.M)
        if n != 1:
            raise ValueError(f"README에서 바꿀 자리를 정확히 한 곳 찾지 못했습니다({n}곳): {pattern}")
    return text


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="README 수치를 규정 DB에 맞춘다")
    ap.add_argument("db", type=Path, help="기준 SQLite DB 경로")
    ap.add_argument("--readme", type=Path, default=README_PATH)
    ap.add_argument("--date", type=date.fromisoformat, default=date.today(), help="기준일 YYYY-MM-DD (기본 오늘)")
    ap.add_argument("--write", action="store_true", help="README에 저장")
    args = ap.parse_args(argv)

    old = args.readme.read_text(encoding="utf-8")
    try:
        new = render(old, args.db, args.date)
    except ValueError as exc:
        print(f"중단: {exc}", file=sys.stderr)
        return 1
    print("\n".join(difflib.unified_diff(old.splitlines(), new.splitlines(), "README", "README(새 수치)", lineterm="", n=0)) or "바뀌는 수치가 없습니다.")
    if args.write and new != old:
        args.readme.write_text(new, encoding="utf-8")
        print("저장했습니다.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
