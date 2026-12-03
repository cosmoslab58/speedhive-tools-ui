"""_org_from_url: the org of the session, event or championship a URL names (review L2, 2026-12-03)."""
import json
import sqlite3

from flask import Flask


def appmod():
    import app  # lazily: app reads its environment on import, which other tests' fixtures set
    return app


class Store:
    def __init__(self, path):
        self.path = path

    def connect(self):
        return sqlite3.connect(self.path)


def store(tmp_path):
    p = tmp_path / "s.db"
    if p.exists():
        return Store(p)
    with sqlite3.connect(p) as c:
        c.execute("CREATE TABLE sessions (session_id INTEGER, org_id INTEGER)")
        c.execute("CREATE TABLE events (event_id INTEGER, org_id INTEGER)")
        c.execute("CREATE TABLE org_championships (org_id INTEGER, payload TEXT)")
        c.execute("INSERT INTO sessions VALUES (11, 100)")
        c.execute("INSERT INTO events VALUES (22, 200)")
        c.execute("INSERT INTO org_championships VALUES (299, 'not json')")
        c.execute("INSERT INTO org_championships VALUES (300, ?)", (json.dumps([{"id": 33}, {"id": 34}]),))
    return Store(p)


def org(tmp_path, path):
    with Flask(__name__).test_request_context(path):
        return appmod()._org_from_url(store(tmp_path))


def test_each_kind_of_url_finds_its_org(tmp_path):
    assert org(tmp_path, "/session/11") == "100"
    assert org(tmp_path, "/event/22/results") == "200"
    assert org(tmp_path, "/championship/34") == "300"      # past a malformed row


def test_unknown_or_absent_ids_find_nothing(tmp_path):
    assert org(tmp_path, "/session/99") is None
    assert org(tmp_path, "/championship/99") is None
    assert org(tmp_path, "/about") is None


def test_a_broken_store_is_logged_not_raised(tmp_path):
    class Broken:
        def connect(self):
            raise sqlite3.OperationalError("gone")
    with Flask(__name__).test_request_context("/event/22"):
        assert appmod()._org_from_url(Broken()) is None
