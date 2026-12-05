# AgentTeam 0.7.3 · Linux 服务器部署包

适用环境：阿里云 ECS、Ubuntu 22.04 / 24.04 LTS、x86_64。部署后的服务通过浏览器访问，不包含 Windows 安装包，也不依赖 Node.js。

## 1. 包内内容

- `启动.py`、`wda/`：完整应用源码、1500 个内置员工身份与网页工作台。
- `配置/配置示例-server.yaml`、`配置/人格.md`：服务器配置模板。
- `技能/`、`开放技能/`：内置技能。
- `requirements-server.txt`：Linux Python 依赖，不包含 Windows GUI、微信 PC 客户端依赖。
- `.env.example`：访问令牌与模型环境变量模板，不含真实凭据。
- `deploy.sh`：安装依赖、创建服务账号、配置 systemd 与 Nginx，并可申请 Let's Encrypt 证书。
- `systemd/agentteam.service`：后台服务与安全沙箱配置。
- `nginx/agentteam.conf`：HTTP/WebSocket 反向代理模板。
- `scripts/backup.sh`：备份配置、访问令牌、业务数据和用户技能。
- `scripts/upgrade.sh`：校验新包、自动备份、保留配置与数据后升级。
- `SHA256SUMS`：包内文件完整性校验清单。

包内不包含 `.venv`、业务数据、真实 `配置.yaml`、API Key、邮箱授权码或访问令牌。

## 2. 部署前准备

1. 将 tar.gz 上传到 ECS，例如 `/home/ubuntu/`。
2. 准备一个域名，把 DNS A 记录指向 ECS 公网 IP。
3. 在阿里云安全组放行 TCP 80 和 443。不要对公网放行 TCP 8848。
4. 建议 ECS 至少 2 核 CPU、4 GB 内存、40 GB 系统盘。

## 3. 一条命令部署

在解压后的包根目录执行：

```bash
sudo bash deploy.sh agent.example.com admin@example.com
```

把域名和邮箱替换成自己的。脚本会安装 Python、Nginx 和 Certbot，创建 `/opt/agentteam`、低权限 `agentteam` 服务账号，申请 HTTPS 证书并启动后台服务。

脚本自动生成至少 48 字节的随机访问令牌，但不会在终端回显。登录令牌只在服务器上查看：

```bash
sudo cat /opt/agentteam/.env
```

查看 `.env` 时不要截图外发。填写模型 Key 也在同一文件中：

```bash
sudo nano /opt/agentteam/.env
```

填写 `AI_API_KEY`，按供应商需要设置 `AI_MODEL` / `AI_BASE_URL`，然后重启：

```bash
sudo systemctl restart agentteam
```

## 4. 验证服务

```bash
systemctl status agentteam --no-pager
systemctl status nginx --no-pager
curl http://127.0.0.1:8848/api/auth/status
sudo journalctl -u agentteam -n 100 --no-pager
```

浏览器打开 `https://你的域名`，输入 `.env` 中的 `WDA_WEB_TOKEN`。

匿名访问业务 API 会返回 401；登录使用 HttpOnly、SameSite=Strict Cookie，HTTPS 下附带 Secure；WebSocket 同样要求登录。服务重启后需要重新登录。连续错误登录会触发限流。

## 5. 备份与恢复

手动备份：

```bash
sudo /opt/agentteam/scripts/backup.sh
```

备份文件位于 `/var/lib/agentteam/备份/`，权限为 600，默认保留 14 天。备份内分为 `app/`（访问令牌、配置、技能）和 `data/`（业务数据）。备份含访问令牌和模型 Key，必须限制访问，不要上传到公开网盘或代码仓库。

恢复时先停止服务，把备份解压到临时目录，再将 `app/` 内的内容复制回 `/opt/agentteam`，将 `data/` 内的内容复制回 `/var/lib/agentteam`，然后执行：

```bash
sudo systemctl start agentteam
```

## 6. 升级

```bash
sudo bash /opt/agentteam/scripts/upgrade.sh /home/ubuntu/AgentTeam-Server-新版本-linux-x64.tar.gz
```

升级脚本会先校验包内 SHA-256，再自动备份。`.env`、`配置/配置.yaml`、业务数据、现有虚拟环境和既有 Nginx 域名/证书配置会保留。升级后请重新验证登录与模型调用。

## 7. 安全与能力边界

- 8848 只监听服务器本机，由 Nginx 提供公网入口。
- 服务以非 root 账号运行，启用 systemd 文件系统与内核权限限制。
- 服务器版拥有远程执行命令、写文件和接入 MCP 的能力，只应向可信人员提供访问令牌。
- 邮件发送仍需人在工作台确认；凭据不回显、不进入日志、不通过 HTTP 返回。
- MCP 不自动开启、不预热；子 Agent 不自动提权。
- Linux 服务器不提供 Windows 桌面截屏、键鼠、Office COM 或微信 PC 客户端自动化。Excel/PPT/Word 文档处理、AI、员工协作、文件与知识库功能可正常使用。
- 当前数据持久化采用 JSON 文件，适合单机部署；不要多个实例同时写同一个数据目录。
