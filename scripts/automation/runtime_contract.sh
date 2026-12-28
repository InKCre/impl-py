#!/usr/bin/env bash

source "$(dirname "$0")/_common.sh"

require_env IMAGE_TAG

pg_image="pgvector/pgvector:pg17@sha256:d2ef61f42ef767baa5a1475393303cc235bcd92febd9d7014eddb48b41f3bad0"

remove_contract_database() {
  local cleanup_status=0
  if [ -n "${database_id:-}" ]; then
    docker rm --force --volumes "$database_id" >/dev/null || cleanup_status=1
  fi
  if [ -n "${network_id:-}" ]; then
    docker network rm "$network_id" >/dev/null || cleanup_status=1
  fi
  return "$cleanup_status"
}

start_contract_database() {
  local database="$1"
  local ready
  trap remove_contract_database EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  network_id="$(docker network create "inkcre-contract-$(python3 -c 'import uuid; print(uuid.uuid4())')")"
  database_id="$(docker run --detach --network "$network_id" --network-alias inkcre-contract-db \
    --env "POSTGRES_DB=$database" --env POSTGRES_PASSWORD=contract-db "$pg_image")"
  contract_database_url="postgresql+psycopg://postgres:contract-db@inkcre-contract-db:5432/$database"
  for ready in $(seq 1 30); do
    if contract_psql --command 'SELECT 1' >/dev/null 2>&1; then return; fi
    sleep 1
  done
  docker logs "$database_id" >&2
  echo "Disposable contract database did not become ready" >&2
  exit 1
}

contract_psql() {
  docker exec --interactive "$database_id" sh -c \
    'PGPASSWORD="$POSTGRES_PASSWORD" exec psql --host 127.0.0.1 --username postgres --dbname "$POSTGRES_DB" --set ON_ERROR_STOP=1 "$@"' \
    contract-psql "$@"
}

contract_dump() {
  docker exec "$database_id" sh -c \
    'PGPASSWORD="$POSTGRES_PASSWORD" exec pg_dump --host 127.0.0.1 --username postgres --dbname "$POSTGRES_DB" "$@"' \
    contract-dump "$@"
}

case "${1:-}" in
  build)
    require_env POSTGREST_IMAGE_TAG
    require_env SOURCE_REVISION
    docker build --build-arg "SOURCE_REVISION=$SOURCE_REVISION" --tag "$IMAGE_TAG" .
    docker build --build-arg "SOURCE_REVISION=$SOURCE_REVISION" \
      --file Dockerfile.postgrest --tag "$POSTGREST_IMAGE_TAG" .
    ;;
  inspect)
    docker run --rm --entrypoint python "$IMAGE_TAG" -c \
      "from pathlib import Path; required=('app','libs','utils','migrations/versions','alembic.ini','pyproject.toml','scripts/container.py','run.py','scripts/database.py','scripts/verify_postgrest_contract.py'); missing=[p for p in required if not Path(p).exists()]; assert not missing, missing; assert not Path('extensions').exists(); import os,pip,site; assert all(os.access(p,os.W_OK) for p in site.getsitepackages())"
    ;;
  initialize)
    for name in CORE_DATABASE_PASSWORD MIGRATION_DATABASE_URL POSTGREST_DATABASE_PASSWORD; do require_env "$name"; done
    for _ in 1 2; do
      docker run --rm --network host --env CORE_DATABASE_PASSWORD \
        --env MIGRATION_DATABASE_URL --env POSTGREST_DATABASE_PASSWORD "$IMAGE_TAG" \
        python scripts/container.py db init --profile development
    done
    ;;
  readiness)
    require_env MIGRATION_DATABASE_URL
    docker run --rm --network host --env MIGRATION_DATABASE_URL "$IMAGE_TAG" \
      python scripts/container.py db ready --profile development --json
    docker run --rm --network host --env MIGRATION_DATABASE_URL \
      --entrypoint alembic "$IMAGE_TAG" check
    ;;
  postgrest)
    for name in JWT_SECRET POSTGREST_DATABASE_PASSWORD POSTGREST_IMAGE_TAG; do
      require_env "$name"
    done
    postgrest_database_url="postgresql://authenticator:${POSTGREST_DATABASE_PASSWORD}@127.0.0.1:5432/inkcre"
    postgrest_id="$(docker run --detach --network host \
      --env "PGRST_DB_URI=$postgrest_database_url" --env PGRST_DB_SCHEMAS=inkcre \
      --env PGRST_DB_ANON_ROLE=anonymous \
      --env PGRST_DB_PRE_REQUEST=inkcre_internal.check_jwt \
      --env "PGRST_JWT_SECRET=$JWT_SECRET" --env PGRST_JWT_AUD=inkcre-api \
      --env PORT=13000 "$POSTGREST_IMAGE_TAG")"
    trap 'docker logs "$postgrest_id"; docker rm --force "$postgrest_id"' EXIT
    for _ in $(seq 1 30); do
      if docker run --rm --network host "$IMAGE_TAG" \
        python scripts/container.py db contract --json >/dev/null &&
        docker run --rm --network host --entrypoint python "$IMAGE_TAG" \
          scripts/verify_postgrest_contract.py --base-url http://127.0.0.1:13000 \
          --jwt-secret "$JWT_SECRET" \
          --wrong-jwt-secret ci-wrong-jwt-secret-at-least-32-bytes; then
        exit 0
      fi
      sleep 1
    done
    exit 1
    ;;
  reset)
    for name in CORE_DATABASE_PASSWORD MIGRATION_DATABASE_URL POSTGREST_DATABASE_PASSWORD; do require_env "$name"; done
    fingerprint() {
      docker run --rm --network host --env MIGRATION_DATABASE_URL --entrypoint python \
        "$IMAGE_TAG" -c "from app.database_contract.catalog import development_baseline_fingerprint as f; print(f())"
    }
    baseline="$(fingerprint)"
    # Invalid credentials must fail without clearing the current development data.
    if rejected="$(docker run --rm --network host --env CORE_DATABASE_PASSWORD=short \
      --env MIGRATION_DATABASE_URL --env POSTGREST_DATABASE_PASSWORD "$IMAGE_TAG" \
      python scripts/container.py db reset-dev --confirm reset-development-data 2>&1)"; then
      echo "Unexpected reset with invalid role credentials" >&2
      exit 1
    fi
    [[ "$rejected" == *CORE_DATABASE_PASSWORD* ]] || {
      echo "Reset failed for an unexpected reason" >&2
      exit 1
    }
    test "$(fingerprint)" = "$baseline"
    for _ in 1 2; do
      docker run --rm --network host --env CORE_DATABASE_PASSWORD \
        --env MIGRATION_DATABASE_URL --env POSTGREST_DATABASE_PASSWORD "$IMAGE_TAG" \
        python scripts/container.py db reset-dev --confirm reset-development-data
      test "$(fingerprint)" = "$baseline"
    done
    ;;
  web)
    for name in DATABASE_URL JWT_SECRET; do require_env "$name"; done
    web_url=http://127.0.0.1:18080
    start_web() {
      container_id="$(docker run --detach --network host --env "DATABASE_URL=$1" \
        --env JWT_SECRET --env INKCRE_ENV_FILE --env PORT=18080 "$IMAGE_TAG")"
      trap 'docker logs "$container_id"; docker rm --force "$container_id"' EXIT
    }
    wait_for_liveness() {
      for _ in $(seq 1 30); do
        if curl --fail --silent --max-time 2 "$web_url/livez"; then return; fi
        sleep 1
      done
      return 1
    }

    start_web postgresql://127.0.0.1:1/unavailable
    wait_for_liveness
    test "$(curl --silent --max-time 2 --output /dev/null --write-out '%{http_code}' "$web_url/readyz")" = 503
    curl --silent --show-error --max-time 2 "$web_url/readyz" |
      jq -e '.status == "not_ready" and (.runtime.phase | type == "string") and
        (.runtime.reason | type == "string") and (.database.status | type == "string")'
    test "$(curl --silent --max-time 2 --output /dev/null --write-out '%{http_code}' "$web_url/block/1")" = 503
    docker rm --force "$container_id" >/dev/null

    start_web "$DATABASE_URL"
    wait_for_liveness
    curl --fail --silent --show-error --retry 30 --retry-delay 1 \
      --retry-max-time 30 --max-time 5 "$web_url/readyz"
    ;;
  export)
    for name in CORE_DATABASE_PASSWORD POSTGREST_DATABASE_PASSWORD SOURCE_REVISION; do require_env "$name"; done
    contract_directory="${RUNNER_TEMP:-/tmp}/database-contract"
    mkdir -p "$contract_directory"
    start_contract_database inkcre_contract
    docker run --rm --network "$network_id" --env CORE_DATABASE_PASSWORD \
      --env "MIGRATION_DATABASE_URL=$contract_database_url" \
      --env POSTGREST_DATABASE_PASSWORD "$IMAGE_TAG" \
      python scripts/container.py db init --profile runtime
    docker run --rm "$IMAGE_TAG" python scripts/container.py db contract --json \
      > "$contract_directory/runtime-contract.json"
    docker run --rm --network "$network_id" --env "MIGRATION_DATABASE_URL=$contract_database_url" \
      --entrypoint python "$IMAGE_TAG" scripts/export_database_roles.py \
      > "$contract_directory/database-roles.sql"
    contract_dump --schema-only \
      --no-owner --no-privileges --restrict-key "$SOURCE_REVISION" \
      > "$contract_directory/database-schema.sql"
    contract_dump --data-only \
      --table public.alembic_version --table inkcre_internal.contract_state \
      --inserts --no-owner --no-privileges --restrict-key "$SOURCE_REVISION" \
      >> "$contract_directory/database-schema.sql"
    python3 scripts/package_database_schema.py \
      --schema "$contract_directory/database-schema.sql" \
      --roles "$contract_directory/database-roles.sql" \
      --runtime-contract "$contract_directory/runtime-contract.json" \
      --output "$contract_directory/manifest.json" --source-revision "$SOURCE_REVISION"
    ;;
  restore)
    for name in CORE_DATABASE_PASSWORD POSTGREST_DATABASE_PASSWORD; do require_env "$name"; done
    contract_directory="${RUNNER_TEMP:-/tmp}/database-contract"
    start_contract_database inkcre
    contract_psql < "$contract_directory/database-roles.sql"
    contract_psql < "$contract_directory/database-schema.sql"
    docker run --rm --network "$network_id" --env CORE_DATABASE_PASSWORD \
      --env "MIGRATION_DATABASE_URL=$contract_database_url" \
      --env POSTGREST_DATABASE_PASSWORD "$IMAGE_TAG" \
      python scripts/container.py db init --profile runtime
    docker run --rm --network "$network_id" --env "MIGRATION_DATABASE_URL=$contract_database_url" \
      "$IMAGE_TAG" python scripts/container.py db ready --profile runtime --json
    ;;
  *) echo "unknown runtime contract command: ${1:-}" >&2; exit 2 ;;
esac
