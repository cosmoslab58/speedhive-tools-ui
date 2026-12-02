import hashlib
import hmac
import json
import os
import secrets
import time
from datetime import timedelta
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, abort, current_app, redirect, request, session, url_for
from speedhive.exporters.export_db_dump import export_db_dump  # noqa: F401
from speedhive.storage import SpeedhiveStorage
from speedhive.wrapper import SpeedhiveClient

from app.utils import iso_utc, utc_now

load_dotenv()

# Secrets may arrive as mounted files (the deploy mounts one file per secret
# and sets NAME_FILE to its path) instead of plain env vars. The file wins and
# is copied into os.environ, so the app and the speedhive library, which both
# read os.environ, need no other change. Plain env vars still work locally.
SECRET_ENV_VARS = (
    "SPEEDHIVE_UI_PASSWORD",
    "FLASK_SECRET_KEY",
    "ANTHROPIC_API_KEY",
    "RESEND_API_KEY",
    "SYNC_SECRET",
    "GOTIFY_APP_TOKEN",
)


def load_secret_files(environ=os.environ):
    for name in SECRET_ENV_VARS:
        path = environ.get(f"{name}_FILE")
        if path:
            value = Path(path).read_text(encoding="utf-8").strip()
            if not value:
                # An empty mounted file would pass the "is it set" checks and
                # /healthz, then break every login (Flask refuses an empty key).
                raise RuntimeError(f"{name}_FILE ({path}) is empty")
            environ[name] = value


load_secret_files()

# Shared globals
client = SpeedhiveClient.create()
storage = None
UI_PASSWORD = None

app_root = Path(__file__).resolve().parent.parent
data_root = Path(
    os.environ.get("SPEEDHIVE_DATA_DIR") or
    (app_root / "data")
)
DB_PATH = Path(os.environ.get("SPEEDHIVE_DB_PATH", data_root / "speedhive.db"))
DUMPS_ROOT = data_root / "saved_dumps"





PUBLIC_ENDPOINTS = {
    "login",
    "healthz",
    "static",
    "org_track_records_json",
    "org_track_records_status",
    "org_track_records_sync",
    "org_track_records_sync_status",
}


CSRF_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

MAX_UPLOAD_BYTES = int(os.environ.get("SPEEDHIVE_MAX_UPLOAD_MB") or 64) * 1024 * 1024
# A backup ZIP may expand to at most this much on disk while it is restored.
MAX_UNZIPPED_BYTES = 8 * MAX_UPLOAD_BYTES


def upload_too_large(_error):
    """413 from MAX_CONTENT_LENGTH: send form uploads back to their page with
    a readable message instead of a bare error."""
    limit_mb = MAX_UPLOAD_BYTES // (1024 * 1024)
    message = f"That file is too large (the limit is {limit_mb} MB)."
    org_id = (request.view_args or {}).get("org_id")
    targets = {
        "upload_local_dump": "org_operations",
        "org_track_records_import": "org_track_records_curated",
    }
    if org_id and request.endpoint in targets and str(org_id).isdigit():
        return redirect(url_for(targets[request.endpoint], org_id=int(org_id), error=message))
    return message, 413


def csrf_token():
    """The per-session token every login-gated form and fetch POST must echo."""
    token = session.get("_csrf_token")
    if not token:
        token = session["_csrf_token"] = secrets.token_urlsafe(32)
    return token


def check_csrf():
    # The public endpoints are machine-to-machine (GitLab CI) or the login form
    # itself; everything else that changes state needs the session's token.
    if request.method not in CSRF_METHODS or request.endpoint in PUBLIC_ENDPOINTS:
        return None
    if not current_app.config.get("CSRF_ENABLED", True):
        return None
    sent = request.form.get("csrf_token") or request.headers.get("X-CSRFToken") or ""
    expected = session.get("_csrf_token") or ""
    if not expected or not hmac.compare_digest(sent, expected):
        abort(400, description="The form expired or did not come from this site. Reload the page and try again.")
    return None


# A login lasts this long from the moment of login, however busy the session
# (the check below uses the login time, so the cookie can't slide forever).
SESSION_LIFETIME = timedelta(days=14)


def password_tag() -> str:
    """HMAC of the current site password, keyed by the secret key. Stored in
    the session at login: changing the password invalidates every session."""
    key = (current_app.secret_key or "").encode()
    return hmac.new(key, (UI_PASSWORD or "").encode(), hashlib.sha256).hexdigest()


def start_login_session() -> None:
    # A fresh session on login, so a cookie planted before it can't ride along.
    session.clear()
    session.permanent = True
    session["authenticated"] = True
    session["pw"] = password_tag()
    session["login_at"] = int(time.time())


def is_authenticated() -> bool:
    """A login made with the current password, within SESSION_LIFETIME."""
    if not session.get("authenticated") or not UI_PASSWORD:
        return False
    if not hmac.compare_digest(str(session.get("pw") or ""), password_tag()):
        return False
    login_at = session.get("login_at")
    if not isinstance(login_at, int):
        return False
    return 0 <= time.time() - login_at < SESSION_LIFETIME.total_seconds()


def require_login():
    if request.endpoint is None or request.endpoint in PUBLIC_ENDPOINTS:
        return None
    if is_authenticated():
        return None
    if session.get("authenticated"):
        session.clear()  # stale: password changed or login expired
    next_path = request.path if request.method == "GET" else None
    return redirect(url_for("login", next=next_path))


def sweep_orphaned_tasks() -> int:
    """Mark every 'running'/'stopping' task as interrupted.

    Only correct in the one server process at its startup, when every such
    row belongs to a daemon thread of a previous process (a restart, a crash)
    that will never update it again. gunicorn.conf.py calls this from
    post_worker_init; importing `app` anywhere else (a shell, a script, the
    tests) must not, or it would mark the live server's tasks as failed.
    Returns the number of tasks marked.
    """
    with storage.connect() as conn:
        orphaned = conn.execute(
            "SELECT task_id, payload FROM background_tasks WHERE status IN ('running', 'stopping')"
        ).fetchall()
        finished_at = iso_utc(utc_now())
        for row in orphaned:
            try:
                payload = json.loads(row["payload"]) if row["payload"] else {}
            except Exception:
                payload = {}
            payload["error"] = "Interrupted by server restart"
            conn.execute(
                "UPDATE background_tasks SET status = 'error', finished_at = ?, payload = ? WHERE task_id = ?",
                (finished_at, json.dumps(payload, ensure_ascii=False), row["task_id"]),
            )
        conn.commit()
    return len(orphaned)


def create_app() -> Flask:
    global storage, UI_PASSWORD
    app = Flask(__name__, template_folder="../templates", static_folder="../static")
    # Signs the login session. There is deliberately no fallback: this repo is
    # public, so any default here would let anyone mint a logged-in cookie.
    app.secret_key = os.environ["FLASK_SECRET_KEY"]
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SPEEDHIVE_INSECURE_COOKIES") != "1",
        # Largest request body accepted. The only uploads are backup ZIPs
        # (a few MB today) and curated-record NDJSON, so this leaves plenty of
        # headroom while stopping a client from filling the disk.
        MAX_CONTENT_LENGTH=MAX_UPLOAD_BYTES,
        # Logins expire SESSION_LIFETIME after login (enforced in
        # is_authenticated); the cookie is only re-sent when the session changes.
        PERMANENT_SESSION_LIFETIME=SESSION_LIFETIME,
        SESSION_REFRESH_EACH_REQUEST=False,
    )
    app.register_error_handler(413, upload_too_large)
    app.jinja_env.globals["csrf_token"] = csrf_token
    
    UI_PASSWORD = os.environ.get("SPEEDHIVE_UI_PASSWORD")
    storage = SpeedhiveStorage(DB_PATH)

    
    # Initialize the org_stats database table if not exists
    with storage.connect() as conn:
        try:
            cursor = conn.execute("PRAGMA table_info(org_stats)")
            cols = [row[1] for row in cursor.fetchall()]
            if cols and "session_type" not in cols:
                conn.execute("DROP TABLE org_stats")
                conn.commit()
        except Exception:
            pass

        conn.execute(
            "CREATE TABLE IF NOT EXISTS org_stats ("
            "org_id INTEGER, "
            "session_type TEXT, "
            "payload TEXT, "
            "calculated_at TEXT, "
            "accessed_at TEXT, "
            "PRIMARY KEY (org_id, session_type)"
            ")"
        )
        # Additive migration for installs that predate accessed_at (used to
        # prune stat-view variants nobody looks at anymore)
        try:
            cursor = conn.execute("PRAGMA table_info(org_stats)")
            cols = [row[1] for row in cursor.fetchall()]
            if "accessed_at" not in cols:
                conn.execute("ALTER TABLE org_stats ADD COLUMN accessed_at TEXT")
        except Exception:
            pass
        conn.execute(
            "CREATE TABLE IF NOT EXISTS background_tasks ("
            "task_id TEXT PRIMARY KEY, "
            "org_id INTEGER, "
            "task_type TEXT, "
            "status TEXT, "
            "payload TEXT, "
            "started_at TEXT, "
            "finished_at TEXT"
            ")"
        )
        conn.commit()


    # Configure global request hook
    app.before_request(require_login)
    app.before_request(check_csrf)
    
    # Register routes
    from app.routes.auth import register_routes as reg_auth
    from app.routes.dashboard import register_routes as reg_dashboard
    from app.routes.organizations import register_routes as reg_org
    from app.routes.sessions import register_routes as reg_sessions
    from app.routes.stats import register_routes as reg_stats
    from app.routes.track_records import register_routes as reg_track_records
    
    reg_auth(app)
    reg_dashboard(app)
    reg_org(app)
    reg_sessions(app)
    reg_track_records(app)
    reg_stats(app)

    @app.route("/healthz")
    def healthz():
        """Liveness for the container healthcheck: the storage DB opens and
        answers a trivial query. Public, sets no cookie, not access-logged."""
        import sqlite3
        try:
            conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2)
            try:
                conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            return {"ok": False}, 503
        return {"ok": True}

    @app.context_processor
    def inject_global_data():
        from datetime import datetime

        from flask import request, session
        from speedhive.utils.lap_analysis import parse_time_value

        from app.db import format_saved_at_display, list_stored_orgs, store_status_label

        org_list = list_stored_orgs()

        global_org_id = request.args.get("org_id") or (request.view_args.get("org_id") if request.view_args else None)
        if not global_org_id and request.path.startswith("/org/"):
            parts = request.path.split("/")
            if len(parts) > 2 and parts[2].isdigit():
                global_org_id = parts[2]
                
        # Resolve from session_id
        if not global_org_id:
            session_id = request.view_args.get("session_id") if request.view_args else None
            if not session_id and "/session/" in request.path:
                parts = request.path.split("/")
                for p in parts:
                    if p.isdigit():
                        session_id = p
                        break
            if session_id:
                try:
                    with storage.connect() as conn:
                        row = conn.execute("SELECT org_id FROM sessions WHERE session_id = ?", (int(session_id),)).fetchone()
                        if row and row[0]:
                            global_org_id = str(row[0])
                except Exception:
                    pass

        # Resolve from event_id
        if not global_org_id:
            event_id = request.view_args.get("event_id") if request.view_args else None
            if not event_id and "/event/" in request.path:
                parts = request.path.split("/")
                for p in parts:
                    if p.isdigit():
                        event_id = p
                        break
            if event_id:
                try:
                    with storage.connect() as conn:
                        row = conn.execute("SELECT org_id FROM events WHERE event_id = ?", (int(event_id),)).fetchone()
                        if row and row[0]:
                            global_org_id = str(row[0])
                except Exception:
                    pass

        # Resolve from championship_id
        if not global_org_id:
            championship_id = request.view_args.get("championship_id") if request.view_args else None
            if not championship_id and "/championship/" in request.path:
                parts = request.path.split("/")
                for p in parts:
                    if p.isdigit():
                        championship_id = p
                        break
            if championship_id:
                try:
                    import json
                    with storage.connect() as conn:
                        cursor = conn.execute("SELECT org_id, payload FROM org_championships")
                        for org_id_val, payload_str in cursor.fetchall():
                            try:
                                champs = json.loads(payload_str)
                                if isinstance(champs, list):
                                    for ch in champs:
                                        if str(ch.get("id")) == str(championship_id):
                                            global_org_id = str(org_id_val)
                                            break
                            except Exception:
                                pass
                            if global_org_id:
                                break
                except Exception:
                    pass

        # Fall back to the org chosen at login (or last explicitly visited)
        if not global_org_id:
            global_org_id = session.get("org_id")

        if not global_org_id and request.path == "/":
            if org_list:
                global_org_id = org_list[0]["id"]

        # Keep the session's org sticky: switching orgs via the navbar (or any
        # org-scoped URL) becomes the new default for URLs without an org in them.
        # Only written when it changes, so a page view doesn't re-sign the cookie.
        if global_org_id and is_authenticated() and session.get("org_id") != str(global_org_id):
            session["org_id"] = str(global_org_id)

        return {
            "org_list": org_list,
            "global_org_id": global_org_id,
            "authenticated": is_authenticated(),
            "datetime": datetime,
            "parse_time_value": parse_time_value,
            "format_saved_at_display": format_saved_at_display,
            "store_status_label": store_status_label,
        }
    
    return app

# Instantiate the global application object for backward compatibility with tests and run scripts
app = create_app()

