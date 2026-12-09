# JanusGraph on DataStax HCD

JanusGraph Server (Apache TinkerPop / Gremlin) on OpenShift. It stores its graphs in a DataStax HCD 2.0+ datacenter that comes from
one of these:
- watsonx.data (`4.5_provision_datastax_hcd.sh`);
- a Mission Control standalone project (`scripts/install_datastax_mc_standalone/`);
- any external HCD 2.0+ endpoint.

JanusGraph is community software (Apache 2.0). Neither IBM nor DataStax supports it.

**Status: phase 2 (install steps).** The config generator, the install steps and the full chain exist. The `x_` utilities, the
CP4D and Mission Control chain hooks and the mirroring hook come in later commits.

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

## Install

```
scripts/install_janusgraph/0_x_full_quick_install_script/full_janusgraph_installprocess.sh [--backend wxd|mc|external] [--dry-run] [--from STEP] [--skip STEP] [--list-steps]
```

| Step | Script | Does |
|---|---|---|
| resolve | `1_prepare_backend/1.0_resolve_hcd_backend.sh` | Finds the HCD datacenter, checks HCD 2.0+ and JanusGraph 1.2+, prints the plan. Exit 3 (and a short "what next") when no datacenter exists |
| role | `1.1_prepare_hcd_role.sh` | CQL role with `CREATE` on all keyspaces; password in Secret `<name>-cql`. `--rotate`, `--remove` |
| verify-cql | `1.2_verify_cql_connectivity.sh` | Login and probe keyspace with the replication JanusGraph will use; gateway route: builds Secret `<name>-scb` |
| namespace | `2_deploy_janusgraph/2.0_prepare_namespace.sh` | Namespace, Secret `<name>-gremlin`, CQL allow-rule only where a NetworkPolicy blocks 9042 |
| render | `2.1_render_manifests.sh` | Config and manifests into `configs/.../janusgraph_config/rendered/<name>/` (0600) |
| deploy | `2.2_deploy_janusgraph.sh` | Server-side dry run, apply, wait with progress; restarts on a config change and closes stale instances |
| expose | `2.3_expose_gremlin.sh` | Route per `JANUSGRAPH_ENDPOINT_MODE` (`local` = none) |
| details | `2.4_get_instance_details.sh` | Instance details file and a connection example |
| init-graphs | `3_post_install/3.0_init_graphs.sh` | Graph template and each graph in `JANUSGRAPH_GRAPHS` (one request per graph) |
| smoke | `3.1_smoke_test.sh` | Read query on every graph through the pod and the Service |
| (on demand) | `3.2_toggle_external_access.sh` | Not in the chain. Each run flips the password-protected Route on or off (`--on`, `--off`, `--status`); refuses to keep it if the server answers without credentials; refreshes the details file. Does not edit `JANUSGRAPH_ENDPOINT_MODE`, so 2.3 re-applies that setting |

Every step takes `-h`, `--dry-run` and `--backend`, and is safe to re-run. Toggles for the chain: `DO_RESOLVE DO_ROLE DO_VERIFY_CQL
DO_NAMESPACE DO_RENDER DO_DEPLOY DO_EXPOSE DO_DETAILS DO_INIT_GRAPHS DO_SMOKE` (all `true`). Clients use the per-graph traversal
source `<graph>_traversal` (there is no `g`).

The design, decisions and live test results are kept outside the repo, in the local plan `.claude/plans/janusgraph-hcd-integration/`.
