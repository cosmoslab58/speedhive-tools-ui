import json
from collections import defaultdict
from datetime import UTC

from flask import current_app, redirect, render_template, request, url_for
from speedhive.settings import get_stats_min_laps, read_org_settings
from speedhive.utils.lap_analysis import first_non_empty

from app import storage
from app.db import get_org_view, read_events_from_store
from app.driver_stats import (
    MIN_STARTS_FOR_RATES,
    MOST_IMPROVED_VERSION,
    WINS_PODIUMS_VERSION,
    build_driver_directory,
    class_best_lap_rankings,
    class_key,
    consistency_trend,
    directory_is_current,
    directory_table_rows,
    find_directory_row,
    format_lap,
    format_lap_value,
    match_consistency_entry,
    parse_session_key,
    result_row_class,
    results_by_position,
    summarize_lap_rows,
    wins_podiums_from_directory,
)
from app.tasks import DATA_ROOT, TRACK_RECORDS_ROOT
from app.utils import (
    format_datetime_display,
    iso_utc,
    utc_now,
)

MAX_DISPLAYED_CLASSES = 8


def _select_classes_for_chart(chart_data, selected_classes):
    """Narrow a (possibly large, uncapped) cached class-pace payload down to
    the classes actually shown: the org's explicit picks from Settings if
    any, else the top MAX_DISPLAYED_CLASSES by lap volume (chart_data's
    classes are already volume-sorted). Either way, truncated to
    MAX_DISPLAYED_CLASSES to protect the validated categorical palette in
    class_pace.html (see dataviz skill) -- past that, adjacent-pair
    colorblind-safety can't be guaranteed.
    """
    all_classes = chart_data.get("classes", [])
    if selected_classes:
        selected_set = set(selected_classes)
        classes = [c for c in all_classes if c in selected_set][:MAX_DISPLAYED_CLASSES]
    else:
        classes = all_classes[:MAX_DISPLAYED_CLASSES]

    series = chart_data.get("series", {})
    counts = chart_data.get("counts", {})
    return {
        "years": chart_data.get("years", []),
        "classes": classes,
        "series": {c: series[c] for c in classes if c in series},
        "counts": {c: counts[c] for c in classes if c in counts},
    }


def org_stats(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    ignore_outliers = request.args.get("ignore_outliers", "1") in ("1", "true", "True")

    session_types_raw = request.args.getlist("session_types")
    if len(session_types_raw) == 1 and "," in session_types_raw[0]:
        session_types_list = [t.strip() for t in session_types_raw[0].split(",") if t.strip()]
    elif session_types_raw:
        session_types_list = [t.strip() for t in session_types_raw if t.strip()]
    else:
        session_types_list = []
        
    if not session_types_list and request.args.get("session_type"):
        st = request.args.get("session_type")
        if st == "all":
            session_types_list = ["race", "qualifying", "practice"]
        else:
            session_types_list = [st]

    session_types_list = [t for t in session_types_list if t in ("race", "qualifying", "practice")]
    if not session_types_list:
        session_types_list = ["race"]
        
    session_types_list.sort()
    session_types_str = ",".join(session_types_list)
    session_types_key = f"{session_types_str}:ignore_outliers" if ignore_outliers else session_types_str

    org_view = get_org_view(org_id_int)

    _events_data, events_meta = read_events_from_store(org_id_int)
    cache_status = events_meta

    has_db_stats = storage.org_has_sessions(org_id_int)

    if not has_db_stats:
        return render_template(
            "org_stats.html",
            org=org_view,
            org_id=org_id_int,
            org_name=org_view.get("name"),
            manifest_exists=False,
            active_tab="stats",
            active_stats_tab="overview",
            cache_status=cache_status,
            session_types=session_types_list,
            session_types_str=session_types_str,
            ignore_outliers=ignore_outliers,
        )

    # Check if stats are already calculated and stored in SQLite org_stats table
    clustered = None
    calculated_at = None
    try:
        with storage.connect() as conn:
            row = conn.execute(
                "SELECT payload, calculated_at FROM org_stats WHERE org_id = ? AND session_type = ?",
                (org_id_int, session_types_key)
            ).fetchone()
        if row:
            clustered = json.loads(row["payload"])
            calculated_at = row["calculated_at"]
            _touch_org_stats_access(org_id_int, session_types_key)
    except Exception as e:
        current_app.logger.warning(f"Error loading stats from DB for org {org_id_int}: {e}")

    if not clustered:
        return render_template(
            "org_stats.html",
            org=org_view,
            org_id=org_id_int,
            org_name=org_view.get("name"),
            manifest_exists=True,
            has_persisted_stats=False,
            min_laps=get_stats_min_laps(org_id_int),
            active_tab="stats",
            active_stats_tab="overview",
            cache_status=cache_status,
            session_types=session_types_list,
            session_types_str=session_types_str,
            ignore_outliers=ignore_outliers,
            error=request.args.get("error"),
        )

    try:
        min_laps = get_stats_min_laps(org_id_int)

        total_drivers = len(clustered)
        total_laps_analyzed = sum(d.get("lap_count", 0) for d in clustered.values())

        # Consistency ranks for the CV column, from the same filtered
        # population as the driver report's rank tile
        cv_rank_rows = _consistency_rank_rows(clustered)
        cv_ranks = {name: idx + 1 for idx, (name, _cv) in enumerate(cv_rank_rows)}
        consistency_total = len(cv_rank_rows)

        # All-drivers directory: one row per person (spellings merged and
        # ranked once), the same rows the report and Wins & Podiums read
        directory, _directory_calculated_at = _load_driver_directory(org_id_int)
        directory_rows = directory_table_rows(directory, clustered, cv_ranks) if directory else []
        freshness = stats_freshness(org_id_int, variant_calculated_at=calculated_at)
        if directory is None:
            freshness["variant_stale"] = True
            freshness["payload_outdated"] = True

        return render_template(
            "org_stats.html",
            org=org_view,
            org_id=org_id_int,
            org_name=org_view.get("name"),
            manifest_exists=True,
            has_persisted_stats=True,
            calculated_at=calculated_at,
            total_drivers=total_drivers,
            total_laps_analyzed=total_laps_analyzed,
            directory_rows=directory_rows,
            directory_total=(directory or {}).get("total_drivers", 0),
            consistency_total=consistency_total,
            min_starts_for_rates=MIN_STARTS_FOR_RATES,
            min_laps=min_laps,
            active_tab="stats",
            active_stats_tab="overview",
            cache_status=cache_status,
            session_types=session_types_list,
            session_types_str=session_types_str,
            ignore_outliers=ignore_outliers,
            freshness=freshness,
            error=request.args.get("error"),
        )
    except Exception as exc:
        return render_template(
            "org_stats.html",
            org=org_view,
            org_id=org_id_int,
            org_name=org_view.get("name"),
            manifest_exists=True,
            error=f"Failed to load consistency statistics: {exc}",
            active_tab="stats",
            active_stats_tab="overview",
            cache_status=cache_status,
            session_types=session_types_list,
            session_types_str=session_types_str,
        )


def _store_org_stats_payload(org_id_int, session_types_key, payload_obj):
    calculated_at = iso_utc(utc_now())
    payload_str = json.dumps(payload_obj, default=str)
    with storage.connect() as conn:
        # Preserve accessed_at across recalculations — it drives stale-variant pruning.
        conn.execute(
            "INSERT OR REPLACE INTO org_stats (org_id, session_type, payload, calculated_at, accessed_at) "
            "VALUES (?, ?, ?, ?, (SELECT accessed_at FROM org_stats WHERE org_id = ? AND session_type = ?))",
            (org_id_int, session_types_key, payload_str, calculated_at, org_id_int, session_types_key)
        )
        conn.commit()


def _recalc_consistency_stats(org_id_int, session_types_list, ignore_outliers):
    """Compute and store the clustered per-driver consistency payload for one
    session-types/ignore-outliers combination. Shared by the Stats page's
    Recalculate button and the Operations page's recalculate-all action."""
    from speedhive.analyzers.analyze_consistency import (
        aggregate_by_name,
        cluster_names,
        load_session_types_from_storage,
    )

    from app.analysis_cache import get_org_analysis

    session_types_list = sorted(session_types_list)
    session_types_str = ",".join(session_types_list)
    session_types_key = f"{session_types_str}:ignore_outliers" if ignore_outliers else session_types_str

    enriched = get_org_analysis(storage, org_id_int, ignore_outliers)["enriched"]
    session_map = load_session_types_from_storage(storage, org_id_int)
    by_name = aggregate_by_name(enriched, session_map, session_types=session_types_list)
    clustered = cluster_names(by_name, threshold=0.85)
    _store_org_stats_payload(org_id_int, session_types_key, clustered)

    # Prune older file cache if present
    cache_file = DATA_ROOT / f"org_{org_id_int}_stats_cache.json"
    if cache_file.exists():
        try:
            cache_file.unlink()
        except Exception:
            pass


# The all-drivers directory counts race starts only and has no lap-time
# computation, so like wins_podiums it has a single fixed cache key with no
# session-type/outlier variants. CV is joined in at request time from the
# consistency payload instead of being cached here.
DRIVER_DIRECTORY_CACHE_KEY = "driver_directory"

# The views every org gets by default. Automatic post-sync recalculation
# covers exactly these; any other (session_types, ignore_outliers) variant a
# user has explored refreshes on demand from its own page instead, so sync
# cost doesn't grow with every filter combination ever viewed.
PRIMARY_STATS_KEYS = (
    "race:ignore_outliers",
    "wins_podiums",
    "driver_directory",
    "most_improved_race:ignore_outliers",
    "classpace_race:ignore_outliers",
)

# Incidental variants nobody has opened in this many days are dropped during
# a full recalculation instead of being recomputed forever.
STALE_VARIANT_PRUNE_DAYS = 45


def _touch_org_stats_access(org_id_int, session_types_key):
    """Record that a cached stats view was actually served, for pruning."""
    try:
        with storage.connect() as conn:
            conn.execute(
                "UPDATE org_stats SET accessed_at = ? WHERE org_id = ? AND session_type = ?",
                (iso_utc(utc_now()), org_id_int, session_types_key),
            )
            conn.commit()
    except Exception as e:
        current_app.logger.warning(f"Failed to touch org_stats access for {org_id_int}/{session_types_key}: {e}")


def _driver_totals(org_id_int):
    """The org's driver directory, computed once per data version (the name
    clustering takes ~20s on a big org) and shared by the directory and the
    Wins & Podiums payloads so they can never disagree."""
    from speedhive.analyzers.analyze_consistency import load_session_types_from_storage

    from app.analysis_cache import bundle_memo, get_org_analysis

    # bundle results are already deduped, so no laps_payloads needed
    bundle = get_org_analysis(storage, org_id_int, True)

    def compute():
        session_map = load_session_types_from_storage(storage, org_id_int)
        return build_driver_directory(bundle["results_payloads"], session_map)

    return bundle_memo(bundle, "driver_directory", compute)


def _recalc_driver_totals(org_id_int):
    """Store both views of the driver totals from one computation."""
    directory = _driver_totals(org_id_int)
    _store_org_stats_payload(org_id_int, DRIVER_DIRECTORY_CACHE_KEY, directory)
    _store_org_stats_payload(org_id_int, WINS_PODIUMS_CACHE_KEY, wins_podiums_from_directory(directory))
    return directory


def _recalc_driver_directory(org_id_int):
    """Compute and store the all-drivers starts/wins/podiums directory with
    precomputed ranks. Shared by the Drivers page, the driver report's rank
    tiles, and the recalculate-all action."""
    return _recalc_driver_totals(org_id_int)


def _load_driver_directory(org_id_int):
    """Read the cached driver directory. Never computes on a page view: an
    older-format or missing payload returns (None, None) and the page offers
    a recalculation instead."""
    try:
        with storage.connect() as conn:
            row = conn.execute(
                "SELECT payload, calculated_at FROM org_stats WHERE org_id = ? AND session_type = ?",
                (org_id_int, DRIVER_DIRECTORY_CACHE_KEY)
            ).fetchone()
        if row:
            payload = json.loads(row["payload"])
            if directory_is_current(payload):
                return payload, row["calculated_at"]
    except Exception as e:
        current_app.logger.warning(f"Error loading driver directory for org {org_id_int}: {e}")
    return None, None


def _parse_iso_ts(val):
    from datetime import datetime

    if not val:
        return None
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except Exception:
        return None


def _freshness_with_version(org_id_int, calculated_at, payload_outdated):
    freshness = stats_freshness(org_id_int, variant_calculated_at=calculated_at)
    if payload_outdated:
        freshness["variant_stale"] = True
        freshness["payload_outdated"] = True
    return freshness


def stats_freshness(org_id_int, variant_calculated_at=None):
    """Freshness of the cached stats vs the last data sync.

    "stale" considers only the PRIMARY_STATS_KEYS views -- incidental filter
    variants going stale is expected under primary-only auto-recalc and is
    reported per page via variant_stale instead. Pass the current page's
    variant_calculated_at to get "variant_stale" for that specific view.
    "recalc_running" is True while a background recalc task is in flight
    (pages show an "updating" note instead of a stale warning)."""
    from app.db import read_org_refresh_state
    from app.tasks import _get_running_recalc_stats_task_for_org

    placeholders = ", ".join(["?"] * len(PRIMARY_STATS_KEYS))
    with storage.connect() as conn:
        row = conn.execute(
            f"SELECT MIN(calculated_at) AS oldest, COUNT(*) AS n FROM org_stats "
            f"WHERE org_id = ? AND session_type IN ({placeholders})",
            (org_id_int, *PRIMARY_STATS_KEYS)
        ).fetchone()
    oldest = row["oldest"] if row else None
    count = row["n"] if row else 0

    data_synced_at = (read_org_refresh_state(org_id_int) or {}).get("last_refresh_at")
    synced_dt = _parse_iso_ts(data_synced_at)
    oldest_dt = _parse_iso_ts(oldest)

    stale = False
    if synced_dt is not None:
        stale = count == 0 or oldest_dt is None or oldest_dt < synced_dt

    variant_stale = False
    if synced_dt is not None and variant_calculated_at is not None:
        variant_dt = _parse_iso_ts(variant_calculated_at)
        variant_stale = variant_dt is None or variant_dt < synced_dt

    return {
        "stats_calculated_at": oldest,
        "data_synced_at": data_synced_at,
        "stats_view_count": count,
        "stale": stale,
        "variant_stale": variant_stale,
        "recalc_running": _get_running_recalc_stats_task_for_org(org_id_int) is not None,
    }


def _consistency_rank_rows(clustered):
    """The consistency-ranked population as (name, cv) sorted ascending,
    using the same anomaly filter everywhere (cv above noise floor, 10+
    laps) so the "of N drivers" totals can never drift between the Drivers
    table and the driver report's rank tile."""
    rows = [
        (name, stats.get("cv"))
        for name, stats in clustered.items()
        if stats.get("cv") is not None and stats.get("cv") > 0.0002 and stats.get("lap_count", 0) >= 10
    ]
    rows.sort(key=lambda x: x[1])
    return rows


def generate_org_stats(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    ignore_outliers = (request.form.get("ignore_outliers") or request.args.get("ignore_outliers", "1")) in ("1", "true", "True")

    has_db_stats = storage.org_has_sessions(org_id_int)

    session_types_raw = request.form.getlist("session_types") or request.args.getlist("session_types")
    if len(session_types_raw) == 1 and "," in session_types_raw[0]:
        session_types_list = [t.strip() for t in session_types_raw[0].split(",") if t.strip()]
    elif session_types_raw:
        session_types_list = [t.strip() for t in session_types_raw if t.strip()]
    else:
        session_types_list = []

    if not session_types_list:
        st = request.form.get("session_type") or request.args.get("session_type")
        if st:
            if st == "all":
                session_types_list = ["race", "qualifying", "practice"]
            else:
                session_types_list = [st]

    session_types_list = [t for t in session_types_list if t in ("race", "qualifying", "practice")]
    if not session_types_list:
        session_types_list = ["race"]

    session_types_list.sort()

    if not has_db_stats:
        redirect_args = {"org_id": org_id_int, "session_types": session_types_list, "error": "No synced session data available to analyze."}
        redirect_args["ignore_outliers"] = "1" if ignore_outliers else "0"
        return redirect(url_for("org_stats", **redirect_args))

    try:
        _recalc_consistency_stats(org_id_int, session_types_list, ignore_outliers)
        # The Drivers page joins the directory with this consistency payload,
        # so refresh both halves together
        _recalc_driver_directory(org_id_int)
    except Exception as exc:
        redirect_args = {"org_id": org_id_int, "session_types": session_types_list, "error": f"Analysis failed: {exc}"}
        redirect_args["ignore_outliers"] = "1" if ignore_outliers else "0"
        return redirect(url_for("org_stats", **redirect_args))

    redirect_args = {"org_id": org_id_int, "session_types": session_types_list}
    redirect_args["ignore_outliers"] = "1" if ignore_outliers else "0"
    return redirect(url_for("org_stats", **redirect_args))


def _load_session_lap_rows(session_ids):
    """Raw lap rows for a handful of sessions, {sid: rows}."""
    out = {}
    for sid in session_ids:
        try:
            payload = storage.get_laps(int(sid)).payload
        except Exception:
            payload = None
        out[sid] = payload if isinstance(payload, list) else []
    return out


def _driver_rows_in_session(rows, key, sid, pos_map):
    """The lap rows of one driver entry (session{sid}_pos{p}), picked with
    the library's own key assignment so they match laps_by_driver."""
    from speedhive.utils.lap_analysis import _assign_key

    return [r for r in rows if isinstance(r, dict) and _assign_key(r, sid, pos_map) == key]


def _session_types_from_args(args):
    session_types_raw = args.getlist("session_types")
    if len(session_types_raw) == 1 and "," in session_types_raw[0]:
        session_types_list = [t.strip() for t in session_types_raw[0].split(",") if t.strip()]
    elif session_types_raw:
        session_types_list = [t.strip() for t in session_types_raw if t.strip()]
    else:
        session_types_list = []

    if not session_types_list and args.get("session_type"):
        st = args.get("session_type")
        session_types_list = ["race", "qualifying", "practice"] if st == "all" else [st]

    session_types_list = [t for t in session_types_list if t in VALID_SESSION_TYPES]
    if not session_types_list:
        session_types_list = ["race"]
    return sorted(session_types_list)


def driver_stats_breakdown(org_id, driver_name):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    ignore_outliers = request.args.get("ignore_outliers", "1") in ("1", "true", "True")
    session_types_list = _session_types_from_args(request.args)
    session_types_str = ",".join(session_types_list)
    session_types_key = f"{session_types_str}:ignore_outliers" if ignore_outliers else session_types_str

    min_laps = get_stats_min_laps(org_id_int)
    org_view = get_org_view(org_id_int)

    if not storage.org_has_sessions(org_id_int):
        return redirect(url_for("org_stats", org_id=org_id_int, error="No synced session data available."))

    try:
        from speedhive.analyzers.analyze_consistency import (
            load_session_types_from_storage,
            matches_session_type,
        )
        from speedhive.utils.lap_analysis import normalize_name
        from speedhive.workflows.track_records import curation as track_records

        from app.analysis_cache import bundle_memo, get_org_analysis

        tr_paths = track_records.paths_for_org(TRACK_RECORDS_ROOT, org_id_int)
        alias_map = track_records.load_json(tr_paths["alias_map"], {"aliases": {}, "always_review": []})
        curated_fastest = track_records.build_curated_fastest_index(track_records.load_curated(tr_paths))

        # Who this driver is: their row in the driver directory (the same
        # rows the Drivers table and the Wins & Podiums page show)
        directory, _directory_calculated_at = _load_driver_directory(org_id_int)
        dir_row = find_directory_row(directory, [driver_name])

        clustered = None
        with storage.connect() as conn:
            row = conn.execute(
                "SELECT payload FROM org_stats WHERE org_id = ? AND session_type = ?",
                (org_id_int, session_types_key),
            ).fetchone()
        if row:
            clustered = json.loads(row["payload"])

        names = [driver_name, *(dir_row["aliases"] if dir_row else [])]
        cons_rep, cons_entry = match_consistency_entry(clustered, names)

        overall_stats = None
        consistency_rank = None
        total_drivers_consistency = 0
        if clustered:
            cv_rows = _consistency_rank_rows(clustered)
            total_drivers_consistency = len(cv_rows)
            if cons_rep is not None:
                consistency_rank = next((i + 1 for i, (n, _cv) in enumerate(cv_rows) if n == cons_rep), None)
        if cons_entry:
            overall_stats = dict(cons_entry)
            mean_v = overall_stats.get("mean")
            stdev_v = overall_stats.get("stdev")
            cv_v = overall_stats.get("cv")
            overall_stats["mean_display"] = format_lap(mean_v) if mean_v else "N/A"
            overall_stats["stdev_display"] = f"{stdev_v:.3f}s" if stdev_v else "N/A"
            overall_stats["cv_display"] = f"{cv_v * 100:.2f}%" if cv_v is not None else "N/A"

        # The spellings that are this driver. With a directory row that set
        # is exact, so the class table adds up to the directory's totals.
        if dir_row:
            aliases = set(dir_row["aliases"]) | {driver_name}
        else:
            aliases = {driver_name, *((cons_entry or {}).get("aliases") or [])}
        normalized_aliases = {normalize_name(a) for a in aliases}

        def is_driver(name):
            if not name:
                return False
            if dir_row:
                return name in aliases
            return name in aliases or normalize_name(name) in normalized_aliases

        bundle = get_org_analysis(storage, org_id_int, ignore_outliers)
        enriched = bundle["enriched"]
        results_payloads = bundle["results_payloads"]
        session_map = load_session_types_from_storage(storage, org_id_int)

        # Race starts/wins/podiums per class, straight from results rows
        # (every start counts, with or without lap data), same rules as the
        # directory: races only, DNS is not a start, wins need status Normal
        # (the library's counter re-runs its results-only duplicate check, so
        # this loop does too, or a twice-synced session would count twice)
        from speedhive.utils.lap_analysis import dedupe_session_ids

        counted_sids = bundle_memo(bundle, "results_keep_sids", lambda: dedupe_session_ids(results_payloads))
        class_stats = defaultdict(lambda: {"starts": 0, "wins": 0, "podiums": 0, "best_lap": None})
        counted_starts = counted_wins = counted_podiums = 0
        for sid, rows in results_payloads.items():
            if sid not in counted_sids or not isinstance(rows, list):
                continue
            session_raw = session_map.get(sid, {})
            if not matches_session_type(session_raw, "race"):
                continue
            for r in rows:
                if not isinstance(r, dict):
                    continue
                r_name = r.get("name") or (r.get("competitor") or {}).get("name")
                if not is_driver(r_name) or r.get("status") == "DNS":
                    continue
                cls = class_key(result_row_class(r, session_raw), alias_map)
                class_stats[cls]["starts"] += 1
                counted_starts += 1
                if r.get("status") != "Normal":
                    continue
                try:
                    pos_in_class = int(r.get("positionInClass"))
                except (TypeError, ValueError):
                    continue
                if pos_in_class == 1:
                    class_stats[cls]["wins"] += 1
                    counted_wins += 1
                if pos_in_class <= 3:
                    class_stats[cls]["podiums"] += 1
                    counted_podiums += 1

        if dir_row:
            total_starts, total_wins, total_podiums = dir_row["starts"], dir_row["wins"], dir_row["podiums"]
        else:
            total_starts, total_wins, total_podiums = counted_starts, counted_wins, counted_podiums

        # Sessions with laps for this driver, under the selected types
        matched_entries = []
        for key, value in enriched.items():
            if not is_driver(value.get("name")):
                continue
            sid, pos = parse_session_key(key)
            if sid is None:
                continue
            session_raw = session_map.get(sid, {})
            matched_types = [t for t in session_types_list if matches_session_type(session_raw, t)]
            if matched_types:
                matched_entries.append((key, sid, pos, session_raw, matched_types))

        lap_rows_by_sid = _load_session_lap_rows({sid for _k, sid, _p, _r, _t in matched_entries})

        driver_sessions = []
        all_time_best_seconds = None
        all_time_best_session = ""
        all_time_best_date = ""
        for key, sid, pos, session_raw, matched_types in matched_entries:
            by_pos = results_by_position(results_payloads.get(sid))
            driver_result = by_pos.get(pos)
            if driver_result is None or not is_driver(
                driver_result.get("name") or (driver_result.get("competitor") or {}).get("name")
            ):
                driver_result = next(
                    (r for r in results_payloads.get(sid, []) if isinstance(r, dict)
                     and is_driver(r.get("name") or (r.get("competitor") or {}).get("name"))),
                    driver_result,
                )

            finish_pos = class_pos = status = total_time = best_lap_time = start_number = None
            if driver_result:
                status = driver_result.get("status")
                total_time = driver_result.get("totalTime")
                best_lap_time = format_lap_value(driver_result.get("bestTime"))
                start_number = driver_result.get("startNumber")
                try:
                    finish_pos = int(driver_result.get("position"))
                except (TypeError, ValueError):
                    pass
                try:
                    class_pos = int(driver_result.get("positionInClass"))
                except (TypeError, ValueError):
                    pass

            class_name = class_key(result_row_class(driver_result, session_raw), alias_map)
            is_race = "race" in matched_types

            pos_map = {p: (r.get("name") or (r.get("competitor") or {}).get("name")) for p, r in by_pos.items()}
            laps, lap_stats = summarize_lap_rows(
                _driver_rows_in_session(lap_rows_by_sid.get(sid, []), key, sid, pos_map),
                ignore_outliers=ignore_outliers,
            )
            best_lap = lap_stats["best"]

            if is_race and best_lap is not None:
                current = class_stats[class_name]["best_lap"]
                if current is None or best_lap < current:
                    class_stats[class_name]["best_lap"] = best_lap

            session_name = session_raw.get("name") or session_raw.get("sessionName") or f"Session #{sid}"
            start_time_raw = first_non_empty(
                session_raw.get("startTime"),
                session_raw.get("scheduledStart"),
                session_raw.get("start_date"),
                session_raw.get("date"),
            )
            date_display = format_datetime_display(start_time_raw, include_time=True) or "N/A"
            date_only = format_datetime_display(start_time_raw, include_time=False) or "N/A"

            if best_lap is not None and (all_time_best_seconds is None or best_lap < all_time_best_seconds):
                all_time_best_seconds = best_lap
                all_time_best_session = session_name
                all_time_best_date = date_only

            cv_val = lap_stats["cv"]
            driver_sessions.append({
                "session_id": sid,
                "session_name": session_name,
                "class_name": class_name,
                "session_type": "Race" if is_race else matched_types[0].title(),
                "date_display": date_display,
                "date_only": date_only,
                "lap_count": lap_stats["lap_count"],
                "mean_display": format_lap(lap_stats["mean"]) if lap_stats["mean"] else "N/A",
                "stdev_display": f"{lap_stats['stdev']:.3f}s" if lap_stats["stdev"] else "N/A",
                "cv": cv_val,
                "cv_display": f"{cv_val * 100:.2f}%" if cv_val is not None else "N/A",
                "laps": laps,
                "finish_pos": finish_pos,
                "class_pos": class_pos,
                "status": status,
                "total_time": total_time,
                # Our filtered best when we have laps; the timing system's own
                # bestTime can be a glitch lap (e.g. a missed loop)
                "best_lap_time": format_lap(best_lap) if best_lap is not None else best_lap_time,
                "start_number": start_number,
            })

        driver_sessions.sort(key=lambda s: int(s["session_id"]), reverse=True)

        win_rate = (total_wins / total_starts * 100) if total_starts > 0 else 0.0
        podium_rate = (total_podiums / total_starts * 100) if total_starts > 0 else 0.0

        if all_time_best_seconds is not None:
            all_time_best_display = format_lap(all_time_best_seconds)
            if all_time_best_date and all_time_best_date != "N/A":
                all_time_best_event = f"{all_time_best_session} ({all_time_best_date})"
            else:
                all_time_best_event = all_time_best_session
        else:
            all_time_best_display = "N/A"
            all_time_best_event = ""

        # Session CVs at or below 0.02% are timing anomalies, not consistency
        def valid_cv_pct(s):
            cv = s.get("cv")
            if cv is None or s["lap_count"] < 2:
                return None
            pct = cv * 100
            return pct if pct > 0.02 else None

        valid_cvs = [(valid_cv_pct(s), s) for s in driver_sessions]
        valid_cvs = [(v, s) for v, s in valid_cvs if v is not None]
        if valid_cvs:
            best_cv, best_cv_s = min(valid_cvs, key=lambda x: x[0])
            peak_consistency_val = f"{best_cv:.2f}%"
            if best_cv_s.get("date_only") and best_cv_s["date_only"] != "N/A":
                peak_consistency_sess = f"{best_cv_s['session_name']} ({best_cv_s['date_only']})"
            else:
                peak_consistency_sess = best_cv_s["session_name"]
        else:
            peak_consistency_val = "N/A"
            peak_consistency_sess = ""

        # Trend: average CV of the first third of sessions vs the last third
        chrono = sorted(valid_cvs, key=lambda x: (x[1].get("date_only") or "9999-99-99", int(x[1]["session_id"])))
        trend = consistency_trend([v for v, _s in chrono])
        trend_timeframe = ""
        if trend["direction"]:
            first_year = (chrono[0][1].get("date_only") or "")[:4]
            last_year = (chrono[-1][1].get("date_only") or "")[:4]
            if first_year.isdigit() and last_year.isdigit():
                trend_timeframe = f"({first_year})" if first_year == last_year else f"({first_year}-{last_year})"

        # Best-lap rank per class, across every driver, cached on the bundle
        alias_map_key = json.dumps(alias_map, sort_keys=True)
        directory_key = (directory or {}).get("total_drivers"), _directory_calculated_at

        def person_index():
            index = {}
            for r in (directory or {}).get("drivers", []):
                for a in r.get("aliases", []):
                    index[a] = r["name"]
            return index

        class_rankings = bundle_memo(
            bundle,
            ("class_rankings", alias_map_key, directory_key),
            lambda: class_best_lap_rankings(
                enriched, results_payloads, session_map, alias_map, person_index(), session_types=["race"]
            ),
        )
        self_person = dir_row["name"] if dir_row else normalize_name(driver_name)

        starts_rank = wins_rank = podiums_rank = None
        total_drivers_starts = total_drivers_wins = 0
        if dir_row:
            total_drivers_starts = total_drivers_wins = directory.get("total_drivers", 0)
            starts_rank = dir_row["starts_rank"]
            wins_rank = dir_row["wins_rank"]
            podiums_rank = dir_row["podiums_rank"]

        for cls, cstats in class_stats.items():
            starts = cstats["starts"]
            cstats["win_rate"] = f"{(cstats['wins'] / starts * 100):.1f}%" if starts > 0 else "0.0%"
            cstats["podium_rate"] = f"{(cstats['podiums'] / starts * 100):.1f}%" if starts > 0 else "0.0%"

            rank_display = ""
            if cstats["best_lap"] is not None and cls in class_rankings:
                ranking = class_rankings[cls]
                driver_rank = next((i + 1 for i, (person, _lap) in enumerate(ranking) if person == self_person), None)
                if driver_rank:
                    rank_display = f" (P{driver_rank} of {len(ranking)})"
            cstats["best_lap_display"] = f"{format_lap(cstats['best_lap'])}{rank_display}" if cstats["best_lap"] else "N/A"

            record_gap_display = ""
            holds_record = False
            record_entry = curated_fastest.get(cls)
            if record_entry and cstats["best_lap"] is not None:
                gap = cstats["best_lap"] - record_entry["_seconds"]
                if gap <= 0.0005:
                    record_gap_display = "Track Record"
                    holds_record = True
                else:
                    record_gap_display = f"+{gap:.3f}s"
            cstats["record_gap_display"] = record_gap_display
            cstats["holds_record"] = holds_record

        sorted_class_stats = dict(sorted(class_stats.items(), key=lambda item: item[1]["starts"], reverse=True))

        return render_template(
            "driver_stats_breakdown.html",
            org=org_view,
            org_id=org_id_int,
            driver_name=driver_name,
            display_name=dir_row["name"] if dir_row else driver_name,
            aliases=sorted(aliases),
            overall_stats=overall_stats,
            driver_sessions=driver_sessions,
            session_types=session_types_list,
            min_laps=min_laps,
            active_tab="stats",
            ignore_outliers=ignore_outliers,
            total_starts=total_starts,
            total_wins=total_wins,
            total_podiums=total_podiums,
            win_rate_display=f"{win_rate:.1f}%" if total_starts > 0 else "0.0%",
            podium_rate_display=f"{podium_rate:.1f}%" if total_starts > 0 else "0.0%",
            class_stats=sorted_class_stats,
            all_time_best_display=all_time_best_display,
            all_time_best_event=all_time_best_event,
            peak_consistency_val=peak_consistency_val,
            peak_consistency_sess=peak_consistency_sess,
            trend=trend,
            trend_timeframe=trend_timeframe,
            consistency_rank=consistency_rank,
            total_drivers_consistency=total_drivers_consistency,
            starts_rank=starts_rank,
            total_drivers_starts=total_drivers_starts,
            wins_rank=wins_rank,
            total_drivers_wins=total_drivers_wins,
            podiums_rank=podiums_rank,
            directory_missing=dir_row is None and not directory_is_current(directory),
        )
    except Exception as exc:
        current_app.logger.exception(f"Driver report failed for {driver_name!r} in org {org_id_int}")
        return render_template(
            "driver_stats_breakdown.html",
            org=org_view,
            org_id=org_id_int,
            driver_name=driver_name,
            error=f"Failed to load breakdown: {exc}",
            session_types=session_types_list,
            min_laps=min_laps,
            active_tab="stats",
            ignore_outliers=ignore_outliers,
        )


def org_class_pace(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    ignore_outliers = request.args.get("ignore_outliers", "1") in ("1", "true", "True")

    session_types_raw = request.args.getlist("session_types")
    if len(session_types_raw) == 1 and "," in session_types_raw[0]:
        session_types_list = [t.strip() for t in session_types_raw[0].split(",") if t.strip()]
    elif session_types_raw:
        session_types_list = [t.strip() for t in session_types_raw if t.strip()]
    else:
        session_types_list = []

    session_types_list = [t for t in session_types_list if t in ("race", "qualifying", "practice")]
    if not session_types_list:
        session_types_list = ["race"]

    session_types_list.sort()
    session_types_str = ",".join(session_types_list)
    # "classpace_" prefix keeps this cache entry from ever colliding with the
    # driver-consistency cache entries in the same org_stats table, which key
    # on the bare session_types string.
    session_types_key = f"classpace_{session_types_str}" + (":ignore_outliers" if ignore_outliers else "")

    org_view = get_org_view(org_id_int)
    has_db_stats = storage.org_has_sessions(org_id_int)

    if not has_db_stats:
        return render_template(
            "class_pace.html",
            org=org_view,
            org_id=org_id_int,
            manifest_exists=False,
            active_tab="stats",
            active_stats_tab="class_pace",
            session_types=session_types_list,
            session_types_str=session_types_str,
            ignore_outliers=ignore_outliers,
        )

    chart_data = None
    calculated_at = None
    try:
        with storage.connect() as conn:
            row = conn.execute(
                "SELECT payload, calculated_at FROM org_stats WHERE org_id = ? AND session_type = ?",
                (org_id_int, session_types_key)
            ).fetchone()
        if row:
            chart_data = json.loads(row["payload"])
            calculated_at = row["calculated_at"]
            _touch_org_stats_access(org_id_int, session_types_key)
    except Exception as e:
        current_app.logger.warning(f"Error loading class-pace stats from DB for org {org_id_int}: {e}")

    class_pace_settings = read_org_settings(org_id_int).get("class_pace", {})
    class_pace_config = {
        "classes": class_pace_settings.get("classes") or [],
        "regression": bool(class_pace_settings.get("regression")),
    }
    available_classes = chart_data.get("classes", []) if chart_data else []

    table_rows = None
    if chart_data:
        chart_data = _select_classes_for_chart(chart_data, class_pace_settings.get("classes") or [])
        classes = chart_data.get("classes", [])
        years = chart_data.get("years", [])
        series = chart_data.get("series", {})
        counts = chart_data.get("counts", {})
        table_rows = []
        for i, year in enumerate(years):
            cells = []
            for cls in classes:
                secs = series.get(cls, [None] * len(years))[i]
                cells.append({
                    "display": format_lap(secs) if secs else "—",
                    "count": counts.get(cls, [0] * len(years))[i],
                })
            table_rows.append({"year": year, "cells": cells})

    return render_template(
        "class_pace.html",
        org=org_view,
        org_id=org_id_int,
        manifest_exists=True,
        has_persisted_stats=bool(chart_data),
        calculated_at=calculated_at,
        chart_data=chart_data,
        class_pace_config=class_pace_config,
        available_classes=available_classes,
        table_rows=table_rows,
        active_tab="stats",
        active_stats_tab="class_pace",
        session_types=session_types_list,
        session_types_str=session_types_str,
        ignore_outliers=ignore_outliers,
    )


def org_participation(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    # Participation is a distinct-driver headcount per year, not a lap-time
    # statistic -- outlier lap filtering can never change who raced, so
    # unlike Class Pace this tab has no ignore_outliers control of its own.
    # It always reads the ignore_outliers-filtered cache variant, since
    # that's the one guaranteed to exist (Class Pace defaults to it too) and
    # the participation numbers within it are identical to the unfiltered
    # variant regardless.
    session_types_raw = request.args.getlist("session_types")
    if len(session_types_raw) == 1 and "," in session_types_raw[0]:
        session_types_list = [t.strip() for t in session_types_raw[0].split(",") if t.strip()]
    elif session_types_raw:
        session_types_list = [t.strip() for t in session_types_raw if t.strip()]
    else:
        session_types_list = []

    session_types_list = [t for t in session_types_list if t in ("race", "qualifying", "practice")]
    if not session_types_list:
        session_types_list = ["race"]

    session_types_list.sort()
    session_types_str = ",".join(session_types_list)
    session_types_key = f"classpace_{session_types_str}:ignore_outliers"

    org_view = get_org_view(org_id_int)
    has_db_stats = storage.org_has_sessions(org_id_int)

    if not has_db_stats:
        return render_template(
            "participation.html",
            org=org_view,
            org_id=org_id_int,
            manifest_exists=False,
            active_tab="stats",
            active_stats_tab="participation",
            session_types=session_types_list,
            session_types_str=session_types_str,
        )

    participation_data = None
    participation_by_class = None
    calculated_at = None
    try:
        with storage.connect() as conn:
            row = conn.execute(
                "SELECT payload, calculated_at FROM org_stats WHERE org_id = ? AND session_type = ?",
                (org_id_int, session_types_key)
            ).fetchone()
        if row:
            payload = json.loads(row["payload"])
            participation_data = payload.get("participation")
            participation_by_class = payload.get("participation_by_class")
            calculated_at = row["calculated_at"]
            _touch_org_stats_access(org_id_int, session_types_key)
    except Exception as e:
        current_app.logger.warning(f"Error loading participation stats from DB for org {org_id_int}: {e}")

    return render_template(
        "participation.html",
        org=org_view,
        org_id=org_id_int,
        manifest_exists=True,
        has_persisted_stats=bool(participation_data),
        calculated_at=calculated_at,
        participation_data=participation_data,
        participation_by_class=participation_by_class,
        active_tab="stats",
        active_stats_tab="participation",
        session_types=session_types_list,
        session_types_str=session_types_str,
    )


def set_class_pace_config(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    from speedhive.settings import write_org_settings

    classes = request.form.getlist("class_pace_classes")
    regression = request.form.get("class_pace_regression") == "on"

    config_data = read_org_settings(org_id_int)
    config_data["class_pace"] = {"classes": classes, "regression": regression}
    write_org_settings(org_id_int, config_data)

    redirect_args = {"org_id": org_id_int}
    session_types = request.form.getlist("session_types")
    if session_types:
        redirect_args["session_types"] = session_types
    redirect_args["ignore_outliers"] = request.form.get("ignore_outliers", "1")
    return redirect(url_for("org_class_pace", **redirect_args))


def _recalc_class_pace(org_id_int, session_types_list, ignore_outliers):
    """Compute and store the class pace + participation payload for one
    session-types/ignore-outliers combination. Shared by the Class Pace and
    Participation pages' Recalculate buttons and the Operations page's
    recalculate-all action."""
    from speedhive.analyzers.analyze_class_pace import (
        compute_avg_lap_by_class_year,
        compute_participation_by_class_year,
        compute_participation_by_year,
    )
    from speedhive.analyzers.analyze_consistency import load_session_types_from_storage
    from speedhive.workflows.track_records import curation as track_records

    from app.analysis_cache import get_org_analysis

    session_types_list = sorted(session_types_list)
    session_types_str = ",".join(session_types_list)
    session_types_key = f"classpace_{session_types_str}" + (":ignore_outliers" if ignore_outliers else "")

    bundle = get_org_analysis(storage, org_id_int, ignore_outliers)
    enriched = bundle["enriched"]
    results_map = bundle["results_payloads"]
    session_map = load_session_types_from_storage(storage, org_id_int)
    # Same alias map (and resolution logic) track-record curation uses,
    # so "Spec Miata" and "SM" group together consistently everywhere,
    # not just in curated records -- see analyze_class_pace docstrings.
    alias_map_path = track_records.paths_for_org(TRACK_RECORDS_ROOT, org_id_int)["alias_map"]
    alias_map = track_records.load_json(alias_map_path, {"aliases": {}, "always_review": []})
    # Cache every qualifying class here, uncapped -- the chart's own
    # inline class picker and the 8-class display cap (validated
    # categorical palette in class_pace.html, see dataviz skill) are both
    # applied at display time in org_class_pace, over this same cached
    # payload, so neither needs a recompute to change what's shown.
    chart_data = compute_avg_lap_by_class_year(
        enriched, session_map, results_map, session_types=session_types_list, max_classes=None, alias_map=alias_map
    )
    # Combined-across-classes participation trend, and the per-class
    # breakdown behind it, cached alongside the per-class pace data since
    # they all share the same Generate/Recalculate action.
    chart_data["participation"] = compute_participation_by_year(enriched, session_map, session_types=session_types_list)
    chart_data["participation_by_class"] = compute_participation_by_class_year(
        enriched, session_map, results_map, session_types=session_types_list, max_classes=None, alias_map=alias_map
    )
    _store_org_stats_payload(org_id_int, session_types_key, chart_data)


def generate_org_class_pace(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    ignore_outliers = (request.form.get("ignore_outliers") or request.args.get("ignore_outliers", "1")) in ("1", "true", "True")

    # Both the Class Pace and Participation tabs share this one computation
    # (they're cached together in the same org_stats row), so each page's own
    # Generate/Recalculate button can send you back to itself instead of
    # always bouncing to Class Pace.
    redirect_endpoint = request.form.get("redirect_to") or "org_class_pace"
    if redirect_endpoint not in ("org_class_pace", "org_participation"):
        redirect_endpoint = "org_class_pace"

    session_types_raw = request.form.getlist("session_types") or request.args.getlist("session_types")
    if len(session_types_raw) == 1 and "," in session_types_raw[0]:
        session_types_list = [t.strip() for t in session_types_raw[0].split(",") if t.strip()]
    elif session_types_raw:
        session_types_list = [t.strip() for t in session_types_raw if t.strip()]
    else:
        session_types_list = []

    session_types_list = [t for t in session_types_list if t in ("race", "qualifying", "practice")]
    if not session_types_list:
        session_types_list = ["race"]

    session_types_list.sort()

    has_db_stats = storage.org_has_sessions(org_id_int)
    if not has_db_stats:
        redirect_args = {"org_id": org_id_int, "session_types": session_types_list, "error": "No synced session data available to analyze."}
        redirect_args["ignore_outliers"] = "1" if ignore_outliers else "0"
        return redirect(url_for(redirect_endpoint, **redirect_args))

    try:
        _recalc_class_pace(org_id_int, session_types_list, ignore_outliers)
    except Exception as exc:
        redirect_args = {"org_id": org_id_int, "session_types": session_types_list, "error": f"Analysis failed: {exc}"}
        redirect_args["ignore_outliers"] = "1" if ignore_outliers else "0"
        return redirect(url_for(redirect_endpoint, **redirect_args))

    redirect_args = {"org_id": org_id_int, "session_types": session_types_list}
    redirect_args["ignore_outliers"] = "1" if ignore_outliers else "0"
    return redirect(url_for(redirect_endpoint, **redirect_args))


def org_most_improved(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    ignore_outliers = request.args.get("ignore_outliers", "1") in ("1", "true", "True")

    session_types_raw = request.args.getlist("session_types")
    if len(session_types_raw) == 1 and "," in session_types_raw[0]:
        session_types_list = [t.strip() for t in session_types_raw[0].split(",") if t.strip()]
    elif session_types_raw:
        session_types_list = [t.strip() for t in session_types_raw if t.strip()]
    else:
        session_types_list = []

    session_types_list = [t for t in session_types_list if t in ("race", "qualifying", "practice")]
    if not session_types_list:
        session_types_list = ["race"]

    session_types_list.sort()
    session_types_str = ",".join(session_types_list)
    session_types_key = f"most_improved_{session_types_str}" + (":ignore_outliers" if ignore_outliers else "")

    org_view = get_org_view(org_id_int)
    has_db_stats = storage.org_has_sessions(org_id_int)

    if not has_db_stats:
        return render_template(
            "most_improved.html",
            org=org_view,
            org_id=org_id_int,
            manifest_exists=False,
            active_tab="stats",
            active_stats_tab="most_improved",
            session_types=session_types_list,
            session_types_str=session_types_str,
            ignore_outliers=ignore_outliers,
        )

    most_improved = None
    most_declined = None
    calculated_at = None
    payload_outdated = False
    try:
        with storage.connect() as conn:
            row = conn.execute(
                "SELECT payload, calculated_at FROM org_stats WHERE org_id = ? AND session_type = ?",
                (org_id_int, session_types_key)
            ).fetchone()
        if row:
            payload = json.loads(row["payload"])
            most_improved = payload.get("most_improved")
            most_declined = payload.get("most_declined")
            calculated_at = row["calculated_at"]
            _touch_org_stats_access(org_id_int, session_types_key)

            # Older payloads (e.g. the old top-15 cap) are shown with an
            # update prompt; recomputing belongs to the Recalculate button
            payload_outdated = payload.get("version") != MOST_IMPROVED_VERSION
    except Exception as e:
        current_app.logger.warning(f"Error loading most-improved stats from DB for org {org_id_int}: {e}")

    return render_template(
        "most_improved.html",
        org=org_view,
        org_id=org_id_int,
        manifest_exists=True,
        has_persisted_stats=most_improved is not None,
        calculated_at=calculated_at,
        most_improved=most_improved or [],
        most_declined=most_declined or [],
        min_laps=get_stats_min_laps(org_id_int),
        active_tab="stats",
        active_stats_tab="most_improved",
        session_types=session_types_list,
        session_types_str=session_types_str,
        ignore_outliers=ignore_outliers,
        freshness=_freshness_with_version(org_id_int, calculated_at, payload_outdated),
        error=request.args.get("error"),
    )


def _recalc_most_improved(org_id_int, session_types_list, ignore_outliers):
    """Compute and store the most improved/declined payload for one
    session-types/ignore-outliers combination. Shared by the Most Improved
    page's Recalculate button and the Operations page's recalculate-all
    action."""
    from speedhive.analyzers.analyze_consistency import (
        get_most_improved_rankings,
        load_session_types_from_storage,
    )

    from app.analysis_cache import get_org_analysis

    session_types_list = sorted(session_types_list)
    session_types_str = ",".join(session_types_list)
    session_types_key = f"most_improved_{session_types_str}" + (":ignore_outliers" if ignore_outliers else "")

    enriched = get_org_analysis(storage, org_id_int, ignore_outliers)["enriched"]
    session_map = load_session_types_from_storage(storage, org_id_int)
    min_laps = get_stats_min_laps(org_id_int)
    most_improved, most_declined = get_most_improved_rankings(
        enriched, session_map, session_types=session_types_list, min_laps=min_laps, limit=None
    )
    _store_org_stats_payload(
        org_id_int,
        session_types_key,
        {"version": MOST_IMPROVED_VERSION, "most_improved": most_improved, "most_declined": most_declined},
    )


def generate_org_most_improved(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    ignore_outliers = (request.form.get("ignore_outliers") or request.args.get("ignore_outliers", "1")) in ("1", "true", "True")

    session_types_raw = request.form.getlist("session_types") or request.args.getlist("session_types")
    if len(session_types_raw) == 1 and "," in session_types_raw[0]:
        session_types_list = [t.strip() for t in session_types_raw[0].split(",") if t.strip()]
    elif session_types_raw:
        session_types_list = [t.strip() for t in session_types_raw if t.strip()]
    else:
        session_types_list = []

    session_types_list = [t for t in session_types_list if t in ("race", "qualifying", "practice")]
    if not session_types_list:
        session_types_list = ["race"]

    session_types_list.sort()

    has_db_stats = storage.org_has_sessions(org_id_int)
    if not has_db_stats:
        redirect_args = {"org_id": org_id_int, "session_types": session_types_list, "error": "No synced session data available to analyze."}
        redirect_args["ignore_outliers"] = "1" if ignore_outliers else "0"
        return redirect(url_for("org_most_improved", **redirect_args))

    try:
        _recalc_most_improved(org_id_int, session_types_list, ignore_outliers)
    except Exception as exc:
        redirect_args = {"org_id": org_id_int, "session_types": session_types_list, "error": f"Analysis failed: {exc}"}
        redirect_args["ignore_outliers"] = "1" if ignore_outliers else "0"
        return redirect(url_for("org_most_improved", **redirect_args))

    redirect_args = {"org_id": org_id_int, "session_types": session_types_list}
    redirect_args["ignore_outliers"] = "1" if ignore_outliers else "0"
    return redirect(url_for("org_most_improved", **redirect_args))


# "Wins" only makes sense for race sessions, and there's no lap-time
# computation here to filter outliers from -- so unlike the tabs above,
# this one has no session-types or ignore-outliers knobs, and no cache-key
# variants (a single fixed key covers it).
WINS_PODIUMS_CACHE_KEY = "wins_podiums"


def org_wins_podiums(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    org_view = get_org_view(org_id_int)
    has_db_stats = storage.org_has_sessions(org_id_int)

    if not has_db_stats:
        return render_template(
            "wins_podiums.html",
            org=org_view,
            org_id=org_id_int,
            manifest_exists=False,
            active_tab="stats",
            active_stats_tab="wins_podiums",
        )

    most_wins = None
    most_podiums = None
    calculated_at = None
    payload_outdated = False
    try:
        with storage.connect() as conn:
            row = conn.execute(
                "SELECT payload, calculated_at FROM org_stats WHERE org_id = ? AND session_type = ?",
                (org_id_int, WINS_PODIUMS_CACHE_KEY)
            ).fetchone()
        if row:
            payload = json.loads(row["payload"])
            most_wins = payload.get("most_wins")
            most_podiums = payload.get("most_podiums")
            calculated_at = row["calculated_at"]
            _touch_org_stats_access(org_id_int, WINS_PODIUMS_CACHE_KEY)

            payload_outdated = payload.get("version") != WINS_PODIUMS_VERSION
    except Exception as e:
        current_app.logger.warning(f"Error loading wins/podiums stats from DB for org {org_id_int}: {e}")

    return render_template(
        "wins_podiums.html",
        org=org_view,
        org_id=org_id_int,
        manifest_exists=True,
        has_persisted_stats=most_wins is not None,
        calculated_at=calculated_at,
        most_wins=most_wins or [],
        most_podiums=most_podiums or [],
        active_tab="stats",
        active_stats_tab="wins_podiums",
        min_starts=MIN_STARTS_FOR_RATES,
        freshness=_freshness_with_version(org_id_int, calculated_at, payload_outdated),
        error=request.args.get("error"),
    )


def _recalc_wins_podiums(org_id_int):
    """Compute and store the wins/podiums leaderboard payload (from the same
    driver directory as the Drivers table). Shared by the Wins & Podiums
    page's Recalculate button and the Operations page's recalculate-all
    action."""
    _recalc_driver_totals(org_id_int)


def generate_org_wins_podiums(org_id):
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    has_db_stats = storage.org_has_sessions(org_id_int)
    if not has_db_stats:
        return redirect(url_for("org_wins_podiums", org_id=org_id_int, error="No synced session data available to analyze."))

    try:
        _recalc_wins_podiums(org_id_int)
    except Exception as exc:
        return redirect(url_for("org_wins_podiums", org_id=org_id_int, error=f"Analysis failed: {exc}"))

    return redirect(url_for("org_wins_podiums", org_id=org_id_int))


VALID_SESSION_TYPES = ("race", "qualifying", "practice")


def _recalc_all_stats_for_org(org_id_int, scope="all", progress_cb=None, logger=None):
    """Recalculate cached stat views. scope="primary" covers exactly the
    PRIMARY_STATS_KEYS defaults (what automatic post-sync recalculation
    uses); scope="all" additionally refreshes every other cached variant and
    prunes variants nobody has opened in STALE_VARIANT_PRUNE_DAYS days.
    Also leaves the org-analysis cache warm, so driver reports load fast.
    Returns (recalculated_count, failed_keys, pruned_count).

    Shared by the Settings > Data recalculate button and the automatic
    post-sync/post-import recalc task (app/tasks.py)."""
    keys = set(PRIMARY_STATS_KEYS)
    pruned = 0
    if scope == "all":
        from datetime import datetime, timedelta

        cutoff = iso_utc(datetime.now(UTC) - timedelta(days=STALE_VARIANT_PRUNE_DAYS))
        with storage.connect() as conn:
            primary_placeholders = ", ".join(["?"] * len(PRIMARY_STATS_KEYS))
            cur = conn.execute(
                f"DELETE FROM org_stats WHERE org_id = ? AND session_type NOT IN ({primary_placeholders}) "
                "AND COALESCE(accessed_at, calculated_at, '') < ?",
                (org_id_int, *PRIMARY_STATS_KEYS, cutoff),
            )
            pruned = cur.rowcount or 0
            conn.commit()
            rows = conn.execute("SELECT session_type FROM org_stats WHERE org_id = ?", (org_id_int,)).fetchall()
        keys.update(row["session_type"] for row in rows)

    key_labels = {
        WINS_PODIUMS_CACHE_KEY: "wins & podiums",
        DRIVER_DIRECTORY_CACHE_KEY: "driver directory",
    }

    def describe(key):
        if key in key_labels:
            return key_labels[key]
        if key.startswith("classpace_"):
            return "class pace"
        if key.startswith("most_improved_"):
            return "most improved"
        return "driver consistency"

    ordered_keys = sorted(keys)
    recalculated = 0
    failures = []
    for i, key in enumerate(ordered_keys):
        if progress_cb:
            progress_cb(f"Recalculating {describe(key)}... ({i + 1} of {len(ordered_keys)})", i, len(ordered_keys))
        base = key
        ignore_outliers = base.endswith(":ignore_outliers")
        if ignore_outliers:
            base = base[: -len(":ignore_outliers")]
        try:
            if key == WINS_PODIUMS_CACHE_KEY:
                _recalc_wins_podiums(org_id_int)
            elif key == DRIVER_DIRECTORY_CACHE_KEY:
                _recalc_driver_directory(org_id_int)
            elif base.startswith("classpace_"):
                types = [t for t in base[len("classpace_"):].split(",") if t in VALID_SESSION_TYPES]
                if not types:
                    continue
                _recalc_class_pace(org_id_int, types, ignore_outliers)
            elif base.startswith("most_improved_"):
                types = [t for t in base[len("most_improved_"):].split(",") if t in VALID_SESSION_TYPES]
                if not types:
                    continue
                _recalc_most_improved(org_id_int, types, ignore_outliers)
            else:
                types = [t for t in base.split(",") if t in VALID_SESSION_TYPES]
                if not types:
                    continue
                _recalc_consistency_stats(org_id_int, types, ignore_outliers)
            recalculated += 1
        except Exception as exc:
            if logger:
                logger.warning(f"Recalculate-all failed for org {org_id_int} view '{key}': {exc}")
            failures.append(key)

    return recalculated, failures, pruned


def generate_org_all_stats(org_id):
    """Start the recalculate-all background task from the Settings > Data
    button. Falls back to redirect-with-notice responses for non-JS forms."""
    try:
        org_id_int = int(org_id)
    except (TypeError, ValueError):
        return redirect(url_for("index", error="Invalid organization ID."))

    if not storage.org_has_sessions(org_id_int):
        return redirect(url_for("org_operations", org_id=org_id_int, error="No synced session data available to analyze."))

    from app.tasks import trigger_stats_recalc

    task_id = trigger_stats_recalc(org_id_int, scope="all")
    if task_id is None:
        return redirect(url_for("org_operations", org_id=org_id_int, notice="Stats recalculation is already running - it will run once more when finished to pick up your request."))
    return redirect(url_for("org_operations", org_id=org_id_int, notice="Recalculating stats in the background. Progress is shown in the Statistics row."))


def register_routes(app):
    app.add_url_rule("/org/<org_id>/stats", "org_stats", org_stats)
    app.add_url_rule("/org/<org_id>/stats/generate", "generate_org_stats", generate_org_stats, methods=["POST"])
    app.add_url_rule("/org/<org_id>/stats/generate-all", "generate_org_all_stats", generate_org_all_stats, methods=["POST"])
    app.add_url_rule("/org/<org_id>/stats/driver/<path:driver_name>", "driver_stats_breakdown", driver_stats_breakdown)
    app.add_url_rule("/org/<org_id>/stats/class-pace", "org_class_pace", org_class_pace)
    app.add_url_rule("/org/<org_id>/stats/class-pace/generate", "generate_org_class_pace", generate_org_class_pace, methods=["POST"])
    app.add_url_rule("/org/<org_id>/stats/class-pace/settings", "set_class_pace_config", set_class_pace_config, methods=["POST"])
    app.add_url_rule("/org/<org_id>/stats/participation", "org_participation", org_participation)
    app.add_url_rule("/org/<org_id>/stats/most-improved", "org_most_improved", org_most_improved)
    app.add_url_rule("/org/<org_id>/stats/most-improved/generate", "generate_org_most_improved", generate_org_most_improved, methods=["POST"])
    app.add_url_rule("/org/<org_id>/stats/wins-podiums", "org_wins_podiums", org_wins_podiums)
    app.add_url_rule("/org/<org_id>/stats/wins-podiums/generate", "generate_org_wins_podiums", generate_org_wins_podiums, methods=["POST"])
