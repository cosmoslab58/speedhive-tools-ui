"""Shared helpers for the Stats pages, the driver report and the lap-times page.

Everything a page shows about a driver should come from one place, so the
same number can never read differently on two pages:

- lap filtering and lap-time formatting (summarize_lap_rows, format_lap)
- who a driver is and their race starts/wins/podiums (build_driver_directory:
  the library's results counting plus the same 0.85 name clustering the Wins
  & Podiums page has always used)
- car class per entry (class_key + result_row_class, the per-competitor resultClass
  lookup analyze_class_pace uses)
"""
from __future__ import annotations

import re
import statistics
from collections import defaultdict
from collections.abc import Iterable
from typing import Any

from speedhive.utils.lap_analysis import (
    OUTLIER_FAST_FACTOR,
    filter_outlier_laps,
    first_non_empty,
    normalize_classification,
    normalize_name,
    parse_lap_time,
)

# Bump when the shape or meaning of a cached payload changes. Pages treat a
# payload with another version as outdated (shown with an "Update" prompt)
# instead of recomputing it on a GET.
DRIVER_DIRECTORY_VERSION = 2
WINS_PODIUMS_VERSION = 2
MOST_IMPROVED_VERSION = 2

# Same cut as get_wins_podiums_rankings: a single lucky class win in a
# one-off entry shouldn't top a percentage ranking.
MIN_STARTS_FOR_RATES = 3

UNKNOWN_CLASS = "Unknown Class"

_SESSION_KEY_RE = re.compile(r"session(\d+)_pos(\d+)")


# ---------------------------------------------------------------- formatting

def format_lap(seconds: float | None) -> str:
    """Lap or average time as m:ss.fff, always three decimals."""
    if seconds is None:
        return "N/A"
    try:
        seconds = float(seconds)
    except (TypeError, ValueError):
        return "N/A"
    if seconds != seconds or seconds < 0:  # NaN or negative
        return "N/A"
    millis = round(seconds * 1000)
    minutes, rem = divmod(millis, 60_000)
    return f"{minutes}:{rem // 1000:02d}.{rem % 1000:03d}"


def format_lap_value(value: Any) -> str | None:
    """Reformat a raw timing string ("01:20.3", "80.3") as m:ss.fff. Returns
    None for empty input and the original text when it can't be parsed."""
    if value in (None, ""):
        return None
    secs = parse_lap_time(value)
    if secs is None:
        return str(value)
    return format_lap(secs)


# ------------------------------------------------------------- lap filtering

def valid_laps(laps: Iterable[float]) -> list[float]:
    """Drop timing glitches: laps under half the median (a missed loop or a
    double read). The same floor as the library's outlier filter, applied
    even when outliers are kept, so a best lap is always a real lap."""
    laps = [lap for lap in laps if lap is not None and lap > 0]
    if len(laps) < 2:
        return laps
    floor = OUTLIER_FAST_FACTOR * statistics.median(laps)
    return [lap for lap in laps if lap >= floor]


def valid_best_lap(laps: Iterable[float]) -> float | None:
    kept = valid_laps(laps)
    return min(kept) if kept else None


def _lap_number(row: dict[str, Any]) -> int | None:
    for field in ("lapNumber", "lap_number", "lap"):
        v = row.get(field)
        if v is not None:
            try:
                return int(v)
            except (TypeError, ValueError):
                return None
    return None


def _lap_seconds(row: dict[str, Any]) -> float | None:
    for field in ("lapTime", "lap_time", "time", "lapSeconds", "seconds"):
        if field in row:
            t = parse_lap_time(row.get(field))
            if t is not None:
                return t
    return None


def summarize_lap_rows(rows: Iterable[dict[str, Any]], ignore_outliers: bool = True) -> tuple[list[dict], dict]:
    """One driver's laps in one session, filtered the way every stat in the
    app is: lap 1 (standing/rolling start) and pit laps never count, and with
    ignore_outliers the library's median filter drops caution/glitch laps.

    Returns (laps, stats). Each lap keeps its real lap number:
    {"number", "seconds", "display", "excluded" ("Start"/"Pit"/None),
     "is_outlier", "is_best", "counted", "row" (the raw lap row)}.
    stats: {"lap_count", "best", "mean", "median", "stdev", "cv"} in seconds
    (cv as a fraction), None when there are no counted laps.
    """
    ordered = sorted(
        (r for r in rows if isinstance(r, dict)),
        key=lambda r: (_lap_number(r) is None, _lap_number(r) or 0),
    )
    laps = []
    for idx, row in enumerate(ordered):
        number = _lap_number(row)
        excluded = None
        if row.get("inPit") or row.get("pit"):
            excluded = "Pit"
        elif number == 1:
            excluded = "Start"
        secs = _lap_seconds(row)
        laps.append({
            "number": number if number is not None else idx + 1,
            "seconds": secs,
            "display": format_lap(secs) if secs is not None else "N/A",
            "excluded": excluded,
            "is_outlier": False,
            "is_best": False,
            "counted": False,
            "row": row,
        })

    candidates = [lap for lap in laps if lap["excluded"] is None and lap["seconds"] is not None]
    times = [lap["seconds"] for lap in candidates]
    counted_times = filter_outlier_laps(times) if ignore_outliers else times
    if not counted_times:
        counted_times = times

    pool = list(counted_times)
    for lap in candidates:
        if lap["seconds"] in pool:
            pool.remove(lap["seconds"])
            lap["counted"] = True
        else:
            lap["is_outlier"] = True

    best = valid_best_lap(times)
    if best is not None:
        for lap in candidates:
            if lap["seconds"] == best:
                lap["is_best"] = True
                break

    stats = {"lap_count": len(counted_times), "best": best, "mean": None, "median": None, "stdev": None, "cv": None}
    if counted_times:
        mean = statistics.mean(counted_times)
        stdev = statistics.stdev(counted_times) if len(counted_times) > 1 else 0.0
        stats.update({
            "mean": mean,
            "median": statistics.median(counted_times),
            "stdev": stdev,
            "cv": stdev / mean if mean else None,
        })
    return laps, stats


# ------------------------------------------------------------- driver totals

def build_driver_directory(results_payloads: dict[str, list[Any]], session_map: dict[str, dict]) -> dict[str, Any]:
    """Every driver's race starts, wins and podiums, one row per person.

    Counting is the library's (compute_wins_and_podiums: races only, DNS is
    not a start, wins/podiums need status Normal) and so is the identity
    (cluster_name_groups at 0.85, the Wins & Podiums page's clustering), so
    this directory, the Wins & Podiums page and the driver report all read
    the same rows. Spellings of one person are summed, then ranked.
    """
    from speedhive.analyzers.analyze_consistency import cluster_name_groups
    from speedhive.analyzers.analyze_results import compute_wins_and_podiums

    raw = compute_wins_and_podiums(results_payloads, session_map, session_types=["race"])
    groups = cluster_name_groups(raw, threshold=0.85)

    merged: dict[str, dict[str, Any]] = {}
    for canonical, aliases in groups.items():
        row = merged.setdefault(canonical, {"name": canonical, "aliases": [], "starts": 0, "wins": 0, "podiums": 0})
        for alias in aliases:
            if alias not in raw:
                continue
            if alias not in row["aliases"]:
                row["aliases"].append(alias)
            row["starts"] += raw[alias]["starts"]
            row["wins"] += raw[alias]["wins"]
            row["podiums"] += raw[alias]["podiums"]

    drivers = [r for r in merged.values() if r["starts"] > 0]
    for r in drivers:
        r["key"] = normalize_name(r["name"])
        r["aliases"].sort()
        r["win_pct"] = round(r["wins"] / r["starts"] * 100, 1)
        r["podium_pct"] = round(r["podiums"] / r["starts"] * 100, 1)
    _rank_rows(drivers)
    drivers.sort(key=lambda r: (-r["starts"], r["key"], r["name"]))
    return {"version": DRIVER_DIRECTORY_VERSION, "drivers": drivers, "total_drivers": len(drivers)}


def _rank_rows(rows: list[dict[str, Any]]) -> None:
    """Position ranks with a fixed tie order (count desc, then name)."""
    for field in ("starts", "wins", "podiums"):
        ordered = sorted(rows, key=lambda r: (-r[field], r["key"], r["name"]))
        for idx, row in enumerate(ordered):
            row[f"{field}_rank"] = idx + 1


def wins_podiums_from_directory(directory: dict[str, Any], min_starts: int = MIN_STARTS_FOR_RATES) -> dict[str, Any]:
    """The Wins & Podiums leaderboards, read straight off the directory."""
    rows = []
    for r in (directory or {}).get("drivers", []):
        if r["starts"] < min_starts:
            continue
        rows.append({
            "name": r["name"],
            "aliases": r["aliases"],
            "wins": r["wins"],
            "podiums": r["podiums"],
            "starts": r["starts"],
            "win_rate_display": f"{r['win_pct']:.1f}%",
            "podium_rate_display": f"{r['podium_pct']:.1f}%",
        })
    most_wins = sorted(rows, key=lambda r: (r["wins"], r["podiums"]), reverse=True)
    most_podiums = sorted(rows, key=lambda r: (r["podiums"], r["wins"]), reverse=True)
    return {"version": WINS_PODIUMS_VERSION, "most_wins": most_wins, "most_podiums": most_podiums}


def directory_is_current(directory: dict[str, Any] | None) -> bool:
    return bool(directory) and directory.get("version") == DRIVER_DIRECTORY_VERSION


def find_directory_row(directory: dict[str, Any] | None, names: Iterable[str]) -> dict[str, Any] | None:
    """The directory row for a driver, by exact spelling first, then by
    normalized spelling. Any page can link to the report with any spelling
    it saw (results, track records), so both are needed."""
    if not directory:
        return None
    names = [n for n in names if n]
    rows = directory.get("drivers", [])
    for name in names:
        for r in rows:
            if name == r["name"] or name in r.get("aliases", ()):
                return r
    wanted = {normalize_name(n) for n in names}
    for r in rows:
        if r["key"] in wanted or any(normalize_name(a) in wanted for a in r.get("aliases", ())):
            return r
    return None


def consistency_index(clustered: dict[str, dict] | None) -> dict[str, list[str]]:
    """normalized spelling -> every consistency rep holding that spelling."""
    index: dict[str, list[str]] = {}
    for rep, entry in (clustered or {}).items():
        for spelling in {rep, *(entry.get("aliases") or [])}:
            reps = index.setdefault(normalize_name(spelling), [])
            if rep not in reps:
                reps.append(rep)
    return index


def _pick_consistency_rep(clustered, index, names) -> str | None:
    """Of the consistency clusters holding any of these spellings, the one
    with the most laps (ties: by name), so the Drivers table and the report
    always pick the same one."""
    candidates = {rep for n in names if n for rep in index.get(normalize_name(n), ())}
    if not candidates:
        return None
    return min(candidates, key=lambda rep: (-clustered[rep].get("lap_count", 0), rep))


def match_consistency_entry(clustered: dict[str, dict] | None, names: Iterable[str]) -> tuple[str | None, dict | None]:
    """The consistency cluster for a set of spellings of one driver."""
    if not clustered:
        return None, None
    rep = _pick_consistency_rep(clustered, consistency_index(clustered), list(names))
    return (rep, clustered[rep]) if rep else (None, None)


def directory_table_rows(directory: dict[str, Any], clustered: dict[str, dict], cv_ranks: dict[str, int]) -> list[dict]:
    """Rows for the Drivers table: one per directory person (already merged
    across spellings and ranked), with the consistency score joined in."""
    index = consistency_index(clustered)
    rows = []
    for r in (directory or {}).get("drivers", []):
        rep = _pick_consistency_rep(clustered, index, [r["name"], *r.get("aliases", [])])
        entry = clustered.get(rep) if rep else None
        cv = entry.get("cv") if entry else None
        cv_rank = cv_ranks.get(rep) if rep else None
        rows.append({
            "key": r["key"],
            "name": r["name"],
            "starts": r["starts"],
            "wins": r["wins"],
            "podiums": r["podiums"],
            "win_pct": r["win_pct"],
            "podium_pct": r["podium_pct"],
            "starts_rank": r["starts_rank"],
            "wins_rank": r["wins_rank"],
            "podiums_rank": r["podiums_rank"],
            "cv_pct": round(cv * 100, 2) if cv is not None and cv_rank is not None else None,
            "cv_rank": cv_rank,
        })
    return rows


# --------------------------------------------------------------- car class

def class_key(raw_class: str | None, alias_map: dict | None) -> str:
    """Resolved class label, or UNKNOWN_CLASS (empty or ambiguous token)."""
    if not raw_class:
        return UNKNOWN_CLASS
    folded = re.sub(r"\s+", " ", str(raw_class).strip())
    status, resolved = normalize_classification(folded, alias_map or {})
    return resolved if status == "ok" and resolved else UNKNOWN_CLASS


def result_row_class(row: dict | None, session_raw: dict | None) -> str | None:
    """Raw class of one result row: the per-competitor resultClass (a race
    group often mixes classes), falling back to the session's own label."""
    row = row or {}
    session_raw = session_raw or {}
    return first_non_empty(
        row.get("resultClass"),
        row.get("class"),
        row.get("classification"),
        row.get("className"),
        session_raw.get("classification"),
        session_raw.get("class"),
        session_raw.get("classificationName"),
        session_raw.get("className"),
    )


def results_by_position(rows: list[Any] | None) -> dict[int, dict]:
    out: dict[int, dict] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        pos = row.get("position") or row.get("pos")
        try:
            out.setdefault(int(pos), row)
        except (TypeError, ValueError):
            continue
    return out


def parse_session_key(key: str) -> tuple[str | None, int | None]:
    m = _SESSION_KEY_RE.match(key or "")
    if not m:
        return None, None
    return m.group(1), int(m.group(2))


def class_best_lap_rankings(
    enriched: dict[str, dict],
    results_payloads: dict[str, list[Any]],
    session_map: dict[str, dict],
    alias_map: dict | None,
    person_of: dict[str, str],
    session_types: list[str] | None = None,
) -> dict[str, list[tuple[str, float]]]:
    """Per class, every driver's best valid lap, fastest first.

    Class comes from each entry's result row (resultClass), keyed with
    class_key exactly like the report's class table, so a driver's row can
    find itself. Drivers are keyed by person_of[name] (the directory's
    canonical name) so one person's spellings count once.
    """
    from speedhive.analyzers.analyze_consistency import matches_session_type

    session_types = session_types or ["race"]
    by_pos_cache: dict[str, dict[int, dict]] = {}
    best: dict[str, dict[str, float]] = defaultdict(dict)
    for key, entry in enriched.items():
        name = entry.get("name")
        sid, pos = parse_session_key(key)
        if not name or sid is None:
            continue
        session_raw = session_map.get(sid, {})
        if not any(matches_session_type(session_raw, t) for t in session_types):
            continue
        lap = valid_best_lap(entry.get("raw_laps") or [])
        if lap is None:
            continue
        if sid not in by_pos_cache:
            by_pos_cache[sid] = results_by_position(results_payloads.get(sid))
        cls = class_key(result_row_class(by_pos_cache[sid].get(pos), session_raw), alias_map)
        person = person_of.get(name) or normalize_name(name)
        current = best[cls].get(person)
        if current is None or lap < current:
            best[cls][person] = lap
    return {cls: sorted(laps.items(), key=lambda kv: (kv[1], kv[0])) for cls, laps in best.items()}


# ------------------------------------------------------------------- trend

def consistency_trend(cv_values: list[float]) -> dict[str, Any]:
    """Compare the average CV of the driver's first third of sessions with
    the last third (oldest first in cv_values, as percentages). A single
    session at either end is too noisy to call a trend."""
    if len(cv_values) < 2:
        return {"direction": None}
    k = max(1, len(cv_values) // 3)
    first = sum(cv_values[:k]) / k
    last = sum(cv_values[-k:]) / k
    delta = first - last  # positive = lower CV = steadier
    if delta > 0.05:
        direction = "improving"
    elif delta < -0.05:
        direction = "declining"
    else:
        direction = "stable"
    return {
        "direction": direction,
        "delta": abs(delta),
        "first": first,
        "last": last,
        "group_size": k,
        "sessions": len(cv_values),
    }
