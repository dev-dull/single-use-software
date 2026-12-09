FROM python:3.13-slim

# tini reaps orphaned git helper processes; without an init, uvicorn is PID 1
# and they pile up as zombies until the container hits pids.max (#124).
RUN apt-get update && apt-get install -y --no-install-recommends git tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY landing/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY landing/app/ ./app/
COPY claude/skills/ /repo/claude/skills/

ENV SUS_SKILLS_DIR=/repo/claude/skills

EXPOSE 8000

# -s: register as a subreaper so tini still reaps when it isn't PID 1
# (e.g. the pod runs with shareProcessNamespace).
ENTRYPOINT ["/usr/bin/tini", "-s", "--"]
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
