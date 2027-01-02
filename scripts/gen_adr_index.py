"""Write docs/adr/INDEX.md, the list of the decision records, from the head of each record.

uv run scripts/gen_adr_index.py            # writes the index
uv run scripts/gen_adr_index.py --check    # exit 1 when the index on disk is another one
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ADR_DIR = Path(__file__).resolve().parent.parent / "docs" / "adr"

_TITLE = re.compile(r"# ADR-(\d{4}): (.+)")
_FIELD = re.compile(r"^- \*\*([\w-]+)\*\*: (.+)$", re.M)


def render(adr_dir: Path = ADR_DIR) -> str:
    """The index of the records in the topic folders of `adr_dir`."""
    lines = ["# Index of the decision records", "", "Written by `scripts/gen_adr_index.py`."]
    for topic in sorted({path.parent for path in adr_dir.glob("*/ADR-*.md")}):
        lines += [
            "",
            f"## {topic.name}",
            "",
            "| Record | Title | Status | In the code |",
            "|---|---|---|---|",
        ]
        for path in sorted(topic.glob("ADR-*.md")):
            text = path.read_text(encoding="utf-8")
            number, title = _TITLE.match(text).groups()
            head = dict(_FIELD.findall(text.partition("\n## ")[0]))
            status = re.split(r"[;( ]", head["Status"])[0]
            code = re.split(r"[;( ]", head.get("Implementation-status", "-"))[0]
            link = f"[ADR-{number}]({topic.name}/{path.name})"
            lines.append(f"| {link} | {title} | {status} | {code} |")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    index = ADR_DIR / "INDEX.md"
    text = render()
    if "--check" not in argv:
        index.write_text(text, encoding="utf-8")
    elif not index.exists() or index.read_text(encoding="utf-8") != text:
        print(f"{index} is stale: run scripts/gen_adr_index.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
