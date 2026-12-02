import json
import sys
import urllib.request
from pathlib import Path

from jinja2 import Template
from speedhive.workflows.track_records import curation as track_records

# Defaults when an org has no settings.json (or no "notifications" block):
# the Settings page shows these same values, so what it says is what happens.
NOTIFICATION_DEFAULTS = {"enabled": True, "de_duplicate": True}

RESEND_TIMEOUT_SECONDS = 20


def notification_settings(org_id: int) -> dict:
    """The org's notification toggles, with the documented defaults filled in."""
    from app import data_root
    from app.utils import read_json_file
    settings_file = Path(data_root) / "orgs" / str(org_id) / "settings.json"
    config = read_json_file(settings_file) or {}
    toggles = config.get("notifications") if isinstance(config.get("notifications"), dict) else {}
    return {key: bool(toggles.get(key, default)) for key, default in NOTIFICATION_DEFAULTS.items()}


def notification_recipients(org_id: int) -> tuple[str | None, str | None, list[str]]:
    """(Resend API key, from address, to addresses), per-org overrides first."""
    from speedhive.settings import get_org_env_var
    resend_api_key = get_org_env_var("RESEND_API_KEY", org_id)
    from_email = get_org_env_var("NOTIFICATION_FROM_EMAIL", org_id)
    to_raw = get_org_env_var("NOTIFICATION_TO_EMAILS", org_id) or ""
    return resend_api_key, from_email, [e.strip() for e in to_raw.split(",") if e.strip()]


def candidate_identity(candidate: dict) -> tuple[str, str, str, str]:
    """(class, lap, driver, date) of a review-queue candidate, normalized."""
    proposed = candidate.get("proposed") or {}
    return track_records.rejected_key(
        proposed.get("classAbbreviation"),
        proposed.get("lapTime"),
        proposed.get("driverName"),
        proposed.get("date"),
    )


def _notified_path(p) -> Path:
    return Path(p["dir"]) / "notified.json"


def _load_notified(p) -> set[tuple]:
    doc = track_records.load_json(_notified_path(p), {"identities": []})
    return {tuple(item) for item in doc.get("identities", []) if isinstance(item, list) and len(item) == 4}


def _save_notified(p, identities: set[tuple]) -> None:
    track_records.save_json(_notified_path(p), {"identities": sorted(list(i) for i in identities)})


def _send_resend_notification(org_id_int: int, candidates: list, resend_api_key: str, from_email: str, to_emails: list) -> dict:
    total_candidates = len(candidates)

    template_path = Path(__file__).resolve().parent.parent / "templates" / "emails" / "track_records_review.html"
    template = Template(template_path.read_text(encoding="utf-8"))
    email_html = template.render(org_id_int=org_id_int, total_candidates=total_candidates)

    payload = {
        "from": from_email,
        "to": to_emails,
        "subject": f"WHRRI Track Records: Review Required ({total_candidates} new candidates)",
        "html": email_html
    }

    req = urllib.request.Request(
        "https://api.resend.com/emails",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {resend_api_key}",
            "Content-Type": "application/json",
            # Cloudflare in front of api.resend.com blocks urllib's default
            # "Python-urllib/x.y" User-Agent (403, Cloudflare error 1010) --
            # any real User-Agent string clears it.
            "User-Agent": "speedhive-tools-ui/1.0 (+https://github.com/ncrosty58/speedhive-tools-ui)",
        },
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=RESEND_TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read().decode("utf-8"))


def notify_review_queue(org_id: int, *, force: bool = False) -> dict:
    """Email the operators about the org's review queue. The one path for both
    the automatic post-scan email and the manual /notify route.

    Every candidate identity (class, lap, driver, date) that has been emailed
    is remembered in track_records/notified.json. With "Skip repeat emails"
    on, an email goes out only when the queue holds an identity not emailed
    yet -- approving or rejecting entries never re-sends, and a new
    candidate always does. `force` (the manual route) sends regardless.

    Returns {"status": "sent"|"skipped"|"error", ...} for the caller to record.
    """
    p = track_records.paths_for_org(_track_records_root(), org_id)
    settings = notification_settings(org_id)
    if not force and not settings["enabled"]:
        return {"status": "skipped", "reason": "Notifications are turned off for this organization."}

    resend_api_key, from_email, to_emails = notification_recipients(org_id)
    missing = [name for name, val in (
        ("Resend API key", resend_api_key), ("from address", from_email), ("recipients", to_emails),
    ) if not val]
    if missing:
        return {"status": "skipped", "reason": f"Not configured: {', '.join(missing)}."}

    # Pick (and reserve) the identities to announce under the org lock, so
    # two scans finishing together can't both email the same new candidate.
    with track_records.org_lock(p):
        candidates = track_records.load_candidates(p).get("candidates", [])
        if not candidates:
            return {"status": "skipped", "reason": "No pending candidates."}
        queue_ids = {candidate_identity(c) for c in candidates}
        if not _notified_path(p).exists() and track_records.load_candidates(p).get("last_notified_fingerprint"):
            # First run after the switch from the old whole-queue fingerprint:
            # that queue was already emailed, so start from it instead of
            # emailing everyone the same list again.
            _save_notified(p, queue_ids)
        notified = _load_notified(p)
        new_ids = queue_ids - notified
        if not force and settings["de_duplicate"] and not new_ids:
            return {"status": "skipped", "reason": "Every pending candidate was already emailed."}
        # The whole queue counts as emailed now; identities that left it
        # (approved, rejected) are forgotten.
        _save_notified(p, queue_ids)

    try:
        response = _send_resend_notification(org_id, candidates, resend_api_key, from_email, to_emails)
    except Exception as exc:
        # Un-reserve what this attempt claimed, re-reading first: a scan or
        # another send may have changed the file meanwhile.
        with track_records.org_lock(p):
            _save_notified(p, _load_notified(p) - new_ids)
        print(f"[Notifier] Sending failed for Org {org_id}: {exc!s}", file=sys.stderr)
        return {"status": "error", "error": f"Sending via Resend failed: {exc!s}"}

    print(f"[Notifier] Review notification sent for Org {org_id} ({len(new_ids)} new).")
    return {
        "status": "sent",
        "candidates": len(candidates),
        "new_candidates": len(new_ids),
        "resend_id": (response or {}).get("id"),
    }


def _track_records_root():
    from app.tasks import TRACK_RECORDS_ROOT
    return TRACK_RECORDS_ROOT


def _auto_notify_for_org(org_id: int) -> dict:
    """Post-scan email; never raises. Returns the outcome for the task row."""
    try:
        return notify_review_queue(org_id)
    except Exception as exc:
        print(f"[Notifier] Error executing auto-notification for Org {org_id}: {exc!s}", file=sys.stderr)
        return {"status": "error", "error": str(exc)}
