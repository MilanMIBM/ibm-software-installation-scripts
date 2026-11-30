"""Cluster access for the time-limited-access engine.

Kube      talks to the cluster through the `oc` binary ($TLA_OC, default "oc"). Locally that is the logged-in
          cluster-admin; inside the sweeper pod it is the pod's ServiceAccount.
FakeKube  keeps objects in memory with the same methods. Tests use it; nothing here touches a cluster.

Adapters never run `oc` or subprocess themselves: every read and write goes through these methods, so dry run,
logging and tests work the same everywhere.

Kind strings are oc resource names, with the API group where one is needed, for example "configmap", "secret",
"group.user.openshift.io", "rolebinding.rbac.authorization.k8s.io" (contract §C).

Secret values are never printed or put into error messages. Python 3.9 compatible, standard library only.
"""
from __future__ import annotations

import base64
import copy
import json
import os
import subprocess
from typing import Any, Callable, Dict, List, Optional, Tuple


class KubeError(Exception):
    """Any failed cluster call."""


class NotFound(KubeError):
    pass


class Conflict(KubeError):
    """resourceVersion mismatch on replace: someone else wrote the object first."""


class AlreadyExists(KubeError):
    pass


# Short names -> full resource names, so callers and fakes can use either.
KIND_ALIASES = {
    "cm": "configmap", "configmaps": "configmap", "configmap": "configmap",
    "cronjob": "cronjob.batch", "cronjobs": "cronjob.batch",
    "secrets": "secret", "secret": "secret",
    "ns": "namespace", "namespaces": "namespace", "namespace": "namespace",
    "group": "group.user.openshift.io", "groups": "group.user.openshift.io",
    "user": "user.user.openshift.io", "users": "user.user.openshift.io",
    "identity": "identity.user.openshift.io", "identities": "identity.user.openshift.io",
    "oauthaccesstoken": "oauthaccesstoken.oauth.openshift.io",
    "oauthaccesstokens": "oauthaccesstoken.oauth.openshift.io",
    "useroauthaccesstoken": "useroauthaccesstoken.oauth.openshift.io",
    "rolebinding": "rolebinding.rbac.authorization.k8s.io", "rolebindings": "rolebinding.rbac.authorization.k8s.io",
    "clusterrolebinding": "clusterrolebinding.rbac.authorization.k8s.io",
    "clusterrolebindings": "clusterrolebinding.rbac.authorization.k8s.io",
    "role": "role.rbac.authorization.k8s.io", "clusterrole": "clusterrole.rbac.authorization.k8s.io",
    "validatingadmissionpolicy": "validatingadmissionpolicy.admissionregistration.k8s.io",
    "validatingadmissionpolicybinding": "validatingadmissionpolicybinding.admissionregistration.k8s.io",
    "oauth": "oauth.config.openshift.io",
    "route": "route.route.openshift.io", "routes": "route.route.openshift.io",
    "zenservice": "zenservice.zen.cpd.ibm.com", "zenservices": "zenservice.zen.cpd.ibm.com",
}

# Object "kind" field (as in a manifest) -> resource name, for objects handed to FakeKube or apply().
OBJECT_KIND_TO_RESOURCE = {
    "ConfigMap": "configmap", "Secret": "secret", "Namespace": "namespace",
    "Group": "group.user.openshift.io", "User": "user.user.openshift.io", "Identity": "identity.user.openshift.io",
    "OAuthAccessToken": "oauthaccesstoken.oauth.openshift.io",
    "UserOAuthAccessToken": "useroauthaccesstoken.oauth.openshift.io",
    "RoleBinding": "rolebinding.rbac.authorization.k8s.io",
    "ClusterRoleBinding": "clusterrolebinding.rbac.authorization.k8s.io",
    "Role": "role.rbac.authorization.k8s.io", "ClusterRole": "clusterrole.rbac.authorization.k8s.io",
    "ValidatingAdmissionPolicy": "validatingadmissionpolicy.admissionregistration.k8s.io",
    "ValidatingAdmissionPolicyBinding": "validatingadmissionpolicybinding.admissionregistration.k8s.io",
    "OAuth": "oauth.config.openshift.io", "Route": "route.route.openshift.io",
    "ZenService": "zenservice.zen.cpd.ibm.com", "CronJob": "cronjob.batch",
}

CLUSTER_SCOPED = {
    "namespace", "group.user.openshift.io", "user.user.openshift.io", "identity.user.openshift.io",
    "oauthaccesstoken.oauth.openshift.io", "clusterrolebinding.rbac.authorization.k8s.io",
    "clusterrole.rbac.authorization.k8s.io", "validatingadmissionpolicy.admissionregistration.k8s.io",
    "validatingadmissionpolicybinding.admissionregistration.k8s.io", "oauth.config.openshift.io",
}


def normalize_kind(kind: str) -> str:
    k = str(kind or "").strip()
    if k in OBJECT_KIND_TO_RESOURCE:
        return OBJECT_KIND_TO_RESOURCE[k]
    k = k.lower()
    return KIND_ALIASES.get(k, k)


def resource_of(obj: Dict[str, Any]) -> str:
    """Resource name for a manifest: its kind plus the API group from apiVersion."""
    kind = obj.get("kind") or ""
    if kind in OBJECT_KIND_TO_RESOURCE:
        return OBJECT_KIND_TO_RESOURCE[kind]
    api = obj.get("apiVersion") or ""
    group = api.split("/")[0] if "/" in api else ""
    return kind.lower() + ("." + group if group else "")


def _match_selector(labels: Dict[str, str], selector: Optional[str]) -> bool:
    """Equality selectors: 'a=b,c!=d,e' (e = label exists)."""
    if not selector:
        return True
    labels = labels or {}
    for part in [p.strip() for p in selector.split(",") if p.strip()]:
        if "!=" in part:
            k, v = part.split("!=", 1)
            if labels.get(k.strip()) == v.strip():
                return False
        elif "==" in part or "=" in part:
            k, v = part.split("==", 1) if "==" in part else part.split("=", 1)
            if labels.get(k.strip()) != v.strip():
                return False
        elif part.startswith("!"):
            if part[1:] in labels:
                return False
        elif part not in labels:
            return False
    return True


def merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7386 JSON merge patch (null removes a key)."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = copy.deepcopy(target) if isinstance(target, dict) else {}
    for k, v in patch.items():
        if v is None:
            result.pop(k, None)
        else:
            result[k] = merge_patch(result.get(k), v)
    return result


def _pointer(path: str) -> List[str]:
    if path == "":
        return []
    return [p.replace("~1", "/").replace("~0", "~") for p in path.lstrip("/").split("/")]


def json_patch(target: Any, ops: List[Dict[str, Any]]) -> Any:
    """RFC 6902 subset (add, remove, replace, test) for FakeKube. A failed test raises KubeError, like the API."""
    doc = copy.deepcopy(target)
    for op in ops:
        parts = _pointer(op.get("path", ""))
        parent = doc
        for p in parts[:-1]:
            parent = parent[int(p)] if isinstance(parent, list) else parent[p]
        last = parts[-1] if parts else None
        kind = op.get("op")
        try:
            if kind == "test":
                cur = parent[int(last)] if isinstance(parent, list) else parent.get(last)
                if cur != op.get("value"):
                    raise KubeError("json patch test failed at %s" % op.get("path"))
            elif kind == "remove":
                if isinstance(parent, list):
                    parent.pop(int(last))
                else:
                    del parent[last]
            elif kind in ("add", "replace"):
                if isinstance(parent, list):
                    if last == "-":
                        parent.append(copy.deepcopy(op.get("value")))
                    elif kind == "add":
                        parent.insert(int(last), copy.deepcopy(op.get("value")))
                    else:
                        parent[int(last)] = copy.deepcopy(op.get("value"))
                else:
                    parent[last] = copy.deepcopy(op.get("value"))
            else:
                raise KubeError("unsupported json patch op %r" % kind)
        except (KeyError, IndexError, ValueError, TypeError):
            raise KubeError("json patch %s failed at %s" % (kind, op.get("path")))
    return doc


def decode_secret(obj: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    if obj is None:
        return None
    out = {}
    for k, v in (obj.get("data") or {}).items():
        try:
            out[k] = base64.b64decode(v or "").decode("utf-8", errors="replace")
        except Exception:
            out[k] = ""
    for k, v in (obj.get("stringData") or {}).items():
        out[k] = v
    return out


class _KubeBase:
    dry_run = False

    def secret_data(self, name: str, namespace: str) -> Optional[Dict[str, str]]:
        """Secret values, base64-decoded. None when the secret does not exist."""
        return decode_secret(self.get("secret", name, namespace))


# ---------------------------------------------------------------------------------------------------------------
# real: oc subprocess
# ---------------------------------------------------------------------------------------------------------------
class Kube(_KubeBase):
    def __init__(self, oc: Optional[str] = None, dry_run: bool = False, timeout: int = 180,
                 env: Optional[Dict[str, str]] = None):
        self.oc = oc or os.environ.get("TLA_OC") or "oc"
        self.dry_run = dry_run
        self.timeout = timeout
        self.env = env
        self._whoami = None  # type: Optional[str]

    # -- plumbing ------------------------------------------------------------------------------------------------
    def _run(self, args: List[str], stdin: Optional[str] = None) -> Tuple[int, str, str]:
        try:
            res = subprocess.run([self.oc] + args, input=stdin, capture_output=True, text=True,
                                 timeout=self.timeout, env=self.env)
        except FileNotFoundError:
            raise KubeError("'%s' not found on PATH" % self.oc)
        except subprocess.TimeoutExpired:
            raise KubeError("oc %s timed out after %ss" % (" ".join(args[:3]), self.timeout))
        return res.returncode, res.stdout, res.stderr

    @staticmethod
    def _short(err: str) -> str:
        err = (err or "").strip().replace("\n", " ")
        return err[:400]

    def _raise(self, what: str, err: str) -> None:
        low = (err or "").lower()
        if "(conflict)" in low or "the object has been modified" in low:
            raise Conflict("%s: %s" % (what, self._short(err)))
        if "alreadyexists" in low or "already exists" in low:
            raise AlreadyExists("%s: %s" % (what, self._short(err)))
        if "(notfound)" in low or " not found" in low:
            raise NotFound("%s: %s" % (what, self._short(err)))
        raise KubeError("%s: %s" % (what, self._short(err)))

    @staticmethod
    def _ns_args(kind: str, namespace: Optional[str]) -> List[str]:
        if namespace and normalize_kind(kind) not in CLUSTER_SCOPED:
            return ["-n", namespace]
        return []

    def _dry(self) -> List[str]:
        return ["--dry-run=server"] if self.dry_run else []

    @staticmethod
    def _parse(out: str) -> Dict[str, Any]:
        out = (out or "").strip()
        if not out:
            return {}
        try:
            return json.loads(out)
        except ValueError:
            return {}

    @staticmethod
    def _describe(obj: Dict[str, Any]) -> str:
        md = obj.get("metadata") or {}
        return "%s %s%s" % (obj.get("kind", "object"), (md.get("namespace") + "/") if md.get("namespace") else "",
                            md.get("name", "?"))

    # -- reads ---------------------------------------------------------------------------------------------------
    def get(self, kind: str, name: str, namespace: Optional[str] = None) -> Optional[Dict[str, Any]]:
        rc, out, err = self._run(["get", kind, name, "-o", "json", "--ignore-not-found"]
                                 + self._ns_args(kind, namespace))
        if rc != 0:
            if "(notfound)" in err.lower() or "doesn't have a resource type" in err.lower():
                return None
            self._raise("get %s %s" % (kind, name), err)
        return self._parse(out) or None

    def list(self, kind: str, namespace: Optional[str] = None, all_namespaces: bool = False,
             selector: Optional[str] = None) -> List[Dict[str, Any]]:
        args = ["get", kind, "-o", "json"]
        if all_namespaces:
            args.append("-A")
        else:
            args += self._ns_args(kind, namespace)
        if selector:
            args += ["-l", selector]
        rc, out, err = self._run(args)
        if rc != 0:
            if "doesn't have a resource type" in err.lower():
                return []
            self._raise("list %s" % kind, err)
        return list(self._parse(out).get("items") or [])

    def can_i(self, verb: str, resource: str, namespace: Optional[str] = None, as_user: Optional[str] = None,
              as_groups: Optional[List[str]] = None, subresource: Optional[str] = None) -> bool:
        args = ["auth", "can-i", verb, resource]
        if namespace:
            args += ["-n", namespace]
        if as_user:
            args.append("--as=%s" % as_user)
        for g in as_groups or []:
            args.append("--as-group=%s" % g)
        if subresource:
            args.append("--subresource=%s" % subresource)
        rc, out, err = self._run(args)
        answer = (out or "").strip().splitlines()[-1:] or [""]
        if answer[0].strip().lower().startswith("yes"):
            return True
        if answer[0].strip().lower().startswith("no"):
            return False
        if rc != 0 and err:
            self._raise("auth can-i %s %s" % (verb, resource), err)
        return False

    def whoami(self) -> str:
        if self._whoami is None:
            rc, out, err = self._run(["whoami"])
            if rc != 0:
                self._raise("whoami", err)
            self._whoami = out.strip()
        return self._whoami

    # -- writes --------------------------------------------------------------------------------------------------
    def _write(self, verb: str, obj: Dict[str, Any], extra: Optional[List[str]] = None) -> Dict[str, Any]:
        rc, out, err = self._run([verb, "-f", "-", "-o", "json"] + (extra or []) + self._dry(), json.dumps(obj))
        if rc != 0:
            self._raise("%s %s" % (verb, self._describe(obj)), err)
        return self._parse(out) or copy.deepcopy(obj)

    def apply(self, obj: Dict[str, Any]) -> Dict[str, Any]:
        return self._write("apply", obj)

    def replace(self, obj: Dict[str, Any]) -> Dict[str, Any]:
        return self._write("replace", obj)

    def create(self, obj: Dict[str, Any]) -> Dict[str, Any]:
        return self._write("create", obj)

    def delete(self, kind: str, name: str, namespace: Optional[str] = None) -> bool:
        rc, out, err = self._run(["delete", kind, name, "--ignore-not-found", "--wait=false", "-o", "name"]
                                 + self._ns_args(kind, namespace) + self._dry())
        if rc != 0:
            # --ignore-not-found covers a missing object, not a resource type the server doesn't serve (e.g. no
            # ValidatingAdmissionPolicy API before OCP 4.17): nothing of that type can exist, so nothing to delete.
            if "doesn't have a resource type" in (err or "").lower():
                return False
            self._raise("delete %s %s" % (kind, name), err)
        return bool(out.strip())

    def patch(self, kind: str, name: str, patch: Any, namespace: Optional[str] = None,
              type: str = "merge") -> Dict[str, Any]:
        body = patch if isinstance(patch, str) else json.dumps(patch)
        rc, out, err = self._run(["patch", kind, name, "--type", type, "-p", body, "-o", "json"]
                                 + self._ns_args(kind, namespace) + self._dry())
        if rc != 0:
            self._raise("patch %s %s" % (kind, name), err)
        return self._parse(out)


# ---------------------------------------------------------------------------------------------------------------
# fake: in memory
# ---------------------------------------------------------------------------------------------------------------
class FakeKube(_KubeBase):
    """In-memory stand-in for Kube.

    FakeKube(objects=[...], whoami="kube:admin", cluster_admins={"kube:admin"}, dry_run=False)

      objects         manifests (kind/apiVersion/metadata); stored by (resource, namespace, name)
      calls           list of (method, resource, namespace, name) for every call
      cluster_admins  subjects (users, or groups via as_groups) for which can_i(...) is True;
                      can_i without as_user/as_groups is True (the caller is cluster-admin)
      can_i_hook      optional callable(verb, resource, namespace, as_user, as_groups, subresource) -> bool|None
                      (None falls through to the default rule)
      inject_conflicts  the next N replace() calls raise Conflict after bumping the stored resourceVersion,
                        as if another writer got there first
      fail            dict (method, resource) -> exception instance to raise, for failure tests
    namespace=None on list() means every namespace.
    """

    def __init__(self, objects: Optional[List[Dict[str, Any]]] = None, whoami: str = "kube:admin",
                 cluster_admins: Optional[set] = None, dry_run: bool = False):
        self.store = {}  # type: Dict[Tuple[str, str, str], Dict[str, Any]]
        self.calls = []  # type: List[Tuple[str, str, str, str]]
        self._rv = 0
        self._whoami = whoami
        self.cluster_admins = set(cluster_admins or set())
        self.can_i_hook = None  # type: Optional[Callable[..., Optional[bool]]]
        self.inject_conflicts = 0
        self.fail = {}  # type: Dict[Tuple[str, str], Exception]
        self.dry_run = dry_run
        for obj in objects or []:
            self._put(copy.deepcopy(obj))

    # -- helpers -------------------------------------------------------------------------------------------------
    def _key(self, kind: str, name: str, namespace: Optional[str]) -> Tuple[str, str, str]:
        res = normalize_kind(kind)
        ns = "" if res in CLUSTER_SCOPED else (namespace or "")
        return res, ns, name

    def _next_rv(self) -> str:
        self._rv += 1
        return str(self._rv)

    def _put(self, obj: Dict[str, Any]) -> Dict[str, Any]:
        md = obj.setdefault("metadata", {})
        md["resourceVersion"] = self._next_rv()
        md.setdefault("uid", "uid-%s" % self._rv)
        key = self._key(resource_of(obj), md.get("name", ""), md.get("namespace"))
        self.store[key] = obj
        return copy.deepcopy(obj)

    def _log(self, method: str, kind: str, namespace: Optional[str], name: str) -> None:
        self.calls.append((method, normalize_kind(kind), namespace or "", name or ""))
        exc = self.fail.get((method, normalize_kind(kind)))
        if exc is not None:
            raise exc

    def objects(self, kind: str, namespace: Optional[str] = None) -> List[Dict[str, Any]]:
        """Test helper: stored objects of one kind (no call logged)."""
        res = normalize_kind(kind)
        return [copy.deepcopy(o) for (r, ns, _), o in sorted(self.store.items())
                if r == res and (namespace is None or ns == namespace)]

    def writes(self) -> List[Tuple[str, str, str, str]]:
        return [c for c in self.calls if c[0] in ("apply", "replace", "create", "delete", "patch")]

    # -- reads ---------------------------------------------------------------------------------------------------
    def get(self, kind, name, namespace=None):
        self._log("get", kind, namespace, name)
        obj = self.store.get(self._key(kind, name, namespace))
        return copy.deepcopy(obj) if obj is not None else None

    def list(self, kind, namespace=None, all_namespaces=False, selector=None):
        self._log("list", kind, namespace, "")
        res = normalize_kind(kind)
        out = []
        for (r, ns, _), obj in sorted(self.store.items()):
            if r != res:
                continue
            if namespace and not all_namespaces and res not in CLUSTER_SCOPED and ns != namespace:
                continue
            if not _match_selector((obj.get("metadata") or {}).get("labels") or {}, selector):
                continue
            out.append(copy.deepcopy(obj))
        return out

    def can_i(self, verb, resource, namespace=None, as_user=None, as_groups=None, subresource=None):
        self._log("can_i", resource, namespace, as_user or "")
        if self.can_i_hook is not None:
            answer = self.can_i_hook(verb, resource, namespace, as_user, as_groups, subresource)
            if answer is not None:
                return bool(answer)
        if as_user is None and not as_groups:
            return True
        if as_user in self.cluster_admins:
            return True
        return any(g in self.cluster_admins for g in (as_groups or []))

    def whoami(self):
        self._log("whoami", "", None, "")
        return self._whoami

    # -- writes --------------------------------------------------------------------------------------------------
    def create(self, obj):
        obj = copy.deepcopy(obj)
        md = obj.get("metadata") or {}
        self._log("create", resource_of(obj), md.get("namespace"), md.get("name", ""))
        key = self._key(resource_of(obj), md.get("name", ""), md.get("namespace"))
        if key in self.store:
            raise AlreadyExists("%s %s already exists" % (key[0], key[2]))
        if self.dry_run:
            return obj
        return self._put(obj)

    def apply(self, obj):
        obj = copy.deepcopy(obj)
        md = obj.get("metadata") or {}
        self._log("apply", resource_of(obj), md.get("namespace"), md.get("name", ""))
        if self.dry_run:
            return obj
        return self._put(obj)

    def replace(self, obj):
        obj = copy.deepcopy(obj)
        md = obj.get("metadata") or {}
        self._log("replace", resource_of(obj), md.get("namespace"), md.get("name", ""))
        key = self._key(resource_of(obj), md.get("name", ""), md.get("namespace"))
        current = self.store.get(key)
        if current is None:
            raise NotFound("%s %s not found" % (key[0], key[2]))
        if self.inject_conflicts > 0:
            self.inject_conflicts -= 1
            current["metadata"]["resourceVersion"] = self._next_rv()
            raise Conflict("Operation cannot be fulfilled: the object has been modified")
        want = md.get("resourceVersion")
        if want and want != current["metadata"].get("resourceVersion"):
            raise Conflict("Operation cannot be fulfilled: the object has been modified")
        if self.dry_run:
            return obj
        return self._put(obj)

    def delete(self, kind, name, namespace=None):
        self._log("delete", kind, namespace, name)
        key = self._key(kind, name, namespace)
        if key not in self.store:
            return False
        if not self.dry_run:
            del self.store[key]
        return True

    def patch(self, kind, name, patch, namespace=None, type="merge"):
        self._log("patch", kind, namespace, name)
        key = self._key(kind, name, namespace)
        current = self.store.get(key)
        if current is None:
            raise NotFound("%s %s not found" % (key[0], name))
        if isinstance(patch, str):
            patch = json.loads(patch)
        if type == "json":
            new = json_patch(current, patch)
        elif type in ("merge", "strategic"):
            new = merge_patch(current, patch)
        else:
            raise KubeError("FakeKube: unknown patch type %r" % type)
        if self.dry_run:
            return new
        return self._put(new)
