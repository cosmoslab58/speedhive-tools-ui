# Install virtual environment and dependencies (including test/lint tools)
install:
    python3 -m venv venv
    ./venv/bin/pip install --upgrade pip
    # Both pinned. Unpinned, CI linted against whatever ruff shipped that
    # week: 0.15 enabled 59 rules, 0.16 enabled 413, and a green build
    # turned into 312 errors in untouched code. lint rule selection is
    # now explicit in .ruff.toml too, so a bump is a deliberate act.
    ./venv/bin/pip install 'ruff==0.16.0' 'pytest==9.1.1'
    ./venv/bin/pip install -q --require-hashes --no-deps -r requirements.lock   # exactly the image's packages
    ./venv/bin/pip install -q --no-deps -e ./speedhive-tools

# The hashed lockfile the image installs: the newest versions requirements-deps.txt and
# speedhive-tools[llm] allow. patch-watch re-locks, tests and deploys nightly (update.toml).
lock:
    uv pip compile requirements-deps.txt speedhive-tools/pyproject.toml --extra llm --upgrade --generate-hashes --python-version 3.12 --python-platform x86_64-unknown-linux-gnu --custom-compile-command "just lock" -o requirements.lock -q

# Run the test suite
test:
    ./venv/bin/pytest

# Run the lint checks
lint:
    ./venv/bin/ruff check --exclude venv --exclude speedhive-tools .

# Run the local Flask server
run:
    SPEEDHIVE_INSECURE_COOKIES=1 ./venv/bin/flask run --host=0.0.0.0 --port=8854

# Deploy from anywhere (ssh to the deploy host and run deploy-local there). The
# manual path when CI can't do it -- an Actions outage, a missed webhook.
# DEPLOY_HOST is an ssh host name or alias (default: bodhi).
deploy_host := env_var_or_default("DEPLOY_HOST", "bodhi")

deploy:
    ssh {{deploy_host}} 'cd ~/projects/speedhive-tools-ui && just deploy-local'

# Build speedhive-tools-ui:local and redeploy the Portainer stack (portainer-stack.yml), rolling
# back to :previous unless healthy in 90 s. Run on the deploy host (CI's deploy job calls this).
deploy-local:
    ~/.local/opt/apps/current/shared/ops/portainer-deploy.sh speedhive-tools-ui {{justfile_directory()}}/portainer-stack.yml speedhive-tools-ui {{justfile_directory()}} {{justfile_directory()}}/Dockerfile speedhive-tools-ui

logs:
    docker logs -f --tail=50 speedhive-tools-ui

# Drop build cache and dangling images
prune:
    docker builder prune -f
    docker image prune -f

# Clean cache directories
clean:
    find . -type d -name "__pycache__" -exec rm -r {} +
    rm -rf .pytest_cache
