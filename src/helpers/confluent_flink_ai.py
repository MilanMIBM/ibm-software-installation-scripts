#!/usr/bin/env python3
"""confluent_flink_ai.py - Flink AI add-on: config rules, CMF Helm values, model servers, statement defaults, SQL.

Items 1 + 2 of the Confluent add-ons wave 2 (contract .claude/plans/confluent-addons-wave2/README.md section 5):
the AI_FORECAST / AI_DETECT_ANOMALIES time-series functions (cp-flink-models model servers + the
cp-flink-ai-detect-anomalies UDF jar as a CMF artifact) and LLM inference (CREATE MODEL / ML_PREDICT, provider
openai). Shared by install_confluent_platform_flink_addon/flink_ai_addon/ (through confluent_flink_ai_helpers.sh),
1.1_flink_install.sh, the CFK renderer (statement defaults of the FlinkEnvironment CR) and the vars-generation
notebook (check()).

Pure: no cluster call, no secret value ever read (secrets arrive only as <VAR>_present booleans).

CLI:
    confluent_flink_ai.py list-inputs                    # one allowed var name per line (never a secret)
    confluent_flink_ai.py check [--from-env] [--json]    # input doc on stdin (or the env); [ERROR] lines on stderr,
                                                         # [WARN] lines on stdout; exit 1 on any error
    confluent_flink_ai.py cmf-values --from-env --out F [--secret NAME] [--pin-worker-uid]
                                                         # the CMF Helm values file (no key values in it);
                                                         # exit 3 (nothing written) when the add-on is off
    confluent_flink_ai.py env-post-body --env-json F --out F --from-env
                                                         # CMF environment POST body with the ai.models.* statement
                                                         # defaults merged in; exit 3 when nothing changes
    confluent_flink_ai.py statement-defaults --from-env [--out F]
                                                         # the environment statementDefaults JSON; exit 3 when None
    confluent_flink_ai.py render-models --from-env --out DIR [--pull-secret-present B]
                                                         # one object per file + manifest.json (CPC layout)
    confluent_flink_ai.py sql <kind> [--env E] [--artifact A] [--name N] [--model M] [--secret-id S]
                              [--system-prompt-env VAR] [--prompt TEXT] [--function F]
                                                         # kinds: create-function drop-function forecast-table
                                                         # forecast-test drop-forecast-table create-model drop-model
                                                         # predict-test predict-test-view drop-predict-test-view
                                                         # show-models show-functions
    confluent_flink_ai.py allowed-endpoint URL           # the allow-list entry for a model endpoint (exit 1: invalid)
    confluent_flink_ai.py endpoint-allowed URL LIST      # exit 0 when LIST (comma separated) allows URL
    confluent_flink_ai.py maven-url COORDS [--repo URL]  # the .jar URL of group:artifact:version
    confluent_flink_ai.py digest --algo sha1|sha256 FILE # hex digest
    confluent_flink_ai.py llm-secret --name N --endpoint URL --key-env VAR
                                                         # stdout: the CMF Secret JSON (the key is read from the
                                                         # environment variable VAR, never from argv)
    confluent_flink_ai.py model-names                    # the models of FLINK_AI_MODELS from the env, one per line

Input doc (JSON): {"vars": {"FLINK_AI_ENABLED": "true", ...}}  - names from ALLOWED_INPUT_VARS plus the
<SECRET>_present booleans; a secret-looking var name is refused.

Python API (notebook, renderer, tests):
    check(values) -> [(level, message), ...]       level in {"error", "warn"}; contract section 6 signature
    statement_defaults(values) -> dict | None      None unless FLINK_AI_ENABLED=true
    cmf_values(values, secret=None) -> dict        raises FlinkAiError when bucket/endpoint are missing
    model_server_objects(values, pull_secret_present=False) -> [object dict, ...]
    models(values) -> [str]
    DEFAULTS, ALLOWED_INPUT_VARS, MODEL_CHOICES, FlinkAiError
"""

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))

try:
    from .version_catalog import catalog_value
except ImportError:
    sys.path.insert(0, HERE)
    try:
        from version_catalog import catalog_value  # type: ignore[no-redef]
    except ImportError:  # pragma: no cover - the catalog ships with this module
        def catalog_value(path, default=None):  # type: ignore[no-redef]
            return default


# ------------------------------------------------------------------------------
# Constants
# ------------------------------------------------------------------------------
MODEL_CHOICES = ("ttm", "flowstate", "patchtst")
# Hugging Face sources (docs set-up-ai-functions.html, air-gapped models): MODEL -> (repo, revision).
MODEL_SOURCES = {
    "ttm": ("ibm-granite/granite-timeseries-ttm-r3", "7b070728ff280ee2bb682bd8dfbe71da21ca2c7c"),
    "flowstate": ("ibm-research/flowstate", "940580f969036cfca514cdff725f7b02c03e1bcf"),
    "patchtst": ("ibm-granite/granite-timeseries-patchtst-fm-r1", "151f9c6d576281b95c2ff784d0863bd3f12c80f1"),
}
MODEL_PORT = 8080
MODEL_STARTUP_FAILURES = 360      # x 5 s = 1800 s first-start window (download + load)
MODEL_PROGRESS_DEADLINE = 1800    # Deployment progressDeadlineSeconds (k8s default 600 s < the 900 s enable wait)
MODEL_PATH = "/v1/forecast"
MODEL_PREFIX = "flink-ai-model-"
MODEL_COMPONENT = "flink-ai-model"
NETWORK_POLICY_NAME = "flink-ai-model-servers"
ADDON_LABEL = "confluent.ibm-scripts/addon"
ADDON_VALUE = "flink-ai"
PART_OF = "confluent-flink"
HF_CACHE = "/home/appuser/.cache/huggingface"
FUNCTIONS = (
    ("AI_FORECAST", "io.confluent.cpflink.udf.ai.AIForecastFunction"),
    ("AI_DETECT_ANOMALIES", "io.confluent.cpflink.udf.ai.AIDetectAnomaliesFunction"),
)
MAVEN_REPO = "https://packages.confluent.io/maven"
EXISTING_SECRET_DEFAULT = "cmf-artifacts-s3"
S3_KEY_ID = "AWS_ACCESS_KEY_ID"
S3_KEY_SECRET = "AWS_SECRET_ACCESS_KEY"
TEST_TABLE = "flink_ai_test_readings"
OFF_EXIT = 3

# Section 5.1 defaults (repeated in the generator and the notebook).
DEFAULTS = {
    "FLINK_AI_ENABLED": "false",
    "FLINK_AI_CHAIN": "true",
    "FLINK_AI_COMPUTE_POOL": "cp-pool-ai",
    "FLINK_AI_MODELS": "ttm",
    "FLINK_AI_MODELS_IMAGE": "",               # empty = catalog flink/ai_models_image
    "FLINK_AI_MODEL_REPLICAS": "1",
    "FLINK_AI_MODEL_CPU_REQUEST": "1",
    "FLINK_AI_MODEL_CPU_LIMIT": "4",
    "FLINK_AI_MODEL_MEM_REQUEST": "1Gi",
    "FLINK_AI_MODEL_MEM_LIMIT": "3Gi",
    "FLINK_AI_MODEL_CACHE_SIZE": "5Gi",        # "" = emptyDir (empty means emptyDir here, not "default")
    "FLINK_AI_MODEL_CACHE_STORAGE_CLASS": "",
    "FLINK_AI_FUNCTIONS": "true",
    "FLINK_AI_FUNCTIONS_JAR": "",              # empty = catalog flink/ai_functions_jar
    "FLINK_AI_FUNCTIONS_JAR_FILE": "",
    "FLINK_AI_ARTIFACT_NAME": "ai-functions.jar",
    "FLINK_AI_ARTIFACTS_BUCKET_SOURCE": "obc",
    "FLINK_AI_ARTIFACTS_OBC_NAME": "cmf-artifacts",
    "FLINK_AI_ARTIFACTS_S3_BUCKET": "",
    "FLINK_AI_ARTIFACTS_S3_ENDPOINT": "",
    "FLINK_AI_ARTIFACTS_SECRET": "",
    "FLINK_AI_COMPILE_WORKERS": "1",
    "FLINK_AI_NETWORK_POLICY": "true",
    "FLINK_AI_LLM_ENABLED": "false",
    "FLINK_AI_LLM_ALLOWED_ENDPOINTS": "",
    "FLINK_AI_LLM_MODEL_NAME": "",
    "FLINK_AI_LLM_ENDPOINT": "",
    "FLINK_AI_LLM_MODEL": "",
    "FLINK_AI_LLM_SYSTEM_PROMPT": "",
}
# Vars whose empty value is meaningful (not replaced by the default).
EMPTY_MEANS_EMPTY = ("FLINK_AI_MODEL_CACHE_SIZE",)
SECRET_VARS = ("FLINK_AI_ARTIFACTS_S3_ACCESS_KEY", "FLINK_AI_ARTIFACTS_S3_SECRET_KEY", "FLINK_AI_LLM_API_KEY")
PLATFORM_DEFAULTS = {
    "PROJECT_CONFLUENT_FLINK": "",
    "FLINK_ENVIRONMENT": "cp-env",
    "FLINK_IMAGE_REGISTRY": "",
    "FLINK_CMF_CHART_VERSION": "",
    "CONFLUENT_PULL_SECRET": "",
    "CONFLUENT_DEPLOY_MODE": "",
}
SECRET_VAR_RE = re.compile(r"(_PASSWORD|_PASS|_SECRET_KEY|_ACCESS_KEY|_API_KEY|_LICENSE_KEY|_TOKEN|_CREDS)$")
PRESENT_FLAGS = tuple(f"{n}_present" for n in SECRET_VARS)
ALLOWED_INPUT_VARS = frozenset(DEFAULTS) | frozenset(PLATFORM_DEFAULTS)
assert not [v for v in ALLOWED_INPUT_VARS if SECRET_VAR_RE.search(v)]

BOOL_VARS = ("FLINK_AI_ENABLED", "FLINK_AI_CHAIN", "FLINK_AI_FUNCTIONS", "FLINK_AI_NETWORK_POLICY",
             "FLINK_AI_LLM_ENABLED")
DNS1123_LABEL_RE = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
INT_RE = re.compile(r"^[0-9]+$")
QUANTITY_RE = re.compile(r"^[0-9]+(\.[0-9]+)?(m|k|M|G|T|Ki|Mi|Gi|Ti)?$")
MAVEN_RE = re.compile(r"^[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+:[A-Za-z0-9_.-]+$")
ARTIFACT_RE = re.compile(r"^[A-Za-z0-9_-]+\.jar$")          # ends .jar, exactly one dot (CMF rule)
SQL_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
VERSION_RE = re.compile(r"^(\d+)\.(\d+)")


class FlinkAiError(Exception):
    def __init__(self, errors):
        super().__init__("; ".join(errors))
        self.errors = list(errors)


# ------------------------------------------------------------------------------
# Value access
# ------------------------------------------------------------------------------
def _s(values, name):
    """The trimmed string value of <name>; missing or empty -> the default (EMPTY_MEANS_EMPTY: missing only)."""
    raw = values.get(name)
    if isinstance(raw, bool):
        raw = "true" if raw else "false"
    if raw is None:
        return DEFAULTS.get(name, PLATFORM_DEFAULTS.get(name, ""))
    text = str(raw).strip()
    if text == "" and name not in EMPTY_MEANS_EMPTY:
        return DEFAULTS.get(name, PLATFORM_DEFAULTS.get(name, ""))
    return text


def _flag(values, name):
    return _s(values, name).lower() == "true"


def _present(values, name):
    v = values.get(f"{name}_present")
    if isinstance(v, str):
        return v.strip().lower() == "true"
    return bool(v)


def enabled(values):
    return _flag(values, "FLINK_AI_ENABLED")


def llm_enabled(values):
    return enabled(values) and _flag(values, "FLINK_AI_LLM_ENABLED")


def _split(text):
    return [p.strip() for p in str(text or "").split(",") if p.strip()]


def models(values):
    """FLINK_AI_MODELS as a de-duplicated, lower-case list (unknown names kept: check() reports them)."""
    out = []
    for m in _split(_s(values, "FLINK_AI_MODELS")):
        m = m.lower()
        if m not in out:
            out.append(m)
    return out


def namespace(values):
    return _s(values, "PROJECT_CONFLUENT_FLINK")


def model_service(model):
    return f"{MODEL_PREFIX}{model}"


def model_url(model, ns):
    return f"http://{model_service(model)}.{ns}.svc.cluster.local:{MODEL_PORT}{MODEL_PATH}"


def models_image(values):
    given = _s(values, "FLINK_AI_MODELS_IMAGE")
    image = given or str(catalog_value("flink/ai_models_image", default="confluentinc/cp-flink-models:1.0.0"))
    if given:
        return image
    registry = _s(values, "FLINK_IMAGE_REGISTRY").rstrip("/")
    if registry:
        return f"{registry}/{image.rsplit('/', 1)[-1]}"
    # Fully qualified: OpenShift may refuse short names.
    first = image.split("/", 1)[0]
    if "." in first or ":" in first or first == "localhost":
        return image
    return f"docker.io/{image}"


def functions_jar(values):
    return _s(values, "FLINK_AI_FUNCTIONS_JAR") or str(
        catalog_value("flink/ai_functions_jar", default="io.confluent.flink:cp-flink-ai-detect-anomalies:1.0.0"))


def artifacts_secret(values):
    """The Secret (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY) CMF and the AI pool read the bucket with."""
    given = _s(values, "FLINK_AI_ARTIFACTS_SECRET")
    if given:
        return given
    if _s(values, "FLINK_AI_ARTIFACTS_BUCKET_SOURCE").lower() == "existing":
        return EXISTING_SECRET_DEFAULT
    return _s(values, "FLINK_AI_ARTIFACTS_OBC_NAME")


def maven_url(coords, repo=MAVEN_REPO):
    if not MAVEN_RE.match(coords or ""):
        raise FlinkAiError([f"'{coords}' is not group:artifact:version"])
    group, artifact, version = coords.split(":")
    return f"{repo.rstrip('/')}/{group.replace('.', '/')}/{artifact}/{version}/{artifact}-{version}.jar"


def _version_tuple(text):
    m = VERSION_RE.match(str(text or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


# ------------------------------------------------------------------------------
# Endpoints (cmf.sql.models.allowedEndpoints rules, chart values 2.5.1 comment)
# ------------------------------------------------------------------------------
_BAD_PATH_RE = re.compile(r"(//|;|%2f|%5c|%3b|%25)", re.IGNORECASE)


def _url_errors(url, what):
    errors = []
    try:
        parts = urlsplit(url)
    except ValueError:
        return [f"{what} '{url}' is not a URL"]
    if parts.scheme not in ("http", "https") or not parts.hostname:
        errors.append(f"{what} '{url}' must be an http(s) URL with a host")
        return errors
    if parts.username or parts.password or "@" in parts.netloc:
        errors.append(f"{what} '{url}' must not carry user info")
    if parts.query or parts.fragment or "?" in url or "#" in url:
        errors.append(f"{what} '{url}' must not have a query or a fragment")
    try:
        parts.port
    except ValueError:
        errors.append(f"{what} '{url}' has an invalid port")
    path = parts.path or ""
    if _BAD_PATH_RE.search(path) or "\\" in path:
        errors.append(f"{what} '{url}' has '//', ';' or an encoded '/', '\\', ';' or '%' in its path")
    if any(seg in (".", "..") for seg in path.split("/")):
        errors.append(f"{what} '{url}' has a '.' or '..' path segment")
    return errors


def allowed_entry_errors(entry):
    """Errors CMF would refuse to start on (an allow-list entry)."""
    return _url_errors(entry, "FLINK_AI_LLM_ALLOWED_ENDPOINTS entry")


def model_endpoint_errors(url):
    errors = _url_errors(url, "model endpoint")
    if not errors and not (urlsplit(url).path.rstrip("/").endswith("chat/completions")
                           or urlsplit(url).path.rstrip("/").endswith("embeddings")):
        errors.append(f"model endpoint '{url}' must end with chat/completions or embeddings")
    return errors


def _origin(parts):
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme.lower(), (parts.hostname or "").lower(), port


def allowed_entry_for(url):
    """The allow-list entry for a model endpoint: scheme://host[:port] + the path without the trailing
    chat/completions or embeddings (e.g. http://llm.eval.svc:8080/v1/chat/completions -> http://llm.eval.svc:8080/v1)."""
    errors = model_endpoint_errors(url)
    if errors:
        raise FlinkAiError(errors)
    parts = urlsplit(url)
    path = parts.path.rstrip("/")
    for tail in ("/chat/completions", "/embeddings"):
        if path.endswith(tail):
            path = path[: -len(tail)]
            break
    return f"{parts.scheme}://{parts.netloc}{path}"


def endpoint_allowed(url, entries):
    """True when one of <entries> allows <url> (scheme, host and port equal; path equal or below)."""
    try:
        u = urlsplit(url)
    except ValueError:
        return False
    if model_endpoint_errors(url):
        return False
    upath = u.path.rstrip("/")
    for entry in entries:
        if allowed_entry_errors(entry):
            continue
        e = urlsplit(entry)
        if _origin(e) != _origin(u):
            continue
        epath = e.path.rstrip("/")
        if epath == "" or upath == epath or upath.startswith(epath + "/"):
            return True
    return False


# ------------------------------------------------------------------------------
# check (notebook signature: [(level, message)])
# ------------------------------------------------------------------------------
def _int(values, name, errors, minimum=None):
    text = _s(values, name)
    if not INT_RE.match(text):
        errors.append(f"{name}='{text}' is not a whole number")
        return None
    value = int(text)
    if minimum is not None and value < minimum:
        errors.append(f"{name}={value} must be >= {minimum}")
        return None
    return value


def check(values):
    """Validate a Flink AI config. values = plain var dict (str/bool values); secrets only as <VAR>_present.

    Returns [(level, message), ...], level "error" or "warn". The master switch is not consulted: the rules
    check the config as given.
    """
    values = dict(values or {})
    errors, warnings = [], []
    for name in BOOL_VARS:
        if _s(values, name).lower() not in ("true", "false"):
            warnings.append(f"{name}='{_s(values, name)}' is not true|false - treated as false")

    names = models(values)
    if not names:
        errors.append("FLINK_AI_MODELS is empty: list at least one of " + ", ".join(MODEL_CHOICES))
    for m in names:
        if m not in MODEL_CHOICES:
            errors.append(f"FLINK_AI_MODELS: unknown model '{m}' (choose from {', '.join(MODEL_CHOICES)})")
    if "patchtst" in names:
        # UNVERIFIED: the docs give no patchtst sizing; its download is about 1 GB.
        warnings.append("patchtst: the docs give no sizing for it (about 1 GB download) - watch the model "
                        "server memory against FLINK_AI_MODEL_MEM_LIMIT")

    pool = _s(values, "FLINK_AI_COMPUTE_POOL")
    if not DNS1123_LABEL_RE.match(pool):
        errors.append(f"FLINK_AI_COMPUTE_POOL='{pool}' must be a DNS-1123 label")
    replicas = _int(values, "FLINK_AI_MODEL_REPLICAS", errors, minimum=1)
    for name in ("FLINK_AI_MODEL_CPU_REQUEST", "FLINK_AI_MODEL_CPU_LIMIT", "FLINK_AI_MODEL_MEM_REQUEST",
                 "FLINK_AI_MODEL_MEM_LIMIT"):
        if not QUANTITY_RE.match(_s(values, name)):
            errors.append(f"{name}='{_s(values, name)}' is not a Kubernetes quantity")
    cache = _s(values, "FLINK_AI_MODEL_CACHE_SIZE")
    if cache and not QUANTITY_RE.match(cache):
        errors.append(f"FLINK_AI_MODEL_CACHE_SIZE='{cache}' is not a Kubernetes quantity (empty = emptyDir)")
    if cache and replicas is not None and replicas > 1:
        warnings.append(f"FLINK_AI_MODEL_REPLICAS={replicas} with a cache PVC: the claim is ReadWriteOnce, so all "
                        "replicas must land on one node - set FLINK_AI_MODEL_CACHE_SIZE=\"\" (emptyDir) to spread them")
    sc = _s(values, "FLINK_AI_MODEL_CACHE_STORAGE_CLASS")
    if sc and not re.match(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$", sc):
        errors.append(f"FLINK_AI_MODEL_CACHE_STORAGE_CLASS='{sc}' is not a valid StorageClass name")

    workers = _int(values, "FLINK_AI_COMPILE_WORKERS", errors, minimum=0)
    if _flag(values, "FLINK_AI_FUNCTIONS"):
        if workers == 0:
            errors.append("FLINK_AI_COMPILE_WORKERS=0: statements that use the AI functions compile only on "
                          "compile workers - set at least 1")
        jar = functions_jar(values)
        if not _s(values, "FLINK_AI_FUNCTIONS_JAR_FILE") and not MAVEN_RE.match(jar):
            errors.append(f"FLINK_AI_FUNCTIONS_JAR='{jar}' is not Maven group:artifact:version")
        art = _s(values, "FLINK_AI_ARTIFACT_NAME")
        if not ARTIFACT_RE.match(art):
            errors.append(f"FLINK_AI_ARTIFACT_NAME='{art}' must end with .jar and contain exactly one dot")

    source = _s(values, "FLINK_AI_ARTIFACTS_BUCKET_SOURCE").lower()
    if source not in ("obc", "existing"):
        errors.append(f"FLINK_AI_ARTIFACTS_BUCKET_SOURCE='{source}' must be obc or existing")
    elif source == "obc":
        obc = _s(values, "FLINK_AI_ARTIFACTS_OBC_NAME")
        if not DNS1123_LABEL_RE.match(obc):
            errors.append(f"FLINK_AI_ARTIFACTS_OBC_NAME='{obc}' must be a DNS-1123 label")
    else:
        if not _s(values, "FLINK_AI_ARTIFACTS_S3_BUCKET"):
            errors.append("FLINK_AI_ARTIFACTS_BUCKET_SOURCE=existing needs FLINK_AI_ARTIFACTS_S3_BUCKET")
        endpoint = _s(values, "FLINK_AI_ARTIFACTS_S3_ENDPOINT")
        if not endpoint:
            errors.append("FLINK_AI_ARTIFACTS_BUCKET_SOURCE=existing needs FLINK_AI_ARTIFACTS_S3_ENDPOINT")
        if not _s(values, "FLINK_AI_ARTIFACTS_SECRET") and not (
                _present(values, "FLINK_AI_ARTIFACTS_S3_ACCESS_KEY")
                and _present(values, "FLINK_AI_ARTIFACTS_S3_SECRET_KEY")):
            errors.append("FLINK_AI_ARTIFACTS_BUCKET_SOURCE=existing needs FLINK_AI_ARTIFACTS_S3_ACCESS_KEY and "
                          "FLINK_AI_ARTIFACTS_S3_SECRET_KEY (or FLINK_AI_ARTIFACTS_SECRET naming a Secret)")
    endpoint = _s(values, "FLINK_AI_ARTIFACTS_S3_ENDPOINT")
    if endpoint and _url_errors(endpoint, "FLINK_AI_ARTIFACTS_S3_ENDPOINT"):
        errors.extend(_url_errors(endpoint, "FLINK_AI_ARTIFACTS_S3_ENDPOINT"))
    bucket = _s(values, "FLINK_AI_ARTIFACTS_S3_BUCKET")
    if bucket and not re.match(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", bucket):
        errors.append(f"FLINK_AI_ARTIFACTS_S3_BUCKET='{bucket}' is not a valid S3 bucket name")
    secret = _s(values, "FLINK_AI_ARTIFACTS_SECRET")
    if secret and not DNS1123_LABEL_RE.match(secret):
        errors.append(f"FLINK_AI_ARTIFACTS_SECRET='{secret}' must be a DNS-1123 label")

    cmf = _version_tuple(_s(values, "FLINK_CMF_CHART_VERSION"))
    if cmf is not None and cmf < (2, 5):
        errors.append(f"Flink AI needs CMF 2.5 or later (FLINK_CMF_CHART_VERSION={_s(values, 'FLINK_CMF_CHART_VERSION')})")

    allowed = _split(_s(values, "FLINK_AI_LLM_ALLOWED_ENDPOINTS"))
    for entry in allowed:
        errors.extend(allowed_entry_errors(entry))
    if _flag(values, "FLINK_AI_LLM_ENABLED"):
        name = _s(values, "FLINK_AI_LLM_MODEL_NAME")
        if name:
            if not SQL_NAME_RE.match(name):
                errors.append(f"FLINK_AI_LLM_MODEL_NAME='{name}' must be a SQL identifier ([A-Za-z][A-Za-z0-9_]*)")
            llm_ep = _s(values, "FLINK_AI_LLM_ENDPOINT")
            if not llm_ep:
                errors.append("FLINK_AI_LLM_MODEL_NAME is set: FLINK_AI_LLM_ENDPOINT is required")
            else:
                errors.extend(model_endpoint_errors(llm_ep))
                if not model_endpoint_errors(llm_ep) and not endpoint_allowed(llm_ep, allowed):
                    warnings.append(f"FLINK_AI_LLM_ENDPOINT is not covered by FLINK_AI_LLM_ALLOWED_ENDPOINTS - "
                                    f"x.1_flink_ai_llm_model.sh adds {allowed_entry_for(llm_ep)} (CMF restarts)")
            if not _s(values, "FLINK_AI_LLM_MODEL"):
                errors.append("FLINK_AI_LLM_MODEL_NAME is set: FLINK_AI_LLM_MODEL (the provider's model id) is required")
            if not _present(values, "FLINK_AI_LLM_API_KEY"):
                warnings.append("no FLINK_AI_LLM_API_KEY: CREATE MODEL needs an api-key - set a dummy value for an "
                                "unauthenticated endpoint")
        elif not allowed:
            warnings.append("FLINK_AI_LLM_ENABLED=true without FLINK_AI_LLM_ALLOWED_ENDPOINTS: no model endpoint "
                            "is allowed until one is listed (x.1_flink_ai_llm_model.sh --create adds it)")
    if not _flag(values, "FLINK_AI_NETWORK_POLICY"):
        warnings.append("FLINK_AI_NETWORK_POLICY=false: the model servers have no authentication and accept "
                        "calls from every namespace")
    out = [("error", m) for m in dict.fromkeys(errors)]
    out += [("warn", m) for m in dict.fromkeys(warnings)]
    return out


# ------------------------------------------------------------------------------
# CMF Helm values (1.1_flink_install.sh -f cmf-ai-values.yaml)
# ------------------------------------------------------------------------------
def _s3_env(secret):
    return [
        {"name": S3_KEY_ID, "valueFrom": {"secretKeyRef": {"name": secret, "key": S3_KEY_ID}}},
        {"name": S3_KEY_SECRET, "valueFrom": {"secretKeyRef": {"name": secret, "key": S3_KEY_SECRET}}},
    ]


def cmf_values(values, secret=None, pin_worker_uid=False):
    """The CMF chart values that turn on the environment catalog, artifact storage, compile workers and (LLM)
    the model endpoint allow list. Key values never appear: CMF expands ${AWS_*} from extraEnv secretKeyRefs.

    pin_worker_uid: the Helm Flink operator path (scripts mode, anyuid SCC). The chart's compile-worker pod sets
    runAsNonRoot without a numeric uid and the cp-cmf image names its user, so without an SCC that assigns a uid
    the worker cannot start; the uid/fsGroup 1001 the CMF pod keeps in that mode are pinned on the worker too."""
    errors = []
    bucket = _s(values, "FLINK_AI_ARTIFACTS_S3_BUCKET")
    endpoint = _s(values, "FLINK_AI_ARTIFACTS_S3_ENDPOINT")
    if not bucket:
        errors.append("FLINK_AI_ARTIFACTS_S3_BUCKET is empty - run flink_ai_addon/1.1_flink_ai_enable.sh (bucket step)")
    if not endpoint:
        errors.append("FLINK_AI_ARTIFACTS_S3_ENDPOINT is empty - run flink_ai_addon/1.1_flink_ai_enable.sh (bucket step)")
    elif _url_errors(endpoint, "FLINK_AI_ARTIFACTS_S3_ENDPOINT"):
        errors.extend(_url_errors(endpoint, "FLINK_AI_ARTIFACTS_S3_ENDPOINT"))
    workers_text = _s(values, "FLINK_AI_COMPILE_WORKERS")
    if not INT_RE.match(workers_text):
        errors.append(f"FLINK_AI_COMPILE_WORKERS='{workers_text}' is not a whole number")
    allowed = _split(_s(values, "FLINK_AI_LLM_ALLOWED_ENDPOINTS")) if llm_enabled(values) else []
    for entry in allowed:
        errors.extend(allowed_entry_errors(entry))
    if errors:
        raise FlinkAiError(errors)
    secret = secret or artifacts_secret(values)
    sql = {"environmentCatalog": {"enabled": True}}
    if allowed:
        sql["models"] = {"allowedEndpoints": allowed}
    doc = {
        "cmf": {
            "sql": sql,
            "artifacts": {
                "enabled": True,
                "basePath": f"s3a://{bucket}/cmf",
                "configuration": {
                    "fs.s3a.endpoint": endpoint,
                    # UNVERIFIED: NooBaa ignores the region; some S3A versions need one with a custom endpoint.
                    "fs.s3a.endpoint.region": "us-east-1",
                    "fs.s3a.path.style.access": "true",
                    "fs.s3a.access.key": "${" + S3_KEY_ID + "}",
                    "fs.s3a.secret.key": "${" + S3_KEY_SECRET + "}",
                },
            },
            "statementService": {
                # Workers do not inherit the top-level extraEnv (chart 2.5.1 values comment).
                "workers": {"count": int(workers_text), "extraEnv": _s3_env(secret)},
            },
        },
        "extraEnv": _s3_env(secret),
    }
    if pin_worker_uid:
        # UNVERIFIED (scripts mode only): workerDeploymentOverrides deep-merges onto the worker Deployment.
        doc["workerDeploymentOverrides"] = {"spec": {"template": {"spec": {
            "securityContext": {"runAsUser": 1001, "fsGroup": 1001}}}}}
    return doc


# ------------------------------------------------------------------------------
# Statement defaults (environment statementDefaults; both CLI and CFK paths)
# ------------------------------------------------------------------------------
def statement_defaults(values):
    """{"interactive": {"flinkConfiguration": {...}}, "detached": {...}} with ai.models.<m>.endpoint per model,
    or None when the add-on is not enabled (or no namespace / no valid model is known)."""
    if not enabled(values):
        return None
    ns = namespace(values)
    names = [m for m in models(values) if m in MODEL_CHOICES]
    if not ns or not names:
        return None
    conf = {f"ai.models.{m}.endpoint": model_url(m, ns) for m in names}
    return {"interactive": {"flinkConfiguration": dict(conf)}, "detached": {"flinkConfiguration": dict(conf)}}


# CMF environment fields a POST /cmf/api/v1/environments accepts (it rejects created_time,
# updated_time, secrets, metadata, status - live CMF 2.5.1).
ENV_WRITABLE_FIELDS = ("name", "kubernetesNamespace", "kubernetesClusterName", "flinkApplicationDefaults",
                       "computePoolDefaults", "statementDefaults")


def env_post_body(env_doc, desired):
    """The POST body that sets the Flink AI statement defaults on an existing CMF environment.

    Live itz-bqahlr (CFK 3.4.1, CMF 2.5.1): FlinkEnvironment.spec.statementDefaults is accepted by the
    CRD but never reaches CMF (the CMF environment keeps statementDefaults null), so the cfk resource mode
    also writes them over REST. Only the ai.models.* keys are replaced; every other default is kept.
    desired=None removes the ai.models.* keys. Returns None when nothing changes."""
    body = {k: env_doc[k] for k in ENV_WRITABLE_FIELDS if env_doc.get(k) is not None}
    current = env_doc.get("statementDefaults") or {}
    new = {}
    for block in ("interactive", "detached"):
        cur = (current.get(block) or {})
        conf = {k: v for k, v in ((cur.get("flinkConfiguration") or {}).items()) if not k.startswith("ai.models.")}
        conf.update(((desired or {}).get(block) or {}).get("flinkConfiguration") or {})
        entry = {k: v for k, v in cur.items() if k != "flinkConfiguration" and v is not None}
        if conf:
            entry["flinkConfiguration"] = conf
        if entry:
            new[block] = entry
    old = {b: {k: v for k, v in (current.get(b) or {}).items() if v is not None} for b in ("interactive", "detached")}
    old = {b: e for b, e in old.items() if e}
    if new == old:
        return None
    if new:
        body["statementDefaults"] = new
    else:
        body["statementDefaults"] = {"interactive": {"flinkConfiguration": {}}, "detached": {"flinkConfiguration": {}}}
    return body

# ------------------------------------------------------------------------------
# Model servers (Deployment + Service + PVC per model, one NetworkPolicy)
# ------------------------------------------------------------------------------
def _labels(model=None):
    labels = {"app.kubernetes.io/part-of": PART_OF, "app.kubernetes.io/component": MODEL_COMPONENT,
              ADDON_LABEL: ADDON_VALUE}
    if model:
        labels["app.kubernetes.io/name"] = model_service(model)
    return labels


def model_server_objects(values, pull_secret_present=False):
    errors = [m for lvl, m in check(values) if lvl == "error" and (
        m.startswith("FLINK_AI_MODEL") or m.startswith("FLINK_AI_MODELS"))]
    ns = namespace(values)
    if not ns:
        errors.append("PROJECT_CONFLUENT_FLINK is not set")
    if errors:
        raise FlinkAiError(errors)
    image = models_image(values)
    replicas = int(_s(values, "FLINK_AI_MODEL_REPLICAS"))
    cache = _s(values, "FLINK_AI_MODEL_CACHE_SIZE")
    sc = _s(values, "FLINK_AI_MODEL_CACHE_STORAGE_CLASS")
    pull = _s(values, "CONFLUENT_PULL_SECRET")
    objs = []
    for m in models(values):
        name = model_service(m)
        labels = _labels(m)
        selector = {"app.kubernetes.io/name": name, "app.kubernetes.io/component": MODEL_COMPONENT}
        if cache:
            pvc = {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": cache}}}
            if sc:
                pvc["storageClassName"] = sc
            objs.append({"apiVersion": "v1", "kind": "PersistentVolumeClaim",
                         "metadata": {"name": f"{name}-cache", "namespace": ns, "labels": labels},
                         "spec": pvc})
            cache_volume = {"name": "hf-cache", "persistentVolumeClaim": {"claimName": f"{name}-cache"}}
        else:
            cache_volume = {"name": "hf-cache", "emptyDir": {}}
        pod = {}
        if pull and pull_secret_present:
            pod["imagePullSecrets"] = [{"name": pull}]
        pod["containers"] = [{
            "name": "model-server",
            "image": image,
            "env": [
                {"name": "MODEL", "value": m},
                # UNVERIFIED (OpenShift random UID): BentoML's home moved to the writable /tmp emptyDir instead of
                # /home/appuser/bentoml, so nothing in the image is hidden by a volume.
                {"name": "BENTOML_HOME", "value": "/tmp/bentoml"},
            ],
            "ports": [{"name": "http", "containerPort": MODEL_PORT, "protocol": "TCP"}],
            # Docs manifest: ready once the model is downloaded and loaded (first start: minutes). The startup
            # probe holds the first-start window (360 x 5 s = 1800 s, above the 900 s enable wait); after that the
            # readiness probe only tracks a running server.
            "startupProbe": {"httpGet": {"path": "/readyz", "port": MODEL_PORT},
                             "periodSeconds": 5, "failureThreshold": MODEL_STARTUP_FAILURES},
            "readinessProbe": {"httpGet": {"path": "/readyz", "port": MODEL_PORT},
                               "periodSeconds": 5, "failureThreshold": 120},
            "resources": {
                "requests": {"cpu": _s(values, "FLINK_AI_MODEL_CPU_REQUEST"),
                             "memory": _s(values, "FLINK_AI_MODEL_MEM_REQUEST")},
                # The server runs one thread per CPU of the limit.
                "limits": {"cpu": _s(values, "FLINK_AI_MODEL_CPU_LIMIT"),
                           "memory": _s(values, "FLINK_AI_MODEL_MEM_LIMIT")},
            },
            # Image USER 1000: no runAsUser, restricted-v2 assigns the UID.
            "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]},
                                "runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
            "volumeMounts": [{"name": "hf-cache", "mountPath": HF_CACHE},
                             {"name": "tmp", "mountPath": "/tmp"}],
        }]
        pod["volumes"] = [cache_volume, {"name": "tmp", "emptyDir": {}}]
        # Default progressDeadlineSeconds is 600 s: a slow first download would flip the rollout to
        # ProgressDeadlineExceeded before the 900 s enable wait ends.
        spec = {"replicas": replicas, "progressDeadlineSeconds": MODEL_PROGRESS_DEADLINE,
                "selector": {"matchLabels": selector},
                "template": {"metadata": {"labels": labels}, "spec": pod}}
        if cache:
            # A ReadWriteOnce claim: the old pod must let go before the new one mounts it.
            spec["strategy"] = {"type": "Recreate"}
        objs.append({"apiVersion": "apps/v1", "kind": "Deployment",
                     "metadata": {"name": name, "namespace": ns, "labels": labels}, "spec": spec})
        objs.append({"apiVersion": "v1", "kind": "Service",
                     "metadata": {"name": name, "namespace": ns, "labels": labels},
                     "spec": {"selector": selector,
                              "ports": [{"name": "http", "port": MODEL_PORT, "targetPort": MODEL_PORT,
                                         "protocol": "TCP"}]}})
    if _flag(values, "FLINK_AI_NETWORK_POLICY"):
        # The model servers have no authentication: only pods of the Flink namespace may call them.
        objs.append({"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                     "metadata": {"name": NETWORK_POLICY_NAME, "namespace": ns, "labels": _labels()},
                     "spec": {"podSelector": {"matchLabels": {"app.kubernetes.io/component": MODEL_COMPONENT}},
                              "policyTypes": ["Ingress"],
                              "ingress": [{"from": [{"podSelector": {}}],
                                           "ports": [{"protocol": "TCP", "port": MODEL_PORT}]}]}})
    return objs


def _dump(obj):
    import yaml  # noqa: PLC0415 - only the render commands need PyYAML
    return yaml.safe_dump(obj, sort_keys=False, default_flow_style=False, width=4096)


def write_objects(objs, out_dir):
    """One object per file + manifest.json (stale *.yaml / manifest.json removed first), as confluent_cpc.py."""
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
# SQL text (one statement each: CMF accepts exactly one per submission)
# ------------------------------------------------------------------------------
def _lit(text):
    return "'" + str(text).replace("'", "''") + "'"


def _ident(name):
    if not SQL_NAME_RE.match(name or ""):
        raise FlinkAiError([f"'{name}' is not a SQL identifier ([A-Za-z][A-Za-z0-9_]*)"])
    return f"`{name}`"


def function_class(function):
    for name, cls in FUNCTIONS:
        if name == function:
            return cls
    raise FlinkAiError([f"unknown function '{function}' (one of {', '.join(n for n, _ in FUNCTIONS)})"])


def sql_create_function(function, env, artifact):
    if not ARTIFACT_RE.match(artifact or ""):
        raise FlinkAiError([f"artifact '{artifact}' must end with .jar and contain exactly one dot"])
    return (f"CREATE FUNCTION IF NOT EXISTS {function} AS {_lit(function_class(function))} "
            f"USING JAR {_lit(f'cmf://{env}/{artifact}')}")


def sql_drop_function(function):
    function_class(function)
    return f"DROP FUNCTION IF EXISTS {function}"


def sql_forecast_table(rows=120):
    # Docs example (AI_FORECAST), bounded: a finite datagen sequence instead of 10000 rows.
    return (f"CREATE TABLE IF NOT EXISTS {TEST_TABLE} ("
            "id BIGINT, "
            "ts AS CAST(TIMESTAMPADD(SECOND, CAST(id AS INT), TIMESTAMP '2026-01-01 00:00:00') AS TIMESTAMP(3)), "
            "WATERMARK FOR ts AS ts"
            ") WITH ('connector'='datagen','fields.id.kind'='sequence','fields.id.start'='1',"
            f"'fields.id.end'='{int(rows)}','rows-per-second'='20')")


def sql_forecast_test(model="ttm"):
    if model not in MODEL_CHOICES:
        raise FlinkAiError([f"unknown model '{model}'"])
    return ("SELECT id, v, CARDINALITY(f.forecast) AS steps, f.forecast[1].mean AS next_mean, "
            "f.forecast[1].q10 AS next_q10, f.forecast[1].q90 AS next_q90 "
            "FROM (SELECT id, v, "
            f"AI_FORECAST(v, ts, JSON_OBJECT('model' VALUE {_lit(model)})) "
            "OVER (ORDER BY ts RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS f "
            "FROM (SELECT id, ts, CAST(10 + 5*SIN(2*PI()*id/24) + 0.3*SIN(id*1.7) AS DOUBLE) AS v "
            f"FROM {TEST_TABLE}))")


def sql_drop_forecast_table():
    return f"DROP TABLE IF EXISTS {TEST_TABLE}"


def sql_create_model(name, model, secret_id, system_prompt=""):
    opts = [("provider", "openai"), ("credentials-secret-id", secret_id), ("model", model)]
    if system_prompt:
        opts.append(("system-prompt", system_prompt))
    with_ = ", ".join(f"{_lit(k)}={_lit(v)}" for k, v in opts)
    return f"CREATE MODEL {_ident(name)} INPUT (prompt STRING) OUTPUT (response STRING) WITH ({with_})"


def sql_drop_model(name):
    return f"DROP MODEL {_ident(name)}"


def predict_test_view(name):
    """The view x.1 --test reads from. ML_PREDICT takes a (qualified) table NAME only - live CMF 2.5.1 /
    Flink 2.3 rejects TABLE (VALUES ...) AS t(prompt) with a parse error - so the prompt goes into a view."""
    return f"flink_ai_llm_test_{re.sub(r'[^A-Za-z0-9_]', '_', name)}"


def sql_predict_test_view(name, prompt):
    return (f"CREATE VIEW {_ident(predict_test_view(name))} AS "
            f"SELECT * FROM (VALUES ({_lit(prompt)})) AS t(prompt)")


def sql_drop_predict_test_view(name):
    return f"DROP VIEW IF EXISTS {_ident(predict_test_view(name))}"


def sql_predict_test(name, prompt=None):
    return (f"SELECT * FROM ML_PREDICT(TABLE {_ident(predict_test_view(name))}, "
            f"MODEL {_ident(name)}, DESCRIPTOR(prompt))")


def llm_secret_id(name):
    """CMF Secret / EnvironmentSecretMapping name of an LLM model (DNS-safe)."""
    _ident(name)
    return re.sub(r"[^a-z0-9-]", "-", name.lower()).strip("-") + "-credentials"


def llm_secret(name, endpoint, api_key):
    errors = model_endpoint_errors(endpoint)
    if errors:
        raise FlinkAiError(errors)
    sid = llm_secret_id(name)
    return {"apiVersion": "cmf.confluent.io/v1", "kind": "Secret", "metadata": {"name": sid},
            "spec": {"data": {"endpoint": endpoint, "api-key": api_key}}}


def llm_secret_mapping(name):
    sid = llm_secret_id(name)
    return {"apiVersion": "cmf.confluent.io/v1", "kind": "EnvironmentSecretMapping", "metadata": {"name": sid},
            "spec": {"secretName": sid}}


def artifact_doc(name):
    return {"apiVersion": "cmf.confluent.io/v1", "kind": "Artifact", "metadata": {"name": name}, "spec": {}}


# ------------------------------------------------------------------------------
# Input doc
# ------------------------------------------------------------------------------
def input_from_env(environ):
    vars_ = {k: environ[k] for k in sorted(ALLOWED_INPUT_VARS) if k in environ}
    for name in SECRET_VARS:
        vars_[f"{name}_present"] = bool(str(environ.get(name, "")).strip())
    return {"vars": vars_}


def _doc_vars(doc):
    if not isinstance(doc, dict):
        raise FlinkAiError(["the input must be a JSON object"])
    vars_ = doc.get("vars") or {}
    if not isinstance(vars_, dict):
        raise FlinkAiError(["vars must be an object"])
    bad = sorted(n for n in vars_ if SECRET_VAR_RE.search(n) or n == "OCP_PASSWORD")
    if bad:
        raise FlinkAiError([f"secret values must never reach confluent_flink_ai.py: {n}" for n in bad])
    return {k: v for k, v in vars_.items() if k in ALLOWED_INPUT_VARS or k in PRESENT_FLAGS}


def _digest(path, algo):
    h = hashlib.new(algo)
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------
def _values(ns_args):
    if getattr(ns_args, "from_env", False):
        return _doc_vars(input_from_env(os.environ))
    try:
        return _doc_vars(json.load(sys.stdin))
    except ValueError as exc:
        raise FlinkAiError([f"input on stdin is not JSON: {exc}"]) from None


def _write(path, text):
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8", newline="\n")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="confluent_flink_ai.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list-inputs")
    sub.add_parser("model-names")
    p_chk = sub.add_parser("check")
    p_chk.add_argument("--from-env", action="store_true")
    p_chk.add_argument("--json", action="store_true")
    p_val = sub.add_parser("cmf-values")
    p_val.add_argument("--from-env", action="store_true")
    p_val.add_argument("--out", required=True)
    p_val.add_argument("--secret")
    p_val.add_argument("--pin-worker-uid", action="store_true")
    p_ep = sub.add_parser("env-post-body")
    p_ep.add_argument("--env-json", required=True)
    p_ep.add_argument("--out", required=True)
    p_ep.add_argument("--from-env", action="store_true")
    p_sd = sub.add_parser("statement-defaults")
    p_sd.add_argument("--from-env", action="store_true")
    p_sd.add_argument("--out")
    p_rm = sub.add_parser("render-models")
    p_rm.add_argument("--from-env", action="store_true")
    p_rm.add_argument("--out", required=True)
    p_rm.add_argument("--pull-secret-present", choices=("true", "false"), default="false")
    p_sql = sub.add_parser("sql")
    p_sql.add_argument("kind", choices=("create-function", "drop-function", "forecast-table", "forecast-test",
                                        "drop-forecast-table", "create-model", "drop-model", "predict-test",
                                        "predict-test-view", "drop-predict-test-view",
                                        "show-models", "show-functions"))
    for flag in ("--env", "--artifact", "--name", "--model", "--secret-id", "--system-prompt-env", "--prompt",
                 "--function"):
        p_sql.add_argument(flag)
    p_sql.add_argument("--rows", type=int, default=120)
    p_ae = sub.add_parser("allowed-endpoint")
    p_ae.add_argument("url")
    p_ea = sub.add_parser("endpoint-allowed")
    p_ea.add_argument("url")
    p_ea.add_argument("entries")
    p_mv = sub.add_parser("maven-url")
    p_mv.add_argument("coords")
    p_mv.add_argument("--repo", default=MAVEN_REPO)
    p_dg = sub.add_parser("digest")
    p_dg.add_argument("--algo", choices=("sha1", "sha256"), required=True)
    p_dg.add_argument("file")
    p_ls = sub.add_parser("llm-secret")
    p_ls.add_argument("--name", required=True)
    p_ls.add_argument("--endpoint", required=True)
    p_ls.add_argument("--key-env", required=True)
    sub.add_parser("llm-secret-mapping").add_argument("--name", required=True)
    sub.add_parser("artifact-doc").add_argument("--name", required=True)
    sub.add_parser("llm-secret-id").add_argument("name")
    ns = ap.parse_args(argv)
    try:
        if ns.cmd == "list-inputs":
            for name in sorted(ALLOWED_INPUT_VARS):
                print(name)
            return 0
        if ns.cmd == "model-names":
            for m in models(_doc_vars(input_from_env(os.environ))):
                print(m)
            return 0
        if ns.cmd == "check":
            result = check(_values(ns))
            if ns.json:
                print(json.dumps([list(t) for t in result], indent=2))
            else:
                for lvl, msg in result:
                    if lvl == "error":
                        print(f"[ERROR] {msg}", file=sys.stderr)
                for lvl, msg in result:
                    if lvl == "warn":
                        print(f"[WARN] {msg}")
            return 1 if any(lvl == "error" for lvl, _ in result) else 0
        if ns.cmd == "cmf-values":
            values = _values(ns)
            if not enabled(values):
                return OFF_EXIT
            import yaml  # noqa: PLC0415
            text = ("# Flink AI add-on - CMF chart values (written by confluent_flink_ai.py; no key values)\n"
                    + yaml.safe_dump(cmf_values(values, ns.secret, ns.pin_worker_uid), sort_keys=False, default_flow_style=False,
                                     width=4096))
            _write(ns.out, text)
            print(ns.out)
            return 0
        if ns.cmd == "env-post-body":
            with open(ns.env_json) as fh:
                body = env_post_body(json.load(fh), statement_defaults(_values(ns)))
            if body is None:
                return OFF_EXIT
            _write(ns.out, json.dumps(body, indent=2) + "\n")
            return 0
        if ns.cmd == "statement-defaults":
            doc = statement_defaults(_values(ns))
            if doc is None:
                return OFF_EXIT
            text = json.dumps(doc, indent=2) + "\n"
            if ns.out:
                _write(ns.out, text)
                print(ns.out)
            else:
                sys.stdout.write(text)
            return 0
        if ns.cmd == "render-models":
            objs = model_server_objects(_values(ns), ns.pull_secret_present == "true")
            sys.stdout.write(json.dumps(write_objects(objs, ns.out), indent=2) + "\n")
            return 0
        if ns.cmd == "sql":
            k = ns.kind
            if k == "create-function":
                print(sql_create_function(ns.function, ns.env, ns.artifact))
            elif k == "drop-function":
                print(sql_drop_function(ns.function))
            elif k == "forecast-table":
                print(sql_forecast_table(ns.rows))
            elif k == "forecast-test":
                print(sql_forecast_test(ns.model or "ttm"))
            elif k == "drop-forecast-table":
                print(sql_drop_forecast_table())
            elif k == "create-model":
                prompt = os.environ.get(ns.system_prompt_env, "") if ns.system_prompt_env else ""
                print(sql_create_model(ns.name, ns.model, ns.secret_id or llm_secret_id(ns.name), prompt))
            elif k == "drop-model":
                print(sql_drop_model(ns.name))
            elif k == "predict-test":
                print(sql_predict_test(ns.name))
            elif k == "predict-test-view":
                print(sql_predict_test_view(ns.name, ns.prompt or "Say hello in one word."))
            elif k == "drop-predict-test-view":
                print(sql_drop_predict_test_view(ns.name))
            elif k == "show-models":
                print("SHOW MODELS")
            else:
                print("SHOW USER FUNCTIONS")
            return 0
        if ns.cmd == "allowed-endpoint":
            print(allowed_entry_for(ns.url))
            return 0
        if ns.cmd == "endpoint-allowed":
            return 0 if endpoint_allowed(ns.url, _split(ns.entries)) else 1
        if ns.cmd == "maven-url":
            print(maven_url(ns.coords, ns.repo))
            return 0
        if ns.cmd == "digest":
            print(_digest(ns.file, ns.algo))
            return 0
        if ns.cmd == "llm-secret":
            key = os.environ.get(ns.key_env, "")
            if not key:
                raise FlinkAiError([f"the API key variable {ns.key_env} is empty"])
            print(json.dumps(llm_secret(ns.name, ns.endpoint, key)))
            return 0
        if ns.cmd == "llm-secret-mapping":
            print(json.dumps(llm_secret_mapping(ns.name)))
            return 0
        if ns.cmd == "llm-secret-id":
            print(llm_secret_id(ns.name))
            return 0
        if ns.cmd == "artifact-doc":
            if not ARTIFACT_RE.match(ns.name):
                raise FlinkAiError([f"artifact '{ns.name}' must end with .jar and contain exactly one dot"])
            print(json.dumps(artifact_doc(ns.name)))
            return 0
    except FlinkAiError as exc:
        for msg in exc.errors:
            print(f"[ERROR] {msg}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
