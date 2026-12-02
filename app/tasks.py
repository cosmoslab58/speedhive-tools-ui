import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any

from app.utils import iso_utc, utc_now

# Paths and Constants
APP_ROOT = Path(__file__).resolve().parent.parent
DATA_ROOT = Path(
    os.environ.get("SPEEDHIVE_DATA_DIR") or
    (APP_ROOT / "data")
)
TRACK_RECORDS_ROOT = DATA_ROOT / "orgs"
# An empty value (a blank line in an env file) means "use the default", not int("").
MAX_ORG_EVENTS = int(os.environ.get("SPEEDHIVE_MAX_ORG_EVENTS") or "150")

# Serializes every read-modify-write of background_tasks rows in this process
# (production runs one gunicorn worker, so this is the whole app).
_tasks_lock = threading.Lock()

ACTIVE_STATUSES = ("running", "stopping")
_TASK_COLUMNS = ("task_id", "org_id", "task_type", "status", "started_at", "finished_at")

# Kinds of track_records task (stored in the payload's "kind"): "sync" pulls
# from Speedhive then scans (the public CI endpoint), "scan" only diffs the cache.
SYNC_BLOCKERS = {"refresh_org": None, "track_records": "sync"}


def _row_to_task(row) -> dict[str, Any]:
    task = {
        "task_id": row["task_id"],
        "org_id": row["org_id"],
        "task_type": row["task_type"],
        "status": row["status"],
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }
    if row["payload"]:
        try:
            task.update(json.loads(row["payload"]))
        except Exception:
            pass
    return task


def _fetch_task(task_id: str) -> dict[str, Any] | None:
    """Read a task row. Caller must already hold _tasks_lock."""
    from app import storage
    with storage.connect() as conn:
        row = conn.execute(
            "SELECT task_id, org_id, task_type, status, payload, started_at, finished_at "
            "FROM background_tasks WHERE task_id = ?",
            (task_id,)
        ).fetchone()
        return _row_to_task(row) if row else None


def _active_tasks_locked(org_id: int) -> list[dict[str, Any]]:
    """Every running/stopping task for the org. Caller holds _tasks_lock."""
    from app import storage
    with storage.connect() as conn:
        rows = conn.execute(
            "SELECT task_id, org_id, task_type, status, payload, started_at, finished_at "
            "FROM background_tasks WHERE org_id = ? AND status IN ('running', 'stopping') "
            "ORDER BY started_at",
            (org_id,)
        ).fetchall()
    return [_row_to_task(row) for row in rows]


def _insert_task_locked(org_id: int, task_type: str, payload: dict[str, Any]) -> str:
    from app import storage
    task_id = str(uuid.uuid4())
    with storage.connect() as conn:
        conn.execute(
            "INSERT INTO background_tasks (task_id, org_id, task_type, status, payload, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (task_id, org_id, task_type, "running", json.dumps(payload), iso_utc(utc_now()), None)
        )
        conn.commit()
    return task_id


def _update_task_locked(task_id: str, **kwargs) -> dict[str, Any] | None:
    """Merge kwargs into the task row and return the updated task. Caller holds _tasks_lock."""
    from app import storage
    task = _fetch_task(task_id)
    if not task:
        return None
    kwargs.pop("task_id", None)
    task.update(kwargs)
    payload = {k: v for k, v in task.items() if k not in _TASK_COLUMNS}
    with storage.connect() as conn:
        conn.execute(
            "UPDATE background_tasks SET org_id = ?, task_type = ?, status = ?, payload = ?, started_at = ?, finished_at = ? "
            "WHERE task_id = ?",
            (task["org_id"], task["task_type"], task["status"], json.dumps(payload, ensure_ascii=False),
             task["started_at"], task["finished_at"], task_id)
        )
        conn.commit()
    return task


def _claim_task(org_id: int, task_type: str, payload: dict[str, Any], blockers: dict[str, str | None]):
    """Atomically start a task unless a blocking one is active for the org.

    blockers maps task_type -> required payload "kind" (None = any kind).
    Returns (task_id, created): the new task's id, or the blocking task's id
    with created=False. Check and insert happen under one lock, so two
    simultaneous requests can never both start one.
    """
    with _tasks_lock:
        for task in _active_tasks_locked(org_id):
            if task["task_type"] in blockers:
                kind = blockers[task["task_type"]]
                if kind is None or task.get("kind") == kind:
                    return task["task_id"], False
        return _insert_task_locked(org_id, task_type, payload), True


def _get_task(task_id: str) -> dict[str, Any] | None:
    with _tasks_lock:
        return _fetch_task(task_id)


def _update_task(task_id: str, **kwargs) -> None:
    with _tasks_lock:
        _update_task_locked(task_id, **kwargs)


def _finish_task(task_id: str, **kwargs) -> dict[str, Any] | None:
    """Write a task's final state and read its rerun flag in one locked step,
    so a rerun requested at any moment before this is seen, and one requested
    after it starts a fresh task instead."""
    kwargs.setdefault("finished_at", iso_utc(utc_now()))
    with _tasks_lock:
        return _update_task_locked(task_id, **kwargs)


def _is_stop_requested(task_id: str) -> bool:
    task = _get_task(task_id)
    return task is not None and task.get("status") == "stopping"


def _get_running_task_of_type(org_id: int, task_type: str) -> dict[str, Any] | None:
    with _tasks_lock:
        for task in _active_tasks_locked(org_id):
            if task["task_type"] == task_type:
                return task
    return None


def _get_running_task_for_org(org_id: int) -> dict[str, Any] | None:
    return _get_running_task_of_type(org_id, "refresh_org")


def _get_running_track_records_task_for_org(org_id: int) -> dict[str, Any] | None:
    return _get_running_task_of_type(org_id, "track_records")


def _get_running_recalc_stats_task_for_org(org_id: int) -> dict[str, Any] | None:
    return _get_running_task_of_type(org_id, "recalc_stats")


def get_active_tasks_for_org(org_id: int) -> list[dict[str, Any]]:
    with _tasks_lock:
        return _active_tasks_locked(org_id)


# -- claims --------------------------------------------------------------------

def claim_refresh_task(org_id: int, mode: str):
    """The Data-page sync. Never alongside another sync for the org."""
    payload = {
        "mode": mode,
        "phase": "Starting refresh...",
        "current_item": "",
        "sessions_done": 0,
        "sessions_total": 0,
        "error": None,
    }
    return _claim_task(org_id, "refresh_org", payload, SYNC_BLOCKERS)


def claim_track_records_sync_task(org_id: int):
    """The public CI sync (Speedhive refresh, then scan). Blocked by any other
    sync, and by a running scan (both rewrite the review queue)."""
    payload = {"kind": "sync", "phase": "Starting", "error": None, "result": None}
    return _claim_task(org_id, "track_records", payload, {"refresh_org": None, "track_records": None})


def claim_track_records_scan_task(org_id: int):
    """A local scan. One track_records task per org at a time."""
    payload = {"kind": "scan", "phase": "Starting", "error": None, "result": None}
    return _claim_task(org_id, "track_records", payload, {"track_records": None})


def _new_task(org_id: int, mode: str) -> str:
    """Insert a refresh task unconditionally (tests; routes use claim_refresh_task)."""
    with _tasks_lock:
        return _insert_task_locked(org_id, "refresh_org", {
            "mode": mode, "phase": "Starting refresh...", "current_item": "",
            "sessions_done": 0, "sessions_total": 0, "error": None,
        })


def _new_track_records_task(org_id: int, kind: str = "scan") -> str:
    with _tasks_lock:
        return _insert_task_locked(org_id, "track_records", {"kind": kind, "phase": "Starting", "error": None, "result": None})


def _get_track_records_task(org_id: int, task_id: str) -> dict[str, Any] | None:
    """The task, only if it is a track_records task of this org."""
    task = _get_task(task_id)
    if task is None or task.get("org_id") != org_id or task.get("task_type") != "track_records":
        return None
    return task


def _update_track_records_task(org_id: int, task_id: str, **kwargs) -> None:
    _update_task(task_id, **kwargs)


# -- track records -----------------------------------------------------------

def _notify_after_scan(task_id: str, org_id: int, scan_result: dict) -> None:
    """Email about new review-queue entries and record the outcome on the
    task, so a failed send shows on the History page instead of only in logs."""
    from app.notifications import _auto_notify_for_org
    if scan_result.get("candidates_found", 0) <= 0:
        return
    _update_task(task_id, notify=_auto_notify_for_org(org_id))


def _after_track_records_task(task_id: str, org_id: int, **final) -> None:
    task = _finish_task(task_id, **final)
    if task and task.get("rerun_requested"):
        _trigger_track_records_rescan(org_id)


def _run_track_records_sync_task(task_id: str, org_id: int, full: bool, force: bool) -> None:
    from speedhive.settings import get_bulk_parser_for_org
    from speedhive.workflows.track_records import curation as track_records

    from app import client, storage

    def report(phase):
        _update_task(task_id, phase=phase)

    try:
        outcome = track_records.refresh_and_scan(
            org_id,
            client,
            storage,
            TRACK_RECORDS_ROOT,
            mode="full" if full else "incremental",
            force=force,
            max_events=MAX_ORG_EVENTS,
            recent_backfill_events=20,
            cleanup_on_full=True,
            progress_cb=report,
            bulk_parser=get_bulk_parser_for_org(org_id),
        )
        scan_result = outcome["scan"]
        _update_task(task_id, result=scan_result)
        _notify_after_scan(task_id, org_id, scan_result)
        _after_track_records_task(task_id, org_id, status="done")

        # This path (the public CI sync endpoint) can pull new race data just
        # like the Data-page sync, so it must keep the primary stats views
        # fresh too -- but only when it actually refreshed something.
        if outcome.get("refresh_ran") and _refresh_changed_data(outcome.get("refresh") or {}):
            trigger_stats_recalc(org_id, scope="primary")

    except Exception as exc:
        _after_track_records_task(task_id, org_id, status="error", error=str(exc))


def _trigger_track_records_rescan(org_id: int) -> str | None:
    """Fire-and-forget local rescan, used to keep the Review Queue self-consistent
    after anything that changes the curated list or the synced cache (a Speedhive
    sync completing, curated add/delete/import/approve, a restore). If a
    track-records task is already running for this org, a follow-up scan is
    flagged on it and runs when it finishes (its scan may have read the old
    data); returns None in that case.
    """
    with _tasks_lock:
        for task in _active_tasks_locked(org_id):
            if task["task_type"] == "track_records":
                _update_task_locked(task["task_id"], rerun_requested=True)
                return None
        task_id = _insert_task_locked(org_id, "track_records", {"kind": "scan", "phase": "Starting", "error": None, "result": None})
    t = threading.Thread(target=_run_track_records_scan_only_task, args=(task_id, org_id), daemon=True)
    t.start()
    return task_id


def _run_track_records_scan_only_task(task_id: str, org_id: int) -> None:
    """Diff the already-synced cache against the curated list. Never contacts
    Speedhive -- callers are responsible for syncing first (see _run_refresh_task).
    """
    from speedhive.settings import get_bulk_parser_for_org
    from speedhive.workflows.track_records import curation as track_records

    from app import storage

    def report(phase):
        _update_task(task_id, phase=phase)

    try:
        scan_result = track_records.run_sync_and_diff(
            org_id, storage, TRACK_RECORDS_ROOT, progress_cb=report, bulk_parser=get_bulk_parser_for_org(org_id)
        )
        _update_task(task_id, result=scan_result)
        _notify_after_scan(task_id, org_id, scan_result)
        _after_track_records_task(task_id, org_id, status="done")
    except Exception as exc:
        _after_track_records_task(task_id, org_id, status="error", error=str(exc))


# -- stats recalc --------------------------------------------------------------

def _new_recalc_stats_task(org_id: int, scope: str = "primary") -> str:
    with _tasks_lock:
        return _insert_task_locked(org_id, "recalc_stats", {"phase": "Starting", "scope": scope, "error": None, "result": None})


def _run_recalc_stats_task(task_id: str, org_id: int, scope: str = "primary") -> None:
    """Recompute cached stats views for the org in a background thread
    (scope: "primary" = just the default views, "all" = every cached
    variant, with pruning). Purely local -- never contacts Speedhive."""
    import logging

    from app.routes.stats import _recalc_all_stats_for_org

    logger = logging.getLogger(__name__)

    def report(phase, done, total):
        _update_task(task_id, phase=phase, sessions_done=done, sessions_total=total)

    try:
        recalculated, failures, pruned = _recalc_all_stats_for_org(org_id, scope=scope, progress_cb=report, logger=logger)
        result = {"recalculated": recalculated, "failures": failures, "pruned": pruned, "scope": scope}
        if failures:
            final = {
                "status": "error",
                "phase": "Finished with errors",
                "result": result,
                "error": f"Recalculated {recalculated} stats views; {len(failures)} failed: {', '.join(failures)}",
            }
        else:
            final = {"status": "done", "phase": "Complete", "result": result}
    except Exception as exc:
        final = {"status": "error", "phase": "Error", "error": str(exc)}

    # Finishing and reading the rerun flag happen in one locked step (see
    # trigger_stats_recalc), so a request for newer data is never dropped.
    task = _finish_task(task_id, **final)
    if task and task.get("rerun_requested"):
        trigger_stats_recalc(org_id, scope=task.get("rerun_scope") or "primary")


def trigger_stats_recalc(org_id: int, scope: str = "primary") -> str | None:
    """Fire-and-forget stats recalculation, used after anything that changes
    the synced data (sync completing, backup restore, the public CI sync)
    and by the Settings > Data button (scope="all"). Recalc is expensive, so
    it never runs on page views and never doubles up: if one is already
    running for this org, a follow-up is flagged on the running task (the
    widest requested scope wins) and started when it finishes; returns None
    in that case."""
    with _tasks_lock:
        for task in _active_tasks_locked(org_id):
            if task["task_type"] == "recalc_stats":
                widest = "all" if scope == "all" or task.get("rerun_scope") == "all" else "primary"
                _update_task_locked(task["task_id"], rerun_requested=True, rerun_scope=widest)
                return None
        task_id = _insert_task_locked(org_id, "recalc_stats", {"phase": "Starting", "scope": scope, "error": None, "result": None})
    t = threading.Thread(target=_run_recalc_stats_task, args=(task_id, org_id, scope), daemon=True)
    t.start()
    return task_id


# -- Data-page sync ------------------------------------------------------------

def _refresh_changed_data(state: dict) -> bool:
    return bool(
        state.get("refreshed_events") or state.get("refreshed_sessions")
        or state.get("removed_event_dirs") or state.get("removed_session_dirs")
    )


# Large per-id lists from the refresh state that the task summary leaves out.
_SUMMARY_OMIT = ("cached_event_ids", "cached_session_ids", "fetched_event_ids")


def _run_refresh_task(task_id: str, org_id: int, mode: str, backfill_events: int) -> None:
    """Run the org refresh (the library's refresh_org_cache) with progress
    and stop wired to the task row, then rescan track records and, when the
    sync changed data, recalculate the primary stats views."""
    from speedhive.workflows.refresh_org_cache import refresh_org_cache

    from app import client, storage

    def progress(phase, **fields):
        _update_task(task_id, phase=phase, **fields)

    try:
        state = refresh_org_cache(
            client,
            org_id,
            mode,
            max_events=MAX_ORG_EVENTS,
            recent_backfill_events=backfill_events if mode == "incremental" else 0,
            cleanup_on_full=True,
            storage=storage,
            progress=progress,
            should_stop=lambda: _is_stop_requested(task_id),
        )
    except Exception as exc:
        _finish_task(task_id, status="error", phase="Error", current_item=str(exc), error=str(exc))
        return

    summary = {k: v for k, v in state.items() if k not in _SUMMARY_OMIT}
    failed = state.get("failed_event_ids") or {}
    abandoned = state.get("abandoned_event_ids") or []
    notes = []
    if failed:
        notes.append(f"{len(failed)} event(s) failed and will be retried next sync")
    if abandoned:
        notes.append(f"{len(abandoned)} event(s) gave up after repeated failures")
    if state.get("stopped"):
        phase = "Stopped (what was fetched is saved)"
        status = "stopped"
    else:
        phase = "Complete" + (f": {'; '.join(notes)}" if notes else "")
        status = "done"
    _finish_task(
        task_id,
        status=status,
        phase=phase,
        current_item="",
        summary=summary,
        warning="; ".join(notes) or None,
    )

    if status == "stopped":
        # Stopped on purpose (by the user, or by an org removal): no follow-up
        # scan or recalc, which could otherwise recreate a removed org's data.
        return
    _trigger_track_records_rescan(org_id)
    # Stats recalc is expensive, so only re-run it when this sync actually
    # touched data; a no-op sync leaves the caches (and their freshness) alone.
    if _refresh_changed_data(state):
        trigger_stats_recalc(org_id, scope="primary")
