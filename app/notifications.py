import json
import sys
import urllib.parse
import urllib.request
from pathlib import Path

from jinja2 import Template
from speedhive.workflows.track_records import curation as track_records


def _send_resend_notification(org_id_int: int, candidates: list, resend_api_key: str, from_email: str, to_emails: list) -> dict:
    total_candidates = len(candidates)

    # Read and render template
    from app import UI_PASSWORD
    template_path = Path(__file__).resolve().parent.parent / "templates" / "emails" / "track_records_review.html"
    template_content = template_path.read_text(encoding="utf-8")
    template = Template(template_content)
    email_html = template.render(
        org_id_int=org_id_int,
        total_candidates=total_candidates,
        UI_PASSWORD=UI_PASSWORD
    )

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
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _auto_notify_for_org(org_id: int) -> None:
    from app.tasks import TRACK_RECORDS_ROOT
    try:
        from app import data_root
        settings_file = Path(data_root) / "orgs" / str(org_id) / "settings.json"
        if not settings_file.exists():
            print(f"[Notifier] Org {org_id} settings.json missing. Skipping auto-notification.")
            return

        p = track_records.paths_for_org(TRACK_RECORDS_ROOT, org_id)

        with open(settings_file) as f:
            config = json.load(f)

        notif_config = config.get("notifications", {})
        if not notif_config.get("enabled", True):
            print(f"[Notifier] Notifications disabled for Org {org_id}. Skipping.")
            return

        # Resend/notification credentials can be overridden per-org.
        from speedhive.settings import get_org_env_var
        resend_api_key = get_org_env_var("RESEND_API_KEY", org_id)
        from_email = get_org_env_var("NOTIFICATION_FROM_EMAIL", org_id)
        to_emails_raw = get_org_env_var("NOTIFICATION_TO_EMAILS", org_id)
        to_emails = [e.strip() for e in to_emails_raw.split(",") if e.strip()] if to_emails_raw else None

        if not resend_api_key or not from_email or not to_emails:
            print(f"[Notifier] Missing configuration key(s) for Org {org_id}. Skipping email.")
            return

        candidates_data = track_records.load_candidates(p)
        candidates = candidates_data.get("candidates", [])
        if not candidates:
            return

        # De-duplication check: compute fingerprint
        fingerprint_list = sorted([
            f"{c.get('type')}:{c.get('proposed', {}).get('classAbbreviation')}:{c.get('proposed', {}).get('lapTime')}:{c.get('proposed', {}).get('date')}"
            for c in candidates
        ])
        fingerprint = ",".join(fingerprint_list)

        last_notified = candidates_data.get("last_notified_fingerprint")
        if not notif_config.get("de_duplicate", True) or last_notified != fingerprint:
            # Send email
            print(f"[Notifier] Sending review notification for Org {org_id} to {to_emails}...")
            _send_resend_notification(org_id, candidates, resend_api_key, from_email, to_emails)

            # Update last_notified_fingerprint on disk, re-reading under the
            # org lock: a scan may have rewritten candidates while the email was sent.
            with track_records.org_lock(p):
                fresh = track_records.load_candidates(p)
                fresh["last_notified_fingerprint"] = fingerprint
                track_records.save_candidates(p, fresh)
            print(f"[Notifier] Notification sent successfully for Org {org_id}.")
        else:
            print(f"[Notifier] Pending candidates for Org {org_id} have not changed. Skipping duplicate email.")

    except Exception as exc:
        print(f"[Notifier] Error executing auto-notification for Org {org_id}: {exc!s}", file=sys.stderr)
