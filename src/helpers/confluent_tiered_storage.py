#!/usr/bin/env python3
"""confluent_tiered_storage.py - Confluent Tiered Storage add-on: config rules and broker settings (pure).

Shared by install_confluent_tiered_storage_addon/ (through confluent_tiered_storage_helpers.sh), the scripts-mode
1.1_confluent_install.sh (broker env), the CFK renderer confluent_cfk_render.py and confluent_operator_config.py
(operator mode), and the vars-generation notebook. Contract: .claude/plans/confluent-addons-wave2/README.md §2.

CLI:
    confluent_tiered_storage.py list-inputs        # one allowed var name per line (never a key)
    confluent_tiered_storage.py check --from-env [--access-key-present B] [--secret-key-present B]
                                                   # [ERROR] lines on stderr, [WARN] lines on stdout; exit 1 on error
    confluent_tiered_storage.py overrides --from-env      # key=value lines (Kafka configOverrides.server)
    confluent_tiered_storage.py scripts-env --from-env    # scripts-mode broker env YAML lines (12-space "- name:")
    confluent_tiered_storage.py render-check --from-env [--secret-present B]
                                                   # the platform rules (what 1.1 / the renderer refuse); exit 1
B = true|false. --from-env reads only ALLOWED_INPUT_VARS; secret presence comes as flags (the shell knows it).
overrides / scripts-env print nothing when CONFLUENT_TIER_ENABLED is not true, and exit 1 (with [ERROR] lines)
when the platform rules fail.

Python API:
    check(values) -> [(level, message)]           level "error" | "warn"; secrets only as <VAR>_present booleans
    platform_rules(values, secret_present=None) -> (errors, warnings)   ([], []) when not enabled
    server_overrides(values) / tier_server_overrides(values) -> ["confluent.tier.feature=true", ...]
    scripts_env(values) -> [(ENV_NAME, value), ...]
    env_name(prop) -> KAFKA_... (cp-server docker translation)
    configured(values), enabled(values), cred_file_path(values), secret_name(values), metadata_rf(values)
    DEFAULTS, ALLOWED_INPUT_VARS, SECRET_VARS, CRED_FILE_KEY, CREDS_CHECKSUM_ANNOTATION
Deterministic, stdlib only.
"""

import argparse
import os
import re
import sys

PREFIX = "CONFLUENT_TIER_"
# Contract §2.1 defaults (the generator writes CONFLUENT_TIER_ENABLED="true").
DEFAULTS = {
    "CONFLUENT_TIER_ENABLED": "false",
    "CONFLUENT_TIER_CHAIN": "true",
    "CONFLUENT_TIER_BUCKET_SOURCE": "obc",
    "CONFLUENT_TIER_OBC_NAME": "confluent-tiered-storage",
    "CONFLUENT_TIER_OBC_STORAGE_CLASS": "openshift-storage.noobaa.io",
    "CONFLUENT_TIER_S3_BUCKET": "",
    "CONFLUENT_TIER_S3_ENDPOINT": "",
    "CONFLUENT_TIER_S3_REGION": "us-east-1",
    "CONFLUENT_TIER_S3_PREFIX": "",
    "CONFLUENT_TIER_S3_FORCE_PATH_STYLE": "true",
    "CONFLUENT_TIER_S3_SSE_ALGORITHM": "none",
    "CONFLUENT_TIER_CREDENTIALS_SECRET": "confluent-tier-s3-credentials",
    # false = opt-in per topic (x.1_tier_topic.sh --enable). true tiered every new non-compacted topic incl.
    # Confluent internal metrics/telemetry topics; the upload burst OOM-killed the NooBaa pv-pool pod (409 InvalidBucketState).
    "CONFLUENT_TIER_ENABLE_DEFAULT": "false",
    "CONFLUENT_TIER_HOTSET_MS": "86400000",
    "CONFLUENT_TIER_METADATA_RF": "",
}
SECRET_VARS = ("CONFLUENT_TIER_S3_ACCESS_KEY", "CONFLUENT_TIER_S3_SECRET_KEY")
PLATFORM_DEFAULTS = {
    "CONFLUENT_BROKER_REPLICAS": "3",
    "CONFLUENT_VERSION": "",
    "CONFLUENT_DEPLOY_MODE": "",
    "PROJECT_CONFLUENT_SERVER": "",
}
SECRET_VAR_RE = re.compile(r"(_PASSWORD|_PASS|_SECRET_KEY|_ACCESS_KEY|_LICENSE_KEY|_TOKEN|_CREDS|_API_KEY|_KEY)$")
ALLOWED_INPUT_VARS = frozenset(DEFAULTS) | frozenset(PLATFORM_DEFAULTS)
assert not [v for v in ALLOWED_INPUT_VARS if SECRET_VAR_RE.search(v)]
assert all(SECRET_VAR_RE.search(v) for v in SECRET_VARS)

CRED_FILE_KEY = "s3-credentials.properties"
MOUNT_ROOT = "/mnt/secrets"
CREDS_CHECKSUM_ANNOTATION = "confluent.ibm-scripts/tier-creds-checksum"
BUCKET_SCRIPT = "install_confluent_tiered_storage_addon/1.1_tier_bucket.sh"
SOURCES = ("obc", "existing")
SSE_CHOICES = ("none", "AES256", "aws:kms")
BOOL_VARS = ("CONFLUENT_TIER_ENABLED", "CONFLUENT_TIER_CHAIN", "CONFLUENT_TIER_S3_FORCE_PATH_STYLE",
             "CONFLUENT_TIER_ENABLE_DEFAULT")
MIN_CP = (7, 6)

DNS1123_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
DNS1123_SUBDOMAIN_RE = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
S3_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
ENDPOINT_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?(/[^\s]*)?$")
REGION_RE = re.compile(r"^[A-Za-z0-9-]+$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9!_.*'()/-]+$")
VERSION_RE = re.compile(r"^(\d+)\.(\d+)")
NOOBAA_WARNING = ("tiered storage: ODF / NooBaa (MCG) is not on Confluent's list of certified object stores - "
                  "it speaks the S3 API and works best-effort, but Confluent does not support that combination")


# ------------------------------------------------------------------------------
# Value access
# ------------------------------------------------------------------------------
def _raw(values, name):
    raw = (values or {}).get(name)
    if isinstance(raw, bool):
        raw = "true" if raw else "false"
    return "" if raw is None else str(raw).strip()


def _s(values, name):
    """The trimmed value; missing or empty -> the default (§2.1 / platform)."""
    text = _raw(values, name)
    return text if text else DEFAULTS.get(name, PLATFORM_DEFAULTS.get(name, ""))


def _flag(values, name):
    return _s(values, name).lower() == "true"


def configured(values):
    """True when any CONFLUENT_TIER_* var is present at all (the add-on's block exists)."""
    return any(str(k).startswith(PREFIX) for k in (values or {}))


def enabled(values):
    return _flag(values, "CONFLUENT_TIER_ENABLED")


def source(values):
    return _s(values, "CONFLUENT_TIER_BUCKET_SOURCE").lower()


def secret_name(values):
    return _s(values, "CONFLUENT_TIER_CREDENTIALS_SECRET")


def cred_file_path(values):
    return f"{MOUNT_ROOT}/{secret_name(values)}/{CRED_FILE_KEY}"


def secret_missing_message(secret):
    return f"tiered storage: secret {secret} missing - run {BUCKET_SCRIPT}"


def _int(text):
    return int(text) if re.match(r"^-?[0-9]+$", text or "") else None


def _brokers(values):
    n = _int(_s(values, "CONFLUENT_BROKER_REPLICAS"))
    return n if n is not None and n >= 1 else None


def metadata_rf(values):
    """CONFLUENT_TIER_METADATA_RF, else min(3, CONFLUENT_BROKER_REPLICAS)."""
    given = _int(_s(values, "CONFLUENT_TIER_METADATA_RF"))
    if given is not None:
        return given
    brokers = _brokers(values)
    return min(3, brokers) if brokers else 3


def sse_algorithm(values):
    text = _s(values, "CONFLUENT_TIER_S3_SSE_ALGORITHM")
    for choice in SSE_CHOICES:
        if text.lower() == choice.lower():
            return choice
    return text


def _version(values):
    m = VERSION_RE.match(_s(values, "CONFLUENT_VERSION"))
    return (int(m.group(1)), int(m.group(2))) if m else None


def _present(values, name):
    raw = (values or {}).get(f"{name}_present")
    if isinstance(raw, str):
        return raw.strip().lower() == "true"
    if raw is None and _raw(values, name):   # a caller that passed the value itself (tests, notebook drafts)
        return True
    return bool(raw)


# ------------------------------------------------------------------------------
# Rules
# ------------------------------------------------------------------------------
def _config_errors(values):
    """Errors of the settings themselves (both the notebook check and the platform rules)."""
    errors = []
    src = source(values)
    if src not in SOURCES:
        errors.append(f"tiered storage: CONFLUENT_TIER_BUCKET_SOURCE='{_s(values, 'CONFLUENT_TIER_BUCKET_SOURCE')}' "
                      f"must be one of {'|'.join(SOURCES)}")
    if src == "obc":
        name = _s(values, "CONFLUENT_TIER_OBC_NAME")
        if not DNS1123_LABEL_RE.match(name):
            errors.append(f"tiered storage: CONFLUENT_TIER_OBC_NAME='{name}' must be a DNS-1123 label "
                          "(lower-case letters, digits, '-', at most 63 characters)")
        if not _s(values, "CONFLUENT_TIER_OBC_STORAGE_CLASS"):
            errors.append("tiered storage: CONFLUENT_TIER_OBC_STORAGE_CLASS is empty")
    if src == "existing":
        if not _s(values, "CONFLUENT_TIER_S3_BUCKET"):
            errors.append("tiered storage: CONFLUENT_TIER_BUCKET_SOURCE=existing needs CONFLUENT_TIER_S3_BUCKET")
        for name in SECRET_VARS:
            if not _present(values, name):
                errors.append(f"tiered storage: CONFLUENT_TIER_BUCKET_SOURCE=existing needs {name}")
    bucket = _s(values, "CONFLUENT_TIER_S3_BUCKET")
    if bucket and not S3_BUCKET_RE.match(bucket):
        errors.append(f"tiered storage: CONFLUENT_TIER_S3_BUCKET='{bucket}' is not a valid S3 bucket name")
    endpoint = _s(values, "CONFLUENT_TIER_S3_ENDPOINT")
    if endpoint and not ENDPOINT_RE.match(endpoint):
        errors.append(f"tiered storage: CONFLUENT_TIER_S3_ENDPOINT='{endpoint}' must be an http(s)://host[:port] URL")
    region = _s(values, "CONFLUENT_TIER_S3_REGION")
    if not REGION_RE.match(region):
        errors.append(f"tiered storage: CONFLUENT_TIER_S3_REGION='{region}' must be a non-empty region name "
                      "(e.g. us-east-1)")
    prefix = _s(values, "CONFLUENT_TIER_S3_PREFIX")
    if prefix and (prefix.startswith("/") or not PREFIX_RE.match(prefix)):
        errors.append(f"tiered storage: CONFLUENT_TIER_S3_PREFIX='{prefix}' must not start with '/' and may hold "
                      "only letters, digits and !_.*'()/-")
    if sse_algorithm(values) not in SSE_CHOICES:
        errors.append(f"tiered storage: CONFLUENT_TIER_S3_SSE_ALGORITHM='{_s(values, 'CONFLUENT_TIER_S3_SSE_ALGORITHM')}'"
                      f" must be one of {'|'.join(SSE_CHOICES)}")
    hotset = _int(_s(values, "CONFLUENT_TIER_HOTSET_MS"))
    if hotset is None or hotset < -1:
        errors.append(f"tiered storage: CONFLUENT_TIER_HOTSET_MS='{_s(values, 'CONFLUENT_TIER_HOTSET_MS')}' must be "
                      "a whole number of milliseconds >= 0 (or -1 = no limit)")
    rf_text = _s(values, "CONFLUENT_TIER_METADATA_RF")
    if rf_text:
        rf = _int(rf_text)
        brokers = _brokers(values)
        if rf is None or rf < 1:
            errors.append(f"tiered storage: CONFLUENT_TIER_METADATA_RF='{rf_text}' must be a whole number >= 1")
        elif brokers is not None and rf > brokers:
            errors.append(f"tiered storage: CONFLUENT_TIER_METADATA_RF={rf} is larger than "
                          f"CONFLUENT_BROKER_REPLICAS={brokers}")
    secret = secret_name(values)
    if not DNS1123_LABEL_RE.match(secret):
        errors.append(f"tiered storage: CONFLUENT_TIER_CREDENTIALS_SECRET='{secret}' must be a DNS-1123 label")
    cp = _version(values)
    if cp is not None and cp < MIN_CP:
        errors.append(f"tiered storage: needs Confluent Platform >= {MIN_CP[0]}.{MIN_CP[1]} "
                      f"(CONFLUENT_VERSION={_s(values, 'CONFLUENT_VERSION')})")
    return errors


def platform_rules(values, secret_present=None):
    """(errors, warnings) the platform install refuses on; ([], []) when CONFLUENT_TIER_ENABLED is not true.

    secret_present: whether the derived credentials Secret exists (None = not known, not checked). The CFK renderer
    and confluent_operator_config.tier_platform_rules use these exact messages."""
    if not enabled(values):
        return [], []
    errors = [e for e in _config_errors(values)
              if not any(n in e for n in SECRET_VARS)]   # the keys only matter to 1.1_tier_bucket.sh
    if not _s(values, "CONFLUENT_TIER_S3_BUCKET"):
        errors.append(f"tiered storage: CONFLUENT_TIER_S3_BUCKET is empty - run {BUCKET_SCRIPT}")
    if secret_present is False:
        errors.append(secret_missing_message(secret_name(values)))
    return list(dict.fromkeys(errors)), []


def check(values):
    """[(level, message)] for a Tiered Storage config (notebook, 1.0_tier_preflight.sh). The master switch is not
    consulted: the rules check the config as given. Secrets come only as <VAR>_present booleans."""
    values = dict(values or {})
    out = [("error", e) for e in _config_errors(values)]
    for name in BOOL_VARS:
        if _s(values, name).lower() not in ("true", "false"):
            out.append(("warn", f"tiered storage: {name}='{_s(values, name)}' is not true|false - treated as false"))
    src = source(values)
    endpoint = _s(values, "CONFLUENT_TIER_S3_ENDPOINT")
    if src == "obc":
        out.append(("warn", NOOBAA_WARNING))
    if endpoint.startswith("https://") and "amazonaws.com" not in endpoint:
        # UNVERIFIED: the brokers' default JVM truststore; v1 mounts no S3 truststore (confluent.tier.s3.ssl.*).
        out.append(("warn", "tiered storage: an https endpoint other than AWS needs its certificate trusted by the "
                            "brokers' JVM - v1 configures no S3 truststore (an in-cluster http endpoint avoids it)"))
    if sse_algorithm(values) == "aws:kms" and endpoint:
        out.append(("warn", "tiered storage: CONFLUENT_TIER_S3_SSE_ALGORITHM=aws:kms with a non-AWS endpoint is "
                            "rarely supported by S3-compatible stores - use none"))
    # CONFLUENT_TIER_ENABLE_DEFAULT=false is the default (opt-in per topic, x.1_tier_topic.sh --enable): no finding.
    return list(dict.fromkeys(out))


# ------------------------------------------------------------------------------
# Broker settings (§2.2) - same list in both modes
# ------------------------------------------------------------------------------
def server_overrides(values):
    """key=value lines for the brokers; [] when the add-on is not enabled."""
    if not enabled(values):
        return []
    endpoint = _s(values, "CONFLUENT_TIER_S3_ENDPOINT")
    prefix = _s(values, "CONFLUENT_TIER_S3_PREFIX")
    lines = [
        "confluent.tier.feature=true",
        f"confluent.tier.enable={'true' if _flag(values, 'CONFLUENT_TIER_ENABLE_DEFAULT') else 'false'}",
        "confluent.tier.backend=S3",
        f"confluent.tier.s3.bucket={_s(values, 'CONFLUENT_TIER_S3_BUCKET')}",
        f"confluent.tier.s3.region={_s(values, 'CONFLUENT_TIER_S3_REGION')}",
    ]
    if prefix:
        lines.append(f"confluent.tier.s3.prefix={prefix}")
    if endpoint:
        lines += [f"confluent.tier.s3.aws.endpoint.override={endpoint}", "confluent.tier.s3.ipv6.enabled=false"]
    lines += [
        "confluent.tier.s3.force.path.style.access="
        f"{'true' if _flag(values, 'CONFLUENT_TIER_S3_FORCE_PATH_STYLE') else 'false'}",
        # UNVERIFIED: "none" accepted by cp-server 8.4 (docs list AES256 | aws:kms | none); NooBaa SSE untested.
        f"confluent.tier.s3.sse.algorithm={sse_algorithm(values)}",
        f"confluent.tier.s3.cred.file.path={cred_file_path(values)}",
        f"confluent.tier.local.hotset.ms={_s(values, 'CONFLUENT_TIER_HOTSET_MS')}",
        f"confluent.tier.metadata.replication.factor={metadata_rf(values)}",
    ]
    return lines


tier_server_overrides = server_overrides


def env_name(prop):
    """cp-server docker translation: KAFKA_ + upper(prop) with '-' -> '___', '_' -> '__', '.' -> '_'."""
    table = {"-": "___", "_": "__", ".": "_"}
    return "KAFKA_" + "".join(table.get(ch, ch) for ch in prop).upper()


def scripts_env(values):
    out = []
    for line in server_overrides(values):
        key, _, value = line.partition("=")
        out.append((env_name(key), value))
    return out


def scripts_env_yaml(values):
    """The env items in the style of _license_env in 1.1_confluent_install.sh (no leading/trailing newline)."""
    lines = []
    for name, value in scripts_env(values):
        lines.append(f"            - name: {name}")
        lines.append("              value: '" + value.replace("'", "''") + "'")
    return "\n".join(lines)


# ------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------
def _env_values(environ, access_present=None, secret_present_key=None):
    values = {k: environ[k] for k in sorted(ALLOWED_INPUT_VARS) if k in environ}
    for name, flag in ((SECRET_VARS[0], access_present), (SECRET_VARS[1], secret_present_key)):
        if flag is None:
            flag = bool(str(environ.get(name, "")).strip())
        values[f"{name}_present"] = bool(flag)
    return values


def _b(text):
    return None if text is None else str(text).strip().lower() == "true"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="confluent_tiered_storage.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list-inputs")
    for name in ("check", "overrides", "scripts-env", "render-check"):
        p = sub.add_parser(name)
        p.add_argument("--from-env", action="store_true")
        p.add_argument("--access-key-present")
        p.add_argument("--secret-key-present")
        p.add_argument("--secret-present")
    a = ap.parse_args(argv)
    if a.cmd == "list-inputs":
        print("\n".join(sorted(ALLOWED_INPUT_VARS)))
        return 0
    values = _env_values(os.environ, _b(a.access_key_present), _b(a.secret_key_present))
    if a.cmd == "check":
        findings = check(values)
        for level, msg in findings:
            if level == "error":
                print(f"[ERROR] {msg}", file=sys.stderr)
            else:
                print(f"[WARN] {msg}")
        return 1 if any(level == "error" for level, _ in findings) else 0
    errors, warnings = platform_rules(values, _b(a.secret_present))
    for w in warnings:
        print(f"[WARN] {w}", file=sys.stderr)
    if errors:
        for e in errors:
            print(f"[ERROR] {e}", file=sys.stderr)
        return 1
    if a.cmd == "overrides":
        lines = server_overrides(values)
        if lines:
            print("\n".join(lines))
    elif a.cmd == "scripts-env":
        text = scripts_env_yaml(values)
        if text:
            print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
