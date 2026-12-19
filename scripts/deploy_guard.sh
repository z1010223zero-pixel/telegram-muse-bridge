#!/usr/bin/env bash
# shellcheck shell=bash
# Sourced only for a real sync. The target contains code, never mutable state.
: "${TARGET_REAL:?TARGET_REAL must be set before sourcing deploy_guard.sh}"
ROLLBACK_KEEP_COUNT="${ROLLBACK_KEEP_COUNT:-3}"

begin_snapshot() {
  mkdir -p "$TARGET_REAL"
  exec {guard_fd}<"$TARGET_REAL"
  flock -n "$guard_fd" || { echo "Another deployment owns the target" >&2; exit 2; }
  snapshot=$(mktemp -d "$TARGET_REAL/.rollback.XXXXXXXX")
  mkdir -m 700 "$snapshot/before" "$snapshot/failed"
  entries=("${SYNC_SUBDIRS[@]}" VERSION DEPLOYMENT.json)
  local entry
  for entry in "${entries[@]}"; do
    if [[ -L "$TARGET_REAL/$entry" ]]; then
      echo "Refusing symlink: $entry" >&2
      exit 2
    fi
    if [[ -e "$TARGET_REAL/$entry" ]]; then
      cp -a --reflink=auto -- "$TARGET_REAL/$entry" "$snapshot/before/"
    fi
  done
  echo "[deploy] Rollback snapshot: $snapshot"
  restarted=()
  previously_active=()
  trap 'rollback_on_exit "$?"' EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
}

restart_checked() {
  local unit=$1
  if systemctl is-active --quiet "$unit"; then
    previously_active+=("$unit")
  fi
  restarted+=("$unit")
  systemctl restart "$unit"
  systemctl is-active --quiet "$unit"
}

rotate_snapshots() {
  local keep="${ROLLBACK_KEEP_COUNT}"
  local -a existing=()
  local line old_path
  if [[ ! "$keep" =~ ^[0-9]+$ ]] || (( keep < 1 )); then
    keep=3
  fi
  while IFS= read -r -d '' line; do
    old_path="${line#* }"
    if [[ -z "$old_path" || "$old_path" == "$snapshot" ]]; then
      continue
    fi
    if [[ "$old_path" == "$TARGET_REAL/.rollback."* && -d "$old_path" && ! -L "$old_path" ]]; then
      existing+=("$old_path")
    fi
  done < <(find "$TARGET_REAL" -maxdepth 1 -mindepth 1 -type d -name '.rollback.*' -printf '%T@ %p\0' | sort -zrn)
  local max_others=$((keep - 1))
  local idx
  for (( idx = max_others; idx < ${#existing[@]}; idx++ )); do
    old_path="${existing[$idx]}"
    if [[ -n "$old_path" && "$old_path" == "$TARGET_REAL/.rollback."* && -d "$old_path" && ! -L "$old_path" ]]; then
      rm -rf -- "$old_path"
    fi
  done
}

rollback_on_exit() {
  local rc=$1 unit entry
  trap - EXIT INT TERM
  if (( rc == 0 )); then
    rotate_snapshots || true
    return 0
  fi
  echo "[deploy] Failure, restoring from $snapshot" >&2
  local failed=0
  for unit in "${restarted[@]}"; do
    systemctl stop "$unit" || failed=1
  done
  for entry in "${entries[@]}"; do
    if [[ -e "$TARGET_REAL/$entry" || -L "$TARGET_REAL/$entry" ]]; then
      mv -T -- "$TARGET_REAL/$entry" "$snapshot/failed/$entry" || { failed=1; continue; }
    fi
    if [[ -e "$snapshot/before/$entry" ]]; then
      mv -T -- "$snapshot/before/$entry" "$TARGET_REAL/$entry" || failed=1
    fi
  done
  if (( failed == 0 )); then
    for unit in "${previously_active[@]}"; do
      systemctl start "$unit" && systemctl is-active --quiet "$unit" || failed=1
    done
  fi
  if (( failed )); then
    echo "[deploy] INCOMPLETE rollback: inspect $snapshot and service state" >&2
    exit 3
  fi
  echo "[deploy] Restored previous files and service activity." >&2
  exit "$rc"
}
