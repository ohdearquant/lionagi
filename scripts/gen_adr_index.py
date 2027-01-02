"""Write docs/adr/INDEX.md, the list of the decision records, from the front matter of each record.

uv run scripts/gen_adr_index.py            # writes the index
uv run scripts/gen_adr_index.py --check    # exit 1 when the index on disk is another one
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ADR_DIR = Path(__file__).resolve().parent.parent / "docs" / "adr"

_HEAD = re.compile(r"---\n((?:\w+: .+\n)+)---\n\n# ADR-(\d{4}): (.+)\n")


def read(path: Path) -> tuple[dict[str, str], str, str]:
    """The front matter of a record, its number and its title."""
    head = _HEAD.match(path.read_text(encoding="utf-8"))
    if head is None:
        raise ValueError(
            f"{path}: a record begins with its front matter, an empty line and its title"
        )
    front, number, title = head.groups()
    return dict(line.split(": ", 1) for line in front.splitlines()), number, title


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
            head, number, title = read(path)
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
