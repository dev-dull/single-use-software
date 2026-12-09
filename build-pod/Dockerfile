FROM python:3.12-slim

# Avoid interactive prompts during package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl \
    ca-certificates \
    git \
    openssh-client \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js 24.x (LTS) for Claude Code CLI
RUN curl -fsSL https://deb.nodesource.com/setup_24.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Install Claude Code CLI globally, at the version pinned in package.json
# (kept there, not inline, so Dependabot can bump it).
COPY build-pod/package.json /tmp/sus-tools/package.json
RUN npm install -g "@anthropic-ai/claude-code@$(node -p "require('/tmp/sus-tools/package.json').dependencies['@anthropic-ai/claude-code']")" \
    && rm -rf /tmp/sus-tools

# Install ttyd — terminal-to-WebSocket bridge
# Use TARGETARCH (set by Docker Buildx) to pick the right binary, and verify it
# against the checksum from the release's SHA256SUMS.
ARG TARGETARCH
ARG TTYD_VERSION=1.7.7
ARG TTYD_SHA256_AMD64=8a217c968aba172e0dbf3f34447218dc015bc4d5e59bf51db2f2cd12b7be4f55
ARG TTYD_SHA256_ARM64=b38acadd89d1d396a0f5649aa52c539edbad07f4bc7348b27b4f4b7219dd4165
RUN if [ "$TARGETARCH" = "arm64" ]; then \
        TTYD_ARCH="aarch64"; TTYD_SHA256="$TTYD_SHA256_ARM64"; \
    else \
        TTYD_ARCH="x86_64"; TTYD_SHA256="$TTYD_SHA256_AMD64"; \
    fi && \
    curl -fsSL -o /usr/local/bin/ttyd \
    "https://github.com/tsl0922/ttyd/releases/download/${TTYD_VERSION}/ttyd.${TTYD_ARCH}" && \
    echo "${TTYD_SHA256}  /usr/local/bin/ttyd" | sha256sum -c - && \
    chmod +x /usr/local/bin/ttyd

# Pre-install common Python deps for SUS apps to avoid pip install on every cold start.
# These are the most common packages used by FastAPI + HTMX apps in SUS.
COPY build-pod/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

# Create working directory
RUN mkdir -p /repo/claude/skills


# Copy skill definitions with read-only permissions
COPY build-pod/claude/skills/ /repo/claude/skills/
RUN chmod 444 /repo/claude/skills/*.md

# Create non-root user for Claude Code (it refuses to run as root)
RUN useradd -m -s /bin/bash sus && chown -R sus:sus /repo
ENV PATH="/home/sus/.local/bin:${PATH}"

# Pre-configure Claude Code to suppress ALL interactive prompts:
# - ~/.claude/settings.json: disable auto-updater
# - ~/.claude.json: mark onboarding complete, trust /repo folder,
#   accept bypass mode, skip all first-run dialogs
# Platform instructions live at Claude Code's user-memory location so they are
# auto-loaded for every session regardless of cwd. (A file under /repo is NOT
# auto-discovered: Claude Code only walks the cwd's ancestor chain, and the
# session cwd /repo/{team}/{app} never passes through /repo/claude/. Keeping it
# out of /repo also keeps platform instructions out of the user's git repo.)
COPY build-pod/CLAUDE.md /home/sus/.claude/CLAUDE.md

RUN chmod 444 /home/sus/.claude/CLAUDE.md && \
    echo '{"autoUpdaterStatus":"disabled","defaultMode":"bypassPermissions"}' > /home/sus/.claude/settings.json && \
    echo '{ \
      "numStartups": 100, \
      "hasCompletedOnboarding": true, \
      "lastOnboardingVersion": "9.9.9", \
      "lastReleaseNotesSeen": "9.9.9", \
      "autoUpdates": false, \
      "hasSeenTasksHint": true, \
      "opus46FeedSeenCount": 100, \
      "opus1mMergeNoticeSeenCount": 100, \
      "projects": { \
        "/repo": { \
          "allowedTools": [], \
          "hasTrustDialogAccepted": true, \
          "hasCompletedProjectOnboarding": true, \
          "projectOnboardingSeenCount": 100 \
        } \
      } \
    }' > /home/sus/.claude.json && \
    chown -R sus:sus /home/sus/.claude /home/sus/.claude.json

# Disable the Claude Code auto-updater at the environment level
ENV DISABLE_AUTOUPDATER=1

WORKDIR /repo

# Copy and set up entrypoints (build pod uses entrypoint.sh, run pod uses run-entrypoint.sh)
COPY build-pod/entrypoint.sh /entrypoint.sh
COPY build-pod/run-entrypoint.sh /run-entrypoint.sh
RUN chmod +x /entrypoint.sh /run-entrypoint.sh

# Expose ports:
#   8080 — Claude Code terminal (ttyd WebSocket)
#   3000 — App preview
EXPOSE 8080 3000

USER sus
ENTRYPOINT ["/entrypoint.sh"]
