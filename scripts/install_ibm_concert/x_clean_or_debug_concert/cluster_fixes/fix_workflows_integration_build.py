#!/usr/bin/env python3
"""Detect and repair Concert Workflows workers that cannot load integration modules.

Symptom in the Concert Workflows UI (Logs):
  Cannot load module "HashiCorp/Vault/request". Integration is currently being
  processed and has not yet propagated to the worker or has internal problem.

How Workflows (pliant) ships integrations to its workers:
  * Every integration import stores the integration's files ("blocks") in object
    storage and asks the builder (<release>-pliant-worker-nodejs-config) for a
    new build. The builder downloads all blocks, builds one archive per worker
    version and uploads it as builds/<version>/latest.tar.gz.
  * A worker (<release>-pliant-worker) downloads that archive once, when its
    container starts (run.sh), into the emptyDir /usr/src/app/modules. While it
    runs, each heartbeat compares its BUILD_REVISION with the latest build's
    ETag and the worker restarts itself when a new build appears.

Three gaps in that chain leave flows failing for good (seen on itz-7gcatt,
2026-12-09, NooBaa answering 502 / resetting connections during the install's
import storm):
  1. run.sh never checks the HTTP status of the build download. A failed
     download leaves modules/ empty, yet the worker starts and takes
     BUILD_REVISION from a separate HEAD request, so it reports the current
     build and never restarts. Every module call fails.
  2. The builder never retries a failed build and its /health stays "ok". The
     stored build then lacks every integration imported after the last good
     build started, until some later import happens to trigger a new build.
  3. Integrations imported while a build is already downloading blocks are not
     in that build, even though the build finishes after their upload.

What this script checks, per worker version:
  * build: every file under blocks/<integration>/javascript/modules/ must be in
    the stored build as modules/<integration>/<path> with the same MD5 (NooBaa's
    ETag for a single-part upload). Legacy integrations, which the builder skips
    on purpose, are ignored. The scan streams the build archive (about 40 MB)
    inside the builder pod with the builder's own storage client and settings.
  * workers: each worker's modules/ must hold at least as many entries as the
    build's modules/ and its BUILD_REVISION must match the build's ETag.
Repairs:
  * a stale or missing build is rebuilt (POST /build on the builder, the same
    call the Workflows API makes), with retries when the build fails;
  * broken workers are deleted one at a time and the replacement is verified;
  * --startup-probe=ensure adds a startupProbe to the worker Deployment that
    fails while modules/ is empty, so the kubelet restarts the container and
    run.sh downloads the build again (gap 1 closes at the source).

Only stdlib + the `oc` CLI are used, so the same file runs locally and inside
the in-cluster CronJob (openshift/cli image). Nothing is read from or written to
object storage outside the builder pod, and no credential leaves it.

Exit codes: 0 healthy (or repaired), 1 still broken, 2 could not check.
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
import time

BUILDER_SUFFIX = "-pliant-worker-nodejs-config"
WORKER_SUFFIX = "-pliant-worker"
MODULES_DIR = "/usr/src/app/modules"
PROBE_MARKER = MODULES_DIR  # our startupProbe is recognised by this path in its command
STARTUP_PROBE = {
    "exec": {"command": ["sh", "-c", f'[ -n "$(ls -A {MODULES_DIR} 2>/dev/null)" ]']},
    "periodSeconds": 10,
    "timeoutSeconds": 5,
    "failureThreshold": 30,  # 5 minutes to download the build before the kubelet restarts the container
}
STATE_KEY = "verified"
# Seconds between progress lines while something is being waited for (WF_PROGRESS_EVERY).
PROGRESS_EVERY = max(5, int(os.environ.get("WF_PROGRESS_EVERY", "15") or 15))
# Builder log markers in build order, with the share of a build done when each
# starts (measured on itz-7gcatt, 2026-12-10: about 110 s for 154 integrations).
BUILD_PHASES = [
    ("Downloading blocks...", "downloading integration files", 0),
    ("Downloading integrations' dependencies", "downloading dependencies", 22),
    ("Registering ", "registering npm packages", 35),
    ("Starting build for version", "starting the build", 39),
    ("Installing integrations...", "installing integrations", 43),
    ("Applying patches to packages", "applying patches", 61),
    ("Installing pseudo-integrations", "installing pseudo-integrations", 62),
    ("Moving to storage", "uploading the build", 63),
]
STORAGE_ERRORS = ("retry limit exceeded", "Retryable HTTP status", "ECONNRESET", "socket hang up")
STATE_KEEP = 20

# Runs inside the builder pod (node, cwd = the builder app). Uses the builder's own
# config + ObjectStorageFactory so endpoint, bucket layout and credentials stay there.
# Prints one line: PROBE_RESULT <json>.
PROBE_JS = r"""
const saved = {};
for (const k of ['log', 'info', 'warn', 'error', 'debug']) { saved[k] = console[k]; console[k] = () => {}; }
let config, client, tar;
try {
  const root = process.cwd();
  config = require(root + '/src/service/config');
  const F = require(root + '/src/object-storage/ObjectStorageFactory');
  tar = require(root + '/node_modules/tar');
  client = F.create(config, config.masterBucket || null);
} finally { Object.assign(console, saved); }
const crypto = require('crypto');
const versions = JSON.parse(process.env.PROBE_VERSIONS || '[]');
const known = JSON.parse(process.env.PROBE_KNOWN || '{}');
const allowLegacy = !!config.allowImportOfLegacyIntegrations;

const list = (bucket, prefix) => new Promise((res, rej) => {
  const out = []; const s = client.listObjectsV2(bucket, prefix, true);
  s.on('data', o => out.push(o)); s.on('end', () => res(out)); s.on('error', rej);
});
const readAll = async (bucket, name) => {
  const s = await client.getObjectStream(bucket, name); const chunks = [];
  for await (const c of s) chunks.push(c);
  return Buffer.concat(chunks).toString('utf8');
};
const notFound = e => /NotFound|NoSuchKey|Not Found/i.test(`${e && e.code} ${e && e.message}`);
const clean = t => String(t || '').replace(/"/g, '');

(async () => {
  const blocks = await list(config.blocksBucket, '');
  const want = {}; let newest = null; const files = [];
  for (const o of blocks) {
    if (!newest || o.lastModified > newest) newest = o.lastModified;
    const m = o.name.match(/^([^/]+)\/javascript\/modules\/(.+)$/);
    if (!m || o.name.endsWith('/')) continue;
    want['modules/' + m[1] + '/' + m[2]] = { etag: clean(o.etag), size: o.size, int: m[1] };
    files.push(o.name + ' ' + clean(o.etag));
  }
  files.sort();
  let buildVersions = [];
  try {
    buildVersions = [...new Set((await list(config.buildsBucket, '')).map(o => o.name.split('/')[0]).filter(Boolean))];
  } catch (e) { if (!notFound(e)) throw e; }
  const results = [];
  for (const v of versions) {
    const r = { version: v, build: null, cached: false, missing: {}, diff: {}, legacy: [], buildModules: 0, buildStart: null };
    try {
      const st = await client.statObject(config.buildsBucket, `${v}/latest.tar.gz`);
      r.build = { etag: clean(st.etag), mtime: st.lastModified, size: st.size };
    } catch (e) { if (!notFound(e)) throw e; }
    r.fp = crypto.createHash('sha256').update(v + '|' + (r.build ? r.build.etag : '-') + '|' + files.join('\n')).digest('hex');
    if (!r.build) { results.push(r); continue; }
    if (Object.prototype.hasOwnProperty.call(known, r.fp)) { r.cached = true; r.buildModules = known[r.fp]; results.push(r); continue; }
    const got = {}; const mods = new Set(); let start = null;
    const s = await client.getObjectStream(config.buildsBucket, `${v}/latest.tar.gz`);
    await new Promise((res, rej) => {
      const p = new tar.Parser({ onReadEntry: e => {
        const parts = e.path.split('/');
        if (parts[0] === 'modules' && parts[1]) {
          mods.add(parts[1]);
          if (e.mtime && (!start || e.mtime < start)) start = e.mtime;
        }
        if (want[e.path]) {
          const h = crypto.createHash('md5'); let size = 0;
          e.on('data', d => { h.update(d); size += d.length; });
          e.on('end', () => { got[e.path] = { md5: h.digest('hex'), size }; });
        } else e.resume();
      } });
      p.on('finish', res); p.on('error', rej); s.on('error', rej); s.pipe(p);
    });
    r.buildModules = mods.size; r.buildStart = start;
    const perInt = {};
    for (const [path, w] of Object.entries(want)) {
      const i = (perInt[w.int] = perInt[w.int] || { files: 0, missing: 0, diff: 0 });
      i.files++;
      const g = got[path];
      if (!g) i.missing++;
      else if (w.etag.includes('-') ? g.size !== w.size : g.md5 !== w.etag) i.diff++;
    }
    for (const [name, i] of Object.entries(perInt)) {
      if (i.missing === i.files && !mods.has(name) && !allowLegacy) {
        // A whole integration absent: legacy ones (no includedDependencies) are skipped by the builder.
        try {
          const man = JSON.parse(await readAll(config.blocksBucket, `${name}/manifest.json`));
          if (!Object.prototype.hasOwnProperty.call(man, 'includedDependencies')) { r.legacy.push(name); continue; }
        } catch (e) { /* unreadable manifest: count it as missing */ }
      }
      if (i.missing) r.missing[name] = i.missing;
      if (i.diff) r.diff[name] = i.diff;
    }
    results.push(r);
  }
  console.log('PROBE_RESULT ' + JSON.stringify({ now: new Date(), newestBlock: newest, blockFiles: Object.keys(want).length, buildVersions, results }));
})().catch(e => { console.log('PROBE_ERROR ' + (e && (e.code || e.message) || String(e))); process.exit(3); });
"""


def log(level, msg):
    print(f"[{level}] {msg}", flush=True)


def oc(*args, check=True, stdin=None, timeout=None):
    try:
        res = subprocess.run(["oc", *args], capture_output=True, text=True, input=stdin, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"oc {' '.join(args[:6])}...: timed out after {timeout}s")
    if check and res.returncode != 0:
        raise RuntimeError(f"oc {' '.join(args[:6])}...: {res.stderr.strip()[:400]}")
    return res


def parse_time(s):
    if not s:
        return None
    return dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def ago(t):
    if not t:
        return "never"
    s = int((now_utc() - t).total_seconds())
    return f"{s // 3600}h{(s % 3600) // 60:02d}m ago" if s >= 3600 else f"{s // 60}m{s % 60:02d}s ago"


def dur(seconds):
    s = max(0, int(seconds))
    return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"


def sleep_progress(seconds, what):
    """Sleep, printing what is awaited and the time left every PROGRESS_EVERY seconds."""
    end = time.time() + seconds
    while True:
        left = end - time.time()
        if left <= 0:
            return
        log("WAIT", f"{what}: {dur(left)} left")
        time.sleep(min(PROGRESS_EVERY, left))


def names(d, limit=12):
    keys = sorted(d)
    more = f" (+{len(keys) - limit} more)" if len(keys) > limit else ""
    return ", ".join(keys[:limit]) + more


# --------------------------------------------------------------------------- discovery
class Workflows:
    def __init__(self, ns):
        self.ns = ns
        deps = json.loads(oc("-n", ns, "get", "deployments", "-o", "json").stdout)["items"]
        self.builder = next((d for d in deps if d["metadata"]["name"].endswith(BUILDER_SUFFIX)), None)
        self.worker = next((d for d in deps if d["metadata"]["name"].endswith(WORKER_SUFFIX)), None)
        if not self.builder or not self.worker:
            raise RuntimeError(f"no *{WORKER_SUFFIX} / *{BUILDER_SUFFIX} Deployments in {ns}: is Concert Workflows installed there?")

    @staticmethod
    def container(dep):
        return dep["spec"]["template"]["spec"]["containers"][0]["name"]

    def refresh(self):
        self.worker = json.loads(oc("-n", self.ns, "get", "deployment", self.worker["metadata"]["name"], "-o", "json").stdout)

    def pods(self, dep):
        sel = ",".join(f"{k}={v}" for k, v in dep["spec"]["selector"]["matchLabels"].items())
        return json.loads(oc("-n", self.ns, "get", "pods", "-l", sel, "-o", "json").stdout)["items"]

    def builder_pod(self):
        for p in self.pods(self.builder):
            if p["status"].get("phase") == "Running" and not p["metadata"].get("deletionTimestamp"):
                return p["metadata"]["name"]
        raise RuntimeError(f"no running {self.builder['metadata']['name']} pod")

    def exec(self, pod, container, script, stdin=None, env=None, timeout=300):
        cmd = ["-n", self.ns, "exec"] + (["-i"] if stdin is not None else []) + [pod, "-c", container, "--"]
        if env:
            cmd += ["env"] + [f"{k}={v}" for k, v in env.items()]
        return oc(*cmd, "sh", "-c", script, stdin=stdin, check=False, timeout=timeout)


def pod_ready(p):
    if p["metadata"].get("deletionTimestamp") or p["status"].get("phase") != "Running":
        return False
    return all(c.get("ready") for c in p["status"].get("containerStatuses", []))


def worker_state(wf, pod):
    """(module entries, BUILD_REVISION, VERSION) of a running worker, or None when exec fails."""
    script = (f"ls -A {MODULES_DIR} 2>/dev/null | wc -l; "
              "tr '\\0' '\\n' < /proc/1/environ 2>/dev/null | sed -n 's/^BUILD_REVISION=//p' | head -n1; "
              "head -n1 /VERSION 2>/dev/null")
    res = wf.exec(pod, wf.container(wf.worker), script, timeout=60)
    if res.returncode != 0:
        return None
    lines = (res.stdout.splitlines() + ["", "", ""])[:3]
    try:
        count = int(lines[0].strip() or 0)
    except ValueError:
        return None
    return count, lines[1].strip(), lines[2].strip()


# --------------------------------------------------------------------------- build check
def probe(wf, versions, known=None):
    pod = wf.builder_pod()
    if versions:
        log("INFO", f"checking build {', '.join(versions)} against the integrations in object storage (up to a minute)")
    res = wf.exec(pod, wf.container(wf.builder), 'cd "$(readlink /proc/1/cwd)" && exec node -',
                  stdin=PROBE_JS, env={"PROBE_VERSIONS": json.dumps(versions), "PROBE_KNOWN": json.dumps(known or {})},
                  timeout=600)
    for line in res.stdout.splitlines():
        if line.startswith("PROBE_RESULT "):
            return json.loads(line[len("PROBE_RESULT "):])
        if line.startswith("PROBE_ERROR "):
            raise RuntimeError(f"object storage check failed in {pod}: {line[len('PROBE_ERROR '):]}")
    raise RuntimeError(f"object storage check in {pod} returned nothing (rc={res.returncode}): {res.stderr.strip()[:300]}")


def stale_reasons(r):
    if not r["build"]:
        return ["no build stored yet"]
    out = []
    if r["missing"]:
        out.append(f"{len(r['missing'])} integration(s) missing from the build: {names(r['missing'])}")
    if r["diff"]:
        out.append(f"{len(r['diff'])} integration(s) older in the build than in storage: {names(r['diff'])}")
    return out


def report_build(scan):
    stale = {}
    for r in scan["results"]:
        v = r["version"]
        if r["cached"]:
            log("OK", f"build {v}: unchanged since it was last verified (ETag {r['build']['etag'][:12]})")
            continue
        reasons = stale_reasons(r)
        if reasons:
            stale[v] = reasons
            for why in reasons:
                log("FOUND", f"build {v}: {why}")
        else:
            legacy = f"; legacy, skipped by the builder: {', '.join(sorted(r['legacy']))}" if r["legacy"] else ""
            log("OK", f"build {v}: ETag {r['build']['etag'][:12]}, built {ago(parse_time(r['build']['mtime']))}, "
                      f"{r['buildModules']} module entries, all {scan['blockFiles']} integration files current{legacy}")
    return stale


# --------------------------------------------------------------------------- rebuild
def builder_log(wf, pod, since):
    return oc("-n", wf.ns, "logs", pod, "-c", wf.container(wf.builder), f"--since-time={since}",
              check=False, timeout=60).stdout


def build_progress(text):
    """(phase index or -1, phase label, percent, storage error lines) of the newest build in a log slice."""
    start = text.rfind("Building...")
    if start < 0:
        return -1, "waiting for the builder to start (another build may be running)", 0, 0
    tail = text[start:]
    idx, label, pct = 0, "preparing", 0
    for i, (marker, name, share) in enumerate(BUILD_PHASES):
        if marker in tail:
            idx, label, pct = i + 1, name, share
    errors = sum(tail.count(m) for m in STORAGE_ERRORS)
    return idx, label, pct, errors


def trigger_build(wf, versions, a):
    """Ask the builder for a build and wait for its outcome. True when a build succeeded."""
    pod = wf.builder_pod()
    cont = wf.container(wf.builder)
    since = wf.exec(pod, cont, "date -u +%Y-%m-%dT%H:%M:%SZ", timeout=30).stdout.strip()
    body = json.dumps({"versions": versions})
    res = wf.exec(pod, cont, "curl -s -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' "
                             f"-d '{body}' http://localhost:3000/build", timeout=60)
    if res.stdout.strip() != "200":
        raise RuntimeError(f"builder refused the build request (HTTP {res.stdout.strip() or '?'}): {res.stderr.strip()[:200]}")
    log("FIX", f"rebuild requested for {', '.join(versions)} ({pod}); waiting up to {dur(a.build_timeout)}")
    t0 = time.time()
    deadline = t0 + a.build_timeout
    last_print, last_phase = 0.0, None
    while time.time() < deadline:
        time.sleep(5)
        text = builder_log(wf, pod, since)
        if "Build is ready!" in text:
            log("OK", f"build finished in {dur(time.time() - t0)}")
            return True
        if "Build failed!" in text:
            errors = sum(text.count(m) for m in STORAGE_ERRORS)
            log("WARN", f"the builder reported 'Build failed!' after {dur(time.time() - t0)} "
                        f"({errors} object storage error line(s) - the usual cause)")
            return False
        idx, label, pct, errors = build_progress(text)
        now = time.time()
        if idx != last_phase or now - last_print >= PROGRESS_EVERY:
            elapsed = now - t0
            step = f"phase {idx}/{len(BUILD_PHASES)} {label}" if idx > 0 else label
            eta = f", ~{dur(elapsed * (100 - pct) / pct)} left" if pct >= 20 else ""
            errs = f", {errors} object storage error line(s) so far" if errors else ""
            log("WAIT", f"build {', '.join(versions)}: {step} (~{pct}%), {dur(elapsed)} elapsed{eta}{errs}")
            last_print, last_phase = now, idx
    log("WARN", f"no build outcome after {dur(a.build_timeout)}")
    return False


def wait_quiet(wf, scan, versions, a):
    """Let an import storm finish: the API triggers builds itself while integrations are still arriving."""
    while True:
        newest = parse_time(scan["newestBlock"])
        idle = (parse_time(scan["now"]) - newest).total_seconds() if newest else a.quiet_seconds
        if idle >= a.quiet_seconds:
            return scan
        if not a.wait_quiet:
            log("INFO", f"integrations were imported {int(idle)}s ago; leaving this round to the Workflows API's own build")
            return None
        pause = int(a.quiet_seconds - idle) + 5
        log("INFO", f"integrations were imported {int(idle)}s ago; waiting for the import to finish")
        sleep_progress(pause, "waiting for integration imports to settle")
        scan = probe(wf, versions)
        if not report_build(scan):
            return scan


def repair_build(wf, versions, scan, a):
    scan = wait_quiet(wf, scan, versions, a)
    if scan is None:
        return None
    stale = {r["version"] for r in scan["results"] if stale_reasons(r) and not r["cached"]}
    if not stale:
        return scan
    for attempt in range(1, a.rebuild_attempts + 1):
        if trigger_build(wf, sorted(stale), a):
            scan = probe(wf, versions)
            stale = set(report_build(scan))
            if not stale:
                log("OK", "rebuild complete: the build holds every integration")
                return scan
            log("WARN", "the new build is still incomplete (more imports arrived meanwhile?)")
        if attempt < a.rebuild_attempts:
            sleep_progress(30 * attempt, f"before rebuild attempt {attempt + 1}/{a.rebuild_attempts}")
    log("ERROR", f"the build is still stale after {a.rebuild_attempts} attempt(s); check the builder log and object storage (NooBaa)")
    return scan


# --------------------------------------------------------------------------- startup probe
def worker_container_index(dep):
    return 0  # Workflows' worker container is the first one; istio-proxy is injected at admission


def has_our_probe(dep):
    c = dep["spec"]["template"]["spec"]["containers"][worker_container_index(dep)]
    cmd = " ".join((c.get("startupProbe") or {}).get("exec", {}).get("command", []))
    return PROBE_MARKER in cmd, bool(c.get("startupProbe"))


def wait_rollout(wf, timeout):
    # oc prints one line per change ("Waiting for deployment ... 1 of 2 updated replicas are available...").
    log("WAIT", f"rolling the workers (up to {dur(timeout)})")
    try:
        rc = subprocess.run(["oc", "-n", wf.ns, "rollout", "status", f"deployment/{wf.worker['metadata']['name']}",
                             f"--timeout={timeout}s"], timeout=timeout + 30).returncode
    except subprocess.TimeoutExpired:
        rc = 1
    if rc != 0:
        log("WARN", "worker rollout not finished in time")


def ensure_startup_probe(wf, mode, a):
    ours, any_probe = has_our_probe(wf.worker)
    name = wf.worker["metadata"]["name"]
    idx = worker_container_index(wf.worker)
    if mode == "ensure":
        if ours:
            log("OK", f"{name} has the empty-modules startupProbe")
            return False
        if any_probe:
            log("WARN", f"{name} already has a different startupProbe; left unchanged")
            return False
        if a.preview:
            log("PREVIEW", f"would add a startupProbe to {name} (restarts a worker whose {MODULES_DIR} stays empty) - rolls the workers once")
            return False
        patch = [{"op": "add", "path": f"/spec/template/spec/containers/{idx}/startupProbe", "value": STARTUP_PROBE}]
        oc("-n", wf.ns, "patch", "deployment", name, "--type=json", "-p", json.dumps(patch))
        log("FIX", f"added the empty-modules startupProbe to {name}; workers roll once")
    elif mode == "remove":
        if not ours:
            log("OK", f"{name} has no startupProbe from this fix")
            return False
        if a.preview:
            log("PREVIEW", f"would remove the startupProbe from {name}")
            return False
        oc("-n", wf.ns, "patch", "deployment", name, "--type=json", "-p",
           json.dumps([{"op": "remove", "path": f"/spec/template/spec/containers/{idx}/startupProbe"}]))
        log("FIX", f"removed the startupProbe from {name}; workers roll once")
    else:
        return False
    wait_rollout(wf, a.worker_timeout)
    wf.refresh()
    return True


# --------------------------------------------------------------------------- workers
def assess_workers(wf, builds, a):
    """-> (broken [(pod, reason)], waiting [(pod, reason)], healthy count)"""
    broken, waiting, healthy = [], [], 0
    for p in wf.pods(wf.worker):
        name = p["metadata"]["name"]
        if p["metadata"].get("deletionTimestamp"):
            continue
        started = parse_time(p["status"].get("startTime"))
        age = (now_utc() - started).total_seconds() if started else 0
        if p["status"].get("phase") != "Running":
            waiting.append((name, f"phase {p['status'].get('phase')}"))
            continue
        st = worker_state(wf, name)
        if st is None:
            waiting.append((name, "could not exec into it"))
            continue
        count, rev, version = st
        b = builds.get(version)
        if count == 0:
            (broken if age > 120 or pod_ready(p) else waiting).append((name, f"{MODULES_DIR} is empty (build download failed)"))
        elif b and b["build"] and b["buildModules"] and count < b["buildModules"]:
            broken.append((name, f"only {count} of {b['buildModules']} module entries (partial download)"))
        elif b and b["build"] and rev and rev != b["build"]["etag"]:
            built = parse_time(b["build"]["mtime"])
            lag = (now_utc() - built).total_seconds() if built else 0
            msg = f"runs build {rev[:12]}, latest is {b['build']['etag'][:12]} ({ago(built)})"
            # A worker finishes running flows before it restarts for a new build (up to 30 min).
            (broken if lag > a.worker_grace_seconds else waiting).append((name, msg))
        else:
            healthy += 1
    return broken, waiting, healthy


def pod_progress(p):
    """Short state of a starting pod: phase, waiting reason, ready containers."""
    sts = p["status"].get("containerStatuses") or []
    reasons = {c["state"]["waiting"].get("reason") for c in sts if (c.get("state") or {}).get("waiting")}
    reasons.discard(None)
    ready = sum(1 for c in sts if c.get("ready"))
    return f"{p['status'].get('phase', '?')}{' ' + ','.join(sorted(reasons)) if reasons else ''}, {ready}/{len(sts) or '?'} containers ready"


def wait_replacement(wf, builds, known_pods, a):
    t0 = time.time()
    deadline = t0 + a.worker_timeout
    last_print = 0.0
    while time.time() < deadline:
        time.sleep(5)
        new_pods = [p for p in wf.pods(wf.worker) if p["metadata"]["name"] not in known_pods]
        if time.time() - last_print >= PROGRESS_EVERY:
            state = "; ".join(f"{p['metadata']['name']}: {pod_progress(p)}" for p in new_pods) or "no new pod scheduled yet"
            log("WAIT", f"replacement worker, {dur(time.time() - t0)} elapsed (limit {dur(a.worker_timeout)}): {state}")
            last_print = time.time()
        for p in new_pods:
            name = p["metadata"]["name"]
            if not pod_ready(p):
                continue
            st = worker_state(wf, name)
            if not st:
                continue
            count, rev, version = st
            b = builds.get(version) or {}
            need = b.get("buildModules") or 1
            if count >= need:
                return name, True, f"{count} module entries, build {rev[:12]}"
            return name, False, f"only {count} module entries"
    return None, False, f"no ready replacement within {a.worker_timeout}s"


def heal_workers(wf, builds, a):
    broken, waiting, healthy = assess_workers(wf, builds, a)
    for name, why in waiting:
        log("INFO", f"worker {name}: {why} - not touched this round")
    for name, why in broken:
        log("FOUND", f"worker {name}: {why}")
    if not broken:
        if healthy:
            log("OK", f"{healthy} worker(s) loaded the latest build")
        return True
    if a.preview or not a.restart_workers:
        log("PREVIEW" if a.preview else "INFO", f"would replace {len(broken)} worker pod(s), one at a time")
        return False
    all_ok = True
    for n, (name, _) in enumerate(broken, 1):
        for attempt in range(1, 4):
            known = {p["metadata"]["name"] for p in wf.pods(wf.worker)}
            log("FIX", f"replacing worker {n}/{len(broken)}: {name} (attempt {attempt}/3)")
            oc("-n", wf.ns, "delete", "pod", name, "--wait=false")
            new, ok, detail = wait_replacement(wf, builds, known, a)
            if ok:
                log("OK", f"worker {new}: {detail}")
                break
            log("WARN", f"replacement {new or '-'}: {detail}")
            if not new:
                all_ok = False
                break
            name = new
            sleep_progress(20 * attempt, f"before replacing {name} again")
        else:
            all_ok = False
            log("ERROR", f"worker {name} still cannot load the build after 3 replacements; check object storage (NooBaa)")
    return all_ok


# --------------------------------------------------------------------------- state (CronJob)
def load_state(ref):
    """{fingerprint: build module entries} of builds verified complete earlier."""
    if not ref:
        return {}, None
    ns, name = ref.split("/", 1)
    res = oc("-n", ns, "get", "configmap", name, "-o", "json", check=False)
    if res.returncode != 0:
        log("WARN", f"state ConfigMap {ref} not readable; scanning the full build")
        return {}, (ns, name)
    data = json.loads(res.stdout).get("data") or {}
    try:
        known = json.loads(data.get(STATE_KEY) or "{}")
        return (known if isinstance(known, dict) else {}), (ns, name)
    except ValueError:
        return {}, (ns, name)


def save_state(state_ref, known, scan):
    if not state_ref:
        return
    fresh = {r["fp"]: r["buildModules"] for r in scan["results"] if not stale_reasons(r) and r["buildModules"]}
    keep = dict(list(fresh.items()) + [(k, v) for k, v in known.items() if k not in fresh][:STATE_KEEP - len(fresh)])
    if keep == known:
        return
    ns, name = state_ref
    oc("-n", ns, "patch", "configmap", name, "--type=merge", "-p", json.dumps({"data": {STATE_KEY: json.dumps(keep)}}), check=False)


# --------------------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-n", "--namespace", required=True, help="Concert Workflows namespace")
    ap.add_argument("--preview", action="store_true", help="report only, change nothing")
    ap.add_argument("--no-rebuild", dest="rebuild", action="store_false", help="never request a build")
    ap.add_argument("--no-restart-workers", dest="restart_workers", action="store_false", help="never replace worker pods")
    ap.add_argument("--startup-probe", choices=["ensure", "remove", "skip"], default="skip")
    ap.add_argument("--state-configmap", help="<ns>/<name>: remember verified builds so unchanged ones skip the archive scan")
    ap.add_argument("--no-wait-quiet", dest="wait_quiet", action="store_false",
                    help="skip this round instead of waiting while integrations are still being imported")
    ap.add_argument("--quiet-seconds", type=int, default=180, help="time since the last import before rebuilding (180)")
    ap.add_argument("--rebuild-attempts", type=int, default=4)
    ap.add_argument("--build-timeout", type=int, default=900, help="seconds to wait for one build (900)")
    ap.add_argument("--worker-timeout", type=int, default=600, help="seconds to wait for a replacement worker (600)")
    ap.add_argument("--worker-grace-seconds", type=int, default=2700,
                    help="how long a worker may keep an older build while it finishes flows (2700)")
    a = ap.parse_args()

    try:
        wf = Workflows(a.namespace)
        log("INFO", f"Workflows in {a.namespace}: workers {wf.worker['metadata']['name']}, builder {wf.builder['metadata']['name']}")

        if a.startup_probe == "remove":
            ensure_startup_probe(wf, "remove", a)
            return 0

        versions = set()
        for p in wf.pods(wf.worker):
            if p["status"].get("phase") == "Running":
                st = worker_state(wf, p["metadata"]["name"])
                if st and st[2]:
                    versions.add(st[2])
        known, state_ref = load_state(a.state_configmap)
        scan = probe(wf, sorted(versions), known)
        if not versions:
            # No worker to ask: check the versions that have builds.
            versions = set(scan["buildVersions"])
            if not versions:
                log("ERROR", "no running worker and no stored build: nothing to compare against")
                return 2
            scan = probe(wf, sorted(versions), known)
        versions = sorted(versions)

        healthy = True
        if report_build(scan):
            if a.preview or not a.rebuild:
                log("PREVIEW" if a.preview else "INFO", "would request a rebuild")
                healthy = False
            else:
                new_scan = repair_build(wf, versions, scan, a)
                if new_scan is None:
                    healthy = True  # imports in progress: the API builds; the next run checks again
                else:
                    scan = new_scan
                    healthy = not any(stale_reasons(r) for r in scan["results"] if not r["cached"])

        if a.startup_probe == "ensure":
            ensure_startup_probe(wf, "ensure", a)

        builds = {r["version"]: r for r in scan["results"]}
        healthy = heal_workers(wf, builds, a) and healthy
        if healthy and not a.preview:
            save_state(state_ref, known, scan)
        return 0 if healthy else 1
    except RuntimeError as e:
        log("ERROR", str(e))
        return 2


if __name__ == "__main__":
    sys.exit(main())
