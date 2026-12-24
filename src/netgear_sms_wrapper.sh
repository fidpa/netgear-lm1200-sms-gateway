#!/bin/bash
# Copyright (c) 2025 Marc Allgeier (fidpa)
# SPDX-License-Identifier: MIT
# https://github.com/fidpa/netgear-lm1200-sms-gateway
#
# Netgear LM1200 SMS Poller - Telegram Forwarding Wrapper
# Delegates SMS polling to Python, handles Telegram alerts
#
# Version: see the VERSION file in the repository root (resolved at runtime).
# Change history: see CHANGELOG.md - this header deliberately keeps no second
# copy, because the one it used to keep drifted a full minor release behind.
#
# Exit-code-based communication with the Python poller:
#   0 = no new SMS, 1 = error, 2 = new SMS
#
# Repository: https://github.com/fidpa/netgear-lm1200-sms-gateway
# Created: 2025-12-30

set -uo pipefail  # No -e: Use explicit error handling instead

# Symlink-robust path resolution
SCRIPT_DIR=""
if ! SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")" && pwd)"; then
    echo "FATAL: Failed to determine script directory" >&2
    exit 1
fi
readonly SCRIPT_DIR

SCRIPT_NAME=""
if ! SCRIPT_NAME="$(basename "$0" .sh)"; then
    echo "FATAL: Failed to determine script name" >&2
    exit 1
fi
readonly SCRIPT_NAME

# Version: single source of truth is the VERSION file in the repository root.
# Two candidate paths: repo layout (src/../VERSION) and a flattened install.
# A missing or empty file yields "unknown" - a broken version file must never
# stop the service from starting.
_version_file=""
for _c in "${SCRIPT_DIR}/../VERSION" "${SCRIPT_DIR}/VERSION"; do
    [[ -r "$_c" ]] && { _version_file="$_c"; break; }
done
if [[ -n "$_version_file" ]]; then
    SCRIPT_VERSION="$(tr -d '[:space:]' < "$_version_file")"
else
    SCRIPT_VERSION="unknown"
fi
[[ -n "$SCRIPT_VERSION" ]] || SCRIPT_VERSION="unknown"
readonly SCRIPT_VERSION
unset _version_file _c

# Python script in same directory (uses venv in repo root)
readonly PYTHON_SCRIPT="${SCRIPT_DIR}/netgear_sms_poller.py"
readonly PYTHON_VENV="${SCRIPT_DIR}/../venv/bin/python"

# "check" (default) polls and forwards. Any other action goes to the Python script.
readonly ACTION="${1:-check}"

# ============================================================================
# Inline Logging Functions (replaces logging.sh dependency)
# ============================================================================

log_info() { echo "[INFO] $*"; }
log_error() { echo "[ERROR] $*" >&2; }
log_warning() { echo "[WARN] $*" >&2; }
log_success() { echo "[OK] $*"; }

# ============================================================================
# Inline Telegram Alert Function (replaces alerts.sh dependency)
# ============================================================================

telegram_configured() {
    [[ -n "${TELEGRAM_BOT_TOKEN:-}" && -n "${TELEGRAM_CHAT_ID:-}" ]]
}

# Returns 0 if Telegram accepted the message, 2 if it refused this message
# (HTTP 400) and 1 for everything else (no connection, wrong token, rate limit).
telegram_send() {
    local text="${TELEGRAM_PREFIX:-[SMS Gateway]} $1"
    local http_code

    # The SMS sender controls this text. --data-urlencode keeps it a single form
    # field; sent raw, "&chat_id=..." would add a field of the sender's choice.
    # Text and token go through stdin and --config, because every local user can
    # read process arguments.
    # No parse_mode: Telegram would treat the text as markup and refuse a stray "<".
    http_code=$(printf '%s' "$text" | curl --silent --show-error \
        --connect-timeout 10 --max-time 20 \
        --output /dev/null --write-out '%{http_code}' \
        --config <(printf 'url = "https://api.telegram.org/bot%s/sendMessage"\n' "$TELEGRAM_BOT_TOKEN") \
        --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
        --data-urlencode "text@-") || http_code="000"

    case $http_code in
        2??) return 0 ;;
        000) log_warning "Telegram not reachable" ;;
        *) log_warning "Telegram refused the message (HTTP ${http_code})" ;;
    esac
    [[ "$http_code" == "400" ]] && return 2
    return 1
}

send_telegram_alert() {
    local alert_type="$1"
    local message="$2"

    # Skip if Telegram not configured
    if ! telegram_configured; then
        log_info "Telegram not configured (skipping alert)"
        return 0
    fi

    # Simple rate limiting (default: 5 minutes)
    local rate_limit_seconds="${RATE_LIMIT_SECONDS:-300}"
    local rate_limit_file="${STATE_DIR}/.last_alert_${alert_type}"

    if [[ -f "$rate_limit_file" ]]; then
        local last_alert
        last_alert=$(cat "$rate_limit_file" 2>/dev/null || echo "0")
        local now
        now=$(date +%s)

        if (( now - last_alert < rate_limit_seconds )); then
            log_info "Telegram alert skipped (rate limit: ${rate_limit_seconds}s)"
            return 0
        fi
    fi

    if telegram_send "$message"; then
        # Update rate limit timestamp
        echo "$(date +%s)" > "$rate_limit_file"
        log_info "Telegram alert sent [TYPE=${alert_type}]"
    else
        log_warning "Failed to send Telegram alert"
    fi
}

# ============================================================================
# Configuration Loading
# ============================================================================

# Load credentials from config file (if exists and readable)
CONFIG_FILE="${CONFIG_FILE:-/etc/netgear-sms-gateway/config.env}"
if [[ -f "$CONFIG_FILE" ]]; then
    if [[ -r "$CONFIG_FILE" ]]; then
        # set -a: the Python script reads its settings from the environment. Under
        # systemd they are there already, in a shell or cron job they are not.
        set -a
        # shellcheck source=/dev/null
        if ! source "$CONFIG_FILE"; then
            log_error "Failed to parse config file: ${CONFIG_FILE}"
            exit 1
        fi
        set +a
    else
        log_error "Config file not readable: ${CONFIG_FILE} (check permissions)"
        exit 1
    fi
else
    log_warning "Config file not found: ${CONFIG_FILE}"
fi

# Settings are read only now. systemd takes a trailing comment in config.env as
# part of the value ("3  # Alert after ..."); sourcing the file above corrects that.
readonly STATE_DIR="${SMS_STATE_DIR:-/var/lib/netgear-sms-gateway}"
readonly STATE_FILE="${STATE_DIR}/sms-poller-state.json"
readonly FAILURE_COUNT_FILE="${STATE_DIR}/failure_count"

FAILURE_THRESHOLD="${SMS_FAILURE_THRESHOLD:-3}"
if [[ ! "$FAILURE_THRESHOLD" =~ ^[1-9][0-9]*$ ]]; then
    log_warning "Invalid SMS_FAILURE_THRESHOLD='${FAILURE_THRESHOLD}', using 3"
    FAILURE_THRESHOLD=3
fi
readonly FAILURE_THRESHOLD

# Export environment variables for Python
export NETGEAR_ADMIN_PASSWORD="${NETGEAR_ADMIN_PASSWORD:-}"
export NETGEAR_IP="${NETGEAR_IP:-192.168.0.201}"
export SMS_STATE_DIR="${STATE_DIR}"

# health, status, reset, list, generate-key, --help: output and exit code of the
# Python script are passed on unchanged, so monitoring can rely on them.
if [[ "$ACTION" != "check" ]]; then
    exec "$PYTHON_VENV" "$PYTHON_SCRIPT" "$@"
fi

if [[ -z "$NETGEAR_ADMIN_PASSWORD" ]]; then
    log_error "NETGEAR_ADMIN_PASSWORD not set in ${CONFIG_FILE}"
    exit 1
fi

# ============================================================================
# Signal Handlers
# ============================================================================

cleanup() {
    log_info "Shutting down"
    # NO exit here - let signal handler return
}

trap cleanup SIGTERM SIGINT

# ============================================================================
# Consecutive Failure Tracking
# ============================================================================

get_failure_count() {
    if [[ -f "$FAILURE_COUNT_FILE" ]]; then
        local count
        count=$(cat "$FAILURE_COUNT_FILE" 2>/dev/null) || count="0"
        # Validate: must be integer
        if [[ "$count" =~ ^[0-9]+$ ]]; then
            echo "$count"
        else
            echo "0"
        fi
    else
        echo "0"
    fi
}

increment_failure_count() {
    local current_count new_count
    current_count=$(get_failure_count)
    new_count=$((current_count + 1))
    echo "$new_count" > "$FAILURE_COUNT_FILE" 2>/dev/null || \
        log_warning "Failed to write failure count file"
    echo "$new_count"
}

reset_failure_count() {
    local previous_count
    previous_count=$(get_failure_count)
    rm -f "$FAILURE_COUNT_FILE"

    if [[ "$previous_count" -ge "$FAILURE_THRESHOLD" ]]; then
        log_info "SMS Poller recovered after ${previous_count} consecutive failures"
        send_telegram_alert "sms_poller_recovered" \
            "✅ SMS Poller recovered after ${previous_count} consecutive failures"
    elif [[ "$previous_count" -gt 0 ]]; then
        log_info "Recovered after ${previous_count} failure(s) (below threshold)"
    fi
}

# Count a failed run and alert once the threshold is reached
handle_failure() {
    local alert_type="$1"
    local reason="$2"
    local failure_count
    failure_count=$(increment_failure_count)
    log_error "${reason} (${failure_count}/${FAILURE_THRESHOLD})"

    if [[ "$failure_count" -ge "$FAILURE_THRESHOLD" ]]; then
        send_telegram_alert "$alert_type" \
            "❌ SMS Poller Error: ${reason}, see service log (${failure_count} consecutive failures)"
    else
        log_info "Below threshold (${failure_count}/${FAILURE_THRESHOLD}), no alert"
    fi
}

# ============================================================================
# SMS Forwarding
# ============================================================================

# Prints the plain text of a stored SMS
decrypt_sms() {
    # The SMS sender controls this text: it must never become part of the Python
    # source. It goes through stdin, not through process arguments.
    # The poller logs to stdout. Only the decrypted text may be printed there, so
    # everything else is sent to stderr.
    printf '%s' "$1" | "$PYTHON_VENV" -c '
import sys
sys.path.insert(0, sys.argv[1])
out, sys.stdout = sys.stdout, sys.stderr
from netgear_sms_poller import decrypt_sms_content, get_encryption_key
out.buffer.write(decrypt_sms_content(sys.stdin.buffer.read().decode(), get_encryption_key()).encode())
' "$SCRIPT_DIR"
}

# Apply a jq filter to the state file (atomic: temp file + rename)
update_state() {
    local temp_file="${STATE_FILE}.wrapper.tmp"
    jq --ascii-output "$@" "$STATE_FILE" > "$temp_file" && mv "$temp_file" "$STATE_FILE"
}

# Send every SMS in pending_sms, oldest first. An entry leaves the state file only
# after Telegram accepted it, so whatever fails is tried again on the next run.
# Returns 1 if an SMS is still waiting afterwards.
forward_pending_sms() {
    local pending
    if ! pending=$(jq --compact-output '(.pending_sms // [])[]' "$STATE_FILE"); then
        log_error "Failed to read waiting SMS from ${STATE_FILE}"
        return 1
    fi
    [[ -n "$pending" ]] || return 0

    if ! telegram_configured; then
        log_info "Telegram not configured (SMS are only archived)"
        update_state '.pending_sms = []'
        return
    fi

    local entry sms_hash sms_number sms_time sms_content send_result result=0
    while IFS= read -r entry; do
        sms_hash=$(jq -r '.hash' <<< "$entry")
        sms_number=$(jq -r '.number' <<< "$entry")
        sms_time=$(jq -r '.time' <<< "$entry")
        sms_content=$(jq -r '.content' <<< "$entry")

        # Decrypt if encrypted (detected by ENC: prefix)
        if [[ "$sms_content" == ENC:* ]] && ! sms_content=$(decrypt_sms "$sms_content"); then
            log_error "Failed to decrypt SMS content"
            result=1
            continue
        fi

        telegram_send "📱 New SMS

From: ${sms_number}
Time: ${sms_time}

${sms_content}"
        send_result=$?

        if [[ $send_result -eq 0 ]]; then
            log_success "SMS forwarded via Telegram: From ${sms_number}"
            if ! update_state --arg hash "$sms_hash" '.pending_sms |= map(select(.hash != $hash))'; then
                log_error "Failed to update ${STATE_FILE}, this SMS will be sent again"
                return 1
            fi
        else
            result=1
            # Refused: only this SMS is affected, go on. Otherwise the next would fail too.
            [[ $send_result -eq 2 ]] || break
        fi
    done <<< "$pending"

    return "$result"
}

# The poller decides what a damaged state file is: "status" fails on one.
# The output holds the latest SMS, which must print under any locale.
state_is_usable() {
    PYTHONIOENCODING=utf-8 "$PYTHON_VENV" "$PYTHON_SCRIPT" status >/dev/null 2>&1
}

# ============================================================================
# Prerequisite Checks
# ============================================================================

check_prerequisites() {
    local missing_tools=()

    # Check for jq (required for SMS JSON parsing)
    if ! command -v jq >/dev/null 2>&1; then
        missing_tools+=("jq")
    fi

    # The package that provides flock
    if ! command -v flock >/dev/null 2>&1; then
        missing_tools+=("util-linux")
    fi

    # curl is only needed for Telegram
    if telegram_configured && ! command -v curl >/dev/null 2>&1; then
        missing_tools+=("curl")
    fi

    if [[ ${#missing_tools[@]} -gt 0 ]]; then
        log_error "Missing required tools: ${missing_tools[*]}"
        log_error ""
        log_error "Install with:"
        log_error "  Debian/Ubuntu: sudo apt install ${missing_tools[*]}"
        log_error "  RHEL/Fedora:   sudo dnf install ${missing_tools[*]}"
        log_error "  Arch Linux:    sudo pacman -S ${missing_tools[*]}"
        return 1
    fi

    return 0
}

# ============================================================================
# Main SMS Poller Logic
# ============================================================================

main() {
    # Validate prerequisites before processing
    if ! check_prerequisites; then
        log_error "Prerequisite check failed, cannot continue"
        return 1
    fi

    log_info "=== Netgear LM1200 SMS Poller Check (v${SCRIPT_VERSION}) ==="

    # One run at a time: a manual run next to the timer would send SMS twice and
    # overwrite the state of the other. The lock ends with the process.
    if ! mkdir -p "$STATE_DIR" || ! exec 9> "${STATE_DIR}/.lock"; then
        log_error "Cannot write to state directory: ${STATE_DIR}"
        return 1
    fi
    if ! flock --nonblock 9; then
        log_warning "Another run is still active, nothing to do"
        return 0
    fi

    # Run Python SMS poller
    # Python returns: 0=no_new_sms, 1=error, 2=new_sms_forwarded
    local sms_output
    sms_output=$("$PYTHON_VENV" "$PYTHON_SCRIPT" check 2>&1)
    local sms_exit=$?

    # Log Python script output
    echo "$sms_output" | while IFS= read -r line; do
        log_info "Python: $line"
    done

    # Before the exit code is judged: an SMS of an earlier run must not wait for the
    # modem. A damaged state file may be why the check failed, it stays untouched.
    # Without a state file nothing can be waiting.
    local forward_ok=true
    if [[ $sms_exit -ne 130 && -f "$STATE_FILE" ]]; then
        if [[ $sms_exit -eq 0 || $sms_exit -eq 2 ]] || state_is_usable; then
            forward_pending_sms || forward_ok=false
        fi
    fi

    # Handle exit codes from Python
    case $sms_exit in
        0 | 2)
            # 0 = no new SMS, 2 = new SMS
            if [[ $sms_exit -eq 2 ]]; then
                log_success "New SMS received"
            else
                log_info "No new SMS received"
            fi

            if [[ "$forward_ok" != "true" ]]; then
                handle_failure "sms_forward_error" "SMS not forwarded, will be tried again"
                return 1
            fi
            reset_failure_count
            return 0
            ;;

        1)
            # Error (authentication failed, API error, corrupt state file, etc.)
            handle_failure "sms_poller_error" "check failed"
            return 1
            ;;

        130)
            # SIGINT (Ctrl+C)
            log_warning "SMS poller interrupted by user"
            return 130
            ;;

        *)
            # Unexpected exit code
            handle_failure "sms_unexpected_error" "unexpected exit code ${sms_exit}"
            return 1
            ;;
    esac
}

# Run main function if script is executed directly
[[ "${BASH_SOURCE[0]}" == "${0}" ]] && main "$@"
