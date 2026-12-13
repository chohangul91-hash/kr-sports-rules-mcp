"""프로젝트 고유 규칙 코드 게이트 (『올라마에서도 돌아야 진짜 MCP』 5장).

문서 체크리스트 대신 실행되는 스크립트로 아래 항목을 강제한다:
1. 검사 대상 파일 0건이면 즉시 실패 ("0건 통과를 의심한다")
2. `>>> 다음:` 체이닝 안내 문구가 노출 도구 목록만 가리키는지 검사
3. 외부 DB 원문(`content`)이 `wrap_external_data()` 없이 직접 출력되지 않는지 검사
4. 호출량 상한 상수 및 읽기 전용 MCP 주석(`readOnlyHint=True`, `destructiveHint=False`) 존재 확인
5. `[NOT_FOUND]`/`[INVALID_INPUT]` 응답의 `is_error=False` 누락 차단
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_RULES_PATH = BASE_DIR / "gates" / "rules.json"

# 안내 문구 안에서 `tool_name(...)` 호출 패턴 추출
HINT_CALL_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(")
HINT_LINE_RE = re.compile(r"(?:>>> 다음:|HINT_PREFIX)")


def run_gate(root_dir: Path = BASE_DIR, rules_path: Path = DEFAULT_RULES_PATH) -> tuple[int, list[str], int]:
    """게이트 검사를 실행하고 (검사 파일 수, 위반 목록, 예외 주석 수)를 반환합니다."""
    rules = json.loads(rules_path.read_text(encoding="utf-8"))
    exposed_tools = set(rules["exposed_tools"])

    src_dir = root_dir / "src"
    py_files = sorted(src_dir.rglob("*.py")) if src_dir.exists() else []
    if not py_files:
        return 0, [f"ZERO_FILES: 검사 대상 파일이 0개입니다 ({src_dir})"], 0

    violations: list[str] = []
    waiver_count = 0

    # 1) 필수 상수·보안 선언 존재 확인
    for rel_path, tokens in rules.get("required_constants", {}).items():
        target = root_dir / rel_path
        if not target.exists():
            violations.append(f"MISSING_FILE {rel_path}")
            continue
        content = target.read_text(encoding="utf-8")
        for tok in tokens:
            if tok not in content:
                violations.append(f"MISSING_REQUIRED {rel_path}: '{tok}' 누락")

    # 2) 금지 패턴 검사 (예외 주석 `# gate-ignore:` 허용하되 개수 집계)
    for rule in rules.get("forbidden_patterns", []):
        pat = re.compile(rule["pattern"])
        for rel_path in rule.get("files", []):
            target = root_dir / rel_path
            if not target.exists():
                continue
            for lineno, line in enumerate(target.read_text(encoding="utf-8").splitlines(), start=1):
                if "# gate-ignore:" in line:
                    waiver_count += 1
                    continue
                if pat.search(line):
                    violations.append(f"{rule['id']} {rel_path}:{lineno} -> {line.strip()}")

    # 3) 체이닝 안내 문구가 노출 도구만 가리키는지 검사
    # 대상: src/mcp_server.py, src/rules_service.py 내 HINT_PREFIX / '>>> 다음:' 포함 줄
    for pf in py_files:
        rel = pf.relative_to(root_dir)
        lines = pf.read_text(encoding="utf-8").splitlines()
        for lineno, line in enumerate(lines, start=1):
            if "# gate-ignore:" in line:
                waiver_count += 1
                continue
            if not HINT_LINE_RE.search(line):
                continue
            # 정의 줄(`HINT_PREFIX = ...`)이나 sanitize 줄(`replace(HINT_PREFIX, ...)`)은 제외
            stripped = line.strip()
            if stripped.startswith("HINT_PREFIX") or "replace(HINT_PREFIX" in stripped or stripped.startswith("#"):
                continue
            # 안내 문자열 내부의 함수 호출 후보 검사 (Python f-string/format 변수명 제외)
            # 다음 줄이 문자열 리터럴 연속인 경우에만 합쳐서 검사 (return 문 등 코드 줄 제외)
            window = line
            if lineno < len(lines):
                next_stripped = lines[lineno].strip()
                if next_stripped.startswith(('"', "'", 'f"', "f'")):
                    window = line + " " + lines[lineno]
            for m in HINT_CALL_RE.finditer(window):
                fn = m.group(1)
                if fn in {"append", "join", "replace", "strip", "format", "min", "max", "len", "str"}:
                    continue
                if fn not in exposed_tools:
                    violations.append(
                        f"UNEXPOSED_TOOL_IN_HINT {rel}:{lineno} -> 안내 문구에 비노출 도구 '{fn}()' 포함"
                    )

    return len(py_files), violations, waiver_count


def main() -> None:
    parser = argparse.ArgumentParser(description="sports-rules-mcp 코드 게이트 실행")
    parser.add_argument("--root", type=Path, default=BASE_DIR, help="검사 대상 프로젝트 루트")
    parser.add_argument("--rules", type=Path, default=DEFAULT_RULES_PATH, help="규칙 JSON 경로")
    args = parser.parse_args()

    file_count, violations, waivers = run_gate(root_dir=args.root, rules_path=args.rules)
    print(f"files={file_count} violations={len(violations)} waivers={waivers}")
    for v in violations:
        print(f"  - {v}")
    sys.exit(1 if violations or file_count == 0 else 0)


if __name__ == "__main__":
    main()
