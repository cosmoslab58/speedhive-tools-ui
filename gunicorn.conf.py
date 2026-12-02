"""gunicorn settings for the container (Dockerfile CMD: gunicorn -c gunicorn.conf.py app:app)."""
import ipaddress
import os

from gunicorn.glogging import Logger

bind = "0.0.0.0:8854"
# One worker on purpose: the in-process org-analysis cache (app/analysis_cache.py,
# ~175 MB per org) and the login throttle are shared by every request instead of
# duplicated per worker. Threads give the concurrency.
workers = 1
worker_class = "gthread"
threads = 8
timeout = 180
graceful_timeout = 30
accesslog = "-"
errorlog = "-"
# The container root filesystem is read-only; nothing uses gunicorn's control
# socket, which would otherwise be created under $HOME.
control_socket_disable = True


def _trusted_proxies():
    nets = []
    for part in os.environ.get("SPEEDHIVE_TRUSTED_PROXIES", "").replace(",", " ").split():
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            continue
    return nets


class AccessLogger(Logger):
    """Access log that names the real client and leaves out healthchecks.

    Behind a trusted proxy (SPEEDHIVE_TRUSTED_PROXIES, the same list the login
    throttle uses) the client is the last X-Forwarded-For entry, the one the
    proxy itself appended. Anyone else is logged by socket address, so a forged
    header from a direct caller changes nothing.
    """

    trusted = _trusted_proxies()

    def access(self, resp, req, environ, request_time):
        if req.path == "/healthz":
            return
        super().access(resp, req, environ, request_time)

    def atoms(self, resp, req, environ, request_time):
        atoms = super().atoms(resp, req, environ, request_time)
        peer = environ.get("REMOTE_ADDR", "")
        try:
            peer_ip = ipaddress.ip_address(peer)
        except ValueError:
            return atoms
        if any(peer_ip in net for net in self.trusted):
            hops = [h.strip() for h in environ.get("HTTP_X_FORWARDED_FOR", "").split(",") if h.strip()]
            if hops:
                atoms["h"] = hops[-1]
        return atoms


logger_class = AccessLogger


def post_worker_init(worker):
    # Tasks left 'running' by a previous process (restart, crash, a worker
    # killed on timeout) will never finish; mark them interrupted. This runs
    # in the worker after the app is loaded and before it serves a request.
    # It assumes ONE worker (workers = 1 above): with more, a new worker would
    # mark its siblings' live tasks as failed.
    from app import sweep_orphaned_tasks

    count = sweep_orphaned_tasks()
    if count:
        worker.log.info("Marked %d interrupted background task(s) as failed", count)
