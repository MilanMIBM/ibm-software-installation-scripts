#!/bin/zsh
# ==============================================================================
# cpc_scripts_lib.sh - functions shared by the scripts in
# promote_instance_to_confluent_private_cloud/ (sourced, never executed)
# ------------------------------------------------------------------------------
# Loaded after env_bootstrap.sh, confluent_helpers.sh and confluent_cpc_helpers.sh.
# Only what more than one script of this folder needs: the vars file, the
# platform re-run, the gateway (apply / delete / status) and the tenants
# (LogicalKafkaCluster CRs). Nothing runs on source.
#
# CONTRACT-DEVIATION (§6 lists the files of the folder): this library is an
# extra file, so 1.1_cpc_promote.sh, x.0, x.1, x.2 and x.3 share one gateway /
# tenant implementation instead of five copies.
# ==============================================================================

[[ -n "${_CPCL_LOADED:-}" ]] && return 0
_CPCL_LOADED=1

CPCL_DIR="${${(%):-%x}:A:h}"
CPCL_PLATFORM_DIR="${CPCL_DIR:h}"
CPCL_GATEWAY_RES="gateways.platform.confluent.io"
CPCL_LKC_RES="logicalkafkaclusters.platform.confluent.io"
CPCL_KAFKA_RES="kafkas.platform.confluent.io"
CPCL_CRB_RES="confluentrolebindings.platform.confluent.io"
CPCL_COMPONENT_LABEL="app.kubernetes.io/component=cpc-gateway"
CPCL_PART_OF_LABEL="app.kubernetes.io/part-of=confluent"
: "${CPCL_POLL_INTERVAL:=${CFO_POLL_INTERVAL:-10}}"
[[ "${CPCL_POLL_INTERVAL}" == <-> ]] && (( CPCL_POLL_INTERVAL > 0 )) || CPCL_POLL_INTERVAL=10

# cpcl_usage <script> - the header block between the first two "# ====" lines.
cpcl_usage() {
    awk '/^# =+$/ { n++; next } n == 1' "$1" | sed 's/^# \{0,1\}//'
}

# cpcl_require_helpers - confluent_cpc_helpers.sh (agent A) must be loaded.
cpcl_require_helpers() {
    if ! (( ${+functions[cpc_enabled]} )); then
        print -r -- "[ERROR] src/helpers/confluent_cpc_helpers.sh is missing or did not load - cannot continue." >&2
        exit 1
    fi
}

# cpcl_defaults - the section-3 defaults for every CPC variable that is unset.
cpcl_defaults() {
    : "${CONFLUENT_CPC_CHAIN:=true}"
    : "${CONFLUENT_CPC_LICENSE_KEY:=}"
    : "${CONFLUENT_LICENSE_KEY:=}"
    : "${CONFLUENT_CPC_INTELLIGENT_REPLICATION:=true}"
    : "${CONFLUENT_CPC_MULTI_TENANCY:=false}"
    : "${CONFLUENT_CPC_TENANTS:=}"
    : "${CONFLUENT_CPC_GATEWAY_ENABLED:=false}"
    : "${CONFLUENT_CPC_GATEWAY_NAME:=confluent-gateway}"
    : "${CONFLUENT_CPC_GATEWAY_REPLICAS:=3}"
    : "${CONFLUENT_CPC_GATEWAY_PORT:=19092}"
    : "${CONFLUENT_CPC_GATEWAY_ADMIN_PORT:=9190}"
    : "${CONFLUENT_CPC_GATEWAY_EXPOSE:=internal}"
    : "${CONFLUENT_CPC_GATEWAY_LICENSE_SECRET:=confluent-gateway-licenses}"
    : "${CONFLUENT_ROLLOUT_TIMEOUT:=600s}"
    : "${CONFLUENT_BROKER_INTERNAL_PORT:=29092}"
    : "${CONFLUENT_SASL_SECRET:=confluent-sasl}"
    : "${CONFLUENT_SASL_ADMIN_USER:=confluent-admin}"
}

# cpcl_mode - "operator" or "scripts".
cpcl_mode() { cf_is_operator_mode && print -r -- operator || print -r -- scripts; }

# cpcl_python <args...> - the repo venv's python (jinja2, PyYAML), isolated, as cfo_python.
cpcl_python() {
    if [[ -x "${_CP4D_REPO_ROOT}/.venv/bin/python" ]]; then
        "${_CP4D_REPO_ROOT}/.venv/bin/python" -I "$@"
    else
        python3 -I "$@"
    fi
}

# cpcl_seconds <600s|10m|600> - whole seconds.
cpcl_seconds() {
    local v="${1:-600}"
    case "${v}" in
        <->)   print -r -- "${v}" ;;
        <->s)  print -r -- "${v%s}" ;;
        <->m)  print -r -- $(( ${v%m} * 60 )) ;;
        *)     print -r -- 600 ;;
    esac
}

# cpcl_vars_file - REPLY = the confluent_vars.sh this run loaded (ENV_TARGET_FILE,
# as x.9_confluent_set_deploy_mode.sh uses), else the flat default path.
cpcl_vars_file() {
    REPLY="${ENV_TARGET_FILE:-}"
    if [[ -z "${REPLY}" || ! -f "${REPLY}" ]]; then
        REPLY="${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/confluent_platform_config/confluent_vars.sh"
    fi
}

# cpcl_file_value <file> <NAME> - the value of `export NAME=...` (last line wins), empty when absent.
cpcl_file_value() {
    local line
    line="$(grep -E "^export $2=" "$1" 2>/dev/null | tail -1)" || true
    line="${line#export $2=}"
    case "${line}" in
        \"*) line="${line#\"}"; line="${line%%\"*}" ;;
        \'*) line="${line#\'}"; line="${line%%\'*}" ;;
        *)   line="${line%%[[:space:]]*}" ;;
    esac
    print -r -- "${line}"
}

# cpcl_persist <NAME> <value> - save into the vars file (cf_persist_var) and
# export for this run. DRY_RUN=true: report only. Never used for the license key.
cpcl_persist() {
    local name="$1" value="$2" file
    cpcl_vars_file; file="${REPLY}"
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] save ${name}=\"${value}\" to ${file##*/}"
    elif [[ "$(cpcl_file_value "${file}" "${name}")" == "${value}" ]] && grep -qE "^export ${name}=" "${file}" 2>/dev/null; then
        print -r -- "[INFO] ${name}=${value} already saved in ${file##*/}."
    elif [[ -f "${file}" ]]; then
        cf_persist_var "${file}" "${name}" "${value}" || return 1
    else
        print -r -- "[WARN] No vars file to save ${name} into (${file}); it applies to this run only." >&2
    fi
    typeset -gx "${name}=${value}"
}

# cpcl_ver_ge <a> <b> - status 0 when dotted version a >= b (non-numeric suffixes ignored).
cpcl_ver_ge() {
    local -a a b
    a=(${(s:.:)${1%%[^0-9.]*}}) b=(${(s:.:)${2%%[^0-9.]*}})
    local i x y
    for i in 1 2 3; do
        x="${a[$i]:-0}" y="${b[$i]:-0}"
        [[ "${x}" == <-> ]] || x=0
        [[ "${y}" == <-> ]] || y=0
        (( x > y )) && return 0
        (( x < y )) && return 1
    done
    return 0
}

# cpcl_cp_version <ns> - the running Confluent Platform version (broker image tag).
cpcl_cp_version() {
    local img
    if cf_is_operator_mode; then
        img="$(oc get "${CPCL_KAFKA_RES}" kafka -n "$1" -o jsonpath='{.spec.image.application}' 2>/dev/null || true)"
    else
        img="$(oc get statefulset broker -n "$1" -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || true)"
    fi
    if [[ -z "${img}" || "${img}" == *@* ]]; then
        print -r -- "${CONFLUENT_VERSION:-}"
    else
        print -r -- "${img##*:}"
    fi
}

# cpcl_platform_present <ns> - the broker workload of this mode exists.
cpcl_platform_present() {
    if cf_is_operator_mode; then
        [[ -n "$(oc get "${CPCL_KAFKA_RES}" kafka -n "$1" -o name --ignore-not-found 2>/dev/null)" ]]
    else
        [[ -n "$(oc get statefulset broker -n "$1" -o name --ignore-not-found 2>/dev/null)" ]]
    fi
}

# cpcl_broker_pod - REPLY = "<pod> <container|->" of the first broker.
cpcl_broker_pod() {
    if cf_is_operator_mode; then REPLY="kafka-0 kafka"; else REPLY="broker-0 -"; fi
}

# ------------------------------------------------------------------------------
# Platform re-run: ../1.1_confluent_install.sh dispatches to operator/1.1 in
# operator mode and rolls the brokers when the StatefulSet / CRs changed, the
# same pattern x.4_confluent_add_mds.sh uses. Scripts-mode 1.1 takes no
# arguments (no --dry-run); operator 1.1 takes --dry-run.
# ------------------------------------------------------------------------------
cpcl_rerun_platform() {
    local install="${CPCL_PLATFORM_DIR}/1.1_confluent_install.sh" ns="${PROJECT_CONFLUENT_SERVER:-}"
    [[ -f "${install}" ]] || { print -r -- "[ERROR] Not found: ${install}" >&2; return 1; }
    if [[ "${DRY_RUN:-false}" == true ]]; then
        if cf_is_operator_mode; then
            print -r -- "[INFO] --dry-run: running the platform installer with --dry-run (operator mode)."
            local rc=0
            "${install}" --dry-run || rc=$?
            (( rc == 0 )) || print -r -- "[WARN] The platform installer's dry run exited ${rc} - a real run would stop there (see above)." >&2
        else
            print -r -- "  [DRY-RUN] ${install#${_CP4D_REPO_ROOT}/} (scripts-mode 1.1 has no --dry-run: not run)"
            print -r -- "  [DRY-RUN] oc rollout status statefulset/broker -n ${ns}"
        fi
        return 0
    fi
    "${install}" || return $?
    if ! cf_is_operator_mode; then
        # Operator 1.1 waits for the roll itself; scripts-mode 1.1 applies and returns.
        print -r -- "[INFO] Waiting for the broker rollout to finish..."
        oc rollout status statefulset/broker -n "${ns}" --timeout="${CONFLUENT_ROLLOUT_TIMEOUT:-600s}" \
            || { print -r -- "[WARN] The broker rollout did not complete in time." >&2; return 1; }
    fi
    return 0
}

# ------------------------------------------------------------------------------
# Gateway
# ------------------------------------------------------------------------------
# cpcl_gateway_secret <ns> - secret CONFLUENT_CPC_GATEWAY_LICENSE_SECRET, key
# licenses.txt = cpc_license_key (empty = trial mode). The key reaches a umask
# 077 temp file and oc's --from-file only, never argv or the terminal.
cpcl_gateway_secret() {
    local ns="$1" secret="${CONFLUENT_CPC_GATEWAY_LICENSE_SECRET}" key tmp rc=0
    key="$(cpc_license_key 2>/dev/null || true)"
    if [[ -z "${key}" ]]; then
        # Without a key the renderer leaves GATEWAY_LICENSES out, so no secret is needed.
        print -r -- "[WARN] No CONFLUENT_CPC_LICENSE_KEY / CONFLUENT_LICENSE_KEY: the gateway runs in TRIAL mode (at most 4 routes)." >&2
        return 0
    fi
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] secret/${secret} key licenses.txt ($([[ -n "${key}" ]] && print -r -- set || print -r -- empty))"
        return 0
    fi
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/cpc-gw.XXXXXX")" || return 1
    chmod 700 "${tmp}"
    {
        ( umask 077; print -rn -- "${key}" > "${tmp}/licenses.txt" ) || rc=1
        if (( rc == 0 )); then
            oc create secret generic "${secret}" -n "${ns}" --from-file=licenses.txt="${tmp}/licenses.txt" \
                    --dry-run=client -o yaml \
                | oc label --local -f - "${CPCL_PART_OF_LABEL}" "${CPCL_COMPONENT_LABEL}" -o yaml \
                | oc apply -f - >/dev/null || rc=1
        fi
    } always {
        rm -rf "${tmp}"
    }
    (( rc == 0 )) && print -r -- "[INFO] License secret ${secret} (key licenses.txt) applied."
    return "${rc}"
}

# cpcl_live_json <file> - the renderer's live facts: pull secret present, CFK init image (operator mode).
cpcl_live_json() {
    local ns="${PROJECT_CONFLUENT_SERVER:-}" pull=false init=""
    if [[ -n "${CONFLUENT_PULL_SECRET:-}" && -n "${ns}" ]] \
            && [[ -n "$(oc get secret "${CONFLUENT_PULL_SECRET}" -n "${ns}" -o name --ignore-not-found 2>/dev/null)" ]]; then
        pull=true
    fi
    if cf_is_operator_mode && [[ -n "${ns}" ]]; then
        init="$(oc get "${CPCL_KAFKA_RES}" kafka -n "${ns}" -o jsonpath='{.spec.image.init}' 2>/dev/null || true)"
    fi
    CPCL_INIT="${init}" CPCL_PULL="${pull}" cpcl_python -c '
import json, os, sys
print(json.dumps({"pull_secret_present": os.environ["CPCL_PULL"] == "true",
                  "cfk_init_image": os.environ["CPCL_INIT"] or None}))' > "$1"
}

# cpcl_render <render-gateway|render-tenants> <out-dir> - confluent_cpc.py renders from the
# current shell's CPC values (cpc_input_json exports only the allowed names; key presence only).
cpcl_render() {
    local cmd="$1" out="$2"
    local -a extra=()
    [[ "${cmd}" == render-gateway ]] && extra=(--mode "$(cpcl_mode)")
    mkdir -p "${out}"
    cpcl_live_json "${out}.live.json" || return 1
    cpc_input_json --live "${out}.live.json" > "${out}.input.json" || return 1
    cpc_python "${CPC_PY}" "${cmd}" "${extra[@]}" --out "${out}" < "${out}.input.json" >/dev/null || return 1
    rm -f "${out}.input.json" "${out}.live.json"
}

# cpcl_gateway_wait <ns> - scripts: rollout status of the Deployment; operator:
# the Gateway CR's status.phase RUNNING, polled with [i/n] lines.
cpcl_gateway_wait() {
    local ns="$1" name="${CONFLUENT_CPC_GATEWAY_NAME}" t e=0 phase ready
    t="$(cpcl_seconds "${CONFLUENT_ROLLOUT_TIMEOUT:-600s}")"
    if ! cf_is_operator_mode; then
        print -r -- "[INFO] Waiting for deployment/${name} (timeout ${t}s)..."
        oc rollout status "deployment/${name}" -n "${ns}" --timeout="${t}s"
        return
    fi
    local n=$(( (t + CPCL_POLL_INTERVAL - 1) / CPCL_POLL_INTERVAL + 1 )) i=0
    while true; do
        (( i += 1 ))
        phase="$(oc get "${CPCL_GATEWAY_RES}" "${name}" -n "${ns}" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
        ready="$(oc get "${CPCL_GATEWAY_RES}" "${name}" -n "${ns}" -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)"
        print -r -- "  [${i}/${n}] Gateway/${name}: phase=${phase:-none} ready=${ready:-0}/${CONFLUENT_CPC_GATEWAY_REPLICAS} [${e}s/${t}s]"
        [[ "${(U)phase}" == RUNNING ]] && return 0
        if [[ "${(U)phase}" == (FAILED|ERROR) ]]; then
            print -r -- "[ERROR] Gateway/${name} is ${phase}." >&2
            oc get "${CPCL_GATEWAY_RES}" "${name}" -n "${ns}" \
                -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}' >&2 2>/dev/null || true
            return 1
        fi
        if (( e >= t )); then
            print -r -- "[ERROR] Gateway/${name} not RUNNING after ${t}s." >&2
            oc describe "${CPCL_GATEWAY_RES}" "${name}" -n "${ns}" 2>/dev/null | tail -n 20 >&2 || true
            return 1
        fi
        sleep "${CPCL_POLL_INTERVAL}"
        e=$(( e + CPCL_POLL_INTERVAL ))
    done
}

# cpcl_gateway_apply <ns> - license secret, render, apply, wait.
cpcl_gateway_apply() {
    local ns="$1" tmp rc=0 f
    local -a files
    print -r -- "[INFO] Gateway ${CONFLUENT_CPC_GATEWAY_NAME} ($(cpcl_mode) mode, ${CONFLUENT_CPC_GATEWAY_REPLICAS} replicas, expose ${CONFLUENT_CPC_GATEWAY_EXPOSE})"
    cpcl_gateway_secret "${ns}" || return 1
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/cpc-render.XXXXXX")" || return 1
    {
        cpcl_render render-gateway "${tmp}/gateway" || rc=1
        if (( rc == 0 )); then
            files=("${tmp}"/gateway/*.y(a|)ml(N))
            if (( ! ${#files} )); then
                print -r -- "[ERROR] confluent_cpc.py rendered no gateway files." >&2
                rc=1
            fi
        fi
        if (( rc == 0 )); then
            local k=0
            for f in "${files[@]}"; do
                (( k += 1 ))
                if [[ "${DRY_RUN:-false}" == true ]]; then
                    print -r -- "  [DRY-RUN] [${k}/${#files}] oc apply -n ${ns} -f ${f:t}"
                else
                    print -r -- "  [${k}/${#files}] oc apply -f ${f:t}"
                    oc apply -n "${ns}" -f "${f}" || { rc=1; break; }
                fi
            done
        fi
    } always {
        rm -rf "${tmp}"
    }
    (( rc == 0 )) || return 1
    [[ "${DRY_RUN:-false}" == true ]] && return 0
    cpcl_gateway_wait "${ns}"
}

# cpcl_gateway_present <ns> - any gateway object of this mode exists.
cpcl_gateway_present() {
    local ns="$1" name="${CONFLUENT_CPC_GATEWAY_NAME}"
    if cf_is_operator_mode; then
        [[ -n "$(oc get "${CPCL_GATEWAY_RES}" "${name}" -n "${ns}" -o name --ignore-not-found 2>/dev/null)" ]] && return 0
    fi
    [[ -n "$(oc get deployment,service,configmap -n "${ns}" -l "${CPCL_COMPONENT_LABEL}" -o name 2>/dev/null)" ]]
}

# cpcl_gateway_delete <ns> - the Gateway CR (operator) or the Deployment, Service and
# ConfigMap (scripts, by label), then the license secret.
cpcl_gateway_delete() {
    local ns="$1" name="${CONFLUENT_CPC_GATEWAY_NAME}" secret="${CONFLUENT_CPC_GATEWAY_LICENSE_SECRET}"
    if cf_is_operator_mode; then
        print -r -- "  [1/3] Gateway/${name}"
        cf_dry_run --ignore-errors oc delete "${CPCL_GATEWAY_RES}" "${name}" -n "${ns}" --ignore-not-found --wait=true
    else
        print -r -- "  [1/3] (scripts mode: no Gateway CR)"
    fi
    print -r -- "  [2/3] Deployment, Service, ConfigMap labelled ${CPCL_COMPONENT_LABEL}"
    cf_dry_run --ignore-errors oc delete deployment,service,configmap -n "${ns}" -l "${CPCL_COMPONENT_LABEL}" --ignore-not-found --wait=true
    print -r -- "  [3/3] secret/${secret}"
    cf_dry_run --ignore-errors oc delete secret "${secret}" -n "${ns}" --ignore-not-found
    return 0
}

# cpcl_gateway_status <ns> - prints readiness and the /livez result; status 0 when ready.
cpcl_gateway_status() {
    local ns="$1" name="${CONFLUENT_CPC_GATEWAY_NAME}" port="${CONFLUENT_CPC_GATEWAY_ADMIN_PORT}"
    local ready="" want="" phase="" ok=true rc=0
    if cf_is_operator_mode; then
        phase="$(oc get "${CPCL_GATEWAY_RES}" "${name}" -n "${ns}" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
        if [[ -z "$(oc get "${CPCL_GATEWAY_RES}" "${name}" -n "${ns}" -o name --ignore-not-found 2>/dev/null)" ]]; then
            printf '  %-18s %s\n' "gateway" "MISSING (Gateway CR ${name} not found)"
            return 1
        fi
        printf '  %-18s %s\n' "Gateway CR" "phase=${phase:-none}"
        [[ "${(U)phase}" == RUNNING ]] || ok=false
    fi
    if [[ -z "$(oc get deployment "${name}" -n "${ns}" -o name --ignore-not-found 2>/dev/null)" ]]; then
        printf '  %-18s %s\n' "deployment" "MISSING (deployment ${name} not found)"
        return 1
    fi
    ready="$(oc get deployment "${name}" -n "${ns}" -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)"
    want="$(oc get deployment "${name}" -n "${ns}" -o jsonpath='{.spec.replicas}' 2>/dev/null || true)"
    ready="${ready:-0}" want="${want:-0}"
    if [[ "${ready}" == "${want}" && "${want}" != 0 ]]; then
        printf '  %-18s %s\n' "replicas" "READY (${ready}/${want})"
    else
        printf '  %-18s %s\n' "replicas" "NOT READY (${ready}/${want})"
        ok=false
    fi
    # /livez through the pod itself (no port-forward). The image may ship neither
    # curl nor wget: rc 127 means "no client", and the pod Ready condition is used.
    oc exec "deploy/${name}" -n "${ns}" -- sh -c \
        "if command -v curl >/dev/null 2>&1; then curl -sf -o /dev/null http://localhost:${port}/livez; elif command -v wget >/dev/null 2>&1; then wget -q -O /dev/null http://localhost:${port}/livez; else exit 127; fi" \
        >/dev/null 2>&1 || rc=$?
    if (( rc == 0 )); then
        printf '  %-18s %s\n' "/livez" "OK (http://localhost:${port}/livez inside the pod)"
    elif (( rc == 127 )); then
        local conds
        conds="$(oc get pods -n "${ns}" -l "${CPCL_COMPONENT_LABEL}" \
            -o jsonpath='{range .items[*]}{.status.conditions[?(@.type=="Ready")].status}{" "}{end}' 2>/dev/null || true)"
        [[ -z "${conds}" ]] && conds="$(oc get pods -n "${ns}" -l "app=${name}" \
            -o jsonpath='{range .items[*]}{.status.conditions[?(@.type=="Ready")].status}{" "}{end}' 2>/dev/null || true)"
        if [[ -n "${conds}" && "${conds}" != *False* ]]; then
            printf '  %-18s %s\n' "/livez" "not probed (no curl/wget in the image) - pod Ready condition: True"
        else
            printf '  %-18s %s\n' "/livez" "not probed (no curl/wget in the image) - pod Ready condition: ${conds:-unknown}"
            ok=false
        fi
    else
        printf '  %-18s %s\n' "/livez" "FAILED (exec rc ${rc})"
        ok=false
    fi
    ${ok}
}

# cpcl_gateway_endpoints <ns> - "<internal> <external|->" bootstrap host:port.
cpcl_gateway_endpoints() {
    local ns="$1" name="${CONFLUENT_CPC_GATEWAY_NAME}" port="${CONFLUENT_CPC_GATEWAY_PORT}"
    local internal="" external="" line svc type host np
    if [[ -n "$(oc get service "${name}" -n "${ns}" -o name --ignore-not-found 2>/dev/null)" ]]; then
        internal="${name}.${ns}.svc.cluster.local:${port}"
    fi
    # Every Service of the gateway (by label, or named after it): the first LoadBalancer
    # ingress or NodePort of the bootstrap port is the external endpoint.
    for line in ${(f)"$(oc get services -n "${ns}" \
            -o jsonpath='{range .items[*]}{.metadata.name}{"|"}{.spec.type}{"|"}{.status.loadBalancer.ingress[0].hostname}{.status.loadBalancer.ingress[0].ip}{"|"}{.spec.ports[?(@.port=='"${port}"')].nodePort}{"\n"}{end}' 2>/dev/null || true)"}; do
        svc="${line%%|*}"; line="${line#*|}"; type="${line%%|*}"; line="${line#*|}"; host="${line%%|*}"; np="${line#*|}"
        [[ "${svc}" == "${name}"* ]] || continue
        [[ -z "${internal}" && "${type}" == ClusterIP ]] && internal="${svc}.${ns}.svc.cluster.local:${port}"
        if [[ -z "${external}" && "${type}" == LoadBalancer && -n "${host}" ]]; then external="${host}:${port}"; fi
        if [[ -z "${external}" && "${type}" == NodePort && -n "${np}" ]]; then external="<any node address>:${np}"; fi
    done
    print -r -- "${internal:--} ${external:--}"
}

# ------------------------------------------------------------------------------
# Tenants (LogicalKafkaCluster, operator mode + Multi-Tenancy only)
# ------------------------------------------------------------------------------
# cpcl_lkc_names <ns> - one LogicalKafkaCluster name per line.
cpcl_lkc_names() {
    oc get "${CPCL_LKC_RES}" -n "$1" -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null || true
}

# cpcl_lkc_list <ns> - a table: name, phase, quotas, bootstrap endpoints from status.
cpcl_lkc_list() {
    local ns="$1" json
    json="$(oc get "${CPCL_LKC_RES}" -n "${ns}" -o json 2>/dev/null || true)"
    [[ -n "${json}" ]] || json='{"items": []}'
    print -r -- "${json}" | cpcl_python -c '
import json, sys
try:
    items = json.load(sys.stdin).get("items") or []
except ValueError:
    items = []
if not items:
    print("  (no LogicalKafkaCluster in this namespace)")
    sys.exit(0)

def endpoints(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from endpoints(v, f"{path}.{k}" if path else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from endpoints(v, f"{path}[{i}]")
    elif isinstance(node, str) and any(w in path.lower() for w in ("endpoint", "bootstrap")):
        yield path, node

for it in items:
    meta, spec, status = it.get("metadata", {}), it.get("spec", {}), it.get("status", {}) or {}
    q, lim = spec.get("quotas", {}) or {}, spec.get("limits", {}) or {}
    print("  %-24s phase=%s ingress=%s egress=%s maxPartitions=%s" % (
        meta.get("name", "?"), status.get("phase") or status.get("state") or "-",
        q.get("ingressByteRate", "-"), q.get("egressByteRate", "-"), lim.get("maxPartitions", "-")))
    eps = list(endpoints(status))
    for path, value in eps:
        print("  %-24s   %s: %s" % ("", path, value))
    if not eps:
        print("  %-24s   (no bootstrap endpoint in status yet)" % "")
'
}

# cpcl_lkc_endpoints <ns> - "name=endpoint" per line (first bootstrap-like status value).
cpcl_lkc_endpoints() {
    local json
    json="$(oc get "${CPCL_LKC_RES}" -n "$1" -o json 2>/dev/null || true)"
    [[ -n "${json}" ]] || return 0
    print -r -- "${json}" | cpcl_python -c '
import json, sys
try:
    items = json.load(sys.stdin).get("items") or []
except ValueError:
    items = []
def first(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            r = first(v, f"{path}.{k}")
            if r:
                return r
    elif isinstance(node, list):
        for v in node:
            r = first(v, path)
            if r:
                return r
    elif isinstance(node, str) and ("bootstrap" in path.lower() or "endpoint" in path.lower()):
        return node
    return ""
for it in items:
    print("%s=%s" % (it.get("metadata", {}).get("name", "?"), first(it.get("status") or {}) or "-"))
' 2>/dev/null || true
}

# cpcl_tenants_apply <ns> [<spec>] - render tenants (CONFLUENT_CPC_TENANTS, or the
# one spec given) with confluent_cpc.py render-tenants and apply them.
cpcl_tenants_apply() {
    local ns="$1" spec="${2-${CONFLUENT_CPC_TENANTS:-}}" tmp rc=0 f k=0
    local -a files
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/cpc-tenants.XXXXXX")" || return 1
    {
        CONFLUENT_CPC_TENANTS="${spec}" cpcl_render render-tenants "${tmp}/out" || rc=1
        if (( rc == 0 )); then
            files=("${tmp}"/out/*.y(a|)ml(N))
            (( ${#files} )) || print -r -- "[INFO] No tenants to render."
            for f in "${files[@]}"; do
                (( k += 1 ))
                if [[ "${DRY_RUN:-false}" == true ]]; then
                    print -r -- "  [DRY-RUN] [${k}/${#files}] oc apply -n ${ns} -f ${f:t}"
                else
                    print -r -- "  [${k}/${#files}] oc apply -f ${f:t}"
                    oc apply -n "${ns}" -f "${f}" || { rc=1; break; }
                fi
            done
        fi
    } always {
        rm -rf "${tmp}"
    }
    return "${rc}"
}

# cpcl_lkc_delete_wait <ns> <name>... - delete and wait until gone, [i/n] per tenant.
cpcl_lkc_delete_wait() {
    local ns="$1" name i=0 e t
    shift
    t="$(cpcl_seconds "${CONFLUENT_ROLLOUT_TIMEOUT:-600s}")"
    for name in "$@"; do
        (( i += 1 ))
        print -r -- "  [${i}/$#] deleting LogicalKafkaCluster/${name}"
        if [[ "${DRY_RUN:-false}" == true ]]; then
            print -r -- "  [DRY-RUN] oc delete ${CPCL_LKC_RES} ${name} -n ${ns}"
            continue
        fi
        oc delete "${CPCL_LKC_RES}" "${name}" -n "${ns}" --ignore-not-found --wait=false >/dev/null || return 1
        e=0
        while [[ -n "$(oc get "${CPCL_LKC_RES}" "${name}" -n "${ns}" -o name --ignore-not-found 2>/dev/null)" ]]; do
            if (( e >= t )); then
                print -r -- "[ERROR] LogicalKafkaCluster/${name} still present after ${t}s (finalizer?)." >&2
                return 1
            fi
            print -r -- "  [${i}/$#] ${name}: still terminating [${e}s/${t}s]"
            sleep "${CPCL_POLL_INTERVAL}"
            e=$(( e + CPCL_POLL_INTERVAL ))
        done
        print -r -- "  [${i}/$#] ${name}: gone"
    done
    return 0
}

# cpcl_typed_confirm <expected> <prompt> - the user must type <expected> exactly.
cpcl_typed_confirm() {
    local reply=""
    printf '%s\nType %s to continue: ' "$2" "$1"
    read -r reply || true
    [[ "${reply}" == "$1" ]]
}
