"""Derived-product reporters of the time-limited-access engine (plan §5.3).

Kubecost (openshift mode), Confluent Control Center and Flink (openshift auth) sit behind an oauth-proxy that lets a
user in when OpenShift allows them `get services` in the product's namespace. So their access follows OpenShift RBAC:
the openshift adapter's deactivation already takes it away, and these adapters only report.

  applies()   the product's custom resources exist somewhere on the cluster (a missing CRD = not installed)
  discover()  for each product namespace, the same check the oauth-proxy makes (`oc auth can-i get services -n NS
              --as USER`, or --as-group GROUP for a group). Returns None when no namespace lets the subject in.
              A user is checked with their OpenShift groups too (--as-group for system:authenticated,
              system:authenticated:oauth and each group listing them): impersonation does not add Group
              memberships, and guest access usually comes through a group binding.
              In pod mode nothing is checked: {"derived_from": "openshift", "detail": "not checked in pod"}.
  deactivate / reactivate / delete do nothing (derived_from = "openshift"; the engine never calls them).

The check assumes the product uses OpenShift login. Kubecost in oidc/saml mode and Confluent basic auth are not
managed here.

Python 3.9 compatible, standard library only.
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from tla_adapters import Adapter  # noqa: E402

# Placeholder user for group checks: `oc auth can-i --as-group` needs an --as user as well.
GROUP_CHECK_USER = "tla-access-check"
# Groups every signed-in OpenShift user has (the oauth-proxy's SubjectAccessReview carries them).
AUTHENTICATED_GROUPS = ("system:authenticated", "system:authenticated:oauth")
OCP_GROUP_KIND = "group.user.openshift.io"
_CACHE_ATTR = "_tla_derived_namespaces"


def user_groups(ctx: Any, user: str) -> List[str]:
    """The OpenShift groups listing `user`. Uses the openshift adapter's list (kept current through its writes)
    when it is loaded, else lists the groups. Raises when the list can't be read."""
    ocp = ctx.adapter("openshift") if hasattr(ctx, "adapter") else None
    lister = getattr(ocp, "_list", None) if ocp is not None else None
    items = lister(ctx, OCP_GROUP_KIND) if callable(lister) else ctx.kube.list(OCP_GROUP_KIND)
    out = set()
    for g in items or []:
        if isinstance(g, dict) and user in [str(u) for u in (g.get("users") or [])]:
            name = (g.get("metadata") or {}).get("name")
            if name:
                out.add(str(name))
    return sorted(out)


class DerivedReporter(Adapter):
    """Reports access to a product that follows OpenShift RBAC through an oauth-proxy."""

    derived_from = "openshift"
    resources = ()  # type: Tuple[str, ...]
    verb = "get"
    resource = "services"

    def __init__(self, name: str, resources: Tuple[str, ...]):
        self.name = name
        self.resources = tuple(resources)

    def namespaces(self, ctx: Any) -> List[str]:
        """Namespaces holding this product's custom resources (cached on ctx for the run)."""
        cache = getattr(ctx, _CACHE_ATTR, None)
        if cache is None:
            cache = {}
            setattr(ctx, _CACHE_ATTR, cache)
        if self.name not in cache:
            found = set()
            for res in self.resources:
                for obj in ctx.kube.list(res, all_namespaces=True) or []:
                    ns = (obj.get("metadata") or {}).get("namespace")
                    if ns:
                        found.add(ns)
            cache[self.name] = sorted(found)
        return list(cache[self.name])

    def applies(self, ctx: Any) -> bool:
        return bool(self.namespaces(ctx))

    def discover(self, ctx: Any, subject: Dict[str, str]) -> Optional[Dict[str, Any]]:
        if ctx.mode == "pod":
            return {"derived_from": "openshift", "detail": "not checked in pod"}
        reach = []  # type: List[str]
        unknown = []  # type: List[str]
        groups = []  # type: List[str]
        groups_note = None  # type: Optional[str]
        if subject["kind"] != "group":
            groups = list(AUTHENTICATED_GROUPS)
            try:
                groups += user_groups(ctx, subject["name"])
            except Exception as e:  # noqa: BLE001 - checked without them; said so in the result
                groups_note = "OpenShift groups not read (%s); group-granted access not seen" % e
                ctx.log("WARN", "%s: could not read the OpenShift groups of %s: %s" % (self.name, subject["name"], e))
        for ns in self.namespaces(ctx):
            try:
                if subject["kind"] == "group":
                    ok = ctx.kube.can_i(self.verb, self.resource, namespace=ns, as_user=GROUP_CHECK_USER,
                                        as_groups=[subject["name"]])
                else:
                    ok = ctx.kube.can_i(self.verb, self.resource, namespace=ns, as_user=subject["name"],
                                        as_groups=groups)
            except Exception as e:  # noqa: BLE001 - one namespace must not hide the others
                ctx.log("WARN", "%s: could not check %s %s in %s: %s"
                        % (self.name, subject["kind"], subject["name"], ns, e))
                unknown.append(ns)
                continue
            if ok:
                reach.append(ns)
        if not reach and not unknown:
            if groups_note:
                return {"derived_from": "openshift", "check": "%s %s" % (self.verb, self.resource),
                        "namespaces": [], "unknown": self.namespaces(ctx), "note": groups_note}
            return None
        out = {"derived_from": "openshift", "check": "%s %s" % (self.verb, self.resource),
               "namespaces": reach}  # type: Dict[str, Any]
        if unknown:
            out["unknown"] = unknown
        if groups_note:
            out["note"] = groups_note
        return out

    def deactivate(self, ctx: Any, subject: Dict[str, str], record: Dict[str, Any]) -> Dict[str, Any]:
        return {}

    def reactivate(self, ctx: Any, subject: Dict[str, str], snapshot: Any, record: Dict[str, Any]) -> None:
        return None

    def delete(self, ctx: Any, subject: Dict[str, str], record: Dict[str, Any]) -> None:
        return None


ADAPTERS = [
    DerivedReporter("kubecost", ("kubecost.charts.kubecost.com",)),
    DerivedReporter("confluent_c3", ("controlcenter.platform.confluent.io",)),
    DerivedReporter("flink", ("flinkenvironment.platform.confluent.io", "flinkapplication.platform.confluent.io")),
]
