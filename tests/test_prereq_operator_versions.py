"""prereq_operator_versions.sh: operator channel / version overrides for 2.2 (fake oc, no cluster)."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
HELPER = REPO / "src/helpers/prereq_operator_versions.sh"
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
PREREQ_DIR = REPO / "scripts/install_cloud_pak_for_data/2_prepare_cluster/2.2_install_prerequisite_operators"


def channel(name, versions, pkg="rhods-operator", sep="."):
    entries = [{"name": f"{pkg}{sep}{v}", "version": v} for v in versions]
    return {"name": name, "currentCSV": entries[0]["name"], "currentCSVDesc": {"version": versions[0]},
            "entries": entries}


RHODS_PM = {"status": {"defaultChannel": "stable-3.x", "channels": [
    channel("stable-2.25", ["2.25.13", "2.25.12"]),
    channel("stable-3.4", ["3.4.6", "3.4.5"]),
    channel("stable-3.5", ["3.5.4", "3.5.3"]),
    channel("stable-3.x", ["3.5.4", "3.5.3", "3.4.6"]),
    channel("support-required-upgrade-3.5", ["3.5.4"]),
]}}
GPU_PM = {"status": {"defaultChannel": "v26.7", "channels": [
    channel("v26.7", ["26.7.2", "26.7.1"], pkg="gpu-operator-certified", sep=".v"),
    channel("v26.3", ["26.3.1"], pkg="gpu-operator-certified", sep=".v"),
]}}


@pytest.fixture
def run(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("oc", "sleep"):
        (bin_dir / name).symlink_to(FAKE_TOOL)
    responses = tmp_path / "responses.json"
    path = [str(bin_dir)]
    for tool in ("jq", "python3"):
        found = shutil.which(tool)
        if found:
            path.append(os.path.dirname(found))
    path += ["/usr/bin", "/bin"]

    def _run(script, answers=(), env=None):
        responses.write_text(json.dumps([{"tool": "oc", **a} for a in answers]))
        log = tmp_path / "calls.log"
        log.write_text("")
        full_env = {"PATH": ":".join(path), "HOME": str(tmp_path), "FAKE_LOG": str(log),
                    "FAKE_RESPONSES": str(responses), "FAKE_OC_GET_DEFAULT": "absent", **(env or {})}
        proc = subprocess.run(["zsh", "-fc", f"source {HELPER}\n{script}"], capture_output=True, text=True,
                              env=full_env, timeout=60)
        proc.calls = log.read_text()
        return proc

    return _run


PM_ANSWERS = [{"match": r"get packagemanifest rhods-operator", "stdout": json.dumps(RHODS_PM)},
              {"match": r"get packagemanifest gpu-operator-certified", "stdout": json.dumps(GPU_PM)}]
SHOW = 'print -r -- "rc=$rc ch=$POV_CHANNEL ver=$POV_VERSION csv=$POV_CSV target=$POV_TARGET_VERSION"'


def resolve(run, args, env=None):
    p = run(f"pov_resolve {args}; rc=$?; {SHOW}", PM_ANSWERS, env)
    return p.stdout.strip(), p.stderr


# --- flags ---------------------------------------------------------------------------------------

def test_parse_args_takes_operator_options_and_keeps_the_rest(run):
    p = run('pov_parse_args --rhoai_operator_version 3.5.4 keep --gpu-operator-channel=v26.3 --other; rc=$?\n'
            'print -r -- "rc=$rc|${reply[*]}|${POV_ARGS[*]}|$RHOAI_OPERATOR_VERSION|$GPU_OPERATOR_CHANNEL"')
    assert p.stdout.strip() == ("rc=0|keep --other|--rhoai-operator-version=3.5.4 --gpu-operator-channel=v26.3"
                                "|3.5.4|v26.3")


@pytest.mark.parametrize("args, message", [
    ("--nfd-operator-version", "needs a value"),
    ("--nfd-operator-version --x", "needs a value"),
    ("'--rhoai-operator-channel=a b'", "not a valid channel"),
    ("--service-mesh-operator-version='1;rm'", "not a valid version"),
])
def test_parse_args_rejects_bad_values(run, args, message):
    p = run(f"pov_parse_args {args}; print -r -- rc=$?")
    assert p.stdout.strip() == "rc=2" and message in p.stderr


def test_script_args_help_and_unknown_argument(run):
    p = run('pov_script_args "Does a thing." rhoai -- --help')
    assert p.returncode == 0 and "--rhoai-operator-version V" in p.stdout and "--gpu-operator" not in p.stdout
    p = run('pov_script_args "x" rhoai -- --bogus')
    assert p.returncode == 2 and "Unknown argument: --bogus" in p.stderr


# --- resolution ----------------------------------------------------------------------------------

def test_default_pin_resolves_to_its_csv(run):
    out, err = resolve(run, "rhoai rhods-operator 3.5.4 -- print stable-3.5")
    assert out == "rc=0 ch=stable-3.5 ver=3.5.4 csv=rhods-operator.3.5.4 target=3.5.4"
    assert "default pin" in err


def test_default_pin_missing_from_the_fallback_channel_is_dropped(run):
    out, err = resolve(run, "rhoai rhods-operator 3.5.4 -- print stable-2.25")
    assert out == "rc=0 ch=stable-2.25 ver= csv= target=2.25.13"
    assert "[WARN]" in err and "no version 3.5.4" in err


def test_explicit_version_picks_the_major_minor_channel(run):
    out, _ = resolve(run, "rhoai rhods-operator 3.5.4 -- print stable-3.5", {"RHOAI_OPERATOR_VERSION": "3.4.6"})
    assert out == "rc=0 ch=stable-3.4 ver=3.4.6 csv=rhods-operator.3.4.6 target=3.4.6"
    out, _ = resolve(run, "rhoai rhods-operator 3.5.4 -- false", {"RHOAI_OPERATOR_VERSION": "2.25.12"})
    assert out == "rc=0 ch=stable-2.25 ver=2.25.12 csv=rhods-operator.2.25.12 target=2.25.12"


def test_explicit_version_with_a_v_prefix_and_v_named_csvs(run):
    out, _ = resolve(run, "gpu gpu-operator-certified '' -- false", {"GPU_OPERATOR_VERSION": "v26.3.1"})
    assert out == "rc=0 ch=v26.3 ver=26.3.1 csv=gpu-operator-certified.v26.3.1 target=26.3.1"


def test_explicit_channel_and_version_must_agree(run):
    out, err = resolve(run, "rhoai rhods-operator '' -- false",
                       {"RHOAI_OPERATOR_CHANNEL": "stable-3.5", "RHOAI_OPERATOR_VERSION": "3.4.6"})
    assert out.startswith("rc=1") and "channel stable-3.5 has no version 3.4.6" in err


def test_unknown_channel_or_version_fails(run):
    out, err = resolve(run, "rhoai rhods-operator '' -- false", {"RHOAI_OPERATOR_CHANNEL": "nope"})
    assert out.startswith("rc=1") and "no channel nope" in err
    out, err = resolve(run, "rhoai rhods-operator '' -- false", {"RHOAI_OPERATOR_VERSION": "9.9.9"})
    assert out.startswith("rc=1") and "holds version 9.9.9" in err


def test_latest_drops_the_default_pin_and_the_default_channel_command_runs(run):
    out, _ = resolve(run, "rhoai rhods-operator 3.5.4 -- print stable-3.5", {"RHOAI_OPERATOR_VERSION": "latest"})
    assert out == "rc=0 ch=stable-3.5 ver= csv= target=3.5.4"


def test_explicit_version_without_a_catalog_fails_but_a_default_pin_is_dropped(run):
    p = run(f"RHOAI_OPERATOR_VERSION=3.5.4 pov_resolve rhoai rhods-operator '' -- print stable-3.5; rc=$?; {SHOW}")
    assert p.stdout.startswith("rc=1") and "cannot read its PackageManifest" in p.stderr
    p = run(f"pov_resolve rhoai rhods-operator 3.5.4 -- print stable-3.5; rc=$?; {SHOW}")
    assert p.stdout.strip() == "rc=0 ch=stable-3.5 ver= csv= target="


# --- subscription and InstallPlan ----------------------------------------------------------------

def test_subscription_lines(run):
    p = run('POV_CSV=rhods-operator.3.5.4; pov_subscription_lines Automatic; print -r -- --; '
            'POV_CSV=""; pov_subscription_lines Automatic; print -r -- --; pov_subscription_lines')
    assert p.stdout == ('  installPlanApproval: Manual\n  startingCSV: "rhods-operator.3.5.4"\n--\n'
                        '  installPlanApproval: Automatic\n--\n')


def test_approve_installplan_approves_only_the_plan_of_the_pinned_csv(run):
    plans = {"items": [
        {"metadata": {"name": "install-other"}, "spec": {"approved": False, "clusterServiceVersionNames": ["x.1"]}},
        {"metadata": {"name": "install-pin"}, "spec": {"approved": False,
                                                        "clusterServiceVersionNames": ["rhods-operator.3.5.4"]}},
    ]}
    p = run("pov_approve_installplan ns rhods-operator.3.5.4 30; print -r -- rc=$?",
            [{"match": "get installplans", "stdout": json.dumps(plans)}])
    assert "rc=0" in p.stdout
    patches = [line for line in p.calls.splitlines() if " patch " in line]
    assert len(patches) == 1 and "install-pin" in patches[0]


def test_approve_installplan_times_out(run):
    p = run("pov_approve_installplan ns rhods-operator.3.5.4 20; print -r -- rc=$?",
            [{"match": "get installplans", "stdout": json.dumps({"items": []})}])
    assert "rc=1" in p.stdout and "No InstallPlan for rhods-operator.3.5.4" in p.stderr


def test_pin_done(run):
    csvs = "rhods-operator.2.25.13   Red Hat OpenShift AI   2.25.13   Succeeded\n"
    ans = [{"match": "get clusterserviceversions", "stdout": csvs}]
    p = run("POV_CSV=rhods-operator.3.5.4; pov_pin_done ns rhods-operator RHOAI Succeeded; print -r -- rc=$?", ans)
    assert "rc=0" in p.stdout and "installed at rhods-operator.2.25.13" in p.stderr
    p = run("POV_CSV=rhods-operator.2.25.13; pov_pin_done ns rhods-operator RHOAI Succeeded; print -r -- rc=$?", ans)
    assert "rc=0" in p.stdout and "already installed at rhods-operator.2.25.13" in p.stdout
    p = run("POV_CSV=rhods-operator.2.25.13; pov_pin_done ns rhods-operator RHOAI Installing; print -r -- rc=$?", ans)
    assert "rc=1" in p.stdout
    p = run("POV_CSV=''; pov_pin_done ns rhods-operator RHOAI Succeeded; print -r -- rc=$?", ans)
    assert "rc=1" in p.stdout


# --- defaults and scripts ------------------------------------------------------------------------

def test_catalog_defaults_rhoai_3_5_4_for_5_4_0_only():
    cat = json.loads((REPO / "src/helpers/version_catalog.json").read_text())["cpd"]
    assert cat["rhoai_channel_by_release"]["5.4.0"] == "stable-3.5"
    assert cat["rhoai_version_by_release"]["5.4.0"] == "3.5.4"
    assert cat["rhoai_channel_by_release"]["5.3.1"] == "stable-2.25"
    assert "5.3.1" not in cat["rhoai_version_by_release"]


def test_rhoai_script_has_v2_manifests_for_3x():
    text = (PREREQ_DIR / "2.2.3_install_openshift_ai_operator.sh").read_text()
    docs = {}
    for kind in ("dscinitialization", "datasciencecluster"):
        m = re.search(rf"^apiVersion: {kind}\.opendatahub\.io/v2\n(.*?)^EOF$", text, re.S | re.M)
        assert m, kind
        docs[kind] = yaml.safe_load(f"apiVersion: {kind}.opendatahub.io/v2\n" + m.group(1))
    assert "serviceMesh" not in docs["dscinitialization"]["spec"]
    comps = docs["datasciencecluster"]["spec"]["components"]
    assert comps["kserve"] == {"managementState": "Managed", "rawDeploymentServiceConfig": "Headless"}
    assert not {"codeflare", "modelmeshserving", "datasciencepipelines"} & set(comps)


@pytest.mark.parametrize("script", sorted(p.name for p in PREREQ_DIR.glob("2.2*.sh")))
def test_prereq_scripts_parse(script):
    subprocess.run(["zsh", "-n", str(PREREQ_DIR / script)], check=True)


# --- air-gap mirroring: pins become oc-mirror minVersion ---------------------------------------------

def test_emit_operator_adds_min_version_only_when_given():
    script = (f"source {REPO}/src/helpers/common_helpers.sh; source {REPO}/src/helpers/private_registry_helpers.sh\n"
              "preg_emit_operator redhat-operators rhods-operator stable-3.5 rhoai v3.5.4 3>&1\n"
              "preg_emit_operator redhat-operators nfd stable gpu '' 3>&1")
    out = subprocess.run(["zsh", "-fc", script], capture_output=True, text=True, timeout=30).stdout.splitlines()
    assert json.loads(out[0])["min_version"] == "3.5.4"
    assert "min_version" not in json.loads(out[1])


def test_engine_writes_the_lowest_min_version_per_channel(tmp_path):
    def inv(name, *entries):
        f = tmp_path / name
        f.write_text("".join(json.dumps({"kind": "operator", "scope": "shared", **e}) + "\n" for e in entries))
        return str(f)
    rhoai = {"catalog": "redhat-operators", "package": "rhods-operator", "channel": "stable-3.5"}
    cfg = {"ocp_minor": "4.20", "installs": [
        {"id": "cpd", "path": "cpd", "inventory": inv("a.jsonl", {**rhoai, "min_version": "3.5.10"},
                                                      {"catalog": "redhat-operators", "package": "nfd",
                                                       "channel": "stable"})},
        {"id": "x", "path": "x", "inventory": inv("b.jsonl", {**rhoai, "min_version": "3.5.4"})}]}
    (tmp_path / "cfg.json").write_text(json.dumps(cfg))
    ws = tmp_path / "ws"
    (ws / "inventory").mkdir(parents=True)
    subprocess.run(["python3", str(REPO / "src/helpers/registry_mirror_engine.py"), "build", "--workspace", str(ws),
                    "--config", str(tmp_path / "cfg.json")], check=True, capture_output=True, text=True, timeout=60)
    isc = yaml.safe_load(next(ws.rglob("imageset-config.yaml")).read_text())
    pkgs = {p["name"]: p for c in isc["mirror"]["operators"] for p in c["packages"]}
    assert pkgs["rhods-operator"]["channels"] == [{"name": "stable-3.5", "minVersion": "3.5.4"}]
    assert pkgs["nfd"]["channels"] == [{"name": "stable"}]


# --- upgrades of an older install ------------------------------------------------------------------

def test_upgrade_flags_and_precedence(run):
    p = run('pov_parse_args --rhoai-operator-upgrade --upgrade_operators=force --nfd-operator-upgrade=false x; '
            'print -r -- "${reply[*]}|${POV_ARGS[*]}|$(pov_upgrade_mode rhoai)|$(pov_upgrade_mode nfd)|'
            '$(pov_upgrade_mode gpu)"')
    assert p.stdout.strip() == ("x|--rhoai-operator-upgrade=true --upgrade-operators=force "
                                "--nfd-operator-upgrade=false|true|false|force")
    p = run("pov_parse_args --gpu-operator-upgrade=maybe; print -r -- rc=$?")
    assert "rc=2" in p.stdout and "must be false, true or force" in p.stderr
    p = run("pov_upgrade_mode rhoai; print -r -- rc=$?", env={"RHOAI_OPERATOR_UPGRADE": "bogus"})
    assert "rc=1" in p.stdout


CSV_LIST = "rhods-operator.2.25.13   Red Hat OpenShift AI   2.25.13   Succeeded\n"


def csv_answers(version="2.25.13"):
    return [{"match": r"get clusterserviceversions\S* -n ns --no-headers", "stdout": CSV_LIST},
            {"match": r"get clusterserviceversions\S* -n ns rhods-operator\.2\.25\.13 -o jsonpath=\{\.spec\.version\}",
             "stdout": version}]


@pytest.mark.parametrize("mode, rc, text", [("false", 1, "RHOAI_OPERATOR_UPGRADE=true"),
                                            ("true", 0, "upgrading 2.25.13 -> 3.5.4"),
                                            ("force", 0, "upgrade=force")])
def test_upgrade_check(run, mode, rc, text):
    p = run('POV_TARGET_VERSION=3.5.4; pov_upgrade_check rhoai ns rhods-operator RHOAI; print -r -- "rc=$?"',
            csv_answers(), {"RHOAI_OPERATOR_UPGRADE": mode})
    assert f"rc={rc}" in p.stdout and text in p.stdout


def test_upgrade_check_nothing_when_not_older(run):
    p = run('POV_TARGET_VERSION=2.25.13; pov_upgrade_check rhoai ns rhods-operator RHOAI; print -r -- "rc=$?"',
            csv_answers(), {"RHOAI_OPERATOR_UPGRADE": "true"})
    assert "rc=1" in p.stdout and "upgrading" not in p.stdout


def sub(installed, current, plan=None, state="UpgradePending"):
    status = {"installedCSV": installed, "currentCSV": current, "state": state}
    if plan:
        status["installPlanRef"] = {"name": plan}
    return json.dumps({"metadata": {"name": "rhods-operator"}, "spec": {"name": "rhods-operator"}, "status": status})


def olm(*subs, version_after="3.5.4"):
    """Fake OLM: the Subscription polls answer in order (the last one repeats)."""
    ans = [{"match": r"get subscriptions\S* -n ns -o json",
            "stdout": json.dumps({"items": [{"metadata": {"name": "rhods-operator"},
                                             "spec": {"name": "rhods-operator"}}]})},
           {"match": r"get subscriptions\S* rhods-operator -n ns -o jsonpath", "stdout": "Automatic"}]
    ans += [{"match": r"get subscriptions\S* rhods-operator -n ns -o json", "stdout": s, "max": 1} for s in subs[:-1]]
    ans += [{"match": r"get subscriptions\S* rhods-operator -n ns -o json", "stdout": subs[-1]}]
    ans += [{"match": r"get clusterserviceversions\S* -n ns rhods-operator\.2\.25\.13 -o jsonpath=\{\.spec\.version",
             "stdout": "2.25.13"},
            {"match": r"get clusterserviceversions\S* -n ns rhods-operator\.3\.5\.4 -o jsonpath=\{\.spec\.version",
             "stdout": version_after},
            {"match": r"get clusterserviceversions\S* -n ns \S+ -o jsonpath=\{\.status\.phase", "stdout": "Succeeded"},
            {"match": r"get installplans\S* install-1 -n ns", "stdout": "false"},
            *PM_ANSWERS]
    return ans


def test_upgrade_approves_hop_and_stops_at_the_target(run):
    p = run("pov_upgrade ns rhods-operator support-required-upgrade-3.5 3.5.4 false; print -r -- rc=$?", olm(
        sub("rhods-operator.2.25.13", "rhods-operator.3.5.4", "install-1"),
        sub("rhods-operator.3.5.4", "rhods-operator.3.5.4", state="AtLatestKnown")))
    assert "rc=0" in p.stdout, p.stdout + p.stderr
    patches = [line for line in p.calls.splitlines() if " patch " in line]
    assert "support-required-upgrade-3.5" in patches[0] and "Manual" in patches[0]
    assert any("installplans" in line and "install-1" in line for line in patches)
    assert "Automatic" in patches[-1], "approval restored"


def test_upgrade_never_approves_past_the_pin(run):
    p = run("pov_upgrade ns rhods-operator stable-3.5 3.5.3 true; print -r -- rc=$?", olm(
        sub("rhods-operator.2.25.13", "rhods-operator.3.5.4", "install-1")))
    assert "rc=1" in p.stdout and "past the target 3.5.3" in p.stderr
    assert not [line for line in p.calls.splitlines() if " patch " in line and "installplans" in line]


def test_upgrade_fails_without_a_path(run):
    p = run("pov_upgrade ns rhods-operator stable-3.5 3.5.4 true; print -r -- rc=$?", olm(
        sub("rhods-operator.2.25.13", "rhods-operator.2.25.13", state="AtLatestKnown")))
    assert "rc=1" in p.stdout and "offers no upgrade from rhods-operator.2.25.13" in p.stderr
