import json
import os
import sys
import tempfile
from pathlib import Path

import pytest

# Add parent directory of tests folder to Python path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# We set the environment variables before importing app to isolate the database
@pytest.fixture(scope="module", autouse=True)
def setup_test_env():
    # Create a temporary directory for data
    with tempfile.TemporaryDirectory() as tmpdir:
        db_path = Path(tmpdir) / "test_speedhive.db"
        os.environ["SPEEDHIVE_DB_PATH"] = str(db_path)
        os.environ["SPEEDHIVE_DATA_DIR"] = tmpdir
        os.environ["SPEEDHIVE_UI_PASSWORD"] = "test-password"
        os.environ["FLASK_SECRET_KEY"] = "test-secret-key"
        os.environ["SPEEDHIVE_INSECURE_COOKIES"] = "1"  # the test client speaks plain http
        yield
        # Cleanup is handled by TemporaryDirectory

@pytest.fixture
def client():
    """A logged-in client (the whole UI sits behind the site password)."""
    from app import UI_PASSWORD, app
    app.config["TESTING"] = True
    app.config["CSRF_ENABLED"] = False  # covered by its own tests below
    with app.test_client() as client:
        client.post("/login", data={"password": UI_PASSWORD})
        yield client

@pytest.fixture
def anon_client():
    from app import app
    app.config["TESTING"] = True
    app.config["CSRF_ENABLED"] = False
    with app.test_client() as client:
        yield client

def test_login_required_for_ui(anon_client):
    """Anonymous UI requests are sent to the login page."""
    resp = anon_client.get("/")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]

def test_public_track_records_feed_stays_open(anon_client):
    """The curated feed and CI sync endpoints must not require a login."""
    # Not login redirects: an org with no curated file is a 404 (so the
    # consuming site falls back to its own copy), and the sync status only
    # answers for orgs this install tracks.
    resp = anon_client.get("/org/123/track-records/curated.json")
    assert resp.status_code == 404
    assert resp.headers["Access-Control-Allow-Origin"] == "*"
    resp = anon_client.get("/org/123/track-records/update/status")
    assert resp.status_code == 404

def test_login_wrong_password(anon_client):
    resp = anon_client.post("/login", data={"password": "nope"})
    assert resp.status_code == 200
    assert b"Incorrect password" in resp.data

def test_login_and_logout(anon_client):
    from app import UI_PASSWORD
    resp = anon_client.post("/login", data={"password": UI_PASSWORD})
    assert resp.status_code == 302
    resp = anon_client.get("/")
    assert resp.status_code == 200
    resp = anon_client.post("/logout")
    assert resp.status_code == 302
    resp = anon_client.get("/")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]

def test_add_organization_requires_login(anon_client):
    resp = anon_client.get("/organizations/add")
    assert resp.status_code == 302
    assert "/login" in resp.headers["Location"]

def test_add_organization_page_and_validation(client):
    resp = client.get("/organizations/add")
    assert resp.status_code == 200
    assert b"Add organization" in resp.data
    # non-numeric input is rejected before any Speedhive lookup happens
    resp = client.post("/organizations/add", data={"org_id": "not-a-number"})
    assert resp.status_code == 200
    assert b"numeric" in resp.data

def test_track_records_ndjson_import_export_roundtrip(client):
    import io
    import json as jsonlib
    rec1 = {"classAbbreviation": "FP", "lapTime": "1:13.325", "driverName": "Jerry Morlewski", "date": "2026-05-24", "marque": "Triumph"}
    rec2 = {"classAbbreviation": "GT1", "lapTime": "1:08.001", "driverName": "Test Driver", "date": "2020-08-01"}
    ndjson = (jsonlib.dumps(rec1) + "\n" + jsonlib.dumps(rec2) + "\n").encode()

    resp = client.post("/org/555/track-records/curated/import",
                       data={"file": (io.BytesIO(ndjson), "records.ndjson"), "mode": "merge"},
                       content_type="multipart/form-data", follow_redirects=False)
    assert resp.status_code == 302
    assert "Imported+2" in resp.headers["Location"] or "Imported%202" in resp.headers["Location"]

    # re-import: both are duplicates now
    resp = client.post("/org/555/track-records/curated/import",
                       data={"file": (io.BytesIO(ndjson), "records.ndjson"), "mode": "merge"},
                       content_type="multipart/form-data")
    assert "skipped" in resp.headers["Location"]

    resp = client.get("/org/555/track-records/curated.ndjson")
    assert resp.status_code == 200
    lines = [jsonlib.loads(line) for line in resp.get_data(as_text=True).strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["classAbbreviation"] == "FP"

    # replace mode shrinks the list to the file contents
    resp = client.post("/org/555/track-records/curated/import",
                       data={"file": (io.BytesIO((jsonlib.dumps(rec2) + "\n").encode()), "r.ndjson"), "mode": "replace"},
                       content_type="multipart/form-data")
    resp = client.get("/org/555/track-records/curated.ndjson")
    lines = resp.get_data(as_text=True).strip().splitlines()
    assert len(lines) == 1

def test_track_records_ndjson_import_rejects_bad_lines(client):
    import io
    bad = b'{"classAbbreviation": "FP", "lapTime": "not-a-time", "driverName": "X", "date": "2026-01-01"}\n'
    resp = client.post("/org/556/track-records/curated/import",
                       data={"file": (io.BytesIO(bad), "bad.ndjson"), "mode": "merge"})
    assert "error=" in resp.headers["Location"]
    # nothing was written
    resp = client.get("/org/556/track-records/curated.ndjson")
    assert resp.get_data(as_text=True).strip() == ""


def test_operations_lists_multiple_dump_snapshots(client, monkeypatch):
    import json as jsonlib

    import app as app_module

    saved_at_values = iter([
        "2026-07-15T21:30:00Z",
        "2026-07-16T21:30:00Z",
    ])

    def fake_export_db_dump(storage, org_id, output_dir, max_events=None):
        saved_at = next(saved_at_values)
        output_dir.mkdir(parents=True, exist_ok=True)
        manifest = {
            "org_id": org_id,
            "saved_at": saved_at,
            "events_count": 1,
            "sessions_count": 2,
            "laps_records_count": 3,
        }
        (output_dir / "manifest.json").write_text(jsonlib.dumps(manifest), encoding="utf-8")
        (output_dir / "events.ndjson").write_text("{}", encoding="utf-8")
        return {"path": str(output_dir), **manifest}

    monkeypatch.setattr(app_module, "export_db_dump", fake_export_db_dump)

    first = client.post("/org/777/dumps", data={"max_events": "25"}, follow_redirects=False)
    assert first.status_code == 302
    second = client.post("/org/777/dumps", data={"max_events": "25"}, follow_redirects=False)
    assert second.status_code == 302

    latest_manifest = app_module.DUMPS_ROOT / "777" / "manifest.json"
    archive_manifest = app_module.DUMPS_ROOT / "777" / "history" / "20260715T213000Z" / "manifest.json"
    assert latest_manifest.exists()
    assert archive_manifest.exists()

    ops = client.get("/org/777/operations")
    assert ops.status_code == 200
    assert ops.data.count(b"</i>Download") == 2
    assert ops.data.count(b'onsubmit="return confirm(\'Delete this backup') == 2
    assert b"Latest" in ops.data

    latest_zip = client.get("/org/777/dumps/latest.zip")
    assert latest_zip.status_code == 200
    assert latest_zip.mimetype == "application/zip"

    archive_zip = client.get("/org/777/dumps/20260715T213000Z.zip")
    assert archive_zip.status_code == 200
    assert archive_zip.mimetype == "application/zip"

    delete_archive = client.post("/org/777/dumps/20260715T213000Z/delete", follow_redirects=False)
    assert delete_archive.status_code == 302
    assert not archive_manifest.exists()

    ops_after_archive_delete = client.get("/org/777/operations")
    assert ops_after_archive_delete.status_code == 200
    assert ops_after_archive_delete.data.count(b"</i>Download") == 1
    assert ops_after_archive_delete.data.count(b'onsubmit="return confirm(\'Delete this backup') == 1

    delete_latest = client.post("/org/777/dumps/delete", follow_redirects=False)
    assert delete_latest.status_code == 302
    assert not latest_manifest.exists()

    ops_after_latest_delete = client.get("/org/777/operations")
    assert ops_after_latest_delete.status_code == 200
    assert b"No backups yet." in ops_after_latest_delete.data

def test_app_home_route(client):
    """Test that the home page (dashboard) renders successfully."""
    resp = client.get("/")
    assert resp.status_code == 200
    assert b"Speedhive" in resp.data
    # Check that search interface/manual ID input is present
    assert b"Organization ID" in resp.data

def test_track_records_redirect(client):
    """Test that track-records route redirects to the Lap Records page with proper parameters."""
    resp = client.get("/track-records?org_id=123&classification=Kart")
    assert resp.status_code == 302
    assert "/org/123/lap-records" in resp.headers["Location"]
    assert "classification=Kart" in resp.headers["Location"]

def test_org_search_redirect(client):
    """Test that org-search route redirects to index."""
    resp = client.get("/org-search?org_id=456")
    assert resp.status_code == 302
    assert "org_id=456" in resp.headers["Location"]

    resp_empty = client.get("/org-search")
    assert resp_empty.status_code == 302
    assert resp_empty.headers["Location"] == "/" or resp_empty.headers["Location"].endswith("/")

def test_driver_search_redirect(client):
    """Test driver-search redirecting back to dashboard with search queries."""
    resp = client.get("/driver-search?org_id=789&q=John")
    assert resp.status_code == 302
    assert "org_id=789" in resp.headers["Location"]
    assert "q=John" in resp.headers["Location"]

def test_org_stats_invalid(client):
    """Test that stats page with an invalid org ID redirects to index with an error."""
    resp = client.get("/org/invalid_id/stats")
    assert resp.status_code == 302
    assert "error=" in resp.headers["Location"]

def test_org_operations_invalid(client):
    """Test that operations page with an invalid org ID redirects to index with an error."""
    resp = client.get("/org/invalid_id/operations")
    assert resp.status_code == 302
    assert "error=" in resp.headers["Location"]

def test_event_page_missing(client):
    """Test that requesting a missing event returns 404."""
    resp = client.get("/event/999999")
    assert resp.status_code == 404
    assert b"not found" in resp.data

def test_session_page_missing(client):
    """Test that requesting a missing session returns 404."""
    resp = client.get("/session/999999")
    assert resp.status_code == 404
    assert b"not found" in resp.data

def test_driver_laps_page_missing(client):
    """Test that requesting a missing driver laps returns 404."""
    resp = client.get("/session/999999/driver/123/laps")
    assert resp.status_code == 404
    assert b"not found" in resp.data

def test_upload_local_dump_success(client, monkeypatch):
    """Test importing an offline ZIP dump successfully."""
    import io
    import zipfile
    
    # Mock import_dump_to_storage
    mock_summary = {"events": 5, "sessions": 10, "results": 20, "laps": 100, "announcements": 2}
    import speedhive.workflows.import_sqlite_dump as import_module
    monkeypatch.setattr(
        import_module,
        "import_dump_to_storage",
        lambda org, dump_dir, storage: mock_summary
    )

    # Create dummy ZIP in memory
    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("777/events.ndjson", '{"id": 1, "name": "Event 1"}\n')
        zf.writestr("777/sessions.ndjson", '{"id": 10}\n')

    zip_buffer.seek(0)
    
    # POST file upload
    resp = client.post(
        "/org/777/dumps/import",
        data={"file": (zip_buffer, "test_dump.zip")},
        content_type="multipart/form-data",
        follow_redirects=False
    )
    assert resp.status_code == 302
    assert "notice=" in resp.headers["Location"]
    import urllib.parse
    decoded_location = urllib.parse.unquote_plus(resp.headers["Location"])
    assert "Backup restored" in decoded_location


def test_settings_page_overrides_and_fallback(client, monkeypatch):
    import json as jsonlib

    from speedhive.settings import get_org_env_var, get_org_env_var_override

    from app import data_root

    org_id = 777
    config_file = Path(data_root) / "orgs" / str(org_id) / "settings.json"
    if config_file.exists():
        config_file.unlink()

    # 1. Fetch settings page
    resp = client.get(f"/org/{org_id}/settings")
    assert resp.status_code == 200
    assert b"General Settings" in resp.data
    assert b"anthropic_api_key" in resp.data and b"gemini" not in resp.data.lower()

    # Set a global environment variable for fallback testing
    monkeypatch.setenv("RESEND_API_KEY", "re_global_key")
    monkeypatch.setenv("ANTHROPIC_MODEL", "claude-haiku-5-5")

    # Before override, should resolve to global or None
    assert get_org_env_var("RESEND_API_KEY", org_id) == "re_global_key"
    assert get_org_env_var_override("RESEND_API_KEY", org_id) is None

    # 2. Save an override
    post_data = {
        "enabled": "on",
        "de_duplicate": "on",
        "resend_api_key": "re_org_key_777",
        "from_email": "org@domain.com",
        "to_emails": "recipient@domain.com",
        "anthropic_api_key": "sk-ant-org-key",
        "anthropic_model": "claude-sonnet-5-5",
        "alias_map_json": '{"aliases": {}, "always_review": []}',
        "parser_engine": "llm"
    }
    resp = client.post(f"/org/{org_id}/settings", data=post_data)
    assert resp.status_code == 200
    assert b"Settings saved." in resp.data

    # Check config.json contents
    assert config_file.exists()
    with open(config_file) as f:
        config = jsonlib.load(f)
    assert config["overrides"]["RESEND_API_KEY"] == "re_org_key_777"
    assert config["overrides"]["ANTHROPIC_MODEL"] == "claude-sonnet-5-5"
    assert config["overrides"]["ANTHROPIC_API_KEY"] == "sk-ant-org-key"

    # Check effective settings
    assert get_org_env_var("RESEND_API_KEY", org_id) == "re_org_key_777"
    assert get_org_env_var_override("RESEND_API_KEY", org_id) == "re_org_key_777"

    # Other orgs still fall back to the global key
    assert get_org_env_var("RESEND_API_KEY", 888) == "re_global_key"
    assert get_org_env_var_override("RESEND_API_KEY", 888) is None

    # 3. Revert override (clear fields)
    post_data["resend_api_key"] = ""
    post_data["anthropic_model"] = ""
    resp = client.post(f"/org/{org_id}/settings", data=post_data)
    assert resp.status_code == 200

    # Key should be removed from overrides
    with open(config_file) as f:
        config = jsonlib.load(f)
    assert "RESEND_API_KEY" not in config.get("overrides", {})
    assert "ANTHROPIC_MODEL" not in config.get("overrides", {})

    # Resolves to global/fallback again
    assert get_org_env_var("RESEND_API_KEY", org_id) == "re_global_key"
    assert get_org_env_var_override("RESEND_API_KEY", org_id) is None
    assert get_org_env_var("ANTHROPIC_MODEL", org_id) == "claude-haiku-5-5"


def test_auto_notify_sends_email_for_pending_candidates(monkeypatch):
    """Regression test for a NameError that silently swallowed every
    auto-notification: _auto_notify_for_org referenced an undefined `p`
    instead of computing it via paths_for_org, so the review-queue email
    never actually sent even when everything was configured correctly."""
    from speedhive.stores.track_records import paths_for_org
    from speedhive.workflows.track_records import curation as track_records

    from app import data_root
    from app.notifications import _auto_notify_for_org

    org_id = 555
    settings_file = Path(data_root) / "orgs" / str(org_id) / "settings.json"
    settings_file.parent.mkdir(parents=True, exist_ok=True)
    settings_file.write_text(json.dumps({
        "notifications": {"enabled": True, "de_duplicate": True},
        "overrides": {
            "RESEND_API_KEY": "re_test_key",
            "NOTIFICATION_FROM_EMAIL": "from@domain.com",
            "NOTIFICATION_TO_EMAILS": "to@domain.com",
        },
    }))

    p = paths_for_org(Path(data_root) / "orgs", org_id)
    track_records.save_candidates(p, {
        "generated_at": "2026-01-01T00:00:00Z",
        "org_id": org_id,
        "candidates": [{
            "action": "new_record",
            "proposed": {"classAbbreviation": "FA", "lapTime": "1:01.861", "date": "2026-01-01"},
        }],
    })

    sent = {}

    def fake_send(org_id_int, candidates, resend_api_key, from_email, to_emails):
        sent["called"] = True
        sent["candidates"] = candidates
        return {"id": "fake-email-id"}

    monkeypatch.setattr("app.notifications._send_resend_notification", fake_send)

    _auto_notify_for_org(org_id)

    assert sent.get("called") is True, "the NameError bug would have prevented this from ever being reached"
    assert len(sent["candidates"]) == 1

    # De-duplication: a second call with the same pending candidates must not re-send.
    sent.clear()
    _auto_notify_for_org(org_id)
    assert "called" not in sent


def test_send_resend_notification_sets_real_user_agent(monkeypatch):
    """Regression test: Cloudflare in front of api.resend.com rejects
    requests carrying urllib's default "Python-urllib/x.y" User-Agent with a
    403 (Cloudflare error 1010) -- the request must always carry an
    explicit, real User-Agent header."""
    import urllib.request

    from app.notifications import _send_resend_notification

    captured = {}

    class FakeResponse:
        def read(self):
            return b'{"id": "fake-id"}'

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=None):
        captured["request"] = req
        captured["timeout"] = timeout
        return FakeResponse()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    result = _send_resend_notification(
        30476,
        [{"action": "new_record", "proposed": {}}],
        "re_fake_key",
        "from@domain.com",
        ["to@domain.com"],
    )

    assert result == {"id": "fake-id"}
    user_agent = captured["request"].get_header("User-agent")
    assert user_agent, "must send an explicit User-Agent -- Cloudflare blocks urllib's default"
    assert "python-urllib" not in user_agent.lower()
    assert captured["timeout"] == 20, "a hung Resend call must not hang the scan thread"


def test_select_classes_for_chart_no_selection_falls_back_to_top_8():
    from app.routes.stats import MAX_DISPLAYED_CLASSES, _select_classes_for_chart

    chart_data = {
        "years": [2024, 2025],
        "classes": [f"C{i}" for i in range(10)],  # already volume-sorted
        "series": {f"C{i}": [60 + i, 61 + i] for i in range(10)},
        "counts": {f"C{i}": [5, 5] for i in range(10)},
    }

    result = _select_classes_for_chart(chart_data, [])
    assert result["classes"] == [f"C{i}" for i in range(MAX_DISPLAYED_CLASSES)]
    assert set(result["series"].keys()) == set(result["classes"])
    assert result["years"] == [2024, 2025]


def test_select_classes_for_chart_explicit_selection_preserves_volume_order():
    from app.routes.stats import _select_classes_for_chart

    chart_data = {
        "years": [2024],
        "classes": ["FA", "GT1", "SM", "IT7"],
        "series": {"FA": [60], "GT1": [70], "SM": [80], "IT7": [90]},
        "counts": {"FA": [5], "GT1": [5], "SM": [5], "IT7": [5]},
    }

    # Selected out of volume-sorted order -- output must still follow the
    # original (volume-sorted) order, not the selection order.
    result = _select_classes_for_chart(chart_data, ["IT7", "FA"])
    assert result["classes"] == ["FA", "IT7"]
    assert result["series"] == {"FA": [60], "IT7": [90]}


def test_select_classes_for_chart_truncates_selection_to_8():
    from app.routes.stats import MAX_DISPLAYED_CLASSES, _select_classes_for_chart

    classes = [f"C{i}" for i in range(12)]
    chart_data = {
        "years": [2024],
        "classes": classes,
        "series": {c: [60] for c in classes},
        "counts": {c: [5] for c in classes},
    }

    result = _select_classes_for_chart(chart_data, classes)  # select all 12
    assert len(result["classes"]) == MAX_DISPLAYED_CLASSES
    assert result["classes"] == classes[:MAX_DISPLAYED_CLASSES]


def test_class_pace_settings_route_persists_config(client):
    org_id = 888
    resp = client.post(
        f"/org/{org_id}/stats/class-pace/settings",
        data={
            "class_pace_classes": ["FA", "GT1"],
            "class_pace_regression": "on",
            "session_types": ["race"],
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert f"/org/{org_id}/stats/class-pace" in resp.headers["Location"]
    assert "session_types=race" in resp.headers["Location"]

    from app import data_root
    settings_file = Path(data_root) / "orgs" / str(org_id) / "settings.json"
    with open(settings_file) as f:
        config = json.load(f)

    assert config["class_pace"] == {
        "classes": ["FA", "GT1"],
        "regression": True,
    }


def test_org_participation_page_renders(client):
    resp = client.get("/org/999999/stats/participation")
    assert resp.status_code == 200
    assert b"No Synced Data Yet" in resp.data


def test_org_most_improved_page_renders(client):
    resp = client.get("/org/999999/stats/most-improved")
    assert resp.status_code == 200
    assert b"No Synced Data Yet" in resp.data


def test_org_wins_podiums_page_renders(client):
    resp = client.get("/org/999999/stats/wins-podiums")
    assert resp.status_code == 200
    assert b"No Synced Data Yet" in resp.data


def test_generate_class_pace_redirect_to_participation(client):
    resp = client.post(
        "/org/999999/stats/class-pace/generate",
        data={"redirect_to": "org_participation", "session_types": ["race"]},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "/org/999999/stats/participation" in resp.headers["Location"]


def test_generate_class_pace_redirect_to_falls_back_for_unrecognized_value(client):
    resp = client.post(
        "/org/999999/stats/class-pace/generate",
        data={"redirect_to": "some_other_endpoint_not_allowed", "session_types": ["race"]},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert "/org/999999/stats/class-pace" in resp.headers["Location"]
    assert "participation" not in resp.headers["Location"]


def test_org_stats_drivers_page_renders_without_data(client):
    resp = client.get("/org/999999/stats")
    assert resp.status_code == 200
    assert b"No Synced Data Yet" in resp.data


def test_stats_freshness_no_data():
    from app.routes.stats import stats_freshness
    freshness = stats_freshness(999999)
    assert freshness["stale"] is False
    assert freshness["stats_view_count"] == 0
    assert freshness["stats_calculated_at"] is None


def test_stats_freshness_detects_stale_and_fresh():
    import app as app_module
    from app.routes.stats import _store_org_stats_payload, stats_freshness

    org_id = 424242
    storage = app_module.storage
    # Simulate a sync that finished after the stats were calculated
    _store_org_stats_payload(org_id, "race:ignore_outliers", {"dummy": True})
    with storage.connect() as conn:
        conn.execute(
            "UPDATE org_stats SET calculated_at = ? WHERE org_id = ?",
            ("2026-01-01T00:00:00Z", org_id),
        )
        conn.commit()
    storage.save_refresh_state(org_id, {"last_refresh_at": "2026-06-01T00:00:00Z"}, saved_at="2026-06-01T00:00:00Z")
    assert stats_freshness(org_id)["stale"] is True

    # Recalculating (newer calculated_at) clears the staleness
    _store_org_stats_payload(org_id, "race:ignore_outliers", {"dummy": True})
    assert stats_freshness(org_id)["stale"] is False


def test_stats_freshness_ignores_incidental_variants_and_flags_them_per_variant():
    import app as app_module
    from app.routes.stats import _store_org_stats_payload, stats_freshness

    org_id = 464646
    storage = app_module.storage
    # Fresh primary view, stale incidental variant
    _store_org_stats_payload(org_id, "race:ignore_outliers", {"dummy": True})
    _store_org_stats_payload(org_id, "qualifying", {"dummy": True})
    with storage.connect() as conn:
        conn.execute(
            "UPDATE org_stats SET calculated_at = '2026-01-01T00:00:00Z' WHERE org_id = ? AND session_type = 'qualifying'",
            (org_id,),
        )
        conn.commit()
    storage.save_refresh_state(org_id, {"last_refresh_at": "2026-06-01T00:00:00Z"}, saved_at="2026-06-01T00:00:00Z")
    # Primary is newer than the sync, so the org-level flag is fresh even
    # though an incidental variant is stale
    _store_org_stats_payload(org_id, "race:ignore_outliers", {"dummy": True})
    freshness = stats_freshness(org_id, variant_calculated_at="2026-01-01T00:00:00Z")
    assert freshness["stale"] is False
    assert freshness["variant_stale"] is True


def test_recalc_scope_primary_leaves_incidental_variants_alone(monkeypatch):
    import app as app_module
    from app.routes import stats as stats_module

    org_id = 474747
    storage = app_module.storage
    stats_module._store_org_stats_payload(org_id, "qualifying", {"dummy": True})
    with storage.connect() as conn:
        conn.execute(
            "UPDATE org_stats SET calculated_at = '2026-01-01T00:00:00Z' WHERE org_id = ? AND session_type = 'qualifying'",
            (org_id,),
        )
        conn.commit()

    recalced_keys = []
    monkeypatch.setattr(stats_module, "_recalc_consistency_stats", lambda o, t, i: recalced_keys.append(("consistency", tuple(t), i)))
    monkeypatch.setattr(stats_module, "_recalc_wins_podiums", lambda o: recalced_keys.append(("wins_podiums",)))
    monkeypatch.setattr(stats_module, "_recalc_driver_directory", lambda o: recalced_keys.append(("driver_directory",)))
    monkeypatch.setattr(stats_module, "_recalc_most_improved", lambda o, t, i: recalced_keys.append(("most_improved", tuple(t), i)))
    monkeypatch.setattr(stats_module, "_recalc_class_pace", lambda o, t, i: recalced_keys.append(("class_pace", tuple(t), i)))

    recalculated, failures, pruned = stats_module._recalc_all_stats_for_org(org_id, scope="primary")
    assert recalculated == 5
    assert failures == []
    assert pruned == 0
    # The incidental variant was neither recalculated nor deleted
    assert not any(k[0] == "consistency" and k[1] == ("qualifying",) for k in recalced_keys)
    with storage.connect() as conn:
        row = conn.execute(
            "SELECT calculated_at FROM org_stats WHERE org_id = ? AND session_type = 'qualifying'", (org_id,)
        ).fetchone()
    assert row is not None and row["calculated_at"] == "2026-01-01T00:00:00Z"


def test_recalc_scope_all_prunes_abandoned_variants_but_never_primaries(monkeypatch):
    import app as app_module
    from app.routes import stats as stats_module

    org_id = 484848
    storage = app_module.storage
    # Abandoned incidental variant (old, never accessed) and an old primary
    stats_module._store_org_stats_payload(org_id, "qualifying", {"dummy": True})
    stats_module._store_org_stats_payload(org_id, "race:ignore_outliers", {"dummy": True})
    # Recently-accessed incidental variant survives
    stats_module._store_org_stats_payload(org_id, "practice", {"dummy": True})
    with storage.connect() as conn:
        conn.execute(
            "UPDATE org_stats SET calculated_at = '2020-01-01T00:00:00Z', accessed_at = NULL WHERE org_id = ?",
            (org_id,),
        )
        conn.execute(
            "UPDATE org_stats SET accessed_at = '2099-01-01T00:00:00Z' WHERE org_id = ? AND session_type = 'practice'",
            (org_id,),
        )
        conn.commit()

    for name in ("_recalc_consistency_stats", "_recalc_most_improved", "_recalc_class_pace"):
        monkeypatch.setattr(stats_module, name, lambda o, t, i: None)
    for name in ("_recalc_wins_podiums", "_recalc_driver_directory"):
        monkeypatch.setattr(stats_module, name, lambda o: None)

    _recalculated, _failures, pruned = stats_module._recalc_all_stats_for_org(org_id, scope="all")
    assert pruned == 1
    with storage.connect() as conn:
        keys = {r["session_type"] for r in conn.execute("SELECT session_type FROM org_stats WHERE org_id = ?", (org_id,)).fetchall()}
    assert "qualifying" not in keys
    assert "practice" in keys
    assert "race:ignore_outliers" in keys


def test_trigger_while_running_sets_rerun_flag():
    from app.tasks import (
        _get_task,
        _new_recalc_stats_task,
        _update_task,
        trigger_stats_recalc,
    )

    org_id = 494949
    # Simulate an in-flight recalc (row exists with status running, no thread)
    running_id = _new_recalc_stats_task(org_id, scope="primary")
    try:
        result = trigger_stats_recalc(org_id, scope="all")
        assert result is None
        task = _get_task(running_id)
        assert task["rerun_requested"] is True
        assert task["rerun_scope"] == "all"
    finally:
        _update_task(running_id, status="done")


def test_accessed_at_touched_on_cached_page_view(client):
    import app as app_module
    from app.routes.stats import WINS_PODIUMS_CACHE_KEY, _store_org_stats_payload

    org_id = 454545  # seeded with a session by the generate-all test
    storage = app_module.storage
    with storage.connect() as conn:
        storage.save_session(1002, 2002, org_id, {"id": 1002, "name": "Race 2", "type": "race"}, saved_at="2026-01-01T00:00:00Z", conn=conn)
    _store_org_stats_payload(org_id, WINS_PODIUMS_CACHE_KEY, {"most_wins": [], "most_podiums": []})
    with storage.connect() as conn:
        conn.execute(
            "UPDATE org_stats SET accessed_at = NULL WHERE org_id = ? AND session_type = ?",
            (org_id, WINS_PODIUMS_CACHE_KEY),
        )
        conn.commit()

    resp = client.get(f"/org/{org_id}/stats/wins-podiums")
    assert resp.status_code == 200
    with storage.connect() as conn:
        row = conn.execute(
            "SELECT accessed_at FROM org_stats WHERE org_id = ? AND session_type = ?",
            (org_id, WINS_PODIUMS_CACHE_KEY),
        ).fetchone()
    assert row is not None and row["accessed_at"]


def test_recalc_stats_task_runs_and_guards_double_start():
    import time

    from app.tasks import _get_task, trigger_stats_recalc

    org_id = 434343
    task_id = trigger_stats_recalc(org_id)
    assert task_id is not None

    # Wait for the background thread to finish (no synced data -> quick)
    for _ in range(50):
        task = _get_task(task_id)
        if task and task["status"] != "running":
            break
        time.sleep(0.1)
    assert task is not None
    assert task["task_type"] == "recalc_stats"
    assert task["status"] in ("done", "error")

    # A second trigger while nothing is running returns a fresh task id
    second = trigger_stats_recalc(org_id)
    assert second is not None and second != task_id


def test_generate_all_stats_creates_driver_directory_key(client):
    import app as app_module

    org_id = 454545
    storage = app_module.storage
    # Minimal synced session so org_has_sessions() is true
    with storage.connect() as conn:
        storage.save_session(1001, 2001, org_id, {"id": 1001, "name": "Race 1", "type": "race"}, saved_at="2026-01-01T00:00:00Z", conn=conn)
        storage.save_results(1001, 2001, org_id, [{"name": "Test Driver", "status": "Normal", "positionInClass": 1}], saved_at="2026-01-01T00:00:00Z", conn=conn)
        storage.save_laps(1001, 2001, org_id, [], saved_at="2026-01-01T00:00:00Z", conn=conn)

    resp = client.post(f"/org/{org_id}/stats/generate-all", follow_redirects=False)
    assert resp.status_code == 302

    # The recalc runs in a background task now; wait for the row to appear
    import time
    found = False
    for _ in range(50):
        with storage.connect() as conn:
            row = conn.execute(
                "SELECT session_type FROM org_stats WHERE org_id = ? AND session_type = 'driver_directory'",
                (org_id,),
            ).fetchone()
        if row:
            found = True
            break
        time.sleep(0.1)
    assert found, "generate-all should create the driver_directory stats view"


def test_csrf_token_required_on_login_gated_posts():
    from app import UI_PASSWORD, app
    app.config["TESTING"] = True
    app.config["CSRF_ENABLED"] = True
    try:
        with app.test_client() as c:
            c.post("/login", data={"password": UI_PASSWORD})
            assert c.post("/logout").status_code == 400  # no token at all
            with c.session_transaction() as sess:
                sess["_csrf_token"] = "the-token"
            assert c.post("/logout", data={"csrf_token": "wrong"}).status_code == 400
            assert c.post("/logout", data={"csrf_token": "the-token"}).status_code == 302

            # fetch() calls send it as a header instead
            c.post("/login", data={"password": UI_PASSWORD})
            with c.session_transaction() as sess:
                sess["_csrf_token"] = "the-token"
            assert c.post("/logout", headers={"X-CSRFToken": "the-token"}).status_code == 302
    finally:
        app.config["CSRF_ENABLED"] = False


def test_public_sync_endpoint_exempt_from_csrf(anon_client):
    from app import app
    app.config["CSRF_ENABLED"] = True
    try:
        # unknown org: refused by the allow-list, not by CSRF
        assert anon_client.post("/org/123/track-records/update").status_code == 404
    finally:
        app.config["CSRF_ENABLED"] = False


def test_login_next_rejects_offsite_redirects(anon_client):
    from app import UI_PASSWORD
    for evil in ("//evil.com", "/\\evil.com", "/\t/evil.com", "https://evil.com"):
        anon_client.post("/logout")
        resp = anon_client.post("/login", data={"password": UI_PASSWORD, "next": evil})
        assert resp.status_code == 302
        assert "evil.com" not in resp.headers["Location"], evil
    anon_client.post("/logout")
    resp = anon_client.post("/login", data={"password": UI_PASSWORD, "next": "/org/1"})
    assert resp.headers["Location"].endswith("/org/1")


def test_backup_keys_cannot_escape_the_history_dir():
    from app.db import _resolve_dump_dir_for_org
    for bad in ("..", "../..", "a/b", ".", "x/../.."):
        assert _resolve_dump_dir_for_org(1, bad) is None, bad
    assert _resolve_dump_dir_for_org(1, "20260101T000000Z") is not None


def test_stopping_a_finished_task_is_refused(client):
    from app.tasks import _new_task, _update_task
    task_id = _new_task(42, "incremental")
    _update_task(task_id, status="done")
    resp = client.post(f"/refresh/stop/{task_id}")
    assert resp.status_code == 409


def test_refresh_routes_only_answer_for_refresh_tasks(client):
    from app.tasks import _insert_task_locked, _tasks_lock
    with _tasks_lock:
        other = _insert_task_locked(42, "track_records", {"kind": "scan", "phase": "Starting"})
    assert client.get(f"/refresh/status/{other}").status_code == 404
    assert client.post(f"/refresh/stop/{other}").status_code == 404


def test_login_throttle_locks_out_after_repeated_failures(anon_client):
    """Five free misses, then a 429 with Retry-After, even for the right password."""
    from app import UI_PASSWORD, throttle
    throttle.reset()
    env = {"REMOTE_ADDR": "203.0.113.7"}
    for _ in range(throttle.FREE_FAILURES):
        resp = anon_client.post("/login", data={"password": "nope"}, environ_base=env)
        assert resp.status_code == 200
    resp = anon_client.post("/login", data={"password": "nope"}, environ_base=env)
    assert resp.status_code == 200  # this miss starts the lockout
    resp = anon_client.post("/login", data={"password": UI_PASSWORD}, environ_base=env)
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) > 0
    # Another address is unaffected.
    resp = anon_client.post("/login", data={"password": UI_PASSWORD}, environ_base={"REMOTE_ADDR": "203.0.113.8"})
    assert resp.status_code == 302
    throttle.reset()


def test_login_throttle_backoff_doubles_and_success_clears():
    from app import throttle
    throttle.reset()
    addr = "198.51.100.1"
    now = 1_000_000.0
    for _ in range(throttle.FREE_FAILURES):
        throttle.record_failure(addr, now=now)
    assert throttle.retry_after(addr, now=now) == 0
    throttle.record_failure(addr, now=now)
    assert throttle.retry_after(addr, now=now) == throttle.BASE_LOCKOUT_SECONDS
    throttle.record_failure(addr, now=now)
    assert throttle.retry_after(addr, now=now) == 2 * throttle.BASE_LOCKOUT_SECONDS
    for _ in range(20):
        throttle.record_failure(addr, now=now)
    assert throttle.retry_after(addr, now=now) == throttle.MAX_LOCKOUT_SECONDS
    throttle.record_success(addr)
    assert throttle.retry_after(addr, now=now) == 0
    throttle.reset()


def test_login_throttle_uses_forwarded_address_only_from_trusted_proxy(anon_client, monkeypatch):
    """Behind Caddy every request comes from one address, so the throttle must
    key on the forwarded client; a direct caller must not be able to forge it."""
    from app import throttle
    throttle.reset()
    monkeypatch.setenv("SPEEDHIVE_TRUSTED_PROXIES", "192.0.2.10")
    proxy = {"REMOTE_ADDR": "192.0.2.10"}
    for _ in range(throttle.FREE_FAILURES + 1):
        anon_client.post("/login", data={"password": "nope"}, environ_base=proxy,
                         headers={"X-Forwarded-For": "spoofed, 203.0.113.50"})
    assert throttle.retry_after("203.0.113.50") > 0
    assert throttle.retry_after("192.0.2.10") == 0
    # A different client through the same proxy can still sign in.
    from app import UI_PASSWORD
    resp = anon_client.post("/login", data={"password": UI_PASSWORD}, environ_base=proxy,
                            headers={"X-Forwarded-For": "203.0.113.51"})
    assert resp.status_code == 302
    # An untrusted peer's header is ignored.
    throttle.reset()
    for _ in range(throttle.FREE_FAILURES + 1):
        anon_client.post("/login", data={"password": "nope"}, environ_base={"REMOTE_ADDR": "198.51.100.9"},
                         headers={"X-Forwarded-For": "203.0.113.60"})
    assert throttle.retry_after("198.51.100.9") > 0
    assert throttle.retry_after("203.0.113.60") == 0
    throttle.reset()


def test_upload_over_size_cap_is_refused(client):
    import io

    from app import MAX_UPLOAD_BYTES
    big = io.BytesIO(b"\0" * (MAX_UPLOAD_BYTES + 1))
    resp = client.post(
        "/org/777/dumps/import",
        data={"file": (big, "huge.zip")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    assert "too+large" in resp.headers["Location"] or "too%20large" in resp.headers["Location"]


def test_upload_zip_that_expands_past_cap_is_refused(client, monkeypatch):
    import io
    import zipfile

    import app as app_module
    monkeypatch.setattr(app_module, "MAX_UNZIPPED_BYTES", 1024)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("777/events.ndjson", "x" * 4096)
    buf.seek(0)
    resp = client.post(
        "/org/777/dumps/import",
        data={"file": (buf, "bomb.zip")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 302
    assert "over+the+limit" in resp.headers["Location"]



# --- helpers for the fixes below ---------------------------------------------

def _paths(org_id):
    from speedhive.stores.track_records import paths_for_org

    from app.tasks import TRACK_RECORDS_ROOT
    return paths_for_org(TRACK_RECORDS_ROOT, org_id)


def _candidate(cls, lap, driver, date="2026-05-01"):
    return {
        "action": "new_record",
        "proposed": {"classAbbreviation": cls, "lapTime": lap, "driverName": driver, "date": date},
    }


def _save_queue(org_id, candidates):
    from speedhive.workflows.track_records import curation as track_records
    track_records.save_candidates(_paths(org_id), {
        "generated_at": "2026-05-02T00:00:00Z", "org_id": org_id, "candidates": candidates,
    })


def _store_org(org_id, name=None):
    import app as app_module
    app_module.storage.save_organization(org_id, {"id": org_id, "name": name or f"Org {org_id}"}, saved_at="2026-01-01T00:00:00Z")


def _write_settings(org_id, config):
    from app import data_root
    path = Path(data_root) / "orgs" / str(org_id) / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(config))


def _finish_active_tasks(org_id):
    from app.tasks import _update_task, get_active_tasks_for_org
    for task in get_active_tasks_for_org(org_id):
        _update_task(task["task_id"], status="done")


def _anon():
    from app import app
    return app.test_client()


def _wait_task(task_id, timeout=5.0):
    import time

    from app.tasks import _get_task
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        task = _get_task(task_id)
        if task and task["status"] not in ("running", "stopping"):
            return task
        time.sleep(0.05)
    return _get_task(task_id)


# --- 5: approve/reject twice --------------------------------------------------

def test_approving_twice_adds_one_curated_record(client, monkeypatch):
    from speedhive.workflows.track_records import curation as track_records
    monkeypatch.setattr("app.routes.track_records._trigger_track_records_rescan", lambda org_id: None)
    org_id = 601
    _save_queue(org_id, [_candidate("FA", "1:01.861", "Jane Doe")])
    form = {
        "orig_classAbbreviation": "FA", "orig_lapTime": "1:01.861", "orig_driverName": "Jane Doe", "orig_date": "2026-05-01",
        "classAbbreviation": "FA", "lapTime": "1:01.861", "driverName": "Jane Doe", "date": "2026-05-01",
    }
    first = client.post(f"/org/{org_id}/track-records/review/approve", data=form)
    second = client.post(f"/org/{org_id}/track-records/review/approve", data=form)
    assert first.status_code == second.status_code == 302
    assert "Already+handled" in second.headers["Location"]
    assert len(track_records.load_curated(_paths(org_id)).get("records", [])) == 1


def test_rejecting_twice_adds_one_rejected_entry(client):
    from speedhive.workflows.track_records import curation as track_records
    org_id = 602
    _save_queue(org_id, [_candidate("GT1", "58.100", "Sam Roe")])
    form = {"orig_classAbbreviation": "GT1", "orig_lapTime": "58.100", "orig_driverName": "Sam Roe", "orig_date": "2026-05-01"}
    client.post(f"/org/{org_id}/track-records/review/reject", data=form)
    second = client.post(f"/org/{org_id}/track-records/review/reject", data=form)
    assert "Already+handled" in second.headers["Location"]
    assert len(track_records.load_rejected(_paths(org_id)).get("rejected", [])) == 1


# --- 1 + 2: notifications -----------------------------------------------------

NOTIFY_OVERRIDES = {
    "RESEND_API_KEY": "re_test_key",
    "NOTIFICATION_FROM_EMAIL": "from@domain.com",
    "NOTIFICATION_TO_EMAILS": "to@domain.com",
}


def test_notify_emails_only_for_identities_not_emailed_before(monkeypatch):
    from app.notifications import _auto_notify_for_org

    org_id = 603
    _write_settings(org_id, {"notifications": {"enabled": True, "de_duplicate": True}, "overrides": NOTIFY_OVERRIDES})
    sent = []
    monkeypatch.setattr("app.notifications._send_resend_notification",
                        lambda o, c, *a: sent.append([x["proposed"]["driverName"] for x in c]) or {"id": "x"})

    a = _candidate("FA", "1:01.861", "Driver A")
    b = _candidate("FA", "1:01.861", "Driver B")  # same class/lap/date, other driver
    _save_queue(org_id, [a])
    assert _auto_notify_for_org(org_id)["status"] == "sent"
    _save_queue(org_id, [a])  # a rescan rewrites the same queue
    assert _auto_notify_for_org(org_id)["status"] == "skipped"
    _save_queue(org_id, [a, b])  # a new candidate differing only by driver
    result = _auto_notify_for_org(org_id)
    assert result["status"] == "sent" and result["new_candidates"] == 1
    _save_queue(org_id, [b])  # A approved: no re-send
    assert _auto_notify_for_org(org_id)["status"] == "skipped"
    assert sent == [["Driver A"], ["Driver A", "Driver B"]]


def test_notify_failure_is_reported_and_retried(monkeypatch):
    from app.notifications import _auto_notify_for_org

    org_id = 604
    _write_settings(org_id, {"overrides": NOTIFY_OVERRIDES})
    _save_queue(org_id, [_candidate("FA", "1:00.000", "Driver C")])

    def boom(*args):
        raise TimeoutError("timed out")

    monkeypatch.setattr("app.notifications._send_resend_notification", boom)
    result = _auto_notify_for_org(org_id)
    assert result["status"] == "error" and "timed out" in result["error"]
    monkeypatch.setattr("app.notifications._send_resend_notification", lambda *a: {"id": "ok"})
    assert _auto_notify_for_org(org_id)["status"] == "sent"  # not marked as emailed by the failure


def test_missing_settings_file_uses_the_default_and_page_agrees(client, monkeypatch):
    from app.notifications import _auto_notify_for_org

    org_id = 605
    for key, val in NOTIFY_OVERRIDES.items():
        monkeypatch.setenv(key, val)
    _save_queue(org_id, [_candidate("FA", "1:00.500", "Driver D")])
    sent = []
    monkeypatch.setattr("app.notifications._send_resend_notification", lambda *a: sent.append(1) or {"id": "x"})
    assert _auto_notify_for_org(org_id)["status"] == "sent"
    assert sent == [1]
    page = client.get(f"/org/{org_id}/settings").get_data(as_text=True)
    assert "On (the default)" in page


def test_settings_page_says_when_email_cannot_go_out(client, monkeypatch):
    for key in NOTIFY_OVERRIDES:
        monkeypatch.delenv(key, raising=False)
    page = client.get("/org/606/settings").get_data(as_text=True)
    assert "no email can go out until these are set" in page


def test_email_template_gets_no_password(monkeypatch):
    import urllib.request

    from app.notifications import _send_resend_notification
    captured = {}

    class Resp:
        def read(self):
            return b"{}"

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req, timeout=None):
        captured["body"] = req.data.decode()
        return Resp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    _send_resend_notification(1, [], "k", "f@x", ["t@x"])
    assert "test-password" not in captured["body"]


def test_scan_task_records_the_notify_outcome(monkeypatch):
    from speedhive.workflows.track_records import curation as track_records

    from app.tasks import (
        _get_task,
        _new_track_records_task,
        _run_track_records_scan_only_task,
    )

    org_id = 607
    monkeypatch.setattr(track_records, "run_sync_and_diff", lambda *a, **k: {"candidates_found": 1})
    monkeypatch.setattr("app.notifications.notify_review_queue",
                        lambda o, force=False: {"status": "error", "error": "Resend said no"})
    task_id = _new_track_records_task(org_id)
    _run_track_records_scan_only_task(task_id, org_id)
    task = _get_task(task_id)
    assert task["status"] == "done"
    assert task["notify"] == {"status": "error", "error": "Resend said no"}


def test_notify_route_needs_login_and_ignores_sync_secret(client, monkeypatch):
    anon_client = _anon()  # a second client, outside the logged-in one's context
    monkeypatch.setenv("SYNC_SECRET", "s3cret")
    resp = anon_client.post("/org/608/track-records/notify?secret=s3cret")
    assert resp.status_code == 302 and "/login" in resp.headers["Location"]
    resp = client.post("/org/608/track-records/notify")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "skipped"


# --- 3: Data-page sync through the library ------------------------------------

class FakeSpeedhive:
    """Two events of one session each; event 2 fails with an API error."""

    def __init__(self, on_session=None):
        self.on_session = on_session

    def get_organization(self, org_id):
        return {"id": org_id, "name": "Fake org"}

    def get_championships(self, org_id):
        return []

    def iter_events(self, org_id):
        return iter([
            {"id": 1, "name": "Event 1", "startDate": "2026-05-01"},
            {"id": 2, "name": "Event 2", "startDate": "2026-05-08"},
        ])

    def get_event(self, event_id, include_sessions=True):
        if event_id == 2:
            from speedhive.errors import SpeedhiveHTTPError
            raise SpeedhiveHTTPError(503, b"down", "/events/2")
        return {"id": event_id}

    def get_sessions(self, event_id):
        return [{"id": event_id * 10, "name": "Race"}]

    def get_session(self, sid):
        if self.on_session:
            self.on_session(sid)
        return {"id": sid, "name": "Race"}

    def get_results(self, sid):
        return []

    def get_laps(self, sid):
        return []

    def get_announcements(self, sid):
        return []

    def get_lap_chart(self, sid):
        return []


def test_data_sync_uses_library_and_records_failed_events(monkeypatch):
    import app as app_module
    from app import tasks
    from app.tasks import _get_task, _new_task, _run_refresh_task

    calls = []
    monkeypatch.setattr(app_module, "client", FakeSpeedhive())
    monkeypatch.setattr(tasks, "_trigger_track_records_rescan", lambda o: calls.append("rescan"))
    monkeypatch.setattr(tasks, "trigger_stats_recalc", lambda o, scope="primary": calls.append("recalc"))

    org_id = 610
    task_id = _new_task(org_id, "incremental")
    _run_refresh_task(task_id, org_id, "incremental", 0)
    task = _get_task(task_id)
    assert task["status"] == "done"
    assert "2" in task["summary"]["failed_event_ids"]
    assert task["summary"]["refreshed_sessions"] == 1
    assert "failed" in task["warning"]
    assert "cached_session_ids" not in task["summary"]
    assert calls == ["rescan", "recalc"]


def test_data_sync_stop_request_stops_the_library_run(monkeypatch):
    import app as app_module
    from app import tasks
    from app.tasks import _get_task, _new_task, _run_refresh_task, _update_task

    org_id = 611
    task_id = _new_task(org_id, "full")
    monkeypatch.setattr(app_module, "client", FakeSpeedhive(on_session=lambda sid: _update_task(task_id, status="stopping")))
    monkeypatch.setattr(tasks, "_trigger_track_records_rescan", lambda o: None)
    monkeypatch.setattr(tasks, "trigger_stats_recalc", lambda o, scope="primary": None)
    _run_refresh_task(task_id, org_id, "full", 0)
    task = _get_task(task_id)
    assert task["status"] == "stopped"
    assert task["summary"]["stopped"] is True
    assert task["summary"]["pruned"] is False


def test_empty_max_org_events_env_uses_default(tmp_path):
    import subprocess
    env = dict(os.environ)
    env.update({
        "SPEEDHIVE_MAX_ORG_EVENTS": "",
        "SPEEDHIVE_DATA_DIR": str(tmp_path),
        "SPEEDHIVE_DB_PATH": str(tmp_path / "x.db"),
        "FLASK_SECRET_KEY": "k",
    })
    out = subprocess.run(
        [sys.executable, "-c", "import app.tasks as t; print(t.MAX_ORG_EVENTS)"],
        cwd=str(Path(__file__).resolve().parent.parent), env=env, capture_output=True, text=True, check=False,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "150"


# --- 4: one sync per org --------------------------------------------------------

def test_concurrent_sync_claims_start_one_task():
    import threading

    from app.tasks import claim_refresh_task

    org_id = 620
    barrier = threading.Barrier(12)
    results = []

    def go():
        barrier.wait()
        results.append(claim_refresh_task(org_id, "incremental"))

    threads = [threading.Thread(target=go) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    try:
        assert sum(1 for _, created in results if created) == 1
        assert len({task_id for task_id, _ in results}) == 1
    finally:
        _finish_active_tasks(org_id)


def test_double_post_starts_one_data_sync(client, monkeypatch):
    import threading
    release = threading.Event()
    monkeypatch.setattr("app.routes.organizations._run_refresh_task", lambda *a: release.wait(5))
    org_id = 621
    try:
        first = client.post(f"/org/{org_id}/refresh/start", json={"mode": "incremental"}).get_json()
        second = client.post(f"/org/{org_id}/refresh/start", json={"mode": "incremental"}).get_json()
        assert second["already_running"] is True and second["task_id"] == first["task_id"]
    finally:
        release.set()
        _finish_active_tasks(org_id)


def test_ci_sync_and_data_sync_never_overlap(anon_client, monkeypatch):
    from speedhive.workflows.track_records import curation as track_records

    from app.tasks import claim_refresh_task, claim_track_records_sync_task

    org_id = 622
    _store_org(org_id)
    monkeypatch.setattr(track_records, "get_cache_status", lambda *a, **k: {"needs_sync": True})
    refresh_id, created = claim_refresh_task(org_id, "incremental")
    assert created
    try:
        resp = anon_client.post(f"/org/{org_id}/track-records/update").get_json()
        assert resp["already_running"] is True and resp["task_id"] == refresh_id
    finally:
        _finish_active_tasks(org_id)
    ci_id, created = claim_track_records_sync_task(org_id)
    assert created
    try:
        task_id, created = claim_refresh_task(org_id, "full")
        assert not created and task_id == ci_id
    finally:
        _finish_active_tasks(org_id)


def test_stats_rerun_requested_before_finish_is_not_lost(monkeypatch):
    from app import tasks
    from app.tasks import _new_recalc_stats_task, _run_recalc_stats_task

    org_id = 623
    monkeypatch.setattr("app.routes.stats._recalc_all_stats_for_org", lambda *a, **k: (0, [], 0))
    follow_ups = []
    real_trigger = tasks.trigger_stats_recalc
    running = _new_recalc_stats_task(org_id)
    assert real_trigger(org_id, scope="all") is None  # flagged on the running task
    monkeypatch.setattr(tasks, "trigger_stats_recalc", lambda o, scope="primary": follow_ups.append(scope))
    _run_recalc_stats_task(running, org_id)
    assert follow_ups == ["all"]
    # After it finished, a trigger starts a fresh task instead of flagging a finished one.
    fresh = real_trigger(org_id)
    assert fresh is not None and fresh != running
    _wait_task(fresh)


# --- 6: removing an org -------------------------------------------------------------

def test_removing_an_org_deletes_its_files_and_feed(client):
    anon_client = _anon()  # a second client, outside the logged-in one's context
    from speedhive.workflows.track_records import curation as track_records

    from app.tasks import TRACK_RECORDS_ROOT
    org_id = 630
    _store_org(org_id)
    _write_settings(org_id, {"overrides": {"RESEND_API_KEY": "re_secret"}})
    track_records.save_curated(_paths(org_id), {"date": "2026-01-01", "records": [{"classAbbreviation": "FA", "lapTime": "1:00.000"}]})
    assert anon_client.get(f"/org/{org_id}/track-records.json").status_code == 200

    page = client.get(f"/org/{org_id}/operations").get_data(as_text=True)
    assert "delete curated records" in page.lower()
    resp = client.post(f"/org/{org_id}/clear-cache")
    assert resp.status_code == 302 and "notice=" in resp.headers["Location"]
    assert not (TRACK_RECORDS_ROOT / str(org_id)).exists()
    assert anon_client.get(f"/org/{org_id}/track-records.json").status_code == 404


def test_feed_is_404_for_an_org_that_is_not_stored(anon_client):
    from speedhive.workflows.track_records import curation as track_records
    org_id = 631  # files on disk, but the org is not in the store
    track_records.save_curated(_paths(org_id), {"date": "2026-01-01", "records": []})
    assert anon_client.get(f"/org/{org_id}/track-records/curated.json").status_code == 404


def test_removing_an_org_waits_for_and_refuses_while_tasks_run(client, monkeypatch):
    from app.routes import organizations
    from app.tasks import (
        TRACK_RECORDS_ROOT,
        _get_task,
        _new_task,
        _new_track_records_task,
    )

    org_id = 632
    _store_org(org_id)
    _write_settings(org_id, {})
    monkeypatch.setattr(organizations, "REMOVE_WAIT_SECONDS", 0.3)
    refresh_id = _new_task(org_id, "incremental")
    _new_track_records_task(org_id)
    try:
        resp = client.post(f"/org/{org_id}/clear-cache")
        assert resp.status_code == 302 and "error=" in resp.headers["Location"]
        assert (TRACK_RECORDS_ROOT / str(org_id)).exists()
        assert _get_task(refresh_id)["status"] == "stopping"  # asked to stop
    finally:
        _finish_active_tasks(org_id)


# --- 7: restore runs the rescan in the background ------------------------------------

def test_restore_unblocks_and_rescans_in_background(client, monkeypatch):
    from speedhive.workflows.track_records import curation as track_records

    org_id = 640
    triggered = []
    monkeypatch.setattr("app.routes.track_records._trigger_track_records_rescan", triggered.append)

    def no_inline_scan(*a, **k):
        raise AssertionError("restore must not scan inside the request")

    monkeypatch.setattr(track_records, "restore_rejected_record", no_inline_scan)
    monkeypatch.setattr(track_records, "run_sync_and_diff", no_inline_scan)
    track_records.save_rejected(_paths(org_id), {"rejected": [
        {"classAbbreviation": "FA", "lapTime": "1:00.000", "driverName": "Kim", "date": "2026-05-01"},
    ]})
    form = {"classAbbreviation": "FA", "lapTime": "1:00.000", "driverName": "Kim", "date": "2026-05-01"}
    resp = client.post(f"/org/{org_id}/track-records/rejected/restore", data=form)
    assert resp.status_code == 302 and "background" in resp.headers["Location"]
    assert triggered == [org_id]
    assert track_records.load_rejected(_paths(org_id))["rejected"] == []
    again = client.post(f"/org/{org_id}/track-records/rejected/restore", data=form)
    assert "error=" in again.headers["Location"]


def test_rescan_requested_while_one_runs_is_queued(monkeypatch):
    from app import tasks
    from app.tasks import (
        _get_task,
        _new_track_records_task,
        _trigger_track_records_rescan,
    )

    org_id = 641
    running = _new_track_records_task(org_id)
    assert _trigger_track_records_rescan(org_id) is None
    assert _get_task(running)["rerun_requested"] is True
    started = []
    monkeypatch.setattr(tasks, "_trigger_track_records_rescan", started.append)
    tasks._after_track_records_task(running, org_id, status="done")
    assert started == [org_id]


# --- 8: public task status ------------------------------------------------------------

def test_public_task_status_is_scoped_and_redacted(client):
    anon_client = _anon()  # a second client, outside the logged-in one's context
    from app.tasks import _new_task, _new_track_records_task, _update_task

    org_id = 650
    _store_org(org_id)
    task_id = _new_track_records_task(org_id)
    _update_task(task_id, status="done", phase="Done", result={"candidates_found": 3}, notify={"status": "sent"})
    anon = anon_client.get(f"/org/{org_id}/track-records/update/{task_id}").get_json()
    assert set(anon) == {"status", "phase", "finished_at"}
    assert anon["status"] == "done"
    # Another org's path, or a task of another type: unknown.
    assert anon_client.get(f"/org/651/track-records/update/{task_id}").status_code == 404
    refresh_id = _new_task(org_id, "incremental")
    _update_task(refresh_id, status="done")
    assert anon_client.get(f"/org/{org_id}/track-records/update/{refresh_id}").status_code == 404
    full = client.get(f"/org/{org_id}/track-records/update/{task_id}").get_json()
    assert full["result"] == {"candidates_found": 3}


# --- 9: sessions ------------------------------------------------------------------------

def test_session_invalid_after_password_change(client, monkeypatch):
    import app as app_module
    assert client.get("/organizations/add").status_code == 200
    monkeypatch.setattr(app_module, "UI_PASSWORD", "a-new-password")
    resp = client.get("/organizations/add")
    assert resp.status_code == 302 and "/login" in resp.headers["Location"]


def test_session_expires_after_lifetime_even_when_active(client):
    import time

    import app as app_module
    with client.session_transaction() as sess:
        sess["login_at"] = int(time.time() - app_module.SESSION_LIFETIME.total_seconds() - 1)
    resp = client.get("/organizations/add")
    assert resp.status_code == 302 and "/login" in resp.headers["Location"]


def test_page_views_do_not_resign_the_cookie(client):
    client.get("/organizations/add")  # may set the CSRF token once
    resp = client.get("/organizations/add")
    assert resp.status_code == 200
    assert "Set-Cookie" not in resp.headers


def test_login_cookie_is_permanent_with_explicit_lifetime(anon_client):
    from app import UI_PASSWORD, app
    assert app.config["PERMANENT_SESSION_LIFETIME"].days == 14
    assert app.config["SESSION_REFRESH_EACH_REQUEST"] is False
    resp = anon_client.post("/login", data={"password": UI_PASSWORD})
    assert "Expires=" in resp.headers["Set-Cookie"]
    anon_client.post("/logout")


# --- 10: orphan sweep only in the server ------------------------------------------------

def test_creating_the_app_does_not_sweep_live_tasks():
    from app import create_app, sweep_orphaned_tasks
    from app.tasks import _get_task, _new_task

    task_id = _new_task(660, "incremental")
    create_app()  # what importing `app` from another process does
    assert _get_task(task_id)["status"] == "running"
    assert sweep_orphaned_tasks() >= 1
    task = _get_task(task_id)
    assert task["status"] == "error" and task["error"] == "Interrupted by server restart"


def test_gunicorn_config_sweeps_in_post_worker_init(monkeypatch):
    import importlib.util

    root = Path(__file__).resolve().parent.parent
    spec = importlib.util.spec_from_file_location("gunicorn_conf", root / "gunicorn.conf.py")
    conf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conf)
    called = []
    monkeypatch.setattr("app.sweep_orphaned_tasks", lambda: called.append(1) or 0)
    conf.post_worker_init(object())
    assert called == [1]


# ---------------------------------------------------------------------------
# Stats pages: one source for every driver number (seeded org)

STATS_ORG = 626262


def _lap_rows(position, times, pit_laps=()):
    return [
        {"position": position, "lapNumber": n, "lapTime": t, "inPit": n in pit_laps}
        for n, t in enumerate(times, start=1)
    ]


def _seed_stats_org():
    """Two races with laps, one race with results only, one qualifying.

    Joe Riera (also entered once as "Joe Jiera") has a timing glitch lap;
    "Pat Smith/ Lee Jones" is a co-driver pair with a "/" in the name.
    Session ids are chosen so string order and number order disagree.
    """
    import app as app_module

    storage = app_module.storage
    org = STATS_ORG
    sessions = {
        7001: {"id": 7001, "name": "Race 1", "type": "race", "startTime": "2024-05-01T10:00:00Z"},
        10002: {"id": 10002, "name": "Race 2", "type": "race", "startTime": "2024-06-01T10:00:00Z"},
        7003: {"id": 7003, "name": "Race 3", "type": "race", "startTime": "2024-07-01T10:00:00Z"},
        7004: {"id": 7004, "name": "Qualifying 1", "type": "qualify", "startTime": "2024-07-02T10:00:00Z"},
    }
    results = {
        7001: [
            {"position": 1, "name": "Pat Smith/ Lee Jones", "status": "Normal", "positionInClass": 1, "resultClass": "SM", "bestTime": "01:20.500"},
            {"position": 2, "name": "Joe Riera", "status": "Normal", "positionInClass": 2, "resultClass": "SM", "bestTime": "08.042"},
        ],
        10002: [
            {"position": 1, "name": "Joe Jiera", "status": "Normal", "positionInClass": 1, "resultClass": "SM"},
            {"position": 2, "name": "Pat Smith/ Lee Jones", "status": "Normal", "positionInClass": 2, "resultClass": "SM"},
        ],
        7003: [
            {"position": 1, "name": "Joe Riera", "status": "Normal", "positionInClass": 1, "resultClass": "SM"},
        ],
        7004: [
            {"position": 1, "name": "Joe Riera", "status": "Normal", "positionInClass": 1, "resultClass": "SM"},
        ],
    }
    laps = {
        7001: _lap_rows(1, ["01:35.000", "01:20.500", "01:20.700", "01:20.600", "02:00.000", "01:20.900"], pit_laps=(5,))
        + _lap_rows(2, ["01:36.000", "01:21.000", "08.042", "01:21.200", "01:21.100", "01:21.300"]),
        10002: _lap_rows(1, ["01:37.000", "01:20.800", "01:21.000", "01:20.900", "01:21.100"])
        + _lap_rows(2, ["01:35.000", "01:21.500", "01:21.600", "01:21.700", "01:21.800"]),
        7004: _lap_rows(1, ["01:40.000", "07.500", "01:20.200", "01:20.300", "01:20.400"]),
    }
    with storage.connect() as conn:
        for sid, payload in sessions.items():
            storage.save_session(sid, 9000, org, payload, saved_at="2026-01-01T00:00:00Z", conn=conn)
            storage.save_results(sid, 9000, org, results[sid], saved_at="2026-01-01T00:00:00Z", conn=conn)
            if sid in laps:
                storage.save_laps(sid, 9000, org, laps[sid], saved_at="2026-01-01T00:00:00Z", conn=conn)
        conn.commit()


@pytest.fixture
def stats_org(client):
    from app import app
    from app.routes.stats import _recalc_consistency_stats, _recalc_driver_totals

    _seed_stats_org()
    with app.app_context():
        _recalc_consistency_stats(STATS_ORG, ["race"], True)
        _recalc_driver_totals(STATS_ORG)
    return STATS_ORG


def _page_text(resp):
    import re

    html = resp.get_data(as_text=True)
    html = re.sub(r"<script.*?</script>", " ", html, flags=re.S)
    html = re.sub(r"<style.*?</style>", " ", html, flags=re.S)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html))


def _drivers_table_rows(client, org):
    import re

    html = client.get(f"/org/{org}/stats").get_data(as_text=True)
    return json.loads(re.search(r"const DRIVER_ROWS = (\[.*?\]);\n", html, flags=re.S).group(1))


def test_driver_name_with_slash_opens_report(client, stats_org):
    resp = client.get(f"/org/{stats_org}/stats/driver/Pat%20Smith/%20Lee%20Jones")
    assert resp.status_code == 200
    assert "Pat Smith/ Lee Jones" in resp.get_data(as_text=True)
    # The Drivers table builds links segment by segment so "/" survives
    html = client.get(f"/org/{stats_org}/stats").get_data(as_text=True)
    assert "name.split('/').map(encodeURIComponent).join('/')" in html


def test_report_wins_table_and_wins_page_agree(client, stats_org):
    import re

    rows = {r["name"]: r for r in _drivers_table_rows(client, stats_org)}
    assert len(rows) == 2  # Joe Riera and Joe Jiera are one person
    joe = rows["Joe Riera"]
    # 3 race starts (one without lap data), 2 wins; qualifying not counted
    assert (joe["starts"], joe["wins"], joe["podiums"]) == (3, 2, 3)

    text = _page_text(client.get(f"/org/{stats_org}/stats/driver/Joe%20Jiera"))
    m = re.search(r"Starts P(\d+) (\d+) starts.*?Wins P(\d+) (\d+) wins.*?Podiums P(\d+) (\d+) podiums", text)
    assert m, text[:2000]
    assert [int(x) for x in m.groups()] == [
        joe["starts_rank"], joe["starts"], joe["wins_rank"], joe["wins"], joe["podiums_rank"], joe["podiums"],
    ]

    wins_html = client.get(f"/org/{stats_org}/stats/wins-podiums").get_data(as_text=True)
    m = re.search(r">Joe Riera</a></td>\s*<td>(\d+)</td>\s*<td>(\d+)</td>", wins_html)
    assert m and (int(m.group(1)), int(m.group(2))) == (3, 2)


def test_report_starts_do_not_drop_when_more_session_types_selected(client, stats_org):
    import re

    def starts(qs):
        text = _page_text(client.get(f"/org/{stats_org}/stats/driver/Joe%20Riera{qs}"))
        return int(re.search(r"Starts \S+ (\d+) starts", text).group(1))

    assert starts("") == 3
    assert starts("?session_types=race&session_types=qualifying") == 3
    assert starts("?session_types=race&session_types=qualifying&session_types=practice") == 3


def test_report_best_lap_ignores_glitch_and_shows_class_rank(client, stats_org):
    text = _page_text(client.get(f"/org/{stats_org}/stats/driver/Joe%20Riera"))
    assert "Best Lap (Track All-Time) 1:20.800" in text
    assert "0:08.042" in text  # still listed as a lap, struck out
    assert "Best Lap 0:08.042" not in text  # but never shown as the best
    # SM rank from resultClass: Pat 1:20.500 is P1, Joe P2 of 2
    assert "1:20.800 (P2 of 2)" in text

    # With qualifying selected, the qualifying glitch (7.5s) isn't the best either
    text = _page_text(client.get(f"/org/{stats_org}/stats/driver/Joe%20Riera?session_types=race&session_types=qualifying"))
    assert "Best Lap (Track All-Time) 1:20.200" in text


def test_report_uses_real_lap_numbers_and_newest_session_first(client, stats_org):
    text = _page_text(client.get(f"/org/{stats_org}/stats/driver/Joe%20Riera"))
    assert "Lap 1 (Start) 1:36.000 Lap 2 1:21.000 Lap 3 (Outlier) 0:08.042 Lap 4 1:21.200" in text
    # Session 10002 sorts above 7001 (numbers, not strings)
    assert text.index("Race 2") < text.index("Race 1")
    assert "First third" in text and "last third" in text


def test_lap_times_page_matches_driver_report(client, stats_org):
    text = _page_text(client.get("/session/7001/driver/pos:2/laps"))
    # outliers left out by default, lap 1 never counts, same as the report
    assert "Laps Counted 4 of 6" in text
    assert "Best Lap 1:21.000" in text
    assert "#3 (Outlier)" in text
    report = _page_text(client.get(f"/org/{stats_org}/stats/driver/Joe%20Riera"))
    assert "Laps 4 Best Lap 1:21.000" in report

    text = _page_text(client.get("/session/7001/driver/pos:2/laps?ignore_outliers=0"))
    assert "Laps Counted 5 of 6" in text
    assert "Best Lap 1:21.000" in text


def test_drivers_table_rate_sort_needs_min_starts(client, stats_org):
    html = client.get(f"/org/{stats_org}/stats").get_data(as_text=True)
    assert "const MIN_STARTS_FOR_RATES = 3;" in html
    assert "3+ starts" in html


def test_stats_pages_do_not_recompute_on_get(client, stats_org, monkeypatch):
    import app as app_module
    from app.routes import stats as stats_module

    def boom(*a, **k):
        raise AssertionError("a GET must not recompute stats")

    monkeypatch.setattr(stats_module, "_recalc_driver_totals", boom)
    monkeypatch.setattr(stats_module, "build_driver_directory", boom)

    storage = app_module.storage
    # Old-format payloads (no version field) are shown with a prompt
    stats_module._store_org_stats_payload(stats_org, "wins_podiums", {"most_wins": [], "most_podiums": []})
    stats_module._store_org_stats_payload(stats_org, "most_improved_race:ignore_outliers", {"most_improved": [], "most_declined": []})
    stats_module._store_org_stats_payload(stats_org, "driver_directory", {"drivers": [], "total_drivers": 0})

    for url in (
        f"/org/{stats_org}/stats/wins-podiums",
        f"/org/{stats_org}/stats/most-improved",
        f"/org/{stats_org}/stats",
    ):
        resp = client.get(url)
        assert resp.status_code == 200
        assert b"recalculation" in resp.data, url

    resp = client.get(f"/org/{stats_org}/stats/driver/Joe%20Riera")
    assert resp.status_code == 200
    assert b"Ranks need a stats recalculation" in resp.data
    with storage.connect() as conn:
        row = conn.execute(
            "SELECT payload FROM org_stats WHERE org_id = ? AND session_type = 'wins_podiums'", (stats_org,)
        ).fetchone()
    assert json.loads(row["payload"]) == {"most_wins": [], "most_podiums": []}


def test_analysis_cache_holds_two_orgs_with_both_variants():
    from app import analysis_cache

    assert analysis_cache._MAX_BUNDLES == 4


def test_an_empty_secret_file_refuses_to_start(tmp_path):
    import pytest

    from app import load_secret_files

    empty = tmp_path / "flask_secret_key"
    empty.write_text("  \n")
    with pytest.raises(RuntimeError):
        load_secret_files({"FLASK_SECRET_KEY_FILE": str(empty)})


def test_lap_records_cached_until_stats_recalculated():
    import app as app_module
    from app.analysis_cache import cached_lap_records
    from app.routes.stats import _store_org_stats_payload

    calls = []

    def compute():
        calls.append(1)
        return ([], 0, None, {})

    def failing():
        calls.append(1)
        return ([], 0, "boom", {})

    org = 717171
    storage = app_module.storage
    cached_lap_records(storage, org, ("", None, None, None), compute)
    cached_lap_records(storage, org, ("", None, None, None), compute)
    assert len(calls) == 1
    _store_org_stats_payload(org, "race:ignore_outliers", {})
    cached_lap_records(storage, org, ("", None, None, None), compute)
    assert len(calls) == 2
    # errors are never cached
    cached_lap_records(storage, org, ("x",), failing, cache_if=lambda r: not r[2])
    cached_lap_records(storage, org, ("x",), failing, cache_if=lambda r: not r[2])
    assert len(calls) == 4
