#!/bin/zsh
# =============================================================================
# confluent_cli_job.sh - run the Confluent CLI inside the cluster as a Job
# -----------------------------------------------------------------------------
# Contract: .claude/plans/confluent-addons-wave2/README.md section 4.2.
#
#     source "${_CP4D_REPO_ROOT}/src/helpers/confluent_cli_job.sh"
#     ccj_run "${PROJECT_CONFLUENT_FLINK}" --name pool-list \
#         --command "confluent flink compute-pool list --environment cp-env -o json"
#
# Sourcing defines functions only: no output, no cluster call, no other file
# sourced. The public functions keep the caller's REPLY untouched.
#
#   ccj_run <ns> --name N (--command "confluent ..." | --script FILE)
#           [--file PATH]... [--env K=V | --env K=secret:<secret>/<key>]...
#           [--image IMG] [--cmf-url URL] [--timeout S] [--keep] [--dry-run]
#       Renders ConfigMap <N>-files (run.sh = the command or the script, plus
#       every --file under its base name; mounted read-only at /work, the
#       working directory) and a batch/v1 Job <N> (image catalog
#       confluent/cli_image, command ["/bin/sh","-c"], env HOME=/tmp and
#       CONFLUENT_CMF_URL), applies them, waits for complete/failed, prints the
#       pod log and returns the container's exit status (1 on timeout or a pod
#       that never started). Job + ConfigMap are deleted afterwards unless
#       --keep. --dry-run prints the manifest and changes nothing (no cluster
#       call at all). Secrets reach the Job only as secretKeyRef
#       (--env K=secret:<name>/<key>); nothing secret is written to disk.
#   ccj_render <ns> <same options>   stdout: the manifest (a v1 List, JSON); no cluster call
#   ccj_cmf_url <ns>                 stdout: the in-cluster CMF URL the Job gets
#   ccj_image                        stdout: CONFLUENT_CLI_IMAGE, else catalog confluent/cli_image
#
# Job shape (restricted-v2 compatible): no runAsUser, runAsNonRoot,
# allowPrivilegeEscalation false, capabilities drop ALL, seccomp RuntimeDefault,
# backoffLimit 0, ttlSecondsAfterFinished 3600, activeDeadlineSeconds = timeout,
# automountServiceAccountToken false, pull secret CONFLUENT_PULL_SECRET when it
# exists in <ns>. Labels app.kubernetes.io/part-of=confluent,
# confluent.ibm-scripts/addon=cli-job (a Job without them is never replaced).
#
# Optional settings (none needs to be in confluent_vars.sh):
#   CONFLUENT_CLI_IMAGE       image override (default: catalog confluent/cli_image)
#   CCJ_POLL_INTERVAL         seconds between status polls (default 3)
# =============================================================================

[[ -n "${_CCJ_HELPERS_LOADED:-}" ]] && return 0
_CCJ_HELPERS_LOADED=1

_CCJ_DIR="${${(%):-%x}:A:h}"
CCJ_ADDON_LABEL="cli-job"
CCJ_MAX_FILES_BYTES=900000     # ConfigMaps are capped at 1 MiB in total

# _ccj_python <args...> - the repo venv's python, isolated (-I).
_ccj_python() {
    local venv="${_CCJ_DIR:h:h}/.venv/bin/python"
    if [[ -x "${venv}" ]]; then
        "${venv}" -I "$@"
    else
        python3 -I "$@"
    fi
}

ccj_image() {
    if [[ -n "${CONFLUENT_CLI_IMAGE:-}" ]]; then
        print -r -- "${CONFLUENT_CLI_IMAGE}"
        return 0
    fi
    _ccj_python "${_CCJ_DIR}/version_catalog.py" get confluent/cli_image 2>/dev/null \
        || print -r -- "confluentinc/confluent-cli:4.84.0"
}

ccj_cmf_url() {   # <ns>
    local flink_ns="${PROJECT_CONFLUENT_FLINK:-${1:-}}"
    print -r -- "http://${FLINK_CMF_SERVICE:-cmf-service}.${flink_ns}.svc.cluster.local:${FLINK_CMF_PORT:-80}"
}

# _ccj_parse <ns> <options...> - fills the _ccj_* variables of the caller
# (declared local there). Status 1 with an [ERROR] line on bad input.
_ccj_parse() {
    setopt localoptions extendedglob
    _ccj_ns="${1:-}"
    shift || true
    _ccj_name="" _ccj_command="" _ccj_script="" _ccj_image="" _ccj_cmf_url="" _ccj_timeout=600
    _ccj_keep=false _ccj_dry=false _ccj_pull=""
    _ccj_files=() _ccj_envs=()
    local opt
    while (( $# > 0 )); do
        opt="$1"
        case "${opt}" in
            --keep)    _ccj_keep=true; shift; continue ;;
            --dry-run) _ccj_dry=true; shift; continue ;;
            --name|--command|--script|--file|--env|--image|--cmf-url|--timeout|--pull-secret)
                if (( $# < 2 )); then
                    print -r -- "[ERROR] ccj: ${opt} requires a value." >&2; return 1
                fi ;;
            *) print -r -- "[ERROR] ccj: unknown option '${opt}'." >&2; return 1 ;;
        esac
        case "${opt}" in
            --name)        _ccj_name="$2" ;;
            --command)     _ccj_command="$2" ;;
            --script)      _ccj_script="$2" ;;
            --file)        _ccj_files+=("$2") ;;
            --env)         _ccj_envs+=("$2") ;;
            --image)       _ccj_image="$2" ;;
            --cmf-url)     _ccj_cmf_url="$2" ;;
            --timeout)     _ccj_timeout="$2" ;;
            --pull-secret) _ccj_pull="$2" ;;
        esac
        shift 2
    done
    if [[ -z "${_ccj_ns}" ]]; then
        print -r -- "[ERROR] ccj: no namespace given." >&2; return 1
    fi
    if [[ -z "${_ccj_name}" || "${_ccj_name}" != [a-z0-9]([-a-z0-9]#[a-z0-9])# || ${#_ccj_name} -gt 52 ]]; then
        print -r -- "[ERROR] ccj: --name '${_ccj_name}' must be a lowercase DNS label of at most 52 characters." >&2
        return 1
    fi
    if [[ -n "${_ccj_command}" && -n "${_ccj_script}" ]] || [[ -z "${_ccj_command}${_ccj_script}" ]]; then
        print -r -- "[ERROR] ccj: give exactly one of --command or --script." >&2; return 1
    fi
    if [[ -n "${_ccj_script}" && ! -r "${_ccj_script}" ]]; then
        print -r -- "[ERROR] ccj: script '${_ccj_script}' is not readable." >&2; return 1
    fi
    if [[ "${_ccj_timeout}" != <1-> ]]; then
        print -r -- "[ERROR] ccj: --timeout '${_ccj_timeout}' must be a positive number of seconds." >&2; return 1
    fi
    local f e
    for f in "${_ccj_files[@]}"; do
        [[ -n "${f}" && -r "${f}" && -f "${f}" ]] || { print -r -- "[ERROR] ccj: --file '${f}' is not a readable file." >&2; return 1; }
    done
    for e in "${_ccj_envs[@]}"; do
        if [[ "${e}" != [A-Za-z_][A-Za-z0-9_]#=* ]]; then
            print -r -- "[ERROR] ccj: --env '${e%%=*}' must look like NAME=value or NAME=secret:<secret>/<key>." >&2
            return 1
        fi
        if [[ "${e#*=}" == secret:* && "${e#*=secret:}" != [a-z0-9]([-.a-z0-9]#[a-z0-9])#/[-._A-Za-z0-9]## ]]; then
            print -r -- "[ERROR] ccj: --env ${e%%=*}: secret reference must be secret:<secret-name>/<key>." >&2
            return 1
        fi
    done
    [[ -n "${_ccj_image}" ]] || _ccj_image="$(ccj_image)"
    [[ -n "${_ccj_cmf_url}" ]] || _ccj_cmf_url="$(ccj_cmf_url "${_ccj_ns}")"
    return 0
}

# _ccj_render_parsed - stdout: the manifest from the parsed _ccj_* variables.
_ccj_render_parsed() {
    local files_nl="${(pj:\n:)_ccj_files}" envs_nl="${(pj:\n:)_ccj_envs}"
    CCJ_NS="${_ccj_ns}" CCJ_NAME="${_ccj_name}" CCJ_COMMAND="${_ccj_command}" CCJ_SCRIPT="${_ccj_script}" \
    CCJ_IMAGE="${_ccj_image}" CCJ_CMF_URL="${_ccj_cmf_url}" CCJ_TIMEOUT="${_ccj_timeout}" \
    CCJ_PULL="${_ccj_pull}" CCJ_FILES="${files_nl}" CCJ_ENVS="${envs_nl}" CCJ_ADDON="${CCJ_ADDON_LABEL}" \
    CCJ_MAX_BYTES="${CCJ_MAX_FILES_BYTES}" \
    _ccj_python - <<'PY'
import base64, json, os, re, sys

e = os.environ
name, ns = e["CCJ_NAME"], e["CCJ_NS"]
labels = {"app.kubernetes.io/part-of": "confluent", "app.kubernetes.io/name": "confluent-cli",
          "confluent.ibm-scripts/addon": e["CCJ_ADDON"]}
data, binary = {}, {}
if e["CCJ_SCRIPT"]:
    with open(e["CCJ_SCRIPT"], "rb") as fh:
        script = fh.read().decode("utf-8", "replace")
else:
    script = "set -e\n" + e["CCJ_COMMAND"] + "\n"
data["run.sh"] = script
total = len(script.encode())
for path in [p for p in e["CCJ_FILES"].split("\n") if p]:
    key = os.path.basename(path)
    if not re.match(r"^[-._a-zA-Z0-9]+$", key) or key == "run.sh" or key in data or key in binary:
        sys.stderr.write(f"[ERROR] ccj: --file '{path}': base name '{key}' is invalid or used twice.\n")
        sys.exit(1)
    with open(path, "rb") as fh:
        raw = fh.read()
    total += len(raw)
    try:
        data[key] = raw.decode("utf-8")
    except UnicodeDecodeError:
        binary[key] = base64.b64encode(raw).decode()
if total > int(e["CCJ_MAX_BYTES"]):
    sys.stderr.write(f"[ERROR] ccj: script + files are {total} bytes; a ConfigMap holds at most ~1 MiB.\n")
    sys.exit(1)
cm = {"apiVersion": "v1", "kind": "ConfigMap",
      "metadata": {"name": f"{name}-files", "namespace": ns, "labels": dict(labels)}, "data": data}
if binary:
    cm["binaryData"] = binary

env = [{"name": "HOME", "value": "/tmp"}, {"name": "CONFLUENT_CMF_URL", "value": e["CCJ_CMF_URL"]}]
for item in [x for x in e["CCJ_ENVS"].split("\n") if x]:
    k, v = item.split("=", 1)
    env = [x for x in env if x["name"] != k]
    if v.startswith("secret:"):
        secret, key = v[len("secret:"):].split("/", 1)
        env.append({"name": k, "valueFrom": {"secretKeyRef": {"name": secret, "key": key}}})
    else:
        env.append({"name": k, "value": v})

pod = {
    "restartPolicy": "Never",
    "automountServiceAccountToken": False,
    "securityContext": {"seccompProfile": {"type": "RuntimeDefault"}},
    "containers": [{
        "name": "cli",
        "image": e["CCJ_IMAGE"],
        "imagePullPolicy": "IfNotPresent",
        "command": ["/bin/sh", "-c"],
        "args": ["exec /bin/sh /work/run.sh"],
        "workingDir": "/work",
        "env": env,
        "resources": {"requests": {"cpu": "100m", "memory": "128Mi"},
                      "limits": {"cpu": "500m", "memory": "512Mi"}},
        "securityContext": {"allowPrivilegeEscalation": False, "runAsNonRoot": True,
                            "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"}},
        "volumeMounts": [{"name": "work", "mountPath": "/work", "readOnly": True}],
    }],
    "volumes": [{"name": "work", "configMap": {"name": f"{name}-files", "defaultMode": 0o555}}],
}
if e["CCJ_PULL"]:
    pod["imagePullSecrets"] = [{"name": e["CCJ_PULL"]}]
job = {"apiVersion": "batch/v1", "kind": "Job",
       "metadata": {"name": name, "namespace": ns, "labels": dict(labels)},
       "spec": {"backoffLimit": 0, "ttlSecondsAfterFinished": 3600,
                "activeDeadlineSeconds": int(e["CCJ_TIMEOUT"]),
                "template": {"metadata": {"labels": dict(labels)}, "spec": pod}}}
print(json.dumps({"apiVersion": "v1", "kind": "List", "items": [cm, job]}, indent=2))
PY
}

ccj_render() {   # <ns> <options...>
    local REPLY _ccj_ns _ccj_name _ccj_command _ccj_script _ccj_image _ccj_cmf_url _ccj_timeout
    local _ccj_keep _ccj_dry _ccj_pull
    local -a _ccj_files _ccj_envs
    _ccj_parse "$@" || return 1
    _ccj_render_parsed
}

# _ccj_cleanup <ns> <name> - deletes the Job (and its pods) and the ConfigMap.
_ccj_cleanup() {
    oc delete job "$2" -n "$1" --ignore-not-found --cascade=background --wait=false >/dev/null 2>&1 || true
    oc delete configmap "$2-files" -n "$1" --ignore-not-found --wait=false >/dev/null 2>&1 || true
}

ccj_run() {   # <ns> <options...>
    local REPLY _ccj_ns _ccj_name _ccj_command _ccj_script _ccj_image _ccj_cmf_url _ccj_timeout
    local _ccj_keep _ccj_dry _ccj_pull
    local -a _ccj_files _ccj_envs
    _ccj_parse "$@" || return 1
    local ns="${_ccj_ns}" name="${_ccj_name}" manifest

    if ${_ccj_dry}; then
        [[ -n "${CONFLUENT_PULL_SECRET:-}" ]] && _ccj_pull="${CONFLUENT_PULL_SECRET}"
        manifest="$(_ccj_render_parsed)" || return 1
        print -r -- "[DRY-RUN] would run Job ${name} in ${ns} (image ${_ccj_image}, CMF ${_ccj_cmf_url}, timeout ${_ccj_timeout}s):"
        print -r -- "${manifest}"
        return 0
    fi

    if [[ -n "${CONFLUENT_PULL_SECRET:-}" ]] \
            && oc get secret "${CONFLUENT_PULL_SECRET}" -n "${ns}" -o name >/dev/null 2>&1; then
        _ccj_pull="${CONFLUENT_PULL_SECRET}"
    fi
    manifest="$(_ccj_render_parsed)" || return 1

    # A Job's pod template is immutable: an old Job of the same name is removed
    # first, but only one this helper created.
    local existing
    if [[ -n "$(oc get job "${name}" -n "${ns}" -o name --ignore-not-found 2>/dev/null || true)" ]]; then
        existing="$(oc get job "${name}" -n "${ns}" -o jsonpath='{.metadata.labels.confluent\.ibm-scripts/addon}' 2>/dev/null || true)"
        if [[ "${existing}" != "${CCJ_ADDON_LABEL}" ]]; then
            print -r -- "[ERROR] Job ${name} already exists in ${ns} and was not created by the CLI Job helper - pick another --name." >&2
            return 1
        fi
        print -r -- "[INFO] Replacing the earlier CLI Job ${name}."
        oc delete job "${name}" -n "${ns}" --ignore-not-found --cascade=foreground --wait=true --timeout=60s >/dev/null 2>&1 || true
    fi
    if [[ -n "$(oc get networkpolicy -n "${PROJECT_CONFLUENT_FLINK:-${ns}}" -o name 2>/dev/null || true)" ]]; then
        # UNVERIFIED: whether the Flink namespace's policies admit an unlabelled Job pod to CMF.
        print -r -- "[WARN] NetworkPolicies exist in ${PROJECT_CONFLUENT_FLINK:-${ns}}; if the Job cannot reach CMF, allow ingress from pods labelled confluent.ibm-scripts/addon=${CCJ_ADDON_LABEL}." >&2
    fi

    print -r -- "[INFO] Starting CLI Job ${name} in ${ns} (${_ccj_image})."
    if ! print -r -- "${manifest}" | oc apply -f - >/dev/null; then
        print -r -- "[ERROR] Could not create the Job ${name} in ${ns}." >&2
        ${_ccj_keep} || _ccj_cleanup "${ns}" "${name}"
        return 1
    fi

    local interval="${CCJ_POLL_INTERVAL:-3}" waited=0 state="" succeeded failed reason stuck=0
    [[ "${interval}" == <1-> ]] || interval=3
    while (( waited < _ccj_timeout + 30 )); do
        succeeded="$(oc get job "${name}" -n "${ns}" -o jsonpath='{.status.succeeded}' 2>/dev/null || true)"
        failed="$(oc get job "${name}" -n "${ns}" -o jsonpath='{.status.failed}' 2>/dev/null || true)"
        if [[ "${succeeded:-0}" == <1-> ]]; then state=complete; break; fi
        if [[ "${failed:-0}" == <1-> ]]; then state=failed; break; fi
        reason="$(oc get pods -n "${ns}" -l "job-name=${name}" \
            -o jsonpath='{.items[0].status.containerStatuses[0].state.waiting.reason}' 2>/dev/null || true)"
        if [[ "${reason}" == (ErrImagePull|ImagePullBackOff|InvalidImageName|CreateContainerConfigError|CreateContainerError) ]]; then
            stuck=$(( stuck + 1 ))
            if (( stuck >= 5 )); then
                print -r -- "[ERROR] CLI Job ${name}: the pod cannot start (${reason})." >&2
                oc get pods -n "${ns}" -l "job-name=${name}" >&2 2>/dev/null || true
                state=stuck; break
            fi
        else
            stuck=0
        fi
        sleep "${interval}"; waited=$(( waited + interval ))
    done
    [[ -n "${state}" ]] || state=timeout

    print -r -- "----- CLI Job ${name} log -------------------------------------------------"
    oc logs "job/${name}" -n "${ns}" --tail=-1 2>/dev/null || print -r -- "(no log)"
    print -r -- "---------------------------------------------------------------------------"

    local rc=1 code
    code="$(oc get pods -n "${ns}" -l "job-name=${name}" \
        -o jsonpath='{.items[0].status.containerStatuses[0].state.terminated.exitCode}' 2>/dev/null || true)"
    case "${state}" in
        complete) rc=0 ;;
        failed)   [[ "${code}" == <1-> ]] && rc="${code}" || rc=1 ;;
        timeout)  print -r -- "[ERROR] CLI Job ${name} did not finish within ${_ccj_timeout}s." >&2 ;;
    esac
    if (( rc == 0 )); then
        print -r -- "[OK] CLI Job ${name} completed."
    elif [[ "${state}" == failed ]]; then
        print -r -- "[ERROR] CLI Job ${name} failed (exit ${rc})." >&2
    fi
    if ${_ccj_keep}; then
        print -r -- "[INFO] Kept Job ${name} and ConfigMap ${name}-files in ${ns} (--keep; the Job expires 1 h after it finished)."
    else
        _ccj_cleanup "${ns}" "${name}"
    fi
    return "${rc}"
}
