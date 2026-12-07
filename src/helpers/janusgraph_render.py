#!/usr/bin/env python3
"""Render a JanusGraph template (Jinja2) to a file.

Usage:
    janusgraph_render.py --template PATH --out PATH [--values JSON_FILE]

Values: with --values, only that JSON object is used; without it, every environment
variable whose name starts with JANUSGRAPH_ or JG_. Undefined variables are an error
(StrictUndefined, exit 2 naming the variable). The output file is written mode 0600
(rendered files may hold passwords). Templates live in src/helpers/janusgraph_templates/
and may import each other (e.g. `{% import "_cql.j2" as c %}`).

Value names the templates consume (contract: .claude/plans/janusgraph-hcd-integration/
implementation-contract.md sections 2-4). Required unless a default is given.

  JANUSGRAPH_NAME                     instance name (labels, object names)
  JANUSGRAPH_NAMESPACE                JanusGraph namespace
  JANUSGRAPH_REPLICAS                 default 1; forced to 1 with lucene
  JANUSGRAPH_CPU_REQUEST              default 500m
  JANUSGRAPH_CPU_LIMIT                default 2
  JANUSGRAPH_MEMORY                   default 2Gi (request and limit)
  JANUSGRAPH_HEAP                     default 1g (-Xms = -Xmx)
  JANUSGRAPH_KEYSPACE_PREFIX          default JANUSGRAPH_NAME with - -> _
  JANUSGRAPH_GRAPHS                   default "graph" (comma list; sizes the driver session-leak threshold)
  JANUSGRAPH_CONSISTENCY              default LOCAL_QUORUM
  JANUSGRAPH_CQL_USER                 CQL role name
  JANUSGRAPH_CQL_ROUTE                default service (service|gateway)
  JANUSGRAPH_GREMLIN_USER             default admin
  JANUSGRAPH_INDEX_BACKEND            default none (none|lucene)
  JANUSGRAPH_INDEX_PVC_SIZE           default 5Gi (lucene)
  JANUSGRAPH_INDEX_STORAGE_CLASS      lucene only (required then)
  JANUSGRAPH_ROUTE_TIMEOUT            default 2m
  JANUSGRAPH_EVALUATION_TIMEOUT_MS    default 120000
  JANUSGRAPH_INIT_WAIT_MS             default 2000
  JANUSGRAPH_PROPS_EXTRA              default "" (raw k=v lines)
  JANUSGRAPH_VERSION                  default "" (label only)
  JG_IMAGE                            image reference (digest)
  JG_CQL_HOST                         service route: CQL host
  JG_CQL_PORT                         default 9042
  JG_LOCAL_DC                         driver local DC (dc1 on the gateway route)
  JG_NTS_DC                           real DC name for NetworkTopologyStrategy
  JG_RF                               replication factor
  JG_HCD_NS                           HCD namespace (network policy)
  JG_HCD_CLUSTER                      HCD cluster name (network policy pod selector)
  JG_CQL_PASSWORD                     CQL role password
  JG_GREMLIN_PASSWORD                 Gremlin Server default user password
  JG_HMAC_SECRET                      Gremlin Server HMAC secret
  JG_CONFIGMGMT_PROPERTIES            secret-config only: rendered configmgmt.properties
  JG_CREDENTIALS_PROPERTIES           secret-config only: rendered credentials.properties
  JG_SERVER_YAML                      secret-config only: rendered janusgraph-server.yaml
"""

import argparse
import json
import os
import sys
from pathlib import Path

import jinja2

TEMPLATE_ROOT = Path(__file__).resolve().parent / "janusgraph_templates"
PREFIXES = ("JANUSGRAPH_", "JG_")


def load_values(values_file: str | None) -> dict:
    if values_file:
        with open(values_file, encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            raise SystemExit("--values must hold a JSON object")
        return {k: ("" if v is None else str(v) if not isinstance(v, str) else v) for k, v in data.items()}
    return {k: v for k, v in os.environ.items() if k.startswith(PREFIXES)}


def render(template: str | Path, values: dict) -> str:
    template = Path(template).resolve()
    search = [str(template.parent), str(TEMPLATE_ROOT)]
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(search),
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
        trim_blocks=True,
        lstrip_blocks=True,
        autoescape=False,
    )
    return env.get_template(template.name).render(**values)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--template", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--values")
    a = ap.parse_args(argv)
    try:
        text = render(a.template, load_values(a.values))
    except jinja2.UndefinedError as e:
        print(f"janusgraph_render: undefined value in {a.template}: {e.message}", file=sys.stderr)
        return 2
    except jinja2.TemplateError as e:
        print(f"janusgraph_render: {a.template}: {e}", file=sys.stderr)
        return 2
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    old = os.umask(0o077)
    try:
        fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    finally:
        os.umask(old)
    os.chmod(out, 0o600)
    return 0


if __name__ == "__main__":
    sys.exit(main())
