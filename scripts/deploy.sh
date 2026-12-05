#!/usr/bin/env bash
# =====================================================================
# VivoGuard AI — one-shot deploy script
# Run this on the target server after cloning the repo.
# =====================================================================
set -euo pipefail

cd "$(dirname "$0")/.."

# Site-specific minimums for fresh inference feeds and in-window recordings.
# Redeployments also preserve the current inference and recording coverage.
DEPLOY_MIN_FRESH_CAMERAS=${DEPLOY_MIN_FRESH_CAMERAS-0}
DEPLOY_MIN_RECORDING_CAMERAS=${DEPLOY_MIN_RECORDING_CAMERAS-0}
if [[ ! "$DEPLOY_MIN_FRESH_CAMERAS" =~ ^[0-9]+$ ||
      ! "$DEPLOY_MIN_RECORDING_CAMERAS" =~ ^[0-9]+$ ]]; then
  echo "Deployment camera minimums must be nonnegative integers" >&2
  exit 1
fi

# 1. Sanity-check prerequisites.
command -v docker >/dev/null         || { echo "docker not found"; exit 1; }
docker compose version >/dev/null    || { echo "docker compose plugin not found"; exit 1; }
[ -f .env.example ]                  || { echo ".env.example missing — wrong dir?"; exit 1; }

# 2. Generate .env if missing. Strong secrets are minted automatically.
if [ ! -f .env ]; then
  echo "→ generating .env"
  cp .env.example .env

  FERNET=$(python3 -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())" 2>/dev/null \
           || docker run --rm python:3.11-slim sh -c "pip install -q cryptography && python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'")
  JWT=$(python3 -c "import secrets; print(secrets.token_urlsafe(48))" 2>/dev/null \
        || docker run --rm python:3.11-slim python -c "import secrets; print(secrets.token_urlsafe(48))")
  PG_PW=$(openssl rand -base64 24 | tr -d '/=+')
  S3_PW=$(openssl rand -base64 24 | tr -d '/=+')

  sed -i "s|^CREDENTIALS_FERNET_KEY=.*|CREDENTIALS_FERNET_KEY=${FERNET}|" .env
  sed -i "s|^JWT_SECRET=.*|JWT_SECRET=${JWT}|"                            .env
  sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=${PG_PW}|"            .env
  sed -i "s|^S3_SECRET_KEY=.*|S3_SECRET_KEY=${S3_PW}|"                    .env

  echo
  echo "Edit .env to set BOOTSTRAP_ADMIN_EMAIL / BOOTSTRAP_ADMIN_PASSWORD,"
  echo "USE_GPU, SMTP_*, TWILIO_*, WEBHOOK_*, then re-run this script."
  exit 0
fi

# 3. Build images. Build every named application service explicitly so a new
# queue/worker cannot be omitted from a release by an obsolete service alias.
release_revision=$(git rev-parse --verify HEAD)
build_changes=$(git status --porcelain=v1 --untracked-files=all -- .dockerignore backend frontend streamer 'docker-compose*.yml')
if [ -n "$build_changes" ]; then
  echo "Release preflight failed: application build inputs differ from Git HEAD" >&2
  exit 1
fi
export VIVOGUARD_RELEASE_REVISION="$release_revision"
app_services=(api streamer worker-inference worker-alerts worker-training recorder frontend)
bash scripts/verify-release-ancestry.sh "$release_revision" "${app_services[@]}"
bash scripts/pin-rollback-images.sh "${app_services[@]}"
echo "→ building api image"
docker compose build api

echo "→ building remaining images"
docker compose build "${app_services[@]:1}"

# Measure the running fleet with the candidate's validator before replacing
# any services. First installs have no running fleet to measure.
if ! running_inference=$(docker compose ps --status running -q worker-inference); then
  echo "Release preflight failed: cannot list inference workers" >&2
  exit 1
fi
if [ -n "$running_inference" ]; then
  if ! live_fresh_minimum=$(
    docker compose exec -T redis redis-cli --raw GET vg:inference:health \
      | docker compose run --rm --no-deps -T --entrypoint python api \
        -m app.utils.inference_recovery --baseline-fresh-minimum \
        --minimum-cameras "$DEPLOY_MIN_FRESH_CAMERAS"
  ) || [[ ! "$live_fresh_minimum" =~ ^[0-9]+$ ]]; then
    echo "Release preflight failed: current inference coverage could not be verified" >&2
    exit 1
  fi
  DEPLOY_MIN_FRESH_CAMERAS="$live_fresh_minimum"
  echo "→ minimum fresh inference feeds after restart: $DEPLOY_MIN_FRESH_CAMERAS"
fi

if ! running_recorder=$(docker compose ps --status running -q recorder); then
  echo "Release preflight failed: cannot list recorder workers" >&2
  exit 1
fi
if [ -n "$running_recorder" ]; then
  if ! live_recording_minimum=$(
    docker compose exec -T redis redis-cli --raw GET vg:recording:health \
      | docker compose run --rm --no-deps -T --entrypoint python recorder \
        -m app.utils.inference_recovery --baseline-recording-minimum \
        --minimum-cameras "$DEPLOY_MIN_RECORDING_CAMERAS"
  ) || [[ ! "$live_recording_minimum" =~ ^[0-9]+$ ]]; then
    echo "Release preflight failed: current recording coverage could not be verified" >&2
    exit 1
  fi
  DEPLOY_MIN_RECORDING_CAMERAS="$live_recording_minimum"
  echo "→ minimum cameras recording after restart: $DEPLOY_MIN_RECORDING_CAMERAS"
fi

# 4. Start only stateful dependencies.  Keep the currently running API and
# workers on the old image while the new schema is applied; migrations in a
# release must remain backwards-compatible for this short overlap window.
echo "→ starting database and queue"
docker compose up -d postgres redis

# 5. Wait for postgres health, then migrate with the newly built API image.
echo "→ waiting for postgres health"
for i in $(seq 1 60); do
  if docker compose exec -T postgres pg_isready -U "$(grep POSTGRES_USER .env | cut -d= -f2)" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done

echo "→ running alembic migrations"
docker compose run --rm --no-deps api alembic upgrade head

# 6. Recreate the application tier only after the schema is ready.  Nginx
# resolves Compose service names at startup, so refresh it after an API
# container replacement to avoid a stale upstream address and public 502s.
echo "→ starting application services"
docker compose up -d
# An old supervisor heartbeat can survive recreation in Redis.
INFERENCE_RECOVERY_AFTER=$(date +%s)
docker compose restart nginx

bash scripts/verify-release-sources.sh "$release_revision" "${app_services[@]}"

echo "→ waiting for API health"
for i in $(seq 1 60); do
  if docker compose exec -T api curl -fsS http://localhost:8000/healthz >/dev/null 2>&1; then
    break
  fi
  if [ "$i" -eq 60 ]; then
    echo "API failed to become healthy"
    docker compose ps
    exit 1
  fi
  sleep 2
done

echo "→ verifying nginx-to-API routing"
for i in $(seq 1 20); do
  # Use the loopback IPv4 address because BusyBox may resolve localhost to
  # ::1 while nginx only listens on IPv4.  The TLS profile redirects port 80
  # to its self-signed loopback hostname, so certificate verification must be
  # disabled for this container-internal probe.  The public certificate is
  # verified separately by the external production check.
  if docker compose exec -T nginx wget --no-check-certificate -qO- \
       http://127.0.0.1/api/healthz \
       | grep -q '"status":"ok"'; then
    break
  fi
  if [ "$i" -eq 20 ]; then
    echo "nginx cannot reach the healthy API"
    docker compose logs --tail=100 nginx api
    exit 1
  fi
  sleep 1
done

# A healthy API does not prove that camera inference recovered after the
# application tier was recreated.  In particular, restarting the streamer can
# temporarily empty the frame buffer and create a fleet-wide observation gap.
# Do not declare the release complete until the authoritative supervisor
# heartbeat is fresh, both critical and standard cameras meet their SLA,
# and a configured fleet has fresh frames and active inference.
# Also require a current recorder heartbeat and evidence of recording when
# an enabled recorder is in an active window with cameras scheduled.
echo "→ waiting for inference and recording recovery"
INFERENCE_RECOVERY_TIMEOUT_SECONDS=${DEPLOY_INFERENCE_RECOVERY_TIMEOUT_SECONDS:-600}
INFERENCE_RECOVERY_POLL_SECONDS=${DEPLOY_INFERENCE_RECOVERY_POLL_SECONDS:-5}
INFERENCE_RECOVERY_DEADLINE=$((SECONDS + INFERENCE_RECOVERY_TIMEOUT_SECONDS))
while true; do
  INFERENCE_HEALTH_JSON=$(
    docker compose exec -T redis redis-cli --raw GET vg:inference:health \
      2>/dev/null || true
  )
  if [ -n "$INFERENCE_HEALTH_JSON" ] && printf '%s' "$INFERENCE_HEALTH_JSON" \
      | docker compose exec -T api python -m app.utils.inference_recovery --after "$INFERENCE_RECOVERY_AFTER" \
        --minimum-cameras "$DEPLOY_MIN_FRESH_CAMERAS" \
      && docker compose exec -T recorder python -m app.utils.inference_recovery \
        --recording-after "$INFERENCE_RECOVERY_AFTER" \
        --minimum-cameras "$DEPLOY_MIN_RECORDING_CAMERAS"; then
    break
  fi
  if [ "$SECONDS" -ge "$INFERENCE_RECOVERY_DEADLINE" ]; then
    echo "inference or recording coverage failed to recover after deploy"
    echo "Required camera minimums are $DEPLOY_MIN_FRESH_CAMERAS fresh and $DEPLOY_MIN_RECORDING_CAMERAS recording"
    if [ -z "$INFERENCE_HEALTH_JSON" ] || ! printf '%s' "$INFERENCE_HEALTH_JSON" \
        | docker compose exec -T api python -m app.utils.inference_recovery --summary; then
      echo "latest inference health: unavailable"
    fi
    docker compose exec -T recorder python -m app.utils.inference_recovery \
      --recording-after "$INFERENCE_RECOVERY_AFTER" --explain \
      --minimum-cameras "$DEPLOY_MIN_RECORDING_CAMERAS" || true
    docker compose ps --format '{{.Service}} {{.State}} {{.Health}}' streamer worker-inference recorder
    exit 1
  fi
  sleep "$INFERENCE_RECOVERY_POLL_SECONDS"
done

# 7. (Optional) pre-download base YOLOv8 weights so the first inference run
# isn't blocked on a network fetch.
echo "→ pre-downloading YOLOv8 base weights"
mkdir -p data/models
for w in yolov8n.pt yolov8s.pt; do
  if [ ! -f "data/models/$w" ]; then
    curl -fL -o "data/models/$w" "https://github.com/ultralytics/assets/releases/download/v8.3.0/$w" || true
  fi
done

echo
echo "=================================================================="
echo "  Deploy complete."
echo "  UI:        http://$(hostname -I | awk '{print $1}')/"
echo "  API docs:  http://$(hostname -I | awk '{print $1}')/api/docs"
echo "  Sign in:   $(grep BOOTSTRAP_ADMIN_EMAIL .env | cut -d= -f2)"
echo "             (password is in .env: BOOTSTRAP_ADMIN_PASSWORD)"
echo "=================================================================="
