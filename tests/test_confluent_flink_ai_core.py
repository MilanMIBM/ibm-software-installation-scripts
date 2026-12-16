"""Flink AI add-on - pure parts (contract .claude/plans/confluent-addons-wave2/README.md section 5).

confluent_flink_ai.py rules, CMF values, statement defaults, model server manifests, SQL text and endpoint rules;
the CFK renderer's FlinkEnvironment statementDefaults; confluent_flink_ai_helpers.sh switches. No cluster, no repo
config is touched.
"""

import copy
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src/helpers"))

import confluent_cfk_render as cfk  # noqa: E402
import confluent_flink_ai as fai  # noqa: E402

PY = REPO / "src/helpers/confluent_flink_ai.py"
HELPERS = REPO / "src/helpers/confluent_flink_ai_helpers.sh"
FIXTURES = REPO / "tests/fixtures/confluent_cfk"

ON = {"FLINK_AI_ENABLED": "true", "PROJECT_CONFLUENT_FLINK": "confluent-flink",
      "FLINK_AI_ARTIFACTS_S3_BUCKET": "cmf-artifacts-1a2b", "FLINK_AI_ARTIFACTS_S3_ENDPOINT": "http://s3.openshift-storage.svc:80"}


def _errors(values):
    return [m for lvl, m in fai.check(values) if lvl == "error"]


def _warns(values):
    return [m for lvl, m in fai.check(values) if lvl == "warn"]


# ---------------------------------------------------------------------------------------------------------------
# Defaults + check
# ---------------------------------------------------------------------------------------------------------------
def test_defaults_match_the_contract_table():
    d = fai.DEFAULTS
    assert d["FLINK_AI_ENABLED"] == "false" and d["FLINK_AI_CHAIN"] == "true"
    assert d["FLINK_AI_COMPUTE_POOL"] == "cp-pool-ai" and d["FLINK_AI_MODELS"] == "ttm"
    assert (d["FLINK_AI_MODEL_CPU_REQUEST"], d["FLINK_AI_MODEL_CPU_LIMIT"], d["FLINK_AI_MODEL_MEM_REQUEST"],
            d["FLINK_AI_MODEL_MEM_LIMIT"]) == ("1", "4", "1Gi", "3Gi")
    assert d["FLINK_AI_MODEL_CACHE_SIZE"] == "5Gi" and d["FLINK_AI_ARTIFACT_NAME"] == "ai-functions.jar"
    assert d["FLINK_AI_ARTIFACTS_BUCKET_SOURCE"] == "obc" and d["FLINK_AI_ARTIFACTS_OBC_NAME"] == "cmf-artifacts"
    assert d["FLINK_AI_COMPILE_WORKERS"] == "1" and d["FLINK_AI_NETWORK_POLICY"] == "true"
    assert d["FLINK_AI_LLM_ENABLED"] == "false"
    # Secrets are never inputs.
    for name in fai.SECRET_VARS:
        assert name not in fai.ALLOWED_INPUT_VARS


def test_check_returns_level_message_tuples_and_defaults_pass():
    result = fai.check({})
    assert all(isinstance(t, tuple) and len(t) == 2 and t[0] in ("error", "warn") for t in result)
    assert _errors({}) == []


@pytest.mark.parametrize("values,needle", [
    ({"FLINK_AI_MODELS": "ttm,foo"}, "unknown model 'foo'"),
    ({"FLINK_AI_MODELS": " , "}, "FLINK_AI_MODELS is empty"),
    ({"FLINK_AI_COMPUTE_POOL": "Pool_AI"}, "FLINK_AI_COMPUTE_POOL='Pool_AI'"),
    ({"FLINK_AI_MODEL_REPLICAS": "0"}, "FLINK_AI_MODEL_REPLICAS=0 must be >= 1"),
    ({"FLINK_AI_MODEL_MEM_LIMIT": "3 GB"}, "FLINK_AI_MODEL_MEM_LIMIT='3 GB' is not a Kubernetes quantity"),
    ({"FLINK_AI_COMPILE_WORKERS": "0"}, "only on compile workers"),
    ({"FLINK_AI_ARTIFACT_NAME": "ai.functions.jar"}, "exactly one dot"),
    ({"FLINK_AI_FUNCTIONS_JAR": "not-maven"}, "is not Maven group:artifact:version"),
    ({"FLINK_AI_ARTIFACTS_BUCKET_SOURCE": "s3"}, "must be obc or existing"),
    ({"FLINK_AI_ARTIFACTS_BUCKET_SOURCE": "existing"}, "needs FLINK_AI_ARTIFACTS_S3_BUCKET"),
    ({"FLINK_AI_ARTIFACTS_BUCKET_SOURCE": "existing", "FLINK_AI_ARTIFACTS_S3_BUCKET": "bkt",
      "FLINK_AI_ARTIFACTS_S3_ENDPOINT": "https://s3.example.com"}, "needs FLINK_AI_ARTIFACTS_S3_ACCESS_KEY"),
    ({"FLINK_CMF_CHART_VERSION": "2.4.3"}, "needs CMF 2.5"),
    ({"FLINK_AI_LLM_ALLOWED_ENDPOINTS": "http://user:pw@host/v1"}, "must not carry user info"),
    ({"FLINK_AI_LLM_ALLOWED_ENDPOINTS": "http://host/v1?x=1"}, "query or a fragment"),
    ({"FLINK_AI_LLM_ALLOWED_ENDPOINTS": "http://host/a/../b"}, "'.' or '..' path segment"),
    ({"FLINK_AI_LLM_ALLOWED_ENDPOINTS": "ftp://host"}, "http(s) URL with a host"),
    ({"FLINK_AI_LLM_ENABLED": "true", "FLINK_AI_LLM_MODEL_NAME": "llm", "FLINK_AI_LLM_MODEL": "m"},
     "FLINK_AI_LLM_ENDPOINT is required"),
    ({"FLINK_AI_LLM_ENABLED": "true", "FLINK_AI_LLM_MODEL_NAME": "llm", "FLINK_AI_LLM_MODEL": "m",
      "FLINK_AI_LLM_ENDPOINT": "http://h:8080/v1/completions"}, "must end with chat/completions or embeddings"),
    ({"FLINK_AI_LLM_ENABLED": "true", "FLINK_AI_LLM_MODEL_NAME": "1llm"}, "must be a SQL identifier"),
])
def test_check_errors(values, needle):
    errs = _errors(values)
    assert any(needle in e for e in errs), errs


def test_check_existing_bucket_passes_with_key_presence_or_a_named_secret():
    base = {"FLINK_AI_ARTIFACTS_BUCKET_SOURCE": "existing", "FLINK_AI_ARTIFACTS_S3_BUCKET": "bkt",
            "FLINK_AI_ARTIFACTS_S3_ENDPOINT": "https://s3.example.com"}
    assert _errors({**base, "FLINK_AI_ARTIFACTS_S3_ACCESS_KEY_present": True,
                    "FLINK_AI_ARTIFACTS_S3_SECRET_KEY_present": "true"}) == []
    assert _errors({**base, "FLINK_AI_ARTIFACTS_SECRET": "my-s3"}) == []


def test_check_warnings():
    assert any("ReadWriteOnce" in w for w in _warns({"FLINK_AI_MODEL_REPLICAS": "2"}))
    assert not any("ReadWriteOnce" in w for w in _warns({"FLINK_AI_MODEL_REPLICAS": "2",
                                                          "FLINK_AI_MODEL_CACHE_SIZE": ""}))
    assert any("patchtst" in w for w in _warns({"FLINK_AI_MODELS": "patchtst"}))
    assert any("no authentication" in w for w in _warns({"FLINK_AI_NETWORK_POLICY": "false"}))
    llm = {"FLINK_AI_LLM_ENABLED": "true", "FLINK_AI_LLM_MODEL_NAME": "llm", "FLINK_AI_LLM_MODEL": "qwen",
           "FLINK_AI_LLM_ENDPOINT": "http://llm.eval.svc:8080/v1/chat/completions"}
    w = _warns(llm)
    assert any("x.1_flink_ai_llm_model.sh adds http://llm.eval.svc:8080/v1" in m for m in w)
    assert any("no FLINK_AI_LLM_API_KEY" in m for m in w)
    w2 = _warns({**llm, "FLINK_AI_LLM_ALLOWED_ENDPOINTS": "http://llm.eval.svc:8080/v1",
                 "FLINK_AI_LLM_API_KEY_present": True})
    assert not any("adds" in m or "API_KEY" in m for m in w2)
    assert any("no model endpoint" in m for m in _warns({"FLINK_AI_LLM_ENABLED": "true"}))


# ---------------------------------------------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("url,entry", [
    ("http://llm.eval.svc:8080/v1/chat/completions", "http://llm.eval.svc:8080/v1"),
    ("https://api.openai.com/v1/embeddings", "https://api.openai.com/v1"),
    ("http://ollama.ml.svc:11434/chat/completions", "http://ollama.ml.svc:11434"),
])
def test_allowed_entry_for(url, entry):
    assert fai.allowed_entry_for(url) == entry
    assert fai.endpoint_allowed(url, [entry])


def test_endpoint_allowed_rules():
    url = "http://llm.eval.svc:8080/v1/chat/completions"
    assert fai.endpoint_allowed(url, ["http://llm.eval.svc:8080"])
    assert not fai.endpoint_allowed(url, ["https://llm.eval.svc:8080/v1"])    # scheme
    assert not fai.endpoint_allowed(url, ["http://llm.eval.svc:9090/v1"])     # port
    assert not fai.endpoint_allowed(url, ["http://llm.eval.svc:8080/v2"])     # path
    assert not fai.endpoint_allowed(url, ["http://llm.eval.svc:8080/v"])      # prefix is per segment
    assert fai.endpoint_allowed("https://api.openai.com/v1/chat/completions", ["https://api.openai.com:443/v1"])
    with pytest.raises(fai.FlinkAiError):
        fai.allowed_entry_for("http://h/v1/completions")


# ---------------------------------------------------------------------------------------------------------------
# CMF values
# ---------------------------------------------------------------------------------------------------------------
def test_cmf_values_shape_and_no_key_values():
    doc = fai.cmf_values(ON)
    cmf = doc["cmf"]
    assert cmf["sql"] == {"environmentCatalog": {"enabled": True}}
    art = cmf["artifacts"]
    assert art["enabled"] is True and art["basePath"] == "s3a://cmf-artifacts-1a2b/cmf"
    assert art["configuration"]["fs.s3a.endpoint"] == "http://s3.openshift-storage.svc:80"
    assert art["configuration"]["fs.s3a.path.style.access"] == "true"
    assert art["configuration"]["fs.s3a.access.key"] == "${AWS_ACCESS_KEY_ID}"
    assert art["configuration"]["fs.s3a.secret.key"] == "${AWS_SECRET_ACCESS_KEY}"
    env = [{"name": "AWS_ACCESS_KEY_ID", "valueFrom": {"secretKeyRef": {"name": "cmf-artifacts", "key": "AWS_ACCESS_KEY_ID"}}},
           {"name": "AWS_SECRET_ACCESS_KEY", "valueFrom": {"secretKeyRef": {"name": "cmf-artifacts",
                                                                             "key": "AWS_SECRET_ACCESS_KEY"}}}]
    assert doc["extraEnv"] == env
    assert cmf["statementService"]["workers"] == {"count": 1, "extraEnv": env}
    assert "workerDeploymentOverrides" not in doc
    # Two separate lists: the YAML has no anchors.
    assert "&id" not in yaml.safe_dump(doc)


def test_cmf_values_llm_allow_list_only_with_llm_on_and_worker_uid_pin():
    vals = {**ON, "FLINK_AI_LLM_ALLOWED_ENDPOINTS": "http://llm.eval.svc:8080/v1, https://api.openai.com/v1"}
    assert "models" not in fai.cmf_values(vals)["cmf"]["sql"]
    doc = fai.cmf_values({**vals, "FLINK_AI_LLM_ENABLED": "true"}, secret="s3c", pin_worker_uid=True)
    assert doc["cmf"]["sql"]["models"] == {"allowedEndpoints": ["http://llm.eval.svc:8080/v1",
                                                                 "https://api.openai.com/v1"]}
    assert doc["extraEnv"][0]["valueFrom"]["secretKeyRef"]["name"] == "s3c"
    assert doc["workerDeploymentOverrides"]["spec"]["template"]["spec"]["securityContext"] == {"runAsUser": 1001,
                                                                                              "fsGroup": 1001}


def test_cmf_values_refuses_without_bucket_or_with_a_bad_allow_entry():
    with pytest.raises(fai.FlinkAiError) as exc:
        fai.cmf_values({"FLINK_AI_ENABLED": "true"})
    assert any("FLINK_AI_ARTIFACTS_S3_BUCKET is empty" in e for e in exc.value.errors)
    with pytest.raises(fai.FlinkAiError):
        fai.cmf_values({**ON, "FLINK_AI_LLM_ENABLED": "true", "FLINK_AI_LLM_ALLOWED_ENDPOINTS": "http://h/x?q"})


def test_artifacts_secret_resolution():
    assert fai.artifacts_secret({}) == "cmf-artifacts"
    assert fai.artifacts_secret({"FLINK_AI_ARTIFACTS_OBC_NAME": "bkt"}) == "bkt"
    assert fai.artifacts_secret({"FLINK_AI_ARTIFACTS_BUCKET_SOURCE": "existing"}) == "cmf-artifacts-s3"
    assert fai.artifacts_secret({"FLINK_AI_ARTIFACTS_SECRET": "mine"}) == "mine"


# ---------------------------------------------------------------------------------------------------------------
# Statement defaults
# ---------------------------------------------------------------------------------------------------------------
def test_statement_defaults_none_when_off_and_urls_when_on():
    assert fai.statement_defaults({}) is None
    assert fai.statement_defaults({"FLINK_AI_ENABLED": "false", "PROJECT_CONFLUENT_FLINK": "f"}) is None
    doc = fai.statement_defaults({**ON, "FLINK_AI_MODELS": "ttm, FlowState,ttm"})
    url = "http://flink-ai-model-{}.confluent-flink.svc.cluster.local:8080/v1/forecast"
    conf = {"ai.models.ttm.endpoint": url.format("ttm"), "ai.models.flowstate.endpoint": url.format("flowstate")}
    assert doc == {"interactive": {"flinkConfiguration": conf}, "detached": {"flinkConfiguration": conf}}


# ---------------------------------------------------------------------------------------------------------------
# Model servers
# ---------------------------------------------------------------------------------------------------------------
def test_model_server_objects():
    objs = fai.model_server_objects({**ON, "FLINK_AI_MODELS": "ttm,patchtst", "CONFLUENT_PULL_SECRET": "pull"},
                                    pull_secret_present=True)
    kinds = [(o["kind"], o["metadata"]["name"]) for o in objs]
    assert kinds == [("PersistentVolumeClaim", "flink-ai-model-ttm-cache"), ("Deployment", "flink-ai-model-ttm"),
                     ("Service", "flink-ai-model-ttm"), ("PersistentVolumeClaim", "flink-ai-model-patchtst-cache"),
                     ("Deployment", "flink-ai-model-patchtst"), ("Service", "flink-ai-model-patchtst"),
                     ("NetworkPolicy", "flink-ai-model-servers")]
    dep = objs[1]
    assert dep["metadata"]["namespace"] == "confluent-flink"
    assert dep["metadata"]["labels"]["app.kubernetes.io/component"] == "flink-ai-model"
    assert dep["spec"]["strategy"] == {"type": "Recreate"}
    pod = dep["spec"]["template"]["spec"]
    assert pod["imagePullSecrets"] == [{"name": "pull"}]
    c = pod["containers"][0]
    assert c["image"] == "docker.io/confluentinc/cp-flink-models:1.0.0"
    assert {"name": "MODEL", "value": "ttm"} in c["env"]
    assert c["ports"][0]["containerPort"] == 8080
    assert c["readinessProbe"]["httpGet"] == {"path": "/readyz", "port": 8080}
    # First-start download window must outlast the 900 s enable wait (k8s default deadline is 600 s).
    assert dep["spec"]["progressDeadlineSeconds"] == 1800
    assert c["startupProbe"]["httpGet"] == {"path": "/readyz", "port": 8080}
    assert c["startupProbe"]["periodSeconds"] * c["startupProbe"]["failureThreshold"] >= 1800
    assert c["resources"] == {"requests": {"cpu": "1", "memory": "1Gi"}, "limits": {"cpu": "4", "memory": "3Gi"}}
    assert "runAsUser" not in json.dumps(dep)
    assert {"name": "hf-cache", "mountPath": "/home/appuser/.cache/huggingface"} in c["volumeMounts"]
    assert pod["volumes"][0] == {"name": "hf-cache", "persistentVolumeClaim": {"claimName": "flink-ai-model-ttm-cache"}}
    svc = objs[2]
    assert svc["spec"]["selector"] == dep["spec"]["selector"]["matchLabels"]
    np = objs[-1]
    assert np["spec"]["ingress"] == [{"from": [{"podSelector": {}}], "ports": [{"protocol": "TCP", "port": 8080}]}]


def test_model_servers_emptydir_registry_and_no_policy():
    objs = fai.model_server_objects({**ON, "FLINK_AI_MODEL_CACHE_SIZE": "", "FLINK_AI_NETWORK_POLICY": "false",
                                     "FLINK_IMAGE_REGISTRY": "mirror.local:5000/confluentinc"})
    assert [o["kind"] for o in objs] == ["Deployment", "Service"]
    pod = objs[0]["spec"]["template"]["spec"]
    assert pod["volumes"][0] == {"name": "hf-cache", "emptyDir": {}}
    assert "imagePullSecrets" not in pod and "strategy" not in objs[0]["spec"]
    assert pod["containers"][0]["image"] == "mirror.local:5000/confluentinc/cp-flink-models:1.0.0"
    explicit = fai.model_server_objects({**ON, "FLINK_AI_MODELS_IMAGE": "my/img:1"})
    assert explicit[1]["spec"]["template"]["spec"]["containers"][0]["image"] == "my/img:1"


def test_write_objects_manifest(tmp_path):
    (tmp_path / "99-stale.yaml").write_text("x")
    manifest = fai.write_objects(fai.model_server_objects(ON), tmp_path)
    assert not (tmp_path / "99-stale.yaml").exists()
    assert [m["file"] for m in manifest][:2] == ["01-persistentvolumeclaim-flink-ai-model-ttm-cache.yaml",
                                                "02-deployment-flink-ai-model-ttm.yaml"]
    assert json.loads((tmp_path / "manifest.json").read_text()) == manifest


# ---------------------------------------------------------------------------------------------------------------
# SQL + CMF documents
# ---------------------------------------------------------------------------------------------------------------
def test_sql_text():
    assert fai.sql_create_function("AI_FORECAST", "cp-env", "ai-functions.jar") == (
        "CREATE FUNCTION IF NOT EXISTS AI_FORECAST AS 'io.confluent.cpflink.udf.ai.AIForecastFunction' "
        "USING JAR 'cmf://cp-env/ai-functions.jar'")
    assert "AIDetectAnomaliesFunction" in fai.sql_create_function("AI_DETECT_ANOMALIES", "e", "a.jar")
    assert fai.sql_drop_function("AI_FORECAST") == "DROP FUNCTION IF EXISTS AI_FORECAST"
    model = fai.sql_create_model("llm", "qwen", "llm-credentials", "Be 'brief'")
    assert model == ("CREATE MODEL `llm` INPUT (prompt STRING) OUTPUT (response STRING) WITH ('provider'='openai', "
                     "'credentials-secret-id'='llm-credentials', 'model'='qwen', 'system-prompt'='Be ''brief''')")
    assert "api-key" not in model
    # ML_PREDICT takes a table name only (live: TABLE (VALUES ...) does not parse) - the prompt goes into a view.
    assert fai.sql_predict_test_view("llm", "it's") == (
        "CREATE VIEW `flink_ai_llm_test_llm` AS SELECT * FROM (VALUES ('it''s')) AS t(prompt)")
    assert fai.sql_predict_test("llm") == (
        "SELECT * FROM ML_PREDICT(TABLE `flink_ai_llm_test_llm`, MODEL `llm`, DESCRIPTOR(prompt))")
    assert fai.sql_drop_predict_test_view("llm") == "DROP VIEW IF EXISTS `flink_ai_llm_test_llm`"
    assert "AI_FORECAST(v, ts, JSON_OBJECT('model' VALUE 'flowstate'))" in fai.sql_forecast_test("flowstate")
    assert "'fields.id.end'='120'" in fai.sql_forecast_table()
    for bad in (lambda: fai.sql_drop_model("x; DROP"), lambda: fai.sql_create_function("NOPE", "e", "a.jar"),
                lambda: fai.sql_create_function("AI_FORECAST", "e", "a.b.jar")):
        with pytest.raises(fai.FlinkAiError):
            bad()


def test_llm_secret_documents():
    assert fai.llm_secret_id("My_LLM") == "my-llm-credentials"
    sec = fai.llm_secret("llm", "http://h:1/v1/chat/completions", "k3y")
    assert sec["kind"] == "Secret" and sec["spec"]["data"] == {"endpoint": "http://h:1/v1/chat/completions",
                                                               "api-key": "k3y"}
    assert fai.llm_secret_mapping("llm") == {"apiVersion": "cmf.confluent.io/v1", "kind": "EnvironmentSecretMapping",
                                             "metadata": {"name": "llm-credentials"},
                                             "spec": {"secretName": "llm-credentials"}}
    assert fai.maven_url("io.confluent.flink:cp-flink-ai-detect-anomalies:1.0.0") == (
        "https://packages.confluent.io/maven/io/confluent/flink/cp-flink-ai-detect-anomalies/1.0.0/"
        "cp-flink-ai-detect-anomalies-1.0.0.jar")


# ---------------------------------------------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------------------------------------------
def _cli(*args, env=None, stdin=None):
    full = {"PATH": "/usr/bin:/bin", **(env or {})}
    return subprocess.run([str(REPO / ".venv/bin/python"), "-I", str(PY), *args], env=full, input=stdin,
                          capture_output=True, text=True, timeout=60, check=False)


def test_cli_values_off_exit_3_and_on_writes_file(tmp_path):
    out = tmp_path / "v.yaml"
    r = _cli("cmf-values", "--from-env", "--out", str(out))
    assert r.returncode == 3 and not out.exists()
    r = _cli("cmf-values", "--from-env", "--out", str(out), env={**ON, "FLINK_AI_ARTIFACTS_S3_SECRET_KEY": "S3CRET"})
    assert r.returncode == 0, r.stderr
    text = out.read_text()
    assert "S3CRET" not in text and yaml.safe_load(text)["cmf"]["artifacts"]["enabled"] is True
    r = _cli("statement-defaults", "--from-env")
    assert r.returncode == 3 and r.stdout == ""
    r = _cli("statement-defaults", "--from-env", env=ON)
    assert json.loads(r.stdout)["detached"]["flinkConfiguration"]


def test_cli_secret_names_refused_and_never_listed():
    r = _cli("check", stdin=json.dumps({"vars": {"FLINK_AI_LLM_API_KEY": "x"}}))
    assert r.returncode == 1 and "secret values must never reach" in r.stderr
    names = _cli("list-inputs").stdout.split()
    assert "FLINK_AI_ENABLED" in names and not [n for n in names if n.endswith(("_KEY", "_PASSWORD"))]


def test_cli_check_from_env_sees_key_presence_only():
    env = {"FLINK_AI_ARTIFACTS_BUCKET_SOURCE": "existing", "FLINK_AI_ARTIFACTS_S3_BUCKET": "bkt",
           "FLINK_AI_ARTIFACTS_S3_ENDPOINT": "https://s3.example.com"}
    assert _cli("check", "--from-env", env=env).returncode == 1
    r = _cli("check", "--from-env", "--json", env={**env, "FLINK_AI_ARTIFACTS_S3_ACCESS_KEY": "AK-VALUE",
                                                  "FLINK_AI_ARTIFACTS_S3_SECRET_KEY": "SK-VALUE"})
    assert r.returncode == 0 and "AK-VALUE" not in r.stdout + r.stderr


def test_cli_llm_secret_reads_the_key_from_the_named_variable_only():
    r = _cli("llm-secret", "--name", "llm", "--endpoint", "http://h:1/v1/chat/completions", "--key-env", "_K",
             env={"_K": "k-123"})
    assert r.returncode == 0 and json.loads(r.stdout)["spec"]["data"]["api-key"] == "k-123"
    assert _cli("llm-secret", "--name", "llm", "--endpoint", "http://h:1/v1/chat/completions",
                "--key-env", "_K").returncode == 1


def test_cli_digest_and_allowed(tmp_path):
    f = tmp_path / "x.jar"
    f.write_bytes(b"abc")
    assert _cli("digest", "--algo", "sha1", str(f)).stdout.strip() == "a9993e364706816aba3e25717850c26c9cd0d89d"
    assert _cli("allowed-endpoint", "http://h:8080/v1/chat/completions").stdout.strip() == "http://h:8080/v1"
    assert _cli("endpoint-allowed", "http://h:8080/v1/chat/completions", "http://x/v1,http://h:8080/v1").returncode == 0
    assert _cli("endpoint-allowed", "http://h:8080/v1/chat/completions", "").returncode == 1


# ---------------------------------------------------------------------------------------------------------------
# CFK renderer: FlinkEnvironment statementDefaults
# ---------------------------------------------------------------------------------------------------------------
def _env_obj(vars_extra):
    data = json.loads((FIXTURES / "flink_env.json").read_text())
    doc = copy.deepcopy(data["input"])
    doc["vars"].update(vars_extra)
    manifest = cfk.render(doc, "flink", None)
    objs = [yaml.safe_load(f["text"]) for f in manifest["files"]]
    return next(o for o in objs if o.get("kind") == "FlinkEnvironment")


def test_renderer_statement_defaults_only_when_enabled():
    assert "statementDefaults" not in _env_obj({})["spec"]
    assert "statementDefaults" not in _env_obj({"FLINK_AI_ENABLED": "false", "FLINK_AI_MODELS": "ttm"})["spec"]
    sd = _env_obj({"FLINK_AI_ENABLED": "true"})["spec"]["statementDefaults"]
    assert sd["interactive"]["flinkConfiguration"] == {
        "ai.models.ttm.endpoint": "http://flink-ai-model-ttm.confluent-flink.svc.cluster.local:8080/v1/forecast"}
    assert {"FLINK_AI_ENABLED", "FLINK_AI_MODELS"} <= cfk.ALLOWED_INPUT_VARS


# ---------------------------------------------------------------------------------------------------------------
# Shell helpers
# ---------------------------------------------------------------------------------------------------------------
def _zsh(script, env):
    full = {"PATH": "/usr/bin:/bin", "HOME": "/tmp", **env}
    return subprocess.run(["zsh", "-c", f'source "{HELPERS}"; {script}'], env=full, capture_output=True, text=True,
                          timeout=60, check=False)


def test_helpers_switches_and_sourcing_is_silent():
    r = _zsh("flink_ai_configured && echo C; flink_ai_enabled && echo E; flink_ai_llm_enabled && echo L; true", {})
    assert r.stdout == "" and r.stderr == ""
    r = _zsh("flink_ai_configured && echo C; flink_ai_enabled && echo E; flink_ai_llm_enabled && echo L; true",
             {"FLINK_AI_ENABLED": "false"})
    assert r.stdout == "C\n"
    r = _zsh("flink_ai_configured && echo C; flink_ai_enabled && echo E; flink_ai_llm_enabled && echo L; true",
             {"FLINK_AI_ENABLED": " TRUE ", "FLINK_AI_LLM_ENABLED": "true"})
    assert r.stdout == "C\nE\nL\n"


def test_helpers_secret_name_values_and_cleanup_dry_run(tmp_path):
    r = _zsh("flink_ai_artifacts_secret; FLINK_AI_ARTIFACTS_BUCKET_SOURCE=existing flink_ai_artifacts_secret", {})
    assert r.stdout.split() == ["cmf-artifacts", "cmf-artifacts-s3"]
    out = tmp_path / "v.yaml"
    r = _zsh(f'flink_ai_cmf_values "{out}"; echo rc=$?', {})
    assert r.stdout.strip() == "rc=3" and not out.exists()
    r = _zsh(f'flink_ai_cmf_values "{out}"; echo rc=$?', {**ON, "FLINK_AI_ARTIFACTS_S3_SECRET_KEY": "S3CRET"})
    assert r.stdout.strip() == "rc=0" and "S3CRET" not in out.read_text()
    r = _zsh("flink_ai_uninstall_cleanup ns1 --dry-run", {})
    lines = r.stdout.splitlines()
    assert "  [DRY-RUN] oc delete deployment,service -n ns1 -l app.kubernetes.io/component=flink-ai-model --ignore-not-found" in lines
    assert "  [DRY-RUN] oc delete objectbucketclaim cmf-artifacts -n ns1 --ignore-not-found" in lines
    r = _zsh("flink_ai_uninstall_cleanup ns1 --keep-data --dry-run", {})
    assert "objectbucketclaim" not in r.stdout and "pvc" not in r.stdout


# Live itz-bqahlr: CFK 3.4.1 keeps FlinkEnvironment.spec.statementDefaults out of CMF, so 1.1 writes them over REST.
def _env_doc(sd=None):
    return {"name": "cp-env", "kubernetesNamespace": "confluent-flink", "created_time": "x", "updated_time": "y",
            "secrets": {}, "status": {}, "computePoolDefaults": None,
            "flinkApplicationDefaults": {"spec": {"flinkConfiguration": {"a": "1"}}},
            "statementDefaults": sd if sd is not None else {"interactive": None, "detached": None}}


def test_env_post_body_merges_ai_keys_and_drops_read_only_fields():
    import confluent_flink_ai as fai
    want = {"interactive": {"flinkConfiguration": {"ai.models.ttm.endpoint": "http://m"}},
            "detached": {"flinkConfiguration": {"ai.models.ttm.endpoint": "http://m"}}}
    body = fai.env_post_body(_env_doc(), want)
    assert set(body) == {"name", "kubernetesNamespace", "flinkApplicationDefaults", "statementDefaults"}
    assert body["statementDefaults"] == want
    # other statement defaults survive, stale ai.models keys are replaced
    cur = {"interactive": {"flinkConfiguration": {"x": "1", "ai.models.old.endpoint": "o"}}, "detached": None}
    body = fai.env_post_body(_env_doc(cur), want)
    assert body["statementDefaults"]["interactive"]["flinkConfiguration"] == {"x": "1", "ai.models.ttm.endpoint": "http://m"}
    # already in sync -> None; disabled -> ai keys removed, others kept
    assert fai.env_post_body(_env_doc(want), want) is None
    body = fai.env_post_body(_env_doc(cur), None)
    assert body["statementDefaults"]["interactive"]["flinkConfiguration"] == {"x": "1"}
    assert fai.env_post_body(_env_doc(), None) is None
