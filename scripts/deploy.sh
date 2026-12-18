#!/usr/bin/env bash
# Idempotent safe production deployment script for telegram-muse-bridge (v3.6+).
#
# Guardrails:
#   - Never removes host-local files in target directories (preserves host-only
#     voice_entry.py and voice_live_worker.py).
#   - Enforces world-readable script permissions (--chmod=D755,F644) and
#     root:root ownership so unprivileged muse-wake-* workers can import
#     muse_web_control.py.
#   - Verifies 0600 non-symlink config files, runs --check and
#     muse_doctor.py preflight before restarting services, and checks health
#     afterwards. Never prints config contents or secrets.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_REPO="$(cd "$SCRIPT_DIR/.." && pwd)"

REPO="$DEFAULT_REPO"
TARGET="/opt/telegram-muse-bridge"
TG_CONFIG="/etc/tg-muse-gateway/config.json"
WECHAT_CONFIG="/etc/wechat-muse-bridge/config.json"
TG_PYTHON="/usr/bin/python3"
WECHAT_PYTHON="/opt/wechat-muse-bridge/venv/bin/python"
TG_UNIT="tg-muse-gateway.service"
WECHAT_UNIT="wechat-muse-bridge.service"

DRY_RUN=0
NO_RESTART=0
NO_CHOWN=0
SKIP_WECHAT=0
SKIP_HEALTH=0
STRICT=0

usage() {
  cat <<'EOF'
Usage: deploy.sh [OPTIONS]

Idempotent safe production deploy script for telegram-muse-bridge.

Options:
  --repo <dir>            Source repository directory (default: parent of scripts/)
  --target <dir>          Deployment target directory (default: /opt/telegram-muse-bridge)
  --tg-config <path>      Telegram gateway config path (default: /etc/tg-muse-gateway/config.json)
  --wechat-config <path>  WeChat bridge config path (default: /etc/wechat-muse-bridge/config.json)
  --tg-python <path>      Python interpreter for Telegram gateway/doctor (default: /usr/bin/python3)
  --wechat-python <path>  Python interpreter for WeChat bridge (default: /opt/wechat-muse-bridge/venv/bin/python)
  --tg-unit <name>        Telegram systemd unit (default: tg-muse-gateway.service)
  --wechat-unit <name>    WeChat systemd unit (default: wechat-muse-bridge.service)
  --dry-run               Preview rsync changes and run read-only checks against --repo without mutating --target
  --no-restart            Sync files and run checks without restarting systemd units
  --no-chown              Skip chown root:root (for non-root staging/test directories)
  --skip-wechat           Telegram-only deployment (skip WeChat checks and restart)
  --skip-health           Skip post-restart muse_doctor.py health check
  --strict                Treat muse_doctor.py WARN (exit 1) as fatal in addition to CRIT (exit 2)
  -h, --help              Show this help message and exit
EOF
}

require_value() {
  if [[ $# -lt 2 || -z "$2" ]]; then
    echo "ERROR: option $1 requires a non-empty value" >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo)
      require_value "$1" "${2-}"
      REPO="$2"
      shift 2
      ;;
    --target)
      require_value "$1" "${2-}"
      TARGET="$2"
      shift 2
      ;;
    --tg-config)
      require_value "$1" "${2-}"
      TG_CONFIG="$2"
      shift 2
      ;;
    --wechat-config)
      require_value "$1" "${2-}"
      WECHAT_CONFIG="$2"
      shift 2
      ;;
    --tg-python)
      require_value "$1" "${2-}"
      TG_PYTHON="$2"
      shift 2
      ;;
    --wechat-python)
      require_value "$1" "${2-}"
      WECHAT_PYTHON="$2"
      shift 2
      ;;
    --tg-unit)
      require_value "$1" "${2-}"
      TG_UNIT="$2"
      shift 2
      ;;
    --wechat-unit)
      require_value "$1" "${2-}"
      WECHAT_UNIT="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --no-restart)
      NO_RESTART=1
      shift
      ;;
    --no-chown)
      NO_CHOWN=1
      shift
      ;;
    --skip-wechat)
      SKIP_WECHAT=1
      shift
      ;;
    --skip-health)
      SKIP_HEALTH=1
      shift
      ;;
    --strict)
      STRICT=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

for cmd in rsync realpath stat; do
  if ! command -v "$cmd" >/dev/null 2>&1; then
    echo "ERROR: required command not found: $cmd" >&2
    exit 2
  fi
done

if [[ ! -d "$REPO" ]]; then
  echo "ERROR: source repository directory does not exist: $REPO" >&2
  exit 2
fi

REPO_REAL="$(realpath "$REPO")"
TARGET_REAL="$(realpath -m "$TARGET")"

if [[ "$REPO_REAL" == "$TARGET_REAL" ]]; then
  echo "ERROR: refusing self-sync: --repo and --target resolve to the same path ($REPO_REAL)" >&2
  exit 2
fi

if [[ ! -d "$REPO_REAL/gadget-gateway" ]]; then
  echo "ERROR: source repository missing gadget-gateway/: $REPO_REAL" >&2
  exit 2
fi

if [[ "$SKIP_WECHAT" -eq 0 && ! -d "$REPO_REAL/wechat-bridge" ]]; then
  echo "ERROR: source repository missing wechat-bridge/: $REPO_REAL" >&2
  exit 2
fi

if [[ "$DRY_RUN" -eq 0 && "$NO_CHOWN" -eq 0 && "$(id -u)" -ne 0 ]]; then
  echo "ERROR: must run as root to apply chown root:root (or pass --no-chown / --dry-run)" >&2
  exit 2
fi

check_private_config() {
  local label="$1"
  local cfg_path="$2"
  if [[ -L "$cfg_path" ]]; then
    echo "ERROR: refusing symlink for $label: $cfg_path" >&2
    exit 2
  fi
  if [[ ! -f "$cfg_path" ]]; then
    echo "ERROR: $label not found: $cfg_path" >&2
    exit 2
  fi
  local mode
  mode="$(stat -c '%a' "$cfg_path")"
  if [[ "$mode" != "600" ]]; then
    echo "ERROR: insecure permissions $mode on $label ($cfg_path); expected 600" >&2
    exit 2
  fi
}

check_private_config "Telegram config" "$TG_CONFIG"
if [[ "$SKIP_WECHAT" -eq 0 ]]; then
  check_private_config "WeChat config" "$WECHAT_CONFIG"
fi

if [[ ! -x "$TG_PYTHON" ]]; then
  echo "ERROR: Telegram Python interpreter is not executable: $TG_PYTHON" >&2
  exit 2
fi
if [[ "$SKIP_WECHAT" -eq 0 && ! -x "$WECHAT_PYTHON" ]]; then
  echo "ERROR: WeChat Python interpreter is not executable: $WECHAT_PYTHON" >&2
  exit 2
fi

SYNC_SUBDIRS=("gadget-gateway")
if [[ -d "$REPO_REAL/wechat-bridge" ]]; then
  SYNC_SUBDIRS+=("wechat-bridge")
fi
if [[ -d "$REPO_REAL/custom-connectors" ]]; then
  SYNC_SUBDIRS+=("custom-connectors")
fi
if [[ -d "$REPO_REAL/scripts" ]]; then
  SYNC_SUBDIRS+=("scripts")
fi

RSYNC_BASE_ARGS=(
  -r
  --perms
  --no-owner
  --no-group
  "--chmod=D755,F644"
  --exclude '__pycache__'
  --exclude '*.pyc'
  --exclude 'tests'
)

run_doctor() {
  local doctor_root="$1"
  local subcmd="$2"
  shift 2
  local doctor_args=("$subcmd" --tg-config "$TG_CONFIG")
  if [[ "$SKIP_WECHAT" -eq 0 ]]; then
    doctor_args+=(--wechat-config "$WECHAT_CONFIG")
    if [[ "$subcmd" == "preflight" ]]; then
      doctor_args+=(--wechat-python "$WECHAT_PYTHON")
    fi
  fi
  if [[ "$#" -gt 0 ]]; then
    doctor_args+=("$@")
  fi
  local rc=0
  "$TG_PYTHON" "$doctor_root/gadget-gateway/muse_doctor.py" "${doctor_args[@]}" || rc=$?
  if [[ "$rc" -eq 2 ]]; then
    echo "ERROR: muse_doctor.py $subcmd reported CRIT (exit=2)" >&2
    return 2
  elif [[ "$rc" -eq 1 ]]; then
    if [[ "$STRICT" -eq 1 ]]; then
      echo "ERROR: muse_doctor.py $subcmd reported WARN (exit=1) under --strict" >&2
      return 1
    fi
    echo "WARN: muse_doctor.py $subcmd reported WARN (exit=1); continuing (pass --strict to treat WARN as fatal)" >&2
    return 0
  elif [[ "$rc" -ne 0 ]]; then
    echo "ERROR: muse_doctor.py $subcmd failed unexpectedly (exit=$rc)" >&2
    return "$rc"
  fi
  return 0
}

# Always validate configs and code strictly read-only against $REPO_REAL BEFORE
# touching $TARGET_REAL so a broken commit or bad config never overwrites live files.
echo "[deploy] Pre-sync validating Telegram gateway config (--check)..."
"$TG_PYTHON" "$REPO_REAL/gadget-gateway/tg_muse_ondemand_gateway.py" \
  --config "$TG_CONFIG" --check

if [[ "$SKIP_WECHAT" -eq 0 ]]; then
  echo "[deploy] Pre-sync validating WeChat bridge config (--check)..."
  "$WECHAT_PYTHON" "$REPO_REAL/wechat-bridge/service.py" \
    --config "$WECHAT_CONFIG" --check
fi

if [[ "$DRY_RUN" -eq 1 ]]; then
  echo "[deploy] DRY-RUN: previewing rsync from $REPO_REAL to $TARGET_REAL (target will not be modified)"
  for subdir in "${SYNC_SUBDIRS[@]}"; do
    echo "[deploy] DRY-RUN rsync $subdir/"
    rsync --dry-run -i "${RSYNC_BASE_ARGS[@]}" \
      "$REPO_REAL/$subdir/" "$TARGET_REAL/$subdir/"
  done
  echo "[deploy] Running muse_doctor.py preflight (dry-run)..."
  if [[ -f "$TARGET_REAL/gadget-gateway/muse_web_control.py" ]]; then
    run_doctor "$REPO_REAL" preflight \
      --web-control-script "$TARGET_REAL/gadget-gateway/muse_web_control.py"
  else
    run_doctor "$REPO_REAL" preflight
  fi
  echo "[deploy] DRY-RUN complete (no files modified, no services restarted)."
  exit 0
fi

echo "[deploy] Syncing from $REPO_REAL to $TARGET_REAL"
for subdir in "${SYNC_SUBDIRS[@]}"; do
  mkdir -p "$TARGET_REAL/$subdir"
  rsync "${RSYNC_BASE_ARGS[@]}" \
    "$REPO_REAL/$subdir/" "$TARGET_REAL/$subdir/"
  chmod 0755 "$TARGET_REAL/$subdir"
done

if [[ -f "$TARGET_REAL/gadget-gateway/muse_web_control.py" ]]; then
  chmod 0644 "$TARGET_REAL/gadget-gateway/muse_web_control.py"
fi
if [[ -f "$TARGET_REAL/scripts/deploy.sh" ]]; then
  chmod 0755 "$TARGET_REAL/scripts/deploy.sh"
fi
if [[ -f "$TARGET_REAL/scripts/setup.py" ]]; then
  chmod 0755 "$TARGET_REAL/scripts/setup.py"
fi

if [[ "$NO_CHOWN" -eq 0 ]]; then
  for subdir in "${SYNC_SUBDIRS[@]}"; do
    chown -R root:root "$TARGET_REAL/$subdir"
  done
fi

CHECK_ROOT="$TARGET_REAL"

echo "[deploy] Running muse_doctor.py preflight..."
run_doctor "$CHECK_ROOT" preflight

if [[ "$NO_RESTART" -eq 1 ]]; then
  echo "[deploy] Sync and preflight complete (--no-restart set)."
  exit 0
fi

if ! command -v systemctl >/dev/null 2>&1; then
  echo "ERROR: systemctl not found; pass --no-restart if running without systemd" >&2
  exit 2
fi

echo "[deploy] Restarting $TG_UNIT..."
systemctl restart "$TG_UNIT"
if ! systemctl is-active --quiet "$TG_UNIT"; then
  echo "ERROR: $TG_UNIT is not active after restart" >&2
  exit 2
fi

if [[ "$SKIP_WECHAT" -eq 0 ]]; then
  echo "[deploy] Restarting $WECHAT_UNIT..."
  systemctl restart "$WECHAT_UNIT"
  if ! systemctl is-active --quiet "$WECHAT_UNIT"; then
    echo "ERROR: $WECHAT_UNIT is not active after restart" >&2
    exit 2
  fi
fi

if [[ "$SKIP_HEALTH" -eq 0 ]]; then
  echo "[deploy] Running post-restart muse_doctor.py health..."
  run_doctor "$CHECK_ROOT" health
fi

echo "[deploy] Deployment succeeded."
