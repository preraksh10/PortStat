"""Turn unittest failures into GitHub Actions error annotations.

Annotations show on the workflow run and on pull request diffs, so a failing
test is visible without opening the full log.

Usage: python .github/scripts/annotate_test_failures.py test-output.txt
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

HEADER = re.compile(r"^(FAIL|ERROR): (\S+) \(([\w.]+)\)", re.MULTILINE)
SEPARATOR = re.compile(r"^-{20,}$|^={20,}$", re.MULTILINE)
LOCATION = re.compile(r'File "(?:.*?[\\/])?(tests[\\/][^"]+\.py)", line (\d+)')


def escape(text: str) -> str:
    """Escape a message for a workflow command (newlines become %0A)."""
    return text.replace("%", "%25").replace("\r", "").replace("\n", "%0A")


def main() -> int:
    output = Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace")
    found = 0
    for match in HEADER.finditer(output):
        kind, _test, where = match.groups()
        body_start = SEPARATOR.search(output, match.end())
        body_start_pos = body_start.end() if body_start else match.end()
        body_end = SEPARATOR.search(output, body_start_pos)
        body = output[body_start_pos : body_end.start() if body_end else len(output)].strip()
        locations = LOCATION.findall(body)
        file_part = ""
        if locations:
            path, line = locations[-1]
            file_part = f" file={path.replace(chr(92), '/')},line={line},"
        title = f"{kind} {where}"
        print(f"::error{file_part or ' '}title={escape(title)}::{escape(body[-3000:])}")
        found += 1
    if not found:
        tail = "\n".join(output.strip().splitlines()[-40:])
        print(f"::error title=Unit tests failed::{escape(tail)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
