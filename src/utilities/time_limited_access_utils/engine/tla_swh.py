"""Software Hub (zen) REST client for the time-limited-access engine.

SwhClient(base_url, username, password, verify_tls=False, opener=None, dry_run=False, log=None)
    request(method, path, body=None) -> (status, parsed JSON or text)

  * Signs in lazily with POST /icp4d-api/v1/authorize and signs in again once on a 401.
  * Dry run: GET goes through; every other method is not sent. It is logged (keys that look secret are masked)
    and answers (200, {"dry_run": True}).
  * Network failures raise SwhError. HTTP error codes are returned, not raised.
  * Fail fast: after a network failure or a failed sign-in the client counts Software Hub as unreachable and every
    later request in the same run raises SwhError at once, instead of waiting for another timeout (a sweep would
    otherwise spend 2 x timeout per due record and run out of job time before reaching the OpenShift side of the
    later records). new_run() clears that; tla.main calls it at the start of each run on a client it was given.
  * `opener` is anything with open(urllib.request.Request, timeout=...) -> response; tests inject one.

make_swh_client(ctx, namespace=None) picks the URL and the credentials (contract §C) and returns None when either
is missing. Tests can replace it by setting CLIENT_FACTORY = callable(ctx, namespace) -> client.

The password is never printed or logged. Python 3.9 compatible, standard library only.
"""
from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Optional, Tuple

AUTHORIZE_PATH = "/icp4d-api/v1/authorize"
SECRET_NAME = "platform-auth-idp-credentials"
SECRET_HINTS = ("password", "passwd", "secret", "token", "apikey", "api_key", "credential")

# Test hook: callable(ctx, namespace) -> client or None. When set, make_swh_client returns its result.
CLIENT_FACTORY = None  # type: Optional[Callable[[Any, Optional[str]], Any]]


class SwhError(Exception):
    """Software Hub could not be reached or refused sign-in."""


def redact(body: Any) -> Any:
    """Copy of a request body with secret-looking values masked, for logs."""
    if isinstance(body, dict):
        return {k: ("***" if any(h in str(k).lower() for h in SECRET_HINTS) else redact(v)) for k, v in body.items()}
    if isinstance(body, list):
        return [redact(v) for v in body]
    return body


class SwhClient:
    def __init__(self, base_url: str, username: str, password: str, verify_tls: bool = False,
                 opener: Any = None, dry_run: bool = False, log: Optional[Callable[[str, str], None]] = None,
                 timeout: int = 60):
        self.base_url = str(base_url).rstrip("/")
        self.username = username
        self._password = password
        self.verify_tls = verify_tls
        self.dry_run = dry_run
        self.timeout = timeout
        self._log = log
        self._token = None  # type: Optional[str]
        self._unreachable = None  # type: Optional[str]
        if opener is None:
            ctx = ssl.create_default_context() if verify_tls else ssl._create_unverified_context()
            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=ctx))
        self.opener = opener

    def __repr__(self) -> str:  # never show the password
        return "SwhClient(%r, user=%r)" % (self.base_url, self.username)

    def log(self, level: str, msg: str) -> None:
        if self._log:
            self._log(level, msg)

    def new_run(self) -> None:
        """Forgets an earlier "unreachable" (a new run tries Software Hub again)."""
        self._unreachable = None

    @property
    def unreachable(self) -> Optional[str]:
        """Why Software Hub counts as unreachable for the rest of this run, or None."""
        return self._unreachable

    def _give_up(self, why: str) -> SwhError:
        self._unreachable = why
        self.log("WARN", "Software Hub is unreachable (%s); not tried again in this run" % why)
        return SwhError(why)

    # -- plumbing ------------------------------------------------------------------------------------------------
    def _send(self, method: str, path: str, body: Any = None, auth: bool = True) -> Tuple[int, Any]:
        url = self.base_url + (path if path.startswith("/") else "/" + path)
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if auth and self._token:
            headers["Authorization"] = "Bearer " + self._token
        req = urllib.request.Request(url, data=data, method=method.upper(), headers=headers)
        try:
            resp = self.opener.open(req, timeout=self.timeout)
            status = getattr(resp, "status", None) or resp.getcode()
            raw = resp.read()
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                raw = e.read()
            except Exception:
                raw = b""
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise self._give_up("%s %s: %s" % (method.upper(), path.split("?", 1)[0], getattr(e, "reason", e)))
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw or "")
        try:
            return int(status), (json.loads(text) if text.strip() else None)
        except ValueError:
            return int(status), text

    def sign_in(self) -> None:
        status, data = self._send("POST", AUTHORIZE_PATH, {"username": self.username, "password": self._password},
                                  auth=False)
        token = data.get("token") if isinstance(data, dict) else None
        if status != 200 or not token:
            raise self._give_up("Software Hub sign-in as %r failed (HTTP %s)" % (self.username, status))
        self._token = token

    # -- public --------------------------------------------------------------------------------------------------
    def request(self, method: str, path: str, body: Any = None) -> Tuple[int, Any]:
        method = method.upper()
        if self.dry_run and method not in ("GET", "HEAD"):
            shown = "" if body is None else " " + json.dumps(redact(body), sort_keys=True)
            self.log("INFO", "[DRY-RUN] would send %s %s%s" % (method, path, shown))
            return 200, {"dry_run": True}
        if self._unreachable:
            raise SwhError("Software Hub unreachable earlier in this run (%s); not tried again" % self._unreachable)
        if not self._token:
            self.sign_in()
        status, data = self._send(method, path, body)
        if status == 401:
            self._token = None
            self.sign_in()
            status, data = self._send(method, path, body)
        return status, data


def _first(env: Dict[str, str], *names: str) -> str:
    for n in names:
        v = (env.get(n) or "").strip()
        if v:
            return v
    return ""


def make_swh_client(ctx: Any, namespace: Optional[str] = None) -> Optional[SwhClient]:
    """Client for this cluster's Software Hub, or None when no URL or no credentials can be found.

    URL:         $TLA_SWH_URL, else $CPD_URL, else in the pod https://ibm-nginx-svc.<ns>.svc:443, else locally the
                 `cpd` route in <ns>.
    Credentials: $CPD_USERNAME / $CPD_PASSWORD, else secret platform-auth-idp-credentials (admin_username,
                 admin_password) in <ns>.
    <ns>:        `namespace`, else $TLA_SWH_NAMESPACE, else $PROJECT_CPD_INST_OPERANDS.
    Kube errors (other than not found) propagate, so a sweep keeps the adapter pending instead of skipping it.
    """
    if CLIENT_FACTORY is not None:
        return CLIENT_FACTORY(ctx, namespace)
    env = ctx.env
    ns = namespace or _first(env, "TLA_SWH_NAMESPACE", "PROJECT_CPD_INST_OPERANDS")
    url = _first(env, "TLA_SWH_URL", "CPD_URL")
    if not url and ns:
        if ctx.mode == "pod":
            url = "https://ibm-nginx-svc.%s.svc:443" % ns
        else:
            route = ctx.kube.get("route.route.openshift.io", "cpd", ns)
            host = ((route or {}).get("spec") or {}).get("host")
            if host:
                url = "https://" + host
    if not url:
        return None
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    user, password = _first(env, "CPD_USERNAME"), env.get("CPD_PASSWORD") or ""
    if not (user and password) and ns:
        data = ctx.kube.secret_data(SECRET_NAME, ns) or {}
        user, password = data.get("admin_username") or "", data.get("admin_password") or ""
    if not (user and password):
        return None
    verify = _first(env, "TLA_SWH_VERIFY_TLS").lower() in ("1", "true", "yes")
    return SwhClient(url, user, password, verify_tls=verify, dry_run=ctx.dry_run, log=ctx.log)
