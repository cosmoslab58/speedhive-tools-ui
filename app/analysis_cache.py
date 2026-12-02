"""Process-wide cache for the org-wide lap-analysis bundle.

Every driver report, stats recalculation, and pace/improvement analysis
starts from the same org-wide computation: parse every synced session's
laps, drop duplicated sessions, and compute per-driver per-session lap
statistics. For a large org that takes ~15-20s and it doesn't depend on
which driver was clicked -- only on the synced data -- so it's computed
once per (org, ignore_outliers) and reused until a sync writes new
session rows (detected via a cheap row-count/max-saved_at stamp).

Bundles are large (~175MB for a 4,400-session org), so the LRU is tiny:
big enough for one org's two ignore_outliers variants. Treat bundle
contents as read-only -- they're shared across requests.
"""
import threading
from collections import OrderedDict

from speedhive.utils.lap_analysis import (
    _compute_laps_and_enriched_from_payloads,
    dedupe_session_ids,
)

# Two live orgs x two variants (outliers kept / ignored); fewer thrashes and
# rebuilds (~20 s, under the global lock) block stats pages for every org.
_MAX_BUNDLES = 4
_lock = threading.Lock()
_cache: "OrderedDict[tuple, tuple]" = OrderedDict()


def _data_stamp(storage, org_id):
    with storage.connect() as conn:
        laps_row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(saved_at), '') FROM session_laps WHERE org_id = ?",
            (org_id,),
        ).fetchone()
        results_row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(saved_at), '') FROM session_results WHERE org_id = ?",
            (org_id,),
        ).fetchone()
    return (tuple(laps_row), tuple(results_row))


def get_org_analysis(storage, org_id, ignore_outliers):
    """Return the org's analysis bundle, computed once per data version:

    {"laps_by_driver": ..., "enriched": ..., "results_payloads": ...}

    laps_by_driver/enriched are what compute_laps_and_enriched_from_storage
    returns; results_payloads has duplicated sessions already removed, ready
    for start/win/podium counting. Contents are shared -- do not mutate.
    """
    key = (int(org_id), bool(ignore_outliers))
    stamp = _data_stamp(storage, org_id)
    with _lock:
        hit = _cache.get(key)
        if hit is not None and hit[0] == stamp:
            _cache.move_to_end(key)
            return hit[1]

        # Build inside the lock: concurrent cold requests wait for one build
        # instead of each spending ~20s and several hundred MB repeating it.
        sessions = storage.load_session_payloads(org_id)
        results_payloads = storage.load_results_payloads(org_id)
        laps_payloads = storage.load_laps_payloads(org_id)
        keep_sids = dedupe_session_ids(results_payloads, laps_payloads)
        results_payloads = {sid: rows for sid, rows in results_payloads.items() if sid in keep_sids}
        laps_by_driver, enriched = _compute_laps_and_enriched_from_payloads(
            sessions,
            results_payloads,
            laps_payloads,
            ignore_outliers=ignore_outliers,
            keep_sids=keep_sids,
        )
        bundle = {
            "laps_by_driver": laps_by_driver,
            "enriched": enriched,
            "results_payloads": results_payloads,
        }
        _cache[key] = (stamp, bundle)
        while len(_cache) > _MAX_BUNDLES:
            _cache.popitem(last=False)
        return bundle


_memo_lock = threading.Lock()


def bundle_memo(bundle, name, compute):
    """Compute something derived from a bundle once and keep it on the
    bundle, so it is dropped with the bundle when the data changes. For
    derived values only (never mutate the bundle's own contents)."""
    memo = bundle.setdefault("_memo", {})
    with _memo_lock:
        if name not in memo:
            memo[name] = compute()
        return memo[name]


# Lap Records page: scanning every session's announcements costs ~1.7s for a
# big org, and the answer only changes when data is synced or stats are
# recalculated, so results are kept per filter set until either happens.
_MAX_LAP_RECORD_ENTRIES = 32
_lap_records_lock = threading.Lock()
_lap_records_cache: "OrderedDict[tuple, tuple]" = OrderedDict()


def _lap_records_stamp(storage, org_id):
    with storage.connect() as conn:
        stats_row = conn.execute(
            "SELECT COALESCE(MAX(calculated_at), '') FROM org_stats WHERE org_id = ?",
            (org_id,),
        ).fetchone()
        ann_row = conn.execute(
            "SELECT COUNT(*), COALESCE(MAX(saved_at), '') FROM session_announcements WHERE org_id = ?",
            (org_id,),
        ).fetchone()
    return (tuple(stats_row), tuple(ann_row))


def cached_lap_records(storage, org_id, filters, compute, cache_if=None):
    """Return compute() for (org_id, filters), reusing the last answer until
    stats are recalculated or new announcements are synced."""
    key = (int(org_id), tuple(filters))
    stamp = _lap_records_stamp(storage, org_id)
    with _lap_records_lock:
        hit = _lap_records_cache.get(key)
        if hit is not None and hit[0] == stamp:
            _lap_records_cache.move_to_end(key)
            return hit[1]
    value = compute()
    if cache_if is not None and not cache_if(value):
        return value
    with _lap_records_lock:
        _lap_records_cache[key] = (stamp, value)
        while len(_lap_records_cache) > _MAX_LAP_RECORD_ENTRIES:
            _lap_records_cache.popitem(last=False)
    return value


def clear_lap_records_cache(org_id=None):
    with _lap_records_lock:
        if org_id is None:
            _lap_records_cache.clear()
            return
        for key in [k for k in _lap_records_cache if k[0] == int(org_id)]:
            del _lap_records_cache[key]
