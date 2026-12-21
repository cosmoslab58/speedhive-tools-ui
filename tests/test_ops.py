"""/healthz, secrets from *_FILE, and the gunicorn access log."""
import os
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture(scope="module", autouse=True)
def ops_env():
    # Same isolation as test_app.py, in case this module imports the app first.
    with tempfile.TemporaryDirectory() as tmpdir:
        os.environ.setdefault("SPEEDHIVE_DB_PATH", str(Path(tmpdir) / "ops.db"))
        os.environ.setdefault("SPEEDHIVE_DATA_DIR", tmpdir)
        os.environ.setdefault("SPEEDHIVE_UI_PASSWORD", "test-password")
        os.environ.setdefault("FLASK_SECRET_KEY", "test-secret-key")
        os.environ.setdefault("SPEEDHIVE_INSECURE_COOKIES", "1")
        yield


@pytest.fixture
def anon(monkeypatch, tmp_path):
    import app as app_module
    db = tmp_path / "health.db"
    sqlite3.connect(db).close()
    monkeypatch.setattr(app_module, "DB_PATH", db)
    app_module.app.config["TESTING"] = True
    with app_module.app.test_client() as client:
        yield client, app_module, tmp_path


def test_healthz_ok_without_login_or_cookie(anon):
    client, _, _ = anon
    resp = client.get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"ok": True}
    assert "Set-Cookie" not in resp.headers


def test_healthz_503_when_db_unreadable(anon, monkeypatch):
    client, app_module, tmp_path = anon
    monkeypatch.setattr(app_module, "DB_PATH", tmp_path / "missing" / "nope.db")
    resp = client.get("/healthz")
    assert resp.status_code == 503
    assert resp.get_json() == {"ok": False}


def test_secret_files_override_env(tmp_path):
    from app import load_secret_files
    secret = tmp_path / "pw"
    secret.write_text("from-file\n")
    env = {"SPEEDHIVE_UI_PASSWORD": "from-env", "SPEEDHIVE_UI_PASSWORD_FILE": str(secret),
           "FLASK_SECRET_KEY": "plain"}
    load_secret_files(env)
    assert env["SPEEDHIVE_UI_PASSWORD"] == "from-file"
    assert env["FLASK_SECRET_KEY"] == "plain"


def _logger(monkeypatch, trusted):
    import importlib.util
    monkeypatch.setenv("SPEEDHIVE_TRUSTED_PROXIES", trusted)
    spec = importlib.util.spec_from_file_location(
        "gunicorn_conf", Path(__file__).resolve().parent.parent / "gunicorn.conf.py")
    conf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(conf)
    from gunicorn.config import Config
    cfg = Config()
    cfg.set("accesslog", "-")
    return conf.AccessLogger(cfg)


def _atoms(logger, peer, xff):
    req = SimpleNamespace(path="/x", query="", method="GET", version=(1, 1), headers=[], uri="/x")
    resp = SimpleNamespace(status="200 OK", response_length=0, sent=0, headers=[])
    environ = {"REQUEST_METHOD": "GET", "QUERY_STRING": "", "REMOTE_ADDR": peer, "HTTP_X_FORWARDED_FOR": xff, "RAW_URI": "/x", "SERVER_PROTOCOL": "HTTP/1.1"}
    from datetime import timedelta
    return logger.atoms(resp, req, environ, timedelta(seconds=0))


def test_access_log_uses_forwarded_for_only_from_trusted_proxy(monkeypatch):
    logger = _logger(monkeypatch, "10.0.0.5")
    assert _atoms(logger, "10.0.0.5", "1.1.1.1, 2.2.2.2")["h"] == "2.2.2.2"
    assert _atoms(logger, "10.0.0.9", "2.2.2.2")["h"] == "10.0.0.9"


def test_access_log_skips_healthz(monkeypatch):
    logger = _logger(monkeypatch, "")
    called = []
    monkeypatch.setattr("gunicorn.glogging.Logger.access", lambda *a, **k: called.append(1))
    logger.access(None, SimpleNamespace(path="/healthz"), {}, None)
    assert called == []
    logger.access(None, SimpleNamespace(path="/"), {}, None)
    assert called == [1]


def test_an_empty_optional_secret_file_means_unused(tmp_path):
    from app import load_secret_files
    (tmp_path / "k").write_text("")
    env = {"ANTHROPIC_API_KEY_FILE": str(tmp_path / "k")}
    load_secret_files(env)
    assert "ANTHROPIC_API_KEY" not in env
