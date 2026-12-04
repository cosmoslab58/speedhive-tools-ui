FROM python:3.15-slim@sha256:08a4c22c92b79ec821a7ad49768480039ee5b7accac3955228e75366e30abc8e

WORKDIR /app

# The root filesystem is read-only in production: no .pyc files, unbuffered logs.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Third-party dependencies first, in their own layer: a speedhive-tools bump
# below does not reinstall them.
# Exactly the hashed lock (requirements.txt, compiled from requirements.in; Dependabot bumps it
# nightly), then the library itself without dependencies (back-end review M3).
COPY requirements.txt .
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements.txt

# The speedhive library (git submodule), then the app.
COPY speedhive-tools ./speedhive-tools
RUN pip install --no-cache-dir --no-deps ./speedhive-tools

COPY . .

# Run as an unprivileged user. uid/gid 1000 on purpose: it owns the
# bind-mounted data directory on the host, which the app writes (per-org
# settings, caches, dumps). Temp files go to /tmp.
RUN groupadd --gid 1000 app \
    && useradd --uid 1000 --gid 1000 --create-home --shell /usr/sbin/nologin app
USER 1000:1000

EXPOSE 8854

HEALTHCHECK --interval=60s --timeout=5s --retries=3 --start-period=60s --start-interval=3s \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8854/healthz', timeout=4)"]

# Settings (single worker, threads, access log) live in gunicorn.conf.py.
CMD ["gunicorn", "-c", "gunicorn.conf.py", "app:app"]
