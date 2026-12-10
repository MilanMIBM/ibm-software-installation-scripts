#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
# The Software Hub half runs as a child of this script (see "Two halves" below);
# only the outer run prints the timer.
# INT/TERM end through exit, so the EXIT trap still removes the temp folder.
[[ -z "${_X5PT_PHASE:-}" ]] && trap 'exit 130' INT TERM
[[ -z "${_X5PT_PHASE:-}" ]] && trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"; [[ -n "${_X5PT_TMP:-}" ]] && rm -rf "${_X5PT_TMP}"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"

for _arg in "$@"; do
    if [[ "${_arg}" == -h || "${_arg}" == --help ]]; then
        awk '/^# =====/ { n++; next } n == 1' "$0" | sed 's/^# \{0,1\}//'
        exit 0
    fi
done
unset _arg

: "${ENV_TARGET:=confluent}"
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; REPO_ROOT="${_b}"; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/confluent_helpers.sh"

# ==============================================================================
# Confluent Platform - make Software Hub (and watsonx.data) trust the Kafka CA
# ------------------------------------------------------------------------------
# Adds the CA certificates of the running Confluent Platform to the Software Hub
# 5.4 platform trust bundle, so every Software Hub service that uses it - among
# them watsonx.data's metadata service - trusts the Kafka brokers' TLS
# certificates. Users then no longer upload the CA in the watsonx.data
# "Add component > Apache Kafka" form. Follows the IBM procedure "Creating a
# secret to store shared custom certificates":
#   https://www.ibm.com/docs/en/software-hub/5.4.x?topic=certificates-creating-secret-store-shared-custom
#
#   1. Checks the Software Hub configuration admission controller: the mutating
#      webhook cpd-config-ac-webhook-cfg, and the label
#      cpd-config-ac-<ns>=enabled on PROJECT_CPD_INST_OPERANDS (both set up by
#      3_install_softwarehub/3.3.2_softwarehub_admission_controller.sh).
#   2. Merges the CAs into the secret cpd-custom-ca-certs in
#      PROJECT_CPD_INST_OPERANDS, one key per CA. The secret is SHARED with other
#      products and users: keys this script does not own are never changed; ours
#      are added or updated, and left alone when they already hold the same CA.
#   3. cpd-cli manage gen-platform-ca-certs --cpd_instance_ns=<ns> --apply=false
#      rebuilds the bundle, secret cpd-platform-ca-certs (key tls-ca-bundle.pem),
#      through the Job platform-ca-secret-job; it also sets up a CronJob that
#      repeats this every 30 minutes. Skipped when the bundle already holds them.
#   4. Checks that the bundle holds each CA (SHA-256 fingerprints).
#   5. When a watsonx.data instance (wxd CR) is in the namespace: sets
#      spec.update_ca_certs=true, then waits for the operator to roll out the
#      deployment ibm-lh-lakehouse-mds-rest (about 3 minutes). With the flag
#      already on and a CA missing from its truststore, restarts just that
#      deployment.
#   6. Checks the CA in the mds-rest truststore (/mnt/infra/tls/truststore.jks,
#      keytool) and reports pass or fail.
#
#   CA (from the Confluent project)                  key in cpd-custom-ca-certs
#   EXTERNAL listener CA  CONFLUENT_EXTERNAL_TLS_SECRET   confluent-<project>-kafka-external-ca.crt
#     created by x.4_confluent_add_external_access.sh (the passthrough routes)
#   in-cluster CA         CONFLUENT_INTERNAL_TLS_SECRET   confluent-<project>-kafka-internal-ca.crt
#     created when CONFLUENT_SASL_PROTOCOL=SASL_SSL
# The key prefix is CONFLUENT_PLATFORM_TRUST_KEY_PREFIX (default
# confluent-<project>-kafka). Only ca.crt is used - never a private key.
#
# --apply-all passes --apply=true: gen-platform-ca-certs then restarts EVERY
# deployment and statefulset labelled cpd-platform-ca-certs=true in the
# namespace (35 on a test cluster, zen-core-api among them), which is not needed
# for watsonx.data. The script shows the count and asks first (--yes skips it).
#
# Not covered by this: the watsonx.data "Confluent" tile (type confluent_irc,
# the Confluent Tableflow Iceberg REST catalog; it signs in with
# POST <url>/v1/oauth/tokens, scope=catalog) exists only in Confluent Cloud.
# Confluent Platform cannot serve it, and trusting the CA does not make that
# tile work. Use the "Apache Kafka" component for Confluent Platform.
#
# Two halves: the CAs are read with the Confluent config (OC_LOGIN,
# PROJECT_CONFLUENT_SERVER), then the script re-runs itself with ENV_TARGET=cpd
# for the Software Hub part (cpd_vars.sh: OC_LOGIN, CPDM_OC_LOGIN,
# PROJECT_CPD_INST_OPERANDS). Both configs come from the same configs folder -
# the pinned cluster's in multi-cluster mode (--target-cluster / MCM_CLUSTER),
# so by default Confluent and Software Hub are on the same cluster. A Software
# Hub elsewhere works when cpd_vars.sh points at it.
#
# No other cpd-cli manage command may run meanwhile: cpd-cli recreates the
# olm-utils container and would kill it. The script refuses to run cpd-cli
# while one is running (X5PT_IGNORE_RUNNING_CPD_CLI=true skips that check).
#
# Safe to re-run, and meant to be re-run after a certificate rotation.
# x.5_confluent_add_cert_to_vault.sh is the per-connection alternative: it puts
# the same CAs in the vault for users to pick.
#
# Usage:
#   ./x.5_confluent_add_cert_to_platform_trust.sh [--only external|internal]
#        [--remove] [--apply-all] [--dry-run] [-y] [-q]
#
#   --only external|internal  just that CA (default: every one found)
#   --remove                  delete our keys from cpd-custom-ca-certs and
#                             rebuild the bundle (other keys stay; the secret is
#                             deleted only when nothing else is left in it)
#   --apply-all               gen-platform-ca-certs --apply=true: restart every
#                             workload labelled cpd-platform-ca-certs=true
#   --dry-run                 read and report what would change, change nothing
#                             (no cpd-cli call)
#   -y, --yes                 do not ask before --apply-all restarts
#   -q, --quiet               do not print the commands that change things
#
#   Timeouts (seconds): X5PT_BUNDLE_TIMEOUT (bundle rebuilt, default 600),
#   X5PT_WXD_TIMEOUT (operator starts the mds-rest rollout, default 900),
#   X5PT_ROLLOUT_TIMEOUT (rollout finishes, default 900).
# ==============================================================================

ONLY=""
REMOVE=false
APPLY_ALL=false
DRY_RUN=false
ASSUME_YES=false
VERBOSE=true
typeset -a ARGS
ARGS=("$@")

while (( $# > 0 )); do
    case "$1" in
        --only)       h_need_value "$1" "${2:-}"; ONLY="$2"; shift 2 ;;
        --remove)     REMOVE=true; shift ;;
        --apply-all)  APPLY_ALL=true; shift ;;
        --dry-run)    DRY_RUN=true; shift ;;
        -y|--yes)     ASSUME_YES=true; shift ;;
        -q|--quiet)   VERBOSE=false; shift ;;
        *) echo "[ERROR] Unknown argument '$1'. Try --help." >&2; exit 1 ;;
    esac
done

if [[ -n "${ONLY}" && "${ONLY}" != (external|internal) ]]; then
    echo "[ERROR] --only takes 'external' or 'internal', not '${ONLY}'." >&2
    exit 1
fi
if ${REMOVE} && ${APPLY_ALL}; then
    echo "[ERROR] --remove and --apply-all do not go together; restart workloads after the removal with a separate --apply-all run if needed." >&2
    exit 1
fi

typeset -a KINDS
KINDS=(external internal)
[[ -n "${ONLY}" ]] && KINDS=("${ONLY}")

# Small Python (stdlib only, run isolated) for what is fiddly in zsh: PEM bundle
# splitting, fingerprints, the secret merge and keytool's output.
#   fps FILE            "<SHA-256>" of each certificate in FILE (a PEM bundle)
#   plan                merge plan for cpd-custom-ca-certs (see the shell side)
#   keytool FILE        "<SHA-256>\t<Owner>" of each entry in keytool -list -v output
read -r -d '' PT_PY <<'PY' || true
import base64, hashlib, json, os, re, sys

PEM_RE = re.compile(r"-----BEGIN CERTIFICATE-----\s*(.*?)\s*-----END CERTIFICATE-----", re.S)

def fingerprints(text):
    out = []
    for body in PEM_RE.findall(text):
        try:
            der = base64.b64decode("".join(body.split()), validate=True)
        except Exception:
            continue
        out.append(":".join(f"{b:02X}" for b in hashlib.sha256(der).digest()))
    return out

def fps_cmd(path):
    with open(path, encoding="utf-8", errors="replace") as f:
        for fp in fingerprints(f.read()):
            print(fp)

def keytool_cmd(path):
    owner = ""
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line.startswith("Owner:"):
                owner = line[len("Owner:"):].strip()
            elif line.startswith("SHA256:"):
                print(f"{line[len('SHA256:'):].strip().upper()}\t{owner}")

def plan_cmd():
    """stdin: the secret as JSON (empty: no secret). Env: PT_MODE add|remove, PT_DIR,
    PT_ITEMS "kind=key ...". Prints records the shell reads; writes PT_DIR/secret-change.json."""
    mode, pdir = os.environ["PT_MODE"], os.environ["PT_DIR"]
    raw = sys.stdin.read().strip()
    secret = json.loads(raw) if raw else None
    data = dict((secret or {}).get("data") or {})

    def decode(b64):
        try:
            return base64.b64decode(b64).decode("utf-8", "replace")
        except Exception:
            return ""

    others = {}   # fingerprint -> other keys holding it
    ours = {i.split("=", 1)[1] for i in os.environ["PT_ITEMS"].split()}
    for key, b64 in data.items():
        if key not in ours:
            for fp in fingerprints(decode(b64)):
                others.setdefault(fp, []).append(key)

    changes, removes = {}, []
    for item in os.environ["PT_ITEMS"].split():
        kind, key = item.split("=", 1)
        if mode == "add":
            with open(os.path.join(pdir, f"{kind}.pem"), encoding="utf-8") as f:
                pem = f.read().strip() + "\n"
            want = fingerprints(pem)
            have = fingerprints(decode(data[key])) if key in data else None
            for fp in want:
                print(f"FP\t{kind}\t{key}\t{fp}")
                if fp in others:
                    print(f"INFO\t{kind}: the key(s) {', '.join(others[fp])} in the secret already hold this CA "
                          "(added by hand?); they are left alone.")
            if have is None:
                print(f"INFO\t{kind}: key '{key}' is new - adding it.")
                changes[key] = base64.b64encode(pem.encode()).decode()
            elif sorted(have) != sorted(want):
                print(f"INFO\t{kind}: key '{key}' holds another certificate - updating it.")
                changes[key] = base64.b64encode(pem.encode()).decode()
            else:
                print(f"INFO\t{kind}: key '{key}' is already up to date.")
        else:
            if key not in data:
                print(f"INFO\t{kind}: no key '{key}' in the secret; nothing to remove.")
                continue
            text = decode(data[key])
            with open(os.path.join(pdir, f"{kind}.pem"), "w", encoding="utf-8") as f:
                f.write(text)
            for fp in fingerprints(text):
                # Still in the bundle after the removal when another key holds it.
                print(f"FP\t{kind}\t{key}\t{fp}\t{'kept' if fp in others else 'gone'}")
                if fp in others:
                    print(f"INFO\t{kind}: the key(s) {', '.join(others[fp])} hold the same CA and stay, "
                          "so the platform keeps trusting it.")
            print(f"INFO\t{kind}: removing key '{key}'.")
            removes.append(key)

    if mode == "add":
        if not changes:
            action = "none"
        elif secret is None:
            action = "create"
            body = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                    "metadata": {"name": os.environ["PT_SECRET"], "namespace": os.environ["PT_NS"]},
                    "data": changes}
        else:
            action = "patch"
            body = {"data": changes}
    else:
        if not removes:
            action = "none"
        elif set(data) <= set(removes):
            action = "delete"
            body = {}
        else:
            action = "patch"
            body = [{"op": "remove", "path": "/data/" + k.replace("~", "~0").replace("/", "~1")} for k in removes]
    if action != "none":
        with open(os.path.join(pdir, "secret-change.json"), "w", encoding="utf-8") as f:
            json.dump(body, f)
    print(f"ACTION\t{action}")

cmd = sys.argv[1]
if cmd == "fps":
    fps_cmd(sys.argv[2])
elif cmd == "keytool":
    keytool_cmd(sys.argv[2])
elif cmd == "plan":
    plan_cmd()
PY
pt_py() { python3 -I -c "${PT_PY}" "$@"; }

# [CMD] line, then the command; with --dry-run only the line.
run() {
    if ${DRY_RUN}; then
        echo "  [DRY-RUN] $*"
        return 0
    fi
    ${VERBOSE} && echo "[CMD]  $*"
    "$@"
}

command -v python3 &>/dev/null || { echo "[ERROR] python3 is required." >&2; exit 1; }

# ==============================================================================
# First half: the CAs, with the Confluent config
# ==============================================================================
if [[ -z "${_X5PT_PHASE:-}" ]]; then
    NS="${PROJECT_CONFLUENT_SERVER:-}"
    if [[ -z "${NS}" ]]; then
        echo "[ERROR] PROJECT_CONFLUENT_SERVER is not set: no Confluent config loaded (confluent_vars.sh)." >&2
        exit 1
    fi
    : "${CONFLUENT_EXTERNAL_TLS_SECRET:=confluent-kafka-tls}"
    : "${CONFLUENT_INTERNAL_TLS_SECRET:=confluent-kafka-internal-tls}"
    KEY_PREFIX="${CONFLUENT_PLATFORM_TRUST_KEY_PREFIX:-confluent-${NS}-kafka}"
    if [[ ! "${KEY_PREFIX}" =~ '^[-._a-zA-Z0-9]+$' ]]; then
        echo "[ERROR] CONFLUENT_PLATFORM_TRUST_KEY_PREFIX='${KEY_PREFIX}' is not a valid secret key (letters, digits, - . _)." >&2
        exit 1
    fi

    # The Software Hub config must be there before anything else happens.
    CPD_VARS_FILE="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/cp4d_config/cpd_vars.sh"
    if [[ ! -f "${CPD_VARS_FILE}" ]]; then
        echo "[ERROR] No Software Hub config: ${CPD_VARS_FILE} does not exist." >&2
        echo "[ERROR] This script needs PROJECT_CPD_INST_OPERANDS and the cpd-cli login from it${MCM_CLUSTER:+ (cluster '${MCM_CLUSTER}')}." >&2
        exit 1
    fi

    _X5PT_TMP="$(umask 077; mktemp -d "${TMPDIR:-/tmp}/x5_platform_trust.XXXXXX")"
    typeset -a ITEMS
    ITEMS=()

    if ${REMOVE}; then
        # Only the key names are needed: no Confluent cluster call, so this works
        # after Confluent is gone too.
        for _kind in "${KINDS[@]}"; do ITEMS+=("${_kind}=${KEY_PREFIX}-${_kind}-ca.crt"); done
    else
        eval "${OC_LOGIN}"
        cf_operator_guard platform || exit $?
        oc get namespace "${NS}" &>/dev/null || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

        for _kind in "${KINDS[@]}"; do
            cf_kafka_ca "${NS}" "${_kind}"
            if [[ -z "${REPLY}" ]]; then
                echo "[INFO] No ${_kind} CA on the cluster (secret '${CF_CA_SECRET}' in '${NS}') - skipping."
                continue
            fi
            print -r -- "${REPLY}" > "${_X5PT_TMP}/${_kind}.pem"
            ITEMS+=("${_kind}=${KEY_PREFIX}-${_kind}-ca.crt")
            _subject=""
            if command -v openssl &>/dev/null; then
                _subject="$(print -r -- "${REPLY}" | openssl x509 -noout -subject 2>/dev/null | sed 's/^subject= *//' || true)"
            fi
            echo "[INFO] Found the ${_kind} CA in secret '${CF_CA_SECRET}'${_subject:+ (${_subject})} -> key '${KEY_PREFIX}-${_kind}-ca.crt'."
        done

        if (( ${#ITEMS} == 0 )); then
            echo "[INFO] No Confluent CA certificates on the cluster; nothing to add."
            echo "[INFO] They are created by x.4_confluent_add_external_access.sh (external) and"
            echo "[INFO] by CONFLUENT_SASL_PROTOCOL=SASL_SSL (in-cluster)."
            exit 0
        fi
    fi

    echo "[INFO] Switching to the Software Hub config (${CPD_VARS_FILE})."
    _rc=0
    _X5PT_PHASE=swh _X5PT_DIR="${_X5PT_TMP}" _X5PT_CF_NS="${NS}" _X5PT_ITEMS="${ITEMS[*]}" \
        ENV_TARGET=cpd zsh "${0:A}" "${ARGS[@]}" || _rc=$?
    exit "${_rc}"
fi

# ==============================================================================
# Second half: Software Hub, with the CP4D config (ENV_TARGET=cpd)
# ==============================================================================
PT_DIR="${_X5PT_DIR:?}"
CF_NS="${_X5PT_CF_NS:?}"
ITEMS_STR="${_X5PT_ITEMS:?}"
SECRET_CUSTOM="cpd-custom-ca-certs"
SECRET_BUNDLE="cpd-platform-ca-certs"
BUNDLE_KEY="tls-ca-bundle.pem"
MDS_DEPLOY="ibm-lh-lakehouse-mds-rest"
TRUSTSTORE="/mnt/infra/tls/truststore.jks"
BUNDLE_TIMEOUT="${X5PT_BUNDLE_TIMEOUT:-600}"
WXD_TIMEOUT="${X5PT_WXD_TIMEOUT:-900}"
ROLLOUT_TIMEOUT="${X5PT_ROLLOUT_TIMEOUT:-900}"

NS="${PROJECT_CPD_INST_OPERANDS:-}"
if [[ -z "${NS}" ]]; then
    echo "[ERROR] The Software Hub instance namespace is unknown: PROJECT_CPD_INST_OPERANDS is not set" >&2
    echo "[ERROR] in ${CONFIG_DIR:-configs/cp4d_config}/cpd_vars.sh${MCM_CLUSTER:+ (cluster '${MCM_CLUSTER}')}." >&2
    exit 1
fi
eval "${OC_LOGIN}"
if ! oc get namespace "${NS}" &>/dev/null; then
    echo "[ERROR] The Software Hub instance namespace '${NS}' (PROJECT_CPD_INST_OPERANDS) does not exist on $(oc whoami --show-server 2>/dev/null || echo 'the cluster')." >&2
    exit 1
fi
echo "[INFO] Software Hub instance namespace: ${NS}; Confluent project: ${CF_NS}$(${DRY_RUN} && echo ' (dry run - nothing is changed)')."

# ------------------------------------------------------------------------------
# 1. The configuration admission controller
# ------------------------------------------------------------------------------
_ac_ok=true
if ! oc get mutatingwebhookconfiguration -o name 2>/dev/null | grep -q 'cpd-config-ac-webhook-cfg'; then
    echo "[ERROR] No mutating webhook cpd-config-ac-webhook-cfg on the cluster." >&2
    _ac_ok=false
fi
if ! oc get namespaces -l "cpd-config-ac-${NS}=enabled" -o name 2>/dev/null | grep -qx "namespace/${NS}"; then
    echo "[ERROR] Namespace '${NS}' lacks the label cpd-config-ac-${NS}=enabled." >&2
    _ac_ok=false
fi
if ! ${_ac_ok}; then
    echo "[ERROR] The Software Hub configuration admission controller is not installed or not enabled" >&2
    echo "[ERROR] for '${NS}'; it puts the platform CA bundle into the pods. Set it up with" >&2
    echo "[ERROR]   scripts/install_cloud_pak_for_data/3_install_softwarehub/3.3.2_softwarehub_admission_controller.sh" >&2
    echo "[ERROR] (cpd-cli manage install-cpd-config-ac / enable-cpd-config-ac), then re-run this script." >&2
    exit 1
fi
echo "[INFO] Configuration admission controller: webhook present, '${NS}' enabled."

# --apply-all: ask before anything changes.
if ${APPLY_ALL}; then
    _labelled=( ${(f)"$(oc get deployment,statefulset -n "${NS}" -l cpd-platform-ca-certs=true -o name 2>/dev/null || true)"} )
    echo "[WARN] --apply-all: gen-platform-ca-certs --apply=true restarts ${#_labelled} workload(s) labelled" >&2
    echo "[WARN] cpd-platform-ca-certs=true in '${NS}' (Software Hub is disrupted while they restart):" >&2
    print -rC4 -- "${_labelled[@]#*/}" | sed 's/^/[WARN]   /' >&2
    if ! ${DRY_RUN} && ! ${ASSUME_YES}; then
        h_confirm "Restart them all?" || { echo "[INFO] Aborted; nothing was changed. Without --apply-all only watsonx.data's mds-rest is restarted."; exit 0; }
    fi
fi

# ------------------------------------------------------------------------------
# 2. Merge into cpd-custom-ca-certs
# ------------------------------------------------------------------------------
_secret_json="$(oc get secret "${SECRET_CUSTOM}" -n "${NS}" --ignore-not-found -o json)" || {
    echo "[ERROR] Could not read secret ${SECRET_CUSTOM} in '${NS}'." >&2; exit 1; }
[[ -z "${_secret_json}" ]] && echo "[INFO] Secret ${SECRET_CUSTOM} does not exist yet."

typeset -A FP_KIND FP_FATE
typeset -a FPS
ACTION=none
_plan="$(print -r -- "${_secret_json}" | PT_MODE="$(${REMOVE} && echo remove || echo add)" PT_DIR="${PT_DIR}" \
    PT_ITEMS="${ITEMS_STR}" PT_SECRET="${SECRET_CUSTOM}" PT_NS="${NS}" pt_py plan)" || {
    echo "[ERROR] Could not work out the change to ${SECRET_CUSTOM}." >&2; exit 1; }
for _line in "${(@f)_plan}"; do
    IFS=$'\t' read -r _tag _a _b _c _d <<< "${_line}"
    case "${_tag}" in
        FP)     FPS+=("${_c}"); FP_KIND[${_c}]="${_a}"; FP_FATE[${_c}]="${_d:-gone}" ;;
        INFO)   echo "[INFO] ${_a}" ;;
        ACTION) ACTION="${_a}" ;;
    esac
done

case "${ACTION}" in
    none)   echo "[INFO] ${SECRET_CUSTOM}: no change." ;;
    create) run oc create -f "${PT_DIR}/secret-change.json" ;;
    patch)
        if ${REMOVE}; then
            run oc patch secret "${SECRET_CUSTOM}" -n "${NS}" --type=json --patch-file="${PT_DIR}/secret-change.json"
        else
            run oc patch secret "${SECRET_CUSTOM}" -n "${NS}" --type=merge --patch-file="${PT_DIR}/secret-change.json"
        fi ;;
    delete)
        echo "[INFO] Only our keys are in ${SECRET_CUSTOM}: deleting the secret."
        run oc delete secret "${SECRET_CUSTOM}" -n "${NS}" ;;
esac
${DRY_RUN} || [[ "${ACTION}" == none ]] || echo "[INFO] ${SECRET_CUSTOM}: ${ACTION} done."

# ------------------------------------------------------------------------------
# 3 + 4. The platform bundle (cpd-platform-ca-certs)
# ------------------------------------------------------------------------------
# The fingerprints that must be in the bundle (add) or out of it (remove).
typeset -a WANT_IN WANT_OUT
for _fp in "${FPS[@]}"; do
    if ! ${REMOVE}; then WANT_IN+=("${_fp}")
    elif [[ "${FP_FATE[${_fp}]}" == gone ]]; then WANT_OUT+=("${_fp}")
    fi
done

# Fingerprints in the bundle now, one per line (empty when there is no bundle).
bundle_fps() {
    local f="${PT_DIR}/bundle.pem"
    oc get secret "${SECRET_BUNDLE}" -n "${NS}" -o jsonpath="{.data.${BUNDLE_KEY//./\\.}}" 2>/dev/null \
        | base64 --decode > "${f}" 2>/dev/null || : > "${f}"
    pt_py fps "${f}"
}
# Status 0 when the bundle is as wanted; MISSING = what is not yet.
bundle_ok() {
    local have; have="$(bundle_fps)"
    local -a now; now=("${(@f)have}")
    MISSING=()
    local fp
    for fp in "${WANT_IN[@]}"; do (( ${now[(Ie)${fp}]} )) || MISSING+=("${fp}"); done
    for fp in "${WANT_OUT[@]}"; do (( ${now[(Ie)${fp}]} )) && MISSING+=("${fp}"); done
    (( ${#MISSING} == 0 ))
}
typeset -a MISSING

NEED_GEN=false
if [[ "${ACTION}" != none ]] || ! bundle_ok; then NEED_GEN=true; fi
${APPLY_ALL} && NEED_GEN=true

if ! ${NEED_GEN}; then
    echo "[INFO] ${SECRET_BUNDLE} already $(${REMOVE} && echo 'leaves out' || echo 'holds') the CA(s); no rebuild needed."
else
    APPLY_VALUE="$(${APPLY_ALL} && echo true || echo false)"

    if ${DRY_RUN}; then
        echo "  [DRY-RUN] eval \"\${CPDM_OC_LOGIN}\""
        echo "  [DRY-RUN] cpd-cli manage gen-platform-ca-certs --cpd_instance_ns=${NS} --apply=${APPLY_VALUE}"
    else
        # cpd-cli manage recreates the olm-utils container: never next to another run.
        if [[ "${X5PT_IGNORE_RUNNING_CPD_CLI:-}" != true ]] && pgrep -f '(^|/)cpd-cli manage' &>/dev/null; then
            echo "[ERROR] Another 'cpd-cli manage' command is running on this machine:" >&2
            pgrep -fl '(^|/)cpd-cli manage' | sed 's/^/[ERROR]   /' >&2 || true
            echo "[ERROR] Starting cpd-cli now would recreate its container and kill that run. Re-run this" >&2
            echo "[ERROR] script when it has finished (the secret change above stays; the re-run picks it up)." >&2
            exit 1
        fi
        eval "${CPDM_OC_LOGIN}"
        ${VERBOSE} && echo "[CMD]  cpd-cli manage gen-platform-ca-certs --cpd_instance_ns=${NS} --apply=${APPLY_VALUE}"
        cpd-cli manage gen-platform-ca-certs --cpd_instance_ns="${NS}" --apply="${APPLY_VALUE}"

        echo "[INFO] Waiting for ${SECRET_BUNDLE} to $(${REMOVE} && echo 'drop' || echo 'include') the CA(s) (Job platform-ca-secret-job, timeout ${BUNDLE_TIMEOUT}s)."
        _start=${SECONDS}
        until bundle_ok; do
            _el=$(( SECONDS - _start ))
            if (( _el >= BUNDLE_TIMEOUT )); then
                echo "[ERROR] ${SECRET_BUNDLE} is still not as expected after ${BUNDLE_TIMEOUT}s. Check:" >&2
                echo "[ERROR]   oc get job platform-ca-secret-job -n ${NS}; oc logs job/platform-ca-secret-job -n ${NS}" >&2
                exit 1
            fi
            echo "[INFO]   $(( ${#WANT_IN} + ${#WANT_OUT} - ${#MISSING} ))/$(( ${#WANT_IN} + ${#WANT_OUT} )) CA(s) done - ${_el}/${BUNDLE_TIMEOUT}s ($(( _el * 100 / BUNDLE_TIMEOUT ))%)"
            sleep 10
        done
    fi
fi

if ! ${DRY_RUN}; then
    bundle_ok || true
    for _fp in "${WANT_IN[@]}"; do
        if (( ${MISSING[(Ie)${_fp}]} )); then echo "[FAIL] ${FP_KIND[${_fp}]} CA ${_fp} is NOT in ${SECRET_BUNDLE}." >&2
        else echo "[PASS] ${FP_KIND[${_fp}]} CA is in ${SECRET_BUNDLE} (SHA-256 ${_fp})."
        fi
    done
    for _fp in "${WANT_OUT[@]}"; do
        if (( ${MISSING[(Ie)${_fp}]} )); then echo "[FAIL] ${FP_KIND[${_fp}]} CA ${_fp} is still in ${SECRET_BUNDLE}." >&2
        else echo "[PASS] ${FP_KIND[${_fp}]} CA is gone from ${SECRET_BUNDLE}."
        fi
    done
    (( ${#MISSING} == 0 )) || exit 1
fi

# ------------------------------------------------------------------------------
# 5 + 6. watsonx.data: update_ca_certs and the mds-rest truststore
# ------------------------------------------------------------------------------
_wxd="$(oc get wxd -n "${NS}" -o name 2>/dev/null | head -n 1 || true)"
if [[ -z "${_wxd}" ]]; then
    echo "[INFO] No watsonx.data instance (wxd CR) in '${NS}'; done."
    exit 0
fi
echo "[INFO] watsonx.data: ${_wxd}."

# The truststore's fingerprints, one "<SHA-256>\t<Owner>" per line.
truststore_entries() {
    local f="${PT_DIR}/keytool.txt"
    oc exec -n "${NS}" "deployment/${MDS_DEPLOY}" -- \
        keytool -list -v -keystore "${TRUSTSTORE}" -storepass changeit > "${f}" 2>/dev/null || return 1
    pt_py keytool "${f}"
}
# Status 0 when the truststore is as wanted (WANT_IN in, WANT_OUT out).
truststore_ok() {
    local entries; entries="$(truststore_entries)" || return 1
    local -a fps; fps=("${(@)${(@f)entries}%%$'\t'*}")
    local fp
    for fp in "${WANT_IN[@]}"; do (( ${fps[(Ie)${fp}]} )) || return 1; done
    for fp in "${WANT_OUT[@]}"; do (( ${fps[(Ie)${fp}]} )) && return 1; done
    return 0
}
wait_rollout() {
    run oc rollout status "deployment/${MDS_DEPLOY}" -n "${NS}" --timeout="${ROLLOUT_TIMEOUT}s"
}

if ! oc get deployment "${MDS_DEPLOY}" -n "${NS}" &>/dev/null; then
    echo "[WARN] No deployment ${MDS_DEPLOY} in '${NS}'; cannot set up or check the watsonx.data truststore." >&2
    exit 0
fi

_update="$(oc get "${_wxd}" -n "${NS}" -o jsonpath='{.spec.update_ca_certs}' 2>/dev/null || true)"
if ! ${REMOVE} && [[ "${_update}" != true ]]; then
    _gen_before="$(oc get deployment "${MDS_DEPLOY}" -n "${NS}" -o jsonpath='{.metadata.generation}')"
    run oc patch "${_wxd}" -n "${NS}" --type=merge -p '{"spec":{"update_ca_certs":true}}'
    if ! ${DRY_RUN}; then
        echo "[INFO] Waiting for the watsonx.data operator to roll out ${MDS_DEPLOY} (about 3 minutes; timeout ${WXD_TIMEOUT}s)."
        _start=${SECONDS}
        while [[ "$(oc get deployment "${MDS_DEPLOY}" -n "${NS}" -o jsonpath='{.metadata.generation}' 2>/dev/null)" == "${_gen_before}" ]]; do
            _el=$(( SECONDS - _start ))
            if (( _el >= WXD_TIMEOUT )); then
                echo "[WARN] ${MDS_DEPLOY} was not changed within ${WXD_TIMEOUT}s; checking the truststore as it is." >&2
                break
            fi
            echo "[INFO]   waiting for the operator - ${_el}/${WXD_TIMEOUT}s ($(( _el * 100 / WXD_TIMEOUT ))%)"
            sleep 15
        done
        wait_rollout
    fi
elif ${DRY_RUN}; then
    echo "[INFO] update_ca_certs is $( [[ "${_update}" == true ]] && echo 'already true' || echo "'${_update:-unset}' (left as is with --remove)" )."
    echo "[INFO] Would check the ${MDS_DEPLOY} truststore and restart that deployment if it $(${REMOVE} && echo 'still holds' || echo 'lacks') the CA(s)."
else
    [[ "${_update}" == true ]] && echo "[INFO] update_ca_certs is already true."
    if ! truststore_ok; then
        echo "[INFO] The ${MDS_DEPLOY} truststore $(${REMOVE} && echo 'still holds' || echo 'lacks') the CA(s): restarting that deployment."
        run oc rollout restart "deployment/${MDS_DEPLOY}" -n "${NS}"
        wait_rollout
    fi
fi

${DRY_RUN} && exit 0

# The check itself.
if ! _entries="$(truststore_entries)"; then
    echo "[FAIL] Could not read ${TRUSTSTORE} in ${MDS_DEPLOY} (oc exec ... keytool -list)." >&2
    exit 1
fi
typeset -a _tfps
_tfps=("${(@)${(@f)_entries}%%$'\t'*}")
_failed=0
for _fp in "${WANT_IN[@]}"; do
    _i=${_tfps[(Ie)${_fp}]}
    if (( _i )); then
        _owner="${${(@f)_entries}[_i]#*$'\t'}"
        echo "[PASS] ${FP_KIND[${_fp}]} CA is in the ${MDS_DEPLOY} truststore (Owner: ${_owner})."
    else
        echo "[FAIL] ${FP_KIND[${_fp}]} CA ${_fp} is NOT in the ${MDS_DEPLOY} truststore." >&2
        _failed=1
    fi
done
for _fp in "${WANT_OUT[@]}"; do
    if (( ${_tfps[(Ie)${_fp}]} )); then
        echo "[FAIL] ${FP_KIND[${_fp}]} CA ${_fp} is still in the ${MDS_DEPLOY} truststore." >&2
        _failed=1
    else
        echo "[PASS] ${FP_KIND[${_fp}]} CA is gone from the ${MDS_DEPLOY} truststore."
    fi
done
exit "${_failed}"
