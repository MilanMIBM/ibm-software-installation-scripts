# Confluent Private Cloud (CPC) promotion

Turns the Confluent Platform installed by the scripts one directory up into
**Confluent Private Cloud** - and back again - in **both** deploy modes
(`CONFLUENT_DEPLOY_MODE=scripts`: raw StatefulSet `broker`; `operator`: CFK 3.4 CRs).

CPC is not a different product install: it is the same `confluentinc/cp-server`
images running with a **CPC-entitled license**, plus a few features that only
that license unlocks. The only extra image is the gateway
(`confluentinc/cpc-gateway`).

## What CPC adds

| Feature | Modes | What changes on the cluster |
| --- | --- | --- |
| **CPC license** | both | The brokers get `CONFLUENT_CPC_LICENSE_KEY` instead of `CONFLUENT_LICENSE_KEY` (scripts: env `KAFKA_CONFLUENT_LICENSE`; operator: secret `confluent-license`). The license is enforced at startup, so a change **rolls every broker**. |
| **Intelligent Replication (IR)** | both, CP 8.1+ | `confluent.intelligent.replication.enable=true` + 3 tuning properties (scripts: `KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_*` env; operator: Kafka `configOverrides.server`). Needs `metadata.version >= 4_1_IV1`. Broker roll. |
| **Multi-Tenancy (MT)** | **operator only**, CP 8.4 + CFK 3.4 | Kafka `spec.multiTenant.enabled`, RBAC on KRaft. Tenants are `LogicalKafkaCluster` CRs. Needs SASL_SSL internal + external listeners, MDS/RBAC, >= 3 brokers. Scripts mode refuses it with `[BLOCKED]` (no documented raw-broker config). |
| **Private Cloud Gateway** | both, CP 8.4 (CFK 3.4 in operator mode) | A Kafka-protocol proxy (bootstrap port + one port per broker). Scripts: ConfigMap + Deployment + Service; operator: `Gateway` CR. No OpenShift route (not HTTP): `internal`, `loadbalancer` or `nodeport`. Without a CPC key: trial mode, at most 4 routes. |

Out of scope (v1): client-side field level encryption in Schema Registry
(`confluent.license.addon.csfle`).

## Quick start

```bash
cd scripts/install_confluent_platform/promote_instance_to_confluent_private_cloud

./0_cpc_prepare_template_config.sh --license-key "$CPC_KEY" --gateway   # CPC block into confluent_vars.sh
./1.0_cpc_preflight.sh                                                   # read-only checks
./1.1_cpc_promote.sh                                                     # license + IR (+ MT) -> broker roll, gateway, tenants
./1.2_cpc_status.sh                                                      # what is active
./1.3_cpc_get_instance_details.sh                                        # CPC section in confluent_instance_details.sh
```

Steps `1.0` to `1.3` in one go: `./full_installprocess-confluent_private_cloud.sh`.
Step `0` can be replaced by the `confluent_platform_vars_generation.py` notebook
("Install as **Confluent Private Cloud**").

## Standalone vs chained

- **Standalone**: run `full_installprocess-confluent_private_cloud.sh` (or the
  numbered steps) on a platform that is already installed. The promote re-runs
  `../1.1_confluent_install.sh` so the brokers pick up the CPC settings, unless the
  platform already carries them.
- **Chained**: `../full_installprocess-confluent_platform.sh` runs this chain as
  step `private-cloud` (after `instance-details`) when the CPC block is present in
  `confluent_vars.sh` and `CONFLUENT_CPC_CHAIN=true`. It passes
  `--from-platform-chain`: the platform 1.1 has just rendered the CPC settings, so
  the promote does not run it again. A deactivated CPC
  (`CONFLUENT_PRIVATE_CLOUD_ENABLED=false`) is left deactivated by the chain.

## Scripts

| Script | Purpose |
| --- | --- |
| `0_cpc_prepare_template_config.sh` | Writes the CPC block into `configs/confluent_platform_config/confluent_vars.sh` once (edits survive). Flags change single values in place; `--rewrite` resets the block (keeps a saved license key). `--license-key` (never echoed), `--no-ir`/`--ir`, `--ir-threads`, `--ir-threads-per-broker`, `--ir-buffer-bytes`, `--multi-tenancy`, `--tenants`, `--gateway`, `--gateway-expose`, `--gateway-replicas`, `--gateway-image`, `--no-chain`, `--rewrite`, `--dry-run`, `--target-cluster`. Pure file rewrite, keeps the file's mode. |
| `1.0_cpc_preflight.sh` | Read-only: settings (`cpc_check_config`), platform present, CP >= 8.1 (8.4 for MT/gateway), CFK >= 3.4 (operator, MT/gateway), CPC key set, `metadata.version >= 4_1_IV1`, gateway notes. Exit 0 / 1 error / 2 blocked. |
| `1.1_cpc_promote.sh` | Saves `CONFLUENT_PRIVATE_CLOUD_ENABLED=true`, re-runs `../1.1_confluent_install.sh` (broker roll), deploys the gateway, creates the seed tenants. `--dry-run`, `--yes`, `--skip-platform`, `--from-platform-chain`. |
| `1.2_cpc_status.sh` | License kind (never the value), IR from the effective broker config (`kafka-configs --describe --all`) + broker log lines, MT spec/status + tenants, gateway replicas + `/livez`. Exit 1 when a requested feature is not active. `--log-lines N`. |
| `1.3_cpc_get_instance_details.sh` | Replaces a marked CPC section in `confluent_instance_details.sh`: features, gateway bootstrap (in-cluster / external), tenant endpoints. No secrets. Run after the platform's 1.3 (it rewrites the file). |
| `full_installprocess-confluent_private_cloud.sh` | preflight -> promote -> status (warn only) -> instance-details. Toggles `DO_CPC_PREFLIGHT`, `DO_CPC_PROMOTE`, `DO_CPC_STATUS`, `DO_CPC_INSTANCE_DETAILS`; `--from`, `--skip`, `--only`, `--list-steps`, `--from-platform-chain`. |
| `utility_scripts_confluent_private_cloud/x.0_cpc_deactivate.sh` | Back to Confluent Platform: tenants (stop, or `--decommission-tenants` with a typed `DECOMMISSION`), gateway removed (`--keep-gateway`), `CONFLUENT_PRIVATE_CLOUD_ENABLED=false` saved, platform 1.1 re-run (license back to `CONFLUENT_LICENSE_KEY`, IR off, MT off). `--dry-run`, `--yes`, `--force`, `--skip-platform`. |
| `utility_scripts_confluent_private_cloud/x.1_cpc_gateway.sh` | `--apply` / `--delete` / `--status` the gateway; `--dry-run`, `--yes`. |
| `utility_scripts_confluent_private_cloud/x.2_cpc_tenant.sh` | `--list`, `--create NAME`, `--resize NAME`, `--delete NAME` (typed name; `--yes --force` skips it) with `--ingress`, `--egress`, `--max-partitions`, `--admin`. Operator + MT only (scripts mode: `[BLOCKED]`, exit 2). |
| `utility_scripts_confluent_private_cloud/x.3_cpc_toggle_feature.sh` | `--ir on|off`, `--multi-tenancy on|off`, `--gateway on|off`: save + apply only what is needed (one platform re-run for IR/MT, gateway apply/delete). |
| `cpc_scripts_lib.sh` | Sourced by the scripts above: vars file, platform re-run, gateway and tenant functions. |

Shared helpers live in `src/helpers/confluent_cpc_helpers.sh` (switches, license
choice, IR env/overrides, `metadata.version`, config check) and
`src/helpers/confluent_cpc.py` (gateway + tenant rendering, config rules).

## Mode matrix

| | scripts mode | operator mode |
| --- | --- | --- |
| Broker workload | StatefulSet `broker` (pods `broker-N`, node id = ordinal + 1) | Kafka CR `kafka` (pods `kafka-N`), KRaftController `kraftcontroller` |
| Apply platform changes | `../1.1_confluent_install.sh` (no `--dry-run`), then `oc rollout status statefulset/broker` | same script, dispatches to `operator/1.1` (supports `--dry-run`, waits for the CFK roll) |
| License | env `KAFKA_CONFLUENT_LICENSE` | secret `confluent-license` + checksum annotation (rolls) |
| IR | `KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_*` env | `configOverrides.server` |
| Multi-Tenancy | `[BLOCKED]` | `spec.multiTenant`, `LogicalKafkaCluster` tenants |
| Gateway | ConfigMap + Deployment + Service, `rollout status` | `Gateway` CR, waits for `status.phase` RUNNING |
| Gateway license | secret `confluent-gateway-licenses` key `licenses.txt` -> env `GATEWAY_LICENSES` | same |

## Deactivate

```bash
./utility_scripts_confluent_private_cloud/x.0_cpc_deactivate.sh --dry-run    # the plan
./utility_scripts_confluent_private_cloud/x.0_cpc_deactivate.sh              # gateway off, ENABLED=false, broker roll
```

Tenants block it: CFK refuses to disable Multi-Tenancy while any
`LogicalKafkaCluster` references the Kafka cluster. Delete them with
`x.2_cpc_tenant.sh --delete NAME`, or pass `--decommission-tenants` -
**irreversible**: their topics and ACLs are gone. Existing topics are never migrated
into or out of tenants.

Set `CONFLUENT_LICENSE_KEY` before deactivating: with it empty the brokers fall
back to the license stored in the cluster, or the 30-day trial.

## Limits

- Multi-Tenancy: operator mode only; >= 3 brokers, SASL_SSL internal + external
  listeners, MDS/RBAC. External tenant routing over OpenShift routes is ambiguous -
  use `loadBalancer` or `staticForHostBasedRouting`. At most 3 tenants without a
  CPC license.
- The gateway does not proxy CP-specific APIs (for example `CREATE_CLUSTER_LINKS`).
- Intelligent Replication: cluster-wide; observers ignore it; switching it off
  needs a roll and falls back to pull replication.
- Every license or IR/MT change restarts every broker, one at a time.
- No script here has been run against a live cluster yet.
