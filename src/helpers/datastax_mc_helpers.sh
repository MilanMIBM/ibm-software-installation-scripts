#!/bin/zsh
# =============================================================================
# datastax_mc_helpers.sh - shared functions for the standalone DataStax Mission
# Control install (scripts/install_datastax_mc_standalone/).
# -----------------------------------------------------------------------------
# Source after the env_bootstrap line:
#
#     source "${_CP4D_REPO_ROOT}/src/helpers/datastax_mc_helpers.sh"
#     mc_require_config
#
# Must be SOURCED. Safe to source more than once.
# =============================================================================

[[ -n "${_MC_HELPERS_LOADED:-}" ]] && return 0
_MC_HELPERS_LOADED=1

autoload -Uz is-at-least
source "${_CP4D_REPO_ROOT}/src/helpers/common_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/cli_install_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/version_resolver.sh"

mc_info()  { h_info "$@"; }
mc_warn()  { h_warn "$@"; }
mc_error() { h_error "$@"; }
mc_die()   { h_die "$@"; }
mc_is_true() { h_is_true "$@"; }

# Downloaded tools (pinned helm) and rendered scratch files. Gitignored.
export MC_WORKSPACE="${MC_WORKSPACE:-${_CP4D_REPO_ROOT}/datastax_mc_workspace}"
# Generated values files and instance details live next to the loaded config.
if [[ "${ENV_TARGET_FILE:-}" == *datastax_mc_vars.sh ]]; then
    export MC_CONFIG_DIR="${ENV_TARGET_FILE:h}"
else
    export MC_CONFIG_DIR="${DATASTAX_MC_CONFIG_DIR:-${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/datastax_mc_config}"
fi
# Mission Control projects (3.1_prepare_mc_projects.sh). Defaults for configs
# generated before these settings existed; an empty MC_BASE_PROJECT means none.
export MC_BASE_PROJECT="${MC_BASE_PROJECT-hcd}"
export MC_BASE_PROJECT_NAME="${MC_BASE_PROJECT_NAME:-${MC_BASE_PROJECT}}"
export MC_PROJECT_AUTO_PREPARE="${MC_PROJECT_AUTO_PREPARE:-true}"
# DataStax's OpenShift Helm values files with **TOKEN** placeholders, filled in
# by 2.0_render_values.sh (source URL and local changes in each file's header).
export MC_VALUES_SRC_DIR="${_CP4D_REPO_ROOT}/src/helpers/datastax_mc_helm_values_templates"

mc_require_vars() {
    h_missing_vars "$@" || mc_die "Not set in datastax_mc_vars.sh: ${REPLY}"
}

# The config must be the DataStax MC one - never fall back to cpd_vars.sh,
# which may point at a different cluster.
mc_require_config() {
    if [[ "${ENV_TARGET_FILE:-}" != *datastax_mc_vars.sh ]]; then
        mc_die "configs/datastax_mc_config/datastax_mc_vars.sh is not loaded (ENV_TARGET=${ENV_TARGET:-unset})." \
               "Create it with scripts/install_datastax_mc_standalone/0_initial_setup/0.0_generate_datastax_mc_config.sh"
    fi
    mc_require_vars OCP_URL OC_LOGIN MC_VERSION MC_RELEASE_NAME MC_NAMESPACE MC_PLANE MC_SCC_MODE
    # DataStax's OpenShift values hard-code "mission-control-*" service names
    # (Dex issuer, Mimir ruler -> alertmanager/query-frontend), and with any
    # other release name the chart renames its own resources to
    # <release>-mission-control-*. Only this name renders consistently.
    [[ "${MC_RELEASE_NAME}" == mission-control ]] \
        || mc_die "MC_RELEASE_NAME must be 'mission-control' (got '${MC_RELEASE_NAME}'): DataStax's OpenShift values hard-code service names for that release."
    [[ "${MC_PLANE}" == (control|data) ]] || mc_die "MC_PLANE must be 'control' or 'data' (got '${MC_PLANE}')."
    [[ "${MC_SCC_MODE}" == (nonroot-v2|restricted-v2|custom) ]] \
        || mc_die "MC_SCC_MODE must be nonroot-v2, restricted-v2 or custom (got '${MC_SCC_MODE}')."
}

# -----------------------------------------------------------------------------
# Helm: DataStax supports Helm 3.14.0 - 3.18.x only (version_catalog.json
# helm/mission_control_*, read once into MC_HELM_MIN / MC_HELM_MAX). A helm on PATH in that
# range is used as is; otherwise MC_HELM_VERSION is downloaded (checksum
# verified, by src/utilities/cli_tool_utils/install_helm.sh) into
# ${MC_WORKSPACE}/tools/, which stays off PATH. Sets and exports MC_HELM.
# -----------------------------------------------------------------------------
mc_helm_version_of() {
    "$1" version --template '{{.Version}}' 2>/dev/null | sed 's/^v//'
}

mc_helm_version_ok() {
    local v="$1"
    : "${MC_HELM_MIN:=$(vr_catalog helm/mission_control_min)}" "${MC_HELM_MAX:=$(vr_catalog helm/mission_control_max_exclusive)}"
    [[ -n "${v}" ]] && is-at-least "${MC_HELM_MIN}" "${v}" && ! is-at-least "${MC_HELM_MAX}" "${v}"
}

mc_ensure_helm() {
    if [[ -n "${MC_HELM:-}" && -x "${MC_HELM}" ]] && mc_helm_version_ok "$(mc_helm_version_of "${MC_HELM}")"; then
        return 0
    fi

    local path_helm path_ver
    path_helm="$(command -v helm 2>/dev/null || true)"
    if [[ -n "${path_helm}" ]]; then
        path_ver="$(mc_helm_version_of "${path_helm}")"
        if mc_helm_version_ok "${path_ver}"; then
            export MC_HELM="${path_helm}"
            return 0
        fi
        mc_info "helm on PATH is ${path_ver:-unknown}; Mission Control needs ${MC_HELM_MIN} up to (not incl.) ${MC_HELM_MAX}. Using a pinned ${MC_HELM_VERSION:-$(vr_catalog helm/pinned_version)}."
    fi

    local ver="v${${MC_HELM_VERSION:-$(vr_catalog helm/pinned_version)}#v}" os arch
    os="$(cli_os)" && arch="$(cli_arch)" || mc_die "No helm download for this platform."

    local dir="${MC_WORKSPACE}/tools/helm-${ver}-${os}-${arch}"
    local bin="${dir}/helm$(cli_exe_suffix)"
    if [[ ! -x "${bin}" ]]; then
        mc_info "Downloading helm ${ver} (${os}-${arch})..."
        zsh "${_CP4D_REPO_ROOT}/src/utilities/cli_tool_utils/install_helm.sh" \
            --version "${ver}" --dir "${dir}" --force --yes --no-path-check \
            || mc_die "helm ${ver} download failed."
    fi
    export MC_HELM="${bin}"
}

# -----------------------------------------------------------------------------
# Service accounts for release ${MC_RELEASE_NAME}: the list from the DataStax
# OpenShift docs plus the names chart 1.21 actually creates (helm template:
# <release>-loki rather than loki, minio-sa, <release>-crd-upgrader). Granting
# an SCC to a service account that does not exist yet is harmless, so the
# union covers both older and newer charts.
#
# The grant matters most for <release>-loki: the chart's own ClusterRoleBinding
# (<release>-openshift-scc, anyuid + nonroot-v2) names "loki", but Loki's pods
# run as <release>-loki, so without 1.4 they only get restricted-v2 and their
# fixed UID 10001 is rejected.
# -----------------------------------------------------------------------------
mc_service_accounts() {
    local r="${MC_RELEASE_NAME}"
    print -l -- loki "${r}-loki" "${r}" "${r}-agent" "${r}-aggregator" "${r}-cass-operator" \
        "${r}-dex" "${r}-k8ssandra-operator" "${r}-kube-state-metrics" "${r}-mimir" \
        "${r}-crd-upgrader" minio-sa
}

# Service accounts whose pods keep fixed UIDs even with the restricted-v2
# overrides (checked with helm template on chart 1.21.2: Loki 10001, its
# gateway 101, kube-state-metrics 65534, Mimir and MinIO 1000). They keep
# nonroot-v2 in restricted-v2 mode; the operators, UI, Dex and the Vector
# aggregator move to dynamic UIDs.
mc_fixed_uid_service_accounts() {
    local r="${MC_RELEASE_NAME}"
    print -l -- loki "${r}-loki" "${r}-kube-state-metrics" "${r}-mimir" minio-sa
}

# -----------------------------------------------------------------------------
# bcrypt hash for the Dex static admin password, as the DataStax docs make it
# (htpasswd -BinC 10). Falls back to the python bcrypt module.
# -----------------------------------------------------------------------------
mc_bcrypt() {
    local password="$1" hash=""
    if command -v htpasswd >/dev/null 2>&1; then
        hash="$(print -rn -- "${password}" | htpasswd -BinC 10 admin | cut -d: -f2)"
    else
        hash="$(MC_PW="${password}" python3 -c 'import bcrypt, os; print(bcrypt.hashpw(os.environ["MC_PW"].encode(), bcrypt.gensalt(10)).decode())' 2>/dev/null || true)"
    fi
    [[ "${hash}" == \$2* ]] || mc_die "Could not bcrypt the admin password: install htpasswd (httpd-tools / apache2-utils) or the python bcrypt module."
    print -r -- "${hash}"
}

# A YAML double-quoted scalar (valid JSON string) for any value.
mc_yaml_str() {
    MC_V="$1" python3 -c 'import json, os; print(json.dumps(os.environ["MC_V"]))'
}

mc_random_password() { h_random_password "$@"; }

# -----------------------------------------------------------------------------
# mc_resolve_datacenter [project] [datacenter-cr]
# -----------------------------------------------------------------------------
# Find the database datacenter a post-install script acts on and export:
#   MC_DB_PROJECT          project namespace
#   MC_DB_DC               CassandraDatacenter resource name (e.g. hcd-standolini)
#   MC_DB_DC_NAME          Cassandra datacenter name drivers see (e.g. standolini)
#   MC_DB_CLUSTER          cluster name (MissionControlCluster / k8ssandra)
#   MC_DB_SUPERUSER_SECRET secret holding the superuser username/password
# Either argument may be empty: it is then picked automatically when there is
# exactly one candidate, otherwise the candidates are listed.
mc_resolve_datacenter() {
    local project="${1:-}" dc="${2:-}" candidates

    if [[ -z "${project}" ]]; then
        candidates=("${(@f)$(oc get cassandradatacenters.cassandra.datastax.com -A \
            -o jsonpath='{range .items[*]}{.metadata.namespace}{"\n"}{end}' 2>/dev/null | sort -u)}")
        candidates=(${candidates:#})
        (( ${#candidates} == 0 )) && mc_die "No database datacenters found. Create a cluster in the Mission Control UI first."
        (( ${#candidates} > 1 )) && mc_die "Several projects have databases - pass --project (one of: ${candidates[*]})."
        project="${candidates[1]}"
    fi
    oc get namespace "${project}" >/dev/null 2>&1 || mc_die "Project namespace '${project}' not found."

    if [[ -z "${dc}" ]]; then
        candidates=("${(@f)$(oc get cassandradatacenters.cassandra.datastax.com -n "${project}" \
            -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null)}")
        candidates=(${candidates:#})
        (( ${#candidates} == 0 )) && mc_die "No datacenter in project ${project} yet."
        (( ${#candidates} > 1 )) && mc_die "Project ${project} has several datacenters - pass --datacenter (one of: ${candidates[*]})."
        dc="${candidates[1]}"
    fi

    local json
    json="$(oc get cassandradatacenters.cassandra.datastax.com "${dc}" -n "${project}" -o json 2>/dev/null)" \
        || mc_die "Datacenter '${dc}' not found in project ${project}."
    export MC_DB_PROJECT="${project}" MC_DB_DC="${dc}"
    export MC_DB_DC_NAME="$(jq -r '.spec.datacenterName // .metadata.name' <<<"${json}")"
    export MC_DB_CLUSTER="$(jq -r '.spec.clusterName // .metadata.labels["k8ssandra.io/cluster-name"]' <<<"${json}")"

    # The superuser secret is set on the MissionControlCluster; MC's default is <cluster>-superuser.
    local ref
    ref="$(oc get missioncontrolclusters.missioncontrol.datastax.com "${MC_DB_CLUSTER}" -n "${project}" \
        -o jsonpath='{.spec.k8ssandra.cassandra.superuserSecretRef.name}' 2>/dev/null || true)"
    export MC_DB_SUPERUSER_SECRET="${ref:-${MC_DB_CLUSTER}-superuser}"
    oc get secret "${MC_DB_SUPERUSER_SECRET}" -n "${project}" >/dev/null 2>&1 \
        || mc_die "Superuser secret ${project}/${MC_DB_SUPERUSER_SECRET} not found (is authentication enabled on the cluster?)."

    local ready
    ready="$(jq -r '.status.conditions[]? | select(.type == "Ready") | .status' <<<"${json}")"
    [[ "${ready}" == True ]] || mc_warn "Datacenter ${dc} is not Ready yet - continuing, the gateway waits for it."
    mc_info "Datacenter: ${project}/${dc} (Cassandra DC '${MC_DB_DC_NAME}', cluster '${MC_DB_CLUSTER}')"
}

# Decoded value of a key in a secret.
mc_secret_value() {
    oc get secret "$2" -n "$1" -o jsonpath="{.data.${3//./\\.}}" 2>/dev/null | base64 --decode
}

# mc_wait_ready <resource> <name> <namespace> <timeout-seconds>
# Poll until the resource's Ready condition is True.
mc_wait_ready() {
    local res="$1" name="$2" ns="$3" timeout="$4" cond elapsed=0
    while true; do
        cond="$(oc get "${res}" "${name}" -n "${ns}" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null || true)"
        [[ "${cond}" == True ]] && return 0
        (( elapsed >= timeout )) && return 1
        sleep 5; (( elapsed += 5 ))
        (( elapsed % 30 == 0 )) && mc_info "  waiting for ${res} ${name} (${elapsed}s)"
    done
}

# =============================================================================
# CQL gateway (CqlConnectivity) - shared by the standalone 3.3 script and the
# watsonx.data 5_2 script
# =============================================================================
# mc_cql_gateway_dns_base <gateway-name> <namespace>
# Default DNS base for a gateway: <name>-<namespace>.<apps domain>. Sets REPLY.
mc_cql_gateway_dns_base() {
    local name="$1" ns="$2" apps_domain label
    apps_domain="$(oc get ingresses.config.openshift.io cluster -o jsonpath='{.spec.domain}')"
    [[ -n "${apps_domain}" ]] || mc_die "Could not read the cluster's apps domain - pass --dns-base."
    label="${name}-${ns}"
    (( ${#label} <= 63 )) || mc_die "'${label}' is longer than a DNS label allows (63) - pass a shorter --name or --dns-base."
    REPLY="${label}.${apps_domain}"
}

# mc_cql_gateway_wait <namespace> <gateway-name> <size> <metadata-host>
# Wait for the CqlConnectivity to be Ready, its cql-router deployments to be
# available and the passthrough Route for the metadata host to exist.
mc_cql_gateway_wait() {
    local ns="$1" name="$2" size="$3" metadata_host="$4" i t
    mc_wait_ready cqlconnectivities.missioncontrol.datastax.com "${name}" "${ns}" 600 \
        || mc_die "CqlConnectivity ${name} not Ready after 10 minutes: oc describe cqlconnectivities.missioncontrol.datastax.com ${name} -n ${ns}"

    # Ready flips before the router pods are up; wait for them and the metadata Route.
    for (( i = 0; i < size; i++ )); do
        for (( t = 0; t < 60; t++ )); do
            oc get deployment "${name}-cql-router-${i}" -n "${ns}" >/dev/null 2>&1 && break
            sleep 5
        done
        oc rollout status "deployment/${name}-cql-router-${i}" -n "${ns}" --timeout=600s >/dev/null \
            || mc_die "cql-router ${i} did not become available: oc get pods -n ${ns} | grep ${name}-cql-router"
    done
    for (( t = 0; t < 60; t++ )); do
        oc get route -n "${ns}" -o jsonpath='{.items[*].spec.host}' | tr ' ' '\n' | grep -qx "${metadata_host}" && break
        sleep 5
    done
    oc get route -n "${ns}" -o jsonpath='{.items[*].spec.host}' | tr ' ' '\n' | grep -qx "${metadata_host}" \
        || mc_die "No Route for ${metadata_host} - check: oc get ingress,route -n ${ns}"
    mc_info "Routers available, metadata Route: ${metadata_host}"
}

# mc_cql_gateway_probe <bundle-dir> <host> <verify-hostname:true|false> [tries]
# GET https://<host>:443/metadata with the gateway's client cert (mutual TLS) and
# print the JSON. verify-hostname=true checks the certificate's names the way the
# Java driver does (Python drivers do not), so a bundle that passes it works for both.
mc_cql_gateway_probe() {
    python3 - "$1" "$2" "$3" "${4:-24}" <<'PY'
import json, ssl, sys, time, urllib.request
d, host, verify, tries = sys.argv[1], sys.argv[2], sys.argv[3] == "true", int(sys.argv[4])
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ctx.check_hostname = verify
ctx.load_verify_locations(f"{d}/ca.crt")
ctx.load_cert_chain(f"{d}/cert", f"{d}/key")
last = None
for i in range(tries):
    try:
        with urllib.request.urlopen(f"https://{host}:443/metadata", context=ctx, timeout=10) as r:
            print(json.dumps(json.load(r)))
            sys.exit(0)
    except Exception as e:
        last = e
        if i + 1 < tries:
            time.sleep(5)
sys.exit(f"metadata service at https://{host}:443/metadata: {last}")
PY
}

# mc_cql_gateway_bundle_host <namespace> <gateway-name> <metadata-host> <proxy-host> <bundle-dir>
# Pick the host the bundle's config.json points at, so Java drivers (which check
# the metadata certificate's names) work as well as Python ones. The gateway
# certificate names the proxy host and the router IDs, not metadata.<base>:
#   - the metadata host passes a host-name check (its certificate was extended) -> use it
#   - otherwise route the proxy host to the metadata service too (a passthrough
#     Route this script owns, or any Route that already does exactly that) -> use it
# Sets REPLY to the chosen host.
mc_cql_gateway_bundle_host() {
    local ns="$1" name="$2" metadata_host="$3" proxy_host="$4" dir="$5"
    local route_json svc port claim route t
    if mc_cql_gateway_probe "${dir}" "${metadata_host}" true 1 >/dev/null 2>&1; then
        mc_info "Metadata certificate covers ${metadata_host} - bundle uses it."
        REPLY="${metadata_host}"; return 0
    fi
    [[ -n "${proxy_host}" ]] || mc_die "Gateway metadata gave no sni_proxy_address - cannot build a bundle Java drivers accept."
    # Service and port behind the metadata Route (MC names them; read, don't guess).
    route_json="$(oc get route -n "${ns}" -o json)"
    svc="$(jq -r --arg h "${metadata_host}" '.items[] | select(.spec.host == $h) | .spec.to.name' <<<"${route_json}" | head -1)"
    port="$(jq -r --arg h "${metadata_host}" '.items[] | select(.spec.host == $h) | .spec.port.targetPort // empty' <<<"${route_json}" | head -1)"
    [[ -n "${svc}" ]] || mc_die "No Route for ${metadata_host} in ${ns}."
    claim="$(jq -r --arg h "${proxy_host}" '.items[] | select(.spec.host == $h) | "\(.metadata.name) \(.spec.to.name)"' <<<"${route_json}" | head -1)"
    if [[ -n "${claim}" ]]; then
        [[ "${claim#* }" == "${svc}" ]] \
            || mc_die "Host ${proxy_host} is already routed to ${claim#* } (Route ${claim%% *}), not to ${svc} - resolve that first."
        mc_info "Route ${claim%% *} already sends ${proxy_host} to ${svc}."
    else
        route="${name}-cql-proxy-metadata"
        oc apply -f - >/dev/null <<EOF
apiVersion: route.openshift.io/v1
kind: Route
metadata:
  name: ${route}
  namespace: ${ns}
  labels:
    app.kubernetes.io/managed-by: datastax-mc-scripts
    datastax-mc-scripts/cql-gateway: ${name}
spec:
  host: ${proxy_host}
  port:
    targetPort: ${port:-native}
  tls:
    termination: passthrough
    insecureEdgeTerminationPolicy: Redirect
  to:
    kind: Service
    name: ${svc}
    weight: 100
EOF
        for (( t = 0; t < 24; t++ )); do
            [[ "$(oc get route "${route}" -n "${ns}" -o jsonpath='{.status.ingress[0].conditions[?(@.type=="Admitted")].status}' 2>/dev/null)" == True ]] && break
            sleep 5
        done
        mc_info "Route ${route}: ${proxy_host} -> ${svc} (the gateway certificate names the proxy host; Java drivers check it)."
    fi
    mc_cql_gateway_probe "${dir}" "${proxy_host}" true 24 >/dev/null \
        || mc_die "Metadata service still fails a host-name check via ${proxy_host} - Java drivers would reject this bundle."
    REPLY="${proxy_host}"
}

# mc_cql_gateway_remove_routes <namespace> <gateway-name>
# Delete the helper Route(s) mc_cql_gateway_bundle_host created for a gateway.
mc_cql_gateway_remove_routes() {
    oc delete route -n "$1" -l "app.kubernetes.io/managed-by=datastax-mc-scripts,datastax-mc-scripts/cql-gateway=$2" --ignore-not-found
}

# mc_cql_gateway_scb <namespace> <gateway-name> <metadata-host> <scb-file> <work-dir>
# Build the gateway's Secure Connect Bundle: an Astra-format zip made from its
# cert-manager secrets - client cert/key/CA (PEM, for Python/Node/C++/Go),
# keystore/truststore (JKS, for Java) and config.json pointing at a metadata host
# whose certificate matches (mc_cql_gateway_bundle_host), so Java and Python
# drivers both accept it. <work-dir> is a private (0700) scratch dir the caller
# removes on exit; it holds the client key. Sets REPLY to the gateway's local DC
# and MC_CQL_GATEWAY_BUNDLE_HOST to the host in config.json.
mc_cql_gateway_scb() {
    local ns="$1" name="$2" metadata_host="$3" scb="$4" work="$5"
    local client_secret="${name}-client" store_pw meta proxy_host local_dc t
    for (( t = 0; t < 30; t++ )); do
        oc get secret "${client_secret}" "${name}-pw" -n "${ns}" >/dev/null 2>&1 && break
        sleep 5
    done
    oc get secret "${client_secret}" "${name}-pw" -n "${ns}" >/dev/null 2>&1 \
        || mc_die "Gateway secrets ${client_secret} / ${name}-pw not found in ${ns}."
    mkdir -p "${work}/bundle"
    mc_secret_value "${ns}" "${client_secret}" ca.crt         > "${work}/bundle/ca.crt"
    mc_secret_value "${ns}" "${client_secret}" tls.crt        > "${work}/bundle/cert"
    mc_secret_value "${ns}" "${client_secret}" tls.key        > "${work}/bundle/key"
    mc_secret_value "${ns}" "${client_secret}" keystore.jks   > "${work}/bundle/identity.jks"
    mc_secret_value "${ns}" "${client_secret}" truststore.jks > "${work}/bundle/trustStore.jks"
    store_pw="$(mc_secret_value "${ns}" "${name}-pw" keystore-pw)"

    # Reach the metadata service first without the host-name check (it is up even
    # when its certificate does not name this host); its answer gives the proxy
    # host and the gateway's local DC.
    meta="$(mc_cql_gateway_probe "${work}/bundle" "${metadata_host}" false 24)" \
        || mc_die "${meta:-metadata service check failed}"
    local_dc="$(jq -r '.contact_info.local_dc // "dc1"' <<<"${meta}")"
    proxy_host="$(jq -r '.contact_info.sni_proxy_address // empty' <<<"${meta}")"
    proxy_host="${proxy_host%:*}"
    mc_info "Metadata service OK: proxy ${proxy_host}, $(jq -r '.contact_info.contact_points | length' <<<"${meta}") router(s), local DC '${local_dc}'"

    mc_cql_gateway_bundle_host "${ns}" "${name}" "${metadata_host}" "${proxy_host}" "${work}/bundle"
    export MC_CQL_GATEWAY_BUNDLE_HOST="${REPLY}"

    MC_STORE_PW="${store_pw}" python3 - "${work}/bundle" "${MC_CQL_GATEWAY_BUNDLE_HOST}" "${local_dc}" "${scb}" <<'PY'
import json, os, sys, zipfile
d, host, local_dc, out = sys.argv[1:5]
pw = os.environ["MC_STORE_PW"]
config = {
    "host": host, "port": 443, "localDC": local_dc,
    "caCertLocation": "./ca.crt", "certLocation": "./cert", "keyLocation": "./key",
    "keyStoreLocation": "./identity.jks", "keyStorePassword": pw,
    "trustStoreLocation": "./trustStore.jks", "trustStorePassword": pw,
}
os.makedirs(os.path.dirname(out), mode=0o700, exist_ok=True)
old = os.umask(0o077)
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
    z.writestr("config.json", json.dumps(config, indent=2))
    for f in ("ca.crt", "cert", "key", "identity.jks", "trustStore.jks"):
        z.write(os.path.join(d, f), f)
os.umask(old)
PY
    REPLY="${local_dc}"
    mc_info "Secure Connect Bundle: ${scb#${_CP4D_REPO_ROOT}/} (metadata host ${MC_CQL_GATEWAY_BUNDLE_HOST})"
}

# Driver snippets for connecting through a gateway with its Secure Connect Bundle.
mc_cql_gateway_usage() {
    cat <<'EOF'

Connect from outside the cluster (driver chooses contact points and TLS from the bundle;
do not also set contact points, port or SSL options):
  Python  Cluster(cloud={"secure_connect_bundle": "$DATASTAX_HCD_SCB"},
                  auth_provider=PlainTextAuthProvider("$DATASTAX_HCD_CQL_USER", "$DATASTAX_HCD_CQL_PASSWORD"))
  Java    CqlSession.builder().withCloudSecureConnectBundle(Paths.get(scb)).withAuthCredentials(user, pass)
  cqlsh   cqlsh -b "$DATASTAX_HCD_SCB" -u "$DATASTAX_HCD_CQL_USER" -p "$DATASTAX_HCD_CQL_PASSWORD"
EOF
}

# Host of the UI route, empty when it does not exist yet.
mc_ui_route_host() {
    oc get route "${MC_UI_ROUTE_NAME:-${MC_RELEASE_NAME}-ui}" -n "${MC_NAMESPACE}" \
        -o jsonpath='{.spec.host}' 2>/dev/null || true
}

# =============================================================================
# MissionControlCluster rendering (watsonx.data 4.5; MC standalone 3.4)
# =============================================================================
# mc_render_mcc <out-file>
# Render the MissionControlCluster CR from the DS_* variables the caller has
# resolved (names, namespace, server type/version, sizing, storage, feature
# toggles, licence annotations). Pure rendering: no cluster calls. Moved verbatim
# from 4.5_provision_datastax_hcd.sh; tests/test_mc_render_mcc.py pins the output
# byte-for-byte against tests/golden/mc_render_mcc/.
mc_render_mcc() {
    local out="${1:?mc_render_mcc needs an output file}"
    local DS_ENCRYPTION_BLOCK DS_REAPER_BLOCK DS_INSTANCE_ID_ANNOTATION

    # Optional blocks are assembled first so the heredoc below stays flat. Every
    # fragment is indented to sit under spec.* at the right depth.
    if [[ "${DS_ENCRYPTION_ENABLED}" == "true" ]]; then
        DS_ENCRYPTION_BLOCK="  createIssuer: true
  encryption:
    internodeEncryption:
      enabled: true
      certs:
        createCerts: true
    managementApiAuthEncryption:
      enabled: true
      certs:
        createCerts: true"
    else
        DS_ENCRYPTION_BLOCK="  createIssuer: false"
    fi

    if [[ "${DS_REAPER_ENABLED}" == "true" ]]; then
        # storageType local + a PVC is what the working instance uses; reaper keeps
        # its own schema in the cluster (keyspace reaper_db) but needs local scratch.
        DS_REAPER_BLOCK="    reaper:
      deploymentMode: SINGLE
      heapSize: 2Gi
      keyspace: reaper_db
      secretsProvider: internal
      skipSchemaMigration: false
      storageType: local
      httpManagement:
        enabled: true
      storageConfig:
        accessModes:
        - ReadWriteOnce
        storageClassName: ${DS_STORAGE_CLASS}
        resources:
          requests:
            storage: 1Gi"
    else
        DS_REAPER_BLOCK=""
    fi

    if [[ -n "${DS_CLOUDPAK_INSTANCE_ID}" ]]; then
        DS_INSTANCE_ID_ANNOTATION="    cloudpakInstanceId: \"${DS_CLOUDPAK_INSTANCE_ID}\""
    else
        DS_INSTANCE_ID_ANNOTATION=""
    fi

    # Blank lines left by empty optional blocks are stripped on the way out
    # (a pipe instead of sed -i, which differs between BSD and GNU).
    cat <<EOF | sed '/^[[:space:]]*$/d' > "${out}"
apiVersion: missioncontrol.datastax.com/v1beta2
kind: MissionControlCluster
metadata:
  name: ${DS_CLUSTER_NAME}
  namespace: ${DS_NAMESPACE}
  annotations:
    productName: DataStax Hyper-Converged Database
    productVersion: "${DS_PRODUCT_VERSION}"
    productMetric: VIRTUAL_PROCESSOR_CORE
    productChargedContainers: All
${DS_INSTANCE_ID_ANNOTATION}
spec:
${DS_ENCRYPTION_BLOCK}
  k8ssandra:
    auth: ${DS_AUTH_ENABLED}
    secretsProvider: internal
${DS_REAPER_BLOCK}
    cassandra:
      serverType: ${DS_SERVER_TYPE}
      serverVersion: "${DS_SERVER_VERSION}"
      readOnlyRootFilesystem: true
      podSecurityContext:
        runAsNonRoot: true
      resources:
        requests:
          cpu: "${DS_CPU}"
          memory: ${DS_MEMORY_GI}Gi
        limits:
          cpu: "${DS_CPU}"
          memory: ${DS_MEMORY_GI}Gi
      config:
        jvmOptions:
          gc: G1GC
          heapSize: ${DS_HEAP_GI}Gi
      storageConfig:
        cassandraDataVolumeClaimSpec:
          accessModes:
          - ReadWriteOnce
          storageClassName: ${DS_STORAGE_CLASS}
          resources:
            requests:
              storage: ${DS_STORAGE_GI}Gi
      datacenters:
      - metadata:
          name: ${DS_DC_RESOURCE_NAME:-${DS_DATACENTER_NAME}}
        datacenterName: ${DS_DATACENTER_NAME}
        size: ${DS_SIZE}
        stopped: false
        racks:
        - name: ${DS_RACK_NAME}
EOF
}
