#!/usr/bin/env python3
"""Fake `oc`, `htpasswd` and `tla.py` for tests/test_tla_hooks.py (owner HOOKS).

One file, three tools: the name it is called by picks the tool (symlink it as `oc` and `htpasswd`; run it as
`python3 -I hooks_fake_tools.py guard ...` through TLA_PY for the engine).

oc       state in the JSON file $FAKE_OC_STATE, every call appended to $FAKE_OC_LOG (args joined by spaces):
           {"namespaces": [...], "secrets": {"<ns>/<name>": "<htpasswd text>"}, "users": {"u": ["idp:u", ...]},
            "identities": ["idp:u"], "groups": {"g": ["u"]}, "oauth": {...}}
         Only what the hook scripts call is understood: a ClusterRole reads as one with no rules, a list
         (`get <kinds> -o json` without a name) as empty, any other `get` is NotFound, anything else succeeds.
htpasswd `htpasswd -nbB -C <cost> <user> <password>` prints a fake bcrypt line.
tla.py   `guard --kind K --names a,b [--json]` answers from $FAKE_TLA_STATES ({"user": {name: state}, "group": {...}},
         default none); every call is appended to $FAKE_TLA_LOG as a JSON list; `set` exits $FAKE_TLA_SET_RC (0).
"""
import base64
import json
import os
import sys


def _load(path, default):
    if path and os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return default


def _log(env_key, line):
    path = os.environ.get(env_key)
    if path:
        with open(path, "a") as f:
            f.write(line + "\n")


def _opt(args, name):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def fake_tla(args):
    _log("FAKE_TLA_LOG", json.dumps(args))
    verb = args[0] if args else ""
    if verb == "guard":
        states = _load(os.environ.get("FAKE_TLA_STATES"), {})
        kind = _opt(args, "--kind") or "user"
        names = [n for v in [a for i, a in enumerate(args) if i and args[i - 1] == "--names"] for n in v.split(",") if n]
        out = {n: (states.get(kind) or {}).get(n, "none") for n in names}
        if "--json" in args:
            print(json.dumps(out, sort_keys=True))
        else:
            for n in names:
                print("%s %s" % (n, out[n]))
        return 0
    if verb == "set":
        print("[INFO] %s %s: tracked" % (args[1], args[2]), file=sys.stderr)
        return int(os.environ.get("FAKE_TLA_SET_RC", "0"))
    return 0


def fake_htpasswd(args):
    user, pw = args[-2], args[-1]
    print("%s:$2y$10$fake%s" % (user, pw))
    return 0


def fake_oc(args):
    path = os.environ["FAKE_OC_STATE"]
    st = _load(path, {})
    _log("FAKE_OC_LOG", " ".join(args))
    for k, v in (("namespaces", []), ("secrets", {}), ("users", {}), ("identities", []), ("groups", {})):
        st.setdefault(k, v)
    ns = _opt(args, "-n") or ""
    jp = _opt(args, "-o") or ""
    verb = args[0] if args else ""

    def save():
        with open(path, "w") as f:
            json.dump(st, f, indent=1, sort_keys=True)

    def notfound():
        sys.stderr.write("Error from server (NotFound): not found\n")
        return 1

    if verb == "whoami":
        print({"--show-server": "https://api.fake:6443", "--show-console": "https://console.fake"}.get(
            args[1] if len(args) > 1 else "", "kube:admin"))
        return 0
    if verb == "auth":
        print("yes")
        return 0
    if verb == "get":
        kind, name = args[1], (args[2] if len(args) > 2 and not args[2].startswith("-") else None)
        if kind == "namespace":
            return 0 if name in st["namespaces"] else notfound()
        if kind == "oauth":
            print(json.dumps(st.get("oauth") or {"metadata": {"name": "cluster"}, "spec": {}}))
            return 0
        if kind == "infrastructure":
            return 0
        if kind == "co":
            print("False")
            return 0
        if kind == "secret":
            key = "%s/%s" % (ns, name)
            if key not in st["secrets"]:
                return notfound()
            if "htpasswd" in jp:
                print(base64.b64encode(st["secrets"][key].encode()).decode(), end="")
            elif ".type" in jp:
                print("Opaque", end="")
            return 0
        if kind == "user":
            if name not in st["users"]:
                return notfound()
            if "identities" in jp:
                print(" ".join(st["users"][name]), end="")
            return 0
        if kind == "identity":
            if name not in st["identities"]:
                return notfound()
            if "user.name" in jp:
                print(name.split(":", 1)[1], end="")
            return 0
        if kind in ("group", "groups"):
            if name not in st["groups"]:
                return notfound()
            if jp == "json":
                print(json.dumps({"metadata": {"name": name}, "users": st["groups"][name]}))
            return 0
        if kind == "cronjob":
            if name in st.get("cronjobs", []):
                print("cronjob.batch/%s" % name)
                return 0
            return 0 if "--ignore-not-found" in args else notfound()
        if kind == "clusterrole" and jp == "json":
            print(json.dumps({"metadata": {"name": name}, "rules": []}))
            return 0
        if name is None and jp == "json":
            print(json.dumps({"items": []}))
            return 0
        return notfound()
    if verb == "create" and args[1:3] == ["secret", "generic"]:
        src = _opt(args, "--from-file").split("=", 1)[1]
        with open(src) as f:
            data = f.read()
        print(json.dumps({"kind": "Secret", "metadata": {"name": args[3], "namespace": ns},
                          "data": {"htpasswd": base64.b64encode(data.encode()).decode()}}))
        return 0
    if verb == "apply":
        text = sys.stdin.read()
        try:
            obj = json.loads(text)
        except ValueError:
            return 0
        if obj.get("kind") == "Secret" and not any(a.startswith("--dry-run") for a in args):
            md = obj["metadata"]
            st["secrets"]["%s/%s" % (md["namespace"], md["name"])] = base64.b64decode(obj["data"]["htpasswd"]).decode()
            save()
        return 0
    if verb == "delete":
        kind, name = args[1], args[2]
        if kind == "identity" and name in st["identities"]:
            st["identities"].remove(name)
        elif kind == "user":
            st["users"].pop(name, None)
        save()
        return 0
    if verb == "adm" and args[1:3] == ["groups", "new"]:
        st["groups"].setdefault(args[3], [])
        save()
        return 0
    if verb == "adm" and args[1:3] == ["groups", "add-users"]:
        g = st["groups"].setdefault(args[3], [])
        g.extend(u for u in args[4:] if u not in g)
        save()
        return 0
    return 0


def main():
    me = os.path.basename(sys.argv[0])
    args = sys.argv[1:]
    if me == "oc":
        return fake_oc(args)
    if me == "htpasswd":
        return fake_htpasswd(args)
    return fake_tla(args)


if __name__ == "__main__":
    sys.exit(main())
