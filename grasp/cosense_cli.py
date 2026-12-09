from __future__ import annotations

from dataclasses import dataclass, field
from functools import partial
import hashlib
import json
import os
import re
import subprocess
import time
from typing import Any, Callable, Protocol
from urllib.parse import quote, unquote, urlparse, urlunparse
from uuid import uuid4

from .cosense import normalize_title, parse_cosense_links
from .sqlite_store import (
    NewerLocalPageError, SQLiteStore, cosense_sync_verified_through_key, cosense_time_precision_seconds,
    parse_cosense_time, timestamp_definitely_newer,
)


class CosenseClient(Protocol):
    def list_pages(
        self,
        project_url: str,
        *,
        sort: str,
        limit: int,
        skip: int,
        filter_name: str | None = None,
    ) -> dict[str, Any]:
        ...

    def read_page(self, page_url: str) -> dict[str, Any]:
        ...

    def search_full_text(self, project_url: str, query: str) -> dict[str, Any]:
        ...


@dataclass
class CosenseCliError(RuntimeError):
    command: list[str]
    error_class: str
    message: str
    returncode: int | None = None
    stderr: str = ""
    stdout: str = ""

    def __str__(self) -> str:
        details = self.message
        stderr_line = first_nonempty_line(self.stderr)
        if stderr_line and stderr_line not in details:
            details = f"{details}: {stderr_line}"
        if self.returncode is not None:
            return f"{self.error_class} (exit {self.returncode}): {details}"
        return f"{self.error_class}: {details}"


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


# Transient hosted failures worth retrying: 429 rate limiting, and 5xx from the
# Cloudflare front. A 15k-page acquire that retried only 429 still lost pages to
# single 503s, and acquire replaces its namespace, so one lost page means refetching
# the whole slice to recover it.
RETRYABLE_ERROR_CLASSES = frozenset({"rate-limited", "transient-server-error"})

_RETRY_AFTER_RE = re.compile(r"retry[-_ ]after[\"']?\s*[:=]\s*[\"']?(\d+(?:\.\d+)?)", re.IGNORECASE)


def retry_after_seconds_from_text(text: str) -> float | None:
    """Return a Retry-After hint in seconds if the failure text carries one.

    Only stderr is passed in: stdout of a failed read may contain page text.
    HTTP-date forms are ignored and fall back to blind backoff.
    """
    match = _RETRY_AFTER_RE.search(text or "")
    if match is None:
        return None
    try:
        return max(0.0, float(match.group(1)))
    except ValueError:
        return None


@dataclass
class CosenseCliClient:
    command: str = "cosense"
    # Reactive HTTP 429 handling: the hosted project rate-limits rapid reads, and the
    # cosense CLI surfaces only the "HTTP 429 Too Many Requests" text (no Retry-After
    # header), so grasp retries the same call with blind exponential backoff. This makes
    # both sync (which fetches every changed page) and acquire (which fetches every seed)
    # wait out the window instead of crashing / mass-failing.
    max_retries: int = field(default_factory=lambda: _env_int("GRASP_COSENSE_MAX_RETRIES", 5))
    base_delay_seconds: float = field(default_factory=lambda: _env_float("GRASP_COSENSE_RETRY_BASE_SECONDS", 2.0))
    max_delay_seconds: float = field(default_factory=lambda: _env_float("GRASP_COSENSE_RETRY_MAX_SECONDS", 60.0))
    # Upper bound for a server-supplied Retry-After hint. The current cosense CLI does
    # not print the header, so this only applies when a hint appears in its stderr.
    retry_after_max_seconds: float = field(
        default_factory=lambda: _env_float("GRASP_COSENSE_RETRY_AFTER_MAX_SECONDS", 900.0)
    )
    sleep: Callable[[float], None] = time.sleep
    # One entry per retry wait, so callers such as sync can report how long they waited.
    retry_events: list[dict[str, Any]] = field(default_factory=list)

    def _retry_delay_seconds(self, attempt: int, retry_after: float | None = None) -> float:
        delay = min(self.base_delay_seconds * (2 ** attempt), self.max_delay_seconds)
        if retry_after is not None:
            # Never wait less than the server asked for (up to a sane cap), and never
            # less than the blind backoff would have waited.
            delay = max(delay, min(retry_after, self.retry_after_max_seconds))
        return delay

    def list_pages(
        self,
        project_url: str,
        *,
        sort: str = "updated",
        limit: int = 100,
        skip: int = 0,
        filter_name: str | None = None,
    ) -> dict[str, Any]:
        command = [
            self.command,
            "listPages",
            project_url,
            "--sort",
            sort,
            "--limit",
            str(limit),
            "--skip",
            str(skip),
        ]
        if filter_name:
            command.extend(["--filter", filter_name])
        return self._run_json(command)

    def read_page(self, page_url: str) -> dict[str, Any]:
        return self._run_json([self.command, "readPage", page_url])

    def search_full_text(self, project_url: str, query: str) -> dict[str, Any]:
        return self._run_json([self.command, "searchFullText", project_url, query])

    def _run_json(self, command: list[str]) -> dict[str, Any]:
        attempt = 0
        while True:
            try:
                completed = subprocess.run(command, check=True, text=True, capture_output=True)
            except FileNotFoundError as error:
                raise CosenseCliError(
                    command=command,
                    error_class="command-not-found",
                    message=f"command not found: {command[0]}",
                ) from error
            except subprocess.CalledProcessError as error:
                error_class = classify_cosense_cli_failure(
                    returncode=error.returncode,
                    stderr=error.stderr or "",
                    stdout=error.stdout or "",
                )
                if error_class in RETRYABLE_ERROR_CLASSES and attempt < self.max_retries:
                    retry_after = retry_after_seconds_from_text(error.stderr or "")
                    delay = self._retry_delay_seconds(attempt, retry_after)
                    self.retry_events.append(
                        {"error_class": error_class, "attempt": attempt + 1, "delay_seconds": delay, "retry_after": retry_after}
                    )
                    self.sleep(delay)
                    attempt += 1
                    continue
                raise CosenseCliError(
                    command=command,
                    error_class=error_class,
                    message=f"cosense CLI command failed: {' '.join(command)}",
                    returncode=error.returncode,
                    stderr=error.stderr or "",
                    stdout=error.stdout or "",
                ) from error
            break
        try:
            return json.loads(completed.stdout)
        except json.JSONDecodeError as error:
            raise CosenseCliError(
                command=command,
                error_class="invalid-json",
                message="cosense CLI returned non-JSON output",
                stdout=completed.stdout,
                stderr=completed.stderr,
            ) from error


def has_readable_page_body(page: Any) -> bool:
    if not isinstance(page, dict):
        return False
    if page.get("persistent", True) is False:
        return True
    lines = page.get("lines")
    return isinstance(lines, list) and all(
        isinstance(line, dict) and isinstance(line.get("text"), str) for line in lines
    )


def sync_from_cosense(
    store: SQLiteStore,
    project_url: str,
    *,
    client: CosenseClient | None = None,
    limit: int = 100,
    batch_size: int = 100,
    dry_run: bool = False,
    full_reconcile: bool = False,
    commit_every: int = 50,
) -> dict[str, Any]:
    client = client or CosenseCliClient()
    if batch_size <= 0:
        raise ValueError("--batch-size must be > 0")
    if commit_every <= 0:
        raise ValueError("--commit-every must be > 0")
    if limit <= 0:
        raise ValueError("--limit must be > 0")

    boundary_diagnostic = sync_boundary_diagnostic(store, project_url)
    if boundary_diagnostic is not None:
        return sync_result(
            project_url=project_url,
            dry_run=dry_run,
            full_reconcile=full_reconcile,
            inspected=0,
            changed_metadata=[],
            updated=0,
            skipped_nonpersistent=[],
            stopped_at=None,
            diagnostic=boundary_diagnostic,
            sync_allowed=False,
            complete=boundary_diagnostic["type"] == "partial_acquisition_not_syncable",
        )

    local_manifest = store.cosense_project_page_manifest()
    project = store._require_project()
    local_page_reader = partial(store.cosense_page_dict_by_id, project)
    retry_key = f"project.{project}.recent_sync_pending.{canonical_project_url(project_url)}"
    source_key = retry_key + "#rename-sources"
    legacy_key = retry_key + "#legacy#missing-page-ids"
    metadata = store.metadata()
    retry_plans: dict[str, str] = {}
    source_plans: dict[str, str] = {}
    for key, value in metadata.items():
        prefix, _, run = key.rpartition("#")
        if not re.fullmatch("[0-9a-f]{32}", run):
            continue
        if prefix == retry_key:
            retry_plans[key] = value
        elif prefix == source_key:
            source_plans[key] = value
    prior_sources = {page_id for plan in source_plans.values() for page_id in json.loads(plan)}
    legacy_markers = untracked_recent_sync_markers(metadata, store.project_names())
    if not full_reconcile and (legacy_key in legacy_markers or legacy_key in metadata):
        return sync_result(
            project_url=project_url, dry_run=dry_run, full_reconcile=False, inspected=0, changed_metadata=[],
            updated=0, skipped_nonpersistent=[], stopped_at=None, complete=False,
            diagnostic={
                "type": "untracked_incomplete_recent_sync", "severity": "warning",
                "message": "An interrupted recent sync recorded no page IDs to resume.",
                "next_actions": ["Run sync --full-reconcile to check the full hosted list."],
            },
        )
    unseen_ids: set[str] = set()
    pending_ids: set[str] = set()
    verified_through = store.cosense_sync_verified_through()
    if full_reconcile:
        manifest = list_full_page_manifest(client, project_url, batch_size=batch_size)
        inspected = len(manifest["pages"])
        if manifest["interrupted"]:
            reconcile = empty_manifest_reconcile()
        else:
            reconcile = reconcile_full_manifest(local_manifest, manifest["pages"], local_page_reader=local_page_reader)
        changed_metadata = reconcile["changed_metadata"]
        stopped_at = None
        listed_updated_max = max_listed_updated(manifest["pages"])
        scan_finished = True
    else:
        unseen_ids = prior_sources | {page_id for plan in retry_plans.values() for page_id in json.loads(plan)}
        (
            inspected, changed_metadata, stopped_at, list_interruption, listed_updated_max, scan_finished,
        ) = changed_recent_metadata(
            client,
            project_url,
            local_manifest=local_manifest,
            limit=limit,
            batch_size=batch_size,
            local_page_reader=local_page_reader,
            unseen_retry_ids=unseen_ids,
            verified_through=verified_through,
        )
        if list_interruption is not None:
            # No bodies were fetched. Leave all retry records intact until a readable scan.
            return sync_result(
                project_url=project_url, dry_run=dry_run, full_reconcile=False, inspected=inspected,
                changed_metadata=changed_metadata, updated=0, skipped_nonpersistent=[], stopped_at=None,
                complete=False, interrupted=list_interruption, commit_every=commit_every,
                diagnostic=sync_interrupted_diagnostic(list_interruption, committed=0, full_reconcile=False),
            )
        manifest = {"pages": [], "count": None, "projectName": None}
        reconcile = empty_manifest_reconcile()
        pending_ids = unseen_ids | {str(page["id"]) for page in changed_metadata if page.get("id")}

    inferred_sources = rename_link_sources(
        store, project, changed_metadata, local_manifest,
        hosted_project=project_name_from_url(project_url),
        remote_pages=manifest["pages"] if full_reconcile else None,
        retry_source_ids=prior_sources - unseen_ids,
    )
    # A committed rename removes the old title from the next manifest diff.
    # Fetch sources that depend solely on that evidence before any such rename.
    # Oldest-first lets quiet recent retries stop at the usual unchanged page.
    # The pending IDs also cover pages that move ahead of that point.
    manifest_order = changed_metadata if full_reconcile else reversed(changed_metadata)
    order_name = "manifest" if full_reconcile else "oldest-first"
    fetch_order = [*inferred_sources, *manifest_order]
    changed_metadata = changed_metadata + inferred_sources
    # A single-page refresh can commit the rename before this sync is retried.
    # Keep the source IDs as mandatory body reads even when the listing looks unchanged.
    pending_sources = prior_sources | {
        str(page["id"]) for page in changed_metadata if "renamed_link_target" in page["reasons"]
    }
    hosted_line_ids_seen = 0
    committed_count = 0
    committed_updated_max = 0
    pending_pages: list[dict[str, Any]] = []
    pending_updated: list[int] = []
    skipped_nonpersistent: list[dict[str, Any]] = []
    interruption: dict[str, Any] | None = manifest.get("interrupted")
    retry_events = getattr(client, "retry_events", None)
    retry_events_before = len(retry_events) if isinstance(retry_events, list) else 0

    def flush_pending(unread: int = 0) -> None:
        nonlocal committed_count, committed_updated_max, interruption, pending_pages, pending_updated
        if not pending_pages:
            return
        # An interrupt may arrive after SQLite commits but before this call returns.
        # Hand off the batch once so the interrupt handler cannot submit it again.
        batch, pending_pages = pending_pages, []
        try:
            store.upsert_cosense_pages(batch)
        except NewerLocalPageError as error:
            # The entire batch is still pending after the transaction rolled back.
            if interruption is None:
                interruption = {
                    "error_class": "local-newer-conflict", "error": str(error), "title": error.title,
                    "url": page_url_for_title(project_url, error.title), "remaining": len(batch) + unread,
                }
            pending_updated = []
            return
        for saved in batch:
            page_id = str(saved.get("id") or "")
            pending_ids.discard(page_id)
            pending_sources.discard(page_id)
            unseen_ids.discard(page_id)
        committed_count += len(batch)
        committed_updated_max = max([committed_updated_max, *pending_updated])
        pending_updated = []

    if not dry_run:
        # Save the plan before the first page can commit, including on Ctrl+C.
        # Each writer owns a distinct record, so finishing cannot erase a plan
        # another writer registered after this invocation's initial scan.
        new_pages = new_retry_plan(retry_key, pending_ids) if pending_ids else {}
        new_sources = new_retry_plan(source_key, pending_sources) if pending_sources else {}
        if new_pages or new_sources:
            store.set_metadata({**new_pages, **new_sources})
            retry_plans.update(new_pages)
            source_plans.update(new_sources)
        try:
            for index, page in enumerate(fetch_order):
                page_url = page_url_for_title(project_url, str(page.get("title", "")))
                page_id = str(page.get("id") or "")
                local_source_only = (
                    not full_reconcile and page_id not in prior_sources and page["reasons"] == ["renamed_link_target"]
                )
                try:
                    page_data = client.read_page(page_url)
                    if not has_readable_page_body(page_data):
                        raise CosenseCliError(
                            command=["readPage", page_url], error_class="invalid-page",
                            message="The hosted page body must include a lines array with text for each line.",
                        )
                    persistent = page_data.get("persistent", True)
                    if not persistent:
                        skipped_nonpersistent.append({"title": page.get("title"), "url": page_url})
                        if local_source_only or not page.get("id"):
                            pending_sources.discard(page_id)
                            continue
                    if page.get("id") and (not persistent or page_data.get("id") != page["id"]):
                        raise CosenseCliError(
                            command=["readPage", page_url],
                            error_class="page-identity-changed",
                            message=f"Expected page ID {page['id']!r} at {page_url}, "
                                    f"received {page_data.get('id')!r} (persistent={persistent}).",
                        )
                    if timestamp_definitely_newer(
                        page.get("local_updated"),
                        parse_cosense_time(page_data.get("updated")),
                        reference_precision_seconds=cosense_time_precision_seconds(page_data.get("updated")),
                    ):
                        raise CosenseCliError(
                            command=["readPage", page_url], error_class="local-newer-conflict",
                            message=f"The saved version of {page_data.get('title')!r} is newer than the hosted response.",
                        )
                except CosenseCliError as error:
                    if local_source_only and error.error_class == "page-not-found":
                        # A source known only from local links may have been deleted.
                        skipped_nonpersistent.append({"title": page.get("title"), "url": page_url})
                        pending_sources.discard(page_id)
                        continue
                    interruption = {
                        "error_class": error.error_class,
                        "error": str(error)[:500],
                        "title": page.get("title"),
                        "url": page_url,
                        "remaining": len(fetch_order) - index,
                    }
                    break
                hosted_line_ids_seen += count_hosted_line_ids(page_data)
                pending_pages.append(page_data)
                pending_updated.append(parse_cosense_time(page.get("updated")) or 0)
                if len(pending_pages) >= commit_every:
                    flush_pending(len(fetch_order) - index - 1)
                    if interruption is not None:
                        break
        except KeyboardInterrupt:
            # Preserve fetched pages that have not yet been handed to SQLite.
            flush_pending()
            raise
        flush_pending()
        if reconcile["deleted_pages"] and interruption is None:
            candidates = [page["id"] for page in reconcile["deleted_pages"]]
            interruption = check_deletion_candidates(client, project_url, candidates, batch_size=batch_size)
            if interruption is None:
                reconcile["tombstoned_pages"] = store.tombstone_cosense_pages(candidates, reason="remote_manifest_missing")
            else:
                reconcile["deleted_pages"] = []
        retry_metadata = new_retry_plan(retry_key, pending_ids) if pending_ids else {}
        if pending_sources and (not full_reconcile or interruption is not None):
            retry_metadata.update(new_retry_plan(source_key, pending_sources))
        completed_plans = retry_plans if not full_reconcile or interruption is None else {}
        point_metadata = {}
        if (
            interruption is None and not unseen_ids and scan_finished
            and (full_reconcile or verified_through is not None)
        ):
            # Every hosted page listed at or above the stop point was compared, and every
            # changed one was fetched. A page edited after it was listed gets an `updated`
            # at or above the newest listed time, so it stays above the new point. Recent
            # sync on a store with no point keeps the old stop rule and cannot vouch for
            # older pages, so only a full reconcile records the first one.
            verified_through = max(verified_through or 0, listed_updated_max)
            point_metadata[cosense_sync_verified_through_key(project)] = str(verified_through)
        resolved_legacy = {}
        if full_reconcile and interruption is None:
            legacy_markers.pop(legacy_key, None)
            if legacy_key in metadata:
                resolved_legacy[legacy_key] = metadata[legacy_key]
        store.set_metadata(
            {
                **legacy_markers,
                **retry_metadata,
                **point_metadata,
                "last_sync_project": project_url,
                "last_sync_checked": str(inspected),
                "last_sync_updated": str(committed_updated_max),
                "last_sync_mode": "full-reconcile" if full_reconcile else "recent",
                "last_sync_manifest_count": str(manifest.get("count") or len(manifest["pages"])),
                "last_sync_deleted": str(len(reconcile["tombstoned_pages"])),
                "last_sync_renamed": str(len(reconcile["renamed_pages"])),
                # Older releases read "false" here, with no retry plan, as an interrupted
                # sync that lost its page IDs, so a run cut off by --limit is kept apart.
                "last_sync_complete": "false" if interruption is not None or unseen_ids else "true",
                "last_sync_scan_finished": "true" if scan_finished else "false",
                "last_sync_committed": str(committed_count),
            },
            remove_if_unchanged={**completed_plans, **source_plans, **resolved_legacy},
        )

    retries = None
    if isinstance(retry_events, list):
        waits = retry_events[retry_events_before:]
        retries = {
            "count": len(waits),
            "waited_seconds": round(sum(float(event.get("delay_seconds") or 0) for event in waits), 3),
            "by_class": count_values(str(event.get("error_class")) for event in waits),
        }

    diagnostic = None
    if interruption is not None:
        diagnostic = sync_interrupted_diagnostic(
            interruption,
            committed=committed_count,
            full_reconcile=full_reconcile,
        )
    elif unseen_ids:
        diagnostic = {
            "type": "recent_sync_pages_not_listed",
            "severity": "warning",
            "message": f"{len(unseen_ids)} page(s) from an interrupted sync were missing from this scan.",
            "next_actions": ["Increase --limit, or use --full-reconcile to check the full manifest for deletions."],
        }
    elif not scan_finished:
        diagnostic = {
            "type": "recent_sync_limit_reached",
            "severity": "warning",
            "message": (
                f"Recent sync reached its inspection limit of {limit} entries before the point it verified "
                "last time; older changed pages may remain."
            ),
            "next_actions": [
                "Rerun with a larger --limit (the next run scans from the newest page down to the same point), "
                "or use --full-reconcile.",
            ],
        }
    elif not full_reconcile and verified_through is None:
        diagnostic = {
            "type": "sync_without_verified_point",
            "severity": "info",
            "message": (
                "This store has no verified-through point, so recent sync stopped at the first unchanged page. "
                "An older changed page below it can be missed."
            ),
            "next_actions": [
                "Run sync with --full-reconcile once. It records the point, and later recent syncs scan down to it.",
            ],
        }

    return sync_result(
        project_url=project_url,
        dry_run=dry_run,
        full_reconcile=full_reconcile,
        inspected=inspected,
        manifest_count=manifest.get("count"),
        changed_metadata=changed_metadata,
        updated=0 if dry_run else committed_count,
        skipped_nonpersistent=skipped_nonpersistent,
        stopped_at=stopped_at,
        missing_local_pages=reconcile["missing_local_pages"],
        renamed_pages=reconcile["renamed_pages"],
        deleted_pages=reconcile["deleted_pages"],
        tombstoned_pages=reconcile["tombstoned_pages"],
        hosted_line_ids_seen=hosted_line_ids_seen,
        diagnostic=diagnostic,
        complete=interruption is None and not unseen_ids and scan_finished,
        interrupted=interruption,
        verified_through=verified_through,
        commit_every=commit_every,
        fetch_order="rename-sources-first" if inferred_sources else order_name,
        retries=retries,
    )


def new_retry_plan(key: str, page_ids: set[str]) -> dict[str, str]:
    return {f"{key}#{uuid4().hex}": json.dumps(sorted(page_ids))}


def untracked_recent_sync_markers(metadata: dict[str, str], projects: list[str]) -> dict[str, str]:
    url = metadata.get("last_sync_project")
    if not url or metadata.get("last_sync_mode") != "recent" or metadata.get("last_sync_complete") != "false":
        return {}
    # Older releases saved one URL for the whole database and no local mirror
    # name. Preserve that evidence before another project's sync replaces it.
    prefixes = {f"project.{project}.recent_sync_pending.{canonical_project_url(url)}" for project in projects}
    for key in metadata:
        prefix, _, run = key.rpartition("#")
        if re.fullmatch("[0-9a-f]{32}", run):
            prefixes.discard(prefix.removesuffix("#rename-sources"))
    return {prefix + "#legacy#missing-page-ids": "true" for prefix in prefixes}


def count_values(values: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return counts


def sync_interrupted_diagnostic(
    interruption: dict[str, Any],
    *,
    committed: int,
    full_reconcile: bool,
) -> dict[str, Any]:
    if interruption.get("stage") == "manifest":
        command = "sync --full-reconcile" if full_reconcile else "sync"
        return {
            "type": "sync_interrupted",
            "severity": "warning",
            "message": interruption["error"],
            "error_class": interruption["error_class"],
            "next_actions": [f"Rerun {command} to compare a fresh hosted page list."],
        }
    resume = "Rerun sync --full-reconcile to finish comparing the whole manifest." if full_reconcile else (
        "Rerun the same sync command to resume fetching recent changes."
    )
    next_actions = [resume + " Pages already committed are kept."]
    if interruption.get("error_class") == "rate-limited":
        next_actions.append(
            "Hosted Cosense kept answering HTTP 429 after the retry budget. Wait several minutes before rerunning, "
            "or give each call a longer budget with GRASP_COSENSE_MAX_RETRIES / GRASP_COSENSE_RETRY_MAX_SECONDS."
        )
    elif interruption.get("error_class") == "transient-server-error":
        next_actions.append("Hosted Cosense kept returning 5xx after the retry budget. Rerun later.")
    elif interruption.get("error_class") == "page-identity-changed":
        next_actions.append("The title may have moved to another page. Rerun sync --full-reconcile to find the current title by ID.")
    elif interruption.get("error_class") == "local-newer-conflict":
        next_actions.append("The newer local copy was kept. Check the page with refresh-page before retrying.")
    else:
        next_actions.append(
            "This page failed with a non-transient error; a rerun will stop at the same page until it is readable. "
            "Inspect interrupted.error."
        )
    if full_reconcile:
        next_actions.append("Remote deletions were not tombstoned because the reconcile did not finish.")
    return {
        "type": "sync_interrupted",
        "severity": "warning",
        "message": (
            f"sync stopped at {interruption.get('title')!r} ({interruption.get('error_class')}); "
            f"{committed} page(s) committed, {interruption.get('remaining')} not fetched"
        ),
        "error_class": interruption.get("error_class"),
        "next_actions": next_actions,
    }


def refresh_page_from_cosense(
    store: SQLiteStore,
    page_url: str,
    *,
    client: CosenseClient | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Verify one hosted page exactly and refresh its local mirror entry when needed."""
    client = client or CosenseCliClient()
    target = parse_cosense_page_url(page_url)
    remote_page = client.read_page(target["page_url"])
    if not has_readable_page_body(remote_page):
        raise ValueError("The hosted page body must include a lines array with text for each line.")
    checked_at = int(time.time())
    remote_id = str(remote_page.get("id") or "")
    remote_title = str(remote_page.get("title") or "")
    if not remote_title or (remote_page.get("persistent", True) and not remote_id):
        raise ValueError("cosense readPage result must include title and persistent pages must include id")

    project = store._require_project()
    local_manifest = store.cosense_project_page_manifest()
    local_page = local_manifest.get(remote_id)
    local_title_payload = store.cosense_page_dict_by_norm(project, normalize_title(remote_title))
    local_title_page = None
    if local_title_payload is not None and str(local_title_payload.get("id") or "") != remote_id:
        local_title_page = local_manifest.get(str(local_title_payload.get("id") or ""))
    if local_page is not None:
        local_payload = store.cosense_page_dict_by_norm(project, normalize_title(str(local_page["title"])))
    else:
        local_payload = local_title_payload

    diagnostic = refresh_page_boundary_diagnostic(
        store,
        project_url=target["project_url"],
        url_project=target["project"],
        local_page=local_page,
        local_title_page=local_title_page,
        remote_page=remote_page,
    )
    remote_updated = parse_cosense_time(remote_page.get("updated"))
    remote_updated_precision = cosense_time_precision_seconds(remote_page.get("updated"))
    local_updated = _int_or_none(local_page.get("updated")) if local_page is not None else None
    local_newer = timestamp_definitely_newer(
        local_updated,
        remote_updated,
        reference_precision_seconds=remote_updated_precision,
    )
    reasons = refresh_page_change_reasons(remote_page, local_page, local_payload)

    refresh_allowed = diagnostic is None
    changed = bool(reasons)
    updated = 0
    if not refresh_allowed:
        action = "blocked"
    elif local_newer:
        action = "local-newer-conflict"
    elif changed and dry_run:
        action = "would-upsert"
    elif changed:
        page_to_store = remote_page
        if should_preserve_local_updated_precision(
            reasons,
            local_updated=local_updated,
            remote_updated=remote_updated,
            remote_precision_seconds=remote_updated_precision,
        ):
            page_to_store = {**remote_page, "updated": local_updated}
        try:
            store.upsert_cosense_pages([page_to_store])
        except NewerLocalPageError:
            local_newer = True
            action = "local-newer-conflict"
        else:
            action = "upserted"
            updated = 1
    else:
        action = "cache-hit"

    store_current = refresh_allowed and not local_newer and (not changed or updated == 1)
    page_freshness = "verified" if store_current else (
        "conflict" if local_newer else "remote-verified-store-stale"
    )
    metadata = store.metadata()
    read_available = store_current or local_page is not None
    read_args = [
        "--store",
        str(store.path),
        "--project",
        project,
        "read",
        "--page-id",
        remote_id,
    ] if read_available else None
    return {
        "page_url": target["page_url"],
        "input_url": page_url,
        "project_url": target["project_url"],
        "project": project,
        "fragment": target["fragment"],
        "dry_run": dry_run,
        "refresh_allowed": refresh_allowed,
        "changed": changed,
        "updated": updated,
        "action": action,
        "reasons": reasons,
        "store_current": store_current,
        "page_freshness": page_freshness,
        "neighborhood_freshness": {
            "status": "cached",
            "last_sync_project": metadata.get("last_sync_project"),
            "last_sync_updated": _int_or_none(metadata.get("last_sync_updated")),
            "note": "exact page refresh does not verify backlinks or related pages changed elsewhere",
        },
        "remote_checked_at": checked_at,
        "remote": {
            "id": remote_id,
            "title": remote_title,
            "updated": remote_updated,
            "updated_raw": remote_page.get("updated"),
            "updated_precision_seconds": remote_updated_precision,
            "commit_id": remote_page.get("commitId"),
            "line_count": len(remote_page.get("lines") or []),
            "content_hash": cosense_page_content_hash(remote_page),
        },
        "local_before": None if local_page is None else {
            "id": local_page.get("id"),
            "title": local_page.get("title"),
            "updated": local_updated,
            "line_count": local_page.get("line_count"),
            "content_hash": cosense_page_content_hash(local_payload or {}),
        },
        "read_after_refresh": {
            "required": updated == 1,
            "available": read_available,
            "args": read_args,
            "command": None if read_args is None else "grasp " + " ".join(quote_shell_arg(part) for part in read_args),
        },
        "line_id_policy": line_id_policy(),
        "diagnostic": diagnostic,
    }


def refresh_page_boundary_diagnostic(
    store: SQLiteStore,
    *,
    project_url: str,
    url_project: str,
    local_page: dict[str, Any] | None,
    local_title_page: dict[str, Any] | None,
    remote_page: dict[str, Any],
) -> dict[str, Any] | None:
    project_metadata = store.project_metadata()
    if project_metadata is None:
        raise ValueError("selected project no longer exists")
    project = str(project_metadata["name"])
    source_type = store.metadata().get(f"project.{project}.source_type")
    if source_type not in {None, "cosense"}:
        return {
            "type": "not_cosense_mirror",
            "severity": "warning",
            "message": "refresh-page only mutates Cosense-backed project namespaces",
            "source_type": source_type,
        }
    if not remote_page.get("persistent", True):
        return {
            "type": "nonpersistent_page",
            "severity": "warning",
            "message": "hosted page is nonpersistent and was not written to the local store",
        }
    if local_title_page is not None:
        return {
            "type": "page_identity_conflict",
            "severity": "warning",
            "message": "hosted page title matches a different local page id; refusing to create an ambiguous duplicate",
            "remote_page_id": remote_page.get("id"),
            "local_page_id": local_title_page.get("id"),
            "title": remote_page.get("title"),
            "next_actions": [
                "Run sync --full-reconcile when the hosted page was deleted and recreated under the same title.",
                "Inspect the selected local project when this URL belongs to another namespace.",
            ],
        }
    acquisition = store.project_acquisition_metadata()
    expected_project_url = recorded_project_url(project_metadata, acquisition)
    mismatch = project_url_mismatch_diagnostic(expected_project_url, project_url)
    if mismatch is not None:
        return mismatch
    if not expected_project_url and normalize_title(project) != normalize_title(url_project) and local_page is None:
        return {
            "type": "project_identity_unverified",
            "severity": "warning",
            "message": "selected local project cannot be proven to mirror the project in this page URL",
            "local_project": project,
            "url_project": url_project,
            "next_actions": [
                "Select the local project whose name matches the hosted project.",
                "Seed the namespace with acquire so its hosted project URL is recorded.",
            ],
        }
    if acquisition is None:
        return None
    coverage = str(acquisition.get("coverage") or "")
    if coverage and coverage != "full-list" and local_page is None:
        return {
            "type": "partial_acquisition_page_missing",
            "severity": "warning",
            "message": "refusing to add an out-of-slice page to a partial acquisition namespace",
            "coverage": coverage,
            "next_actions": [
                "Refresh the partial corpus by rerunning acquire with the same criteria.",
                "Use a separate URL-cache namespace when this page should be acquired independently.",
            ],
        }
    return None


def refresh_page_change_reasons(
    remote_page: dict[str, Any],
    local_page: dict[str, Any] | None,
    local_payload: dict[str, Any] | None,
) -> list[str]:
    if local_page is None:
        return ["missing_local"]
    remote_updated = parse_cosense_time(remote_page.get("updated"))
    local_updated = _int_or_none(local_page.get("updated"))
    if timestamp_definitely_newer(
        local_updated,
        remote_updated,
        reference_precision_seconds=cosense_time_precision_seconds(remote_page.get("updated")),
    ):
        return []

    metadata = dict(remote_page)
    metadata["linesCount"] = len(remote_page.get("lines") or [])
    reasons = sync_change_reasons(metadata, local_page)
    if cosense_page_content_hash(remote_page) != cosense_page_content_hash(local_payload or {}):
        reasons.append("content_changed")
    if hosted_line_id_enrichment_needed(remote_page, local_payload or {}):
        reasons.append("hosted_line_ids_missing")
    return list(dict.fromkeys(reasons))


def hosted_line_id_enrichment_needed(remote_page: dict[str, Any], local_page: dict[str, Any]) -> bool:
    remote_ids = [
        line.get("id") or line.get("lineId")
        for line in remote_page.get("lines") or []
    ]
    local_ids = [line.get("external_line_id") for line in local_page.get("lines") or []]
    return any(remote_ids) and remote_ids != local_ids


def cosense_page_content_hash(page: dict[str, Any]) -> str:
    lines = [str(line.get("text", "")) for line in page.get("lines") or []]
    payload = json.dumps(lines, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def should_preserve_local_updated_precision(
    reasons: list[str],
    *,
    local_updated: int | None,
    remote_updated: int | None,
    remote_precision_seconds: int,
) -> bool:
    if local_updated is None or remote_updated is None or local_updated <= remote_updated:
        return False
    if timestamp_definitely_newer(
        local_updated,
        remote_updated,
        reference_precision_seconds=remote_precision_seconds,
    ):
        return False
    content_or_identity_reasons = {"content_changed", "renamed", "line_count_mismatch", "updated"}
    return not content_or_identity_reasons.intersection(reasons)


def parse_cosense_page_url(page_url: str) -> dict[str, str]:
    parsed = urlparse(page_url.strip())
    if (
        parsed.scheme != "https"
        or parsed.hostname != "scrapbox.io"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.port not in {None, 443}
    ):
        raise ValueError("page URL origin must be https://scrapbox.io")
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) < 2:
        raise ValueError("page URL must include both project and page title")
    project = unquote(parts[0])
    title = unquote("/".join(parts[1:]))
    project_url = urlunparse(("https", "scrapbox.io", f"/{quote(project, safe='')}/", "", "", ""))
    return {
        "project": project,
        "title": title,
        "project_url": project_url,
        "page_url": page_url_for_title(project_url, title),
        "fragment": parsed.fragment,
    }


def quote_shell_arg(value: str) -> str:
    if value and all(character.isalnum() or character in "-._/:" for character in value):
        return value
    return "'" + value.replace("'", "'\"'\"'") + "'"


def recorded_project_url(project_metadata: dict[str, Any] | None, acquisition: dict[str, Any] | None) -> str:
    acquisition_url = str((acquisition or {}).get("project_url") or "")
    source_export = str((project_metadata or {}).get("source_export") or "")
    return acquisition_url or (source_export.removeprefix("cosense:") if source_export.startswith("cosense:") else "")


def project_url_mismatch_diagnostic(expected_url: str, actual_url: str) -> dict[str, Any] | None:
    if not expected_url or canonical_project_url(expected_url) == canonical_project_url(actual_url):
        return None
    return {
        "type": "project_url_mismatch",
        "severity": "warning",
        "message": "URL does not belong to the hosted project recorded for this namespace",
        "expected_project_url": canonical_project_url(expected_url),
        "actual_project_url": canonical_project_url(actual_url),
        "next_actions": [f"Use {expected_url} for this namespace, or select the local namespace for {actual_url}."],
    }


def sync_boundary_diagnostic(store: SQLiteStore, project_url: str) -> dict[str, Any] | None:
    project = store.project_metadata()
    source_type = store.metadata().get(f"project.{project['name']}.source_type") if project else None
    if source_type not in {None, "cosense"}:
        return {
            "type": "not_cosense_mirror",
            "severity": "warning",
            "message": "sync only updates Cosense-backed project namespaces",
            "source_type": source_type,
        }
    acquisition = store.project_acquisition_metadata()
    if acquisition is None or acquisition.get("coverage") == "full-list":
        expected_url = recorded_project_url(project, acquisition)
        return project_url_mismatch_diagnostic(expected_url, project_url)
    return {
        "type": "partial_acquisition_not_syncable",
        "severity": "warning",
        "message": "sync is for full hosted mirrors; partial acquisition namespaces should be refreshed by rerunning acquire with the same criteria",
        "coverage": acquisition.get("coverage") or None,
        "acquisition_mode": acquisition.get("mode"),
        "criteria_fingerprint": acquisition.get("criteria_fingerprint"),
        "next_actions": [
            "Rerun grasp acquire with the same --project and seed criteria to refresh this partial corpus.",
            "Use a full export import, or a full-list acquisition, for a namespace that should be maintained by grasp sync.",
        ],
    }


def changed_recent_metadata(
    client: CosenseClient,
    project_url: str,
    *,
    local_manifest: dict[str, dict[str, Any]],
    limit: int,
    batch_size: int,
    local_page_reader: Callable[[str], dict[str, Any] | None] | None = None,
    unseen_retry_ids: set[str] | None = None,
    verified_through: int | None = None,
) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None, int, bool]:
    """Scan hosted pages newest first and collect the ones that differ locally.

    Remove each listed ID from unseen_retry_ids before considering an early stop.
    The scan stops at an unchanged, unpinned page whose `updated` is at or below
    `verified_through`: every page at or below that point was compared by an earlier
    import or finished sync, and a page edited since then has a newer `updated`.
    Stopping at the first unchanged page instead misses an older change below a newer
    page that is already up to date (a run cut off by --limit, an interrupted full
    reconcile, a page edited while a full reconcile was reading). Known limit: a page
    edited after the last listing but within the same second as the point, and listed
    below an unchanged page of that second, is not reached. With no point (a store
    from before it was recorded) the scan keeps stopping at the first unchanged page.

    Returns (inspected, changed, stopped_at, interruption, newest listed `updated`,
    scan_finished). scan_finished is False when --limit cut the scan off before its
    stop point and the end of the hosted list.
    """
    inspected = 0
    skip = 0
    changed_by_key: dict[str, dict[str, Any]] = {}
    stopped_at: dict[str, Any] | None = None
    interruption: dict[str, Any] | None = None
    listed_updated_max = 0
    reached_end = False

    while inspected < limit:
        current_limit = min(batch_size, limit - inspected)
        try:
            result = client.list_pages(project_url, sort="updated", limit=current_limit, skip=skip)
            pages = result.get("pages") if isinstance(result, dict) else None
            if not isinstance(pages, list) or any(
                not isinstance(page, dict) or not isinstance(page.get("title"), str) or not page["title"]
                for page in pages
            ):
                raise CosenseCliError(
                    command=["listPages", project_url], error_class="inconsistent-manifest",
                    message="The hosted page list must include a pages array of titled entries.",
                )
            count = _int_or_none(result.get("count"))
            if not pages and count is not None and skip < count:
                raise CosenseCliError(
                    command=["listPages", project_url], error_class="inconsistent-manifest",
                    message=f"The hosted page list ended after {skip} entries but reported {count}.",
                )
        except CosenseCliError as error:
            interruption = {"stage": "manifest", "error_class": error.error_class,
                            "error": str(error)[:500], "url": project_url}
            break
        if not pages:
            reached_end = True
            break

        for page in pages:
            inspected += 1
            page_id = str(page.get("id") or "")
            if unseen_retry_ids is not None:
                unseen_retry_ids.discard(page_id)
            local_page = local_manifest.get(page_id) if page_id else None
            reasons = sync_change_reasons(page, local_page, local_page_reader=local_page_reader)
            pin = int(page.get("pin") or 0)
            remote_updated = parse_cosense_time(page.get("updated")) or 0
            listed_updated_max = max(listed_updated_max, remote_updated)

            if reasons:
                add_changed_metadata(changed_by_key, page, reasons=reasons, local_page=local_page)
                if inspected >= limit:
                    break
                continue

            at_or_below_point = verified_through is None or remote_updated <= verified_through
            if local_page is not None and pin <= 0 and not unseen_retry_ids and at_or_below_point:
                stopped_at = {
                    "id": page_id,
                    "title": page.get("title"),
                    "updated": page.get("updated"),
                }
                break

            if inspected >= limit:
                break

        if stopped_at is not None or inspected >= limit:
            break
        skip += len(pages)

    if interruption is None and not reached_end and stopped_at is None and inspected >= limit:
        # The last allowed page may also have been the last hosted page; ask once more.
        try:
            probe = client.list_pages(project_url, sort="updated", limit=1, skip=inspected)
            reached_end = not (probe.get("pages") if isinstance(probe, dict) else None)
        except CosenseCliError:
            reached_end = False

    scan_finished = interruption is None and (stopped_at is not None or reached_end)
    return inspected, list(changed_by_key.values()), stopped_at, interruption, listed_updated_max, scan_finished


def max_listed_updated(pages: list[dict[str, Any]]) -> int:
    return max([0, *((parse_cosense_time(page.get("updated")) or 0) for page in pages)])


def list_full_page_manifest(
    client: CosenseClient,
    project_url: str,
    *,
    batch_size: int,
    require_single_response: bool = False,
) -> dict[str, Any]:
    pages: list[dict[str, Any]] = []
    remote_count: int | None = None
    project_name: str | None = None
    seen_ids: set[str] = set()
    error: str | None = None
    error_class = "inconsistent-manifest"

    while True:
        result = client.list_pages(project_url, sort="updated", limit=batch_size, skip=len(pages))
        if not isinstance(result, dict) or not isinstance(result.get("pages"), list):
            error = "The hosted page list did not include a pages array."
            break
        project_name = project_name or result.get("projectName")
        if result.get("count") is not None:
            count = _int_or_none(str(result["count"]))
            if count is None or count < 0 or (remote_count is not None and count != remote_count):
                error = "The hosted page count was invalid or changed during pagination."
                break
            remote_count = count
        batch = result["pages"]
        pages.extend(batch)
        for page in batch:
            page_id = page.get("id") if isinstance(page, dict) else None
            if not isinstance(page_id, str) or not page_id.strip() or page_id in seen_ids:
                error = "The hosted page list contained a missing or repeated page ID."
                break
            seen_ids.add(page_id)
        if require_single_response and error is None and len(pages) != remote_count:
            # Offset pagination can repeatedly skip a live ID as pages move.
            # Only a counted, complete response from offset zero proves absence.
            error_class = "deletion-not-confirmed"
            error = "All deletions were deferred: one hosted response must include the total count and every page ID."
            if remote_count is not None and remote_count > batch_size:
                error += f" Retry with --full-reconcile --batch-size {remote_count} if the host permits it."
        if error or not batch or (remote_count is not None and len(pages) >= remote_count):
            break

    if error is None and remote_count is not None and len(pages) != remote_count:
        error = f"The hosted page list contained {len(pages)} entries but reported {remote_count}."
    interruption = None
    if error:
        interruption = {"stage": "manifest", "error_class": error_class, "error": error, "url": project_url}
    return {"pages": pages, "count": remote_count, "projectName": project_name, "interrupted": interruption}


def check_deletion_candidates(
    client: CosenseClient, project_url: str, candidates: list[str], *, batch_size: int,
) -> dict[str, Any] | None:
    # Recheck by ID just before deletion: a restored page may have a new title.
    try:
        manifest = list_full_page_manifest(client, project_url, batch_size=batch_size, require_single_response=True)
    except CosenseCliError as error:
        return {"stage": "manifest", "url": project_url, "error_class": error.error_class,
                "error": f"Could not confirm deletions: {str(error)[:500]}"}
    if manifest["interrupted"]:
        return manifest["interrupted"]
    reappeared = set(candidates).intersection(page["id"] for page in manifest["pages"])
    if reappeared:
        return {"stage": "manifest", "url": project_url, "error_class": "deletion-not-confirmed",
                "error": "Deletion candidates reappeared in the hosted page list. All deletions were deferred.",
                "page_ids": sorted(reappeared)}
    return None


def empty_manifest_reconcile() -> dict[str, Any]:
    return {
        "changed_metadata": [],
        "missing_local_pages": [],
        "renamed_pages": [],
        "deleted_pages": [],
        "tombstoned_pages": [],
    }


def reconcile_full_manifest(
    local_manifest: dict[str, dict[str, Any]],
    remote_pages: list[dict[str, Any]],
    *,
    local_page_reader: Callable[[str], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    changed_by_key: dict[str, dict[str, Any]] = {}
    remote_by_id: dict[str, dict[str, Any]] = {}
    missing_local_pages: list[dict[str, Any]] = []
    renamed_pages: list[dict[str, Any]] = []

    for page in remote_pages:
        page_id = str(page.get("id") or "")
        if not page_id:
            continue
        remote_by_id[page_id] = page
        local_page = local_manifest.get(page_id)
        reasons = sync_change_reasons(page, local_page, local_page_reader=local_page_reader)
        if local_page is None:
            missing_local_pages.append(sync_page_summary(page, local_page=local_page, reasons=["missing_local"]))
        if local_page is not None and "renamed" in reasons:
            renamed_pages.append(
                {
                    "id": page_id,
                    "old_title": local_page.get("title"),
                    "new_title": page.get("title"),
                    "updated": page.get("updated"),
                }
            )
        if reasons:
            add_changed_metadata(changed_by_key, page, reasons=reasons, local_page=local_page)

    deleted_pages = [
        {
            "id": page_id,
            "title": local_page.get("title"),
            "updated": local_page.get("updated"),
            "line_count": local_page.get("line_count"),
        }
        for page_id, local_page in local_manifest.items()
        if page_id not in remote_by_id
    ]

    return {
        "changed_metadata": list(changed_by_key.values()),
        "missing_local_pages": missing_local_pages,
        "renamed_pages": renamed_pages,
        "deleted_pages": deleted_pages,
        "tombstoned_pages": [],
    }


def sync_change_reasons(
    page: dict[str, Any],
    local_page: dict[str, Any] | None,
    *,
    local_page_reader: Callable[[str], dict[str, Any] | None] | None = None,
) -> list[str]:
    if local_page is None:
        return ["missing_local"]
    reasons: list[str] = []
    remote_updated = parse_cosense_time(page.get("updated"))
    local_updated = _int_or_none(local_page.get("updated"))
    if remote_updated is not None and (local_updated is None or local_updated < remote_updated):
        reasons.append("updated")
    remote_title = str(page.get("title") or "")
    local_title = str(local_page.get("title") or "")
    if remote_title and local_title and remote_title != local_title:
        reasons.append("renamed")
    remote_line_count = _int_or_none(page.get("linesCount"))
    local_line_count = _int_or_none(local_page.get("line_count"))
    if remote_line_count is not None and local_line_count is not None and remote_line_count != local_line_count:
        reasons.append("line_count_mismatch")
    descriptions = page.get("descriptions")
    if (
        not reasons and local_page_reader is not None
        and isinstance(descriptions, list) and descriptions
        and all(isinstance(description, str) for description in descriptions)
    ):
        local_payload = local_page_reader(str(local_page["id"]))
        if local_payload is not None and not descriptions_match_lines(descriptions, local_payload.get("lines") or []):
            reasons.append("descriptions_mismatch")
    return list(dict.fromkeys(reasons))


def descriptions_match_lines(descriptions: list[str], lines: list[dict[str, Any]]) -> bool:
    body: list[tuple[str, bool]] = []
    block_indent: int | None = None
    for line in lines[1:]:
        text = str(line.get("text", ""))
        stripped = text.lstrip()
        if not stripped:
            continue
        indent = len(text) - len(stripped)
        if block_indent is not None and indent <= block_indent:
            block_indent = None
        if block_indent is None and stripped.startswith(("code:", "table:")):
            block_indent = indent
            continue
        code_preview = block_indent is not None or stripped.startswith(("? ", "$ "))
        body.append((stripped.rstrip(), code_preview))

    summaries = [description.strip() for description in descriptions if description.strip()]
    if len(summaries) > len(body):
        return False
    for (text, code_preview), description in zip(body, summaries):
        if code_preview and description.startswith("`"):
            preview = description[1:].lstrip()
            candidates = (text, text.replace("`", r"\`"))
            if any((candidate + "`").startswith(preview) for candidate in candidates):
                continue
            # A truncated preview may still have a synthetic closing delimiter.
            # An escaped final backtick belongs to the content, so retain it.
            if preview.endswith("`"):
                prefix = preview[:-1]
                backslashes = len(prefix) - len(prefix.rstrip("\\"))
                if backslashes % 2 == 0 and any(candidate.startswith(prefix) for candidate in candidates):
                    continue
            return False
        if text.startswith("`") and description.startswith("`"):
            text = "`" + text[1:].lstrip()
            description = "`" + description[1:].lstrip()
        if not text.startswith(description):
            return False
    return True


def rename_link_sources(
    store: SQLiteStore,
    project: str,
    changed_metadata: list[dict[str, Any]],
    local_manifest: dict[str, dict[str, Any]],
    *,
    hosted_project: str,
    remote_pages: list[dict[str, Any]] | None,
    retry_source_ids: set[str],
) -> list[dict[str, Any]]:
    """Add the reason to listed changes and return sources found only by their links."""
    source_ids = set(retry_source_ids)
    for page in changed_metadata:
        if "renamed" in page["reasons"]:
            source_ids.update(store.cosense_rename_source_ids(
                project, str(page["id"]), page["local_title"], page["title"], hosted_project=hosted_project,
            ))
    if not source_ids:
        return []
    remote_by_id = {str(page["id"]): page for page in remote_pages or [] if page.get("id")}
    listed = {str(page["id"]): page for page in changed_metadata if page.get("id")}
    inferred = []
    for source_id in sorted(source_ids):
        if source_id in listed:
            listed[source_id]["reasons"].append("renamed_link_target")
            continue
        local = local_manifest.get(source_id)
        if local is None:
            continue
        if remote_pages is None:
            source = {**local, "linesCount": local["line_count"]}
        elif source_id in remote_by_id:
            source = remote_by_id[source_id]
        else:
            continue  # Full reconciliation will tombstone this source.
        inferred.append(sync_page_summary(source, reasons=["renamed_link_target"], local_page=local))
    return inferred


def add_changed_metadata(
    changed_by_key: dict[str, dict[str, Any]],
    page: dict[str, Any],
    *,
    reasons: list[str],
    local_page: dict[str, Any] | None,
) -> None:
    page_id = str(page.get("id") or "")
    key = page_id or normalize_title(str(page.get("title") or ""))
    if not key:
        return
    entry = changed_by_key.get(key)
    if entry is None:
        entry = sync_page_summary(page, local_page=local_page, reasons=[])
        changed_by_key[key] = entry
    existing = list(entry.get("reasons") or [])
    entry["reasons"] = list(dict.fromkeys([*existing, *reasons]))


def sync_page_summary(
    page: dict[str, Any],
    *,
    local_page: dict[str, Any] | None,
    reasons: list[str],
) -> dict[str, Any]:
    summary = {
        "id": page.get("id"),
        "title": page.get("title"),
        "updated": page.get("updated"),
        "pin": page.get("pin", 0),
        "linesCount": page.get("linesCount"),
        "linked": page.get("linked"),
        "views": page.get("views"),
        "reasons": reasons,
    }
    if local_page is not None:
        summary["local_title"] = local_page.get("title")
        summary["local_updated"] = local_page.get("updated")
        summary["local_line_count"] = local_page.get("line_count")
    return summary


def sync_result(
    *,
    project_url: str,
    dry_run: bool,
    full_reconcile: bool,
    inspected: int,
    changed_metadata: list[dict[str, Any]],
    updated: int,
    skipped_nonpersistent: list[dict[str, Any]],
    stopped_at: dict[str, Any] | None,
    manifest_count: int | None = None,
    missing_local_pages: list[dict[str, Any]] | None = None,
    renamed_pages: list[dict[str, Any]] | None = None,
    deleted_pages: list[dict[str, Any]] | None = None,
    tombstoned_pages: list[dict[str, Any]] | None = None,
    hosted_line_ids_seen: int = 0,
    diagnostic: dict[str, Any] | None = None,
    sync_allowed: bool = True,
    complete: bool = True,
    interrupted: dict[str, Any] | None = None,
    commit_every: int | None = None,
    fetch_order: str | None = None,
    retries: dict[str, Any] | None = None,
    verified_through: int | None = None,
) -> dict[str, Any]:
    missing_local_pages = missing_local_pages or []
    renamed_pages = renamed_pages or []
    deleted_pages = deleted_pages or []
    tombstoned_pages = tombstoned_pages or []
    return {
        "project_url": project_url,
        "mode": "full-reconcile" if full_reconcile else "recent",
        "dry_run": dry_run,
        "sync_allowed": sync_allowed,
        "complete": complete,
        "inspected": inspected,
        "manifest_count": manifest_count,
        "changed": len(changed_metadata),
        "updated": updated,
        "missing_local": len(missing_local_pages),
        "renamed": len(renamed_pages),
        "deleted": len(tombstoned_pages) if not dry_run else len(deleted_pages),
        "skipped_nonpersistent": skipped_nonpersistent,
        "stopped_at": stopped_at,
        "changed_pages": changed_metadata,
        "missing_local_pages": missing_local_pages,
        "renamed_pages": renamed_pages,
        "deleted_pages": deleted_pages,
        "tombstoned_pages": tombstoned_pages,
        "hosted_line_ids_seen": hosted_line_ids_seen,
        "commit_every": commit_every,
        "fetch_order": fetch_order,
        "interrupted": interrupted,
        "retries": retries,
        "verified_through": verified_through,
        "line_id_policy": line_id_policy(),
        "diagnostic": diagnostic,
    }


def line_id_policy() -> dict[str, Any]:
    return {
        "local_line_id": "grasp-managed",
        "local_line_id_source": "current page id plus line index",
        "hosted_line_id": "external_line_id",
        "hosted_line_id_persisted": True,
        "decision": "hosted lines[].id is external source metadata stored separately as lines.external_line_id and is never mixed into local lines.line_id",
    }


def count_hosted_line_ids(page: dict[str, Any]) -> int:
    return sum(1 for line in page.get("lines") or [] if isinstance(line, dict) and (line.get("id") or line.get("lineId")))


def acquire_from_cosense(
    store: SQLiteStore,
    project_url: str,
    *,
    client: CosenseClient | None = None,
    project: str | None = None,
    searches: list[str] | None = None,
    from_pages: list[str] | None = None,
    seed_titles: list[str] | None = None,
    filter_name: str | None = None,
    full_list: bool = False,
    depth: int = 1,
    limit: int = 100,
    batch_size: int = 100,
    sort: str = "updated",
) -> dict[str, Any]:
    client = client or CosenseCliClient()
    searches = searches or []
    from_pages = from_pages or []
    seed_titles = seed_titles or []
    if not searches and not from_pages and not seed_titles and not filter_name and not full_list:
        raise ValueError("acquire needs at least one seed: --search, --from-page, --seed-file, --filter, or --full-list")
    if depth < 0:
        raise ValueError("--depth must be >= 0")
    if limit <= 0:
        raise ValueError("--limit must be > 0")
    if batch_size <= 0:
        raise ValueError("--batch-size must be > 0")

    criteria = acquisition_criteria(
        project_url=project_url,
        searches=searches,
        from_pages=from_pages,
        seed_titles=seed_titles,
        filter_name=filter_name,
        full_list=full_list,
        depth=depth,
        limit=limit,
        batch_size=batch_size,
        sort=sort,
    )
    criteria_fingerprint = acquisition_criteria_fingerprint(criteria)
    modes: list[str] = []
    project_name = project
    remote_project_name: str | None = None
    remote_count: int | None = None
    candidate_entries: list[dict[str, Any]] = []
    search_results: list[dict[str, Any]] = []
    list_results: list[dict[str, Any]] = []

    for query in searches:
        modes.append("search")
        result = client.search_full_text(project_url, query)
        remote_project_name = remote_project_name or result.get("projectName")
        search_results.append(
            {
                "query": query,
                "count": result.get("count"),
                "returned": len(result.get("pages") or []),
            }
        )
        for page in result.get("pages") or []:
            title = page.get("title")
            if title:
                candidate_entries.append(candidate_entry(str(title), source="search", metadata=page))

    if full_list:
        modes.append("full-list")
        pages, remote_project_name, remote_count = _list_page_candidates(
            client,
            project_url,
            project_name=remote_project_name,
            sort=sort,
            limit=limit,
            batch_size=batch_size,
            filter_name=None,
        )
        candidate_entries.extend(pages)
        list_results.append(
            {
                "mode": "full-list",
                "count": remote_count,
                "returned": len(pages),
                "window": candidate_window(pages, sort=sort),
            }
        )

    if filter_name:
        modes.append("filter")
        pages, remote_project_name, filter_count = _list_page_candidates(
            client,
            project_url,
            project_name=remote_project_name,
            sort=sort,
            limit=limit,
            batch_size=batch_size,
            filter_name=filter_name,
        )
        candidate_entries.extend(pages)
        list_results.append(
            {
                "mode": "filter",
                "filter": filter_name,
                "count": filter_count,
                "returned": len(pages),
                "window": candidate_window(pages, sort=sort),
            }
        )

    if seed_titles:
        modes.append("seed-file")
        candidate_entries.extend(candidate_entry(title, source="seed-file") for title in seed_titles)

    fetched_pages: list[dict[str, Any]] = []
    fetched_norms: set[str] = set()
    skipped_nonpersistent: list[dict[str, Any]] = []
    failed_pages: list[dict[str, Any]] = []
    reused_pages: list[dict[str, Any]] = []

    remote_project_name = remote_project_name or project_name_from_url(project_url)
    project_name = project_name or f"{remote_project_name}:acquire"
    previous_acquisition = store.project_acquisition_metadata_by_name(project_name)
    same_criteria = previous_acquisition is not None and previous_acquisition.get("criteria_fingerprint") == criteria_fingerprint

    _fetch_candidate_entries(
        client,
        store,
        project_url,
        candidate_entries,
        project_name=project_name,
        previous_acquisition=previous_acquisition,
        same_criteria=same_criteria,
        fetched_pages=fetched_pages,
        fetched_norms=fetched_norms,
        skipped_nonpersistent=skipped_nonpersistent,
        failed_pages=failed_pages,
        reused_pages=reused_pages,
        limit=limit,
    )

    if from_pages:
        modes.append("from-page")
        _crawl_from_pages(
            client,
            project_url,
            from_pages,
            depth=depth,
            limit=limit,
            fetched_pages=fetched_pages,
            fetched_norms=fetched_norms,
            skipped_nonpersistent=skipped_nonpersistent,
            failed_pages=failed_pages,
        )

    display_name = remote_project_name if project is not None else project_name
    source_export = f"cosense:{project_url}"
    coverage = "full-list" if full_list and remote_count is not None and len(fetched_pages) >= remote_count else "partial"
    candidate_count = len(
        dict.fromkeys(
            normalize_title(str(value))
            for value in [
                *(entry.get("title") or entry.get("value") for entry in candidate_entries),
                *from_pages,
            ]
        )
    )
    remote_fetched = max(0, len(fetched_pages) - len(reused_pages))
    window = candidate_window(candidate_entries, sort=sort)
    diagnostic = acquire_diagnostic(
        candidate_count=candidate_count,
        fetched_count=len(fetched_pages),
        failed_pages=failed_pages,
        skipped_nonpersistent=skipped_nonpersistent,
    )
    acquisition_metadata = {
        "mode": "+".join(dict.fromkeys(modes)),
        "coverage": coverage,
        "acquired_at": int(time.time()),
        "project_url": project_url,
        "remote_project": remote_project_name,
        "criteria": criteria,
        "criteria_fingerprint": criteria_fingerprint,
        "same_criteria_as_previous": same_criteria,
        "searches": searches,
        "from_pages": from_pages,
        "seed_count": len(seed_titles),
        "seed_fingerprint": sequence_fingerprint(seed_titles),
        "filter": filter_name,
        "full_list": full_list,
        "depth": depth,
        "limit": limit,
        "batch_size": batch_size,
        "sort": sort,
        "remote_count": remote_count,
        "candidate_count": candidate_count,
        "candidate_window": window,
        "fetched": len(fetched_pages),
        "remote_fetched": remote_fetched,
        "reused": len(reused_pages),
        "skipped_nonpersistent": len(skipped_nonpersistent),
        "failed": len(failed_pages),
        "diagnostic_type": diagnostic.get("type") if diagnostic else None,
        "error_classes": diagnostic.get("error_classes") if diagnostic else {},
        "page_manifest": acquisition_page_manifest(fetched_pages),
    }
    store.replace_project_with_cosense_pages(
        project_name,
        fetched_pages,
        display_name=display_name,
        source_export=source_export,
        acquisition_metadata=acquisition_metadata,
    )
    stats = store.stats()
    return {
        "project_url": project_url,
        "project": project_name,
        "modes": list(dict.fromkeys(modes)),
        "coverage": coverage,
        "limit": limit,
        "depth": depth,
        "search_results": search_results,
        "list_results": list_results,
        "criteria_fingerprint": criteria_fingerprint,
        "candidate_window": window,
        "fetched": len(fetched_pages),
        "updated": remote_fetched,
        "remote_fetched": remote_fetched,
        "reused": len(reused_pages),
        "same_criteria_as_previous": same_criteria,
        "skipped_nonpersistent": skipped_nonpersistent,
        "failed_pages": failed_pages,
        "diagnostic": diagnostic,
        "pages": [
            {
                "id": page.get("id"),
                "title": page.get("title"),
                "updated": page.get("updated"),
                "reused": normalize_title(str(page.get("title", ""))) in {
                    str(item.get("normalized_title"))
                    for item in reused_pages
                },
            }
            for page in fetched_pages
        ],
        "stats": stats,
    }


def _list_page_candidates(
    client: CosenseClient,
    project_url: str,
    *,
    project_name: str | None,
    sort: str,
    limit: int,
    batch_size: int,
    filter_name: str | None,
) -> tuple[list[dict[str, Any]], str | None, int | None]:
    candidates: list[dict[str, Any]] = []
    remote_count: int | None = None
    skip = 0
    while len(candidates) < limit:
        current_limit = min(batch_size, limit - len(candidates))
        result = client.list_pages(
            project_url,
            sort=sort,
            limit=current_limit,
            skip=skip,
            filter_name=filter_name,
        )
        project_name = project_name or result.get("projectName")
        if remote_count is None and result.get("count") is not None:
            remote_count = int(result["count"])
        pages = result.get("pages") or []
        if not pages:
            break
        for page in pages:
            title = page.get("title")
            if title:
                candidates.append(candidate_entry(str(title), source="listPages", metadata=page))
                if len(candidates) >= limit:
                    break
        skip += len(pages)
    return candidates, project_name, remote_count


def _fetch_candidate_entries(
    client: CosenseClient,
    store: SQLiteStore,
    project_url: str,
    entries: list[dict[str, Any]],
    *,
    project_name: str,
    previous_acquisition: dict[str, Any] | None,
    same_criteria: bool,
    fetched_pages: list[dict[str, Any]],
    fetched_norms: set[str],
    skipped_nonpersistent: list[dict[str, Any]],
    failed_pages: list[dict[str, Any]],
    reused_pages: list[dict[str, Any]],
    limit: int,
) -> None:
    queued: set[str] = set()
    for entry in entries:
        if len(fetched_pages) >= limit:
            break
        value = str(entry.get("value") or entry.get("title") or "")
        queue_key = normalize_title(value)
        if queue_key in queued:
            continue
        queued.add(queue_key)
        reusable_page = reusable_candidate_page(
            store,
            project_name,
            entry,
            previous_acquisition=previous_acquisition,
            same_criteria=same_criteria,
        )
        if reusable_page is not None:
            norm = normalize_title(str(reusable_page.get("title", "")))
            if norm in fetched_norms:
                continue
            fetched_norms.add(norm)
            fetched_pages.append(reusable_page)
            reused_pages.append(
                {
                    "id": reusable_page.get("id"),
                    "title": reusable_page.get("title"),
                    "normalized_title": norm,
                    "updated": reusable_page.get("updated"),
                }
            )
            continue
        _fetch_one_page(
            client,
            project_url,
            value,
            fetched_pages=fetched_pages,
            fetched_norms=fetched_norms,
            skipped_nonpersistent=skipped_nonpersistent,
            failed_pages=failed_pages,
        )


def acquisition_criteria(
    *,
    project_url: str,
    searches: list[str],
    from_pages: list[str],
    seed_titles: list[str],
    filter_name: str | None,
    full_list: bool,
    depth: int,
    limit: int,
    batch_size: int,
    sort: str,
) -> dict[str, Any]:
    return {
        "project_url": canonical_project_url(project_url),
        "searches": list(searches),
        "from_pages": list(from_pages),
        "seed_titles": list(seed_titles),
        "filter": filter_name,
        "full_list": full_list,
        "depth": depth,
        "limit": limit,
        "batch_size": batch_size,
        "sort": sort,
    }


def acquisition_criteria_fingerprint(criteria: dict[str, Any]) -> str:
    return stable_json_fingerprint(criteria)


def sequence_fingerprint(values: list[str]) -> str:
    return stable_json_fingerprint(list(values))


def stable_json_fingerprint(value: Any) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def canonical_project_url(project_url: str) -> str:
    return project_url.rstrip("/") + "/"


def candidate_entry(value: str, *, source: str, metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    metadata = metadata or {}
    title = str(metadata.get("title") or value)
    updated = metadata.get("updated")
    return {
        "value": str(value),
        "source": source,
        "id": metadata.get("id"),
        "title": title,
        "normalized_title": normalize_title(title),
        "updated": updated,
        "updated_epoch": parse_cosense_time(updated),
        "pin": metadata.get("pin"),
    }


def candidate_window(entries: list[dict[str, Any]], *, sort: str) -> dict[str, Any]:
    source_counts: dict[str, int] = {}
    updated_entries = []
    for entry in entries:
        source = str(entry.get("source") or "unknown")
        source_counts[source] = source_counts.get(source, 0) + 1
        updated_epoch = entry.get("updated_epoch")
        if updated_epoch is not None:
            updated_entries.append(entry)

    updated_range: dict[str, Any] | None = None
    if updated_entries:
        newest = max(updated_entries, key=lambda entry: int(entry["updated_epoch"]))
        oldest = min(updated_entries, key=lambda entry: int(entry["updated_epoch"]))
        updated_range = {
            "newest_epoch": newest.get("updated_epoch"),
            "newest": newest.get("updated"),
            "newest_title": newest.get("title"),
            "oldest_epoch": oldest.get("updated_epoch"),
            "oldest": oldest.get("updated"),
            "oldest_title": oldest.get("title"),
        }

    return {
        "sort": sort,
        "candidate_count": len(entries),
        "candidates_with_updated": len(updated_entries),
        "source_counts": source_counts,
        "updated_range": updated_range,
    }


def reusable_candidate_page(
    store: SQLiteStore,
    project_name: str,
    entry: dict[str, Any],
    *,
    previous_acquisition: dict[str, Any] | None,
    same_criteria: bool,
) -> dict[str, Any] | None:
    if not same_criteria or previous_acquisition is None:
        return None
    updated_epoch = entry.get("updated_epoch")
    if updated_epoch is None:
        return None
    norm_title = str(entry.get("normalized_title") or normalize_title(str(entry.get("title") or entry.get("value") or "")))
    page_manifest = previous_acquisition.get("page_manifest")
    if not isinstance(page_manifest, dict):
        return None
    previous_page = page_manifest.get(norm_title)
    if not isinstance(previous_page, dict):
        return None
    if _int_or_none(previous_page.get("updated")) != int(updated_epoch):
        return None
    stored_page = store.cosense_page_dict_by_norm(project_name, norm_title)
    if stored_page is None:
        return None
    if parse_cosense_time(stored_page.get("updated")) != int(updated_epoch):
        return None
    return stored_page


def acquisition_page_manifest(pages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    manifest: dict[str, dict[str, Any]] = {}
    for page in pages:
        title = page.get("title")
        if not title:
            continue
        norm_title = normalize_title(str(title))
        manifest[norm_title] = {
            "id": page.get("id"),
            "title": title,
            "updated": parse_cosense_time(page.get("updated")),
        }
    return manifest


def _int_or_none(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def failed_page_entry(value: str, page_url: str, error: Exception) -> dict[str, Any]:
    if isinstance(error, CosenseCliError):
        entry: dict[str, Any] = {
            "title_or_url": value,
            "url": page_url,
            "error": str(error),
            "error_class": error.error_class,
        }
        if error.returncode is not None:
            entry["returncode"] = error.returncode
        stderr_line = first_nonempty_line(error.stderr)
        if stderr_line:
            entry["stderr"] = stderr_line
        return entry
    return {
        "title_or_url": value,
        "url": page_url,
        "error": str(error),
        "error_class": classify_exception(error),
    }


def acquire_diagnostic(
    *,
    candidate_count: int,
    fetched_count: int,
    failed_pages: list[dict[str, Any]],
    skipped_nonpersistent: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not failed_pages and not skipped_nonpersistent:
        return None

    error_classes = count_error_classes(failed_pages)
    if candidate_count > 0 and fetched_count == 0 and failed_pages:
        diagnostic_type = "all_failed"
        severity = "warning"
        message = "all candidate pages failed to fetch; acquired corpus is empty"
    elif candidate_count > 0 and fetched_count == 0 and skipped_nonpersistent:
        diagnostic_type = "no_persistent_pages"
        severity = "warning"
        message = "all fetched candidates were nonpersistent; acquired corpus is empty"
    elif skipped_nonpersistent and not failed_pages:
        diagnostic_type = "partial_nonpersistent"
        severity = "warning"
        message = "some candidate pages were nonpersistent and skipped"
    else:
        diagnostic_type = "partial_failures"
        severity = "warning"
        message = "some candidate pages failed to fetch"

    return {
        "type": diagnostic_type,
        "severity": severity,
        "message": message,
        "candidate_count": candidate_count,
        "fetched": fetched_count,
        "failed": len(failed_pages),
        "skipped_nonpersistent": len(skipped_nonpersistent),
        "error_classes": error_classes,
        "next_actions": acquire_next_actions(error_classes),
    }


def count_error_classes(failed_pages: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for page in failed_pages:
        error_class = str(page.get("error_class") or "unknown")
        counts[error_class] = counts.get(error_class, 0) + 1
    return counts


def acquire_next_actions(error_classes: dict[str, int]) -> list[str]:
    actions: list[str] = []
    if "command-not-found" in error_classes:
        actions.append("Install @helpfeel/cosense-cli or pass --cosense-command pointing to a working cosense wrapper.")
    if "command-env" in error_classes:
        actions.append("Ensure node is on PATH for the cosense CLI; a symlinked cosense binary can still fail if env cannot find node.")
    if "permission" in error_classes:
        actions.append("Check that the cosense CLI is logged in and that the hosted project/pages are readable.")
    if "page-not-found" in error_classes:
        actions.append("Check seed titles/URLs; some referenced pages may be moved, deleted, or inaccessible.")
    if "rate-limited" in error_classes:
        actions.append("Hosted Cosense rate-limited the fetch (HTTP 429); grasp already retries with exponential backoff, so remaining 429s mean the window stayed saturated. Retry after a longer cooldown or raise GRASP_COSENSE_MAX_RETRIES.")
    if "transient-server-error" in error_classes:
        actions.append("Hosted Cosense returned 5xx (502/503/504); grasp already retries these with exponential backoff, so remaining failures mean the outage outlasted the retry budget. Retry later or raise GRASP_COSENSE_MAX_RETRIES.")
    if not actions and error_classes:
        actions.append("Inspect failed_pages[].error and retry with a smaller seed file or known readable page.")
    return actions


def classify_exception(error: Exception) -> str:
    if isinstance(error, FileNotFoundError):
        return "command-not-found"
    return "unknown"


def classify_cosense_cli_failure(*, returncode: int, stderr: str, stdout: str) -> str:
    text = f"{stderr}\n{stdout}".casefold()
    if returncode == 127 or "env: node" in text or "node: no such file" in text or "node: command not found" in text:
        return "command-env"
    if "429" in text or "too many requests" in text or "rate limit" in text:
        return "rate-limited"
    if any(
        marker in text
        for marker in ("http 502", "http 503", "http 504", "bad gateway", "service unavailable", "gateway timeout")
    ):
        return "transient-server-error"
    if "forbidden" in text or "unauthorized" in text or "permission" in text or "login" in text or "not logged in" in text:
        return "permission"
    if "not found" in text or "404" in text:
        return "page-not-found"
    return "command-failed"


def first_nonempty_line(value: str) -> str:
    for line in value.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _crawl_from_pages(
    client: CosenseClient,
    project_url: str,
    seeds: list[str],
    *,
    depth: int,
    limit: int,
    fetched_pages: list[dict[str, Any]],
    fetched_norms: set[str],
    skipped_nonpersistent: list[dict[str, Any]],
    failed_pages: list[dict[str, Any]],
) -> None:
    queue: list[tuple[str, int]] = [(seed, 0) for seed in seeds]
    queued = {normalize_title(seed) for seed in seeds}
    while queue and len(fetched_pages) < limit:
        value, current_depth = queue.pop(0)
        page = _fetch_one_page(
            client,
            project_url,
            value,
            fetched_pages=fetched_pages,
            fetched_norms=fetched_norms,
            skipped_nonpersistent=skipped_nonpersistent,
            failed_pages=failed_pages,
        )
        if page is None or current_depth >= depth:
            continue
        for link in outgoing_titles_from_page(page):
            norm = normalize_title(link)
            if norm in fetched_norms or norm in queued:
                continue
            queued.add(norm)
            queue.append((link, current_depth + 1))


def _fetch_one_page(
    client: CosenseClient,
    project_url: str,
    value: str,
    *,
    fetched_pages: list[dict[str, Any]],
    fetched_norms: set[str],
    skipped_nonpersistent: list[dict[str, Any]],
    failed_pages: list[dict[str, Any]],
) -> dict[str, Any] | None:
    page_url = page_url_for_value(project_url, value)
    try:
        page = client.read_page(page_url)
    except Exception as error:  # cosense CLI/network failures should not abort the whole slice.
        failed_pages.append(failed_page_entry(value, page_url, error))
        return None

    title = page.get("title")
    if not title:
        failed_pages.append(
            {
                "title_or_url": value,
                "url": page_url,
                "error": "readPage result has no title",
                "error_class": "invalid-page",
            }
        )
        return None
    if not page.get("persistent", True):
        skipped_nonpersistent.append({"title": title, "url": page_url})
        return None

    norm = normalize_title(str(title))
    if norm in fetched_norms:
        return page
    fetched_norms.add(norm)
    fetched_pages.append(page)
    return page


def outgoing_titles_from_page(page: dict[str, Any]) -> list[str]:
    titles: list[str] = []
    seen: set[str] = set()
    for title in page.get("links") or []:
        norm = normalize_title(str(title))
        if norm and norm not in seen:
            seen.add(norm)
            titles.append(str(title))
    for line in page.get("lines") or []:
        text = str(line.get("text", ""))
        for title in parse_cosense_links(text):
            norm = normalize_title(title)
            if norm and norm not in seen:
                seen.add(norm)
                titles.append(title)
    return titles


def project_name_from_url(project_url: str) -> str:
    parsed = urlparse(project_url)
    parts = [part for part in parsed.path.split("/") if part]
    if parts:
        return unquote(parts[0])
    return "cosense"


def page_url_for_value(project_url: str, value: str) -> str:
    stripped = value.strip()
    if stripped.startswith("http://") or stripped.startswith("https://"):
        return stripped
    return page_url_for_title(project_url, stripped)


def page_url_for_title(project_url: str, title: str) -> str:
    return f"{project_url.rstrip('/')}/{quote(title, safe='')}"
