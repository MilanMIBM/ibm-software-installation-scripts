#!/bin/zsh
# =============================================================================
# confluent_gateway_helpers.sh - Confluent Gateway helpers for both flavors
# -----------------------------------------------------------------------------
#   cpc  the Confluent Private Cloud gateway (CONFLUENT_CPC_GATEWAY_*, image
#        cpc-gateway, label app.kubernetes.io/component=cpc-gateway, license
#        cpc_license_key) - promote_instance_to_confluent_private_cloud/
#   cp   the Confluent Gateway on plain Confluent Platform (CONFLUENT_GATEWAY_*,
#        image confluent-gateway, label component=confluent-gateway plus
#        app.kubernetes.io/name=<name>, license CONFLUENT_GATEWAY_LICENSE_KEY
#        else CONFLUENT_LICENSE_KEY) - install_confluent_gateway_addon/
#
#     source "${_CP4D_REPO_ROOT}/src/helpers/confluent_gateway_helpers.sh"
#
# Sourcing defines functions only (and loads confluent_cpc_helpers.sh from the
# same folder when it is not loaded yet): no output, no cluster call. The
# cluster functions need confluent_helpers.sh (cf_is_operator_mode, cf_dry_run).
# The rendering is confluent_cpc.py render-gateway --flavor <flavor>.
# Contract: .claude/plans/confluent-addons-wave2/README.md section 3.
#
#   gw_configured               status 0 when any section-3.1 CONFLUENT_GATEWAY_* var is set
#   gw_enabled                  status 0 when CONFLUENT_GATEWAY_ENABLED is true
#   gw_defaults <flavor>        the defaults for every unset gateway var of <flavor>
#   gw_var <flavor> <FIELD>     stdout: the value of the gateway field (NAME, PORT, ...)
#   gw_license_key <flavor>     stdout: the key the gateway gets (never logged by callers)
#   gw_check_config <flavor>    [ERROR]/[WARN] lines; status 1 on any error
#   gw_secret <flavor> <ns>     license secret (key licenses.txt) from a 0600 temp file
#   gw_render <flavor> <dir>    render the gateway objects into <dir>
#   gw_apply <flavor> <ns>      secret, render, oc apply, wait
#   gw_wait <flavor> <ns>       rollout status (scripts) / Gateway CR phase RUNNING (operator)
#   gw_present <flavor> <ns>    status 0 when any gateway object exists
#   gw_delete <flavor> <ns>     Gateway CR / Deployment, Service, ConfigMap + the license secret
#   gw_status <flavor> <ns>     replicas, CR phase, /livez; status 0 when ready
#   gw_endpoints <flavor> <ns>  stdout: "<internal> <external|->" bootstrap host:port
#   gw_license_mode <flavor> <ns>  stdout: trial | licensed | unknown (from the gateway log)
# GW_TRIAL=true: the cp flavor runs without a license (no secret, no GATEWAY_LICENSES).
# =============================================================================

[[ -n "${_GW_HELPERS_LOADED:-}" ]] && return 0
_GW_HELPERS_LOADED=1

_GW_HELPERS_DIR="${${(%):-%x}:A:h}"
if (( ! ${+functions[cpc_python]} )) && [[ -f "${_GW_HELPERS_DIR}/confluent_cpc_helpers.sh" ]]; then
    source "${_GW_HELPERS_DIR}/confluent_cpc_helpers.sh"
fi

GW_GATEWAY_RES="gateways.platform.confluent.io"
GW_KAFKA_RES="kafkas.platform.confluent.io"
GW_PART_OF_LABEL="app.kubernetes.io/part-of=confluent"

# Per flavor: <var prefix> <component> <default name> <default license secret>
typeset -gA _GW_PREFIX _GW_COMPONENT
_GW_PREFIX=(cpc CONFLUENT_CPC_GATEWAY_ cp CONFLUENT_GATEWAY_)
_GW_COMPONENT=(cpc cpc-gateway cp confluent-gateway)
# Defaults of the fields per flavor (contract section 3.1 / the CPC section 3).
typeset -gA _GW_DEFAULTS
_GW_DEFAULTS=(
    cpc:ENABLED false              cp:ENABLED false
    cpc:NAME confluent-gateway     cp:NAME cp-gateway
    cpc:REPLICAS 3                 cp:REPLICAS 3
    cpc:PORT 19092                 cp:PORT 19092
    cpc:ADMIN_PORT 9190            cp:ADMIN_PORT 9190
    cpc:EXPOSE internal            cp:EXPOSE internal
    cpc:LICENSE_SECRET confluent-gateway-licenses
    cp:LICENSE_SECRET confluent-gateway-cp-licenses
    cpc:CPU_REQUEST 2              cp:CPU_REQUEST 2
    cpc:CPU_LIMIT 4                cp:CPU_LIMIT 4
    cpc:MEM_REQUEST 4Gi            cp:MEM_REQUEST 4Gi
    cpc:MEM_LIMIT 8Gi              cp:MEM_LIMIT 8Gi
)

# _gw_flavor_ok <flavor> - status 0 for cpc | cp, else an [ERROR] line.
_gw_flavor_ok() {
    [[ "${1:-}" == (cpc|cp) ]] && return 0
    print -r -- "[ERROR] gateway flavor must be cpc or cp (got '${1:-}')." >&2
    return 1
}

# The contract's section 3.1 variables. An explicit list (not CONFLUENT_GATEWAY_*): the
# *_DEPLOYED lines 1.3_gateway_get_instance_details.sh writes must not count as configured.
_GW_CP_VARS=(
    CONFLUENT_GATEWAY_ENABLED CONFLUENT_GATEWAY_CHAIN CONFLUENT_GATEWAY_IMAGE CONFLUENT_GATEWAY_LICENSE_KEY
    CONFLUENT_GATEWAY_NAME CONFLUENT_GATEWAY_REPLICAS CONFLUENT_GATEWAY_CPU_REQUEST CONFLUENT_GATEWAY_CPU_LIMIT
    CONFLUENT_GATEWAY_MEM_REQUEST CONFLUENT_GATEWAY_MEM_LIMIT CONFLUENT_GATEWAY_PORT CONFLUENT_GATEWAY_ADMIN_PORT
    CONFLUENT_GATEWAY_EXPOSE CONFLUENT_GATEWAY_LICENSE_SECRET CONFLUENT_GATEWAY_INIT_IMAGE
)

gw_configured() {
    local n
    for n in "${_GW_CP_VARS[@]}"; do
        (( ${(P)+n} )) && return 0
    done
    return 1
}

gw_enabled() {
    setopt localoptions extendedglob
    local v="${CONFLUENT_GATEWAY_ENABLED:-}"
    v="${${v##[[:space:]]#}%%[[:space:]]#}"
    [[ "${(L)v}" == true ]]
}

# gw_var <flavor> <FIELD> - the value (the default when unset or empty).
gw_var() {
    local name="${_GW_PREFIX[$1]:-}$2"
    local v="${(P)name:-}"
    [[ -n "${v}" ]] || v="${_GW_DEFAULTS[$1:$2]:-}"
    print -r -- "${v}"
}

gw_defaults() {
    _gw_flavor_ok "${1:-}" || return 1
    local f="$1" k name
    for k in ${(k)_GW_DEFAULTS}; do
        [[ "${k}" == "${f}:"* && "${k}" != *:ENABLED ]] || continue   # ENABLED stays as configured
        name="${_GW_PREFIX[$f]}${k#${f}:}"
        (( ${(P)+name} )) || typeset -gx "${name}=${_GW_DEFAULTS[$k]}"
    done
    : "${CONFLUENT_ROLLOUT_TIMEOUT:=600s}"
}

# _gw_selector <flavor> - the label selector of the gateway's own objects. cpc keeps the
# component label alone (as before); cp adds the name so a second gateway is never matched.
_gw_selector() {
    if [[ "$1" == cpc ]]; then
        print -r -- "app.kubernetes.io/component=${_GW_COMPONENT[cpc]}"
    else
        print -r -- "app.kubernetes.io/component=${_GW_COMPONENT[cp]},app.kubernetes.io/name=$(gw_var cp NAME)"
    fi
}

# Prints the key for the caller to place; callers never log it.
gw_license_key() {
    setopt localoptions extendedglob
    if [[ "$1" == cpc ]]; then
        cpc_license_key
        return 0
    fi
    [[ "${GW_TRIAL:-false}" == true ]] && return 0
    local k="${CONFLUENT_GATEWAY_LICENSE_KEY:-}"
    k="${${k##[[:space:]]#}%%[[:space:]]#}"
    if [[ -z "${k}" ]]; then
        k="${CONFLUENT_LICENSE_KEY:-}"
        k="${${k##[[:space:]]#}%%[[:space:]]#}"
    fi
    [[ -n "${k}" ]] && print -r -- "${k}"
    return 0
}

# _gw_poll_interval - CPCL_POLL_INTERVAL / CFO_POLL_INTERVAL / 10, a positive integer.
_gw_poll_interval() {
    local v="${CPCL_POLL_INTERVAL:-${CFO_POLL_INTERVAL:-10}}"
    [[ "${v}" == <-> ]] && (( v > 0 )) || v=10
    print -r -- "${v}"
}

# _gw_seconds <600s|10m|600> - whole seconds.
_gw_seconds() {
    local v="${1:-600}"
    case "${v}" in
        <->)   print -r -- "${v}" ;;
        <->s)  print -r -- "${v%s}" ;;
        <->m)  print -r -- $(( ${v%m} * 60 )) ;;
        *)     print -r -- 600 ;;
    esac
}

_gw_mode() { cf_is_operator_mode && print -r -- operator || print -r -- scripts; }

# _gw_with_inputs <flavor> <confluent_cpc.py args...> - cpc: _cpc_with_inputs (unchanged);
# cp: a subshell exporting only the cp allowed inputs that are set, key presence as flags.
_gw_with_inputs() {
    setopt localoptions extendedglob
    local flavor="$1"
    shift
    if [[ "${flavor}" == cpc ]]; then
        _cpc_with_inputs "$@"
        return
    fi
    local names lic=false gw=false k
    names="$(cpc_python "${CPC_PY}" list-inputs --flavor cp)" || return 1
    if [[ "${GW_TRIAL:-false}" != true ]]; then
        k="${CONFLUENT_GATEWAY_LICENSE_KEY:-}"; k="${${k##[[:space:]]#}%%[[:space:]]#}"
        [[ -n "${k}" ]] && { gw=true; lic=true; }
        k="${CONFLUENT_LICENSE_KEY:-}"; k="${${k##[[:space:]]#}%%[[:space:]]#}"
        [[ -n "${k}" ]] && lic=true
    fi
    (
        local n
        for n in ${(f)names}; do
            (( ${(P)+n} )) && export "${n}"
        done
        cpc_python "${CPC_PY}" "$@" --flavor cp --license-present "${lic}" --gateway-license-present "${gw}"
    )
}

gw_check_config() {
    _gw_flavor_ok "${1:-}" || return 1
    if [[ "$1" == cpc ]]; then
        cpc_check_config
        return
    fi
    _gw_with_inputs cp check --from-env
}

# gw_secret <flavor> <ns> - secret <LICENSE_SECRET>, key licenses.txt = gw_license_key (empty =
# trial mode). The key reaches a umask 077 temp file and oc's --from-file only, never argv.
gw_secret() {
    local flavor="$1" ns="$2" secret key tmp rc=0
    secret="$(gw_var "${flavor}" LICENSE_SECRET)"
    key="$(gw_license_key "${flavor}" 2>/dev/null || true)"
    if [[ -z "${key}" ]]; then
        # Without a key the renderer leaves GATEWAY_LICENSES out, so no secret is needed.
        if [[ "${flavor}" == cpc ]]; then
            print -r -- "[WARN] No CONFLUENT_CPC_LICENSE_KEY / CONFLUENT_LICENSE_KEY: the gateway runs in TRIAL mode (at most 4 routes)." >&2
        elif [[ "${GW_TRIAL:-false}" == true ]]; then
            print -r -- "[WARN] --trial: the gateway runs in TRIAL mode (at most 4 routes), no license secret." >&2
        else
            print -r -- "[WARN] No CONFLUENT_GATEWAY_LICENSE_KEY / CONFLUENT_LICENSE_KEY: the gateway runs in TRIAL mode (at most 4 routes)." >&2
        fi
        return 0
    fi
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] secret/${secret} key licenses.txt ($([[ -n "${key}" ]] && print -r -- set || print -r -- empty))"
        return 0
    fi
    local -a labels
    labels=("${GW_PART_OF_LABEL}" ${(s:,:)"$(_gw_selector "${flavor}")"})
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/cpc-gw.XXXXXX")" || return 1
    chmod 700 "${tmp}"
    {
        ( umask 077; print -rn -- "${key}" > "${tmp}/licenses.txt" ) || rc=1
        if (( rc == 0 )); then
            oc create secret generic "${secret}" -n "${ns}" --from-file=licenses.txt="${tmp}/licenses.txt" \
                    --dry-run=client -o yaml \
                | oc label --local -f - "${labels[@]}" -o yaml \
                | oc apply -f - >/dev/null || rc=1
        fi
    } always {
        rm -rf "${tmp}"
    }
    (( rc == 0 )) && print -r -- "[INFO] License secret ${secret} (key licenses.txt) applied."
    return "${rc}"
}

# _gw_live_json <file> - the renderer's live facts: pull secret present, CFK init image (operator mode).
_gw_live_json() {
    local ns="${PROJECT_CONFLUENT_SERVER:-}" pull=false init=""
    if [[ -n "${CONFLUENT_PULL_SECRET:-}" && -n "${ns}" ]] \
            && [[ -n "$(oc get secret "${CONFLUENT_PULL_SECRET}" -n "${ns}" -o name --ignore-not-found 2>/dev/null)" ]]; then
        pull=true
    fi
    if cf_is_operator_mode && [[ -n "${ns}" ]]; then
        init="$(oc get "${GW_KAFKA_RES}" kafka -n "${ns}" -o jsonpath='{.spec.image.init}' 2>/dev/null || true)"
    fi
    GW_INIT="${init}" GW_PULL="${pull}" cpc_python -c '
import json, os, sys
print(json.dumps({"pull_secret_present": os.environ["GW_PULL"] == "true",
                  "cfk_init_image": os.environ["GW_INIT"] or None}))' > "$1"
}

# gw_render <flavor> <out-dir> - confluent_cpc.py render-gateway from the current shell's values.
gw_render() {
    local flavor="$1" out="$2"
    local -a extra=(--mode "$(_gw_mode)")
    [[ "${flavor}" == cp ]] && extra+=(--flavor cp)
    mkdir -p "${out}"
    _gw_live_json "${out}.live.json" || return 1
    _gw_with_inputs "${flavor}" input-from-env --live "${out}.live.json" > "${out}.input.json" || return 1
    cpc_python "${CPC_PY}" render-gateway "${extra[@]}" --out "${out}" < "${out}.input.json" >/dev/null || return 1
    rm -f "${out}.input.json" "${out}.live.json"
}

# gw_wait <flavor> <ns> - scripts: rollout status of the Deployment; operator: the Gateway
# CR's status.phase RUNNING, polled with [i/n] lines.
gw_wait() {
    local flavor="$1" ns="$2" name t e=0 phase ready replicas poll
    name="$(gw_var "${flavor}" NAME)" replicas="$(gw_var "${flavor}" REPLICAS)" poll="$(_gw_poll_interval)"
    t="$(_gw_seconds "${CONFLUENT_ROLLOUT_TIMEOUT:-600s}")"
    if ! cf_is_operator_mode; then
        print -r -- "[INFO] Waiting for deployment/${name} (timeout ${t}s)..."
        oc rollout status "deployment/${name}" -n "${ns}" --timeout="${t}s"
        return
    fi
    local n=$(( (t + poll - 1) / poll + 1 )) i=0
    while true; do
        (( i += 1 ))
        phase="$(oc get "${GW_GATEWAY_RES}" "${name}" -n "${ns}" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
        ready="$(oc get "${GW_GATEWAY_RES}" "${name}" -n "${ns}" -o jsonpath='{.status.readyReplicas}' 2>/dev/null || true)"
        print -r -- "  [${i}/${n}] Gateway/${name}: phase=${phase:-none} ready=${ready:-0}/${replicas} [${e}s/${t}s]"
        [[ "${(U)phase}" == RUNNING ]] && return 0
        if [[ "${(U)phase}" == (FAILED|ERROR) ]]; then
            print -r -- "[ERROR] Gateway/${name} is ${phase}." >&2
            oc get "${GW_GATEWAY_RES}" "${name}" -n "${ns}" \
                -o jsonpath='{range .status.conditions[*]}{.type}={.status} {.reason}: {.message}{"\n"}{end}' >&2 2>/dev/null || true
            return 1
        fi
        if (( e >= t )); then
            print -r -- "[ERROR] Gateway/${name} not RUNNING after ${t}s." >&2
            oc describe "${GW_GATEWAY_RES}" "${name}" -n "${ns}" 2>/dev/null | tail -n 20 >&2 || true
            return 1
        fi
        sleep "${poll}"
        e=$(( e + poll ))
    done
}

# gw_apply <flavor> <ns> - license secret, render, apply, wait.
gw_apply() {
    local flavor="$1" ns="$2" tmp rc=0 f
    local -a files
    _gw_flavor_ok "${flavor}" || return 1
    print -r -- "[INFO] Gateway $(gw_var "${flavor}" NAME) ($(_gw_mode) mode, $(gw_var "${flavor}" REPLICAS) replicas, expose $(gw_var "${flavor}" EXPOSE))"
    gw_secret "${flavor}" "${ns}" || return 1
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/cpc-render.XXXXXX")" || return 1
    {
        gw_render "${flavor}" "${tmp}/gateway" || rc=1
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
    gw_wait "${flavor}" "${ns}"
}

# gw_present <flavor> <ns> - any gateway object of this mode exists.
gw_present() {
    local flavor="$1" ns="$2" name
    name="$(gw_var "${flavor}" NAME)"
    if cf_is_operator_mode; then
        [[ -n "$(oc get "${GW_GATEWAY_RES}" "${name}" -n "${ns}" -o name --ignore-not-found 2>/dev/null)" ]] && return 0
    fi
    [[ -n "$(oc get deployment,service,configmap -n "${ns}" -l "$(_gw_selector "${flavor}")" -o name 2>/dev/null)" ]]
}

# gw_delete <flavor> <ns> - the Gateway CR (operator) or the Deployment, Service and
# ConfigMap (scripts, by label), then the license secret.
gw_delete() {
    local flavor="$1" ns="$2" name secret sel
    name="$(gw_var "${flavor}" NAME)" secret="$(gw_var "${flavor}" LICENSE_SECRET)" sel="$(_gw_selector "${flavor}")"
    if cf_is_operator_mode; then
        print -r -- "  [1/3] Gateway/${name}"
        cf_dry_run --ignore-errors oc delete "${GW_GATEWAY_RES}" "${name}" -n "${ns}" --ignore-not-found --wait=true
    else
        print -r -- "  [1/3] (scripts mode: no Gateway CR)"
    fi
    print -r -- "  [2/3] Deployment, Service, ConfigMap labelled ${sel}"
    cf_dry_run --ignore-errors oc delete deployment,service,configmap -n "${ns}" -l "${sel}" --ignore-not-found --wait=true
    print -r -- "  [3/3] secret/${secret}"
    cf_dry_run --ignore-errors oc delete secret "${secret}" -n "${ns}" --ignore-not-found
    return 0
}

# gw_status <flavor> <ns> - prints readiness and the /livez result; status 0 when ready.
gw_status() {
    local flavor="$1" ns="$2" name port sel
    name="$(gw_var "${flavor}" NAME)" port="$(gw_var "${flavor}" ADMIN_PORT)" sel="$(_gw_selector "${flavor}")"
    local ready="" want="" phase="" ok=true rc=0
    if cf_is_operator_mode; then
        phase="$(oc get "${GW_GATEWAY_RES}" "${name}" -n "${ns}" -o jsonpath='{.status.phase}' 2>/dev/null || true)"
        if [[ -z "$(oc get "${GW_GATEWAY_RES}" "${name}" -n "${ns}" -o name --ignore-not-found 2>/dev/null)" ]]; then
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
        conds="$(oc get pods -n "${ns}" -l "${sel}" \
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

# gw_endpoints <flavor> <ns> - "<internal> <external|->" bootstrap host:port.
gw_endpoints() {
    local flavor="$1" ns="$2" name port
    name="$(gw_var "${flavor}" NAME)" port="$(gw_var "${flavor}" PORT)"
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

# gw_license_mode <flavor> <ns> - trial | licensed | unknown, from the start-up log line
# ("Starting Gateway in trial mode" / "Using GATEWAY_LICENSES"; research docs-tier-gateway.md C).
# Live 1.4.0 (itz-bqahlr 2026-12-16) logs, without a key: "No valid Enterprise license
# found. Applying trial feature limits." (LicenseFeatureResolver).
gw_license_mode() {
    local flavor="$1" ns="$2" name logs
    name="$(gw_var "${flavor}" NAME)"
    logs="$(oc logs "deploy/${name}" -n "${ns}" --tail=-1 2>/dev/null | grep -E 'trial mode|trial feature limits|GATEWAY_LICENSES' | tail -n 5 || true)"
    if [[ "${logs}" == *"trial mode"* || "${logs}" == *"trial feature limits"* ]]; then
        print -r -- trial
    elif [[ "${logs}" == *"GATEWAY_LICENSES"* ]]; then
        print -r -- licensed
    else
        print -r -- unknown
    fi
}
