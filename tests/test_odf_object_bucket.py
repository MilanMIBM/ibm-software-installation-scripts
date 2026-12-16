"""ODF NooBaa ObjectBucketClaim helpers, src/helpers/odf_object_bucket.sh (.claude/plans/confluent-addons-wave2 §1).

Each test sources the helper in a fresh zsh with the fake oc of tests/fakes/confluent first on PATH (answers come
from a FAKE_RESPONSES file, every call is logged). Nothing reaches a cluster.
"""

import json
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
HELPER = REPO / "src/helpers/odf_object_bucket.sh"
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
RES = "objectbucketclaims.objectbucket.io"


@pytest.fixture
def sh(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("oc", "sleep"):
        (bin_dir / name).symlink_to(FAKE_TOOL)
    log = tmp_path / "calls.log"

    def _run(body, responses=(), env=None):
        resp = tmp_path / "responses.json"
        resp.write_text(json.dumps(list(responses)))
        for stale in (log, tmp_path / "responses.json.counts"):
            stale.unlink(missing_ok=True)
        full = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
                "FAKE_LOG": str(log), "FAKE_RESPONSES": str(resp), "OBC_POLL_INTERVAL": "1", **(env or {})}
        r = subprocess.run(["zsh", "-fc", f'source "{HELPER}"\n{body}'], env=full, capture_output=True, text=True,
                           timeout=60, check=False)
        r.calls = log.read_text().splitlines() if log.exists() else []
        return r

    return _run


def test_syntax_and_source_is_silent(sh):
    assert subprocess.run(["zsh", "-n", str(HELPER)], check=False).returncode == 0
    r = sh("print -r -- ok")
    assert r.returncode == 0 and r.stdout == "ok\n" and r.stderr == "" and r.calls == []


def test_manifest_shape_and_labels(sh):
    r = sh("_obc_manifest confluent confluent-tiered-storage openshift-storage.noobaa.io",
           env={"OBC_ADDON_LABEL": "tiered-storage"})
    import yaml
    doc = yaml.safe_load(r.stdout)
    assert doc["apiVersion"] == "objectbucket.io/v1alpha1" and doc["kind"] == "ObjectBucketClaim"
    assert doc["metadata"] == {"name": "confluent-tiered-storage", "namespace": "confluent", "labels": {
        "app.kubernetes.io/part-of": "confluent", "confluent.ibm-scripts/addon": "tiered-storage"}}
    assert doc["spec"] == {"generateBucketName": "confluent-tiered-storage",
                           "storageClassName": "openshift-storage.noobaa.io"}
    r = sh("_obc_manifest ns b sc")
    assert "confluent.ibm-scripts/addon: bucket" in r.stdout


def test_ensure_creates_and_waits_for_bound(sh):
    responses = [
        {"match": rf"get {RES} tb .*jsonpath=\{{\.status\.phase\}}", "stdout": "Pending", "max": 2},
        {"match": rf"get {RES} tb .*jsonpath=\{{\.status\.phase\}}", "stdout": "Bound"},
    ]
    r = sh("obc_ensure confluent tb --storage-class my-sc --timeout 30; print -r -- rc=$?", responses)
    assert "rc=0" in r.stdout, r.stdout + r.stderr
    assert any(c.startswith("oc apply -f -") for c in r.calls)
    assert "[3/31] ObjectBucketClaim/tb: phase=Bound" in r.stdout
    assert "storage class my-sc" in r.stdout


def test_ensure_existing_claim_is_not_reapplied(sh):
    responses = [
        {"match": rf"get {RES} tb .*-o name", "stdout": f"{RES}/tb\n"},
        {"match": r"jsonpath=\{\.status\.phase\}", "stdout": "Bound"},
    ]
    r = sh("obc_ensure confluent tb; print -r -- rc=$?", responses)
    assert "rc=0" in r.stdout and "already exists" in r.stdout
    assert not [c for c in r.calls if " apply " in f" {c} "]


def test_ensure_dry_run_changes_nothing(sh):
    r = sh("obc_ensure confluent tb --dry-run; print -r -- rc=$?")
    assert "rc=0" in r.stdout and "[DRY-RUN] oc apply ObjectBucketClaim tb" in r.stdout
    assert all(c.split()[1] == "get" for c in r.calls)


def test_ensure_timeout_failed_and_bad_name(sh):
    r = sh("obc_ensure confluent tb --timeout 2; print -r -- rc=$?",
           [{"match": r"jsonpath=\{\.status\.phase\}", "stdout": "Pending"}])
    assert "rc=1" in r.stdout and "not Bound after 2s" in r.stderr
    r = sh("obc_ensure confluent tb; print -r -- rc=$?", [{"match": r"jsonpath=\{\.status\.phase\}", "stdout": "Failed"}])
    assert "rc=1" in r.stdout and "is Failed" in r.stderr
    r = sh("obc_ensure confluent Bad_Name; print -r -- rc=$?")
    assert "rc=1" in r.stdout and "DNS-1123" in r.stderr and r.calls == []
    r = sh("obc_ensure confluent; print -r -- rc=$?")
    assert "rc=1" in r.stdout


@pytest.mark.parametrize("host,port,want", [
    ("s3.openshift-storage.svc", "443", "http://s3.openshift-storage.svc:80"),
    ("s3.openshift-storage.svc.cluster.local", "443", "http://s3.openshift-storage.svc.cluster.local:80"),
    ("s3-openshift-storage.apps.example.com", "443", "https://s3-openshift-storage.apps.example.com:443"),
    ("minio.example.com", "", "https://minio.example.com:443"),
])
def test_endpoint(sh, host, port, want):
    responses = [{"match": r"get configmap tb .*BUCKET_HOST", "stdout": host},
                 {"match": r"get configmap tb .*BUCKET_PORT", "stdout": port}]
    r = sh("obc_endpoint confluent tb", responses)
    assert r.stdout == want + "\n"


def test_bucket_region_secret_name(sh):
    responses = [{"match": r"get configmap tb .*BUCKET_NAME", "stdout": "tb-1234"},
                 {"match": r"get configmap tb .*BUCKET_REGION", "stdout": ""}]
    r = sh("obc_bucket_name confluent tb; obc_region confluent tb; obc_secret_name confluent tb", responses)
    assert r.stdout.splitlines() == ["tb-1234", "us-east-1", "tb"]
    r = sh("obc_region confluent tb", [{"match": "BUCKET_REGION", "stdout": "eu-de"}])
    assert r.stdout == "eu-de\n"
    r = sh("obc_bucket_name confluent tb; print -r -- rc=$?")
    assert r.stdout == "rc=1\n"
    r = sh("obc_endpoint confluent tb; print -r -- rc=$?")
    assert r.stdout == "rc=1\n"


def test_storage_class_and_noobaa(sh):
    r = sh("obc_storage_class_present && print yes || print no")
    assert r.stdout == "no\n" and "get storageclass openshift-storage.noobaa.io" in r.calls[0]
    r = sh("obc_storage_class_present sc1 && print yes || print no",
           [{"match": "get storageclass sc1", "stdout": "storageclass.storage.k8s.io/sc1\n"}])
    assert r.stdout == "yes\n"
    r = sh("obc_noobaa_phase", [{"match": "get noobaas.noobaa.io noobaa -n openshift-storage", "stdout": "Ready"}])
    assert r.stdout == "Ready"


def test_delete(sh):
    r = sh("obc_delete confluent tb --dry-run")
    assert "[DRY-RUN] oc delete" in r.stdout and r.calls == []
    r = sh("obc_delete confluent tb; print -r -- rc=$?")
    assert "rc=0" in r.stdout
    assert r.calls == [f"oc delete {RES} tb -n confluent --ignore-not-found --wait=true"]


def test_reply_is_kept(sh):
    responses = [{"match": "BUCKET_NAME", "stdout": "x"}, {"match": "BUCKET_HOST", "stdout": "h"}]
    r = sh('REPLY=keep; obc_bucket_name n tb >/dev/null; obc_endpoint n tb >/dev/null; obc_region n tb >/dev/null; '
           'print -r -- "${REPLY}"', responses)
    assert r.stdout == "keep\n"
