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
# Each takes two settings, from a flag, else cpd_vars.sh / the environment:
#   --<key>-operator-channel CH   <PREFIX>OPERATOR_CHANNEL   Subscription channel
#   --<key>-operator-version V    <PREFIX>OPERATOR_VERSION   CSV version to pin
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
# channel is the one that holds it (stable-<major>.<minor> first). Pins apply to
# new installs: an operator already installed at another CSV is left as it is,
# with a warning - OLM cannot downgrade, and a jump such as RHOAI 2.25 -> 3.x is
# a one-way migration to do by hand.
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
            "--${key}-operator-version V" "${p}_OPERATOR_VERSION - pin this CSV version ('latest': no pin)"
    done
    print -r -- "  A version pin installs exactly that CSV (startingCSV + Manual approval; later upgrades wait"
    print -r -- "  for a manual approval). An operator already installed at another version is left as it is."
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
        if [[ "${arg}" == --* && "${name}" =~ '^--(nfd|gpu|rhoai|service-mesh)-operator-(channel|version)$' ]]; then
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

# Version compare key: a leading "v" is not part of the version.
_POV_JQ_DEFS='def nv: ((. // "") | tostring | ltrimstr("v"));
def matches($v): ((.version | nv) == $v) or ((.name // "") | endswith(".v" + $v) or endswith("." + $v));'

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
