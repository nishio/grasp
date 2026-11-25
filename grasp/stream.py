from __future__ import annotations

import argparse
from bisect import bisect_right
from contextlib import closing
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from .sqlite_store import SCHEMA_VERSION, SQLITE_CONNECT_TIMEOUT_SECONDS, normalize_project_name


LEGACY_STREAM_SCHEMA = "13"  # Same line schema, before external source IDs were added.
AGE_STEPS_HOURS = (1, 2, 6, 8, 12, 24, 72, 168, 720, 1440, 2160, 4320, 8760)


def stream_timestamp(value: str) -> int:
    try:
        iso_value = value[:-1] + "+00:00" if value.endswith("Z") else value
        parsed = datetime.fromisoformat(iso_value)
        if parsed.utcoffset() is None or parsed.microsecond:
            raise ValueError
        seconds = parsed.timestamp()
        if not seconds.is_integer():
            raise ValueError
        return int(seconds)
    except (OSError, OverflowError, ValueError) as exc:
        raise argparse.ArgumentTypeError("use ISO 8601 with a time zone and whole seconds") from exc


def stream_limit(value: str) -> int:
    try:
        number = int(value)
    except ValueError:
        number = 0
    if not 1 <= number < 2**31:
        raise argparse.ArgumentTypeError("use an integer between 1 and 2147483647")
    return number


def read_stream(
    store: Path,
    projects: list[str],
    *,
    since: int,
    until: int | None,
    limit: int,
    lines_per_page: int,
    seen_through: int | None,
    opened_at: int | None,
) -> dict[str, Any]:
    until = int(datetime.now(timezone.utc).timestamp()) if until is None else until
    if since >= until:
        raise ValueError("--since must precede --until")
    if any(value is not None and value > until for value in (seen_through, opened_at)):
        raise ValueError("reading checkpoints must be at or before --until")
    if seen_through is not None and opened_at is not None and seen_through > opened_at:
        raise ValueError("--seen-through must be at or before --opened-at")

    try:
        with closing(sqlite3.connect(
            store.resolve().as_uri() + "?mode=ro", uri=True, timeout=SQLITE_CONNECT_TIMEOUT_SECONDS,
        )) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("BEGIN")
            schema = connection.execute("SELECT value FROM metadata WHERE key = 'schema_version'").fetchone()
            schema_version = schema["value"] if schema else None
            if schema_version not in {LEGACY_STREAM_SCHEMA, SCHEMA_VERSION}:
                raise ValueError("stream requires a supported-schema store; rebuild it explicitly with grasp import")
            selected = select_projects(connection, projects)
            pages = read_pages(connection, [item["name"] for item in selected], since, until, limit)
            for page in pages[:limit]:
                page["lines"] = read_lines(
                    connection, page, since, until, lines_per_page,
                    external_ids=schema_version != LEGACY_STREAM_SCHEMA,
                )
                for line in page["lines"]:
                    line["telomere"] = line_marker(line["updated"], until, seen_through, opened_at)
    except (OSError, sqlite3.Error) as exc:
        raise ValueError(f"cannot read stream store: {exc}") from exc

    return {
        "store_schema_version": schema_version,
        "since_inclusive": since,
        "until_exclusive": until,
        "seen_through": seen_through,
        "opened_at": opened_at,
        "projects": selected,
        "more_pages": len(pages) > limit,
        "pages": pages[:limit],
    }


def select_projects(connection: sqlite3.Connection, projects: list[str]) -> list[dict[str, Any]]:
    rows = connection.execute(
        """
        SELECT p.name, p.source_export, p.exported, p.imported_at, p.pages, p.lines,
               m.value AS source_type, acquisition.value AS acquisition
        FROM projects AS p
        LEFT JOIN metadata AS m ON m.key = 'project.' || p.name || '.source_type'
        LEFT JOIN metadata AS acquisition ON acquisition.key = 'project.' || p.name || '.acquisition'
        ORDER BY p.name
        """
    ).fetchall()
    names = {normalize_project_name(project) for project in projects}
    missing = names - {row["name"] for row in rows}
    if missing:
        raise ValueError("unknown project(s): " + ", ".join(repr(name) for name in sorted(missing)))
    unsupported = {row["name"] for row in rows if row["name"] in names and row["source_type"] != "cosense"}
    if unsupported:
        raise ValueError("stream requires Cosense project(s): " + ", ".join(sorted(unsupported)))
    return [
        {
            "name": row["name"],
            "local_imported_at": row["imported_at"],
            "stored_pages": row["pages"],
            "stored_lines": row["lines"],
            "source": stream_source(row),
        }
        for row in rows if row["source_type"] == "cosense" and (not names or row["name"] in names)
    ]


def stream_source(row: sqlite3.Row) -> dict[str, Any]:
    source_export = row["source_export"]
    if source_export.startswith("cosense:"):
        return {"kind": "hosted", "exported_at": None, "acquisition": stream_acquisition(row)}
    return {"kind": "export" if source_export else "unknown", "exported_at": row["exported"], "acquisition": None}


def stream_acquisition(row: sqlite3.Row) -> dict[str, Any] | None:
    try:
        acquisition = json.loads(row["acquisition"] or "null")
    except (TypeError, ValueError):
        return None
    if not isinstance(acquisition, dict) or acquisition.get("project_url") != row["source_export"].removeprefix("cosense:"):
        return None
    checked_at = acquisition.get("acquired_at")
    coverage = acquisition.get("coverage")
    if type(checked_at) is not int or checked_at <= 0 or checked_at > row["imported_at"]:
        return None
    if coverage not in ("partial", "full-list"):
        return None
    # Keep only the evidence needed here, never the URL, criteria, or page manifest.
    return {"acquired_at": checked_at, "coverage": coverage}


def read_pages(
    connection: sqlite3.Connection, projects: list[str], since: int, until: int, limit: int,
) -> list[dict[str, Any]]:
    if not projects:
        return []
    placeholders = ", ".join("?" for _ in projects)
    rows = connection.execute(
        f"""
        SELECT p.project, p.id AS page_id, p.title,
               MAX(l.updated) AS latest_line_update, COUNT(*) AS matching_lines
        FROM lines AS l
        JOIN pages AS p ON p.project = l.project AND p.id = l.page_id
        WHERE l.project IN ({placeholders}) AND l.updated >= ? AND l.updated < ?
        GROUP BY p.project, p.id
        ORDER BY latest_line_update DESC, p.project, p.id
        LIMIT ?
        """,
        (*projects, since, until, limit + 1),
    )
    return [dict(row) for row in rows]


def read_lines(
    connection: sqlite3.Connection, page: dict[str, Any], since: int, until: int, limit: int,
    *, external_ids: bool,
) -> list[dict[str, Any]]:
    external_id = "external_line_id" if external_ids else "NULL AS external_line_id"
    rows = connection.execute(
        f"""
        SELECT * FROM (
            SELECT line_id AS local_line_id, {external_id}, line_index, text, created, updated, user_id
            FROM lines
            WHERE project = ? AND page_id = ? AND updated >= ? AND updated < ?
            ORDER BY updated DESC, line_index, line_id
            LIMIT ?
        )
        ORDER BY line_index, local_line_id
        """,
        (page["project"], page["page_id"], since, until, limit),
    )
    return [dict(row) for row in rows]


def line_marker(updated: int, until: int, seen_through: int | None, opened_at: int | None) -> dict[str, Any]:
    width = len(AGE_STEPS_HOURS) + 1 - bisect_right(AGE_STEPS_HOURS, (until - updated) / 3600)
    if opened_at is not None and updated > opened_at:
        state = "updated_after_open"
    elif seen_through is None:
        state = "unknown"
    elif updated > seen_through:
        state = "unread"
    else:
        state = "read"
    return {"width_px": width, "state": state}
