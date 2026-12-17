---
name: auto-deploy
description: >-
  Automate Jenkins Docker image builds and deploy updates to Kubernetes clusters
  (using Lens kubeconfig / kubectl) or Linux servers (via SSH: docker compose,
  docker run, custom deploy scripts, or remote kubectl). Use whenever the user
  asks to build an image in Jenkins, deploy/update/rollout/rollback a service
  to K8s or a server, or inspect Jenkins job build parameters.
---

# Auto-Deploy Skill (Jenkins + K8s/Lens + Linux SSH)

Automate the full pipeline: **Inspect Jenkins parameters → Confirm with user → Trigger Jenkins build & extract pushed image → Deploy to Kubernetes or Linux server → Verify health & handle rollback**.

All credentials, kubeconfigs, and service mappings live outside this skill in `~/.config/auto-deploy/config.json` (or `AUTO_DEPLOY_CONFIG` env var; see [config_schema.md](./references/config_schema.md)).

Run all script commands below relative to this skill's root directory (the directory containing this `SKILL.md`).

## Execution Workflow

### 1. Resolve Service, Parameters, and Target
- If the service is already registered in `config.json`, run a **dry-run** first:
  ```bash
  python scripts/deploy.py --service <service> --dry-run [--param TAG=<branch>] [--param TARGET_ARCH=<amd|arm>] [--target <target>]
  ```
- If the service is **not** in `config.json`:
  1. Search Jenkins jobs:
     ```bash
     python scripts/jenkins_client.py list-jobs --query <keyword>
     ```
  2. Inspect the matched job's parameters and last built image:
     ```bash
     python scripts/jenkins_client.py inspect-job --job <job_name>
     ```
  3. If deploying to K8s, inspect the workload (auto-detects `StatefulSet`/`Deployment`/`DaemonSet` and container name):
     ```bash
     python scripts/k8s_deploy.py inspect --cluster <alias> --namespace <ns> --service <service>
     ```
  4. If deploying to a Linux server via SSH, verify connectivity:
     ```bash
     python scripts/ssh_deploy.py test --server <alias>
     ```

### 2. Mandatory Confirmation Gate
Before triggering any real build or deployment, present a concise summary to the user and wait for explicit approval:
- **Jenkins Job** & **Merged Build Parameters** (highlight `TAG` / branch and `TARGET_ARCH`)
- **Target Environment** (K8s cluster + namespace + workload + container + current image, OR SSH host + deploy mode)

### 3. Execute Build & Deploy
- **Full build + deploy** (registered service):
  ```bash
  python scripts/deploy.py --service <service> [--target <target>] [--param TAG=<branch>] [--param TARGET_ARCH=<amd|arm>]
  ```
- **Deploy an already-built image** (skip Jenkins):
  ```bash
  python scripts/deploy.py --service <service> --skip-build --image <image_url>
  ```
- **Unregistered / ad-hoc Linux SSH deploy** (`compose`, `script`, `docker-run`, `remote-kubectl`, `cmd`):
  Call [jenkins_client.py](./scripts/jenkins_client.py) `build` to obtain the image, then call [ssh_deploy.py](./scripts/ssh_deploy.py) `deploy --server <alias> --mode <mode> --image <image_url> ...`.

### 4. Failure & Rollback Policy (Ask Before Rollback)
- **Do NOT auto-rollback** unless the user explicitly requested `--auto-rollback`.
- If a Jenkins build fails, show `console_url` and `console_tail`.
- If a deployment fails or times out, show the returned diagnostics (`describe_tail`, `pod_logs`, or container `logs_tail`) and **ask the user** whether to roll back:
  - K8s rollback:
    ```bash
    python scripts/k8s_deploy.py rollback --cluster <alias> --namespace <ns> --service <service> [--kind <kind>]
    ```
  - Linux SSH rollback (`docker-run` restores `<container>-prev`; `remote-kubectl` runs `rollout undo`):
    ```bash
    python scripts/ssh_deploy.py rollback --server <alias> --mode <docker-run|remote-kubectl|script|cmd> ...
    ```
