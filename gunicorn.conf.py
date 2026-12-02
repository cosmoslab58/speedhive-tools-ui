"""gunicorn settings file. gunicorn reads ./gunicorn.conf.py from its working
directory by default (the image's WORKDIR /app), so the Dockerfile's CMD
needs no flag for it; command-line options still win over anything here.

Only server-lifecycle hooks live here.
"""


def post_worker_init(worker):
    # Tasks left 'running' by a previous process (restart, crash, a worker
    # killed on timeout) will never finish; mark them interrupted. This runs
    # in the worker after the app is loaded and before it serves a request.
    # It assumes ONE worker (the Dockerfile runs --workers 1): with more, a
    # new worker would mark its siblings' live tasks as failed.
    from app import sweep_orphaned_tasks

    count = sweep_orphaned_tasks()
    if count:
        worker.log.info("Marked %d interrupted background task(s) as failed", count)
