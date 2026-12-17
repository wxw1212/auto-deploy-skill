# Auto-Deploy Skill（Jenkins 构建镜像 + K8s / Linux 服务器自动发布）

![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)
![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)
![Kubernetes & Lens](https://img.shields.io/badge/Kubernetes-Lens%20%2F%20kubectl-326CE5.svg)
![Jenkins](https://img.shields.io/badge/Jenkins-API%20%2B%20Crumb-D24939.svg)
![Linux SSH](https://img.shields.io/badge/Linux%20SSH-5%20Modes-4EAA25.svg)

一个面向 **AI Agent 客户端（Antigravity / 兼容 `SKILL.md` 规范的助手）** 与运维日常使用的**自动化构建与发布 Skill**：  
只需一句自然语言（或一条 CLI 命令），即可自动完成 **Jenkins 参数探测 → 发布前人工确认 → 触发构建并提取新镜像 → 自动发布到 Kubernetes（兼容 Lens kubeconfig）或 Linux 服务器（SSH 5 种模式） → 滚动健康校验与安全回滚** 全流程。

![Auto-Deploy Architecture](docs/images/01-architecture.png)

---

## 目录

- [一、核心能力](#一核心能力)
- [二、客户端使用效果演示（图文实操）](#二客户端使用效果演示图文实操)
- [三、环境准备与安装](#三环境准备与安装)
- [四、使用前需要准备哪些信息（图文配置指南）](#四使用前需要准备哪些信息图文配置指南)
  - [4.1 获取 Jenkins 地址、API Token 与构建日志信息](#41-获取-jenkins-地址api-token-与构建日志信息)
  - [4.2 获取 Kubernetes / Lens 集群配置与工作负载信息](#42-获取-kubernetes--lens-集群配置与工作负载信息)
  - [4.3 Linux 服务器 SSH 配置（5 种部署模式全支持）](#43-linux-服务器-ssh-配置5-种部署模式全支持)
  - [4.4 初始化本地 config.json](#44-初始化本地-configjson)
- [五、常用操作与 CLI 命令速查](#五常用操作与-cli-命令速查)
- [六、安全设计与常见问题排查](#六安全设计与常见问题排查)

---

## 一、核心能力

1. **Jenkins 动态探测与自动构建**
   - 自动递归检索根目录及 Folder 下的 Job（`list-jobs`）。
   - 自动拉取 Job 的全部构建参数定义与默认值（`inspect-job`），触发时自动复用默认值，仅覆盖你指定的参数（如 `TAG` 分支、`TARGET_ARCH` 架构）。
   - 自动获取并携带 CSRF `Jenkins-Crumb`，轮询排队与构建状态，并从控制台日志精确提取推送成功的镜像地址。
2. **Kubernetes 部署（原生兼容 Lens kubeconfig）**
   - 直接复用从 **Lens** 导出的 kubeconfig YAML，支持多集群 / 多 Context 切换。
   - 自动探测 `StatefulSet` / `Deployment` / `DaemonSet` 与单容器名，执行 `kubectl set image` + `rollout status` 校验。
3. **Linux 服务器 SSH 部署（5 种模式全覆盖）**
   - `compose`：更新 `.env` 镜像变量并执行 `docker compose pull && up -d`
   - `script`：调用服务器已有发布脚本（自动传入新镜像地址）
   - `docker-run`：拉取新镜像、将旧容器重命名为 `<name>-prev` 备份后启动新容器并校验状态
   - `remote-kubectl`：通过 SSH 登录 K8s Master 节点执行 `kubectl`（适合 `6443` 端口不对外网开放的内网集群）
   - `cmd`：执行任意自定义命令模板（自动替换 `{image}`）
4. **安全与防误触机制**
   - **凭据彻底隔离**：所有账密、API Token、SSH 私钥、kubeconfig 均存放在用户本机 `~/.config/auto-deploy/`，绝不混入 Skill 代码仓库。
   - **发布前二次确认**：默认先跑 `--dry-run` 展示 Job、构建参数、目标环境和当前运行镜像，确认后再触发。
   - **询问后再回滚**：发布异常时先输出 Pod 事件/日志或容器日志，**不会擅自回滚**，等你确认后再一键回滚（也支持显式加 `--auto-rollback`）。
   - **内网默认绕过本地代理**：请求内部 Jenkins 和 K8s API 时默认忽略系统 `HTTP_PROXY` / `HTTPS_PROXY`，避免私网端口被代理拦截超时。

---

## 二、客户端使用效果演示（图文实操）

在 AI 客户端（如 Antigravity）中安装本 Skill 后，典型的一次发版交互只需 **3 步**：

![AI Client Workflow](docs/images/04-client-demo.png)

1. **Step 1：自然语言下达指令**  
   直接告诉客户端：*“帮我把 `my-order-service` 的 `release/1.2.0` 分支构建并发布到 `prod-k8s`”*。
2. **Step 2：自动预检与确认门禁（`--dry-run`）**  
   客户端自动拉取 Jenkins 参数默认值与 K8s 当前状态，弹出确认摘要（Job 名、分支 `TAG`、目标集群/命名空间/工作负载/容器、当前镜像），等待你回复确认。
3. **Step 3：自动构建、发布与状态验收**  
   你确认后，客户端触发 Jenkins 构建、轮询拿到新镜像，自动执行滚动更新并等待全部 Pod 变为 `Running & Ready`，最后输出新旧镜像对比与 Pod 列表。
   > 若过程中出现启动失败，客户端会直接拉取 `kubectl describe` 事件与容器末尾日志，并询问你是否执行 `rollback` 恢复上一版本。

---

## 三、环境准备与安装

### 环境要求
- **Python**：`3.10+`
- **Python 依赖**：`requests`、`paramiko`（见 [requirements.txt](./requirements.txt)）
- **K8s CLI**：`kubectl`（仅本地直连 K8s 模式需要；若仅使用 Linux SSH / `remote-kubectl` 模式可不装）

### 安装步骤

#### 1. 安装到 Antigravity 全局 Skill 目录（推荐，所有项目通用）

**Windows PowerShell：**
```powershell
git clone https://github.com/wxw1212/auto-deploy-skill.git "$env:USERPROFILE\.gemini\config\skills\auto-deploy"
python -m pip install -r "$env:USERPROFILE\.gemini\config\skills\auto-deploy\requirements.txt"
```

**macOS / Linux：**
```bash
git clone https://github.com/wxw1212/auto-deploy-skill.git ~/.gemini/config/skills/auto-deploy
pip install -r ~/.gemini/config/skills/auto-deploy/requirements.txt
```

#### 2. 安装到单个项目（团队共享）
将本仓库放到业务项目的 `.agents/skills/auto-deploy` 目录即可（记得先安装 `requirements.txt`）。

---

## 四、使用前需要准备哪些信息（图文配置指南）

### 4.1 获取 Jenkins 地址、API Token 与构建日志信息

| 需要准备的字段 | 说明 | 获取方式 |
| :--- | :--- | :--- |
| **`url`** | Jenkins 访问地址，如 `https://jenkins.example.com` | 浏览器打开 Jenkins 的根地址（去掉 `/job/...`） |
| **`username`** | 有对应 Job 构建权限的用户名 | Jenkins 右上角显示的登录用户名 |
| **`password`** | **推荐填写 API Token**（也可填密码） | 见下图步骤 ①：点击右上角用户名 → **Configure** → **API Token** → **Add new Token** 生成并复制 |
| **Job 名称** | 对应的构建任务名（如 `prod-my-order-service`） | 可配在 `config.json` 中，也可在对话中让 Agent 用 `list-jobs` 自动搜索 |

![Jenkins Token and Build Guide](docs/images/02-jenkins-guide.png)

> **关于镜像提取（图中 ② ③）**：构建完成后，脚本会自动读取 Jenkins 控制台日志并提取最终推送的镜像地址（默认已兼容 `|| push 成功`、`docker push <img:tag>`、`Successfully tagged` 等常见格式）。

---

### 4.2 获取 Kubernetes / Lens 集群配置与工作负载信息

如果你使用 **Lens** 管理 K8s 集群，按下面 4 步即可收集齐所需信息：

| 需要准备的字段 | 说明 | 在 Lens 中的位置（对应下图 ①~④） |
| :--- | :--- | :--- |
| **`kubeconfig`** | 集群连接配置文件（YAML） | **①** 在 Lens 左侧集群图标右键 → **Settings / Kubeconfig** → 导出或复制完整 YAML，保存到 `~/.config/auto-deploy/kubeconfigs/` |
| **`context`** | kubeconfig 中的上下文名称 | 导出 YAML 文件里的 `current-context` 字段值 |
| **`namespace`** | 服务所在命名空间（如 `app-ns`） | **②** 工作负载详情页顶部 `Namespace` |
| **`kind` & `workload`** | 资源类型（`Deployment` / `StatefulSet`）与名称 | **②** 顶部 `Kind` 与 `Name`（若与服务同名，脚本可自动探测） |
| **`container`** | 要更新镜像的容器名称（如 `app`） | **③** YAML 编辑区 `spec.template.spec.containers[].name`（单容器时可省略自动识别） |

![Lens Kubeconfig Guide](docs/images/03-lens-guide.png)

> **图中 ④**：发布完成后，脚本会自动等待 `kubectl rollout status` 并校验 Pod 状态全部变为 Ready。

---

### 4.3 Linux 服务器 SSH 配置（5 种部署模式全支持）

如果目标环境是普通 Linux 服务器（非直连 K8s），需先准备：
- **基础连接信息**：服务器 `host`（IP/域名）、`port`（默认 `22`）、`username`、**`key_path`（SSH 私钥路径，推荐）或 `password`**。
- **镜像仓库权限**：目标服务器需已执行过 `docker login` 能够拉取私有仓库镜像。
- **根据服务器上的实际部署方式，选择以下 5 种 `mode` 之一：**

| 模式 (`mode`) | 适用场景 | 需提供的配置字段 | 回滚机制 (`rollback`) |
| :--- | :--- | :--- | :--- |
| **`compose`** | 使用 `docker compose` / `docker-compose` | `workdir`（compose 文件目录）；可选 `compose_service`、`env_file`、镜像变量名 `env_key` | 修改镜像 tag 后重新发布或指定旧镜像 `--skip-build` |
| **`script`** | 服务器已有自定义发布脚本 | `script`（脚本路径，如 `/opt/deploy/update.sh`）、`args`（支持 `{image}`） | 执行配置的回滚脚本或传回滚参数 |
| **`docker-run`** | 裸 `docker run` 启动单容器 | `container`（容器名）、`run_cmd`（含 `{image}` 与 `{name}` 的启动命令） | 自动保留旧容器为 `<name>-prev`，一键恢复启动 |
| **`remote-kubectl`** | K8s `6443` 端口不对外开放，需 SSH 到 Master 节点操作 | `namespace`、`kind`、`workload`、`container`（可选 `kubeconfig`） | 远端执行 `kubectl rollout undo` |
| **`cmd`** | 其他自定义部署命令 | `cmd_template`（任意包含 `{image}` 的 Shell 命令） | 执行自定义回滚命令 |

---

### 4.4 初始化本地 `config.json`

将模板 [examples/config.example.json](./examples/config.example.json) 复制到你的本机配置目录并填入上述信息：

**Windows PowerShell：**
```powershell
New-Item -ItemType Directory -Force -Path "$env:USERPROFILE\.config\auto-deploy\kubeconfigs" | Out-Null
Copy-Item "$env:USERPROFILE\.gemini\config\skills\auto-deploy\examples\config.example.json" "$env:USERPROFILE\.config\auto-deploy\config.json"
```

**macOS / Linux：**
```bash
mkdir -p ~/.config/auto-deploy/kubeconfigs
cp ~/.gemini/config/skills/auto-deploy/examples/config.example.json ~/.config/auto-deploy/config.json
```

> 完整配置字段与每种模式的 JSON 示例请参考 [references/config_schema.md](./references/config_schema.md)。

---

## 五、常用操作与 CLI 命令速查

```bash
# 1. 只读预检（检查 Jenkins 参数与 K8s/SSH 当前状态，不做任何变更）
python scripts/deploy.py --service my-order-service --dry-run

# 2. 完整构建 + 发布到默认目标（支持 --param 覆盖任意 Jenkins 参数）
python scripts/deploy.py --service my-order-service --param TAG=release/1.2.0 --param TARGET_ARCH=amd

# 3. 发布到指定目标（如切换到 SSH docker-run 目标）
python scripts/deploy.py --service my-order-service --target vm-docker-run --param TAG=release/1.2.0

# 4. 仅在 Jenkins 构建并提取镜像（不发布）
python scripts/deploy.py --service my-order-service --only-build --param TAG=release/1.2.0

# 5. 跳过 Jenkins 构建，直接把已有镜像发布到目标环境
python scripts/deploy.py --service my-order-service --skip-build --image registry.example.com/app/my-order-service:v1.2.0

# 6. 单独搜索或探测 Jenkins Job
python scripts/jenkins_client.py list-jobs --query order
python scripts/jenkins_client.py inspect-job --job prod-my-order-service

# 7. 单独探测 / 回滚 Kubernetes 工作负载
python scripts/k8s_deploy.py inspect --cluster prod-k8s --namespace app-ns --service my-order-service
python scripts/k8s_deploy.py rollback --cluster prod-k8s --namespace app-ns --service my-order-service

# 8. 单独测试 SSH 连通性 / 回滚 docker-run 容器
python scripts/ssh_deploy.py test --server prod-vm
python scripts/ssh_deploy.py rollback --server prod-vm --mode docker-run --container my-order-service
```

---

## 六、安全设计与常见问题排查

1. **严禁提交真实凭据**：本仓库 `.gitignore` 已默认忽略 `config.json`、`kubeconfigs/`、`*.key`、`*.pem`、`.env`，请确保所有真实环境信息仅保存在 `~/.config/auto-deploy/`。
2. **环境变量覆盖**：支持通过 `AUTO_DEPLOY_CONFIG`、`AUTO_DEPLOY_JENKINS_URL`、`AUTO_DEPLOY_JENKINS_USER`、`AUTO_DEPLOY_JENKINS_TOKEN` 在 CI 或临时终端中覆盖配置。
3. **本机开了代理（Clash / V2Ray 等）导致内网 K8s `6443` 或 Jenkins 超时**：  
   脚本默认设置 `use_proxy: false` 自动绕过代理环境变量。若你的 Jenkins 或 K8s 需要通过代理访问，请在对应条目中显式配置 `"use_proxy": true`。
4. **Jenkins 控制台日志格式不同导致未提取到镜像**：  
   编辑 `scripts/jenkins_client.py` 顶部的 `IMAGE_PATTERNS` 列表，追加一条匹配你方流水线推送日志的正则表达式即可。

---

## License

[MIT](./LICENSE)
