# The maintenance backup and a separate restore must fit at the same time.
readonly NEON_RECOVERY_SLOTS=2

neon_get() {
  if ! curl --fail --silent --show-error --max-time 30 \
    --header "Authorization: Bearer $NEON_API_KEY" \
    --header 'Accept: application/json' "$1"; then
    printf 'Could not read Neon state at %s; check the HTTP error and project access.\n' "$1" >&2
    return 1
  fi
}

list_neon_branches() {
  local url="$1/branches?limit=100" page cursor="" next
  while :; do
    page="$(neon_get "$url")"
    jq -ce '.branches | arrays' <<<"$page"
    next="$(jq -er '(.pagination.next // "") | strings | @uri' <<<"$page")"
    [ -n "$next" ] || break
    if [ "$next" = "$cursor" ]; then
      echo 'Neon repeated its branch pagination cursor; the inventory is incomplete.' >&2
      return 1
    fi
    cursor="$next"
    url="$1/branches?limit=100&cursor=$cursor"
  done
}

load_neon_inventory() {
  local api="$1" project branch_pages
  project="$(neon_get "$api")"
  branch_pages="$(list_neon_branches "$api")"
  branches="$(jq -cs 'add' <<<"$branch_pages")"
  branch_count="$(jq -er 'length' <<<"$branches")"
  branch_limit="$(jq -er '.project.owner.branches_limit | numbers' <<<"$project")"
}
