#!/usr/bin/env bash
set -euo pipefail

# ---------------------------------------------------------------------------
# SUS Run Pod Entrypoint
#
# Long-lived pod that serves a published app on port 3000.
# Clones the app repo, checks out main, and runs the appropriate server
# based on the app's files (FastAPI, Node, or static).
#
# Environment variables:
#   GIT_REPO_URL  — repository clone URL
#   GIT_TOKEN     — token for HTTPS auth (optional)
#   GIT_COMMIT    — the commit the app's active version was published from
#                   (optional; without it the default branch is served)
#   APP_TEAM      — the app's category
#   APP_SLUG      — the app's slug
# ---------------------------------------------------------------------------

git config --global user.name  "sus-runner"
git config --global user.email "sus-runner@localhost"
git config --global --add safe.directory /repo

REPO_URL="${GIT_REPO_URL:-}"
if [ -n "${GIT_TOKEN:-}" ] && [ -n "$REPO_URL" ]; then
    # user:password form — username-only token URLs cannot push non-interactively.
    REPO_URL=$(echo "$REPO_URL" | sed -e "s|^https://|https://x-access-token:${GIT_TOKEN}@|" -e "s|^http://|http://x-access-token:${GIT_TOKEN}@|")
fi

if [ -z "$REPO_URL" ]; then
    echo "ERROR: GIT_REPO_URL is not set" >&2
    exit 1
fi

# Clone the repo to a writable location (sus user has write access to home).
APP_ROOT="/home/sus/app"
rm -rf "$APP_ROOT"
git clone --depth 1 "$REPO_URL" "$APP_ROOT"

# Serve the app's active version (#152). A run pod that only follows the default
# branch would undo a rollback as soon as the pod is replaced.
if [ -n "${GIT_COMMIT:-}" ]; then
    # Only a hex commit hash is allowed: it goes on a git command line and into
    # the pod label, so a value starting with '-' or a placeholder must fail.
    if ! [[ "$GIT_COMMIT" =~ ^[0-9a-f]{7,40}$ ]]; then
        echo "ERROR: GIT_COMMIT is not a commit hash: $GIT_COMMIT" >&2
        exit 1
    fi
    if ! git -C "$APP_ROOT" fetch --depth 1 origin "$GIT_COMMIT" 2>/dev/null; then
        # Some servers refuse a fetch by sha, and the shallow clone tracks only
        # the default branch; unshallow every branch so a commit from another
        # branch can be checked out too.
        git -C "$APP_ROOT" fetch --unshallow origin \
            "+refs/heads/*:refs/remotes/origin/*"
    fi
    git -C "$APP_ROOT" checkout --detach "$GIT_COMMIT"
    echo "Serving commit $GIT_COMMIT"
fi

APP_DIR="${APP_ROOT}/${APP_TEAM}/${APP_SLUG}"
if [ ! -d "$APP_DIR" ]; then
    echo "ERROR: app directory $APP_DIR not found in repo" >&2
    exit 1
fi

cd "$APP_DIR"

# Detect stack and start the server.
if [ -f requirements.txt ] && grep -qiE 'fastapi|uvicorn' requirements.txt 2>/dev/null; then
    pip install --user -q -r requirements.txt
    exec python3 -m uvicorn main:app --host 0.0.0.0 --port 3000
elif [ -f package.json ]; then
    npm install --silent
    if grep -q '"start"' package.json; then
        exec npm start
    else
        exec node server.js
    fi
elif [ -f index.html ]; then
    exec python3 -m http.server 3000 --bind 0.0.0.0
else
    echo "ERROR: no recognized app stack in $APP_DIR" >&2
    exit 1
fi
