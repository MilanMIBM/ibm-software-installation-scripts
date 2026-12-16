#!/usr/bin/env python3
"""CMF ComputePool payload builder (Flink 2.3 / 1.19 compute pools) and the small JSON readers x.5 needs.

Contract: .claude/plans/confluent-addons-wave2/README.md section 4.1. Pure: no cluster call, no file read except
--out writing and the version catalog. The payload has the shape 1.1_flink_install.sh writes for the default pool
(cp-pool); 1.1 is not changed to use this module (identity harness).

    build_pool(name, flink_version="2.3", image=None, pool_type="SHARED", slots=2, jm_cpu=0.5, jm_memory="1024m",
               tm_cpu=1.0, tm_memory="2048m", checkpoint_interval="60s", state_dirs=None, state_pvc=None,
               s3=None, extra_plugins=None) -> dict            (raises PoolError)
    flink_version_value("2.3") -> "v2_3"
    default_image("2.3") -> catalog flink/sql_image_2_3
    image_tag(image) -> "2.3-cmf2.5-cp3"
    s3_plugin_jar(image) -> "flink-s3-fs-hadoop-2.3-cmf2.5-cp3.jar"
    pool_phase(doc) / pool_summary(doc) / statements_using(doc, pool)

CLI (stdout; [ERROR] lines on stderr and exit 1 on bad input):
    confluent_flink_pool.py render --name N [--flink-version 2.3|1.19] [--image I] [--type SHARED|DEDICATED]
        [--slots N] [--jm-cpu C] [--jm-memory M] [--tm-cpu C] [--tm-memory M] [--checkpoint-interval I]
        [--state-pvc CLAIM] [--checkpoints-dir URI --savepoints-dir URI]
        [--s3-secret NAME --s3-endpoint URL] [--s3-no-path-style] [--s3-plugin-jar JAR]
        [--extra-plugins a.jar,b] [--out FILE]
    confluent_flink_pool.py phase              < compute-pool describe -o json    -> status.phase or ""
    confluent_flink_pool.py summary            < compute-pool list -o json        -> one line per pool
    confluent_flink_pool.py statements-using --pool N [--strict] < statement list -o json
                                                                              -> "<name> <phase> active|done"
                                                                                 (--strict: exit 1 on non-JSON)
    confluent_flink_pool.py env-overrides      < environment describe -o json    -> computePoolDefaults keys that
                                                                                     override a pool (flinkVersion, image)

Facts (research/docs-flink-ai.md C, research/repo-flink.md 2):
- spec.type SHARED|DEDICATED, immutable; cpu is a NUMBER; podTemplate has NO apiVersion/kind (schema rejects them).
- flinkVersion v2_3 / v1_19. Checkpoint interval must be on the pool or INSERT INTO is refused.
- Do not set serviceAccount/job and do not touch volumes statement-plan-volume / statement-encryption-volume.
- Flink pods read S3 with their own credentials: env ENABLE_BUILT_IN_PLUGINS=flink-s3-fs-hadoop-<image tag>.jar
  (verified in cp-flink-sql:2.3-cmf2.5-cp3: /opt/flink/opt/flink-s3-fs-hadoop-2.3-cmf2.5-cp3.jar), AWS_* via
  secretKeyRef. ENABLE_BUILT_IN_PLUGINS takes a ';'-separated list (Flink docker entrypoint).
"""

import argparse
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

try:
    from .version_catalog import catalog_value
except ImportError:
    sys.path.insert(0, HERE)
    from version_catalog import catalog_value  # type: ignore[no-redef]


API = "cmf.confluent.io/v1"
MAIN_CONTAINER = "flink-main-container"
STATE_VOLUME = "flink-state"
STATE_MOUNT = "/flink-state"
POOL_TYPES = ("SHARED", "DEDICATED")
# Flink version -> (flinkVersion catalog path, image catalog path, literal fallback for flinkVersion)
VERSIONS = {
    "2.3": ("flink/sql_version_2_3", "flink/sql_image_2_3", "v2_3"),
    "1.19": ("flink/sql_version", "flink/sql_image", "v1_19"),
}
_ALIASES = {"v2_3": "2.3", "2_3": "2.3", "v1_19": "1.19", "1_19": "1.19"}
S3_ACCESS_KEY = "AWS_ACCESS_KEY_ID"
S3_SECRET_KEY = "AWS_SECRET_ACCESS_KEY"
# Statement phases that keep a statement tied to its pool (resumable; docs: a pool's version cannot change while
# it has one of these). COMPLETED / FAILED / DELETED are done.
ACTIVE_PHASES = ("PENDING", "RECONCILING", "RESTARTING", "RUNNING", "FAILING", "STOPPED", "STOPPING", "DEGRADED")
_NAME_RE = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")
_MEM_RE = re.compile(r"^[0-9]+(\.[0-9]+)?\s*[A-Za-z]*$")
_JAR_RE = re.compile(r"^[A-Za-z0-9._-]+$")


class PoolError(ValueError):
    """Invalid builder input; the message is shown to the user as-is."""


# ------------------------------------------------------------------------------
# Version / image helpers
# ------------------------------------------------------------------------------
def normalize_version(flink_version):
    v = str(flink_version or "2.3").strip()
    v = _ALIASES.get(v, v)
    if v not in VERSIONS:
        raise PoolError(f"flink version '{flink_version}' is not supported (2.3 or 1.19)")
    return v


def flink_version_value(flink_version):
    v = normalize_version(flink_version)
    path, _, literal = VERSIONS[v]
    return str(catalog_value(path, literal))


def default_image(flink_version):
    v = normalize_version(flink_version)
    return str(catalog_value(VERSIONS[v][1]))


def image_tag(image):
    """Tag of an image reference ("" for a digest-only or untagged reference)."""
    ref = str(image or "").split("@", 1)[0]
    last = ref.rsplit("/", 1)[-1]
    return last.split(":", 1)[1] if ":" in last else ""


def s3_plugin_jar(image):
    tag = image_tag(image)
    if not tag:
        raise PoolError(f"cannot derive the S3 plugin jar from image '{image}' (no tag) - pass --s3-plugin-jar")
    return f"flink-s3-fs-hadoop-{tag}.jar"


def _plugin_name(name, image):
    """A jar name as given; a bare name (no .jar) gets -<image tag>.jar appended."""
    n = str(name).strip()
    if not n:
        return ""
    if not n.endswith(".jar"):
        tag = image_tag(image)
        if not tag:
            raise PoolError(f"plugin '{n}' has no .jar suffix and image '{image}' has no tag to append")
        n = f"{n}-{tag}.jar"
    if not _JAR_RE.match(n):
        raise PoolError(f"plugin name '{n}' is not a plain jar file name")
    return n


def split_list(text):
    return [p.strip() for p in str(text or "").replace(";", ",").split(",") if p.strip()]


# ------------------------------------------------------------------------------
# Builder
# ------------------------------------------------------------------------------
def _cpu(value, label):
    try:
        cpu = float(value)
    except (TypeError, ValueError):
        raise PoolError(f"{label} '{value}' is not a number") from None
    if cpu <= 0:
        raise PoolError(f"{label} must be > 0 (got {value})")
    return cpu


def _mem(value, label):
    text = str(value or "").strip()
    if not _MEM_RE.match(text):
        raise PoolError(f"{label} '{value}' is not a Flink memory size (e.g. 1024m, 2g)")
    return text


def build_pool(name, flink_version="2.3", image=None, pool_type="SHARED", slots=2, jm_cpu=0.5, jm_memory="1024m",
               tm_cpu=1.0, tm_memory="2048m", checkpoint_interval="60s", state_dirs=None, state_pvc=None, s3=None,
               extra_plugins=None):
    """The CMF ComputePool payload (dict). Raises PoolError on bad input."""
    name = str(name or "").strip()
    if not name or len(name) > 45 or not _NAME_RE.match(name):
        raise PoolError(f"pool name '{name}' must be a lowercase DNS label (a-z 0-9 -, at most 45 characters)")
    ptype = str(pool_type or "SHARED").strip().upper()
    if ptype not in POOL_TYPES:
        raise PoolError(f"pool type '{pool_type}' must be SHARED or DEDICATED")
    try:
        n_slots = int(str(slots).strip())
    except ValueError:
        raise PoolError(f"slots '{slots}' is not an integer") from None
    if n_slots < 1:
        raise PoolError(f"slots must be >= 1 (got {slots})")
    interval = str(checkpoint_interval or "").strip()
    if not interval:
        raise PoolError("checkpoint interval must be set (CMF refuses INSERT INTO on a pool without one)")
    image = str(image).strip() if image else default_image(flink_version)

    flink_config = {
        "taskmanager.numberOfTaskSlots": str(n_slots),
        "execution.checkpointing.interval": interval,
    }
    if state_pvc and not state_dirs:
        state_dirs = {"checkpoints": f"file://{STATE_MOUNT}/checkpoints",
                      "savepoints": f"file://{STATE_MOUNT}/savepoints"}
    if state_dirs:
        if not state_dirs.get("checkpoints") or not state_dirs.get("savepoints"):
            raise PoolError("state dirs need both checkpoints and savepoints")
        flink_config["state.checkpoints.dir"] = str(state_dirs["checkpoints"])
        flink_config["state.savepoints.dir"] = str(state_dirs["savepoints"])

    plugins = []
    env = []
    if s3:
        secret = str(s3.get("secret") or "").strip()
        endpoint = str(s3.get("endpoint") or "").strip()
        if not secret:
            raise PoolError("s3 needs the name of a Secret with AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY")
        if endpoint and not re.match(r"^https?://[^\s/]+", endpoint):
            raise PoolError(f"s3 endpoint '{endpoint}' must be an http(s) URL")
        plugins.append(_plugin_name(s3.get("plugin") or s3_plugin_jar(image), image))
        env.append({"name": "AWS_ACCESS_KEY_ID", "valueFrom": {"secretKeyRef": {
            "name": secret, "key": str(s3.get("access_key_key") or S3_ACCESS_KEY)}}})
        env.append({"name": "AWS_SECRET_ACCESS_KEY", "valueFrom": {"secretKeyRef": {
            "name": secret, "key": str(s3.get("secret_key_key") or S3_SECRET_KEY)}}})
        # UNVERIFIED: key names from the Flink S3 filesystem docs (s3.endpoint, s3.path.style.access); CMF docs only
        # show credentials via env.
        if endpoint:
            flink_config["s3.endpoint"] = endpoint
        flink_config["s3.path.style.access"] = "true" if s3.get("path_style", True) else "false"
    for p in extra_plugins or []:
        jar = _plugin_name(p, image)
        if jar and jar not in plugins:
            plugins.append(jar)
    if plugins:
        env.insert(0, {"name": "ENABLE_BUILT_IN_PLUGINS", "value": ";".join(plugins)})

    cluster_spec = {
        "flinkVersion": flink_version_value(flink_version),
        "image": image,
        "flinkConfiguration": flink_config,
        "jobManager": {"resource": {"cpu": _cpu(jm_cpu, "jobmanager cpu"), "memory": _mem(jm_memory, "jobmanager memory")}},
        "taskManager": {"resource": {"cpu": _cpu(tm_cpu, "taskmanager cpu"), "memory": _mem(tm_memory, "taskmanager memory")}},
    }
    container = {"name": MAIN_CONTAINER}
    spec = {}
    if env:
        container["env"] = env
    if state_pvc:
        container["volumeMounts"] = [{"name": STATE_VOLUME, "mountPath": STATE_MOUNT}]
        spec["volumes"] = [{"name": STATE_VOLUME, "persistentVolumeClaim": {"claimName": str(state_pvc)}}]
    if len(container) > 1:
        cluster_spec["podTemplate"] = {"spec": {"containers": [container], **spec}}

    return {
        "apiVersion": API,
        "kind": "ComputePool",
        "metadata": {"name": name},
        "spec": {"type": ptype, "clusterSpec": cluster_spec},
    }


# ------------------------------------------------------------------------------
# Readers (CLI JSON output)
# ------------------------------------------------------------------------------
def _items(doc):
    if isinstance(doc, list):
        return doc
    if isinstance(doc, dict):
        for key in ("items", "computePools", "statements"):
            if isinstance(doc.get(key), list):
                return doc[key]
        if "metadata" in doc or "name" in doc:
            return [doc]
    return []


def _name(item):
    md = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    return str(md.get("name") or item.get("name") or "")


def _status(item):
    return item.get("status") if isinstance(item.get("status"), dict) else {}


def _spec(item):
    return item.get("spec") if isinstance(item.get("spec"), dict) else {}


def pool_phase(doc):
    return str(_status(doc).get("phase") or "") if isinstance(doc, dict) else ""


def pool_summary(doc):
    lines = []
    for item in _items(doc):
        if not isinstance(item, dict):
            continue
        spec = _spec(item)
        cs = spec.get("clusterSpec") if isinstance(spec.get("clusterSpec"), dict) else {}
        lines.append("  {:<24} {:<10} {:<6} {:<10} {}".format(
            _name(item) or "?", spec.get("type") or item.get("type") or "-", cs.get("flinkVersion") or "-",
            pool_phase(item) or "-", cs.get("image") or "-"))
    return lines


def statements_using(doc, pool):
    out = []
    for item in _items(doc):
        if not isinstance(item, dict):
            continue
        spec = _spec(item)
        if str(spec.get("computePoolName") or item.get("computePoolName") or "") != pool:
            continue
        phase = str(_status(item).get("phase") or item.get("phase") or "")
        out.append((_name(item), phase, "active" if phase.upper() in ACTIVE_PHASES else "done"))
    return out


def env_overrides(doc):
    """computePoolDefaults clusterSpec keys that override a pool's own (docs: they win over the pool's)."""
    if not isinstance(doc, dict):
        return []
    spec = _spec(doc)
    defaults = spec.get("computePoolDefaults") or doc.get("computePoolDefaults") or {}
    if isinstance(defaults, str):
        try:
            defaults = json.loads(defaults)
        except ValueError:
            return []
    cs = defaults.get("clusterSpec") if isinstance(defaults, dict) else None
    if not isinstance(cs, dict) and isinstance(defaults, dict):
        cs = (defaults.get("spec") or {}).get("clusterSpec") if isinstance(defaults.get("spec"), dict) else None
    if not isinstance(cs, dict):
        return []
    return [f"{k}={cs[k]}" for k in ("flinkVersion", "image") if cs.get(k)]


# ------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------
def _read_stdin_json():
    text = sys.stdin.read()
    try:
        return json.loads(text) if text.strip() else {}
    except ValueError:
        return {}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="confluent_flink_pool.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("render", help="print / write the ComputePool JSON")
    r.add_argument("--name", required=True)
    r.add_argument("--flink-version", default="2.3")
    r.add_argument("--image", default="")
    r.add_argument("--type", dest="pool_type", default="SHARED")
    r.add_argument("--slots", default="2")
    r.add_argument("--jm-cpu", default="0.5")
    r.add_argument("--jm-memory", default="1024m")
    r.add_argument("--tm-cpu", default="1.0")
    r.add_argument("--tm-memory", default="2048m")
    r.add_argument("--checkpoint-interval", default="60s")
    r.add_argument("--state-pvc", default="")
    r.add_argument("--checkpoints-dir", default="")
    r.add_argument("--savepoints-dir", default="")
    r.add_argument("--s3-secret", default="")
    r.add_argument("--s3-endpoint", default="")
    r.add_argument("--s3-no-path-style", action="store_true")
    r.add_argument("--s3-plugin-jar", default="")
    r.add_argument("--extra-plugins", default="")
    r.add_argument("--out", default="")
    sub.add_parser("phase")
    sub.add_parser("summary")
    s = sub.add_parser("statements-using")
    s.add_argument("--pool", required=True)
    s.add_argument("--strict", action="store_true", help="exit 1 when stdin is not empty and not JSON")
    sub.add_parser("env-overrides")
    args = ap.parse_args(argv)

    if args.cmd == "render":
        state_dirs = None
        if args.checkpoints_dir or args.savepoints_dir:
            state_dirs = {"checkpoints": args.checkpoints_dir, "savepoints": args.savepoints_dir}
        s3 = None
        if args.s3_secret or args.s3_endpoint:
            s3 = {"secret": args.s3_secret, "endpoint": args.s3_endpoint, "path_style": not args.s3_no_path_style}
            if args.s3_plugin_jar:
                s3["plugin"] = args.s3_plugin_jar
        try:
            doc = build_pool(args.name, flink_version=args.flink_version, image=args.image or None,
                             pool_type=args.pool_type, slots=args.slots, jm_cpu=args.jm_cpu,
                             jm_memory=args.jm_memory, tm_cpu=args.tm_cpu, tm_memory=args.tm_memory,
                             checkpoint_interval=args.checkpoint_interval, state_dirs=state_dirs,
                             state_pvc=args.state_pvc or None, s3=s3,
                             extra_plugins=split_list(args.extra_plugins))
        except (PoolError, KeyError) as exc:
            print(f"[ERROR] compute pool: {exc}", file=sys.stderr)
            return 1
        text = json.dumps(doc, indent=2) + "\n"
        if args.out:
            with open(args.out, "w") as fh:
                fh.write(text)
        else:
            sys.stdout.write(text)
        return 0
    if args.cmd == "statements-using" and args.strict:
        text = sys.stdin.read()
        try:
            doc = json.loads(text) if text.strip() else {}
        except ValueError:
            print("[ERROR] statement list: output is not JSON", file=sys.stderr)
            return 1
    else:
        doc = _read_stdin_json()
    if args.cmd == "phase":
        print(pool_phase(doc))
    elif args.cmd == "summary":
        for line in pool_summary(doc):
            print(line)
    elif args.cmd == "statements-using":
        for name, phase, state in statements_using(doc, args.pool):
            print(f"{name} {phase or '-'} {state}")
    elif args.cmd == "env-overrides":
        for line in env_overrides(doc):
            print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
