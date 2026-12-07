#!/bin/zsh
# =============================================================================
# prereq_operator_versions.sh - channel and version overrides for the OLM
# operators 2.2_install_prerequisite_operators installs
# -----------------------------------------------------------------------------
# Operators (key, variable prefix, OLM package):
#   nfd           NFD_           nfd                        2.2.1
#   gpu           GPU_           gpu-operator-certified     2.2.2
#   rhoai         RHOAI_         rhods-operator             2.2.3
#   service-mesh  SERVICE_MESH_  servicemeshoperator(3)     2.2.3 (RHOAI 2.x) / 2.2.3.x
#
# Each takes these settings, from a flag, else cpd_vars.sh / the environment:
#   --<key>-operator-channel CH       <PREFIX>OPERATOR_CHANNEL   Subscription channel
#   --<key>-operator-version V        <PREFIX>OPERATOR_VERSION   CSV version to pin
#   --<key>-operator-upgrade[=MODE]   <PREFIX>OPERATOR_UPGRADE   false | true | force
#   --upgrade-operators[=MODE]        PREREQ_OPERATORS_UPGRADE   the same, for every operator
# (the per-operator setting wins over PREREQ_OPERATORS_UPGRADE; a bare flag = true).
# A flag wins over cpd_vars.sh: the scripts pass the flags on to the scripts they
# run (cpd_vars.sh is sourced again by every script, so an exported value alone
# would be overwritten there).
#
# Defaults: the channel each script resolved before (catalog default; RHOAI: the
# pin in version_catalog.json); no version pin, except RHOAI's
# cpd/rhoai_version_by_release in version_catalog.json. "latest" as the version
# drops a default pin (newest CSV of the channel).
#
# A version pin installs that exact CSV: the Subscription gets startingCSV and
# installPlanApproval Manual, and only the InstallPlan carrying that CSV is
# approved (later upgrades wait for a manual approval). With only a version, the
# channel is the one that holds it (stable-<major>.<minor> first).
#
# An operator already installed at another CSV is left as it is, with a warning -
# unless its upgrade setting is true (or force) and the installed version is older
# than the target (the pin, else the channel's newest CSV). It is then upgraded
# through OLM: the Subscription moves to the channel with Manual approval and the
# InstallPlans are approved one hop at a time, never past the target (pov_upgrade).
# Nothing is ever downgraded or reinstalled. RHOAI 2.x -> 3.x is a one-way
# migration with its own preflight and steps in 2.2.3; "force" lets it go ahead
# past workloads that the migration breaks (ModelMesh, Knative services).
#
# Must be SOURCED (guarded); needs jq, and oc logged in for pov_resolve.
# =============================================================================

[[ -n "${_POV_LOADED:-}" ]] && return 0
_POV_LOADED=1

typeset -gA POV_PREFIX=(nfd NFD gpu GPU rhoai RHOAI service-mesh SERVICE_MESH)
typeset -gA POV_LABEL=(
    nfd           "Node Feature Discovery"
    gpu           "NVIDIA GPU Operator"
    rhoai         "Red Hat OpenShift AI"
    service-mesh  "Red Hat OpenShift Service Mesh"
)
typeset -ga POV_KEYS=(nfd gpu rhoai service-mesh)

# Channel names and versions go into YAML and jq filters: keep them plain.
_pov_valid() {   # <kind> <value>
    case "$1" in
        channel) [[ "$2" =~ '^[A-Za-z0-9][A-Za-z0-9._-]*$' ]] ;;
        version) [[ "$2" =~ '^[A-Za-z0-9][A-Za-z0-9.+_-]*$' ]] ;;
    esac
}

# pov_usage [key...]: the option lines for these operators (default: all).
pov_usage() {
    local -a keys=("$@")
    (( ${#keys} )) || keys=("${POV_KEYS[@]}")
    local key p
    print -r -- "Operator channel / version (a flag wins over cpd_vars.sh and the environment):"
    for key in "${keys[@]}"; do
        p="${POV_PREFIX[$key]}"
        printf '  %-36s%s\n' \
            "--${key}-operator-channel CH" "${p}_OPERATOR_CHANNEL - ${POV_LABEL[$key]} Subscription channel" \
            "--${key}-operator-version V" "${p}_OPERATOR_VERSION - pin this CSV version ('latest': no pin)" \
            "--${key}-operator-upgrade[=MODE]" "${p}_OPERATOR_UPGRADE - upgrade an older install: false|true|force"
    done
    printf '  %-36s%s\n' "--upgrade-operators[=MODE]" "PREREQ_OPERATORS_UPGRADE - the same for every operator"
    print -r -- "  A version pin installs exactly that CSV (startingCSV + Manual approval; later upgrades wait"
    print -r -- "  for a manual approval). An operator already installed at an older version is upgraded through"
    print -r -- "  OLM only when its upgrade setting is true or force (default false: left as it is); never downgraded."
}

# pov_parse_args <args...>
# Takes the --<key>-operator-(channel|version) options out of the arguments
# ('_' reads as '-', "--opt value" or "--opt=value"), exports their variables,
# and leaves the other arguments in reply. POV_ARGS holds the taken options as
# --opt=value, to pass on to the scripts run from here. Returns 2 on a bad value.
pov_parse_args() {
    typeset -ga reply=() POV_ARGS=()
    local arg name val key kind var
    while (( $# )); do
        arg="$1"
        if [[ "${arg}" == --?*=* ]]; then
            name="${${arg%%=*}//_/-}" val="${arg#*=}"
        else
            name="${arg//_/-}" val=""
        fi
        if [[ "${arg}" == --* && "${name}" =~ '^--((nfd|gpu|rhoai|service-mesh)-operator-upgrade|upgrade-operators)$' ]]; then
            # A switch: bare = true, else --opt=false|true|force (no separate value).
            [[ "${arg}" == *=* ]] || val=true
            if ! _pov_upgrade_value "${val}" >/dev/null; then
                echo "[ERROR] ${name}: '${val}' must be false, true or force" >&2
                return 2
            fi
            if [[ "${name}" == --upgrade-operators ]]; then
                var=PREREQ_OPERATORS_UPGRADE
            else
                var="${POV_PREFIX[${match[2]}]}_OPERATOR_UPGRADE"
            fi
            export "${var}=${val}"
            POV_ARGS+=("${name}=${val}")
        elif [[ "${arg}" == --* && "${name}" =~ '^--(nfd|gpu|rhoai|service-mesh)-operator-(channel|version)$' ]]; then
            key="${match[1]}" kind="${match[2]}"
            if [[ "${arg}" != *=* ]]; then
                if (( $# < 2 )) || [[ "$2" == --* ]]; then
                    echo "[ERROR] ${arg} needs a value" >&2
                    return 2
                fi
                val="$2"
                shift
            fi
            if ! _pov_valid "${kind}" "${val}"; then
                echo "[ERROR] ${name}: '${val}' is not a valid ${kind}" >&2
                return 2
            fi
            var="${POV_PREFIX[$key]}_OPERATOR_${(U)kind}"
            export "${var}=${val}"
            POV_ARGS+=("${name}=${val}")
        else
            reply+=("${arg}")
        fi
        shift
    done
    return 0
}

# pov_script_args <usage line> <key...> -- <args...>
# For a 2.2.x script: takes its operator options, prints --help, rejects
# anything else. Exits the script on --help (0) or a bad argument (2).
pov_script_args() {
    local usage="$1"
    shift
    local -a keys=()
    while (( $# )) && [[ "$1" != -- ]]; do keys+=("$1"); shift; done
    [[ "${1:-}" == -- ]] && shift
    pov_parse_args "$@" || exit 2
    local a
    for a in "${reply[@]}"; do
        case "${a}" in
            -h|--help)
                print -r -- "Usage: ${ZSH_ARGZERO:t} [options]"
                print -r -- "${usage}"
                pov_usage "${keys[@]}"
                exit 0 ;;
            *)
                echo "[ERROR] Unknown argument: ${a} (see --help)" >&2
                exit 2 ;;
        esac
    done
}

# _pov_upgrade_value <value>: the upgrade mode it means (false|true|force), or fails.
_pov_upgrade_value() {
    case "${1:l}" in
        ""|false|no|0) print -r -- false ;;
        true|yes|1)    print -r -- true ;;
        force)         print -r -- force ;;
        *)             return 1 ;;
    esac
}

# Version compare key: a leading "v" is not part of the version.
_POV_JQ_DEFS='def nv: ((. // "") | tostring | ltrimstr("v"));
def matches($v): if (.version | nv) != "" then (.version | nv) == $v
                 else ((.name // "") | endswith(".v" + $v) or endswith("." + $v)) end;'

# pov_resolve <key> <package> <default version | ""> -- <default channel command...>
# Sets POV_CHANNEL, POV_VERSION (empty: no pin), POV_CSV (the pinned CSV name),
# POV_TARGET_VERSION (the pin, else the channel's newest CSV version, else
# empty) and POV_PIN_EXPLICIT. The default channel command runs only when no
# channel is set and no explicit version names one. Returns 1 when an explicit
# setting cannot be met (unknown channel, version not in the channel); a default
# version pin the catalog cannot meet is dropped with a warning instead.
pov_resolve() {
    local key="$1" pkg="$2" def_ver="$3"
    shift 3
    [[ "${1:-}" == -- ]] && shift
    local prefix="${POV_PREFIX[$key]}"
    local cvar="${prefix}_OPERATOR_CHANNEL" vvar="${prefix}_OPERATOR_VERSION"
    local u_ch="${(P)cvar:-}" u_ver="${(P)vvar:-}"
    local ver="" explicit=false ch="" ch_src="" pm="" csv="" head="" out
    typeset -g POV_CHANNEL="" POV_VERSION="" POV_CSV="" POV_TARGET_VERSION="" POV_PIN_EXPLICIT=false

    if [[ -n "${u_ch}" ]] && ! _pov_valid channel "${u_ch}"; then
        echo "[ERROR] ${cvar}='${u_ch}' is not a valid channel name." >&2
        return 1
    fi
    case "${u_ver}" in
        latest|none) ver="" ;;
        "")          ver="${def_ver#v}" ;;
        *)
            if ! _pov_valid version "${u_ver}"; then
                echo "[ERROR] ${vvar}='${u_ver}' is not a valid version." >&2
                return 1
            fi
            ver="${u_ver#v}" explicit=true ;;
    esac

    pm="$(oc get packagemanifest "${pkg}" -n openshift-marketplace -o json 2>/dev/null)" || pm=""

    # --- channel ---
    if [[ -n "${u_ch}" ]]; then
        if [[ -n "${pm}" ]] && ! jq -e --arg c "${u_ch}" 'any(.status.channels[]?; .name == $c)' <<< "${pm}" >/dev/null; then
            echo "[ERROR] ${pkg}: the catalog has no channel ${u_ch} (${cvar}); it has: $(jq -r '[.status.channels[]?.name] | join(" ")' <<< "${pm}")" >&2
            return 1
        fi
        ch="${u_ch}" ch_src="${cvar}"
    elif ${explicit} && [[ -n "${pm}" ]]; then
        ch="$(jq -r --arg v "${ver}" "${_POV_JQ_DEFS}"'
            . as $root
            | [.status.channels[]? | select(any(.entries[]?; matches($v))) | .name] as $cs
            | ("stable-" + ($v | split(".")[0:2] | join("."))) as $mm
            | if ($cs | index($mm)) then $mm
              elif ($cs | index($root.status.defaultChannel)) then $root.status.defaultChannel
              elif ([$cs[] | select(startswith("stable"))] | length) > 0 then [$cs[] | select(startswith("stable"))][0]
              else ($cs[0] // empty) end' <<< "${pm}")"
        if [[ -z "${ch}" ]]; then
            echo "[ERROR] ${pkg}: no channel of the catalog holds version ${ver} (${vvar})." >&2
            echo "[ERROR] Newest versions on offer: $(jq -r "${_POV_JQ_DEFS}"' [.status.channels[]?.entries[]?.version | nv] | unique | .[]' <<< "${pm}" | sort -V | tail -15 | tr '\n' ' ')" >&2
            return 1
        fi
        ch_src="the channel holding ${ver}"
    else
        out="$("$@")" || out=""
        ch="${out}" ch_src="default"
    fi
    if [[ -z "${ch}" ]]; then
        echo "[ERROR] ${pkg}: could not resolve a Subscription channel (set ${cvar})." >&2
        return 1
    fi

    # --- version pin -> CSV ---
    if [[ -n "${ver}" ]]; then
        if [[ -z "${pm}" ]]; then
            if ${explicit}; then
                echo "[ERROR] ${pkg}: cannot read its PackageManifest to find the CSV for version ${ver} (${vvar})." >&2
                return 1
            fi
            echo "[WARN] ${pkg}: cannot read its PackageManifest; installing the newest CSV of ${ch} instead of the default ${ver}." >&2
            ver=""
        else
            csv="$(jq -r --arg c "${ch}" --arg v "${ver}" "${_POV_JQ_DEFS}"'
                first(.status.channels[]? | select(.name == $c) | .entries[]? | select(matches($v)) | .name) // empty' <<< "${pm}")"
            if [[ -z "${csv}" ]]; then
                local offered
                offered="$(jq -r --arg c "${ch}" "${_POV_JQ_DEFS}"' [.status.channels[]? | select(.name == $c) | .entries[]?.version | nv] | join(" ")' <<< "${pm}")"
                if ${explicit}; then
                    echo "[ERROR] ${pkg}: channel ${ch} has no version ${ver} (${vvar}); it has: ${offered:-none listed}" >&2
                    return 1
                fi
                echo "[WARN] ${pkg}: channel ${ch} has no version ${ver} (the default pin); installing its newest CSV instead." >&2
                ver=""
            fi
        fi
    fi

    if [[ -n "${pm}" ]]; then
        head="$(jq -r --arg c "${ch}" "${_POV_JQ_DEFS}"'
            first(.status.channels[]? | select(.name == $c) | (.currentCSVDesc.version // empty) | nv) // empty' <<< "${pm}")"
    fi

    POV_CHANNEL="${ch}" POV_VERSION="${ver}" POV_CSV="${csv}" POV_PIN_EXPLICIT="${explicit}"
    POV_TARGET_VERSION="${ver:-${head}}"
    local pin_desc="newest CSV of the channel"
    if [[ -n "${csv}" ]]; then
        pin_desc="version ${ver} -> ${csv} ($(${explicit} && print -r -- "${vvar}" || print -r -- "default pin"))"
    fi
    echo "[INFO] ${pkg}: channel ${ch} (${ch_src}), ${pin_desc}" >&2
    return 0
}

# pov_installed_csv <namespace> <csv-name-prefix>: the name of the operator's CSV
# in the namespace (prefix as in cp4d_csv_phase), or nothing.
pov_installed_csv() {
    oc get clusterserviceversions.operators.coreos.com -n "$1" --no-headers 2>/dev/null \
        | CP4D_CSV_PREFIX="$2" awk '$1 ~ ("^" ENVIRON["CP4D_CSV_PREFIX"]) {print $1; exit}' || true
}

# pov_pin_conflict <namespace> <csv-name-prefix> <label>
# True (0) when a version is pinned and the operator is already installed at
# another CSV: says so, and the caller leaves the Subscription as it is.
pov_pin_conflict() {
    [[ -n "${POV_CSV:-}" ]] || return 1
    local installed
    installed="$(pov_installed_csv "$1" "$2")"
    [[ -n "${installed}" && "${installed}" != "${POV_CSV}" ]] || return 1
    echo "[WARN] $3 is installed at ${installed}; the pinned version is ${POV_CSV}." >&2
    echo "[WARN] Pins apply to new installs: leaving its Subscription as it is (upgrade or migrate it by hand if needed)." >&2
    return 0
}

# pov_subscription_lines [default approval]: extra Subscription spec lines (two-space
# indent) for the pin - installPlanApproval Manual + startingCSV - or, without a
# pin, the caller's own approval line when one is given.
pov_subscription_lines() {
    if [[ -n "${POV_CSV:-}" ]]; then
        print -r -- "  installPlanApproval: Manual"
        print -r -- "  startingCSV: \"${POV_CSV}\""
    elif [[ -n "${1:-}" ]]; then
        print -r -- "  installPlanApproval: $1"
    fi
}

# pov_approve_installplan <namespace> <csv> [timeout-seconds]
# Wait for the InstallPlan that carries <csv> and approve it (no-op when it is
# approved already). Plans for other CSVs - upgrades past a pin - stay pending.
pov_approve_installplan() {
    local ns="$1" csv="$2" timeout="${3:-300}" elapsed=0 line
    while true; do
        line="$(oc get installplans.operators.coreos.com -n "${ns}" -o json 2>/dev/null \
            | jq -r --arg c "${csv}" 'first(.items[]? | select((.spec.clusterServiceVersionNames // []) | index($c))
                                       | "\(.metadata.name) \(.spec.approved)") // empty' 2>/dev/null || true)"
        if [[ -n "${line}" ]]; then
            if [[ "${line##* }" != "true" ]]; then
                echo "[INFO] Approving InstallPlan ${line%% *} for ${csv}"
                oc patch installplans.operators.coreos.com "${line%% *}" -n "${ns}" \
                    --type merge --patch '{"spec":{"approved":true}}' >/dev/null
            fi
            return 0
        fi
        if (( elapsed >= timeout )); then
            echo "[ERROR] No InstallPlan for ${csv} in ${ns} after ${timeout}s." >&2
            oc get subscriptions.operators.coreos.com,installplans.operators.coreos.com -n "${ns}" >&2 || true
            return 1
        fi
        sleep 10
        (( elapsed += 10 ))
        echo "  [${elapsed}s] waiting for the InstallPlan of ${csv}..."
    done
}

# pov_pin_done <namespace> <csv-name-prefix> <label> <csv phase>
# With a version pin: true (0) when the script has nothing to do - the operator
# is Succeeded at the pinned CSV, or installed at another CSV (left as it is).
pov_pin_done() {
    [[ -n "${POV_CSV:-}" ]] || return 1
    pov_pin_conflict "$1" "$2" "$3" && return 0
    if [[ "$4" == "Succeeded" ]]; then
        echo "[INFO] $3 already installed at ${POV_CSV}, skipping."
        return 0
    fi
    return 1
}

# =============================================================================
# Upgrades of an older install (<PREFIX>_OPERATOR_UPGRADE / PREREQ_OPERATORS_UPGRADE)
# =============================================================================
autoload -Uz is-at-least

# _pov_ver_lt <a> <b>: true when version a is older than b.
_pov_ver_lt() {
    [[ "${1#v}" != "${2#v}" ]] && ! is-at-least "${2#v}" "${1#v}"
}

# pov_upgrade_mode <key>: false | true | force (per-operator setting, else the global one).
pov_upgrade_mode() {
    local var="${POV_PREFIX[$1]}_OPERATOR_UPGRADE" mode
    if ! mode="$(_pov_upgrade_value "${(P)var:-${PREREQ_OPERATORS_UPGRADE:-}}")"; then
        echo "[ERROR] ${var} / PREREQ_OPERATORS_UPGRADE must be false, true or force (got '${(P)var:-${PREREQ_OPERATORS_UPGRADE:-}}')." >&2
        return 1
    fi
    print -r -- "${mode}"
}

# pov_upgrade_check <key> <namespace> <csv-name-prefix> <label>
# After pov_resolve. True (0) when the operator is installed at a version older
# than POV_TARGET_VERSION and its upgrade setting allows the upgrade; sets
# POV_UPGRADE_MODE, POV_INSTALLED_CSV and POV_INSTALLED_VERSION. False (1) when
# there is nothing to upgrade, or the setting is off (it then says how to turn it on).
pov_upgrade_check() {
    local key="$1" ns="$2" prefix="$3" label="$4" mode
    mode="$(pov_upgrade_mode "${key}")" || exit 1
    typeset -g POV_UPGRADE_MODE="${mode}" POV_INSTALLED_CSV="" POV_INSTALLED_VERSION=""
    [[ -n "${POV_TARGET_VERSION:-}" ]] || return 1
    POV_INSTALLED_CSV="$(pov_installed_csv "${ns}" "${prefix}")"
    [[ -n "${POV_INSTALLED_CSV}" ]] || return 1
    POV_INSTALLED_VERSION="$(oc get clusterserviceversions.operators.coreos.com -n "${ns}" "${POV_INSTALLED_CSV}" \
        -o jsonpath='{.spec.version}' 2>/dev/null || true)"
    POV_INSTALLED_VERSION="${POV_INSTALLED_VERSION#v}"
    [[ -n "${POV_INSTALLED_VERSION}" ]] || return 1
    _pov_ver_lt "${POV_INSTALLED_VERSION}" "${POV_TARGET_VERSION}" || return 1
    if [[ "${mode}" == false ]]; then
        echo "[INFO] ${label} ${POV_INSTALLED_VERSION} is older than ${POV_TARGET_VERSION}: left as it is." \
             "To upgrade it, set ${POV_PREFIX[$key]}_OPERATOR_UPGRADE=true (or --${key}-operator-upgrade)."
        return 1
    fi
    echo "[INFO] ${label}: upgrading ${POV_INSTALLED_VERSION} -> ${POV_TARGET_VERSION} (upgrade=${mode})."
    return 0
}

# pov_subscription_for <namespace> <package>: the name of the Subscription for
# <package> in the namespace (whatever it is called), or nothing.
pov_subscription_for() {
    oc get subscriptions.operators.coreos.com -n "$1" -o json 2>/dev/null \
        | jq -r --arg p "$2" 'first(.items[]? | select(.spec.name == $p) | .metadata.name) // empty' 2>/dev/null || true
}

# _pov_csv_version_in_catalog <package> <csv>: the CSV's version from the PackageManifest
# (else the part of its name after the package).
_pov_csv_version_in_catalog() {
    local v
    v="$(oc get packagemanifest "$1" -n openshift-marketplace -o json 2>/dev/null \
        | jq -r --arg c "$2" 'first(.status.channels[]?.entries[]? | select(.name == $c) | .version) // empty' 2>/dev/null || true)"
    [[ -n "${v}" ]] || v="${${2#$1.}#v}"
    print -r -- "${v#v}"
}

# pov_upgrade <namespace> <package> <channel> <target version | ""> <keep Manual: true|false> [timeout s]
# Upgrade an installed operator through OLM: point its Subscription at <channel>
# with Manual approval, then approve the InstallPlans one hop at a time until the
# installed CSV is at <target> (empty: the channel's newest). A hop that would go
# past <target> is not approved: it fails, naming the version OLM offers. Fails too
# when OLM finds no upgrade path, or a CSV fails. The approval goes back to
# Automatic afterwards unless <keep Manual> is true (pins and Manual installs).
pov_upgrade() {
    local ns="$1" pkg="$2" channel="$3" target="${4#v}" keep_manual="$5" timeout="${6:-1800}"
    local sub json installed current state plan ver phase resolution approval_before
    local -i elapsed=0 idle=0 interval=10
    sub="$(pov_subscription_for "${ns}" "${pkg}")"
    if [[ -z "${sub}" ]]; then
        echo "[ERROR] ${pkg}: no Subscription in ${ns} to upgrade through." >&2
        return 1
    fi
    approval_before="$(oc get subscriptions.operators.coreos.com "${sub}" -n "${ns}" -o jsonpath='{.spec.installPlanApproval}' 2>/dev/null || true)"
    echo "[INFO] ${pkg}: Subscription ${sub} -> channel ${channel}, Manual approval; upgrading to ${target:-the newest CSV of ${channel}}..."
    oc patch subscriptions.operators.coreos.com "${sub}" -n "${ns}" --type merge \
        -p "{\"spec\":{\"channel\":\"${channel}\",\"installPlanApproval\":\"Manual\"}}" >/dev/null || return 1

    while true; do
        json="$(oc get subscriptions.operators.coreos.com "${sub}" -n "${ns}" -o json 2>/dev/null || true)"
        installed="$(jq -r '.status.installedCSV // empty' <<< "${json}" 2>/dev/null || true)"
        current="$(jq -r '.status.currentCSV // empty' <<< "${json}" 2>/dev/null || true)"
        state="$(jq -r '.status.state // empty' <<< "${json}" 2>/dev/null || true)"
        plan="$(jq -r '.status.installPlanRef.name // empty' <<< "${json}" 2>/dev/null || true)"
        resolution="$(jq -r 'first(.status.conditions[]? | select(.type == "ResolutionFailed" and .status == "True") | .message) // empty' <<< "${json}" 2>/dev/null || true)"
        ver=""
        [[ -n "${installed}" ]] && ver="$(oc get clusterserviceversions.operators.coreos.com -n "${ns}" "${installed}" -o jsonpath='{.spec.version}' 2>/dev/null || true)"
        ver="${ver#v}"
        phase=""
        [[ -n "${installed}" ]] && phase="$(oc get clusterserviceversions.operators.coreos.com -n "${ns}" "${installed}" -o jsonpath='{.status.phase}' 2>/dev/null || true)"

        if [[ -n "${current}" && "${current}" != "${installed}" && -n "${plan}" ]]; then
            # OLM offers the next hop.
            local next_ver approved
            next_ver="$(_pov_csv_version_in_catalog "${pkg}" "${current}")"
            if [[ -n "${target}" ]] && _pov_ver_lt "${target}" "${next_ver}"; then
                echo "[ERROR] ${pkg}: the next upgrade step OLM offers is ${current} (${next_ver}), past the target ${target}." >&2
                echo "[ERROR] Not approved. Pin ${next_ver} (or 'latest') to take it; ${installed} keeps running." >&2
                return 1
            fi
            approved="$(oc get installplans.operators.coreos.com "${plan}" -n "${ns}" -o jsonpath='{.spec.approved}' 2>/dev/null || true)"
            if [[ "${approved}" != "true" ]]; then
                echo "[INFO] ${pkg}: approving InstallPlan ${plan} (${installed:-none} -> ${current})"
                oc patch installplans.operators.coreos.com "${plan}" -n "${ns}" --type merge \
                    -p '{"spec":{"approved":true}}' >/dev/null || return 1
            fi
            idle=0
        elif [[ "${phase}" == "Failed" ]]; then
            echo "[ERROR] ${pkg}: CSV ${installed} entered phase Failed during the upgrade." >&2
            return 1
        elif [[ "${phase}" == "Succeeded" && -n "${target}" && "${ver}" == "${target}" ]]; then
            break
        elif [[ "${phase}" == "Succeeded" && -z "${target}" && "${state}" == "AtLatestKnown" && "${current}" == "${installed}" ]]; then
            idle+=1
            # AtLatestKnown can be stale for a moment right after the channel change.
            (( idle >= 3 )) && break
        elif [[ "${state}" == "AtLatestKnown" && "${current}" == "${installed}" ]] || [[ -n "${resolution}" ]]; then
            idle+=1
            if (( idle >= 6 )); then
                echo "[ERROR] ${pkg}: OLM offers no upgrade from ${installed:-?} (${ver:-?}) towards ${target:-the head} on channel ${channel}." >&2
                [[ -n "${resolution}" ]] && echo "[ERROR] OLM: ${resolution}" >&2
                return 1
            fi
        fi

        if (( elapsed >= timeout )); then
            echo "[ERROR] ${pkg}: upgrade did not finish within ${timeout}s (installed: ${installed:-?}, offered: ${current:-?})." >&2
            oc get subscriptions.operators.coreos.com,installplans.operators.coreos.com -n "${ns}" >&2 || true
            return 1
        fi
        sleep "${interval}"
        (( elapsed += interval ))
        echo "  [${elapsed}s] ${pkg}: installed ${installed:-?} (${phase:-?}), OLM offers ${current:-?}"
    done

    echo "[INFO] ${pkg}: upgraded to ${installed} (${ver})."
    if [[ "${keep_manual}" != "true" && "${approval_before:-Automatic}" == "Automatic" ]]; then
        oc patch subscriptions.operators.coreos.com "${sub}" -n "${ns}" --type merge \
            -p '{"spec":{"installPlanApproval":"Automatic"}}' >/dev/null || true
    fi
    return 0
}
