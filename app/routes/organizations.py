import os
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path

from flask import (
    Response,
    after_this_request,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)
from speedhive.exporters.export_lap_records import get_lap_records
from speedhive.ndjson import dumps_ndjson_record
from speedhive.utils.lap_analysis import safe_int

from app import client, storage
from app.db import (
    _delete_latest_dump_contents,
    _dump_root_for_org,
    _list_org_dumps,
    _prune_empty_dump_roots,
    _resolve_dump_dir_for_org,
    format_saved_at_display,
    save_org_dump,
)
from app.tasks import (
    MAX_ORG_EVENTS,
    _get_running_task_for_org,
    _get_task,
    _run_refresh_task,
    _update_task,
    claim_refresh_task,
    get_active_tasks_for_org,
)

DEFAULT_INCREMENTAL_BACKFILL_EVENTS = int(os.environ.get("SPEEDHIVE_INCREMENTAL_BACKFILL_EVENTS", "3"))


def org_add():
    lookup = None
    error = None
    org_id_input = ""
    if request.method == "POST":
        org_id_input = (request.form.get("org_id") or "").strip()
        if not org_id_input.isdigit():
            error = "Enter a numeric Speedhive organization ID."
        else:
            try:
                found = client.get_organization(int(org_id_input))
            except Exception as exc:
                found = None
                error = f"Speedhive lookup failed: {exc}"
            if found:
                lookup = {"id": int(org_id_input), "name": found.get("name") or f"Organization #{org_id_input}"}
            elif not error:
                error = f"No Speedhive organization found with ID {org_id_input}."
    return render_template("org_add.html", lookup=lookup, error=error, org_id_input=org_id_input)


def org_details(org_id):
    args = request.args.to_dict()
    args.pop("org_id", None)  # the path's org_id wins; passing both raised TypeError
    return redirect(url_for("index", org_id=org_id, **args))


def refresh_org(org_id):
    try:
        org_id_int = int(org_id)
    except Exception:
        return redirect(url_for("index", error="Invalid organization ID."))

    mode = (request.form.get("mode") or "incremental").strip().lower()
    if mode not in {"full", "incremental"}:
        mode = "incremental"
    backfill_events = max(
        0,
        min(
            safe_int(request.form.get("backfill_events"), DEFAULT_INCREMENTAL_BACKFILL_EVENTS),
            25,
        ),
    )

    if request.accept_mimetypes.accept_json and not request.accept_mimetypes.accept_html:
        return _start_refresh(org_id_int, mode, backfill_events)

    # No-JS fallback: the same claimed task, run inside the request.
    task_id, created = claim_refresh_task(org_id_int, mode)
    if not created:
        return redirect(url_for("org_details", org_id=org_id_int, notice="A sync is already running for this organization."))
    _run_refresh_task(task_id, org_id_int, mode, backfill_events)
    task = _get_task(task_id) or {}
    if task.get("status") == "error":
        return redirect(url_for("org_details", org_id=org_id_int, error=f"Refresh failed: {task.get('error')}"))
    summary = task.get("summary") or {}
    mode_label = "Full" if mode == "full" else "Incremental"
    notice = (
        f"{mode_label} refresh complete for org {org_id_int}: "
        f"{summary.get('refreshed_events', 0)} events updated, "
        f"{summary.get('refreshed_sessions', 0)} sessions updated, "
        f"{summary.get('new_events_detected', 0)} new events found. "
        f"Completed at {format_saved_at_display(summary.get('last_refresh_at'))}."
    )
    if task.get("warning"):
        notice += f" Note: {task['warning']}."
    return redirect(url_for("org_details", org_id=org_id_int, notice=notice))


def _start_refresh(org_id_int, mode, backfill_events):
    """Claim the org's sync slot and start the Data-page sync in the
    background; if any sync already holds it, report that one instead."""
    task_id, created = claim_refresh_task(org_id_int, mode)
    if not created:
        running = _get_task(task_id) or {}
        return jsonify({
            "task_id": task_id,
            "org_id": org_id_int,
            "mode": running.get("mode"),
            "already_running": True,
        })
    t = threading.Thread(
        target=_run_refresh_task,
        args=(task_id, org_id_int, mode, backfill_events),
        daemon=True,
    )
    t.start()
    return jsonify({"task_id": task_id, "org_id": org_id_int, "mode": mode})


def refresh_org_start(org_id):
    try:
        org_id_int = int(org_id)
    except Exception:
        return jsonify({"error": "Invalid organization ID"}), 400

    mode = (request.json.get("mode") if request.is_json else request.form.get("mode") or "incremental")
    mode = (mode or "incremental").strip().lower()
    if mode not in {"full", "incremental"}:
        mode = "incremental"
    backfill_events = max(
        0,
        min(
            safe_int(
                (request.json.get("backfill_events") if request.is_json else request.form.get("backfill_events")),
                DEFAULT_INCREMENTAL_BACKFILL_EVENTS,
            ),
            25,
        ),
    )

    return _start_refresh(org_id_int, mode, backfill_events)


def clear_org_cache_files(org_id: int):
    from app.tasks import DATA_ROOT
    
    legacy_cache_root = DATA_ROOT / "cache"
    dumps_root = DATA_ROOT / "saved_dumps"

    def _registered_org_ids() -> set[int]:
        return {
            safe_int(row.get("org_id"), None)
            for row in storage.list_organizations()
            if safe_int(row.get("org_id"), None) is not None
        }

    def _wipe_dir_contents(root: Path) -> None:
        if not root.exists():
            return
        for child in root.iterdir():
            try:
                if child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
                else:
                    child.unlink(missing_ok=True)
            except Exception:
                pass

    dump_dir = dumps_root / str(org_id)

    db_path = dumps_root / str(org_id) / f"laps_{org_id}.db"
    if db_path.exists():
        try:
            db_path.unlink()
        except Exception:
            pass

    if dump_dir.exists():
        try:
            shutil.rmtree(dump_dir, ignore_errors=True)
        except Exception:
            pass

    # Wipe task state and cached stats from database (org_stats is app-owned;
    # storage.delete_org doesn't know about it)
    try:
        with storage.connect() as conn:
            conn.execute("DELETE FROM background_tasks WHERE org_id = ?", (org_id,))
            conn.execute("DELETE FROM org_stats WHERE org_id = ?", (org_id,))
            conn.commit()
    except Exception:
        pass

    storage.delete_org(org_id)

    # The org's own folder: settings.json (with any API key overrides),
    # curated and rejected track records, the review queue, parse caches.
    _delete_org_files(org_id)

    # The database file itself stays even when no orgs remain: deleting it
    # left the -wal/-shm files behind, dropped the app-owned tables
    # (org_stats, background_tasks) and stranded every module still holding
    # the old storage object, so the next task failed until a restart.
    remaining_org_ids = _registered_org_ids()
    if not remaining_org_ids:
        _wipe_dir_contents(legacy_cache_root)
        _wipe_dir_contents(dumps_root)
        return
    _wipe_dir_contents(legacy_cache_root)


ORG_OVERRIDE_KEYS = (
    "RESEND_API_KEY", "NOTIFICATION_FROM_EMAIL", "NOTIFICATION_TO_EMAILS",
    "ANTHROPIC_API_KEY", "ANTHROPIC_MODEL",
)


def _delete_org_files(org_id: int) -> None:
    from speedhive.workflows.track_records import curation as track_records

    from app.tasks import TRACK_RECORDS_ROOT
    org_dir = TRACK_RECORDS_ROOT / str(org_id)
    # Under the org lock, so a curated edit can't land halfway through.
    with track_records.org_lock(track_records.paths_for_org(TRACK_RECORDS_ROOT, org_id)):
        shutil.rmtree(org_dir, ignore_errors=True)
    # Per-org overrides saved through Settings are also live in the environment.
    for key in ORG_OVERRIDE_KEYS:
        os.environ.pop(f"{key}_{org_id}", None)


# How long Remove waits for a running sync to stop before giving up.
REMOVE_WAIT_SECONDS = 10


def _wait_for_org_tasks(org_id: int, timeout: float) -> list:
    """Ask a running sync to stop and wait up to `timeout` seconds for every
    task of the org to finish. Returns the tasks still running."""
    import time
    for task in get_active_tasks_for_org(org_id):
        if task["task_type"] == "refresh_org" and task["status"] == "running":
            _update_task(task["task_id"], status="stopping", stop_requested=True)
    deadline = time.monotonic() + timeout
    while True:
        active = get_active_tasks_for_org(org_id)
        if not active or time.monotonic() >= deadline:
            return active
        time.sleep(0.25)


def clear_cache(org_id):
    try:
        org_id_int = int(org_id)
    except ValueError:
        return redirect(url_for("index", error="Invalid organization ID."))
    still_running = _wait_for_org_tasks(org_id_int, REMOVE_WAIT_SECONDS)
    if still_running:
        kinds = ", ".join(sorted({t["task_type"].replace("_", " ") for t in still_running}))
        return redirect(url_for(
            "org_operations", org_id=org_id_int,
            error=f"Not removed: a background task is still running for this organization ({kinds}). Try again when it finishes.",
        ))
    try:
        clear_org_cache_files(org_id_int)
        return redirect(url_for("index", notice="Organization and all of its local data removed."))
    except Exception as exc:
        return redirect(url_for("index", error=f"Failed to delete local data: {exc}"))


def _refresh_task(task_id):
    """The Data-page refresh task with this id, or None. Other task types
    (track records, stats recalc) have their own status routes."""
    task = _get_task(task_id)
    return task if task is not None and task.get("task_type") == "refresh_org" else None


def refresh_status(task_id):
    task = _refresh_task(task_id)
    if task is None:
        return jsonify({"error": "Task not found"}), 404
    task.pop("summary", None)
    return jsonify(task)


def refresh_stop(task_id):
    task = _refresh_task(task_id)
    if task is None:
        return jsonify({"error": "Task not found"}), 404
    # Only a running task can be stopped. Marking a finished one "stopping"
    # made it look running for ever, blocking every later refresh of the org.
    if task.get("status") != "running":
        return jsonify({"task_id": task_id, "stop_requested": False, "status": task.get("status")}), 409
    _update_task(task_id, status="stopping", stop_requested=True)
    return jsonify({"task_id": task_id, "stop_requested": True})


def save_local(org_id):
    try:
        org_id_int = int(org_id)
    except Exception:
        return redirect(url_for("index", error="Invalid organization ID."))
    try:
        max_events_val = request.form.get("max_events")
        max_events = max(1, min(safe_int(max_events_val, 25), MAX_ORG_EVENTS)) if max_events_val else 25
        summary = save_org_dump(org_id_int, force_refresh=False, max_events=max_events)
        notice = (
            f"Backup created: {summary['events_count']} events, "
            f"{summary['sessions_count']} sessions, {summary['laps_records_count']} lap-record blocks."
        )
        return redirect(url_for("org_details", org_id=org_id_int, notice=notice))
    except Exception as exc:
        return redirect(url_for("org_details", org_id=org_id_int, error=f"Backup failed: {exc}"))


def download_local_dump(org_id, dump_key: str = "latest"):
    try:
        org_id_int = int(org_id)
    except Exception:
        return redirect(url_for("index", error="Invalid organization ID."))
    
    dump_root = _dump_root_for_org(org_id_int)
    dump_dir = _resolve_dump_dir_for_org(org_id_int, dump_key)
    if dump_dir is None:
        return redirect(url_for("org_details", org_id=org_id_int, error="That backup no longer exists."))
    download_name = f"speedhive_org_{org_id_int}_dump.zip" if dump_key in (None, "", "latest") else f"speedhive_org_{org_id_int}_{dump_key}.zip"

    if not dump_dir.exists():
        return redirect(url_for("org_details", org_id=org_id_int, error="No backup found. Create one under Settings > Data first."))

    tmp = tempfile.NamedTemporaryFile(prefix=f"speedhive_org_{org_id_int}_", suffix=".zip", delete=False)
    tmp_path = Path(tmp.name)
    tmp.close()
    with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in dump_dir.rglob("*"):
            if path.is_file() and (dump_dir != dump_root or "history" not in path.relative_to(dump_dir).parts):
                zf.write(path, arcname=str(path.relative_to(dump_dir.parent)))

    @after_this_request
    def cleanup(response):
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        return response

    return send_file(
        str(tmp_path),
        as_attachment=True,
        download_name=download_name,
        mimetype="application/zip",
    )


def delete_local_dump(org_id, dump_key: str = "latest"):
    try:
        org_id_int = int(org_id)
    except Exception:
        return redirect(url_for("index", error="Invalid organization ID."))

    dump_dir = _resolve_dump_dir_for_org(org_id_int, dump_key)
    if dump_dir is None:
        return redirect(url_for("org_details", org_id=org_id_int, error="That backup no longer exists."))
    if not dump_dir.exists():
        return redirect(url_for("org_details", org_id=org_id_int, error="No backup found to delete."))

    if dump_key in (None, "", "latest"):
        _delete_latest_dump_contents(org_id_int)
    else:
        shutil.rmtree(dump_dir, ignore_errors=True)

    _prune_empty_dump_roots(org_id_int)
    return redirect(url_for("org_operations", org_id=org_id_int, notice="Backup deleted."))


def upload_local_dump(org_id):
    try:
        org_id_int = int(org_id)
    except Exception:
        return redirect(url_for("index", error="Invalid organization ID."))

    if "file" not in request.files:
        return redirect(url_for("org_operations", org_id=org_id_int, error="No file part in request."))
    file = request.files["file"]
    if file.filename == "":
        return redirect(url_for("org_operations", org_id=org_id_int, error="No file selected for upload."))

    if not file.filename.lower().endswith(".zip"):
        return redirect(url_for("org_operations", org_id=org_id_int, error="Invalid file format. Please upload a ZIP archive."))

    import shutil
    import tempfile

    from speedhive.workflows.import_sqlite_dump import import_dump_to_storage

    staging_dir = Path(tempfile.mkdtemp(prefix=f"speedhive_import_{org_id_int}_"))
    try:
        # Save ZIP file
        zip_path = staging_dir / "uploaded.zip"
        file.save(zip_path)

        # Unzip, refusing archives that would expand past the cap (a small
        # ZIP can hold gigabytes of zeros).
        from app import MAX_UNZIPPED_BYTES
        with zipfile.ZipFile(zip_path, "r") as zf:
            if sum(info.file_size for info in zf.infolist()) > MAX_UNZIPPED_BYTES:
                limit_mb = MAX_UNZIPPED_BYTES // (1024 * 1024)
                return redirect(url_for("org_operations", org_id=org_id_int, error=f"This backup unpacks to more than {limit_mb} MB, which is over the limit."))
            zf.extractall(staging_dir)

        # Find where events.ndjson or events.ndjson.gz is
        events_file = None
        for p in staging_dir.rglob("events.ndjson*"):
            if p.is_file():
                events_file = p
                break

        if not events_file:
            return redirect(url_for("org_operations", org_id=org_id_int, error="This doesn't look like a backup file — use a ZIP created by the Create backup button."))

        source_dir = events_file.parent
        target_org_dir = staging_dir / str(org_id_int)
        if source_dir != target_org_dir:
            target_org_dir.mkdir(parents=True, exist_ok=True)
            for f in source_dir.glob("*.ndjson*"):
                if f.is_file():
                    shutil.move(str(f), str(target_org_dir / f.name))

        # Perform the import
        summary = import_dump_to_storage(org=org_id_int, dump_dir=staging_dir, storage=storage)

        # Imported data changes the stats; refresh the primary views in the
        # background (other variants update on their next visit)
        from app.tasks import trigger_stats_recalc
        trigger_stats_recalc(org_id_int, scope="primary")

        notice = (
            f"Backup restored: "
            f"{summary.get('events', 0)} events, "
            f"{summary.get('sessions', 0)} sessions, "
            f"{summary.get('results', 0)} results, "
            f"{summary.get('laps', 0)} laps, "
            f"{summary.get('announcements', 0)} announcements. Stats are recalculating in the background."
        )
        return redirect(url_for("org_operations", org_id=org_id_int, notice=notice))
    except Exception as exc:
        return redirect(url_for("org_operations", org_id=org_id_int, error=f"Import failed: {exc}"))
    finally:
        shutil.rmtree(staging_dir, ignore_errors=True)


def export_org_lap_records(org_id):
    try:
        org_id_int = int(org_id)
    except Exception:
        return redirect(url_for("index", error="Invalid organization ID."))

    max_events = max(1, min(safe_int(request.args.get("max_events"), 25), MAX_ORG_EVENTS))

    def generate():
        for record in get_lap_records(storage, org_id_int, max_events):
            yield dumps_ndjson_record(record) + "\n"

    return Response(generate(), mimetype="application/x-ndjson")


def org_operations(org_id):
    try:
        org_id_int = int(org_id)
    except Exception:
        return redirect(url_for("index", error="Invalid organization ID."))

    from app.db import get_org_view, read_events_from_store, read_org_refresh_state
    org_view = get_org_view(org_id_int)
    org_refresh_state = read_org_refresh_state(org_id_int)
    # Events the last sync could not fetch (the library keeps them in the
    # raw refresh state; the status summary above leaves them out).
    raw_state = storage.get_refresh_state(org_id_int).payload
    raw_state = raw_state if isinstance(raw_state, dict) else {}
    sync_failures = {
        "failed": raw_state.get("failed_event_ids") or {},
        "abandoned": raw_state.get("abandoned_event_ids") or [],
    }
    _events_data, events_meta = read_events_from_store(org_id_int)
    cache_status = events_meta
    dumps_list = _list_org_dumps(org_id_int)

    from app.routes.stats import stats_freshness
    from app.tasks import (
        _get_running_recalc_stats_task_for_org,
        _get_running_track_records_task_for_org,
    )
    running_task = _get_running_task_for_org(org_id_int)
    running_task_id = running_task["task_id"] if running_task else None
    running_track_records_task = _get_running_track_records_task_for_org(org_id_int)
    running_track_records_task_id = running_track_records_task["task_id"] if running_track_records_task else None
    running_recalc_stats_task = _get_running_recalc_stats_task_for_org(org_id_int)
    running_recalc_stats_task_id = running_recalc_stats_task["task_id"] if running_recalc_stats_task else None

    return render_template(
        "org_operations.html",
        org=org_view,
        org_id=org_id_int,
        org_name=org_view.get("name"),
        org_refresh_state=org_refresh_state,
        sync_failures=sync_failures,
        dumps=dumps_list,
        dump_history=dumps_list,
        incremental_backfill_events=DEFAULT_INCREMENTAL_BACKFILL_EVENTS,
        active_tab="settings",
        active_settings_tab="data",
        cache_status=cache_status,
        running_task_id=running_task_id,
        running_track_records_task_id=running_track_records_task_id,
        running_recalc_stats_task_id=running_recalc_stats_task_id,
        stats_freshness=stats_freshness(org_id_int),
        notice=request.args.get("notice"),
        error=request.args.get("error"),
    )


def register_routes(app):
    app.add_url_rule("/organizations/add", "org_add", org_add, methods=["GET", "POST"])
    app.add_url_rule("/org/<org_id>", "org_details", org_details)
    app.add_url_rule("/org/<org_id>/refresh", "refresh_org", refresh_org, methods=["POST"])
    app.add_url_rule("/org/<org_id>/refresh/start", "refresh_org_start", refresh_org_start, methods=["POST"])
    app.add_url_rule("/org/<org_id>/clear-cache", "clear_cache", clear_cache, methods=["POST"])
    app.add_url_rule("/refresh/status/<task_id>", "refresh_status", refresh_status)
    app.add_url_rule("/refresh/stop/<task_id>", "refresh_stop", refresh_stop, methods=["POST"])
    app.add_url_rule("/org/<org_id>/dumps", "save_local", save_local, methods=["POST"])
    app.add_url_rule("/org/<org_id>/dumps/import", "upload_local_dump", upload_local_dump, methods=["POST"])
    app.add_url_rule("/org/<org_id>/dumps/latest.zip", "download_local_dump", download_local_dump)
    app.add_url_rule("/org/<org_id>/dumps/<dump_key>.zip", "download_local_dump", download_local_dump)
    app.add_url_rule("/org/<org_id>/dumps/<dump_key>/delete", "delete_local_dump", delete_local_dump, methods=["POST"])
    app.add_url_rule("/org/<org_id>/dumps/delete", "delete_local_dump", delete_local_dump, methods=["POST"])
    app.add_url_rule("/org/<org_id>/export-lap-records.ndjson", "export_org_lap_records", export_org_lap_records)
    app.add_url_rule("/org/<org_id>/operations", "org_operations", org_operations)
