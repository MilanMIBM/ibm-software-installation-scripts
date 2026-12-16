# Confluent Gateway on plain Confluent Platform (add-on)

The Confluent Gateway (`confluentinc/confluent-gateway`) is a Kafka-protocol proxy in front of the brokers.
This folder deploys it on an installed Confluent Platform, in both deploy modes:

- scripts mode: ConfigMap (`gateway.yaml`) + Deployment + Service
- operator mode: a CFK `Gateway` CR (CFK 3.4+)

It is the same Gateway build as the Confluent Private Cloud gateway
(`promote_instance_to_confluent_private_cloud/`, `cpc-gateway`), with a different image and license. Both can run
side by side under different names (defaults: `cp-gateway` here, `confluent-gateway` for CPC). Rendering is
`src/helpers/confluent_cpc.py render-gateway --flavor cp`; the shell side is `src/helpers/confluent_gateway_helpers.sh`
(`gw_* cp`). Contract: `.claude/plans/confluent-addons-wave2/README.md` section 3.

| Script | What it does |
|---|---|
| `0_gateway_prepare_template_config.sh` | writes the `CONFLUENT_GATEWAY_*` block into `confluent_vars.sh` (once; flags change single values, `--rewrite` resets); the license key via `--license-key-file PATH` / `--license-key-stdin` or by editing the file, never on argv |
| `1.0_gateway_preflight.sh` | read-only: settings, platform present, CP >= 8.4, CFK >= 3.4 (operator mode), license, name clash |
| `1.1_gateway_apply.sh` | license secret, render, `oc apply`, wait; saves `CONFLUENT_GATEWAY_ENABLED=true` (`--dry-run --yes --trial`) |
| `1.2_gateway_status.sh` | replicas, Gateway CR phase, `/livez`, trial/licensed from the log, bootstrap |
| `1.3_gateway_get_instance_details.sh` | gateway section in `confluent_instance_details.sh` (no secrets) |
| `full_installprocess-confluent_gateway.sh` | 1.0 -> 1.1 -> 1.2 (warn) -> 1.3; `DO_GATEWAY_*`, `--from-platform-chain`, `--trial` |
| `utility_scripts_confluent_gateway/x.0_gateway_remove.sh` | removes the gateway + license secret, saves `CONFLUENT_GATEWAY_ENABLED=false` (`--dry-run --yes`) |

License: `CONFLUENT_GATEWAY_LICENSE_KEY` (a CP Enterprise key including the Gateway add-on), else
`CONFLUENT_LICENSE_KEY`; neither = trial mode (at most 4 routes; the scripts deploy one route). The key goes into
the secret `CONFLUENT_GATEWAY_LICENSE_SECRET` (key `licenses.txt`) through a 0600 temp file, never argv.

Clients bootstrap at `<CONFLUENT_GATEWAY_NAME>.<namespace>.svc.cluster.local:<CONFLUENT_GATEWAY_PORT>`; broker
ids answer on the next ports (port-based broker identification). The platform uninstall scripts remove the gateway
with the platform. Air-gap mirroring: component `confluent-gateway` (opt-in) in
`scripts/private_registry_mirroring/*/installs/confluent.sh`.
