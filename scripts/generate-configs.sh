#!/bin/bash
# Brain Gateway - Config Generator
# ==================================
# Generates configuration files from templates using envsubst
#
# Templates:
#   - monitoring/prometheus/prometheus.yml.template -> prometheus.yml
#   - monitoring/alertmanager/alertmanager.yml.template -> alertmanager.yml
#     (injects PUSHOVER_USER_KEY/PUSHOVER_APP_TOKEN from .env — rendered
#      file is gitignored; never commit it)
#
# The rendered files are bind-mounted into the running containers, so this
# script must truncate them IN PLACE (envsubst > output). Never rm/mv the
# outputs — replacing the inode silently detaches the container's mount.
#
# Usage: ./scripts/generate-configs.sh

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

# Colors
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m'

echo -e "${BLUE}"
echo "╔═══════════════════════════════════════════════════════════════╗"
echo "║           Brain Gateway - Config Generator                    ║"
echo "╚═══════════════════════════════════════════════════════════════╝"
echo -e "${NC}"

# Check for envsubst
if ! command -v envsubst &>/dev/null; then
    echo -e "${RED}Error: envsubst not found. Install gettext package.${NC}"
    echo "  Ubuntu/Debian: sudo apt install gettext-base"
    echo "  macOS: brew install gettext && brew link --force gettext"
    exit 1
fi

# Load environment variables
ENV_FILE="${PROJECT_DIR}/.env"
if [[ -f "$ENV_FILE" ]]; then
    echo -e "${GREEN}Loading environment from ${ENV_FILE}${NC}"
    # .env holds every secret on the box, and this script runs inside the
    # CI deploy job whose logs are public — make sure xtrace can never echo
    # the sourced lines (e.g. someone debugging with `bash -x`).
    XTRACE_WAS_ON=0
    case $- in *x*) XTRACE_WAS_ON=1; set +x;; esac
    # shellcheck source=/dev/null
    set -a
    source "$ENV_FILE"
    set +a
    if [[ "$XTRACE_WAS_ON" == 1 ]]; then set -x; fi
else
    echo -e "${YELLOW}Warning: .env not found, using defaults${NC}"
fi

# Set defaults for any unset variables
export NODE_JUPITER_IP="${NODE_JUPITER_IP:-10.0.0.248}"
export NODE_HELIOS_IP="${NODE_HELIOS_IP:-10.0.0.195}"
export NODE_SATURN_IP="${NODE_SATURN_IP:-10.0.0.58}"
export NODE_HA_IP="${NODE_HA_IP:-10.0.0.106}"
export SERVICE_ORCHESTRATOR_PORT="${SERVICE_ORCHESTRATOR_PORT:-8888}"
export SERVICE_TTS_PORT="${SERVICE_TTS_PORT:-8002}"
export SERVICE_STT_PORT="${SERVICE_STT_PORT:-8003}"
export MONITORING_GPU_EXPORTER_PORT="${MONITORING_GPU_EXPORTER_PORT:-9400}"
# Off-box dead-man's switch (monitoring/deadman/, runs on Saturn).
export DEADMAN_HOST="${DEADMAN_HOST:-${NODE_SATURN_IP}}"
export DEADMAN_PORT="${DEADMAN_PORT:-9466}"
# Jess's voice card on Jupiter (one of two identical RTX 5080s), the same GPU-<uuid> as
# /etc/voxcpm-tts.env. Prometheus labels that card gpu_role="tts" for TTSGPUMemoryLow. The exporter's
# uuid label has no "GPU-" prefix. Unset → a value no card has, so nothing gets the label and
# TTSGPUUnmonitored says so. A malformed value fails the render: it would go into a relabel regex.
if [[ -n "${JUPITER_TTS_GPU_UUID:-}" ]]; then
    if [[ ! "$JUPITER_TTS_GPU_UUID" =~ ^GPU-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$ ]]; then
        echo -e "  ${RED}FAIL${NC}: JUPITER_TTS_GPU_UUID must look like GPU-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx (nvidia-smi -L)"
        exit 1
    fi
    export JUPITER_TTS_GPU_UUID_BARE="${JUPITER_TTS_GPU_UUID#GPU-}"
else
    echo -e "  ${YELLOW}WARN${NC}: JUPITER_TTS_GPU_UUID is not set — TTSGPUMemoryLow can't find the voice card (TTSGPUUnmonitored fires)"
    export JUPITER_TTS_GPU_UUID_BARE="unset"
fi

# Temp templates (BEGIN/END blocks stripped) — removed on any exit.
TMP_TEMPLATES=()
trap 'rm -f "${TMP_TEMPLATES[@]}"' EXIT

# Copy a template minus its "# BEGIN <name>" .. "# END <name>" lines into a
# new temp file; sets STRIPPED to its path. Refuses unpaired markers: a lost
# "# END" would make sed delete to the end of the file, and the truncated
# render (still valid YAML) would pass validation with scrape jobs missing.
strip_block() {
    local name="$1" src="$2" begin end
    local begin_re="^[[:space:]]*# BEGIN ${name}( |$)" end_re="^[[:space:]]*# END ${name}( |$)"
    begin="$(grep -cE "$begin_re" "$src" || true)"
    end="$(grep -cE "$end_re" "$src" || true)"
    if [[ "$begin" == 0 || "$begin" != "$end" ]]; then
        echo -e "  ${RED}FAIL${NC}: $(basename "$src") has ${begin} '# BEGIN ${name}' and ${end} '# END ${name}' markers — they must pair up"
        exit 1
    fi
    STRIPPED="$(mktemp -t "$(basename "$src").XXXXXX")"
    TMP_TEMPLATES+=("$STRIPPED")
    sed -E "/${begin_re}/,/${end_re}/d" "$src" > "$STRIPPED"
}

# Dead-man's switch gate: the Watchdog route + receiver (alertmanager) and the
# jupiter-deadman scrape job (prometheus) render only with a token Saturn will
# accept. Without one, Alertmanager would post heartbeats that 401 every minute
# and Prometheus would scrape a switch that isn't installed.
DEADMAN_ON=0
# ${VAR:+set}, not "$VAR": under `bash -x` the test line itself would echo the token.
if [[ -n "${DEADMAN_WEBHOOK_TOKEN:+set}" && ${#DEADMAN_WEBHOOK_TOKEN} -lt 24 ]]; then
    echo -e "  ${YELLOW}WARN${NC}: DEADMAN_WEBHOOK_TOKEN is shorter than 24 chars — Saturn refuses it; dead-man's switch not rendered"
elif [[ -n "${DEADMAN_WEBHOOK_TOKEN:+set}" ]]; then
    DEADMAN_ON=1
fi

# UPS gate (host NUT on Jupiter, monitoring/README.md -> UPS): NUT_UPS_NAMES is
# the comma list of ups.conf section names the nut-exporter serves, e.g.
# "apc,goldenmate". Unset = no UPS: the prometheus `nut` job is stripped, so a
# box without one never fires UPSExporterDown. Each name becomes a scrape target
# and the `ups` label, so anything but [A-Za-z0-9_-] (or a repeat, compared
# case-insensitively like upsd does) fails the render.
UPS_ON=0
export NUT_UPS_TARGETS=""
_ups_list="${NUT_UPS_NAMES:-}"
_ups_list="${_ups_list// /}"
_profiles="${COMPOSE_PROFILES:-}"
_profiles="${_profiles// /}"
_ups_fail() {
    echo -e "  ${RED}FAIL${NC}: NUT_UPS_NAMES must be distinct ups.conf names ([A-Za-z0-9_-], comma-separated), got '${NUT_UPS_NAMES}'"
    exit 1
}
if [[ -n "$_ups_list" ]]; then
    # Whole string first: `read` stops at a newline, so a multi-line value would
    # otherwise drop every name after the first without a word.
    [[ "$_ups_list" =~ ^[A-Za-z0-9_,-]+$ ]] || _ups_fail
    _ups_seen=","
    # The appended comma keeps a trailing empty entry ("apc,") so it fails below.
    IFS=',' read -r -a _ups_names <<<"${_ups_list},"
    for _ups in "${_ups_names[@]}"; do
        if [[ ! "$_ups" =~ ^[A-Za-z0-9_-]{1,32}$ || "$_ups_seen" == *",${_ups,,},"* ]]; then
            _ups_fail
        fi
        _ups_seen+="${_ups,,},"
        NUT_UPS_TARGETS+="${NUT_UPS_TARGETS:+, }'${_ups}'"
    done
    NUT_UPS_TARGETS="[${NUT_UPS_TARGETS}]"
    UPS_ON=1
    case ",${_profiles}," in
        *,ups,*) ;;
        *) echo -e "  ${YELLOW}WARN${NC}: NUT_UPS_NAMES is set but COMPOSE_PROFILES has no 'ups': the nut-exporter container won't start and UPSExporterDown will fire" ;;
    esac
else
    case ",${_profiles}," in
        *,ups,*) echo -e "  ${YELLOW}WARN${NC}: COMPOSE_PROFILES has 'ups' but NUT_UPS_NAMES is empty: the nut-exporter runs, nothing scrapes it, and no UPS alert can fire" ;;
    esac
fi

echo ""
echo "Using configuration:"
echo "  NODE_JUPITER_IP: ${NODE_JUPITER_IP}  (hub, monitoring stack, TTS on an RTX 5080)"
echo "  NODE_HELIOS_IP:  ${NODE_HELIOS_IP}  (primary LLM, STT)"
echo "  NODE_SATURN_IP:  ${NODE_SATURN_IP}  (off-box backups, dead-man's switch)"
echo "  NUT_UPS_NAMES:   ${_ups_list:-(unset: no UPS scrape job)}"
echo ""

# Validate a candidate render before it touches the live bind mount — a
# bad file would otherwise sit armed until the next container restart
# (reloads reject it loudly, unattended restarts crash-loop on it).
# Uses the digest-pinned images from monitoring/docker-compose.yml so the
# validator always matches what actually runs.
validate_config() {
    local kind="$1" candidate="$2"
    local compose_file="${PROJECT_DIR}/monitoring/docker-compose.yml"
    local image

    if ! command -v docker &>/dev/null; then
        echo -e "  ${YELLOW}WARN${NC}: docker unavailable — skipping ${kind} config validation"
        return 0
    fi

    case "$kind" in
        prometheus)
            image="$(grep -oE 'prom/prometheus:[^[:space:]]+' "$compose_file" | head -1)"
            # The config references rule_files/credentials_file under
            # /etc/prometheus, so mount the real dir there. This also
            # syntax-checks alert-rules.yml on every render.
            docker run --rm \
                -v "${PROJECT_DIR}/monitoring/prometheus:/etc/prometheus:ro" \
                -v "$candidate:/tmp/candidate.yml:ro" \
                --entrypoint promtool "$image" check config /tmp/candidate.yml
            ;;
        alertmanager)
            image="$(grep -oE 'prom/alertmanager:[^[:space:]]+' "$compose_file" | head -1)"
            docker run --rm \
                -v "$candidate:/tmp/candidate.yml:ro" \
                --entrypoint amtool "$image" check-config /tmp/candidate.yml
            ;;
        *)
            return 0
            ;;
    esac
}

# Render one template -> output with an explicit envsubst variable list
# (only listed variables are substituted; everything else — e.g. Go
# template braces in the alertmanager config — passes through untouched).
render_template() {
    local template="$1" output="$2" subst_vars="$3" mode="${4:-}" validator="${5:-}"
    local label="${6:-$(basename "$template")}"

    # Every step below fails explicitly: callers use `render_template ... || rc=$?`
    # (then exit with rc), and inside a `||` list bash ignores set -e,
    # so an unchecked failing envsubst/cat would empty the live mount and still
    # print OK.

    # These renders are load-bearing (compose bind-mounts them) — a missing
    # template means a broken checkout or a rename that skipped this script.
    if [[ ! -f "$template" ]]; then
        echo -e "  ${RED}FAIL${NC}: $(basename "$template") not found at ${template}"
        return 1
    fi

    # If compose ever came up before the first render, docker auto-created
    # a root-owned DIRECTORY at the bind-mount source.
    if [[ -d "$output" ]]; then
        echo -e "  ${RED}FAIL${NC}: ${output} is a directory (docker auto-created it before the first render)"
        echo "        Fix: stop the container mounting it, sudo rmdir the directory, re-run this script, restart the container."
        return 1
    fi

    # The outputs are live bind mounts — refuse to render if we can't
    # truncate in place. (A root-owned leftover from a sudo render is the
    # usual cause: fix with `sudo chown $(id -un) <file>`.)
    if [[ -e "$output" && ! -w "$output" ]]; then
        echo -e "  ${RED}FAIL${NC}: $(basename "$output") exists but is not writable by $(id -un)"
        echo "        Fix ownership, then re-run: sudo chown $(id -un): $output"
        return 1
    fi

    mkdir -p "$(dirname "$output")" || return 1

    # Render to a temp file and validate BEFORE overwriting the live mount,
    # then `cat` (not mv) so the mounted inode is preserved.
    local tmp
    tmp="$(mktemp)" || return 1
    if ! envsubst "$subst_vars" < "$template" > "$tmp"; then
        rm -f "$tmp"
        echo -e "  ${RED}FAIL${NC}: envsubst failed for ${label} — live config left untouched"
        return 1
    fi
    chmod 644 "$tmp" || { rm -f "$tmp"; return 1; }  # validator containers run as nobody and must read it

    if [[ -n "$validator" ]] && ! validate_config "$validator" "$tmp"; then
        rm -f "$tmp"
        echo -e "  ${RED}FAIL${NC}: rendered $(basename "$output") failed ${validator} validation — live config left untouched"
        return 1
    fi

    if ! cat "$tmp" > "$output"; then
        rm -f "$tmp"
        echo -e "  ${RED}FAIL${NC}: could not write $(basename "$output") (disk full?) — check it before the next container restart"
        return 1
    fi
    rm -f "$tmp"

    if [[ -n "$mode" ]]; then
        chmod "$mode" "$output" || return 1
    fi

    echo -e "  ${GREEN}OK${NC}: ${label} -> $(basename "$output")"
}

GENERATED_FILES=(
    "${PROJECT_DIR}/monitoring/prometheus/prometheus.yml"
    "${PROJECT_DIR}/monitoring/alertmanager/alertmanager.yml"
)

# Process each template
echo -e "${BLUE}Generating configs...${NC}"

# llama-server /metrics needs the brain's API key once it runs with
# --api-key-file (tts/llama-server-primary.service). Write MODEL_API_KEY to the
# file the llama-primary job reads (644 + gitignored, same posture as
# monitoring/prometheus/api_token; truncated in place, never mv'd) ONLY when
# MODEL_URL is the OpenAI-compatible brain at ${NODE_HELIOS_IP}:8080 that the
# job scrapes: on other installs MODEL_API_KEY can be a cloud key, which must
# never be sent to that address. Otherwise strip the BEGIN/END llama-auth block.
prom_template="${PROJECT_DIR}/monitoring/prometheus/prometheus.yml.template"
llama_key_file="${PROJECT_DIR}/monitoring/prometheus/llama_api_key"
model_url="${MODEL_URL:-}"
model_url="${model_url%/}"
model_backend="${MODEL_BACKEND:-openai_compatible}"
# ${VAR:+set}, not "$VAR": under `bash -x` the test line itself would echo the key.
if [[ -n "${MODEL_API_KEY:+set}" && -n "${NODE_HELIOS_IP:-}" && "${model_backend,,}" == "openai_compatible" \
      && ( "$model_url" == "http://${NODE_HELIOS_IP}:8080" || "$model_url" == "http://${NODE_HELIOS_IP}:8080/"* ) ]]; then
    # Never let xtrace echo the key (see the .env sourcing above).
    xtrace_on=0; case $- in *x*) xtrace_on=1; set +x;; esac
    printf '%s' "$MODEL_API_KEY" > "$llama_key_file"
    if [[ "$xtrace_on" == 1 ]]; then set -x; fi
    chmod 644 "$llama_key_file"
    echo -e "  ${GREEN}OK${NC}: llama-server API key -> $(basename "$llama_key_file")"
else
    # Key removed or MODEL_URL moved: drop the stale copy (directory mount, so rm is safe).
    rm -f "$llama_key_file"
    if [[ -f "$prom_template" ]]; then
        strip_block llama-auth "$prom_template"
        prom_template="$STRIPPED"
    fi
    echo -e "  ${YELLOW}SKIP${NC}: llama-primary scrape auth (needs MODEL_API_KEY in .env and MODEL_URL=http://\${NODE_HELIOS_IP}:8080/...)"
fi
if [[ "$DEADMAN_ON" == 0 && -f "$prom_template" ]]; then
    strip_block deadman "$prom_template"
    prom_template="$STRIPPED"
fi
if [[ "$UPS_ON" == 0 && -f "$prom_template" ]]; then
    strip_block ups "$prom_template"
    prom_template="$STRIPPED"
fi
# Temp templates are removed by the EXIT trap, on this failure path too.
prom_rc=0
render_template \
    "$prom_template" \
    "${PROJECT_DIR}/monitoring/prometheus/prometheus.yml" \
    '${NODE_JUPITER_IP} ${NODE_SATURN_IP} ${NODE_HELIOS_IP} ${NODE_HA_IP} ${SERVICE_ORCHESTRATOR_PORT} ${SERVICE_TTS_PORT} ${SERVICE_STT_PORT} ${MONITORING_GPU_EXPORTER_PORT} ${DEADMAN_HOST} ${DEADMAN_PORT} ${JUPITER_TTS_GPU_UUID_BARE} ${NUT_UPS_TARGETS}' \
    "" \
    prometheus \
    prometheus.yml.template || prom_rc=$?
[[ "$prom_rc" -eq 0 ]] || exit "$prom_rc"

# Rendered alertmanager.yml holds the Pushover credentials. 644 (not 600)
# because the container runs as nobody(65534) and must read it across the
# bind mount — same posture as monitoring/prometheus/api_token. The file
# is gitignored; the secrets live canonically in .env (0600).
# With the keys unset the render is UNLOADABLE (amtool: "one of user_key
# or user_key_file must be configured") — skip it and keep whatever render
# exists rather than arming a crash-loop for the next container restart.
if [[ -z "${PUSHOVER_USER_KEY:+set}" || -z "${PUSHOVER_APP_TOKEN:+set}" ]]; then
    echo -e "  ${YELLOW}SKIP${NC}: alertmanager.yml.template (PUSHOVER_USER_KEY/PUSHOVER_APP_TOKEN not set in .env;"
    echo "        the pushover receiver cannot render a loadable config — existing render left untouched)"
else
    # Self-investigator webhook (Alertmanager -> orchestrator
    # /api/self_audit/alert). With SELF_AUDIT_WEBHOOK_TOKEN set, write the
    # token file the receiver reads (644 + gitignored, same posture as
    # monitoring/prometheus/api_token; truncated in place, never mv'd) and
    # keep the block; unset, strip the BEGIN/END self-investigator blocks so
    # Alertmanager never posts without a token.
    am_template="${PROJECT_DIR}/monitoring/alertmanager/alertmanager.yml.template"
    am_token_file="${PROJECT_DIR}/monitoring/alertmanager/self_audit_webhook_token"
    deadman_token_file="${PROJECT_DIR}/monitoring/alertmanager/deadman_webhook_token"
    if [[ "$DEADMAN_ON" == 1 ]]; then
        # Same posture as the self-investigator token: 644 + gitignored,
        # truncated in place, no trailing newline.
        xtrace_on=0; case $- in *x*) xtrace_on=1; set +x;; esac
        printf '%s' "$DEADMAN_WEBHOOK_TOKEN" > "$deadman_token_file"
        if [[ "$xtrace_on" == 1 ]]; then set -x; fi
        chmod 644 "$deadman_token_file"
        echo -e "  ${GREEN}OK${NC}: dead-man's switch token -> $(basename "$deadman_token_file") (heartbeats to ${DEADMAN_HOST}:${DEADMAN_PORT})"
    else
        # Switch off: don't leave an old secret behind (truncated in place,
        # like every file in the directory Alertmanager mounts).
        if [[ -s "$deadman_token_file" ]]; then : > "$deadman_token_file"; fi
        if [[ -f "$am_template" ]]; then
            strip_block deadman "$am_template"
            am_template="$STRIPPED"
        fi
        echo -e "  ${YELLOW}SKIP${NC}: dead-man's switch (needs DEADMAN_WEBHOOK_TOKEN >= 24 chars in .env — see monitoring/deadman/README.md)"
    fi
    # Only when the orchestrator will accept it: investigate on (else every
    # delivery is a 409 and Alertmanager re-sends each group_interval) and a
    # token config.py won't discard (< 24 chars -> 401s nobody counts).
    investigate="${SELF_AUDIT_INVESTIGATE:-false}"
    investigate="${investigate,,}"
    if [[ -n "${SELF_AUDIT_WEBHOOK_TOKEN:+set}" && ${#SELF_AUDIT_WEBHOOK_TOKEN} -lt 24 ]]; then
        echo -e "  ${YELLOW}WARN${NC}: SELF_AUDIT_WEBHOOK_TOKEN is shorter than 24 chars — the orchestrator ignores it; webhook not rendered"
    fi
    if [[ -n "${SELF_AUDIT_WEBHOOK_TOKEN:+set}" && ${#SELF_AUDIT_WEBHOOK_TOKEN} -ge 24 && "$investigate" =~ ^(true|1|yes|on)$ ]]; then
        xtrace_on=0; case $- in *x*) xtrace_on=1; set +x;; esac
        printf '%s' "$SELF_AUDIT_WEBHOOK_TOKEN" > "$am_token_file"
        if [[ "$xtrace_on" == 1 ]]; then set -x; fi
        chmod 644 "$am_token_file"
        echo -e "  ${GREEN}OK${NC}: self-investigator webhook token -> $(basename "$am_token_file")"
    elif [[ -f "$am_template" ]]; then
        strip_block self-investigator "$am_template"
        am_template="$STRIPPED"
        echo -e "  ${YELLOW}SKIP${NC}: self-investigator webhook (needs SELF_AUDIT_WEBHOOK_TOKEN >= 24 chars and SELF_AUDIT_INVESTIGATE=true in .env)"
    fi
    am_rc=0
    render_template \
        "$am_template" \
        "${PROJECT_DIR}/monitoring/alertmanager/alertmanager.yml" \
        '${PUSHOVER_USER_KEY} ${PUSHOVER_APP_TOKEN} ${NODE_JUPITER_IP} ${SERVICE_ORCHESTRATOR_PORT} ${DEADMAN_HOST} ${DEADMAN_PORT}' \
        644 \
        alertmanager \
        alertmanager.yml.template || am_rc=$?
    [[ "$am_rc" -eq 0 ]] || exit "$am_rc"
fi

echo ""
echo -e "${GREEN}Config generation complete!${NC}"
echo ""
echo "Generated files:"
for output in "${GENERATED_FILES[@]}"; do
    if [[ -f "$output" ]]; then
        echo "  - ${output}"
    fi
done
echo ""
echo "To apply config changes without restart:"
echo "  curl -X POST http://localhost:9090/-/reload   # Prometheus"
echo "  curl -X POST http://localhost:9093/-/reload   # Alertmanager"
