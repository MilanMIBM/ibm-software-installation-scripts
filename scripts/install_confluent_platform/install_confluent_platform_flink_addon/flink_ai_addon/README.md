# Flink AI add-on (Confluent Manager for Apache Flink 2.5+)

Adds two Flink SQL AI capabilities to an installed Flink add-on (`../`), in both deploy modes:

1. **Time-series AI functions** `AI_FORECAST` and `AI_DETECT_ANOMALIES`: one `cp-flink-models` model server
   (TTM, FlowState or PatchTST-FM) per model in the Flink namespace, the UDF jar
   `io.confluent.flink:cp-flink-ai-detect-anomalies` uploaded as a CMF artifact, the functions registered with
   `CREATE FUNCTION ... USING JAR 'cmf://<env>/<artifact>'`, and the model server URLs set as the environment's
   statement defaults (`ai.models.<model>.endpoint`).
2. **LLM inference** `CREATE MODEL ... WITH ('provider'='openai', ...)` / `ML_PREDICT` against any
   OpenAI-compatible endpoint listed in `cmf.sql.models.allowedEndpoints`.

Both need CMF 2.5 with the environment catalog, artifact storage on S3 (default: an ODF NooBaa
`ObjectBucketClaim` in the Flink namespace) and compile workers, and a **Flink 2.3** compute pool
(`../utility_scripts_confluent_flink/x.5_flink_compute_pool.sh`). Contract:
`.claude/plans/confluent-addons-wave2/README.md` section 5.

## Quick start

```
./0_flink_ai_prepare_template_config.sh --models ttm
./full_installprocess-confluent_flink_ai.sh --test
```

Once the block is in `confluent_vars.sh`, `../full_installprocess-confluent_flink.sh` runs this chain as its last
step `ai` (`FLINK_AI_CHAIN=true`, toggle `DO_FLINK_AI`).

## Scripts

| Script | Purpose |
| --- | --- |
| `0_flink_ai_prepare_template_config.sh` | Writes the Flink AI block (marker `# >>> confluent flink ai (added by flink_ai_addon) >>>`) once; flags change single values (`--models`, `--compute-pool`, `--existing-bucket --bucket --endpoint --access-key --secret-key`, `--llm --llm-endpoint --llm-model --llm-api-key --llm-allowed-endpoints --llm-model-name`, `--no-chain`, `--rewrite`, `--dry-run`, `--target-cluster`). Keys are never echoed. |
| `1.0_flink_ai_preflight.sh` | Read-only: settings, CMF present and >= 2.5, cp-fko >= 1.16.1-cp1 (or Helm chart >= 1.161), AVX2 node labels, ODF StorageClass + NooBaa Ready, LLM endpoints, local `confluent` CLI. Exit 0/1/2. |
| `1.1_flink_ai_enable.sh` | Bucket -> `FLINK_AI_ENABLED=true` + `../1.1_flink_install.sh` re-run (CMF values, statement defaults) -> model servers -> AI pool (x.5) -> artifact -> functions -> LLM seed model -> `--test`. `--yes --dry-run --skip-models --skip-functions --test --from-flink-chain`. |
| `1.2_flink_ai_status.sh` | CMF values, model servers ready, pool phase, artifact, functions, statement defaults, LLM seed model. Exit 1 when something requested is missing. |
| `1.3_flink_ai_get_instance_details.sh` | Marked section in `confluent_flink_instance_details.sh` (`*_DEPLOYED` names, no keys). |
| `full_installprocess-confluent_flink_ai.sh` | preflight -> enable -> status (warn) -> details. `DO_FLINK_AI_PREFLIGHT/ENABLE/STATUS/INSTANCE_DETAILS`, `--from-flink-chain`, `--test`, `--list-steps`. |
| `utility_scripts_confluent_flink_ai/x.0_flink_ai_disable.sh` | Drops functions + models, deletes the artifact, the AI pool (`--keep-pool`), model servers/PVCs/NetworkPolicy, saves `FLINK_AI_ENABLED=false` and re-runs `../1.1_flink_install.sh`; `--delete-bucket` removes the claim. `--yes --dry-run`. |
| `utility_scripts_confluent_flink_ai/x.1_flink_ai_llm_model.sh` | `--create NAME --endpoint URL --model ID [--api-key-file F \| --api-key-env VAR] [--system-prompt S]`, `--delete NAME`, `--list`, `--test NAME [--prompt T]`. Adds the endpoint's base URL to the allow list when needed (CMF restart). |
| `flink_ai_scripts_lib.sh` | Sourced by the scripts above (statements, artifact, model servers, bucket). |

Helpers: `src/helpers/confluent_flink_ai.py` (rules, CMF values, model server manifests, statement defaults, SQL)
and `src/helpers/confluent_flink_ai_helpers.sh` (`flink_ai_configured`, `flink_ai_enabled`, ...).

## How the pieces fit

- **CMF values** (`flink_vars/rendered/cmf-ai-values.yaml`, `-f` on the CMF `helm upgrade` only while
  `FLINK_AI_ENABLED=true`): `cmf.sql.environmentCatalog.enabled`, `cmf.artifacts` (`basePath s3a://<bucket>/cmf`,
  `fs.s3a.*` with `${AWS_ACCESS_KEY_ID}` placeholders), `extraEnv` + `cmf.statementService.workers.extraEnv`
  (secretKeyRefs to the bucket Secret), `workers.count`, and `cmf.sql.models.allowedEndpoints` with LLM on.
  No key value is ever in the file.
- **Statement defaults**: `confluent flink environment update --statement-defaults` (CMF resource mode `cli`) or
  `FlinkEnvironment.spec.statementDefaults` (mode `cfk`). Disabling the add-on drops them again.
- **Model servers** `flink-ai-model-<model>` (port 8080, readiness `/readyz`, cache PVC at
  `/home/appuser/.cache/huggingface`, `BENTOML_HOME=/tmp/bentoml`, no `runAsUser`), NetworkPolicy
  `flink-ai-model-servers` (only pods of the Flink namespace). First start downloads the model from Hugging Face
  (air gap: mount the model files at `/mnt/models`, not automated yet).
- **Statements** run in catalog `_env_<FLINK_ENVIRONMENT>`, database `default`, on `FLINK_AI_COMPUTE_POOL`; their
  names start with `flink-ai-`.

## Example queries

```sql
SELECT id, v, AI_FORECAST(v, ts, JSON_OBJECT('model' VALUE 'ttm'))
  OVER (ORDER BY ts RANGE BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS f FROM readings;
SELECT * FROM ML_PREDICT(TABLE prompts, MODEL llm, DESCRIPTOR(prompt));
```

## Known limits / unverified

- The CMF statement-results REST path used to print rows (`--test`, `x.1 --test/--list`) is unverified.
- Model servers under OpenShift's random UID (writable HF cache / BentoML home) are unverified live.
- CFK pushing a removed `statementDefaults` (disable, `cfk` mode) back to CMF is unverified.
- NooBaa is not on Confluent's certified object-store list; it works best effort.
