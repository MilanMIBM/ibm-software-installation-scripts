# ibm-software-installation-scripts

Scripts and config generators for installing **IBM Software Hub / Cloud Pak for Data (and various components)** into a Redhat OpenShift cluster, plus scripts for **Confluent Platform** (with an optional Flink add-on), **IBM Concert** (Concert, Data Apps, Workflows - see [IBM Concert](#ibm-concert)) and a standalone **DataStax Mission Control** (see [DataStax Mission Control](#datastax-mission-control-standalone)).

The Cloud Pak for Data workflow has two stages:

1. **Generating a config** - running marimo notebooks to fill in cluster URL, credentials, entitlement key, storage classes and the components you want. Thereby creating configs used in the installation `cpd_vars.sh` and `install-options.yml` into the subfolder `./configs/cp4d_config/`.
2. **Running the install** - either the full chained script, or the numbered step scripts one at a time. Every script sources the variables from the configs in `./configs/` automatically.

---

## Repository overview

| Path                                      | What's in it                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |
| ----------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `*_vars_generation*.py`                   | Marimo notebooks - the config generators. Branches may include unique streamlined variants with presets for specific installation options.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `configs/`                                | Your generated configs live here (gitignored), one subfolder per product (`cp4d_config/`, `confluent_platform_config/`, …). Every `.sh` directly inside a subfolder is sourced by the install scripts. `openshift_config/` holds the credential files written by the user/service ID utilities, `kubecost_config/<namespace>/` the Kubecost instance details, product keys, pricing files, Postgres settings and features config, plus `kubecost_vars.sh` and the image mirror records. With [multi-cluster management](#managing-several-clusters) on, each cluster has the same subfolders under `configs/clusters/<name>/`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| `docs/`                                   | Optional setup guidance and integration notes                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `scripts/install_cloud_pak_for_data/`     | The numbered install steps (0 → 5), service instance provisioning (`4.5_service_instance_setups/`), the live CR state dashboard under `check_cr_status/`, plus cleanup/debug scripts under `x_clean_or_debug_cp4d/`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `scripts/install_confluent_platform/`     | Confluent Platform install steps, utility scripts, and the Flink add-on (`install_confluent_platform_flink_addon/`, has its own README)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `scripts/install_ibm_concert/`            | IBM Concert install steps (0 → 4) around IBM's own installer, data store provisioning, optional Concert Optimize / Turbonomic (5), plus cleanup/debug scripts under `x_clean_or_debug_concert/`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `scripts/install_datastax_mc_standalone/` | DataStax Mission Control on OpenShift with Helm, independent of CP4D: config generator (0), cluster prep (1), install (2), internode NetworkPolicy (3), uninstall under `x_clean_or_debug_datastax_mc/`. DataStax's OpenShift Helm values templates are in `src/helpers/datastax_mc_helm_values_templates/`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `scripts/install_runner/`                 | Watches and controls installs that run in the cluster (`INSTALL_RUN_MODE=cluster`): `x_watch_install.sh` taps into a run, `x_install_runner.sh` does status, stop, resume, collect and teardown. The image, manifests and per-install modules are in `src/install_runner/`.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `scripts/private_registry_mirroring/`     | Mirrors the images, operator catalogs, charts and files of the installs above into a private registry (cloud, or local/air-gapped), and points the cluster and the installs at it: config generator and registry tools (0), mapping (1), mirroring and the stop-over bundle (2), cluster configuration (3), plus cleanup/listing under `x_clean_or_debug_registry/`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                  |
| `registry_mirror_workspace/`              | The mirroring track's inventory, tools, local registry and default stop-over bundle (gitignored)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `concert_workspace/`                      | IBM Concert installer archives, the extracted installer, runner build context and copied logs (gitignored)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `scripts/*.sh`                            | Shared script plumbing: `0_initial_check_in.sh` (POSIX `sh` zsh check / install, run first), `source_env_setup.sh` (config loading), `0.0_make_executable.sh`, and `operator_install_helpers.sh` (idempotency checks so OLM operator installs are safe to re-run)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| `src/helpers/`                            | Jinja2 templates and marimo widgets backing the notebooks, plus Python/zsh helpers: IBM Cloud IAM auth, watsonx.data database registration, IBM License Service, IBM Cloud Secrets Manager, the Software Hub internal vault, the Software Hub → `cpd-cli` release resolver, and DataStax Mission Control's Helm values templates. Shell libraries: `common_helpers.sh` (logging, waits, `h_run_step` for the chained installs), one per track (`concert_`, `confluent_`, `datastax_mc_`, `kubecost_`, `private_registry_helpers.sh`), `cpd_api_helpers.sh` (Software Hub REST sign-in and calls) and `ocp_utils_helpers.sh` (OpenShift login flags, pull secrets, htpasswd providers). Versions, channels and image tags: `version_resolver.sh` reads them from the release metadata and downloaded CASEs (`cpd_release_meta.py`), the cluster's operator catalogs, registry tag listings (`image_tags.py`) and `version_catalog.json` (the pins nothing else carries - edit defaults there); the lookups the scripts did before are kept in `legacy_version_resolution.sh/.py` and used whenever a new lookup fails |
| `src/cr_yaml_examples/`                   | Jinja2 custom resource templates rendered by `src/utilities/cpd-cli_utils/create_cr_instance.sh`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| `src/utilities/`                          | Extras: `cpd-cli` maintenance (upgrade, OLM image, workspace cleanup, premium features, CR create/delete), IBM Cloud Secrets Manager config storage, OpenShift pull secret/access group/htpasswd/service ID helpers, Software Hub checks and API key vault storage, OADP tenant backup/restore, Kubecost operator instance setup, `helm` / `kubectl` installers                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `env_bootstrap.sh`                        | Sourced by every script to find the repo root and load `configs/` (via `scripts/source_env_setup.sh`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| `s_env.sh`                                | `source s_env.sh` in your shell to load the configs and log in to the cluster with `oc`                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `service_instances/`                      | Output folder for payloads written by the `4.5_service_instance_setups/` provisioning scripts (gitignored)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                           |
| `datastax_mc_workspace/`                  | The pinned Helm 3 that Mission Control needs, when the `helm` on PATH is outside 3.14 - 3.18 (gitignored)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `cpd-cli-workspace/`                      | Health check results and logs that `cpd-cli` writes when run from the repo root (gitignored)                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                         |

---

## Prerequisites

- OpenShift cluster + `oc` and `cpd-cli`. On macOS (Intel or Apple Silicon), the two scripts in [scripts/install_cloud_pak_for_data/0_initial_setup/](scripts/install_cloud_pak_for_data/0_initial_setup/) download and install them for you: `0.1_install_oc-MAC-ONLY.sh` and `0.2_install_cpd_cli-MAC-ONLY.sh`. They work on macOS only. On Linux, Windows or any other OS, get the builds for your platform from the OpenShift and IBM `cpd-cli` downloads and install them yourself.
- `zsh` - the scripts are zsh scripts; run them directly (`./script.sh`), not with `sh script.sh`. To check for it, run `sh scripts/0_initial_check_in.sh` first (plain `sh`, so it runs before zsh exists, on macOS, Linux, WSL, Git Bash, MSYS2 or Cygwin). If zsh is missing, it offers to install it with the OS's own package manager. If zsh is installed somewhere other than `/bin/zsh`, it offers to link `/bin/zsh` to it.
- `podman` (macOS: scripts start the podman machine automatically when needed)
- Python 3.14+ and [uv](https://docs.astral.sh/uv/)
- An IBM entitlement key - *[You can get one here if you have entitlements or IBM Software Access Catalog](https://myibm.ibm.com/products-services/containerlibrary)*

```bash
uv sync          # or: uv add -r requirements.txt
```

---

## 1. Generate your config

Run the config generator notebook:

```bash
marimo run softwarehub_cp4d_vars_generation.py
```

Use `marimo edit softwarehub_cp4d_vars_generation.py` instead if you want to change the notebook itself rather than just fill in the configuration.

In the browser UI:

1. Fill in cluster URL, OCP username/password or token, entitlement key, storage classes, project names.
2. Select the components to install.
3. Review the rendered `cpd_vars.sh` and `install-options.yml` in the editors at the bottom - you can edit them in place.
4. Click **Save to the folder shown above** (`./configs/cp4d_config/` unless you manage several clusters).

That writes:

- `configs/cp4d_config/cpd_vars.sh` - all the `export`s the install scripts rely on
- `configs/cp4d_config/install-options.yml` - component list and install options for `cpd-cli`

The two **Save your … file** buttons next to it download the files to your browser's download folder instead, if you want a copy elsewhere.

> Anything you drop into a `configs/` subfolder (e.g. `configs/cp4d_config/`) as a `.sh` file gets sourced, so you can split extra variables into their own files.

---

## 2. Run the install

### Everything at once

```bash
./scripts/install_cloud_pak_for_data/0_x_full_quick_install_script/full_swhub_x_cpd_installprocess.sh
```

This chains the steps below in order, timing each one and stopping on the first failure. The `DO_*` toggles at the top of the script let you skip stages you've already completed.

To resume after a failure, start at a named step with `--from` (and leave others out with `--skip`); `--list-steps` shows what a run would do:

```bash
./scripts/install_cloud_pak_for_data/0_x_full_quick_install_script/full_swhub_x_cpd_installprocess.sh --from prereq-operators
```

Steps: `registry-config`, `certmanager`, `pull-secret`, `preliminary`, `prereq-operators`, `softwarehub`, `cpd`.

Every chained script (the `full_*` installs for each product, the step sub-chains such as `3.1_full_step_3_*`, the mirroring track and the OADP fresh-cluster restore) takes the same `--from` / `--skip` / `--list-steps` options; `--help` lists its step names. The CP4D patch update uses `--from-step`, since its `--from` is a version.

### Step by step

Run these in order - each one is standalone and loads the config itself:

```bash
# 0. One-time workstation setup, macOS only: these install oc and cpd-cli for you.
#    On any other OS, install oc and cpd-cli yourself and skip these two.
./scripts/install_cloud_pak_for_data/0_initial_setup/0.1_install_oc-MAC-ONLY.sh
./scripts/install_cloud_pak_for_data/0_initial_setup/0.2_install_cpd_cli-MAC-ONLY.sh

# 1. Cert manager + global pull secret
./scripts/install_cloud_pak_for_data/1_global_pull_secret_and_certmanager/1.0_set_up_openshift_certmanager.sh
./scripts/install_cloud_pak_for_data/1_global_pull_secret_and_certmanager/1.1_set_up_global_pull_credential.sh

# 2. Prepare the cluster (projects, CASE packages, prerequisite operators)
./scripts/install_cloud_pak_for_data/2_prepare_cluster/2.0-2.1_preliminary_setup/2.0_preliminary_setup.sh
./scripts/install_cloud_pak_for_data/2_prepare_cluster/2.2_install_prerequisite_operators/2.2_install_prerequisite_operators.sh

# 3. Install IBM Software Hub
./scripts/install_cloud_pak_for_data/3_install_softwarehub/3.1_full_step_3_installprocess-softwarehub.sh

# 4. Install the CP4D components you selected
./scripts/install_cloud_pak_for_data/4_install_components/4.0_full_step_4_installprocess-cpd.sh
```

Steps 0.1-0.2 and 1.0 are only needed once per workstation/cluster.

`2.2_install_prerequisite_operators.sh` runs the NVIDIA Node Feature Discovery + GPU operator, Red Hat OpenShift AI (+ Service Mesh), Multicloud Object Gateway and IBM Knative Eventing installs in parallel lanes (`INSTALL_OPERATORS_IN_PARALLEL=false` to run them one by one). Run that way, each operator is installed only when a component in `CPD_COMPONENTS` needs it with its install options (IBM's defaults where `install-options.yml` sets none), following IBM's prerequisite tables in `src/helpers/cp4d_prereq_requirements.py`. Override per operator with `auto` (default), `true` (skip) or `false` (install anyway): `SKIP_GPU_OPERATORS_INSTALL`, `SKIP_RHOAI_INSTALL`, `SKIP_MCG_INSTALL`, `SKIP_KNATIVE_EVENTING_INSTALL`; `RHOAI_CREATE_DSC` does the same for the OpenShift AI DataScienceCluster. Each `2.2.x` script can also be run alone; run directly, it installs its operator whatever `CPD_COMPONENTS` holds (it prints a banner saying so; set its switch to `auto` for the needs-based check).

Operator channels and versions can be overridden per operator (`nfd`, `gpu`, `rhoai`, `service-mesh`) in `cpd_vars.sh` (`NFD_OPERATOR_CHANNEL`, `RHOAI_OPERATOR_VERSION`, ...) or, for one run, with flags on `2.2_install_prerequisite_operators.sh`, the 2.2.x scripts and `full_swhub_x_cpd_installprocess.sh` (`--rhoai-operator-version 3.5.4`, `--gpu-operator-channel v25.3`, ...; a flag wins over `cpd_vars.sh`). A version pins that exact CSV (`startingCSV` with Manual approval, and only that InstallPlan is approved); with only a version, the channel holding it is used. `latest` drops a default pin. An operator already installed at another version is left alone, with a warning. Defaults: each catalog's default channel and newest CSV, except OpenShift AI, which follows `src/helpers/version_catalog.json` (Software Hub 5.4.0: `stable-3.5`, version 3.5.4, falling back to `stable-2.25` where the cluster's catalog lacks 3.5; 5.3.x: `stable-2.25`). For RHOAI 3.x, 2.2.3 creates the v2 DSCInitialization / DataScienceCluster and installs no Service Mesh itself. An operator already installed at an older version is left alone unless its upgrade switch is on: `<NFD|GPU|RHOAI|SERVICE_MESH>_OPERATOR_UPGRADE` or `PREREQ_OPERATORS_UPGRADE` = `true` (flags `--<key>-operator-upgrade`, `--upgrade-operators`) upgrades it through OLM, approving one InstallPlan at a time and never past a pin; nothing is downgraded or reinstalled. RHOAI 2.x -> 3.x follows Red Hat's one-way migration (preflight: OpenShift 4.19.9+, cert-manager, the `support-required-upgrade-<3.x>` channel; then stable-2.25 to 2.25.12+, DSCI serviceMesh / DSC kueue, KServe serving, ModelMesh, CodeFlare set to Removed, the major hop, back to the target channel). It refuses while ModelMesh InferenceServices, multi-model ServingRuntimes or (with KServe serving Managed) Knative Services exist; `force` goes ahead anyway. Upgrade gates that then hold the DataScienceCluster are listed from `odh-upgrade-acks`. Air-gap mirroring (`scripts/private_registry_mirroring/`) mirrors from a pinned version up to the channel head (oc-mirror `minVersion`), so a pin installs offline too; a version pin with no channel set (and no fixed default channel) mirrors only the head, with a warning. Details: `src/helpers/prereq_operator_versions.sh`.

Steps 3 and 4 are themselves wrappers - the individual sub-steps (`3.2` admin setup, `3.3` Software Hub install, `3.4` entitlements, `3.5` CCS CR, `4.1` components, `4.2` cpd-cli profile, …) sit next to them and can be run on their own when you need to redo just one part. Step 4 also has watsonx Orchestrate pre-verification and watsonx.data OpenSearch install scripts, and `4.x*` scripts for CR upgrades and image pull fixes.

Scripts run `./scripts/0.0_make_executable.sh` on their own if any `.sh` isn't executable or the podman machine isn't running; you can also run it manually.

---

## Optional: Software Hub Control Center

Control Center is a separate sub-install, not a component in the regular list. It runs the premium olm-utils image in its own container and workspace, so your regular cpd-cli setup is unaffected. Set `INSTALL_SWHUB_CONTROL_CENTER="true"` in `cpd_vars.sh` to run it at the end of the main install, or run it on its own. See [its README](scripts/install_cloud_pak_for_data/optional_install_swhub_control_center/README.md). With `INSTALL_RUN_MODE="cluster"` it runs in the cluster too, in a sidecar of the runner pod (see [Control Center in the pod](#control-center-in-the-pod)).

## Running an install in the cluster

To start an install and walk away, set this in `cpd_vars.sh` and run the chain as usual:

```bash
export INSTALL_RUN_MODE="cluster"
```

The chain moves to a pod on the cluster, and your terminal shows it as if it ran here. Once it starts you can press Ctrl-C, close the terminal or turn the machine off: the install keeps going. Each install gets its own slot: a namespace, pod, volume and copy of its config.

To change the mode for one run only, add `--run-mode cluster` or `--run-mode local` to the chain. It beats `INSTALL_RUN_MODE` in the config. In the same way, `--target-cluster NAME` runs the chain on another cluster than the current one (see [Managing several clusters](#managing-several-clusters)). Both are picked in the command; a run on one cluster asks no questions. `--help` on a chain lists these options. Add `--parallel` to only launch the install and return, without watching it. On one cluster (the flat layout or `--target-cluster`), a `--parallel` launch exits with `76`, not `0`, and a watched run that ends with warnings exits with `77`, so `&&` and CI treat both as failures. With several clusters, see [In-cluster runs with multi-cluster management](#in-cluster-runs-with-multi-cluster-management).

```bash
scripts/install_runner/x_watch_install.sh                 # the live terminal; Ctrl-C only stops watching
scripts/install_runner/x_watch_install.sh --from-start    # the whole run so far
scripts/install_runner/x_watch_install.sh --plain         # no colours or cursor moves, for narrow terminals
scripts/install_runner/x_install_runner.sh status         # every install on the cluster
scripts/install_runner/x_install_runner.sh collect        # bring results back when it's done
scripts/install_runner/x_install_runner.sh teardown       # delete the pod, volume and the credentials in them
```

**If the pod is lost** (a node drain, for example), a new one continues by itself: finished steps are skipped and the interrupted step runs again.

**If a step really fails**, the run stops and waits for you. Fix the cause, then run `x_install_runner.sh resume`. `resume --retry-warned` also repeats steps that only warned. Ctrl-C once the resume is on its way detaches, as in a watch. Ctrl-C before it is sent ends with `130`, changes nothing and takes back the cluster-admin the resume granted.

**Collect** only brings back files the run changed. If you changed the same file here during the run, yours stays and the pod's copy lands next to it as `<file>.in-cluster-<run>`. Results go back to the folder the config came from. `collect --force` takes what exists so far from a run that is still going. After a collect, the CP4D follow-up rebuilds your local `cpd-cli` profile from the collected details.

**Teardown** refuses a slot that has a live run (stop it first) or that is not collected (`teardown --discard` drops its results).

Good to know:

- It needs a cluster-admin login, a storage class for the runner's volume (`STG_CLASS_BLOCK` by default, or `INSTALL_RUNNER_STORAGE_CLASS`), and the internal image registry. Without that registry, set `INSTALL_RUNNER_IMAGE_SOURCE` to `build-local-push` or `prebuilt`. The first run builds a runner image of about 2.5 GB.
- Only CP4D with `CPD_IMAGE_SOURCE=entitled` is supported so far. The chains that can move to a pod are the full install (`full_swhub_x_cpd_installprocess.sh`), `2.0`, `2.2`, `3.1`, `4.0` and the Control Center sub-install. Other chains stop with a clear message if you set `cluster` for them.
- The pod has cluster-admin during a run and holds your config, including passwords, until teardown. It removes its own cluster-admin when the run ends.
- One install of each type runs on a cluster at a time (see [One install of each type per cluster](#one-install-of-each-type-per-cluster)).
- A slot is named after the install and its instance, for CP4D `cpd-<PROJECT_CPD_INST_OPERANDS>`, in lowercase with any other character than a letter, digit or `-` turned into `-`. A name longer than 48 characters is cut to its first 41 characters, followed by `-` and the first 6 characters of a SHA-256 hash of the whole name, so two long names never collide. The slot's namespace is `install-runner-<slot>`.
- A run that stops before its first step (a misspelled option, for example) is marked `rejected`: nothing changed, and the next launch replaces it. Unknown options are caught on this machine first, before anything is uploaded.
- A watch that gets no answer from the pod for `INSTALL_RUNNER_ATTACH_LOST_MAX` minutes (`30`) stops; so does one whose login has expired, after one try to log in again. The install itself keeps going.
- A watch also stops, with `78`, when the runner in the pod has not reported for as long, even though the pod still answers. The message names `status`, `x_watch_install.sh` and `oc logs`. This needs a runner image built from this version on, which any new launch builds; with an older image it acts only between reconnects.
- After an image build, older runner BuildConfigs and their builds are removed. The newest two stay, and so does any one a slot still runs. Image tags are never deleted.
- The Control Center sub-install can launch from a `0_swhub_control_center_generate_config.sh --empty` vars file: the runner's base image then comes from `VERSION` and `PATCH_ID`, and its volume from the cluster's default storage class (or `INSTALL_RUNNER_STORAGE_CLASS`).
- Scripts other than the chains, such as `x_*` utilities, still run on this machine.

Optional settings, in `cpd_vars.sh` (the generated file lists each one, commented out, with its default):

| Setting                             | Default            | What it does                                                                    |
| ----------------------------------- | ------------------ | ------------------------------------------------------------------------------- |
| `INSTALL_RUNNER_STORAGE_CLASS`      | `STG_CLASS_BLOCK`  | Storage class of the runner's volume                                            |
| `INSTALL_RUNNER_IMAGE_SOURCE`       | `build-in-cluster` | `build-in-cluster`, `build-local-push` or `prebuilt`                            |
| `INSTALL_RUNNER_IMAGE`              | empty              | A prebuilt runner image                                                         |
| `INSTALL_RUNNER_PVC_SIZE`           | `20Gi`             | Size of the runner's volume                                                     |
| `INSTALL_RUNNER_AUTO_RESUME`        | `true`             | A new pod continues the run when the pod is lost                                |
| `INSTALL_RUNNER_MAX_RESUMES`        | `3`                | How many times it does that                                                     |
| `INSTALL_RUNNER_KEEP_ADMIN`         | `false`            | Keep the runner's cluster-admin after the run                                   |
| `INSTALL_RUNNER_NODE_SELECTOR`      | empty              | `key=value`, to keep the pod on matching nodes                                  |
| `INSTALL_RUNNER_TTY_SIZE`           | `120x50`           | Terminal size of the run, columns x rows                                        |
| `INSTALL_RUNNER_ROLLOUT_TIMEOUT`    | `900`              | Seconds to wait for a changed runner pod to come up                             |
| `INSTALL_RUNNER_SWHCC_IMAGE`        | empty              | A mirrored Software Hub Premium image for the Control Center sidecar            |
| `INSTALL_RUNNER_SWHCC_PULL_SECRET`  | empty              | A pull secret for `INSTALL_RUNNER_SWHCC_IMAGE`, already in the slot's namespace |
| `INSTALL_RUNNER_SWHCC_MEMORY_LIMIT` | `4Gi`              | Memory limit of the Control Center sidecar                                      |

One-run switches, set in the shell rather than the config: `INSTALL_RUNNER_NEW_RUN=true` (start over in a slot whose run failed, stopped or was not collected), `INSTALL_RUNNER_ALLOW_LOCAL_REGISTRY` (a local registry that does not run on this machine), `INSTALL_RUNNER_ATTACH_LOST_MAX` and `INSTALL_RUNNER_CPD_CLI_URL` (the Linux `cpd-cli` download for the image).

### One install of each type per cluster

A launch stops, with nothing changed, while an install of the same type runs on the same cluster. The same type means the same install module, such as `cpd` with `cpd`, whatever the instance. Installs of different types (`cpd` and `confluent`, for example) may run on one cluster together; today `cpd` is the only install module, so this means one CP4D install per cluster. Two cluster names whose `OCP_URL` is the same are one cluster. There is no override.

The refusal names the running slot, its install, and the command to watch it.

What each side can see:

| The new run                                                   | Runs of the same type it sees                                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| ------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A launch in the cluster (and `x_install_runner.sh preflight`) | Every live slot on the cluster (`staged`, `running` or `interrupted`), whichever machine launched it. A launch from this machine that is still on its way (image build, pod start, upload). A run on this machine, through its lease (multi-cluster mode only)                                                                                                                                                                                                                                     |
| A run on this machine (`INSTALL_RUN_MODE="local"`)            | A launch from this machine that is still on its way. A launch from this machine that is not collected yet and whose slot still runs: the run asks the cluster for that slot's state. A slot that has ended only gets a note to collect it. If the cluster cannot be asked, the run stops, and the message says how to collect the slot or tear it down (`teardown --discard`, or `teardown --forget` when the cluster is gone). A run on this machine, through its lease (multi-cluster mode only) |

Not seen: a run on this machine in the flat layout (with multi-cluster mode off it takes no lease), a run started through a script that is not one of the chains, a launch from another machine when the new run is local, and a launch from another machine that is not staged yet. A run whose process ID now belongs to another program still counts; the message names the file to delete. Two launches of the same type started at the same moment both stop.

### In-cluster runs with multi-cluster management

The runner works with [multi-cluster management](#managing-several-clusters). Each cluster keeps its own config, and each install still gets its own slot (namespace `install-runner-<slot>`, pod, volume and config copy) on its cluster.

**Where things live**

| What                                       | Flat layout                                  | Cluster folder                                                                       |
| ------------------------------------------ | -------------------------------------------- | ------------------------------------------------------------------------------------ |
| `INSTALL_RUN_MODE` and the runner settings | `configs/cp4d_config/cpd_vars.sh`            | `configs/clusters/<name>/cp4d_config/cpd_vars.sh`                                    |
| Results that collect brings back           | `configs/cp4d_config/`, `service_instances/` | `configs/clusters/<name>/cp4d_config/`, `configs/clusters/<name>/service_instances/` |
| Launch records (see teardown below)        | `~/cpd-cli/.runner_slots/<slot>`             | `~/cpd-cli/clusters/<name>/.runner_slots/<slot>`                                     |

The pod always sees the flat layout. Your `cp4d_config` and `service_instances` folders go to `configs/cp4d_config` and `service_instances` in the pod, wherever they live here. Logins (`.home`, `.kube`), the `.cluster` marker, the state file and workspaces are never sent. The launch also refuses a config whose `OCP_URL` points at another cluster than the one this run is for.

**Commands**

The chains and both control scripts take the usual cluster flags: `--target-cluster NAME`, `--target-clusters a,b` and `--all-clusters`.

| Command                                                   | Its own flags                                                                                               | On several clusters                                                                                                                                                       |
| --------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| a chain, for example `full_swhub_x_cpd_installprocess.sh` | `--run-mode local\|cluster`, `--parallel`, `--switch-to-cluster a,b\|none`, `--local-cluster NAME`, `--yes` | One cluster after the other (see below). With an install that would run on this machine, see [Installs on this machine](#installs-on-this-machine-in-a-multi-cluster-run) |
| `x_install_runner.sh status`                              |                                                                                                             | Each cluster, then one table of all slots (`CLUSTER`, `URL`, `SLOT`, `STATE`, `STEP`, `ATTEMPT`, `COLLECTED`, `SEEN`)                                                     |
| `x_install_runner.sh preflight`                           |                                                                                                             | Each cluster                                                                                                                                                              |
| `x_install_runner.sh collect`                             | `--force`, `--to <dir>`, `--to-loaded`                                                                      | Each cluster, into its own folder. `--to` takes one cluster only                                                                                                          |
| `x_install_runner.sh attach` and `x_watch_install.sh`     | `--plain`, `--from-start`, `--last N`                                                                       | Refused: one cluster at a time                                                                                                                                            |
| `x_install_runner.sh resume`                              | `--retry-warned`                                                                                            | Refused: one cluster at a time                                                                                                                                            |
| `x_install_runner.sh shell`                               |                                                                                                             | Refused: one cluster at a time                                                                                                                                            |
| `x_install_runner.sh stop`                                |                                                                                                             | Asks you to type a confirmation first (with no terminal, add `--yes-all-clusters`)                                                                                        |
| `x_install_runner.sh teardown`                            | `--discard`, `--forget`                                                                                     | Asks you to type a confirmation first (with no terminal, add `--yes-all-clusters`)                                                                                        |

Every verb also takes `--install <id>` (only needed when more than one install has a config in that cluster's folder) and `--slot <slot>` (a slot other than the one the config points at). A cluster with no CP4D config is skipped. The control scripts only use `oc`. They hold no lease and start no olm-utils container or podman VM, so during a long watch the idle rule can still stop the container and the VM; the watch is not affected. The next steps the scripts print already carry `--target-cluster NAME`, so you can paste them as they are.

```bash
# Launch on two clusters, one after the other, watching each
scripts/install_cloud_pak_for_data/0_x_full_quick_install_script/full_swhub_x_cpd_installprocess.sh --target-clusters itz-a,itz-b

# Launch on every cluster without waiting, then check on them
scripts/install_cloud_pak_for_data/0_x_full_quick_install_script/full_swhub_x_cpd_installprocess.sh --all-clusters --parallel
scripts/install_runner/x_install_runner.sh status --all-clusters

# One cluster's run
scripts/install_runner/x_watch_install.sh --target-cluster itz-a
scripts/install_runner/x_install_runner.sh collect --target-cluster itz-a
scripts/install_runner/x_install_runner.sh teardown --target-cluster itz-a
```

**Run mode per cluster**

Each cluster's `cpd_vars.sh` sets its own `INSTALL_RUN_MODE`, so one run can install some clusters here and others in the cluster. A value you exported in the shell does not reach the clusters of a multi-cluster run, and neither do the other runner settings: each cluster reads its own. `--run-mode local|cluster` (or `INSTALL_RUN_MODE_OVERRIDE`) is for the whole run and applies to every cluster. So do the one-run switches listed above.

A run on one cluster (`--target-cluster NAME`, or the current cluster) asks nothing and uses that cluster's mode. Pick another cluster or mode in the command: `--target-cluster NAME`, `--run-mode local|cluster`.

#### Installs on this machine in a multi-cluster run

An install that runs on this machine runs in the foreground, for hours. So a multi-cluster run of a chain runs it here on one target at most. When more than one target's install would run here, the run asks first, before anything starts:

1. It lists the targets and where each one's install runs. Then it asks which of the local targets should run in the cluster instead. The answer is for this run only; to switch a cluster for good, set `INSTALL_RUN_MODE="cluster"` in its `cpd_vars.sh` (the question prints each file's path). `none` keeps them all local. With `--run-mode`, which sets every target's mode, this question is not asked.
2. If more than one target is still local, only the current cluster (`multi_cluster.sh use NAME`, `MCM_CURRENT_CLUSTER`) runs here. The other local targets are skipped, and the result table shows them as `skipped`.
3. If the current cluster is not one of them, it asks which one runs here.

`--local-cluster NAME` picks the one that runs here up front, the current cluster or not. Steps 2 and 3 then do not apply: step 1 asks only about the other local targets, and those not switched are skipped.

4. It shows the plan and asks you to confirm it.

Every question can be answered with `cancel`, which ends the whole run with nothing started (exit code `1`). Nothing reaches any cluster before the last answer.

Once answered, the targets that run in the cluster launch first, without being watched (as with `--parallel`). Then the one local target runs here in the foreground. At the end, after the result table, the run prints `x_install_runner.sh status --all-clusters`. With exactly one local target there are no questions (except with `--parallel`, see below), and the run goes in this same order. With no local target, nothing changes: each cluster is watched in turn, or launched with `--parallel`.

These flags answer the questions in the command, so they are not asked. They work at a terminal too:

| Flag                      | Answers                                                                                                                                                                                                                                                                                                                             |
| ------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--switch-to-cluster a,b` | These local targets run in the cluster, for this run only. `--switch-to-cluster none` keeps them all local                                                                                                                                                                                                                          |
| `--local-cluster NAME`    | The one local target that runs here in this run, whether or not it is the current cluster. Nothing is saved. Every other local target, the current cluster too, gets question 1: switched to the cluster for this run, or skipped. A target that runs in the cluster cannot be named, nor one that is also in `--switch-to-cluster` |
| `--yes`                   | Starts without the last confirmation                                                                                                                                                                                                                                                                                                |

With no terminal (a notebook, CI, a pipe), a question that is needed and not answered by a flag stops the run, with nothing started, and the message names these flags. On one cluster they mean nothing and are ignored. Other scripts keep their own `--yes`.

```bash
# itz-a and itz-c are local, itz-b runs in the cluster; itz-a is the current cluster.
# itz-c runs in the cluster this time, itz-a runs here once the pods are launched:
scripts/install_cloud_pak_for_data/0_x_full_quick_install_script/full_swhub_x_cpd_installprocess.sh --all-clusters --switch-to-cluster itz-c --yes
```

Two targets with the same URL are refused before anything starts, and before the last confirmation, when they would run at the same time, as with `--parallel`. `--parallel` runs nothing on this machine, so with it even one local target gets the first question, and a local target left after it stops the whole run, with nothing launched: switch it, or drop `--parallel` to run it here once the others are launched. `--local-cluster` is refused with `--parallel`. Once every local target is switched, `--parallel` launches them all and returns.

The status at the end is printed whenever in-cluster targets were planned next to the local one, even when a launch failed; not after Ctrl-C. A target whose `INSTALL_RUN_MODE` is not a plain `"local"` or `"cluster"` (a variable, a command or any other word) stops the whole run before anything starts, naming the file and line: the run has to know where each install runs first. `--run-mode` sets it for every target instead.

**Sequential or `--parallel`**

|            | Default                                                                                            | `--parallel`                                                                                               |
| ---------- | -------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| Launch     | One cluster at a time                                                                              | One cluster at a time                                                                                      |
| Watch      | Each install is watched to its end before the next cluster starts                                  | Not watched. Each install keeps running in its cluster                                                     |
| Ctrl-C     | Detaches from the current cluster. Its install keeps going. The clusters after it are not launched | Stops the launch in progress. The clusters after it are not launched; installs already launched keep going |
| At the end | A table of results                                                                                 | A table (`launched (slot ...)`) and the command to watch each cluster                                      |

`--parallel` is refused, with nothing run, for a script that does not run in the cluster, with `--run-mode local`, and for two cluster names that point at the same URL. With targets whose config says `INSTALL_RUN_MODE="local"`, it asks which of them to switch to the cluster, before anything starts, and stops with nothing launched if any is left (see [Installs on this machine](#installs-on-this-machine-in-a-multi-cluster-run)). On one cluster, a `--parallel` run whose config says local stops before any work.

Each cluster's row in the result table comes from that cluster's code, which is also the exit code of a run on one cluster:

| Code | Result in the table                                 | Meaning                                                                                                                           |
| ---- | --------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `0`  | `ok`                                                | The install finished                                                                                                              |
| `75` | `skipped`                                           | The cluster has no config for this script                                                                                         |
| `76` | `launched (slot ...)` or `detached (still running)` | The install keeps running, unwatched                                                                                              |
| `77` | `ok (warnings)`                                     | The install finished with warnings                                                                                                |
| `78` | `watch lost (still running?)`                       | No answer for `INSTALL_RUNNER_ATTACH_LOST_MAX` minutes, or the login expired. The install may still be going. Counts as a failure |

`x_install_runner.sh attach` itself ends with `0` on `76` and `77`.

The multi-cluster run itself never exits with `76` or `77`. It exits with:

- `0` when every cluster is `ok`, `launched` or `ok (warnings)`.
- The code of the first cluster that failed: `78` for a lost watch, the script's own code (often `1`) for `FAILED`.
- `130` after a Ctrl-C, also when a sequential Ctrl-C only detached and no cluster failed.
- `75` only when every cluster was skipped.

**Collect**

`collect` puts the results back where the run's config came from: the cluster folder, or the flat `configs/`. The pod keeps a record of that (`/work/runs/<run>/path_map`). Paths in text files that point into the pod are changed to the matching local paths.

`collect` refuses, and changes nothing, when the cluster's layout here changed since the launch: a migration, a rename, or a collect from another machine with another layout. Then say where the results go:

- `--to-loaded` puts each folder where the config loaded now has it, and runs the follow-up.
- `--to <dir>` puts them under `<dir>` (`<dir>/cp4d_config`, `<dir>/service_instances`) and skips the follow-up, because it reads the loaded config. It takes one cluster: `--target-cluster NAME --to <dir>/NAME`.

On another machine, the cluster's config must be there first.

**Teardown before you remove a cluster**

Each launch from this machine leaves a launch record. It is written before the slot (namespace, volume, pod) is created on the cluster, marked `collected` by collect, and removed by teardown. `multi_cluster.sh status` counts these records as "Remote runs".

While a cluster has a record, `multi_cluster.sh remove`, `remove --purge` and `rename` refuse for that cluster. `off` refuses while any cluster has one. The migration refuses while any record exists, and `on` while a flat run has one. Each refusal prints the teardown command for every slot. The reason: the slot keeps a copy of the config, with credentials, in its cluster, and the cluster folder is the only config and login that reaches it.

So collect first if you want the results, then tear down:

```bash
scripts/install_runner/x_install_runner.sh collect  --target-cluster itz-a
scripts/install_runner/x_install_runner.sh teardown --target-cluster itz-a
cd src/utilities/multi_cluster_management_utils && ./multi_cluster.sh remove itz-a
```

If the cluster is gone (an expired reservation, for example), `teardown --forget` clears only the record on this machine. It does not contact the cluster. If the cluster still exists, the slot's namespace and the credentials in it stay there.

**Refusals until parallel safety exists**

Two installs on one cluster are not yet locked against each other on cluster-wide steps, such as the global pull secret. Until that lock exists:

- A launch stops while an install of the same type runs on the same cluster (see [One install of each type per cluster](#one-install-of-each-type-per-cluster)). There is no override.
- `--parallel`, and a multi-cluster run that launches pods while one target runs here, refuse two cluster names with the same URL. There is no override.
- Only CP4D with `CPD_IMAGE_SOURCE=entitled` can run in the cluster.

### Control Center in the pod

A launch that runs the Control Center sub-install gets a sidecar in its runner pod. That is the Control Center chain on its own, or the full chain with `INSTALL_SWHUB_CONTROL_CENTER="true"` (unless `--skip swhub-control-center`). The sidecar runs IBM's Software Hub Premium olm-utils image. It sees only its own folder on the volume, never the staged config. Without Control Center, the pod has no sidecar.

- **Image.** By default the launch reads IBM's premium image tag from `cp.icr.io` and pins the build it points to now, by digest. The tag moves with IBM's patches; the slot keeps the build it started with. The pull secret is made from `IBM_ENTITLEMENT_KEY` in the slot's namespace.
- **Mirrored image.** Set `INSTALL_RUNNER_SWHCC_IMAGE` to use a mirrored premium image instead. The mirror must keep the repository name `olm-utils-premium-v4`, or preflight refuses it as not premium. It is used exactly as given and is not pinned: give it by digest (`...@sha256:...`) if it must not move. No pull secret is made then. If your registry needs one, it must already be in the slot's namespace, `install-runner-cpd-<PROJECT_CPD_INST_OPERANDS>` (lowercased, other characters turned into `-`). That namespace does not exist before the first launch, so create it yourself (`oc create namespace ...`), or start one launch: it stops there and names the namespace. Then create the secret in it and name it in `INSTALL_RUNNER_SWHCC_PULL_SECRET`.
- **Memory.** `INSTALL_RUNNER_SWHCC_MEMORY_LIMIT` (`4Gi`).
- **Preflight.** The launch needs `swhub_control_center_vars.sh` (write it with `0_swhub_control_center_generate_config.sh --from-cpd`), a `PATCH_ID`, the entitlement key and a premium image. For a different Control Center cluster, `CONTROL_OC_LOGIN` needs a token or a username and password.
- **Browser step.** With a token-only login, verifying the cluster in Control Center needs a browser. The run waits, and `x_install_runner.sh status` shows the page to open.
- **Private routes.** The pod can't look up the cluster's public IP. If routes resolve to a private address inside the cluster, set `CONTROL_ROUTE_PUBLIC_IP` in `swhub_control_center_vars.sh`. Otherwise the pod skips registering the other workloads indicator; run `x_debug_toggle_other_workloads_indicator.sh` here after collect. `x_debug_register_private_route_instances.sh` only runs on this machine.
- **Resume.** With `CONTROL_AUTODETECT_ROTATE_API_KEYS=true`, each resume revokes the instance API keys again.
- **Fixed at launch.** Adding Control Center to a run that is already going needs a new launch.

Not yet proven on a live cluster: the sidecar as a whole. That covers the premium image under OpenShift's `restricted-v2` security policy, the pull through the linked secret, a different Control Center cluster, whether the pod reaches the cluster's own routes, and whether `4Gi` is enough. The runner basics have passed live on one cluster in the flat layout. Cluster folders and `--parallel` are tested with fakes only so far.

## Useful extras

```bash
# Check cluster readiness before installing
./scripts/install_cloud_pak_for_data/3_install_softwarehub/3.0_cluster_health_check.sh

# Troubleshooting and teardown
ls scripts/install_cloud_pak_for_data/x_clean_or_debug_cp4d/

# Live dashboard of the component CRs (read-only; q to quit, ? for the colour legend)
./scripts/install_cloud_pak_for_data/check_cr_status/x_cr_state_dashboard.sh
```

`check_cr_status/x_cr_state_dashboard.sh` shows every CP4D component CR from `cpd_vars.sh` as a glowing dot - healthy, in progress, scaling, stuck, failing, or inactive - with the chains they wait on and own, % progress and the step the operator is on. It works on whatever the CRs are doing (install, scale change, crash, shutdown), never changes the cluster and writes no files. `--once` prints the state and exits; `--help` lists every option. The code is the `src/tui/cr_dashboard/` package (`src/tui/` holds the Textual TUIs).

After the base install is up:

- `scripts/install_cloud_pak_for_data/4.5_service_instance_setups/` provisions service instances: Db2, Cognos Analytics, EDB Postgres, Databand Postgres, Informix, DataStax HCD, OpenPages and Planning Analytics.
  - [Cognos CLI provisioning and Db2 sizing](docs/cognos-analytics.md#cli-provisioning): render a private payload, validate a prepared 32K content store, create once and wait for readiness. Db2 supports independent volume sizes and an explicit `DB2_PROFILE=cognos` for new databases.
  - `x_service_instance_manager.sh` lists the add-ons that can create service instances and every existing instance with its state (read-only; `--once`, `--explain <type>`, `--storage-report`, `--help`). It discovers each type's fields from the cluster rather than hardcoding them.
  - `x_repair_cpd_cli_profile.sh` checks that the `cpd-cli` profile points at this cluster and authenticates, and repairs it only when it doesn't (`--check` to only report).
- Optional data lineage: see [products and integration support](docs/data-lineage.md) for `datalineage` and `mantaflow`.
- `scripts/install_cloud_pak_for_data/5_component_specific_scripts/` holds per-service follow-ups:
  - `cp4d_databases/`, `cp4d_informix/` - Db2 SCC prep, EDB Postgres and Informix prep; [Cognos Db2 content-store setup](docs/cognos-analytics.md), including a preparation helper with read-only checks by default
  - `cp4d_general/` - Software Hub admins on a project, CPD projects, [Data Product Hub community membership](docs/data-product-hub.md) for users and groups, service routes, watsonx.data premium UI features
  - `cp4d_streamsets/` - StreamSets project, environment and engine setup end to end
  - `wxd_opensearch/`, `wxd_datastax_hcd/` - watsonx.data OpenSearch and DataStax HCD prep and fixes
  - `wxd_presto_engines/` - create or re-size a custom-sized watsonx.data Presto engine (registered through the lakehouse API so the console and catalogs know it, sized on its `WxdEngine` CR)
  - `wxo_adk_and_custom_model_import/` - watsonx Orchestrate ADK image support, environments and custom model import
  - `wxai_model_gateway_model_import/` - register providers/models with the watsonx.ai model gateway (model definitions under `models/`)

`src/utilities/ibmcloud_secrets_manager_variable_management/` can upload your generated configs to IBM Cloud Secrets Manager and rebuild them from there later (run either script with `--help`).

`src/utilities/cli_tool_utils/` installs workstation CLIs on macOS, Linux and Windows (Git Bash / MSYS2), sha256 verified, into `/usr/local/bin` by default (`--dir` to change it, `--check` to only report). Both do nothing when the tool is already on PATH, and never touch a copy installed elsewhere (e.g. Homebrew's):

- `install_helm.sh` installs Helm `v3.18.4` by default, the version this repo pins for Mission Control and Concert (`--version latest` / `latest-3` for others). The Flink prep and the mirroring tool check offer it when helm is missing, Mission Control's `0.1_fetch_helm.sh` uses it for its pinned helm, and `scripts/0_initial_check_in.sh` reports the helm on PATH.
- `install_kubectl.sh` matches the Kubernetes minor of the cluster you are logged in to, else the latest stable, and warns when the kubectl on PATH is more than one minor away from the cluster. On OpenShift, `oc` already ships a kubectl.

`src/utilities/cpd-cli_utils/` covers `cpd-cli` upkeep: upgrading to a Software Hub version, refreshing/toggling the OLM utils image, cleaning the workspace, enabling premium features, and creating/deleting CR instances from `src/cr_yaml_examples/`. `cpd-cli_scale_config_table.sh` builds the scale-config table for your `VERSION` / `PATCH_ID`: per component, the CR value of each `apply-scale-config` level, whether install-options.yml can set it (and what a re-run of install-components does to it), and the CPU / memory the operator requests at each size. It covers `CPD_COMPONENTS` and their dependencies by default (`--all` for every component), saves to `configs/cp4d_config/scale_config_table_<version>.md` / `.json`, and `-p` only prints it.

`src/utilities/oadp_backup_restore_cp4d_utils/` backs up a Software Hub instance to an off-cluster S3 bucket with `cpd-cli oadp tenant-backup` and restores it onto another cluster (bucket and restore target configs are generated into gitignored subfolders there; see its [README](src/utilities/oadp_backup_restore_cp4d_utils/README.md)).

`src/utilities/kubecost_utils/` sets up an instance of the IBM Kubecost operator (a `Kubecost` CR) after it is created. Each script takes the instance name, finds its namespace (`-n` to name it), patches the CR, waits for the operator's Helm release, and has `--dry-run`. Details, credentials and keys are saved in `configs/kubecost_config/<namespace>/`. Enterprise features stop with a warning when no product key is linked (`--force` to go on).

Settings: when `configs/kubecost_config/kubecost_vars.sh` exists, these scripts load it instead of `cpd_vars.sh` (cluster login, install source, private registry). `generate_kubecost_config.sh --empty` writes one, `--from-cpd` copies the login, image source, registry and storage class from `cpd_vars.sh`, and with no mode given it picks `--from-cpd` when `cpd_vars.sh` exists, else `--empty`. Without it, `cpd_vars.sh` is used as before (`OC_LOGIN`, `CPD_IMAGE_SOURCE`, `PRIVATE_REGISTRY_*`).

Installing: `install_kubecost_operator.sh` installs the operator and creates a `Kubecost` instance (`--dry-run` first). It uses OperatorHub (OLM, Red Hat `certified-operators`) when a catalog on the cluster offers `kubecost-operator` and is reachable. Otherwise it warns and installs from images mirrored to a private registry: the operator's bundle manifests are applied without OLM, and every image is pointed at the registry (`KUBECOST_IMAGE_REDIRECT=explicit` in the Deployment and CR, or `idms`/`both` with an ImageDigestMirrorSet). An install source (`KUBECOST_INSTALL_SOURCE=marketplace|private|local`) or a registry in `kubecost_vars.sh` takes priority; `--source` overrides both.

UI data refresh: data is ingested every 10 minutes, but the UI only sees it when the aggregator publishes it (chart default 1h, which the aggregator can raise on its own). Set `KUBECOST_REFRESH_INTERVAL` (e.g. `15m`, or `default`) and optionally `KUBECOST_REFRESH_DYNAMIC` in `kubecost_vars.sh`: the install applies them to a new instance, and re-running the install or `features/apply_kubecost_features.sh` updates a running one (the aggregator restarts). When set they win over the `dataRefresh` section of the features file; when empty that section decides. Both scripts then check the interval the aggregator reports.

The other scripts are grouped in one subfolder per task, with the generate and apply steps of a task kept together:

| Subfolder               | Scripts                                                                                                                                                          | What they do                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `mirror_images/`        | `mirror_kubecost_images.sh`                                                                                                                                      | Mirrors the operator's images, digest-pinned, from the Red Hat certified catalog to a private registry at `<registry>/kubecost/<source path>`. Required (frontend, cost-model, finops-agent, cluster-controller) and optional (network-costs, forecasting, mcp) are both mirrored unless `--images required`, `--exclude` or `KUBECOST_MIRROR_IMAGES`/`KUBECOST_MIRROR_EXCLUDE` say otherwise; the install turns unmirrored optional components off. `--phase list` (default) shows the plan, `mirror` copies directly, `save` + `load` carry the images through an air gap on disk, `verify` checks the registry. The record and bundle manifests the install reads go to `configs/kubecost_config/mirror/<version>/`, saved images to `kubecost_workspace/`.          |
| `instance_details/`     | `get_kubecost_instance_details.sh`                                                                                                                               | Shows the saved details, credentials and keys of an instance (`--offline` reads the files only).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| `product_key/`          | `create_kubecost_product_key_secret.sh`, `link_kubecost_product_key.sh`                                                                                          | Makes the key Secret (in the operator's namespace by default), then links a key, Secret or `productkey.json` to an instance.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `ui_login/`             | `enable_kubecost_ui_login.sh`                                                                                                                                    | Publishes the UI on a Route behind the OpenShift login (default, and the only option without a key) or OIDC/SAML (Enterprise). Cluster admins are always Kubecost admins.                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| `custom_pricing/`       | `generate_kubecost_custom_pricing_template.sh`, `apply_kubecost_custom_pricing.sh`                                                                               | One monthly price per resource for the whole cluster (free).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `csv_pricing/`          | `generate_kubecost_csv_pricing_template.sh`, `apply_kubecost_csv_pricing.sh`, `enable_kubecost_csv_pricing_ui.sh`                                                | CSV prices per node type (Enterprise): nodes with the same cores/RAM/GPUs share one row, matched by a `kubecost.pricing/profile` node label. `enable_kubecost_csv_pricing_ui.sh` hands the CSV over to UI uploads instead and deletes the Helm one from the cluster (local files are kept).                                                                                                                                                                                                                                                                                                                                                                                                                                                                             |
| `currency/`             | `set_kubecost_currency.sh`                                                                                                                                       | Sets the display currency (no conversion: enter prices in it).                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          |
| `postgres_integration/` | `enable_kubecost_postgres_integration.sh`                                                                                                                        | Exports cost data to your Postgres on a schedule (Enterprise). Credentials come from a `management-postgres.json` (`--template` writes one), an existing Secret or `--db-*` flags. They are stored in a Secret, not the CR, after a check that the database answers from the aggregator pod.                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| `features/`             | `apply_kubecost_features.sh` (the generate step, `generate_kubecost_features_config.sh`, sits in `kubecost_utils/` itself next to `generate_kubecost_config.sh`) | The optional features in one editable file, `<instance>-features.yaml`: network costs, alerts (+ SMTP), budgets, saved reports, data retention, data refresh, carbon estimates, cost events audit, cost allocation (shared namespaces/overhead, idle, label mapping, savings profiles), teams, Turbonomic, plugins, federated storage and Actions. Generate pulls the instance's current settings into the file; each section has its own `enabled:`. Run on an existing file, it keeps your settings and only adds sections the file lacks (`--force` rewrites it from the cluster). Apply checks the whole file first, removes the settings of features turned off (the chart default applies again), and keeps passwords and API keys in Secrets rather than the CR. |

A first setup usually goes: config (optional), mirror images (private/air-gapped only), install, product key, UI login, pricing and currency, then features and the Postgres export as needed.

### Cluster fixes

Scripts in `x_clean_or_debug_cp4d/` that repair known IBM / OpenShift faults. Each one detects the fault first and changes nothing when the fault isn't there. `--preview=true` (or `--dry-run`) only reports what it would change.

- `x_fix_nginx_lua_block_config.sh` repairs nginx proxies that crash-loop on an empty Lua block their operator rendered (e.g. watsonx Orchestrate's `wo-uiproxy`). The operator puts the fault back on reconcile, so it also installs a watcher that re-applies the fix (namespace `cpd-cluster-fixes`; `--uninstall=true` removes it).
- `x_fix_etcd_database_space.sh` compacts and defragments operator-embedded etcds that hit `database space exceeded` (e.g. the Milvus etcd behind watsonx Orchestrate / watsonx.data), restarts the pods that crashed on it, and installs a CronJob to repeat the check.
- `x_fix_oauth_missing_idp_secret.sh` clears the `authentication` ClusterOperator's Degraded state when an htpasswd identity provider points at a missing secret. It creates the secret empty, or with `--remove` drops the provider instead.
- `x_toggle_pane_autoheal.sh` turns on or off an automatic retry for the UI error **"Oops, the pane didn't load."** in connection and other property forms. That message is a client-side render crash in IBM's form library; its *Revert* button redraws the form with your values kept. A small script, injected into every CPD page by `ibm-nginx` (through a `ZenExtension`), presses Revert up to 3 times. It reports each occurrence, with the browser's error stack, to the `ibm-nginx` log. `--action=toggle|on|off|status|validate`: `on` first dry-runs `nginx -t` in `ibm-nginx-tester`, `status` shows the state and the reported errors. A user can opt out in their browser with `localStorage.setItem('cpdPaneAutoheal','off')`.

### Users, service IDs and API keys

Scripts in `src/utilities/redhat_openshift_utils/` and `src/utilities/softwarehub_utils/`, run in this order:

1. `set_htpasswd_users.sh` - htpasswd login users for people (credentials in `configs/openshift_config/htpasswd_credentials.txt`); `set_cluster_access_groups.sh` creates read-only/edit OpenShift groups, and `grant_softwarehub_admin_to_ocp_admins.sh` gives cluster admins Software Hub admin rights.
   `create_guest_admin_users.sh -n <count> --template <name|path>` adds `guestuser_<id>` accounts with no access to the cluster's existing Secrets. `guest_user_templates/` holds `guest-admin` (cluster-wide read, `edit` without Secrets in the namespaces from the vars files, `admin` in `guest-admins-workspace`, Kubecost UI, Software Hub Administrator without vault management) `cp4d-editor` (CP4D editor and Software Hub viewer through a custom role, OpenShift viewer, Kubecost UI) and `cp4d-advanced-editor` (adds managing CP4D projects, spaces, catalogs and service instances); copy one to make your own. `--move-users` moves existing users between Software Hub groups without changing OpenShift, and a role edited in the web UI is kept unless `--sync-role` is given. The script's header lists what this can't block. Passwords are only in `configs/openshift_config/guest_admin_credentials.txt`.
2. `set_service_id_user_proxies.sh` - non-human service ID accounts on a hidden identity provider, added to Software Hub (credentials in `configs/openshift_config/service_id_credentials.txt`).
3. `generate_service_id_cpd_apikeys.sh` - a fresh Software Hub API key per service ID (this revokes any previous key).
4. `store_cpd_apikeys_in_vault.sh` - stores those API keys (and optionally username/password) as secrets in the Software Hub internal vault; safe to re-run.

`set_dynamic_user_group.sh` is the live alternative to `grant_softwarehub_admin_to_ocp_admins.sh`. It creates a Software Hub *dynamic* user group whose membership is re-evaluated at every login. The default creates `tzadmin`: users from the OpenShift identity provider who hold `cluster-admin` get Administrator. Flags select another IdP/realm (`--idp`, `--ocp-idp`), another permission (`--cluster-role`, `--namespace-role`, `--ocp-group`, `--rule`) and other roles (`--role`). It deploys a small OpenShift-RBAC attribute provider in the instance namespace for this. `--check-user=<name>` shows how a user would be evaluated, `--status` lists the provider and dynamic groups, and `--uninstall` removes the provider.

Pull secrets: `set_default_pull_secret.sh` and `set_namespace_pull_secret.sh`. Software Hub checks: `get_instance_addon_list.sh` and `wxo-prereq-check.sh`.

---

## Managing several clusters

By default this repo works on one cluster at a time: one `configs/` folder, one `~/cpd-cli/work`, one `olm-utils-play-v4` container and one `~/.kube/config`. Multi-cluster management gives each cluster its own copy of those, so the same scripts can run against several clusters without overwriting each other's configs, CASE files or instance details. It is off by default, and with it off and no cluster folders nothing changes.

With it on, every run picks a cluster first and takes its paths from that cluster's name. A name is one you give, or else the label after `api.` in `OCP_URL` (`https://api.itz-r0247p.example.com:6443` becomes `itz-r0247p`).

| What                                                              | Flat layout                 | Cluster folder                                  |
| ----------------------------------------------------------------- | --------------------------- | ----------------------------------------------- |
| Product configs and instance details                              | `configs/<product>_config/` | `configs/clusters/<name>/<product>_config/`     |
| Service-instance payloads                                         | `service_instances/`        | `configs/clusters/<name>/service_instances/`    |
| CASE files, install state, Ansible logs                           | `~/cpd-cli/work`            | `~/cpd-cli/clusters/<name>/work`                |
| olm-utils container                                               | `olm-utils-play-v4`         | `olm-utils-play-v4-<name>`                      |
| `oc` session                                                      | `~/.kube/config`            | `configs/clusters/<name>/.home/.kube/config`    |
| `cpd-cli` profiles                                                | `~/.cpd-cli/config`         | `configs/clusters/<name>/.home/.cpd-cli/config` |
| `cpd-cli`, Concert, Mission Control, Kubecost and OADP workspaces | Repo root                   | Inside `configs/clusters/<name>/`               |

A plain terminal keeps using `~/.kube/config`, so its `oc` may point somewhere else. Run `source s_env.sh` (or `source s_env.sh --target-cluster NAME`) to load one cluster's variables and `oc` session in that terminal. That terminal then stays on that cluster, and scripts started from it do too. Two terminals can work on two clusters at the same time.

### One-way per cluster

Giving a cluster its own folder is the preferred setup, but it cannot be undone for that cluster. Once `configs/clusters/<name>/` exists (its `.cluster` marker says `DELINEATED="true"`), that cluster stays in its folder for good. No command moves it back to the flat `configs/<product>_config/` layout, so old and new configs for one cluster never exist side by side.

The switch, `MULTI_CLUSTER_MANAGEMENT`, can still be turned on and off. It only sets the default for new clusters and for runs that name no cluster:

- **Switch on**: every run picks a cluster as described below.
- **Switch off**: a run that names no cluster uses the flat layout as before. A run that names a cluster with a folder (`--target-cluster NAME`, `--target-clusters a,b`, `--all-clusters` for every registered one, or `MCM_CLUSTER=NAME`) still gets that cluster's folder, container, `oc` session and idle rule. Naming a cluster without a folder, or a removed (retired) one, is an error.
- **One config per cluster**: a flat config whose `OCP_URL` belongs to a cluster with a folder is refused, and the message names that folder. Run with `--target-cluster NAME` instead, and move an old flat copy to `configs/old_configs/`.

The notebooks and config generators warn when they are about to create a new cluster folder, because of this. Generators only warn; they never prompt.

### Turning it on

```bash
cd src/utilities/multi_cluster_management_utils
./multi_cluster.sh on                                                   # offers to migrate existing configs
./multi_cluster.sh add itz-a --url https://api.itz-a.example.com:6443 --use
./multi_cluster.sh status
```

The notebooks do the same from the "Manage multiple clusters" checkbox, whose default follows the switch. When ticked, the config is saved into that cluster's folder and the cluster is registered. If the cluster already has a folder, the box is shown ticked and locked with a note, and the config always goes to that folder. Creating a new folder shows the one-way warning first.

Other commands: `on [--migrate | --no-migrate]`, `off`, `list`, `use NAME`, `targets a,b,c | --clear`, `apply-to-all true|false`, `add [NAME] [--url URL] [--copy-from CLUSTER] [--use]`, `rename OLD NEW`, `remove NAME [--purge]` and `containers status | start NAME | stop NAME | stop-all`.

- `off` turns the default off and stops idle cluster containers. Cluster folders stay as they are, and you can still target those clusters by name.
- `remove NAME` unregisters a cluster and removes its containers. Its folder stays and the cluster stays one-way: it is marked retired, cannot be targeted, and is not added back when the state file is rebuilt. `add NAME` registers it again.
- `remove NAME --purge` also deletes the folder, after you type the cluster name. Nothing of that cluster remains.
- `off`, `rename` and `remove` are refused while a run holds that cluster.

### The state file

`configs/multi_cluster_management.sh` is generated on first use and gitignored. `multi_cluster.sh` and the notebooks update it, and you can edit it by hand as long as the lines stay `export KEY="value"`. If it is deleted it comes back with the switch off and the registered clusters rebuilt from their folders. Retired clusters (see `remove`) stay unregistered.

| Key                                  | Meaning                                                                                                                                |
| ------------------------------------ | -------------------------------------------------------------------------------------------------------------------------------------- |
| `MULTI_CLUSTER_MANAGEMENT`           | `true` or `false` (default). The default for new clusters and for runs that name no cluster; clusters with a folder keep it either way |
| `MCM_CLUSTERS`                       | Registered clusters, the ones you can target, space separated                                                                          |
| `MCM_CURRENT_CLUSTER`                | The cluster commands run on by default (switch on only)                                                                                |
| `APPLY_TO_ALL`                       | `true` runs each command on every registered cluster (default `false`; switch on only)                                                 |
| `MCM_TARGET_CLUSTERS`                | A specific list; beats `APPLY_TO_ALL` when set (switch on only)                                                                        |
| `MCM_STOP_INACTIVE_CONTAINERS`       | Stop idle containers of clusters no longer targeted (default `true`)                                                                   |
| `MCM_CONTAINER_IDLE_TIMEOUT_MINUTES` | Stop a container after this long with no commands (default `120`, `0` never)                                                           |
| `MCM_STOP_IDLE_PODMAN_VM`            | Also shut down the podman VM once nothing at all is running (default `true`)                                                           |

### Choosing which clusters a command runs on

Scripts that load `env_bootstrap.sh` (the numbered install steps and most utilities) take `--target-cluster NAME`, `--target-clusters a,b` or `--all-clusters`. `source s_env.sh` and the config generators take `--target-cluster NAME` only. Scripts that do not load it do not take these flags: `multi_cluster.sh`, `migrate_to_multi_cluster.sh`, the Secrets Manager utilities (use `MCM_CLUSTER=NAME` or `--prefix`), and a few helpers such as `scripts/0.0_make_executable.sh`. With the switch off the flags still work for registered clusters that have a folder, and are an error for any other name. A config generator given `--target-cluster` writes to that cluster's folder and registers it, which makes that cluster one-way even with the switch off; it prints the warning when the folder is new.

The most specific setting wins:

1. Those flags
2. `MCM_CLUSTER` in the environment (set by `source s_env.sh`)
3. `MCM_TARGET_CLUSTERS`
4. `APPLY_TO_ALL="true"`
5. `MCM_CURRENT_CLUSTER`
6. The only registered cluster
7. `OCP_URL` in the environment, if its derived name is registered

If none of these picks a cluster, the script stops and lists the registered ones. With the switch off only 1 and 2 count; without them the run uses the flat layout.

With more than one target, the script runs once per cluster, one at a time (an install that runs in the cluster can add `--parallel` to launch each one without waiting, see [In-cluster runs with multi-cluster management](#in-cluster-runs-with-multi-cluster-management)). An install chain whose install would run on this machine on more than one target asks a few questions first, see [Installs on this machine](#installs-on-this-machine-in-a-multi-cluster-run). If one cluster fails the rest still run, a table of results prints at the end and the exit code is non-zero. A cluster with no config for that product is reported as skipped. Scripts with uninstall, reinstall, delete, remove, prune, force, clean, refresh or restore in the file name ask you to type a confirmation first. With no terminal (cron, a pipe) they refuse unless given `--yes-all-clusters`. At a terminal the prompt always appears. TUIs and config generators work on one cluster only and refuse several targets.

### Containers and the 2-hour idle rule

Every cluster has its own olm-utils container, all on the one podman VM. These rules apply whenever a run is on a cluster folder, whatever the switch says. With the switch off, the flat `olm-utils-play-v4` container is left alone. A cluster container runs only while its cluster is targeted:

- It starts when a script actually runs on that cluster, not when the cluster is selected.
- When a cluster stops being targeted, its container is stopped once it is idle. A busy one is left running with a notice.
- A targeted container also stops after 2 hours with no commands sent in and nothing running in it.
- When the last container has stopped and podman runs nothing else (a local registry or a Concert runner counts), the VM shuts down too. The next script starts it again.

A container that was stopped comes back by itself on the next script that needs it. `./multi_cluster.sh containers status` shows each container, whether it is targeted and how long until it stops, and then the in-cluster runs launched from this machine. Those runs never keep a container or the VM awake. Only the repo's own olm-utils and Control Center containers are ever touched.

### Migrating an existing setup

`src/utilities/multi_cluster_management_utils/migrate_to_multi_cluster.sh` moves a single-cluster setup into cluster folders. Start with `--dry-run`, which changes nothing and prints what would move where.

It reads `OCP_URL` from each `configs/*_config`, so products pointing at different clusters are split apart. It refuses to run while a job is active. It backs up configs to `configs/old_configs/pre_multi_cluster_<timestamp>/`, moves `~/cpd-cli/work` into place, and copies the matching `~/.kube/config` context for each cluster without changing that file. It removes the old `olm-utils-play-v4` container, and the Control Center container if its work folder moved; the next `cpd-cli manage` recreates them under the new name. `~/.cpd-cli/config` is copied, not moved. Then it turns the mode on.

Useful flags: `--yes`, `--name NAME`, `--map KEY=CLUSTER` (a product folder, a file in `configs/openshift_config`, or an item listed in `--help`), `--mirror-state-to REGISTRY_ROOT`.

A finished migration is final: the clusters it created are one-way, like any other cluster folder. `--rollback` only recovers a migration that stopped part way, using its journal. After a finished one it refuses and points at the backup in `configs/old_configs/pre_multi_cluster_<timestamp>/`.

### Install types

Each cluster has its own entitled, private registry or local (air-gapped) install, because the settings that decide it live in that cluster's product configs (`CPD_IMAGE_SOURCE`, `CONCERT_IMAGE_SOURCE`, `registry_overrides.sh` and so on). A run across several clusters can mix them.

Mirror state describes what is in one registry, so it is shared by the clusters that use that registry: `registry_mirror_workspace/registries/<destination>/`. Clusters with a different `MIRROR_REGISTRY_ROOT` get a different folder automatically. `MIRROR_WORKSPACE_SCOPE="cluster"` in `registry_mirror_vars.sh` gives one cluster its own. An entitled cluster has no mirror config, so mirror scripts report it as skipped.

### What stays shared

- The `cpd-cli` binary, plugins and licenses in `~/cpd-cli`
- Podman images, the one podman VM and any local registry
- Mirror tools (`registry_mirror_workspace/tools/`) and mirror state per destination registry
- The scale-config cache and `configs/old_configs/`
- `confluent login --save` and the watsonx Orchestrate ADK's environment list, which are kept per user. The default ADK environment name includes the cluster (`cpd-onprem-<name>`), so two clusters do not replace each other's entry

The IBM Cloud Secrets Manager utilities name their default bundle per cluster (`cpd-config-<name>`) for the same reason, and with the mode on a restore reads only that exact bundle. `--prefix` is used exactly as given. They take no target flags: pick the cluster with `MCM_CLUSTER=NAME`.

---

## Confluent Platform

Config lives in `configs/confluent_platform_config/confluent_vars.sh`. Create it in one of two ways:

- **Notebook** - `marimo run confluent_platform_vars_generation.py`: pick the cluster login, t-shirt size, storage classes, security options and components (optionally the Flink add-on), then **Save to the folder shown above** (`./configs/confluent_platform_config/` unless you manage several clusters). An existing `confluent_vars.sh` is copied to `confluent_vars.sh.bak` first.
- **Templating script** - `./scripts/install_confluent_platform/0_confluent_prepare_template_config.sh --size small` (plus `install_confluent_platform_flink_addon/0_flink_prepare_template_config.sh` for Flink).

The two are compatible: re-running the `0_*` scripts on a notebook-generated file only rewrites the managed sizing blocks.

Then run the full install:

```bash
./scripts/install_confluent_platform/full_installprocess-confluent_platform.sh
```

It runs `1.0` prep → `1.1` install → `1.2` status → `1.3` instance details (it does not run step `0`). If `confluent_vars.sh` holds the Flink settings, the Flink add-on's full install follows automatically; set `DO_FLINK_ADDON=false` to skip it. Each step can be toggled the same way (`DO_CONFLUENT_PREP=false`, …), or run the numbered `1.x_*.sh` scripts one at a time instead.

Auth, connectors, external access and uninstall live under `utility_scripts_confluent_platform/`. `x.0_confluent_uninstall.sh` also removes the Flink add-on first when its settings are present (`DO_FLINK_UNINSTALL=false` to keep it), carrying over the same data policy; `x.1_confluent_reinstall.sh` rebuilds the platform only and leaves Flink in place. `source scripts/install_confluent_platform/confluent_cli_login.sh` installs the `confluent` CLI if needed and logs it in to the deployed cluster. `x.5_confluent_add_cert_to_vault.sh` publishes the Kafka CA certificates found on the cluster (external listener, and in-cluster for `SASL_SSL`) to the Software Hub internal vault as `certificate` secrets shared with the *All Users* group, so CPD services can pick them when connecting to Kafka; it reads the Software Hub login from `configs/cp4d_config/cpd_instance_details.sh` and is safe to re-run after a certificate rotation. `x.5_confluent_add_cert_to_platform_trust.sh` instead makes Software Hub trust the same CAs platform-wide: it merges them into the shared `cpd-custom-ca-certs` secret of `PROJECT_CPD_INST_OPERANDS` (other keys are kept), rebuilds the platform bundle with `cpd-cli manage gen-platform-ca-certs --apply=false`, sets `update_ca_certs` on the watsonx.data CR and checks the CA in the `ibm-lh-lakehouse-mds-rest` truststore, so the watsonx.data *Apache Kafka* component needs no uploaded certificate. It needs the Software Hub configuration admission controller (3.3.2) and reads `configs/cp4d_config/cpd_vars.sh`; `--remove` takes the CAs out again, `--apply-all` also restarts every workload labelled `cpd-platform-ca-certs=true`. The watsonx.data *Confluent* tile (Tableflow Iceberg REST catalog) is Confluent Cloud only and is not served by Confluent Platform. For Flink (install steps, auth, sample job, Kafka connection), see [install_confluent_platform_flink_addon/README.md](scripts/install_confluent_platform/install_confluent_platform_flink_addon/README.md).

For Iceberg ingestion into a watsonx.data catalog backed by COS, see [connector_configs/README.md](scripts/install_confluent_platform/connector_configs/README.md). Set `DO_ICEBERG_WATSONX_SETUP=true` to run the optional integration setup after the standard Confluent install, or run `x.6_confluent_setup_iceberg_watsonx.sh` separately later. It reuses the plugin and SID helpers, grants lakehouse Metastore Admin, and creates or updates the configured connector. Setup inputs and generated credentials stay in ignored local configuration; generic shell and uploadable Avro JSON examples are included. `--dry-run` reports the required work, and `--prepare-only` writes JSON for manual Control Center upload.

Kafka SASL mechanisms are set per listener: `CONFLUENT_SASL_MECHANISM` is the one the brokers and components use, `CONFLUENT_INTERNAL_KAFKA_SASL_MECHANISMS` lists what in-cluster clients may use, and `CONFLUENT_EXTERNAL_KAFKA_SASL_MECHANISMS` what the EXTERNAL listener accepts. StreamSets (watsonx.data) connects to the internal bootstrap with PLAIN only (SCRAM-SHA-512 failed there), so keep `PLAIN` in the internal list while it is used.

Each script loads only its own product's config, chosen from the folder it lives in (`install_cloud_pak_for_data/` and `src/utilities/` → `cpd`, `install_confluent_platform/` → `confluent`, `install_ibm_concert/` → `concert`, `install_datastax_mc_standalone/` → `datastax_mc`). Override per run with `--env-target <name|path|all>` or `ENV_TARGET=<name|path|all>`; `all` loads every config as before.

### Deploy mode: scripts or operator

`CONFLUENT_DEPLOY_MODE` in `confluent_vars.sh` chooses how the platform runs:

| Mode       | What runs it                                                                                                 |
| ---------- | ------------------------------------------------------------------------------------------------------------ |
| `scripts`  | The repo's own raw manifests (StatefulSet `broker`, Deployments). This is the original behaviour, unchanged. |
| `operator` | Confluent for Kubernetes (CFK) and, for Flink, cp-fko, both installed through OLM.                           |

- **Default.** The notebook and `0_confluent_prepare_template_config.sh` write `operator` into new files (`--deploy-mode scripts` for the other). **Unset or any other value also means operator.** To keep an existing scripts-mode install as it is, set `CONFLUENT_DEPLOY_MODE="scripts"` in its file. `utility_scripts_confluent_platform/x.9_confluent_set_deploy_mode.sh` reports the mode and can set it.
- **Guard.** Before any write, every operator-mode script stops with `[BLOCKED]` (exit 2) if the namespace still holds a scripts-mode install. `x.8_confluent_wipe_scripts_mode.sh` (`--keep-data` keeps the PVCs) removes that install. Changing modes is a fresh install.
- **Install.** The full installer runs an extra first step, `operators` (`operator/1.0o_confluent_operators.sh`). It installs or reuses CFK 3.4 per namespace (OwnNamespace) from `certified-operators`, with `Manual` InstallPlan approval. Upgrades go through `x.7_confluent_operator_upgrade.sh`. `--autoselect-latest` picks the newest compatible versions for a new install.
- **Air gap.** Mirror the operators with `private_registry_mirroring` 1.0 → 2.2 → 3.4 and `MIRROR_CONFLUENT_CONTENT` including `operators` (components `cfk-operator`, `flink-operator-olm`).
- **SASL** is CFK's native PLAIN. SCRAM (`CONFLUENT_OPERATOR_SASL_IMPL=scram`) uses Confluent's documented configuration overrides, which are outside Confluent Support.
- **TLS** comes from the repo (default) or from CFK (`--tls-source cfk`). The external listener always uses a repo-made certificate with the route SANs.
- **License.** Every CR uses the `confluent-license` secret. Without `CONFLUENT_LICENSE_KEY`, the platform runs on the 30-day trial.
- **Deleting data.** Deleting a CFK CR deletes its PVCs. So `x.0_confluent_uninstall.sh` first sets the PVs of Kafka, KRaft, ksqlDB and C3 to `Retain` and lists them; `--delete-data` skips that. `x.1` keeps those CRs and re-applies them.
- **Names.** Pods are `kafka-N` and the internal bootstrap is `kafka.<ns>.svc:9071`. Read endpoints from `confluent_instance_details.sh`, whose keys are unchanged.
- **Watching.** `x_confluent_cr_dashboard.sh` is a read-only CR dashboard.

The full guide covers sources, approval, the FlinkEnvironment removal steps, SCRAM links and the open checks: [docs/confluent-operator-mode.md](docs/confluent-operator-mode.md).

### Version presets

The defaults of both deploy modes (Confluent Platform, Control Center, CFK, cp-fko, CMF, the Flink charts,
cert-manager and every image) are set in one file: [`src/helpers/confluent_versions_master.yaml`](src/helpers/confluent_versions_master.yaml).
The notebook, the `0_*` config generators, the CFK renderer and the air-gap mirroring hooks all read it. Change a
value there and regenerate a config to pick it up; an existing `confluent_vars.sh` keeps its own values. To move
one config only, set these variables in it:

```bash
# Current preset (Confluent Platform 8.4.1)
export CONFLUENT_VERSION="8.4.1"
export CONFLUENT_C3_VERSION="2.7.1"
export FLINK_CMF_CHART_VERSION="2.5.1"
export FLINK_OPERATOR_CHART_VERSION="1.161.2"
export FLINK_APPLICATION_IMAGE="confluentinc/cp-flink:2.2.0-cp4"
export FLINK_SQL_IMAGE="confluentinc/cp-flink-sql:1.19-cmf2.5-cp1"
export FLINK_APPLICATION_VERSION="v2_2"
export FLINK_SQL_VERSION="v1_19"
```

---

## IBM Concert

Installs **IBM Concert 3.1.x** - Hub, Concert, Concert Data Apps and Concert Workflows (plus Secure Coder, VEIAS and the cross-product integration) - onto an existing OpenShift 4.18+ cluster with IBM's own installer (`bin/setup` from the [IBM/Concert GitHub releases](https://github.com/IBM/Concert/releases)). The scripts prepare everything around it and run it unmodified. Optionally they also install **Concert Optimize** (IBM Turbonomic) on the same cluster and attach it to the Hub.

Config lives in `configs/concert_config/concert_vars.sh`. Create it with the notebook:

```bash
marimo run ibm_concert_vars_generation.py
```

Pick the release, profile (`production` by default, `small`, or `custom` to choose the Hub/Concert scale levels and worker sizing yourself - a live estimate compares resource requests with the workers), product combination, image source (IBM registry, mirrored or air-gapped private registry), where IBM's installer runs, the Hub mode, and which data stores are external, then **Save to the folder shown above** (`./configs/concert_config/` unless you manage several clusters). Every Concert script loads only this file (`ENV_TARGET=concert`); for an interactive shell use `ENV_TARGET=concert source s_env.sh`.

Then run the full install:

```bash
./scripts/install_ibm_concert/0_x_full_quick_install_script/full_concert_installprocess.sh
```

| Step                               | What it does                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ---------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `0_initial_setup/0.1`              | Downloads the installer archive (SHA-256 recorded/verified) and a linux helm, extracts to `concert_workspace/<version>/`                                                                                                                                                                                                                                                                                                                                       |
| `0_initial_setup/0.2`              | Prepares the **runner**: IBM's installer reads the machine it runs on (`uname -m` - an Apple Silicon Mac would silently disable Concert buddy and the Workflows MCP server - plus bash 4 / GNU tools), so it runs as a **Job in the target cluster** by default (image built in-cluster). `CONCERT_RUNNER=container` (podman here) and `native` (Linux x86 bastion) are the alternatives                                                                       |
| `1_registry_access_and_mirroring/` | `1.0` optional global pull secret (shared, cpd-cli-free `src/utilities/redhat_openshift_utils/set_global_pull_secret.sh`), `1.1` mirror IBM's images with `oc image mirror` keeping IBM's `/cp/platform-hub` + `/cp/concert` layout (`--phase=save\|load` for air-gap), `1.2`/`1.3` mirror and apply the non-IBM operators/images the data stores and Istio need, `1.4` FaaS insecure-registry entry (only when FaaS is on)                                    |
| `2_prepare_cluster/`               | `2.0` preflight, `2.0.1` worker capacity vs the profile (changes MachineSets only with `CONCERT_AUTOSCALE_APPLY=true`), `2.1` projects, `2.2` Service Mesh 3 (CP4D script, reused) + IBM's Workflows Istio setup, `2.3*` provision the external data stores, `2.4` IBM's data store secrets                                                                                                                                                                    |
| `3_install_concert/`               | `3.0` renders `params.ini` from `concert_vars.sh`, `3.1` IBM preview (experimental, off), `3.2` runs IBM's installer (refuses if an external store's secret is missing), `3.3` status (`--wait`), `3.4` URLs → `concert_instance_details.sh`                                                                                                                                                                                                                   |
| `4_post_install/`                  | `4.0` rotate the admin password, `4.1` Keycloak users from `concert_users.txt` (or `--from-htpasswd`), `4.2` BYO TLS certificate, `4.3` remote Hub access keys / product registration, `4.5` scale Concert up/down (or on a schedule) with IBM's deployment scaler - no reinstall                                                                                                                                                                              |
| `5_install_optimize/`              | Only with **Concert Optimize** selected in the notebook. `5.1` the Turbonomic `t8c-operator`, pinned to the release IBM's version matrix pairs with the Hub (Hub 3.0.3 ↔ Turbonomic 8.21.2), `5.2` a plain Turbonomic, `5.3` its administrator and license through the REST API (`--license=<file>`), `5.4` Concert mode (IBM's platform-gateway CR) behind a reencrypt Route, `5.5` attach to the Hub with IBM's `manage-product.sh`, `5.6` status (`--wait`) |

Defaults and why:

- **External data stores**, provisioned into `ibm-concert-datastores`: PostgreSQL 16 (CloudNativePG, HA in production, with `pgvector`), S3 buckets (ODF Multicloud Object Gateway - reused if present), MySQL for Workflows, Redis for Data Apps, Neo4j when VEIAS is selected. IBM decides external vs built-in only by secrets that must exist **before** a product's first install, and the choice cannot be changed afterwards. Each store can be switched to IBM's built-in one or to an existing server in the notebook.
- **Workflows with Istio** (Service Mesh 3), FaaS off - IBM does not support both together.
- **Hub `auto`**: a local Hub, or a remote one when its URL and access key are set; `local` ignores remote settings.
- **Optimize off** by default. When selected, it runs in its own namespace (`turbonomic`) on the Concert cluster. It needs the cluster to pull from `icr.io/cpopen` (no mirrored/air-gapped mode yet), a Turbonomic license from Passport Advantage (`CONCERT_OPTIMIZE_LICENSE_FILE`), and IBM's minimum of 4 vCPU / 32 GB on top of Concert. Concert Observe (Instana) is not covered: it installs with `stanctl` onto its own Linux hosts.

`x_clean_or_debug_concert/` has status/debug helpers (`x_fetch_installer_logs.sh`, `x_runner_shell.sh`, `x_concert_mustgather.sh`, `x_delete_stuck_pods_concert.sh`, `x_restart_concert_components.sh`), `x_fix_workflows_integration_build.sh` (Workflows flows failing with `Cannot load module "<Integration>/..."`: repairs a stale integration build and workers with empty modules, then guards it with a worker startupProbe and a CronJob in `cpd-cluster-fixes`; step 3 runs it when Workflows is selected) and teardown (`x_uninstall_concert.sh`, `x_uninstall_optimize.sh` - keeps Turbonomic's volumes unless `--delete-namespace`, `x_uninstall_datastores.sh` - destroys all data).

---

## DataStax Mission Control (standalone)

Installs **DataStax Mission Control** (chart `oci://icr.io/mission-control-helm/mission-control`, 1.21.2 by default) onto OpenShift 4.8+ with Helm, following DataStax's [OpenShift guide](https://docs.datastax.com/en/mission-control/install/install-mc-openshift.html). It is independent of Cloud Pak for Data: it has its own config, cluster login and namespace, and never reads `cpd_vars.sh` at run time. CP4D's built-in DataStax service is handled separately, under `5_component_specific_scripts/wxd_datastax_hcd/`.

Create the config in `configs/datastax_mc_config/datastax_mc_vars.sh`:

```bash
# blank cluster login / entitlement key to fill in
./scripts/install_datastax_mc_standalone/0_initial_setup/0.0_generate_datastax_mc_config.sh --empty
# or copy OCP_URL, the login, IBM_ENTITLEMENT_KEY and STG_CLASS_BLOCK from a CP4D config
./scripts/install_datastax_mc_standalone/0_initial_setup/0.0_generate_datastax_mc_config.sh --from-cpd [path/to/cpd_vars.sh]
```

Both generate a random admin password and MinIO credentials. `--force` replaces an existing file (a timestamped `.bak` is kept); `--plane data`, `--namespace` and `--admin-email` preset those values. The Helm release is always `mission-control`: DataStax's OpenShift values hard-code service names for it. Review the file afterwards. Then run the full install:

```bash
./scripts/install_datastax_mc_standalone/0_x_full_quick_install_script/full_datastax_mc_installprocess.sh
```

| Step                            | What it does                                                                                                                                                                                                                                                                                                                                                                                                                                                                            |
| ------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `0_initial_setup/0.1`           | Uses `helm` from PATH when it is 3.14 - 3.18 (DataStax's supported range), otherwise downloads `MC_HELM_VERSION` (checksum verified) into `datastax_mc_workspace/tools/`                                                                                                                                                                                                                                                                                                                |
| `1_prepare_cluster/1.0`         | cert-manager Operator for Red Hat OpenShift (the CP4D `1.0` script, reused), a ≥ 1.18.5 version check, and `--enable-certificate-owner-ref` on `CertManager/cluster` so deleted Certificates take their secrets with them                                                                                                                                                                                                                                                               |
| `1.1`                           | Read-only preflight: OpenShift version, Helm, chart reachable, entitlement key, cert-manager, `openshift-dns/dns-default`, storage class, platform nodes, plane-specific settings                                                                                                                                                                                                                                                                                                       |
| `1.2`                           | Namespace, `<release>-registry` pull secret (`cp` + entitlement key), and the key in the cluster-wide pull secret (shared `set_global_pull_secret.sh`). The global secret is needed because the OpenShift values turn off Mission Control's pull secret copying into project namespaces                                                                                                                                                                                                 |
| `1.3`                           | Labels nodes `mission-control.datastax.com/role=platform`, which every component is pinned to (`MC_PLATFORM_NODES`: `all-workers`, `existing` or a node list)                                                                                                                                                                                                                                                                                                                           |
| `1.4`                           | SCCs by `MC_SCC_MODE`: `nonroot-v2` (default), `restricted-v2` or `custom` (DataStax's example SCC)                                                                                                                                                                                                                                                                                                                                                                                     |
| `2_install_mission_control/2.0` | Renders the Helm values: DataStax's OpenShift file for the plane with its tokens filled in, then this repo's overrides, then the restricted-v2 layer, then `MC_EXTRA_VALUES_FILES`                                                                                                                                                                                                                                                                                                      |
| `2.1`                           | Object storage secret, a server-side dry run of every rendered object (a rejected manifest stops here, before Helm leaves a half-installed failed release), then `helm upgrade --install` (install and upgrade are the same command; extra args go to helm, e.g. `--dry-run=server`)                                                                                                                                                                                                    |
| `2.2` / `2.3` / `2.4`           | Passthrough Route to the UI, status (`--wait`), and `datastax_mc_instance_details.sh` with `DATASTAX_MC_URL` / `_USERNAME` / `_PASSWORD`                                                                                                                                                                                                                                                                                                                                                |
| `3_post_install/3.1`            | **Run after creating a project (UI or `--create SLUG`), before creating its first database cluster.** Lets the project's service accounts use `nonroot-v2` (HCD/DSE pods run as UID 999, and Mission Control's operators cannot grant SCCs) and copies the pull secret in. `--remove SLUG` undoes it                                                                                                                                                                                    |
| `3.2`                           | **Data API** (HTTP/JSON, for astrapy and other Data API clients) for a datacenter: a `DataApi` resource, an edge Route, keyspaces (`--keyspace`, default `default_keyspace`), and `datastax_mc_dataapi_instance_details.sh` with the same `DATASTAX_HCD_*` names as the CP4D scripts, plus a ready-made `DATASTAX_HCD_TOKEN`. `--remove` deletes it                                                                                                                                     |
| `3.3`                           | **CQL gateway** for drivers outside the cluster: a `CqlConnectivity` in Ingress mode under the cluster's apps domain (passthrough Routes, routed by TLS SNI, so no extra DNS), plus its **Secure Connect Bundle** in `configs/datastax_mc_config/scb/` and `datastax_mc_cql_instance_details.sh`. Drivers use the bundle with local DC `dc1` (the gateway's own); apps inside OpenShift can skip the gateway and use the in-cluster contact point it also writes. `--remove` deletes it |
| `3_post_install/3.0`            | Optional NetworkPolicy for project namespaces: internode ports 7000/7001 only from database pods (plus `--allow-cidr` for other clusters). DataStax requires this on shared clusters                                                                                                                                                                                                                                                                                                    |

Choices worth knowing:

- **Observability storage** (`MC_OBSERVABILITY_STORE`): `minio` (default) runs the chart's in-cluster MinIO for Loki and Mimir. `s3` uses any S3-compatible endpoint (`MC_S3_*`; leave `MC_S3_ENDPOINT` empty for AWS), and the buckets must already exist. DataStax's control plane file assumes AWS S3.
- **Where DataStax's OpenShift file doesn't match chart 1.21.2**, the overrides correct it (details in `2.0_render_values.sh`):
  - Loki schema: boltdb-shipper v11 becomes the chart's tsdb v13.
  - Loki affinities: the file writes them as strings, which the API rejects; they are re-set as maps.
  - Object storage credentials: they now reach every Mimir and Loki component through `global.extraEnvFrom`.
  - Dex: its HTTPS issuer and TLS volume are restored.
- **SCCs**: the 1.4 grant matters most for Loki. The chart's own SCC binding names a `loki` service account, but Loki runs as `mission-control-loki`. Chart 1.21.2 also grants `anyuid` (SCC priority 10) to its other service accounts, and that outranks `restricted-v2` and the custom SCC. So with those modes, most pods are likely still admitted under `anyuid`; `2.3` lists the SCC each pod actually got. `restricted-v2` renders DataStax's null-UID overrides for the operators, UI, Dex and the Vector aggregator. Loki, Mimir, MinIO and kube-state-metrics pin their UIDs regardless and keep `nonroot-v2`.
- **Data plane** (`MC_PLANE=data`): set `MC_VECTOR_AGGREGATOR_URL` to the control plane's aggregator.
- **Login**: `MC_ADMIN_EMAIL` with `MC_ADMIN_PASSWORD` (a Dex static password, bcrypt-hashed at render time with `htpasswd`, or the python `bcrypt` module as a fallback).

Interactive shell: `source s_env.sh datastax_mc`. Teardown: `x_clean_or_debug_datastax_mc/x_uninstall_mission_control.sh`. It refuses while `MissionControlCluster` resources exist (`--force` overrides) and deletes PVCs unless `--keep-pvcs`. Use `--delete-namespace`, `--delete-crds` (only `clusterconfigs.datastax.com`, as DataStax does) and `--unlabel-nodes` to go further.

---

## Private registry mirroring

Mirrors what the installs above pull - images, OLM operator catalogs, Helm charts and plain files - into a private registry, and then points the cluster and the installs at it. It follows IBM Software Hub 5.4's [private registry flow](https://www.ibm.com/docs/en/software-hub/5.4.x?topic=registry-mirroring-images-directly-private-container) (`cpd-cli manage mirror-images`, olm-utils from the private registry, IDMS/ITMS) and reuses each product's own mirroring where it has one (Concert's `1.1`). Two kinds of registry are supported, as two image sources next to `entitled`:

- **`private`**: a cloud or remote registry such as `private.de.icr.io/<namespace>`. The install workstation stays online. Pushing from outside IBM Cloud goes through the public endpoint (`de.icr.io`) while the cluster pulls from `private.`; `MIRROR_REGISTRY_PUSH_FROM=cloud` pushes straight to where the cluster pulls.
- **`local`**: a registry inside a disconnected network (device, bastion, on-prem host). `0.3_local_registry.sh up` can run one on this machine (`registry:2` under podman with its own CA, or Red Hat's mirror-registry on a RHEL x86 bastion). Content goes there either directly (one machine sees both sides) or through a **stop-over**: `--phase=save` writes a bundle on the internet side, the bundle is carried across, and `--phase=load` pushes it on the inside. The inside workstation is assumed to be Linux; macOS works too (`oc-mirror` then runs in a UBI container).

`auto` decides between the two from the registry host; `0.1_detect_registry.sh` shows why.

Every install gets its own path under the registry root (`<root>/cpd`, `<root>/confluent`, `<root>/datastax-mc`, `<root>/concert`), with images keeping their source layout below it. Operator catalogs and anything declared shared (`MIRROR_SHARED_DECLARE`, e.g. UBI base images) go to `<root>/shared`.

Config lives in `configs/registry_mirror_config/registry_mirror_vars.sh` (loaded only by this track, `ENV_TARGET=registry_mirror`). Create it, copying the selections and registry settings from the installs' own configs:

```bash
./scripts/private_registry_mirroring/0_initial_setup/0.0_generate_mirror_config.sh --prefill-from-installs
```

**Nothing is mirrored until** `MIRROR_INSTALLS` and each install's `MIRROR_<ID>_COMPONENTS` / `_CONTENT` are filled in. Re-running the generator keeps your values (a `.bak` is kept) and adds new settings; `--installs cpd,shared` limits the sections. The Red Hat pull secret goes in `configs/registry_mirror_config/redhat-pull-secret.json`. Then run the track:

```bash
# one machine reaches the internet and the registry
./scripts/private_registry_mirroring/0_x_full_quick_mirror_script/full_registry_mirror_process.sh
# stop-over: internet side, then inside the disconnected network
./scripts/private_registry_mirroring/0_x_full_quick_mirror_script/full_registry_mirror_process.sh --phase=save
./scripts/private_registry_mirroring/0_x_full_quick_mirror_script/full_registry_mirror_process.sh --phase=load
```

`--dry-run` maps and shows the cluster changes without mirroring or changing anything; `--no-cluster` stops after segment 2; `--cluster-only` runs only segment 3. Skip steps with `DO_<STEP>=false` (listed at the top of the wrapper). Without `--phase`, the phase is `MIRROR_PHASE`, or detected from what is reachable.

| Step                        | What it does                                                                                                                                                                                                                                            |
| --------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `0_initial_setup/0.0`       | Writes the config: the base template plus one section per install (`installs/<id>.sh.j2`). Prefilling asks each install's hook for its components, entitlement key and, where set, registry                                                             |
| `0.1`                       | Classifies the registry root (`local` / `private`), probes it with the push credentials, and with `--write` stores the result in the config                                                                                                             |
| `0.2`                       | Checks the workstation tools and fetches `oc-mirror` (Linux-only: on macOS it runs in a container on the podman VM). `--for-inside` stages the inside workstation's tools (oc, oc-mirror, helm, cpd-cli, Python wheels) into the bundle                 |
| `0.3`                       | Local registry on this machine: `up`, `status`, `trust` (adds its CA to this machine), `down`, `export`/`import`, `rm --yes`                                                                                                                            |
| `1_map_content/1.0`         | Builds the inventory from every selected install's `map` hook: per-path `targets.tsv` / `charts.tsv` / `files.tsv`, the operator `ImageSetConfiguration`, and `inventory/report.txt`. Stops on target collisions and reserved paths                     |
| `1.1` / `1.2`               | Checks that every source is reachable with the credentials (sorting failures into auth / missing / TLS / network); estimates the size (`--with-operators`, `--with-cpd`)                                                                                |
| `1.3`                       | Lists the images a running reference cluster actually uses, to compare with the inventory                                                                                                                                                               |
| `2_download_and_mirror/2.0` | Each product's own mirroring: `cpd-cli manage` (CASE download, `mirror-images` or save/load through IBM's stop-over registry, olm-utils into the registry) and Concert's `1.1`                                                                          |
| `2.1`                       | All other images with `oc image mirror`, keeping manifest lists so digest references stay valid. `--path` mirrors one path only                                                                                                                         |
| `2.2`                       | Operator catalogs with `oc-mirror` v2 (channel heads) into `<root>/shared`, with the generated IDMS/ITMS/CatalogSources kept for segment 3                                                                                                              |
| `2.3` / `2.4`               | Helm charts (OCI) and files; then checks that everything in the inventory is in the registry                                                                                                                                                            |
| `2.5` / `2.6`               | Stop-over only: builds the transfer bundle (the saved content, mapping, tools, the repository and the config **with secrets blanked**; `--include-configs` adds `configs/`), and verifies and restores it on the inside (`--quick` skips the checksums) |
| `3_configure_cluster/3.0`   | Read-only preflight: OpenShift ≥ 4.13, no ImageContentSourcePolicy left, managed platforms, existing mirror sets, CA and pull secret, the registry reachable from a node, and (local) Subscriptions whose package is not in the mirrored catalogs       |
| `3.1` / `3.2`               | Pull credentials in the global pull secret (`--with-icr` keeps cp.icr.io too); the registry CA in the cluster's `additionalTrustedCA`                                                                                                                   |
| `3.3` / `3.4`               | One IDMS/ITMS for the track (`--prune` removes rules that dropped out), then the CatalogSources/ClusterCatalog. `3.2` - `3.4` wait for the MachineConfigPools to finish rolling                                                                         |
| `3.5`                       | Points each install at the registry by writing `configs/<install>_config/registry_overrides.sh`, which is sourced right after that install's `*_vars.sh`. Your generated configs are never edited. `--dry-run` shows the files, `--only <id>` limits it |
| `3.6`                       | On a worker, pulls one image per path **by its source name**, which only works when the mirror set, pull secret and CA trust work together (`--all` for every image); then each install's `verify-cluster` check                                        |

Choices worth knowing:

- **How each install is redirected** (`3.5`): CP4D gets `PRIVATE_REGISTRY_*`, `CPD_IMAGE_SOURCE` and an olm-utils image from the registry (`<root>/cpd/cpopen/cpd/olm-utils-v4:<version>.<patch>` when that tag is there, else `:<version>`; plus `.<arch>` only when an arch is specified in `MIRROR_CPD_ARCH` or in `OLM_UTILS_IMAGE`), and IBM's `cpd-cli` flow continues from there. DataStax MC gets `MC_IMAGE_SOURCE`, the chart from the registry and `mc-values-registry.yaml` (every chart image, including Mimir's MinIO). Confluent gets the chart refs and image registry; Flink the OCI chart refs (`FLINK_CHART_SOURCE=oci`). Concert gets its mirrored-mode settings, and its own `1.2`/`1.3` step aside because the shared path covers them.
- **The CP4D wrapper** runs segment 3 (`--cluster-only`) before the install when `CPD_IMAGE_SOURCE` is not `entitled` and the mirror config exists (`DO_REGISTRY_CLUSTER_CONFIG=auto`; `true`/`false` force it). Mirroring itself (segments 0 - 2) is not part of the install wrapper.
- **The CP4D notebook** has a third image source, *Local Private Registry (air-gapped)*, and warns when the registry host looks like the other kind.
- **Overrides on and off**: `PREG_SKIP_REGISTRY_OVERRIDES=1` loads the configs without `registry_overrides.sh`. `x_remove_mirror_config.sh` removes the track's cluster resources (`--include-ibm` also IBM's `cloud-pak-for-data-mirror`, `--overrides` the override files).
- **DataStax database servers**: `MIRROR_DATASTAX_MC_HCD_VERSIONS` lists the HCD versions to mirror. Left empty, mapping takes the newest `MIRROR_DATASTAX_MC_HCD_LATEST` (default 3) tagged in `cp.icr.io/cp/ibm-ds-mission-control/hcd`. DSE images are mirrored only for versions listed in `MIRROR_DATASTAX_MC_DSE_VERSIONS`.
- **CP4D images outside the CASE packages** (content `extra-images`), by component: Databand Postgres (`ibm-databand`); StreamSets engine + stage-libs images (`streamsets`, `ibm-streamsets-sdi`, or `watsonx_dataintegration` with `enableRealtimeStreaming: true` in the install options); extra HCD versions for watsonx.data (`watsonx_data_premium`, `datastax_mc` - the CASE ships one). Versions come from `MIRROR_CPD_STREAMSETS_VERSIONS` / `MIRROR_CPD_HCD_VERSIONS`, or else the newest `*_LATEST` (default 3) in the registry. The watsonx Orchestrate ADK proxy pulls at run time and is not covered.
- **OpenShift release images** are not mirrored; the cluster is assumed to exist.

`x_clean_or_debug_registry/` lists what is in the registry per path (`x_list_registry_content.sh`) and deletes content that dropped out of the inventory (`x_prune_registry_paths.sh`, `--all` deletes a whole path; asks first unless `--yes`).

**CP4D patch updates** (`4_update_cpd_patch/`): move `<root>/cpd` to another Software Hub patch of the same release (for example patch 7 → 8) and copy only what that patch changed. Images, CASE packages and olm-utils are handled; operators and extra images stay with segments 1 and 2. Set `PATCH_ID` in `cpd_vars.sh` (or pass `--to N`), then:

```bash
./scripts/private_registry_mirroring/4_update_cpd_patch/4.x_full_cpd_patch_update.sh              # plan, copy, verify, record
./scripts/private_registry_mirroring/4_update_cpd_patch/4.x_full_cpd_patch_update.sh --plan-only  # just show what would be copied
# stop-over: --phase=save outside (writes a patch bundle), --phase=load inside
```

| Step  | What it does                                                                                                                                                                                                                                                                                                                                                                                                                                                                                                    |
| ----- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `4.0` | `case-download` for the target patch, then `mirror-images` writing only the mapping files. Each mapping line not already recorded for the current patch is probed in the registry by digest (16 at a time), so no `list-images`. Writes `cpd/patches/<release>-p<to>/report.txt`: which components changed, and what is new or a moved tag. `--estimate` adds the delta size. With `--phase=save` the delta is computed against the last save, or once against the mapping generated from the old patch's CASEs |
| `4.1` | Copies only the delta, running `oc image mirror` on several CASEs in parallel (manifest lists are kept, so digests don't change): to the registry, into a patch bundle (`save`, which also holds the new CASE versions and the patch metadata), or from the bundle (`load`, which also restores the CASEs into cpd-cli's work dir)                                                                                                                                                                              |
| `4.2` | Verifies the delta by digest (`--full`: every image of the patch), adds the version tags, records the patch (`patches/current`, `history.log`), and moves `native.jsonl`/`inventory.json` to it. It then runs `3.5 --only cpd`, which recreates cpd-cli's container (`--no-tap` skips this)                                                                                                                                                                                                                     |
| `4.3` | Lists the recorded and planned patches and the history                                                                                                                                                                                                                                                                                                                                                                                                                                                          |

**Version tags** keep every patch you have mirrored complete in the registry:

- **Moved tags** are tags that a patch points at a new digest. The old digest is kept as `<tag>-p<old>` and the new one as `<tag>-p<new>`.
- **olm-utils** gets IBM's `<release>.<patch>[.<arch>]` tags. When the registry has the tag for `PATCH_ID`, `3.5` pins `OLM_UTILS_IMAGE` to it, so a `PATCH_ID` the registry was never updated to fails to pull instead of quietly running the previous patch's olm-utils. `2.0` adds that tag too.
- **Other images** already have versioned tags and digests, so both patches stay installable. Nothing is pruned.

**Adding a product**: copy the `_template` files (`0_initial_setup/installs/_template.{conf,sh.j2,sh}`, and `_template.sh` in segments 1 - 3) to `<id>.*`. The `.conf` holds its metadata (config target, default registry path, content kinds). The hooks are called with a verb: `components`/`prefill` (0), `map` (1, required; emits inventory lines), `download`/`verify-registry` (2, only for product-specific mirroring) and `cluster`/`tap`/`verify-cluster` (3). The numbered scripts loop over `MIRROR_INSTALLS` and need no change.

## Installation mode variants and image registry options

Step-by-step guides for each mode: [docs/guides/](docs/guides/README.md). A `*` means there is a note under the table.

### Installation mode variants

| Install                                     | From this machine | In the cluster (`INSTALL_RUN_MODE=cluster`) |
| ------------------------------------------- | :---------------: | :-----------------------------------------: |
| Software Hub / Cloud Pak for Data           |         ✅         |                     ✅\*                     |
| Software Hub Control Center (sub-install)   |         ✅         |                     ✅\*                     |
| Confluent Platform and the Flink add-on     |         ✅         |                      ❌                      |
| DataStax Mission Control (standalone)       |         ✅         |                      ❌                      |
| IBM Concert                                 |        ✅\*        |                      ❌                      |
| Kubecost (`src/utilities/kubecost_utils/`)  |         ✅         |                      ❌                      |
| Private registry mirroring, `x_*` utilities |         ✅         |                      ❌                      |

- **Software Hub / Cloud Pak for Data**: in the cluster with entitled images only (`CPD_IMAGE_SOURCE=entitled`), and only the full chain and steps `2.0`, `2.2`, `3.1` and `4.0`. One install of each type runs on a cluster at a time.
- **Control Center**: needs entitled images in the cluster too, and runs in a sidecar of the runner pod. The sidecar has not been proven on a live cluster yet (see [Control Center in the pod](#control-center-in-the-pod)).
- **IBM Concert**: started from this machine, but IBM's installer itself runs as a Job in the target cluster by default (`CONCERT_RUNNER`).

A config that doesn't set `INSTALL_RUN_MODE` runs on this machine (local). Only `cpd_vars.sh` has it, so Confluent, Flink, DataStax, Concert and mirroring runs stay local even when that cluster's CP4D runs in the cluster. A value left exported in the shell is ignored.

When a chain with no runner module still gets `cluster` (through `--run-mode cluster`, or a CP4D chain other than the four above, such as 5.x StreamSets), it asks whether to run on this machine instead, for that run only. The config is not changed. `--local-install-fallback` answers yes without asking. With no terminal and no flag, the run stops before any work. On several clusters it asks once for all of them, and they then run one at a time: `--parallel` is ignored with a warning. Single step scripts, Kubecost and the `x_*` utilities ignore the setting and run on this machine.

**Why only CP4D runs in the cluster.** A CP4D install is long and has many dependent parts: cluster prep, prerequisite operators, Software Hub, then component groups whose operators pull in their own dependencies. A full install takes hours. That is long enough for a laptop to sleep, a VPN to drop or a terminal to close. There, a pod pays off: it resumes after a lost pod, waits at a failed step for `resume`, and can be watched from any machine logged in to the cluster. Confluent, DataStax and Kubecost are a few Helm releases, operators or manifests with short rollout waits, so running them from this machine is simpler. Concert takes longer, but its long part, IBM's installer, already runs as a Job in the cluster, so a closed terminal costs little there too. More runner modules can be added from `src/install_runner/installs/_template.conf`.

### Image registry options

| Install                                   | Online registry | Private registry | Air-gapped (local registry) |
| ----------------------------------------- | :-------------: | :--------------: | :-------------------------: |
| Software Hub / Cloud Pak for Data         |        ✅        |       ✅\*        |             ✅\*             |
| Software Hub Control Center (sub-install) |        ✅        |       ✅\*        |             ✅\*             |
| Confluent Platform and the Flink add-on   |       ✅\*       |        ✅         |              ✅              |
| DataStax Mission Control (standalone)     |        ✅        |        ✅         |             ✅\*             |
| IBM Concert                               |        ✅        |       ✅\*        |             ✅\*             |
| Kubecost                                  |       ✅\*       |       ✅\*        |             ✅\*             |

Private and air-gapped installs get their images from the [private registry mirroring](#private-registry-mirroring) track, which runs from this machine first and then points the install at the registry. Kubecost uses its own mirroring instead, and Concert can also mirror with its own steps `1.1`-`1.3`.

- **Software Hub / Cloud Pak for Data**: `CPD_IMAGE_SOURCE=private` or `local`. These run from this machine only; an in-cluster run needs `entitled`.
- **Control Center**: manual. Mirror the premium olm-utils image, point `CONTROL_OLM_UTILS_IMAGE` at it and add `ibm_swhcc` to `MIRROR_CPD_COMPONENTS`. Neither happens automatically.
- **Confluent Platform**: online means public registries with no entitlement key: the `cp-*` images from Docker Hub (`docker.io/confluentinc`), the Flink charts from `packages.confluent.io/helm`, and a few helper images (Red Hat UBI nginx for basic auth, Keycloak or OpenLDAP for the user store).
- **DataStax Mission Control**: preflight `1.1` still checks the chart on `icr.io` and needs `IBM_ENTITLEMENT_KEY`. Where `icr.io` cannot be reached, run the chain with `DO_PREFLIGHT=false`.
- **IBM Concert**: its own names for the sources, `CONCERT_IMAGE_SOURCE=mirrored` (private) and `airgap` (air-gapped). Optimize (Turbonomic) is entitled only: the install stops if it is selected with `mirrored` or `airgap`.
- **Kubecost**: online means OperatorHub (`KUBECOST_INSTALL_SOURCE=marketplace`). It mirrors with its own `mirror_kubecost_images.sh` (`--phase save` / `load` across an air gap).
