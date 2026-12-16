#!/usr/bin/env python3
"""confluent_cpc.py - Confluent Private Cloud (CPC) add-on: config checks, Gateway and tenant manifests.

Shared by promote_instance_to_confluent_private_cloud/ (through confluent_cpc_helpers.sh) and the
vars-generation notebook. Contract: .claude/plans/confluent-private-cloud-promotion/README.md sections 3-4.

CLI:
    confluent_cpc.py list-inputs                     # one allowed var name per line (never a key)
    confluent_cpc.py input-from-env [--live <live.json>] [--license-present B] [--cpc-license-present B]
                                                     # stdout: the input doc (below) from os.environ
    confluent_cpc.py check [--from-env] [--json] [--license-present B] [--cpc-license-present B]
                                                     # input doc on stdin (or the env); [ERROR] lines on
                                                     # stderr, [WARN] lines on stdout; exit 1 on any error
    confluent_cpc.py render-gateway --mode scripts|operator --out <dir>   < input doc
    confluent_cpc.py render-tenants --out <dir>                           < input doc

Gateway flavor (wave 2, item 14): list-inputs, input-from-env, check and render-gateway take
`--flavor cpc|cp` (default cpc = the CPC behaviour above, byte for byte). Flavor cp is the Confluent
Gateway on plain Confluent Platform: the same Gateway build from the CONFLUENT_GATEWAY_* settings
(CP_DEFAULTS), image confluent/gateway/gateway_image, license CONFLUENT_GATEWAY_LICENSE_KEY else
CONFLUENT_LICENSE_KEY (input-from-env / check take --gateway-license-present B for the first),
component label confluent-gateway. Contract: .claude/plans/confluent-addons-wave2/README.md section 3.

render-*: deletes every *.yaml and manifest.json in <dir> (stale-file safety), writes one object per file
(NN-<kind>-<name>.yaml) plus manifest.json = [{"file", "kind", "name"}, ...] and prints the same manifest
JSON on stdout. Invalid input: exit 1 with [ERROR] lines on stderr and nothing written.
B = true|false. Without the license flags input-from-env / check --from-env read the presence (only the
presence) of CONFLUENT_CPC_LICENSE_KEY / CONFLUENT_LICENSE_KEY in the environment.

Input doc (JSON):
    {
      "vars": {"CONFLUENT_CPC_GATEWAY_ENABLED": "true", ...},   # names from ALLOWED_INPUT_VARS, string values
      "live": {
        "license_present": bool,        # any key the Gateway gets (CPC key or the CONFLUENT_LICENSE_KEY fallback)
        "cpc_license_present": bool,    # optional: a CONFLUENT_CPC_LICENSE_KEY is set
        "pull_secret_present": bool,    # CONFLUENT_PULL_SECRET exists in the namespace
        "cfk_init_image": str | null    # operator mode: the init image the platform's CRs use
      }
    }
A secret-looking var name in "vars" is refused (CpcError); unknown names are ignored.

Python API (notebook, tests):
    check(values, license_present=False, cpc_license_present=False) -> {"errors": [...], "warnings": [...]}
        values = the plain var dict (str/bool/int values); the master switch is not consulted - the
        rules check the config as given.
    render_gateway(doc, mode) -> [object dict, ...]     (raises CpcError)
    render_tenants(doc) -> [object dict, ...]           (raises CpcError)
    parse_tenants(raw) -> (tenants, errors)
    gateway_config(values, mode, namespace) -> dict      (the gateway.yaml body / CR spec part)
    DEFAULTS, ALLOWED_INPUT_VARS, CpcError
    flavor cp: render_gateway(doc, mode, flavor="cp"), gateway_config(..., flavor="cp"),
    check_cp(values, license_present=False, gateway_license_present=False) -> {"errors", "warnings"},
    check_gateway_cp(values) -> [(level, message)] (notebook: key presence as <VAR>_present booleans),
    CP_DEFAULTS, CP_ALLOWED_INPUT_VARS

Deterministic: insertion-ordered keys, no timestamps. Needs PyYAML only for the render commands.
"""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))

try:
    from .version_catalog import catalog_value
except ImportError:
    sys.path.insert(0, HERE)
    from version_catalog import catalog_value  # type: ignore[no-redef]


# ------------------------------------------------------------------------------
# Constants
# ------------------------------------------------------------------------------
API_CFK = "platform.confluent.io/v1beta1"
COMPONENT_LABEL = "app.kubernetes.io/component"
GATEWAY_COMPONENT = "cpc-gateway"
CP_GATEWAY_COMPONENT = "confluent-gateway"   # flavor cp (plain Confluent Platform)
TENANT_COMPONENT = "cpc-tenant"
CHECKSUM_ANNOTATION = "confluent.ibm-scripts/gateway-config-checksum"
GATEWAY_CONFIG_DIR = "/mnt/config/shared"
GATEWAY_CONFIG_FILE = f"{GATEWAY_CONFIG_DIR}/gateway.yaml"
GATEWAY_TMP_DIR = "/tmp/gateway"
GATEWAY_LOG_DIR = "/usr/logs"
GATEWAY_LICENSE_KEY = "licenses.txt"
KAFKA_CR = "kafka"            # CF_KAFKA_CR in confluent_operator_helpers.sh
CFK_INTERNAL_PORT = 9071      # CFK Kafka internal listener
STREAMING_DOMAIN = "confluent"
BOOTSTRAP_ID = "internal"
ROUTE_NAME = "default"
EXPOSE_CHOICES = ("internal", "loadbalancer", "nodeport")
TRIAL_ROUTE_LIMIT = 4
TRIAL_LKC_LIMIT = 3

# Section 3 defaults (repeated in confluent_id_options_templates.py and the generator).
DEFAULTS = {
    "CONFLUENT_PRIVATE_CLOUD_ENABLED": "true",
    "CONFLUENT_CPC_CHAIN": "true",
    "CONFLUENT_CPC_INTELLIGENT_REPLICATION": "true",
    "CONFLUENT_CPC_IR_PUSH_MAX_THREADS": "4",
    "CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER": "1",
    "CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES": "209715200",
    "CONFLUENT_CPC_MULTI_TENANCY": "false",
    "CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES": "false",
    "CONFLUENT_CPC_TENANTS": "",
    "CONFLUENT_CPC_GATEWAY_ENABLED": "false",
    "CONFLUENT_CPC_GATEWAY_IMAGE": "",          # empty = catalog confluent/cpc/gateway_image
    "CONFLUENT_CPC_GATEWAY_NAME": "confluent-gateway",
    "CONFLUENT_CPC_GATEWAY_REPLICAS": "3",
    "CONFLUENT_CPC_GATEWAY_CPU_REQUEST": "2",
    "CONFLUENT_CPC_GATEWAY_CPU_LIMIT": "4",
    "CONFLUENT_CPC_GATEWAY_MEM_REQUEST": "4Gi",
    "CONFLUENT_CPC_GATEWAY_MEM_LIMIT": "8Gi",
    "CONFLUENT_CPC_GATEWAY_PORT": "19092",
    "CONFLUENT_CPC_GATEWAY_ADMIN_PORT": "9190",
    "CONFLUENT_CPC_GATEWAY_EXPOSE": "internal",
    "CONFLUENT_CPC_GATEWAY_LICENSE_SECRET": "confluent-gateway-licenses",
    "CONFLUENT_CPC_GATEWAY_INIT_IMAGE": "",     # empty = the CFK init image the platform uses
}
# Flavor cp (Confluent Gateway on plain CP, wave-2 contract 3.1): the same fields under CONFLUENT_GATEWAY_*.
CP_DEFAULTS = {
    "CONFLUENT_GATEWAY_ENABLED": "false",
    "CONFLUENT_GATEWAY_CHAIN": "true",
    "CONFLUENT_GATEWAY_IMAGE": "",              # empty = catalog confluent/gateway/gateway_image
    "CONFLUENT_GATEWAY_NAME": "cp-gateway",
    "CONFLUENT_GATEWAY_REPLICAS": "3",
    "CONFLUENT_GATEWAY_CPU_REQUEST": "2",
    "CONFLUENT_GATEWAY_CPU_LIMIT": "4",
    "CONFLUENT_GATEWAY_MEM_REQUEST": "4Gi",
    "CONFLUENT_GATEWAY_MEM_LIMIT": "8Gi",
    "CONFLUENT_GATEWAY_PORT": "19092",
    "CONFLUENT_GATEWAY_ADMIN_PORT": "9190",
    "CONFLUENT_GATEWAY_EXPOSE": "internal",
    "CONFLUENT_GATEWAY_LICENSE_SECRET": "confluent-gateway-cp-licenses",
    "CONFLUENT_GATEWAY_INIT_IMAGE": "",         # empty = the CFK init image the platform uses
}
# Per flavor: var prefix of the gateway fields, component label, image catalog path.
FLAVORS = {
    "cpc": {"prefix": "CONFLUENT_CPC_GATEWAY_", "component": GATEWAY_COMPONENT,
            "image_path": "confluent/cpc/gateway_image"},
    "cp": {"prefix": "CONFLUENT_GATEWAY_", "component": CP_GATEWAY_COMPONENT,
           "image_path": "confluent/gateway/gateway_image"},
}
# Platform values the rules and the renderer read, with the platform scripts' defaults.
PLATFORM_DEFAULTS = {
    "PROJECT_CONFLUENT_SERVER": "",
    "CONFLUENT_DEPLOY_MODE": "",
    "CONFLUENT_BROKER_REPLICAS": "3",
    "CONFLUENT_BROKER_INTERNAL_PORT": "29092",
    "CONFLUENT_SASL_ENABLED": "false",
    "CONFLUENT_SASL_PROTOCOL": "SASL_PLAINTEXT",
    "CONFLUENT_SASL_MECHANISM": "SCRAM-SHA-512",
    "CONFLUENT_SASL_ADMIN_USER": "confluent-admin",
    "CONFLUENT_MDS_ENABLED": "false",
    "CONFLUENT_EXTERNAL_KAFKA_ENABLED": "false",
    "CONFLUENT_PULL_SECRET": "",
    "CONFLUENT_VERSION": "",
    "CONFLUENT_REGISTRY": "",
    "CONFLUENT_OPERATOR_INIT_IMAGE": "",
    "CFO_OWNER_ID": "",
    "MCM_CLUSTER": "",
}

SECRET_VAR_RE = re.compile(r"(_PASSWORD|_PASS|_SECRET_KEY|_ACCESS_KEY|_LICENSE_KEY|_TOKEN|_CREDS)$")
ALLOWED_INPUT_VARS = frozenset(DEFAULTS) | frozenset(PLATFORM_DEFAULTS)
assert not [v for v in ALLOWED_INPUT_VARS if SECRET_VAR_RE.search(v)]
# Flavor cp reads its own vars, the platform values and the CPC gateway settings it must not collide with.
CP_CPC_VARS = ("CONFLUENT_PRIVATE_CLOUD_ENABLED", "CONFLUENT_CPC_GATEWAY_ENABLED", "CONFLUENT_CPC_GATEWAY_NAME",
               "CONFLUENT_CPC_GATEWAY_LICENSE_SECRET")
CP_ALLOWED_INPUT_VARS = frozenset(CP_DEFAULTS) | frozenset(PLATFORM_DEFAULTS) | frozenset(CP_CPC_VARS)
assert not [v for v in CP_ALLOWED_INPUT_VARS if SECRET_VAR_RE.search(v)]
CP_BOOL_VARS = ("CONFLUENT_GATEWAY_ENABLED", "CONFLUENT_GATEWAY_CHAIN")

DNS1123_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
INT_RE = re.compile(r"^[0-9]+$")
QUANTITY_RE = re.compile(r"^[0-9]+(\.[0-9]+)?(m|k|M|G|T|Ki|Mi|Gi|Ti)?$")
PRINCIPAL_RE = re.compile(r"^[A-Za-z0-9._@=-]+$")
VERSION_RE = re.compile(r"^(\d+)\.(\d+)")
BOOL_VARS = (
    "CONFLUENT_PRIVATE_CLOUD_ENABLED",
    "CONFLUENT_CPC_CHAIN",
    "CONFLUENT_CPC_INTELLIGENT_REPLICATION",
    "CONFLUENT_CPC_MULTI_TENANCY",
    "CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES",
    "CONFLUENT_CPC_GATEWAY_ENABLED",
)
IR_INTS = (
    "CONFLUENT_CPC_IR_PUSH_MAX_THREADS",
    "CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER",
    "CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES",
)


class CpcError(Exception):
    def __init__(self, errors):
        super().__init__("; ".join(errors))
        self.errors = list(errors)


# ------------------------------------------------------------------------------
# Value access
# ------------------------------------------------------------------------------
def _s(values, name):
    """The trimmed string value of <name>; missing or empty -> the default (section 3 / platform)."""
    raw = values.get(name)
    if isinstance(raw, bool):
        raw = "true" if raw else "false"
    text = "" if raw is None else str(raw).strip()
    if text == "":
        return DEFAULTS.get(name, CP_DEFAULTS.get(name, PLATFORM_DEFAULTS.get(name, "")))
    return text


def _flavor(flavor):
    if flavor not in FLAVORS:
        raise CpcError([f"flavor must be cpc or cp (got '{flavor}')"])
    return FLAVORS[flavor]


def _g(values, flavor, field):
    """The gateway field <field> (NAME, PORT, ...) of <flavor>: CONFLUENT_CPC_GATEWAY_<field> or
    CONFLUENT_GATEWAY_<field>, with that flavor's default."""
    return _s(values, _flavor(flavor)["prefix"] + field)


def _gv(flavor, field):
    """The var name of a gateway field, for messages."""
    return _flavor(flavor)["prefix"] + field


def _flag(values, name):
    return _s(values, name).lower() == "true"


def deploy_mode(values):
    """scripts | operator - same rule as cf_resolve_deploy_mode (empty or invalid -> operator)."""
    return "scripts" if _s(values, "CONFLUENT_DEPLOY_MODE").lower() == "scripts" else "operator"


def sasl_on(values):
    """In-cluster SASL as 1.1 settles it: MDS and external access both imply SASL."""
    return any(_flag(values, n) for n in ("CONFLUENT_SASL_ENABLED", "CONFLUENT_MDS_ENABLED",
                                          "CONFLUENT_EXTERNAL_KAFKA_ENABLED"))


def sasl_protocol(values):
    """PLAINTEXT, SASL_PLAINTEXT or SASL_SSL: what the in-cluster (internal) listener speaks."""
    if not sasl_on(values):
        return "PLAINTEXT"
    proto = _s(values, "CONFLUENT_SASL_PROTOCOL").upper()
    return proto if proto in ("SASL_PLAINTEXT", "SASL_SSL") else "SASL_PLAINTEXT"


def _int(values, name, errors, minimum=None, maximum=None):
    text = _s(values, name)
    if not INT_RE.match(text):
        errors.append(f"{name}='{text}' is not a whole number")
        return None
    value = int(text)
    if minimum is not None and value < minimum:
        errors.append(f"{name}={value} must be >= {minimum}")
        return None
    if maximum is not None and value > maximum:
        errors.append(f"{name}={value} must be <= {maximum}")
        return None
    return value


def _version_tuple(text):
    m = VERSION_RE.match(str(text or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


# ------------------------------------------------------------------------------
# Tenants
# ------------------------------------------------------------------------------
def parse_tenants(raw):
    """CONFLUENT_CPC_TENANTS -> ([{name, ingress, egress, max_partitions, admin}], errors).

    Entries are comma separated, each `name:ingressBps:egressBps:maxPartitions[:admin-user]`; an empty
    numeric field means "omit" (None). Names are Kubernetes DNS-1123 labels and must be unique.
    """
    tenants, errors, seen = [], [], set()
    text = "" if raw is None else str(raw).strip()
    if not text:
        return tenants, errors
    for n, entry in enumerate(text.split(","), 1):
        entry = entry.strip()
        if not entry:
            errors.append(f"CONFLUENT_CPC_TENANTS entry {n} is empty")
            continue
        parts = [p.strip() for p in entry.split(":")]
        if len(parts) not in (4, 5):
            errors.append(f"CONFLUENT_CPC_TENANTS entry '{entry}': expected "
                          "name:ingressBps:egressBps:maxPartitions[:admin-user]")
            continue
        name = parts[0]
        if not DNS1123_LABEL_RE.match(name):
            errors.append(f"CONFLUENT_CPC_TENANTS: tenant name '{name}' must be a DNS-1123 label "
                          "(lower-case letters, digits, '-', at most 63 characters)")
            continue
        if name in seen:
            errors.append(f"CONFLUENT_CPC_TENANTS: tenant '{name}' is listed twice")
            continue
        seen.add(name)
        nums = {}
        ok = True
        for label, value in (("ingress", parts[1]), ("egress", parts[2]), ("max_partitions", parts[3])):
            if value == "":
                nums[label] = None
            elif INT_RE.match(value) and int(value) > 0:
                nums[label] = int(value)
            else:
                errors.append(f"CONFLUENT_CPC_TENANTS: tenant '{name}' {label.replace('_', ' ')} '{value}' "
                              "must be a positive whole number or empty")
                ok = False
        admin = parts[4] if len(parts) == 5 else ""
        if admin and not PRINCIPAL_RE.match(admin):
            errors.append(f"CONFLUENT_CPC_TENANTS: tenant '{name}' admin user '{admin}' has characters "
                          "outside [A-Za-z0-9._@=-]")
            ok = False
        if ok:
            tenants.append({"name": name, "admin": admin or None, **nums})
    return tenants, errors


# ------------------------------------------------------------------------------
# check
# ------------------------------------------------------------------------------
def _check_bools(values, errors, warnings):
    for name in BOOL_VARS:
        if _s(values, name).lower() not in ("true", "false"):
            warnings.append(f"{name}='{_s(values, name)}' is not true|false - treated as false")


def _check_ir(values, errors, warnings):
    if not _flag(values, "CONFLUENT_CPC_INTELLIGENT_REPLICATION"):
        return
    before = len(errors)
    mx = _int(values, "CONFLUENT_CPC_IR_PUSH_MAX_THREADS", errors, minimum=1)
    per = _int(values, "CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER", errors, minimum=1)
    _int(values, "CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES", errors, minimum=1)
    if len(errors) == before and mx is not None and per is not None and per > mx:
        errors.append(f"CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER={per} must be <= "
                      f"CONFLUENT_CPC_IR_PUSH_MAX_THREADS={mx}")
    cp = _version_tuple(_s(values, "CONFLUENT_VERSION"))
    if cp is not None and cp < (8, 1):
        errors.append(f"Intelligent Replication needs Confluent Platform >= 8.1 "
                      f"(CONFLUENT_VERSION={_s(values, 'CONFLUENT_VERSION')})")


def _gateway_errors(values, flavor="cpc"):
    """Errors of the Gateway settings alone (render_gateway refuses on these)."""
    errors = []
    name = _g(values, flavor, "NAME")
    if not DNS1123_LABEL_RE.match(name) or len(name) > 63 - len("-config"):
        errors.append(f"{_gv(flavor, 'NAME')}='{name}' must be a DNS-1123 label of at most 56 characters")
    _int(values, _gv(flavor, "REPLICAS"), errors, minimum=1)
    brokers = _int(values, "CONFLUENT_BROKER_REPLICAS", errors, minimum=1)
    port = _int(values, _gv(flavor, "PORT"), errors, minimum=1, maximum=65535)
    admin = _int(values, _gv(flavor, "ADMIN_PORT"), errors, minimum=1, maximum=65535)
    if port is not None and brokers is not None:
        last = port + brokers
        if last > 65535:
            errors.append(f"{_gv(flavor, 'PORT')}={port} + {brokers} broker ports runs past 65535")
        elif admin is not None and port <= admin <= last:
            errors.append(f"{_gv(flavor, 'ADMIN_PORT')}={admin} collides with the route ports "
                          f"{port}-{last} (bootstrap + one per broker)")
    expose = _g(values, flavor, "EXPOSE").lower()
    if expose not in EXPOSE_CHOICES:
        errors.append(f"{_gv(flavor, 'EXPOSE')}='{_g(values, flavor, 'EXPOSE')}' "
                      f"must be one of {'|'.join(EXPOSE_CHOICES)}")
    for name in (_gv(flavor, "CPU_REQUEST"), _gv(flavor, "CPU_LIMIT"),
                 _gv(flavor, "MEM_REQUEST"), _gv(flavor, "MEM_LIMIT")):
        if not QUANTITY_RE.match(_s(values, name)):
            errors.append(f"{name}='{_s(values, name)}' is not a Kubernetes quantity")
    secret = _g(values, flavor, "LICENSE_SECRET")
    if not DNS1123_LABEL_RE.match(secret):
        errors.append(f"{_gv(flavor, 'LICENSE_SECRET')}='{secret}' must be a DNS-1123 label")
    return errors


def _check_gateway(values, errors, warnings, any_license):
    if not _flag(values, "CONFLUENT_CPC_GATEWAY_ENABLED"):
        return
    errors.extend(_gateway_errors(values))
    if not any_license:
        warnings.append(f"Gateway without a license key runs in trial mode: at most {TRIAL_ROUTE_LIMIT} routes")
    cp = _version_tuple(_s(values, "CONFLUENT_VERSION"))
    if cp is not None and cp < (8, 4):
        warnings.append(f"the Private Cloud Gateway is documented with Confluent Platform 8.4 "
                        f"(CONFLUENT_VERSION={_s(values, 'CONFLUENT_VERSION')})")
    if sasl_protocol(values) == "SASL_SSL":
        # UNVERIFIED: how the Gateway trusts the brokers' internal CA; v1 renders no TLS settings for it.
        warnings.append("Gateway to a SASL_SSL internal listener: the Gateway needs to trust the brokers' "
                        "internal CA, which v1 does not configure - check the Gateway logs after deploying")
    if _s(values, "CONFLUENT_CPC_GATEWAY_EXPOSE").lower() in ("loadbalancer", "nodeport"):
        warnings.append("Gateway exposed outside the cluster: the route still advertises the in-cluster "
                        "service host and ports, so external clients must reach that host and those ports")


def _check_mt(values, errors, warnings, cpc_license):
    tenants, terrs = parse_tenants(values.get("CONFLUENT_CPC_TENANTS"))
    errors.extend(terrs)
    if not _flag(values, "CONFLUENT_CPC_MULTI_TENANCY"):
        if tenants:
            warnings.append("CONFLUENT_CPC_TENANTS is ignored: CONFLUENT_CPC_MULTI_TENANCY is not true")
        return
    if deploy_mode(values) == "scripts":
        errors.append("Multi-Tenancy is documented only for Confluent for Kubernetes (operator mode, "
                      "CONFLUENT_DEPLOY_MODE=operator); scripts mode has no supported configuration for it")
        return
    if not _flag(values, "CONFLUENT_MDS_ENABLED"):
        errors.append("Multi-Tenancy needs RBAC with embedded MDS: set CONFLUENT_MDS_ENABLED=true")
    if _s(values, "CONFLUENT_SASL_PROTOCOL").upper() != "SASL_SSL":
        errors.append("Multi-Tenancy needs TLS on the internal listener: set CONFLUENT_SASL_PROTOCOL=SASL_SSL")
    if not _flag(values, "CONFLUENT_EXTERNAL_KAFKA_ENABLED"):
        errors.append("Multi-Tenancy needs the external TLS listener: set CONFLUENT_EXTERNAL_KAFKA_ENABLED=true")
    brokers = _int(values, "CONFLUENT_BROKER_REPLICAS", errors, minimum=1)
    if brokers is not None and brokers < 3:
        errors.append(f"Multi-Tenancy needs at least 3 brokers (CONFLUENT_BROKER_REPLICAS={brokers})")
    cp = _version_tuple(_s(values, "CONFLUENT_VERSION"))
    if cp is not None and cp < (8, 4):
        errors.append(f"Multi-Tenancy needs Confluent Platform >= 8.4 "
                      f"(CONFLUENT_VERSION={_s(values, 'CONFLUENT_VERSION')})")
    if not cpc_license:
        msg = f"Multi-Tenancy without a CPC license key allows at most {TRIAL_LKC_LIMIT} logical clusters"
        if len(tenants) > TRIAL_LKC_LIMIT:
            msg += f" - CONFLUENT_CPC_TENANTS lists {len(tenants)}"
        warnings.append(msg)


def check(values, license_present=False, cpc_license_present=False):
    """Validate a CPC config. values = plain var dict; the two flags say whether a key is set (never the key).

    license_present      CONFLUENT_LICENSE_KEY (the platform key) is set
    cpc_license_present  CONFLUENT_CPC_LICENSE_KEY is set
    """
    values = dict(values or {})
    errors, warnings = [], []
    any_license = bool(license_present) or bool(cpc_license_present)
    _check_bools(values, errors, warnings)
    if not cpc_license_present:
        if license_present:
            warnings.append("no CONFLUENT_CPC_LICENSE_KEY: using CONFLUENT_LICENSE_KEY - the CPC features "
                            "(Intelligent Replication, Multi-Tenancy, Gateway) need a CPC-entitled key")
        else:
            warnings.append("no CONFLUENT_CPC_LICENSE_KEY and no CONFLUENT_LICENSE_KEY: the brokers run on a "
                            "trial license and the CPC features stay disabled")
    _check_ir(values, errors, warnings)
    _check_mt(values, errors, warnings, bool(cpc_license_present))
    _check_gateway(values, errors, warnings, any_license)
    return {"errors": list(dict.fromkeys(errors)), "warnings": list(dict.fromkeys(warnings))}


def _raw_true(values, name):
    """The var as given is true (no default: an absent CPC block means CPC is off)."""
    raw = values.get(name)
    if isinstance(raw, bool):
        return raw
    return str(raw or "").strip().lower() == "true"


def check_cp(values, license_present=False, gateway_license_present=False):
    """Validate the plain-CP Gateway settings (flavor cp). The flags say whether a key is set (never the key).

    license_present          any key the Gateway gets (CONFLUENT_GATEWAY_LICENSE_KEY or CONFLUENT_LICENSE_KEY)
    gateway_license_present  CONFLUENT_GATEWAY_LICENSE_KEY is set
    """
    values = dict(values or {})
    errors, warnings = [], []
    for name in CP_BOOL_VARS:
        if _s(values, name).lower() not in ("true", "false"):
            warnings.append(f"{name}='{_s(values, name)}' is not true|false - treated as false")
    if not _flag(values, "CONFLUENT_GATEWAY_ENABLED"):
        return {"errors": [], "warnings": list(dict.fromkeys(warnings))}
    errors.extend(_gateway_errors(values, "cp"))
    any_license = bool(license_present) or bool(gateway_license_present)
    if not any_license:
        warnings.append(f"Gateway without a license key runs in trial mode: at most {TRIAL_ROUTE_LIMIT} routes")
    elif not gateway_license_present:
        # UNVERIFIED: how the Gateway treats a platform key without the Gateway add-on entitlement.
        warnings.append("no CONFLUENT_GATEWAY_LICENSE_KEY: the Gateway gets CONFLUENT_LICENSE_KEY, which must "
                        "include the Gateway add-on entitlement (1.1_gateway_apply.sh --trial runs it unlicensed)")
    cpc_on = _raw_true(values, "CONFLUENT_PRIVATE_CLOUD_ENABLED")
    if cpc_on and _raw_true(values, "CONFLUENT_CPC_GATEWAY_ENABLED"):
        if _g(values, "cp", "NAME") == _g(values, "cpc", "NAME"):
            errors.append(f"CONFLUENT_GATEWAY_NAME='{_g(values, 'cp', 'NAME')}' is also the Confluent Private Cloud "
                          "gateway's name (CONFLUENT_CPC_GATEWAY_NAME): both gateways need different names")
        if _g(values, "cp", "LICENSE_SECRET") == _g(values, "cpc", "LICENSE_SECRET"):
            errors.append(f"CONFLUENT_GATEWAY_LICENSE_SECRET='{_g(values, 'cp', 'LICENSE_SECRET')}' is also the "
                          "Confluent Private Cloud gateway's license secret (CONFLUENT_CPC_GATEWAY_LICENSE_SECRET)")
    if cpc_on:
        warnings.append("Confluent Private Cloud is enabled: the plain-CP gateway works next to it, but the "
                        "CPC-licensed gateway is the CONFLUENT_CPC_GATEWAY_* one (x.1_cpc_gateway.sh)")
    cp = _version_tuple(_s(values, "CONFLUENT_VERSION"))
    if cp is not None and cp < (8, 4):
        warnings.append(f"the Confluent Gateway add-on is documented with Confluent Platform 8.4 and CFK 3.4 "
                        f"(CONFLUENT_VERSION={_s(values, 'CONFLUENT_VERSION')})")
    if sasl_protocol(values) == "SASL_SSL":
        # UNVERIFIED: how the Gateway trusts the brokers' internal CA; v1 renders no TLS settings for it.
        warnings.append("Gateway to a SASL_SSL internal listener: the Gateway needs to trust the brokers' "
                        "internal CA, which v1 does not configure - check the Gateway logs after deploying")
    if _g(values, "cp", "EXPOSE").lower() in ("loadbalancer", "nodeport"):
        warnings.append("Gateway exposed outside the cluster: the route still advertises the in-cluster "
                        "service host and ports, so external clients must reach that host and those ports")
    return {"errors": list(dict.fromkeys(errors)), "warnings": list(dict.fromkeys(warnings))}


def check_gateway_cp(values):
    """Notebook entry (wave-2 contract 6): [(level, message)], level error|warn. Keys only as presence
    booleans CONFLUENT_GATEWAY_LICENSE_KEY_present / CONFLUENT_LICENSE_KEY_present; key values are ignored."""
    values = dict(values or {})
    gw_key = _raw_true(values, "CONFLUENT_GATEWAY_LICENSE_KEY_present")
    lic = gw_key or _raw_true(values, "CONFLUENT_LICENSE_KEY_present")
    plain = {k: v for k, v in values.items() if k in CP_ALLOWED_INPUT_VARS}
    result = check_cp(plain, license_present=lic, gateway_license_present=gw_key)
    return [("error", m) for m in result["errors"]] + [("warn", m) for m in result["warnings"]]


# ------------------------------------------------------------------------------
# Input doc
# ------------------------------------------------------------------------------
def _doc_vars(doc, flavor="cpc"):
    if not isinstance(doc, dict):
        raise CpcError(["the input must be a JSON object"])
    vars_ = doc.get("vars") or {}
    if not isinstance(vars_, dict):
        raise CpcError(["vars must be an object"])
    bad = sorted(n for n in vars_ if SECRET_VAR_RE.search(n) or n == "OCP_PASSWORD")
    if bad:
        raise CpcError([f"secret values must never reach confluent_cpc.py: {n}" for n in bad])
    allowed = CP_ALLOWED_INPUT_VARS if flavor == "cp" else ALLOWED_INPUT_VARS
    return {k: v for k, v in vars_.items() if k in allowed}


def _live(doc):
    live = doc.get("live") or {}
    if not isinstance(live, dict):
        raise CpcError(["live must be an object"])
    return live


def _bool_arg(text):
    if text is None:
        return None
    return str(text).strip().lower() == "true"


def input_from_env(environ, live=None, license_present=None, cpc_license_present=None, flavor="cpc",
                   gateway_license_present=None):
    """The input doc from an environment mapping. Reads only ALLOWED_INPUT_VARS (and key presence)."""
    live = dict(live or {})
    if flavor == "cp":
        if gateway_license_present is None:
            gateway_license_present = bool(str(environ.get("CONFLUENT_GATEWAY_LICENSE_KEY", "")).strip())
        if license_present is None:
            license_present = gateway_license_present \
                or bool(str(environ.get("CONFLUENT_LICENSE_KEY", "")).strip())
        return {
            "vars": {k: environ[k] for k in sorted(CP_ALLOWED_INPUT_VARS) if k in environ},
            "live": {
                "license_present": bool(license_present),
                "gateway_license_present": bool(gateway_license_present),
                "pull_secret_present": bool(live.get("pull_secret_present", False)),
                "cfk_init_image": live.get("cfk_init_image") or None,
            },
        }
    if cpc_license_present is None:
        cpc_license_present = bool(str(environ.get("CONFLUENT_CPC_LICENSE_KEY", "")).strip())
    if license_present is None:
        license_present = cpc_license_present or bool(str(environ.get("CONFLUENT_LICENSE_KEY", "")).strip())
    out_live = {
        "license_present": bool(license_present),
        "cpc_license_present": bool(cpc_license_present),
        "pull_secret_present": bool(live.get("pull_secret_present", False)),
        "cfk_init_image": live.get("cfk_init_image") or None,
    }
    return {
        "vars": {k: environ[k] for k in sorted(ALLOWED_INPUT_VARS) if k in environ},
        "live": out_live,
    }


# ------------------------------------------------------------------------------
# Rendering helpers
# ------------------------------------------------------------------------------
def _owner(values):
    """CFO_OWNER_ID, else cfo_owner_id's rule: ${MCM_CLUSTER:-local}.${PROJECT_CONFLUENT_SERVER}, label-safe."""
    given = _s(values, "CFO_OWNER_ID")
    if given:
        return given
    raw = f"{_s(values, 'MCM_CLUSTER') or 'local'}.{_s(values, 'PROJECT_CONFLUENT_SERVER')}"
    value = re.sub(r"[^A-Za-z0-9._-]", "-", raw)[:63]
    return re.sub(r"[^A-Za-z0-9]+$", "", re.sub(r"^[^A-Za-z0-9]+", "", value))


def _qualify(image):
    """docker.io/ prefix for a short Docker Hub name (CRI-O short-name resolution is not relied on)."""
    first = image.split("/", 1)[0]
    if "/" in image and ("." in first or ":" in first or first == "localhost"):
        return image
    return f"docker.io/{image}"


def gateway_image(values, flavor="cpc"):
    return _qualify(_g(values, flavor, "IMAGE") or str(catalog_value(_flavor(flavor)["image_path"])))


def gateway_init_image(values, live, flavor="cpc"):
    explicit = _g(values, flavor, "INIT_IMAGE") or live.get("cfk_init_image") \
        or _s(values, "CONFLUENT_OPERATOR_INIT_IMAGE")
    if explicit:
        return str(explicit)
    reg = _s(values, "CONFLUENT_REGISTRY") or "docker.io/confluentinc"
    return f"{reg}/confluent-init-container:{catalog_value('confluent/operator/cfk_init_tag')}"


def _namespace(values):
    ns = _s(values, "PROJECT_CONFLUENT_SERVER")
    if not ns:
        raise CpcError(["PROJECT_CONFLUENT_SERVER is not set"])
    return ns


def _node_ids(values, mode):
    """Broker node ids: scripts KAFKA_NODE_ID = ordinal + 1 (1..N); CFK 0..N-1."""
    n = int(_s(values, "CONFLUENT_BROKER_REPLICAS"))
    return list(range(1, n + 1)) if mode == "scripts" else list(range(0, n))


def gateway_config(values, mode, namespace, flavor="cpc"):
    """streamingDomains / routes / admin - the gateway.yaml body (scripts) or the Gateway CR spec part."""
    ids = _node_ids(values, mode)
    name = _g(values, flavor, "NAME")
    port = int(_g(values, flavor, "PORT"))
    proto = sasl_protocol(values)
    if mode == "scripts":
        # Clients of the scripts-mode platform bootstrap on the headless service; the listener named PLAINTEXT
        # speaks CONFLUENT_SASL_PROTOCOL when SASL is on (1.1_confluent_install.sh), so host:port is the same.
        endpoint = f"broker-headless.{namespace}.svc.cluster.local:{_s(values, 'CONFLUENT_BROKER_INTERNAL_PORT')}"
    else:
        # CFK: endpoint with the protocol prefix (contract 2).
        endpoint = f"{proto}://{KAFKA_CR}.{namespace}.svc.cluster.local:{CFK_INTERNAL_PORT}"
    # Passthrough (verified live on itz-bqahlr 2026-12-16, CFK 3.4.1): the client's SASL handshake is forwarded
    # to the brokers, which authenticate it. CFK requires route.security; type none renders clientAuth none,
    # while type plain makes the gateway terminate SASL itself (needs a jaasConfig, crashes without one).
    # Scripts mode (native gateway.yaml): no security / clientAuth on the route = passthrough.
    route = {
        "name": ROUTE_NAME,
        "endpoint": f"{name}.{namespace}.svc.cluster.local:{port}",
        "brokerIdentificationStrategy": {"type": "port"},
        "streamingDomain": {"name": STREAMING_DOMAIN, "bootstrapServerId": BOOTSTRAP_ID},
    }
    if mode != "scripts":
        route["security"] = {"client": {"authentication": {"type": "none"}}}
    return {
        "streamingDomains": [
            {
                "name": STREAMING_DOMAIN,
                "kafkaCluster": {
                    # UNVERIFIED: nodeIdRanges entry name is free text.
                    "nodeIdRanges": [{"name": "brokers", "start": ids[0], "end": ids[-1]}],
                    "bootstrapServers": [{"id": BOOTSTRAP_ID, "endpoint": endpoint}],
                },
            }
        ],
        "routes": [route],
        # UNVERIFIED: admin block field names (port, endpoints.metrics) for both modes.
        "admin": {"port": int(_g(values, flavor, "ADMIN_PORT")), "endpoints": {"metrics": True}},
    }


def _resources(values, flavor="cpc"):
    return {
        "requests": {"cpu": _g(values, flavor, "CPU_REQUEST"),
                     "memory": _g(values, flavor, "MEM_REQUEST")},
        "limits": {"cpu": _g(values, flavor, "CPU_LIMIT"),
                   "memory": _g(values, flavor, "MEM_LIMIT")},
    }


def _license_env(values, flavor="cpc"):
    return {
        "name": "GATEWAY_LICENSES",
        "valueFrom": {"secretKeyRef": {"name": _g(values, flavor, "LICENSE_SECRET"),
                                       "key": GATEWAY_LICENSE_KEY}},
    }


def _dump(obj):
    import yaml  # noqa: PLC0415 - only the render commands need PyYAML
    return yaml.safe_dump(obj, sort_keys=False, default_flow_style=False, width=4096)


def _scripts_labels(name, flavor="cpc"):
    return {
        "app.kubernetes.io/part-of": "confluent",
        COMPONENT_LABEL: _flavor(flavor)["component"],
        "app.kubernetes.io/name": name,
    }


def _cfk_labels(values, component):
    return {
        "app.kubernetes.io/part-of": "confluent",
        "confluent.ibm-scripts/installed-by": _owner(values),
        "confluent.ibm-scripts/deploy-mode": "operator",
        COMPONENT_LABEL: component,
    }


def _render_gateway_scripts(values, live, ns, flavor="cpc"):
    name = _g(values, flavor, "NAME")
    labels = _scripts_labels(name, flavor)
    selector = {"app.kubernetes.io/name": name, COMPONENT_LABEL: _flavor(flavor)["component"]}
    config_text = _dump({"gateway": {"name": name, **gateway_config(values, "scripts", ns, flavor)}})
    checksum = hashlib.sha256(config_text.encode("utf-8")).hexdigest()
    port = int(_g(values, flavor, "PORT"))
    admin = int(_g(values, flavor, "ADMIN_PORT"))
    ports = [("bootstrap", port)] + [(f"broker-{i}", port + n) for n, i in enumerate(_node_ids(values, "scripts"), 1)]
    ports.append(("admin", admin))
    env = [
        {"name": "GATEWAY_CONFIG_FILE", "value": GATEWAY_CONFIG_FILE},
        {"name": "GATEWAY_TMP_DIR", "value": GATEWAY_TMP_DIR},
    ]
    if live.get("license_present"):
        env.append(_license_env(values, flavor))
    pod_spec = {}
    pull = _s(values, "CONFLUENT_PULL_SECRET")
    if pull and live.get("pull_secret_present"):
        pod_spec["imagePullSecrets"] = [{"name": pull}]
    pod_spec["containers"] = [
        {
            "name": "gateway",
            "image": gateway_image(values, flavor),
            "env": env,
            "ports": [{"name": pname, "containerPort": p, "protocol": "TCP"} for pname, p in ports],
            "resources": _resources(values, flavor),
            # Image USER 1000, group-root writable paths: no runAsUser, so restricted-v2 assigns the UID.
            "securityContext": {
                "allowPrivilegeEscalation": False,
                "capabilities": {"drop": ["ALL"]},
                "runAsNonRoot": True,
                "seccompProfile": {"type": "RuntimeDefault"},
            },
            "livenessProbe": {
                "httpGet": {"path": "/livez", "port": admin},
                "initialDelaySeconds": 30,
                "periodSeconds": 10,
                "failureThreshold": 6,
            },
            "readinessProbe": {
                "tcpSocket": {"port": port},
                "initialDelaySeconds": 10,
                "periodSeconds": 10,
            },
            "volumeMounts": [
                {"name": "config", "mountPath": GATEWAY_CONFIG_DIR, "readOnly": True},
                {"name": "gateway-tmp", "mountPath": GATEWAY_TMP_DIR},
                {"name": "logs", "mountPath": GATEWAY_LOG_DIR},
            ],
        }
    ]
    pod_spec["volumes"] = [
        {"name": "config", "configMap": {"name": f"{name}-config"}},
        {"name": "gateway-tmp", "emptyDir": {}},
        {"name": "logs", "emptyDir": {}},
    ]
    expose = _g(values, flavor, "EXPOSE").lower()
    svc_type = {"internal": "ClusterIP", "loadbalancer": "LoadBalancer", "nodeport": "NodePort"}[expose]
    return [
        {
            "apiVersion": "v1",
            "kind": "ConfigMap",
            "metadata": {"name": f"{name}-config", "namespace": ns, "labels": labels},
            "data": {"gateway.yaml": config_text},
        },
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": name, "namespace": ns, "labels": labels},
            "spec": {
                "replicas": int(_g(values, flavor, "REPLICAS")),
                "selector": {"matchLabels": selector},
                "template": {
                    "metadata": {"labels": labels, "annotations": {CHECKSUM_ANNOTATION: checksum}},
                    "spec": pod_spec,
                },
            },
        },
        {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": name, "namespace": ns, "labels": labels},
            "spec": {
                "type": svc_type,
                "selector": selector,
                "ports": [{"name": pname, "port": p, "targetPort": p, "protocol": "TCP"} for pname, p in ports],
            },
        },
    ]


def _render_gateway_operator(values, live, ns, flavor="cpc"):
    name = _g(values, flavor, "NAME")
    image = {"application": gateway_image(values, flavor), "init": gateway_init_image(values, live, flavor)}
    pull = _s(values, "CONFLUENT_PULL_SECRET")
    if pull and live.get("pull_secret_present"):
        image["pullSecretRef"] = [pull]
    pod_template = {"podSecurityContext": {}, "resources": _resources(values, flavor)}
    if live.get("license_present"):
        # UNVERIFIED: podTemplate.envVars takes core/v1 EnvVar items (valueFrom.secretKeyRef).
        pod_template["envVars"] = [_license_env(values, flavor)]
    spec = {"replicas": int(_g(values, flavor, "REPLICAS")), "image": image,
            "podTemplate": pod_template}
    spec.update(gateway_config(values, "operator", ns, flavor))
    expose = _g(values, flavor, "EXPOSE").lower()
    if expose == "loadbalancer":
        spec["externalAccess"] = {"type": "loadBalancer"}   # UNVERIFIED: no further fields required
    elif expose == "nodeport":
        spec["externalAccess"] = {"type": "nodePort"}       # UNVERIFIED: no further fields required
    return [
        {
            "apiVersion": API_CFK,
            "kind": "Gateway",
            "metadata": {"name": name, "namespace": ns,
                         "labels": _cfk_labels(values, _flavor(flavor)["component"])},
            "spec": spec,
        }
    ]


def render_gateway(doc, mode, flavor="cpc"):
    """The Gateway objects for <mode> (scripts: ConfigMap, Deployment, Service; operator: the Gateway CR).
    flavor cpc (default): the CPC gateway; cp: the Confluent Gateway on plain CP (CONFLUENT_GATEWAY_*)."""
    if mode not in ("scripts", "operator"):
        raise CpcError([f"mode must be scripts or operator (got '{mode}')"])
    _flavor(flavor)
    values = _doc_vars(doc, flavor)
    live = _live(doc)
    ns = _namespace(values)
    errors = _gateway_errors(values, flavor)
    if flavor == "cp":
        errors += [m for m in check_cp(values)["errors"] if m not in errors]
    if errors:
        raise CpcError(errors)
    if mode == "scripts":
        return _render_gateway_scripts(values, live, ns, flavor)
    return _render_gateway_operator(values, live, ns, flavor)


def render_tenants(doc):
    """One LogicalKafkaCluster per CONFLUENT_CPC_TENANTS entry (+ a TenantAdmin ConfluentRolebinding when an
    admin user is given). Empty list without tenants."""
    values = _doc_vars(doc)
    _live(doc)
    tenants, errors = parse_tenants(values.get("CONFLUENT_CPC_TENANTS"))
    if errors:
        raise CpcError(errors)
    if not tenants:
        return []
    ns = _namespace(values)
    labels = _cfk_labels(values, TENANT_COMPONENT)
    objs = []
    for t in tenants:
        spec = {"name": t["name"], "kafkaClusterRef": {"kind": "Kafka", "name": KAFKA_CR, "namespace": ns}}
        quotas = {}
        if t["ingress"] is not None:
            quotas["ingressByteRate"] = t["ingress"]
        if t["egress"] is not None:
            quotas["egressByteRate"] = t["egress"]
        if quotas:
            spec["quotas"] = quotas
        if t["max_partitions"] is not None:
            spec["limits"] = {"maxPartitions": t["max_partitions"]}
        objs.append({
            "apiVersion": API_CFK,
            "kind": "LogicalKafkaCluster",
            "metadata": {"name": t["name"], "namespace": ns, "labels": labels},
            "spec": spec,
        })
        if t["admin"]:
            objs.append({
                "apiVersion": API_CFK,
                "kind": "ConfluentRolebinding",
                "metadata": {"name": f"{t['name']}-tenant-admin", "namespace": ns, "labels": labels},
                "spec": {
                    # Same principal / kafkaRestClassRef shape as confluentrolebinding.yaml.j2.
                    "principal": {"type": "user", "name": t["admin"]},
                    "role": "TenantAdmin",
                    # UNVERIFIED: kafkaClusterRef{kind: LogicalKafkaCluster} scopes the binding to the tenant.
                    "kafkaClusterRef": {"kind": "LogicalKafkaCluster", "name": t["name"]},
                    "kafkaRestClassRef": {"name": "default"},
                },
            })
    return objs


def write_objects(objs, out_dir):
    """Write one object per file + manifest.json into <out_dir> (stale *.yaml / manifest.json removed first).
    Returns the manifest list [{"file", "kind", "name"}]."""
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    for stale in [*target.glob("*.yaml"), target / "manifest.json"]:
        if stale.is_file():
            stale.unlink()
    manifest = []
    for n, obj in enumerate(objs, 1):
        kind = str(obj.get("kind", ""))
        name = str((obj.get("metadata") or {}).get("name", ""))
        fname = f"{n:02d}-{kind.lower()}-{name}.yaml"
        (target / fname).write_text(_dump(obj), encoding="utf-8", newline="\n")
        manifest.append({"file": fname, "kind": kind, "name": name})
    (target / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8", newline="\n")
    return manifest


# ------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------
def _read_stdin():
    try:
        return json.load(sys.stdin)
    except ValueError as exc:
        raise CpcError([f"input on stdin is not JSON: {exc}"]) from None


def _read_live(path):
    if not path:
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise CpcError([f"cannot read live JSON {path}: {exc}"]) from None
    if not isinstance(data, dict):
        raise CpcError([f"live JSON {path} must be an object"])
    return data


def main(argv=None):
    ap = argparse.ArgumentParser(prog="confluent_cpc.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p_li = sub.add_parser("list-inputs")
    p_env = sub.add_parser("input-from-env")
    p_env.add_argument("--live")
    p_chk = sub.add_parser("check")
    p_chk.add_argument("--from-env", action="store_true")
    p_chk.add_argument("--json", action="store_true")
    for p in (p_env, p_chk):
        p.add_argument("--license-present", choices=("true", "false"))
        p.add_argument("--cpc-license-present", choices=("true", "false"))
        p.add_argument("--gateway-license-present", choices=("true", "false"))
    p_gw = sub.add_parser("render-gateway")
    p_gw.add_argument("--mode", required=True, choices=("scripts", "operator"))
    p_gw.add_argument("--out", required=True)
    for p in (p_li, p_env, p_chk, p_gw):
        p.add_argument("--flavor", choices=tuple(FLAVORS), default="cpc")
    p_tn = sub.add_parser("render-tenants")
    p_tn.add_argument("--out", required=True)
    ns = ap.parse_args(argv)
    try:
        if ns.cmd == "list-inputs":
            for name in sorted(CP_ALLOWED_INPUT_VARS if ns.flavor == "cp" else ALLOWED_INPUT_VARS):
                print(name)
            return 0
        if ns.cmd == "input-from-env":
            doc = input_from_env(os.environ, _read_live(ns.live), _bool_arg(ns.license_present),
                                 _bool_arg(ns.cpc_license_present), flavor=ns.flavor,
                                 gateway_license_present=_bool_arg(ns.gateway_license_present))
            print(json.dumps(doc, indent=2))
            return 0
        if ns.cmd == "check" and ns.flavor == "cp":
            if ns.from_env:
                doc = input_from_env(os.environ, {}, _bool_arg(ns.license_present), flavor="cp",
                                     gateway_license_present=_bool_arg(ns.gateway_license_present))
            else:
                doc = _read_stdin()
            values = _doc_vars(doc, "cp")
            live = _live(doc)
            gw = _bool_arg(ns.gateway_license_present)
            gw = bool(live.get("gateway_license_present")) if gw is None else gw
            lic = _bool_arg(ns.license_present)
            lic = bool(live.get("license_present")) if lic is None else lic
            result = check_cp(values, license_present=lic, gateway_license_present=gw)
            if ns.json:
                print(json.dumps(result, indent=2))
            else:
                for msg in result["errors"]:
                    print(f"[ERROR] {msg}", file=sys.stderr)
                for msg in result["warnings"]:
                    print(f"[WARN] {msg}")
            return 1 if result["errors"] else 0
        if ns.cmd == "check":
            if ns.from_env:
                doc = input_from_env(os.environ, {}, _bool_arg(ns.license_present),
                                     _bool_arg(ns.cpc_license_present))
            else:
                doc = _read_stdin()
            values = _doc_vars(doc)
            live = _live(doc)
            lic = _bool_arg(ns.license_present)
            cpc = _bool_arg(ns.cpc_license_present)
            cpc = bool(live.get("cpc_license_present")) if cpc is None else cpc
            lic = bool(live.get("license_present")) if lic is None else lic
            # live.license_present = any key. check() reads it only when no CPC key is set, and then
            # "any key" is the platform key, so it can be passed as is.
            result = check(values, license_present=lic, cpc_license_present=cpc)
            if ns.json:
                print(json.dumps(result, indent=2))
            else:
                for msg in result["errors"]:
                    print(f"[ERROR] {msg}", file=sys.stderr)
                for msg in result["warnings"]:
                    print(f"[WARN] {msg}")
            return 1 if result["errors"] else 0
        doc = _read_stdin()
        objs = render_gateway(doc, ns.mode, ns.flavor) if ns.cmd == "render-gateway" else render_tenants(doc)
        manifest = write_objects(objs, ns.out)
        sys.stdout.write(json.dumps(manifest, indent=2) + "\n")
        return 0
    except CpcError as exc:
        for msg in exc.errors:
            print(f"[ERROR] {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
