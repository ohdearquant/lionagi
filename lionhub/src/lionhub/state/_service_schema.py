# Copyright (c) 2023-2026, HaiyangLi <quantocean.li at gmail dot com>
# SPDX-License-Identifier: Apache-2.0
"""SQLite DDL for services that initialize only their own tables."""

from importlib.resources import files


def _service_ddl(name: str) -> str:
    """Read one marked section when its service imports its fallback constant."""
    begin = f"-- service-bootstrap begin {name}\n"
    end = f"-- service-bootstrap end {name}\n"
    with files("lionhub.state").joinpath("schema.sql").open(encoding="utf-8") as schema:
        for line in schema:
            if line == begin:
                break
        else:
            raise ValueError(f"Missing SQLite service bootstrap {name!r}")

        ddl = ["\n"]
        for line in schema:
            if line.startswith("-- service-bootstrap "):
                if line == end and len(ddl) > 1:
                    return "".join(ddl)
                break
            # Keep the historical service strings, including the SQL SQLite
            # records in sqlite_schema, independent of explanatory comments.
            if line.strip() and not line.lstrip().startswith("--"):
                ddl.append(line)
    raise ValueError(f"Incomplete SQLite service bootstrap {name!r}")
