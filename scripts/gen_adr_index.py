"""Write docs/adr/INDEX.md, the list of the decision records, from the front matter of each record.

uv run scripts/gen_adr_index.py            # writes the index
uv run scripts/gen_adr_index.py --check    # exit 1 when the index on disk is another one
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ADR_DIR = Path(__file__).resolve().parent.parent / "docs" / "adr"

_TITLE = re.compile(r"^# ADR-(\d{4}): (.+)$", re.M)
_FIELD = re.compile(r"^(\w+): (.+)$", re.M)


def fields(text: str) -> dict[str, str]:
    """The front matter of a record."""
    return dict(_FIELD.findall(text.partition("\n---\n")[0])) if text.startswith("---\n") else {}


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
            number, title = _TITLE.search(text).groups()
            head = fields(text)
            link = f"[ADR-{number}]({topic.name}/{path.name})"
            lines.append(
                f"| {link} | {title} | {head['status']} | {head.get('implementation', '-')} |"
            )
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
