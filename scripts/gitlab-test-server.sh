#!/usr/bin/env bash
# Throwaway GitLab CE for the integration tests (pytest marker `gitlab`).
#   scripts/gitlab-test-server.sh up    # starts it; prints the FABRIKANT_TEST_GITLAB_* settings on stdout
#   scripts/gitlab-test-server.sh down
# Needs Docker and about 4 GB of free memory; the start takes several minutes. Listens on localhost only.
set -euo pipefail

# GitLab CE 19.6.1, pinned by digest; raise it deliberately.
IMAGE="${GITLAB_TEST_IMAGE:-gitlab/gitlab-ce@sha256:d3727f8b1a1ee6de44916bb9113f3dc40339dba2d6a6ad6ef331d0f239004056}"
NAME="${GITLAB_TEST_NAME:-fabrikant-gitlab-test}"
PORT="${GITLAB_TEST_PORT:-8929}"
TIMEOUT_S="${GITLAB_TEST_TIMEOUT_S:-900}"
POLL_S="${GITLAB_TEST_POLL_S:-2}" # between two readiness checks
URL="http://127.0.0.1:${PORT}"

up() {
  local password token
  password="$(openssl rand -base64 24)"
  token="glpat-$(openssl rand -hex 20)"
  docker run -d --name "$NAME" --shm-size 256m -p "127.0.0.1:${PORT}:80" \
    -e GITLAB_ROOT_PASSWORD="$password" \
    -e GITLAB_OMNIBUS_CONFIG="external_url 'http://localhost:${PORT}'; nginx['listen_port'] = 80;
      prometheus_monitoring['enable'] = false; registry['enable'] = false; gitlab_pages['enable'] = false;
      gitlab_kas['enable'] = false; puma['worker_processes'] = 0; sidekiq['concurrency'] = 5;
      postgresql['shared_buffers'] = '128MB'" \
    "$IMAGE" >/dev/null
  echo "waiting for GitLab (up to ${TIMEOUT_S}s) ..." >&2
  local end=$((SECONDS + TIMEOUT_S))
  until curl -fsS -o /dev/null -H "Host: localhost" "${URL}/users/sign_in" 2>/dev/null; do
    if ((SECONDS >= end)); then
      docker logs --tail 50 "$NAME" >&2
      echo "GitLab did not become ready" >&2
      exit 1
    fi
    sleep "$POLL_S"
  done
  # The token goes in over stdin so that it does not appear in a process list.
  printf '%s' "$token" | docker exec -i "$NAME" sh -c 'T=$(cat) gitlab-rails runner "
    t = User.find_by_username(%q(root)).personal_access_tokens.new(scopes: [:api], name: %q(tests), expires_at: 2.days.from_now)
    t.set_token(ENV[%q(T)]); t.save!"' >&2
  echo "FABRIKANT_TEST_GITLAB_URL=${URL}"
  echo "FABRIKANT_TEST_GITLAB_TOKEN=${token}"
}

case "${1:-}" in
  up) up ;;
  down) docker rm -f -v "$NAME" >/dev/null ;;
  *)
    echo "usage: $0 up|down" >&2
    exit 2
    ;;
esac
