"""Adapter base class, run Context and the adapter registry of the time-limited-access engine.

An adapter is one product (OpenShift, Software Hub, ...). It gets everything through `ctx`: the cluster (ctx.kube),
the Software Hub client (ctx.swh), the mode, dry run, "now", the environment and the logger. The engine calls:

    applies(ctx) -> bool                              is the product on this cluster?
    discover(ctx, subject) -> dict | None             what the subject has here; None = not present
    deactivate(ctx, subject, record) -> dict          take access away; returns the snapshot reactivate replays
    reactivate(ctx, subject, snapshot, record)        give it back (local only: raise LocalOnly in pod mode)
    delete(ctx, subject, record)                      remove the account / group and what it was given
    group_members(ctx, group) -> list[str] | None     optional; users in a group (the openshift adapter answers)

`subject` is {"kind": "user"|"group", "name": "..."}. Every call is idempotent. A failure raises (AdapterError or
anything else); the engine keeps that adapter in `pending` and retries on the next sweep.

"Derived" adapters (derived_from = "openshift") only report in discover(); the engine never calls their
deactivate/delete.

REGISTRY is filled on first use from the modules tla_openshift, tla_softwarehub, tla_concert, tla_derived (in that
order). Each
module exposes ADAPTERS = [instances] (or a single ADAPTER). A module that is not there is skipped quietly; a module
that fails to import for another reason is kept in REGISTRY_ERRORS, and `sweep` refuses to run with it.

Python 3.9 compatible, standard library only.
"""
from __future__ import annotations

import importlib
import os
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, TextIO

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

import tla_time  # noqa: E402

ADAPTER_MODULES = ("tla_openshift", "tla_softwarehub", "tla_concert", "tla_derived")

_UNSET = object()


class LocalOnly(Exception):
    """Raised by reactivate (or any grant) when it is asked to run inside the pod."""


class AdapterError(Exception):
    """A product call failed; the engine keeps the adapter pending.

    AdapterError(msg, partial_snapshot=dict) from deactivate(): what was already taken away before the failure.
    The engine stores it as this adapter's snapshot (so reactivate can give it back) and keeps the adapter
    pending. Any exception with a `partial_snapshot` attribute is treated the same way.
    """

    def __init__(self, *args: Any, partial_snapshot: Optional[Dict[str, Any]] = None):
        super().__init__(*args)
        self.partial_snapshot = partial_snapshot


class Adapter:
    name = ""
    derived_from = None  # type: Optional[str]

    def applies(self, ctx: "Context") -> bool:
        return True

    def discover(self, ctx: "Context", subject: Dict[str, str]) -> Optional[Dict[str, Any]]:
        return None

    def deactivate(self, ctx: "Context", subject: Dict[str, str], record: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    def reactivate(self, ctx: "Context", subject: Dict[str, str], snapshot: Any, record: Dict[str, Any]) -> None:
        if ctx.mode == "pod":
            raise LocalOnly("%s: reactivate runs locally only" % self.name)

    def delete(self, ctx: "Context", subject: Dict[str, str], record: Dict[str, Any]) -> None:
        return None

    # Optional. Return None when this adapter does not know about groups.
    # def group_members(self, ctx, group: str) -> Optional[List[str]]

    def __repr__(self) -> str:
        return "<adapter %s>" % self.name


class Context:
    """Everything one engine run needs.

    Context(kube, mode="local", dry_run=False, now=None, env=None, swh=<lazy>, adapters=None, tz=None,
            quiet=False, out=None)

      kube      Kube or FakeKube
      mode      "local" (cluster-admin on a workstation) or "pod" (the sweeper CronJob)
      now       aware UTC datetime ("now" for the whole run)
      env       dict of settings (defaults to os.environ)
      swh       a SwhClient-like object, None, or left out: then built on first use by tla_swh.make_swh_client
      adapters  list of Adapter instances; left out = REGISTRY
      tz        display / parse zone (None = system local; always UTC in pod mode)
      out       stream for log lines (default stdout); quiet drops INFO lines
    """

    def __init__(self, kube: Any, mode: str = "local", dry_run: bool = False, now: Optional[datetime] = None,
                 env: Optional[Dict[str, str]] = None, swh: Any = _UNSET, adapters: Optional[List[Adapter]] = None,
                 tz: Any = None, quiet: bool = False, out: Optional[TextIO] = None):
        self.kube = kube
        self.mode = mode
        self.dry_run = bool(dry_run)
        self.now = now or tla_time.now(env=env if env is not None else os.environ)
        self.env = dict(os.environ) if env is None else dict(env)
        self._swh = swh
        self._adapters = adapters
        self.tz = timezone.utc if mode == "pod" else tz  # inside the pod everything is UTC
        self.quiet = quiet
        self.out = out
        self.logs = []  # type: List[tuple]
        self._actor = None  # type: Optional[str]
        self.cache = {}  # type: Dict[str, Any]  # per-run reads the engine may reuse (cluster-admin bindings, groups)

    # -- logging -------------------------------------------------------------------------------------------------
    def log(self, level: str, msg: str) -> None:
        level = str(level).upper()
        self.logs.append((level, msg))
        if self.quiet and level in ("INFO", "DEBUG"):
            return
        if level == "DEBUG" and not self.env.get("TLA_DEBUG"):
            return
        stream = self.out or sys.stdout
        stream.write("[%s] %s\n" % (level, msg))
        stream.flush()

    # -- lazy pieces ---------------------------------------------------------------------------------------------
    @property
    def swh(self) -> Any:
        if self._swh is _UNSET:
            import tla_swh  # noqa: PLC0415
            client = tla_swh.make_swh_client(self)
            if client is None:
                return None  # not cached: a later call may find it (e.g. after the namespace is known)
            self._swh = client
        return self._swh

    @swh.setter
    def swh(self, value: Any) -> None:
        self._swh = value

    @property
    def adapters(self) -> List[Adapter]:
        return list(REGISTRY) if self._adapters is None else list(self._adapters)

    @property
    def namespace(self) -> str:
        return self.env.get("TLA_NAMESPACE") or "time-limited-access"

    @property
    def actor(self) -> str:
        """Who is acting, for history entries: "local:<oc whoami>" or "pod:<service account>"."""
        if self._actor is None:
            try:
                who = self.kube.whoami()
            except Exception:
                who = "unknown"
            self._actor = ("pod:" if self.mode == "pod" else "local:") + (who or "unknown")
        return self._actor

    def adapter(self, name: str) -> Optional[Adapter]:
        for a in self.adapters:
            if a.name == name:
                return a
        return None

    def group_members(self, group: str) -> Optional[List[str]]:
        """Users in `group`, from the first adapter that implements group_members(); None if none can tell."""
        for a in self.adapters:
            fn = getattr(a, "group_members", None)
            if fn is None:
                continue
            try:
                members = fn(self, group)
            except Exception as e:  # noqa: BLE001 - a lookup failure must not stop the caller
                self.log("WARN", "%s: could not list members of group %s: %s" % (a.name, group, e))
                continue
            if members is not None:
                return [str(m) for m in members]
        return None


# ---------------------------------------------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------------------------------------------
REGISTRY_ERRORS = {}  # type: Dict[str, str]


def _module_adapters(mod: Any) -> List[Adapter]:
    found = getattr(mod, "ADAPTERS", None)
    if found is None:
        single = getattr(mod, "ADAPTER", None)
        found = [single] if single is not None else []
    return [a for a in found if a is not None]


def load_adapters(modules: tuple = ADAPTER_MODULES) -> List[Adapter]:
    """Imports the adapter modules by name. Missing modules are skipped; broken ones go to REGISTRY_ERRORS."""
    out = []  # type: List[Adapter]
    for name in modules:
        try:
            mod = importlib.import_module(name)
        except ImportError as e:
            if getattr(e, "name", None) == name:
                continue  # not written / not shipped: fine
            REGISTRY_ERRORS[name] = "%s: %s" % (type(e).__name__, e)
            continue
        except Exception as e:  # noqa: BLE001 - a broken adapter must be reported, not crash every verb
            REGISTRY_ERRORS[name] = "%s: %s" % (type(e).__name__, e)
            continue
        out.extend(_module_adapters(mod))
    return out


class _LazyRegistry(list):
    """Ordered list of adapter instances, loaded on first use (avoids import cycles with the adapter modules)."""

    _loaded = False

    def _ensure(self) -> None:
        if not self._loaded:
            self._loaded = True
            list.extend(self, load_adapters())

    def __iter__(self):
        self._ensure()
        return list.__iter__(self)

    def __len__(self) -> int:
        self._ensure()
        return list.__len__(self)

    def __getitem__(self, i):
        self._ensure()
        return list.__getitem__(self, i)

    def __bool__(self) -> bool:
        return len(self) > 0

    def __repr__(self) -> str:
        self._ensure()
        return list.__repr__(self)


REGISTRY = _LazyRegistry()
