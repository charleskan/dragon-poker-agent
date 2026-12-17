#!/usr/bin/env bash
# Disposable TLS PostgreSQL and the production image. No published ports or cloud credentials.
set -euo pipefail
umask 077
tmp=$(mktemp -d)
network="drapo-qa-$(basename "$tmp" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9')"
image=drapo-cloud:check
origin=https://drapo-web-481892049079.asia-northeast1.run.app
database=postgresql://drapo_test:isolated-ci-test@postgres/drapo
function clean() {
  for name in web1 web2 worker db; do
    docker rm -f "$network-$name" >/dev/null 2>&1 || true
  done
  docker network rm "$network" >/dev/null 2>&1 || true
  rm -rf "$tmp"
}
docker network create --internal "$network" >/dev/null
trap clean EXIT
openssl req -newkey rsa:2048 -nodes -keyout "$tmp/key.pem" -out "$tmp/cert.pem" \
  -subj '/CN=postgres' -addext subjectAltName=DNS:postgres -x509 -days 1 2>/dev/null
chmod 644 "$tmp/cert.pem"  # only the disposable CA certificate, never the server key
docker run -d --name "$network-db" --network "$network" --network-alias postgres \
  -e POSTGRES_USER=drapo_test -e POSTGRES_DB=drapo -e POSTGRES_PASSWORD=isolated-ci-test \
  -v "$tmp:/tls:ro" postgres:17-alpine sh -ec '
    cp /tls/key.pem /tmp/key.pem
    cp /tls/cert.pem /tmp/cert.pem
    chown postgres:postgres /tmp/key.pem /tmp/cert.pem
    chmod 600 /tmp/key.pem
    exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file=/tmp/cert.pem -c ssl_key_file=/tmp/key.pem
  ' >/dev/null
for _ in {1..45}; do
  if docker exec "$network-db" pg_isready -h 127.0.0.1 -U drapo_test -d drapo >/dev/null; then break; fi
  sleep 1
done
docker exec "$network-db" pg_isready -h 127.0.0.1 -U drapo_test -d drapo
common=(--network "$network" --platform linux/amd64 -e DATABASE_URL="$database" -e DRAPO_ORIGIN="$origin"
        -e DRAPO_TRANSFER_LOOKUP_KEY="$(openssl rand -hex 32)"
        -v "$tmp/cert.pem:/etc/ssl/certs/ca-certificates.crt:ro")
function web_check() {
  docker run -d --name "$network-web$1" "${common[@]}" -e DRAPO_COMPONENT=web \
    -e DJANGO_SECRET_KEY=isolated-test-signing-key-longer-than-fifty-bytes-do-not-use-in-prod \
    -e DRAPO_INITIAL_ADMIN=isolated-initial-password-4567-test "$image" >/dev/null
  docker exec -i "$network-web$1" python - "$1" < infra/smoke_web.py || {
    docker logs "$network-web$1" --tail 15
    exit 1
  }
}
web_check 1
web_check 2
docker run --name "$network-worker" "${common[@]}" -e DRAPO_COMPONENT=worker -e CLOUSD_API_KEY=disabled -e OPENROUTER_API_KEY=disabled \
  -e DRAPO_VISION_MODEL=gemini-3.1-flash-lite -e CLOUD_RUN_EXECUTION=local-smoke "$image"
echo "Worker ignored an execution with no pending work."
