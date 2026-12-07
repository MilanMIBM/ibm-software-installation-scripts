# JanusGraph on DataStax HCD

JanusGraph Server (Apache TinkerPop / Gremlin) on OpenShift. It stores its graphs in a DataStax HCD 2.0+ datacenter that comes from
one of these:
- watsonx.data (`4.5_provision_datastax_hcd.sh`);
- a Mission Control standalone project (`scripts/install_datastax_mc_standalone/`);
- any external HCD 2.0+ endpoint.

JanusGraph is community software (Apache 2.0). Neither IBM nor DataStax supports it.

**Status: phase 1.** Only the config generator exists. The install steps, utilities and the full chain come in phase 2. The
CP4D and Mission Control chain hooks come in phase 3.

## Config

```
scripts/install_janusgraph/0_initial_setup/0.0_generate_janusgraph_config.sh --from-cpd [--target-cluster NAME]
scripts/install_janusgraph/0_initial_setup/0.0_generate_janusgraph_config.sh --from-mc --project hcd [--target-cluster NAME]
scripts/install_janusgraph/0_initial_setup/0.0_generate_janusgraph_config.sh --empty --backend external
```

It writes `configs/[clusters/<name>/]janusgraph_config/janusgraph_vars.sh` (mode 0600). Scripts in this folder load it as `ENV_TARGET=janusgraph`.
In an interactive shell, run `source s_env.sh janusgraph`.

The main choices:

| Setting | Values | Default |
|---|---|---|
| `JANUSGRAPH_BACKEND` | `wxd`, `mc`, `external` | from the mode |
| `JANUSGRAPH_GRAPHS` | comma list; each graph is a keyspace | `graph` |
| `JANUSGRAPH_INDEX_BACKEND` | `none`, `lucene` (one replica, PVC) | `none` |
| `JANUSGRAPH_CQL_ROUTE` | `service` (in-cluster 9042), `gateway` (MC CQL gateway bundle) | `service` |
| `JANUSGRAPH_ENDPOINT_MODE` | `local`, `public`, `both` | `local` |

The design, decisions and live test results are kept outside the repo, in the local plan `.claude/plans/janusgraph-hcd-integration/`.
