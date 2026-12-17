# `auto-deploy` 配置文件说明 (`~/.config/auto-deploy/config.json`)

所有敏感凭据（Jenkins 账密/Token、SSH 密码/私钥路径、Lens kubeconfig 路径）均集中保存在 `~/.config/auto-deploy/config.json`（也可通过环境变量 `AUTO_DEPLOY_CONFIG` 指定其他路径），与 Skill 本体完全隔离，切勿提交到 Git 仓库。

## 顶层结构

```json
{
  "jenkins": { "<实例别名>": { ... } },
  "k8s_clusters": { "<集群别名>": { ... } },
  "ssh_servers": { "<服务器别名>": { ... } },
  "services": { "<服务名>": { ... } }
}
```

---

## 1. Jenkins 实例 (`jenkins`)

```json
"default": {
  "url": "https://jenkins.example.com",
  "username": "deploy-user",
  "password": "your-jenkins-api-token",
  "timeout_s": 900,
  "poll_interval_s": 5,
  "use_proxy": false
}
```
- 建议使用 Jenkins 的 **API Token** 代替登录密码（Jenkins 右上角用户名 → Configure → API Token）。
- `use_proxy` 默认为 `false`（内网 Jenkins 自动绕过系统 HTTP/HTTPS 代理）；若 Jenkins 在公网且需走本地代理，可设为 `true`。
- 也支持环境变量覆盖：`AUTO_DEPLOY_JENKINS_URL`、`AUTO_DEPLOY_JENKINS_USER`、`AUTO_DEPLOY_JENKINS_TOKEN`。

---

## 2. K8s 集群 (`k8s_clusters`)

直接从 **Lens** 导出 kubeconfig YAML 放到 `~/.config/auto-deploy/kubeconfigs/` 下即可：

```json
"prod-k8s": {
  "kubeconfig": "~/.config/auto-deploy/kubeconfigs/prod-cluster.yaml",
  "context": "prod-cluster-context",
  "default_namespace": "default",
  "use_proxy": false
}
```
- `use_proxy` 默认为 `false`（内网 K8s API Server 自动绕过系统代理环境变量，避免 6443 端口连接超时）。

---

## 3. Linux SSH 服务器 (`ssh_servers`)

支持私钥或密码认证（优先使用 `key_path`，留空则使用 `password`）：

```json
"prod-vm": {
  "host": "192.0.2.10",
  "port": 22,
  "username": "deploy",
  "password": "",
  "key_path": "~/.ssh/id_ed25519"
}
```

---

## 4. 服务与发布目标 (`services`)

一个服务可配置多个 `targets`（例如同时配置 K8s 目标和 Linux SSH 目标，通过 `--target <name>` 切换）。

### 模式 A：Kubernetes (`type: "k8s"`)
```json
"k8s-prod": {
  "type": "k8s",
  "cluster": "prod-k8s",
  "namespace": "app-ns",
  "kind": "deployment",
  "workload": "my-order-service",
  "container": "app",
  "rollout_timeout_s": 300
}
```
> 若 `kind` 为 `statefulset` / `daemonset` 也可省略由脚本自动探测；Pod 只有单个容器时 `container` 也可省略。

### 模式 B1：Linux SSH + Docker Compose (`mode: "compose"`)
```json
"vm-compose": {
  "type": "ssh",
  "server": "prod-vm",
  "mode": "compose",
  "workdir": "/opt/apps/order-service",
  "compose_service": "order-service",
  "env_file": ".env",
  "env_key": "ORDER_IMAGE"
}
```

### 模式 B2：Linux SSH + 自定义部署脚本 (`mode: "script"`)
```json
"vm-script": {
  "type": "ssh",
  "server": "prod-vm",
  "mode": "script",
  "script": "/opt/deploy/update.sh",
  "args": "my-order-service {image}"
}
```

### 模式 B3：Linux SSH + 裸 `docker run` (`mode: "docker-run"`)
会自动拉取新镜像、将旧容器重命名为 `<container>-prev` 以便随时回滚，再执行 `run_cmd` 并校验运行状态：
```json
"vm-docker-run": {
  "type": "ssh",
  "server": "prod-vm",
  "mode": "docker-run",
  "container": "my-order-service",
  "run_cmd": "docker run -d --name {name} --restart=always -p 8080:8080 -e SPRING_PROFILES_ACTIVE=prod {image}"
}
```

### 模式 B4：Linux SSH + 远程 `kubectl` (`mode: "remote-kubectl"`)
适用于 K8s 6443 端口不对外网开放、需通过 SSH 登录 Master 节点执行 `kubectl` 的场景：
```json
"vm-remote-k8s": {
  "type": "ssh",
  "server": "prod-vm",
  "mode": "remote-kubectl",
  "namespace": "app-ns",
  "kind": "statefulset",
  "workload": "my-order-service",
  "container": "app",
  "rollout_timeout_s": 300
}
```

### 模式 B5：Linux SSH + 自定义命令 (`mode: "cmd"`)
```json
"vm-cmd": {
  "type": "ssh",
  "server": "prod-vm",
  "mode": "cmd",
  "cmd_template": "echo Deploying {image} && /usr/local/bin/deploy-ctl update {image}"
}
```
