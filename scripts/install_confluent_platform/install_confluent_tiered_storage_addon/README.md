# Confluent Tiered Storage add-on

Moves the closed log segments of the Kafka brokers to an S3 bucket, so topics keep long retention without large
broker disks. Default bucket: an OpenShift Data Foundation (NooBaa / Multicloud Object Gateway) ObjectBucketClaim in
the Kafka namespace, reached over the in-cluster `http://s3.openshift-storage.svc:80` endpoint (no truststore). Any
other S3-compatible bucket works with `--existing-bucket`. Both deploy modes (scripts / operator).

> NooBaa (MCG) is **not** on Confluent's list of certified object stores: it speaks the S3 API and works
> best-effort, but Confluent does not support that combination. Compacted topics are never tiered; JBOD is not
> supported with Tiered Storage.

Contract: `.claude/plans/confluent-addons-wave2/README.md` section 2.

## Scripts

| Script | What it does |
|---|---|
| `0_tier_prepare_template_config.sh` | writes the `confluent tiered storage` block into `confluent_vars.sh` (flags per var, `--existing-bucket`, `--pause`/`--resume`, `--rewrite`, `--dry-run`, `--target-cluster`) |
| `1.0_tier_preflight.sh` | read-only: settings, platform, CP >= 7.6, StorageClass + NooBaa Ready (obc) or bucket/keys (existing), metadata RF <= brokers |
| `1.1_tier_bucket.sh` | ObjectBucketClaim (obc) + saved bucket/endpoint/region; the derived credentials Secret (`s3-credentials.properties`) |
| `1.2_tier_enable.sh` | saves `CONFLUENT_TIER_ENABLED=true`, re-runs `../1.1_confluent_install.sh` (brokers roll) |
| `1.3_tier_status.sh` | effective `confluent.tier.*` broker config, `_confluent-tier-state`, OBC phase; `--verify` round-trips ~5 MB through the bucket |
| `1.4_tier_get_instance_details.sh` | marked section in `confluent_instance_details.sh` (no keys) |
| `full_installprocess-confluent_tiered_storage.sh` | preflight -> bucket -> enable -> status (warn) -> details |
| `utility_scripts_confluent_tiered_storage/x.0_tier_disable.sh` | `--pause` (default; old data stays readable) or `--remove` (typed REMOVE; tiered data becomes unreadable) `[--delete-bucket]` |
| `utility_scripts_confluent_tiered_storage/x.1_tier_topic.sh` | `--list`, `--enable T`, `--disable T [--hotset-ms N]` per topic |

`tier_scripts_lib.sh` holds the functions the scripts share (sourced, never run).

## Typical run

```
./0_tier_prepare_template_config.sh
./full_installprocess-confluent_tiered_storage.sh
./1.3_tier_status.sh --verify
```

`../full_installprocess-confluent_platform.sh` runs `1.1_tier_bucket.sh` before its install step and this folder's
full installer after the platform when the block is present (`CONFLUENT_TIER_CHAIN=true`; toggles
`DO_TIER_BUCKET_STEP`, `DO_TIER_ADDON`).

## Broker settings (both modes)

`confluent.tier.feature=true`, `confluent.tier.enable=<CONFLUENT_TIER_ENABLE_DEFAULT>` (default `false`: tiering is opt-in per topic with `x.1_tier_topic.sh --enable`; `true` tiers every new non-compacted topic including Confluent's internal metrics/telemetry topics, and live that upload burst OOM-killed the ODF NooBaa pv-pool backing-store pod (default limit 400Mi), after which NooBaa answered every write with 409 InvalidBucketState), `confluent.tier.backend=S3`,
bucket/region/prefix, `aws.endpoint.override` + `ipv6.enabled=false` (with an endpoint), `force.path.style.access`,
`sse.algorithm`, `cred.file.path=/mnt/secrets/<secret>/s3-credentials.properties`, `local.hotset.ms`,
`metadata.replication.factor` (default min(3, brokers)).

- operator mode: Kafka `configOverrides.server`, `mountedSecrets: [{secretRef: <secret>}]`, pod annotation
  `confluent.ibm-scripts/tier-creds-checksum` (new credentials roll the brokers).
- scripts mode: `KAFKA_CONFLUENT_TIER_*` env lines, the Secret mounted at `/mnt/secrets/<secret>`, the same
  annotation on the broker StatefulSet.

The S3 keys never reach argv, the terminal or a file that stays on disk; the rendered manifests only reference the
Secret.
