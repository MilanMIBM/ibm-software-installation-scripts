"""Shared fakes for the time-limited-access (tla) engine tests.

Import from a test:

    sys.path.insert(0, str(REPO / "tests"))
    from fakes.tla import ENGINE_DIR, engine, RecordingAdapter, FakeSwh, make_ctx, cli, group_obj, user_obj

engine()            puts the engine folder on sys.path and returns a namespace with the modules
                    (tla, tla_time, tla_kube, tla_store, tla_swh, tla_adapters)
FakeKube            re-exported from tla_kube (in-memory cluster)
RecordingAdapter    a tiny in-memory adapter: records calls, can fail on demand, answers group_members
FakeSwh             fake Software Hub behind a urllib-style opener (no network); .client() gives a SwhClient
swh_http_server()   context manager: a real local http.server running a handler, for http-level tests
make_ctx(...)       a Context on a FakeKube with fixed "now" and test adapters
cli(argv, ...)      runs tla.main() and returns (exit code, stdout, stderr)

Other owners may ADD files here (contract §B); edit this one only through the CORE owner.
"""
from __future__ import annotations

import contextlib
import io
import json
import sys
import threading
import types
import urllib.error
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
ENGINE_DIR = REPO / "src/utilities/time_limited_access_utils/engine"
if str(ENGINE_DIR) not in sys.path:
    sys.path.insert(0, str(ENGINE_DIR))

import tla  # noqa: E402
import tla_adapters  # noqa: E402
import tla_kube  # noqa: E402
import tla_store  # noqa: E402
import tla_swh  # noqa: E402
import tla_time  # noqa: E402
from tla_kube import FakeKube  # noqa: E402,F401

NOW = "2026-12-01T12:00:00Z"


def engine():
    return types.SimpleNamespace(tla=tla, tla_time=tla_time, tla_kube=tla_kube, tla_store=tla_store,
                                 tla_swh=tla_swh, tla_adapters=tla_adapters)


# ---------------------------------------------------------------------------------------------------------------
# cluster objects
# ---------------------------------------------------------------------------------------------------------------
def group_obj(name, users=(), annotations=None, labels=None):
    md = {"name": name}
    if annotations:
        md["annotations"] = dict(annotations)
    if labels:
        md["labels"] = dict(labels)
    return {"apiVersion": "user.openshift.io/v1", "kind": "Group", "metadata": md, "users": list(users)}


def user_obj(name, identities=()):
    return {"apiVersion": "user.openshift.io/v1", "kind": "User", "metadata": {"name": name},
            "identities": list(identities)}


# ---------------------------------------------------------------------------------------------------------------
# adapter
# ---------------------------------------------------------------------------------------------------------------
class RecordingAdapter(tla_adapters.Adapter):
    """In-memory adapter for engine tests.

    RecordingAdapter(name="fake", present=True, members=None, fail=None, derived_from=None)
      present   discover() answers {"present": True} (or None when False)
      members   dict group -> [users]; group_members() answers from it (None = not implemented here)
      fail      set of method names that raise AdapterError ("deactivate", "delete", "reactivate", "applies")
      calls     list of (method, subject name)
      active    set of subject names that currently have access (deactivate removes, reactivate adds back)
    """

    def __init__(self, name="fake", present=True, members=None, fail=None, derived_from=None, applies=True):
        self.name = name
        self.present = present
        self.members = members
        self.fail = set(fail or ())
        self.derived_from = derived_from
        self._applies = applies
        self.calls = []
        self.active = set()

    def _maybe_fail(self, method):
        if method in self.fail:
            raise tla_adapters.AdapterError("%s: %s failed (test)" % (self.name, method))

    def applies(self, ctx):
        self._maybe_fail("applies")
        return self._applies

    def discover(self, ctx, subject):
        self.calls.append(("discover", subject["name"]))
        if not self.present:
            return None
        out = {"present": True}
        if subject["kind"] == "group" and self.members is not None:
            out["members"] = list(self.members.get(subject["name"], []))
        return out

    def deactivate(self, ctx, subject, record):
        self.calls.append(("deactivate", subject["name"]))
        self._maybe_fail("deactivate")
        if not ctx.dry_run:
            self.active.discard(subject["name"])
        return {"removed": [subject["name"]]}

    def reactivate(self, ctx, subject, snapshot, record):
        tla_adapters.Adapter.reactivate(self, ctx, subject, snapshot, record)  # LocalOnly in pod mode
        self.calls.append(("reactivate", subject["name"]))
        self._maybe_fail("reactivate")
        if not ctx.dry_run:
            self.active.add(subject["name"])

    def delete(self, ctx, subject, record):
        self.calls.append(("delete", subject["name"]))
        self._maybe_fail("delete")
        if not ctx.dry_run:
            self.active.discard(subject["name"])

    def group_members(self, ctx, group):
        if self.members is None:
            return None
        return list(self.members.get(group, []))

    def called(self, method):
        return [n for m, n in self.calls if m == method]


# ---------------------------------------------------------------------------------------------------------------
# Software Hub
# ---------------------------------------------------------------------------------------------------------------
class _Resp:
    def __init__(self, status, body):
        self.status = status
        self._raw = body if isinstance(body, bytes) else json.dumps(body).encode() if body is not None else b""

    def getcode(self):
        return self.status

    def read(self):
        return self._raw


class FakeSwh:
    """Fake Software Hub behind a urllib-style opener. No network.

    FakeSwh(users={"alice": {"current_account_status": "enabled", "user_roles": ["r1"]}}, admin=("admin", "pw"))
      requests    list of (method, path, body) seen (authorize bodies are stored without the password)
      down        True -> every call raises URLError (Software Hub unreachable)
      routes      dict (METHOD, path-prefix) -> callable(fake, method, path, query, body) -> (status, json),
                  checked before the built-in routes; other owners extend through this
    Built-in routes: POST /icp4d-api/v1/authorize, GET/PUT /usermgmt/v1/user/<u>, DELETE /icp4d-api/v1/users/<u>.
    """

    BASE = "https://swh.fake"

    def __init__(self, users=None, admin=("admin", "secret-pw")):
        self.users = {k: dict(v) for k, v in (users or {}).items()}
        self.admin = admin
        self.requests = []
        self.down = False
        self.routes = {}
        self.tokens = set()
        self.expire_next_token = False

    def client(self, dry_run=False, log=None):
        return tla_swh.SwhClient(self.BASE, self.admin[0], self.admin[1], opener=self, dry_run=dry_run, log=log)

    # urllib opener protocol
    def open(self, req, timeout=None):
        if self.down:
            raise urllib.error.URLError("connection refused (fake)")
        parsed = urllib.parse.urlparse(req.full_url)
        body = json.loads(req.data.decode()) if req.data else None
        method = req.get_method()
        path = parsed.path
        query = dict(urllib.parse.parse_qsl(parsed.query))
        shown = dict(body, password="***") if isinstance(body, dict) and "password" in body else body
        self.requests.append((method, path + ("?" + parsed.query if parsed.query else ""), shown))
        for (m, prefix), fn in self.routes.items():
            if m == method and path.startswith(prefix):
                status, data = fn(self, method, path, query, body)
                return _Resp(status, data)
        if path == "/icp4d-api/v1/authorize":
            if body and (body.get("username"), body.get("password")) == tuple(self.admin):
                token = "tok-%d" % (len(self.tokens) + 1)
                self.tokens.add(token)
                return _Resp(200, {"token": token})
            return _Resp(401, {"message": "bad credentials"})
        auth = req.headers.get("Authorization") or req.get_header("Authorization") or ""
        token = auth.replace("Bearer ", "")
        if token not in self.tokens:
            return _Resp(401, {"message": "unauthorized"})
        if self.expire_next_token:
            self.expire_next_token = False
            self.tokens.discard(token)
            return _Resp(401, {"message": "token expired"})
        if path.startswith("/usermgmt/v1/user/"):
            u = urllib.parse.unquote(path.rsplit("/", 1)[1])
            if u not in self.users:
                return _Resp(404, {"message": "user not found"})
            if method == "GET":
                return _Resp(200, dict(self.users[u], username=u))
            if method == "PUT":
                if u == "admin":
                    return _Resp(400, {"message": "cannot update admin"})
                if body and "current_account_status" in body:
                    self.users[u]["current_account_status"] = body["current_account_status"]
                return _Resp(200, {"message": "updated"})
        if path.startswith("/icp4d-api/v1/users/") and method == "DELETE":
            u = urllib.parse.unquote(path.rsplit("/", 1)[1])
            if self.users.pop(u, None) is None:
                return _Resp(404, {"message": "user not found"})
            return _Resp(200, {"message": "deleted"})
        return _Resp(404, {"message": "no fake route for %s %s" % (method, path)})


@contextlib.contextmanager
def swh_http_server(handler):
    """Runs a real local HTTP server. handler(method, path, body_dict_or_None, headers) -> (status, json).

    Yields the base URL (http://127.0.0.1:<port>). Use with SwhClient(base_url, user, pw, opener=None).
    """

    class H(BaseHTTPRequestHandler):
        def _do(self):
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            body = json.loads(raw.decode()) if raw else None
            status, data = handler(self.command, self.path, body, dict(self.headers))
            payload = json.dumps(data).encode() if data is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _do

        def log_message(self, *a):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield "http://127.0.0.1:%d" % server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------------------------------------------
# contexts and CLI runs
# ---------------------------------------------------------------------------------------------------------------
def make_ctx(kube=None, adapters=None, now=NOW, mode="local", dry_run=False, env=None, swh=None, tz="UTC"):
    """Context on a FakeKube with a fixed now. swh=None means 'no Software Hub' (not the lazy lookup)."""
    kube = kube if kube is not None else FakeKube()
    kube.dry_run = dry_run
    return tla_adapters.Context(kube, mode=mode, dry_run=dry_run, now=tla_time.parse_iso(now),
                                env=dict(env or {}), swh=swh,
                                adapters=adapters if adapters is not None else [RecordingAdapter()],
                                tz=tla_time.resolve_tz(tz), out=io.StringIO())


def cli(argv, kube, adapters=None, env=None, now=NOW, swh=None, capsys=None):
    """Runs tla.main with the fakes. Returns (rc, stdout, stderr). Pass pytest's capsys to capture output."""
    env = dict(env or {})
    env.setdefault("TLA_TZ", "UTC")
    full = list(argv)
    if now and "--now-override" not in full:
        full = ["--now-override", now] + full
    if capsys is not None:
        capsys.readouterr()
    rc = tla.main(full, kube=kube, env=env, adapters=adapters if adapters is not None else [RecordingAdapter()],
                  swh=swh)
    if capsys is not None:
        out = capsys.readouterr()
        return rc, out.out, out.err
    return rc, "", ""
