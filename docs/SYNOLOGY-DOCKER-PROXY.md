# 群晖 NAS Container Manager（dockerd）代理优化指南

## 1. 实机诊断结论（2026-11-30）

在群晖 `192.168.2.2`（`MySpace`）与旁路由 OpenClash `192.168.2.10` 上完成只读全链路诊断后，确认**瓶颈不在旁路由跨境带宽**：

| 诊断项 | 实测结果 | 结论 |
| --- | --- | --- |
| 群晖 `curl` 经 `192.168.2.10:7893` 拉取 `postgres:16-alpine` 真实镜像层（3.85 MB） | **1.26 秒**（均速 3.06 MB/s，传输阶段 >15 MB/s） | 旁路由拉 Docker Hub 非常快 |
| 群晖 `curl` 经 `192.168.2.10:7893` 下载 Cloudflare 5 MB | **0.56 秒（8.95 MB/s ≈ 72 Mbps）** | 旁路由带宽充足 |
| 群晖默认网关 & DNS | `192.168.2.1`（电信 `ctc`） | 直连解析 `registry-1.docker.io` 返回被污染 IP |
| DSM 系统代理 | `/etc/proxy.conf` 已指向 `192.168.2.10:7893` | 仅作用于 DSM 与系统 `curl`，`dockerd` 若未单独配置 systemd 代理或配了慢速 `registry-mirrors`，会绕开高速旁路由 |

## 2. 安全设计

- **保持群晖默认网关 `192.168.2.1` 不变**：不影响 NAS 远程访问与国内直连业务。
- **保持 OpenClash 认证策略不变**：凭据仅由脚本在群晖本机从 `/etc/proxy.conf` 读取，写入 `chmod 600` 的 root-only systemd drop-in，**绝不进入本仓库、绝不打印明文密码**。
- **自动备份与一键回滚**：修改前自动备份原 `http-proxy.conf` 与 `dockerd.json` 至 `/var/tmp/clash-synology-docker-proxy-backup-<时间戳>`。

## 3. 在群晖上执行（两步完成）

### 第一步：上传脚本到群晖 `/tmp`

在本机 PowerShell 执行：

```powershell
scp scripts\synology_docker_proxy.py hs40@192.168.2.2:/tmp/synology_docker_proxy.py
```

### 第二步：在群晖 SSH 中检查并应用

```bash
ssh -t hs40@192.168.2.2 "sudo python3 /tmp/synology_docker_proxy.py --check"
ssh -t hs40@192.168.2.2 "sudo python3 /tmp/synology_docker_proxy.py --apply"
```

> 执行 `--apply` 会重启 `pkg-ContainerManager-dockerd.service`，群晖上运行中的容器会短暂重启约 5–15 秒。

## 4. 验证与回滚

### 生效验证

```bash
ssh -t hs40@192.168.2.2 "sudo python3 /tmp/synology_docker_proxy.py --check && time sudo docker pull postgres:16-alpine"
```

确认输出中：
- `docker_info` 显示 `HTTP Proxy: http://[REDACTED]@192.168.2.10:7893` 与 `HTTPS Proxy: http://[REDACTED]@192.168.2.10:7893`；
- `registry_mirrors` 为空 `[]`；
- `docker pull postgres:16-alpine` 速度明显恢复至 MB/s 级别。

### 一键回滚

```bash
ssh -t hs40@192.168.2.2 "sudo python3 /tmp/synology_docker_proxy.py --rollback /var/tmp/clash-synology-docker-proxy-backup-<时间戳>"
```
