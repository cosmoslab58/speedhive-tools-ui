"""Unit tests for app.driver_stats, the shared helpers behind the Stats pages,
the driver report and the lap-times page."""
import os
import sys
import tempfile

import pytest

if "app" not in sys.modules:
    # Run on its own: importing app.driver_stats imports the app package,
    # which must never point at a real data dir. (When test_app.py runs
    # first it has already imported the app with its own temp dir, and
    # nothing here may touch that, so this happens only when needed.)
    _tmp = tempfile.mkdtemp(prefix="speedhive-test-")
    for _key, _value in (
        ("SPEEDHIVE_DATA_DIR", _tmp),
        ("SPEEDHIVE_DB_PATH", os.path.join(_tmp, "test.db")),
        ("SPEEDHIVE_UI_PASSWORD", "test-password"),
        ("FLASK_SECRET_KEY", "test-secret-key"),
    ):
        os.environ.setdefault(_key, _value)


@pytest.fixture(scope="module")
def ds():
    import app.driver_stats

    return app.driver_stats


def _lap(n, t, pit=False):
    return {"lapNumber": n, "lapTime": t, "inPit": pit, "position": 1}


# ---- finding 10: one lap-time format


def test_format_lap_always_minutes_and_three_decimals(ds):
    assert ds.format_lap(80.3) == "1:20.300"
    assert ds.format_lap(80.557) == "1:20.557"
    assert ds.format_lap(48.1234) == "0:48.123"
    assert ds.format_lap(59.9996) == "1:00.000"
    assert ds.format_lap(None) == "N/A"
    assert ds.format_lap_value("01:20.3") == "1:20.300"
    assert ds.format_lap_value("80.3") == "1:20.300"
    assert ds.format_lap_value("") is None


# ---- finding 2: best lap ignores timing glitches


def test_valid_best_lap_drops_glitch_laps(ds):
    assert ds.valid_best_lap([8.042, 85.0, 90.0, 91.0]) == 85.0
    assert ds.valid_best_lap([8.042, 81.0]) == 81.0
    assert ds.valid_best_lap([81.0]) == 81.0
    assert ds.valid_best_lap([]) is None


# ---- findings 7 and 8: real lap numbers, one shared filter


def test_summarize_lap_rows_keeps_real_lap_numbers_and_shared_filter(ds):
    rows = [
        _lap(1, "01:36.000"),
        _lap(2, "01:21.000"),
        _lap(3, "08.042"),
        _lap(4, "01:21.200"),
        _lap(5, "02:00.000", pit=True),
        _lap(6, "01:21.100"),
        _lap(7, "01:21.300"),
    ]
    laps, stats = ds.summarize_lap_rows(rows, ignore_outliers=True)
    assert [lap["number"] for lap in laps] == [1, 2, 3, 4, 5, 6, 7]
    assert laps[0]["excluded"] == "Start"
    assert laps[4]["excluded"] == "Pit"
    assert laps[2]["is_outlier"] is True
    assert [lap["number"] for lap in laps if lap["counted"]] == [2, 4, 6, 7]
    assert stats["lap_count"] == 4
    assert stats["best"] == 81.0
    assert laps[1]["is_best"] is True
    assert laps[1]["display"] == "1:21.000"

    # Outliers kept: the glitch counts toward the mean but is never "best"
    _laps, stats_all = ds.summarize_lap_rows(rows, ignore_outliers=False)
    assert stats_all["lap_count"] == 5
    assert stats_all["best"] == 81.0


def test_summarize_lap_rows_matches_library_session_stats(ds):
    """The report's per-session numbers must equal the library's enriched
    stats, which drop lap 1 and pit laps and then filter outliers."""
    from speedhive.utils.lap_analysis import _compute_laps_and_enriched_from_payloads

    rows = [_lap(1, "01:36.000"), _lap(2, "01:21.000"), _lap(3, "08.042"),
            _lap(4, "01:21.200"), _lap(5, "02:00.000", pit=True), _lap(6, "01:21.100")]
    _by_driver, enriched = _compute_laps_and_enriched_from_payloads(
        {"1": {}}, {"1": [{"position": 1, "name": "A"}]}, {"1": rows}, ignore_outliers=True
    )
    entry = enriched["session1_pos1"]
    _laps, stats = ds.summarize_lap_rows(rows, ignore_outliers=True)
    assert stats["lap_count"] == entry["lap_count"]
    assert abs(stats["mean"] - entry["mean"]) < 1e-9
    assert abs(stats["cv"] - entry["cv"]) < 1e-9


# ---- finding 11: a fair trend


def test_consistency_trend_compares_first_and_last_thirds(ds):
    trend = ds.consistency_trend([1.0, 1.0, 9.0, 5.0, 5.0, 2.0])
    assert trend["group_size"] == 2
    assert trend["first"] == 1.0
    assert trend["last"] == 3.5
    assert trend["direction"] == "declining"
    assert ds.consistency_trend([3.0, 1.0])["direction"] == "improving"
    assert ds.consistency_trend([2.0])["direction"] is None


# ---- findings 3, 4, 5: one directory for every count


def _results_fixture():
    session_map = {
        "1": {"name": "Race 1", "type": "race"},
        "2": {"name": "Race 2", "type": "race"},
        "3": {"name": "Qualifying", "type": "qualify"},
        "4": {"name": "Race 4", "type": "race"},
    }
    results = {
        "1": [
            {"position": 1, "name": "Tom Diehm", "status": "Normal", "positionInClass": 1, "resultClass": "F500"},
            {"position": 2, "name": "Pat Smith/ Lee Jones", "status": "Normal", "positionInClass": 2, "resultClass": "F500"},
        ],
        "2": [
            {"position": 1, "name": "Thomas Diehm", "status": "Normal", "positionInClass": 1, "resultClass": "F500"},
            {"position": 2, "name": "Pat Smith/ Lee Jones", "status": "DNF", "positionInClass": 2, "resultClass": "F500"},
        ],
        "3": [
            {"position": 1, "name": "Tom Diehm", "status": "Normal", "positionInClass": 1, "resultClass": "F500"},
        ],
        "4": [
            {"position": 1, "name": "Tom Diehm", "status": "DNS", "positionInClass": 1, "resultClass": "F500"},
            {"position": 2, "name": "Pat Smith/ Lee Jones", "status": "Normal", "positionInClass": 1, "resultClass": "F500"},
        ],
    }
    return results, session_map


def test_driver_directory_merges_spellings_counts_races_only_and_ranks(ds):
    results, session_map = _results_fixture()
    directory = ds.build_driver_directory(results, session_map)
    rows = {r["name"]: r for r in directory["drivers"]}
    assert directory["total_drivers"] == 2
    tom = rows["Tom Diehm"]
    assert sorted(tom["aliases"]) == ["Thomas Diehm", "Tom Diehm"]
    # two race starts (qualifying and the DNS don't count), both wins
    assert (tom["starts"], tom["wins"], tom["podiums"]) == (2, 2, 2)
    pat = rows["Pat Smith/ Lee Jones"]
    # DNF is a start but not a podium
    assert (pat["starts"], pat["wins"], pat["podiums"]) == (3, 1, 2)
    assert pat["starts_rank"] == 1 and tom["starts_rank"] == 2
    assert tom["wins_rank"] == 1 and pat["wins_rank"] == 2


def test_wins_page_rows_come_from_the_directory(ds):
    results, session_map = _results_fixture()
    directory = ds.build_driver_directory(results, session_map)
    wins = ds.wins_podiums_from_directory(directory, min_starts=3)
    assert [r["name"] for r in wins["most_wins"]] == ["Pat Smith/ Lee Jones"]
    wins_all = ds.wins_podiums_from_directory(directory, min_starts=1)
    by_name = {r["name"]: r for r in wins_all["most_wins"]}
    for row in directory["drivers"]:
        assert (by_name[row["name"]]["starts"], by_name[row["name"]]["wins"]) == (row["starts"], row["wins"])


def test_find_directory_row_by_any_spelling(ds):
    results, session_map = _results_fixture()
    directory = ds.build_driver_directory(results, session_map)
    assert ds.find_directory_row(directory, ["Thomas Diehm"])["name"] == "Tom Diehm"
    assert ds.find_directory_row(directory, ["tom  DIEHM"])["name"] == "Tom Diehm"
    assert ds.find_directory_row(directory, ["Nobody"]) is None


def test_drivers_table_has_one_row_per_person_with_cv_joined(ds):
    results, session_map = _results_fixture()
    directory = ds.build_driver_directory(results, session_map)
    clustered = {
        "Thomas Diehm": {"aliases": ["Thomas Diehm"], "cv": 0.02, "lap_count": 50},
        "Tom Diehm": {"aliases": ["Tom Diehm"], "cv": 0.03, "lap_count": 20},
    }
    rows = ds.directory_table_rows(directory, clustered, {"Thomas Diehm": 1, "Tom Diehm": 2})
    names = [r["name"] for r in rows]
    assert len(names) == len(set(names)) == 2
    tom = next(r for r in rows if r["name"] == "Tom Diehm")
    assert tom["starts"] == 2
    assert tom["cv_pct"] == 2.0  # the cluster with more laps


# ---- finding 1: class rank from resultClass


def test_class_rankings_use_result_class_and_merge_people(ds):
    results, session_map = _results_fixture()
    enriched = {
        # no class on the entries themselves, as in the real bundle
        "session1_pos1": {"name": "Tom Diehm", "raw_laps": [70.0, 7.0, 70.5]},
        "session1_pos2": {"name": "Pat Smith/ Lee Jones", "raw_laps": [71.0, 71.5]},
        "session2_pos1": {"name": "Thomas Diehm", "raw_laps": [69.5, 70.0]},
        "session3_pos1": {"name": "Tom Diehm", "raw_laps": [60.0, 60.5]},  # qualifying: not a race
    }
    person_of = {"Tom Diehm": "Tom Diehm", "Thomas Diehm": "Tom Diehm", "Pat Smith/ Lee Jones": "Pat Smith/ Lee Jones"}
    rankings = ds.class_best_lap_rankings(enriched, results, session_map, {"aliases": {}}, person_of)
    assert ds.UNKNOWN_CLASS not in rankings
    assert rankings["F500"] == [("Tom Diehm", 69.5), ("Pat Smith/ Lee Jones", 71.0)]


def test_class_key_resolves_aliases_and_ambiguous_tokens(ds):
    alias_map = {"aliases": {"SPEC MIATA": "SM"}, "always_review": ["GT"]}
    assert ds.class_key("Spec  Miata", alias_map) == "SM"
    assert ds.class_key("sm", alias_map) == "SM"
    assert ds.class_key("GT", alias_map) == ds.UNKNOWN_CLASS
    assert ds.class_key(None, alias_map) == ds.UNKNOWN_CLASS
