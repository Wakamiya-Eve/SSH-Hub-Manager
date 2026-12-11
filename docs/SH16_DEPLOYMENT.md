# SH16 Dashboard · Armbian 部署与验收

适用于已通过 SH15 实机验证、使用 managed dtach 的 Hub。Dashboard 以同一个 Hub 账号读取状态和归档，加入一个独立的系统服务。Armbian 上用 root 执行下列 Bash 命令。Windows 部分使用 PowerShell。

## 1. 对齐正在运行的配置

```bash
cd /opt/SSH-Hub-Manager
git branch --show-current
# 应为 feat/sh16-dashboard
git pull --ff-only origin feat/sh16-dashboard
git log -2 --oneline
systemctl list-units --type=service 'ssh-hub-channel-gateway-dtach@*'
```

从输出中选择一个已运行的实例，将下例的实例名替换为实际名称。检查 User、解释器和 `--config` 路径。

```bash
gateway_unit='ssh-hub-channel-gateway-dtach@n2830-default.service'
systemctl show "$gateway_unit" -p User -p ExecStart -p ActiveEnterTimestamp
cfg=/home/ssh-hub/.config/ssh-hub-manager/config.toml
py=/opt/SSH-Hub-Manager/.venv/bin/python
hub_user=ssh-hub
```

以下示例使用上面的标准路径。如果运行中的 Gateway 使用了其他 TOML、账号或解释器，请把变量和第 3 步要安装的 unit 同步改为实际值。相对用户家目录的配置路径由运行账号解析。使用同一份配置才能看到与 SSH 客户端一致的实例和日志。

```bash
"$py" -m pip install -e '.[dashboard,dev]'
"$py" -m pytest -q tests/test_dashboard*.py
"$py" -m pytest -q
runuser -u "$hub_user" -- "$py" -m ssh_hub_manager --config "$cfg" deploy-check
runuser -u "$hub_user" -- "$py" -m ssh_hub_manager --config "$cfg" session-list
loginctl show-user "$hub_user" -p Linger
ss -ltnp 'sport = :8780'
```

继续前确认 pytest 和 deploy-check 通过，Linger=yes，8780 空闲或由已有 Dashboard 占用。生产依赖选择 `.[dashboard]` 即可，上面的 `dev` 用于执行回归测试。如果旧 Gateway 进程从 SH15 部署后一直在运行，在对应实例前端连接空闲时执行 `systemctl restart "$gateway_unit"` 并检查 `systemctl is-active "$gateway_unit"`。逐个处理需升级的实例。重启会中断该监听器承载的交互、SFTP 和转发连接，独立的 managed dtach 用户服务可通过原 ID 恢复。这一步让常驻 Gateway 加载 SH16-04 对同一 SSH transport 下多个 shell channel 的处理。

## 2. 初始化管理令牌

由 root 在 Hub 生成一次随机令牌。已有文件在重复部署时保留。systemd 读取该文件后以服务账号启动应用。

```bash
test -d /etc/ssh-hub-manager || install -d -o root -g root -m 0755 /etc/ssh-hub-manager
token_file=/etc/ssh-hub-manager/dashboard.env
if [ ! -e "$token_file" ]; then
    (umask 077; set -C; "$py" -c 'import secrets; print("SSH_HUB_DASHBOARD_TOKEN=" + secrets.token_hex(32))' > "$token_file")
fi
stat -c '%U:%G %a %n' "$token_file"
```

预期 `root:root 600`。文件只需一行 `SSH_HUB_DASHBOARD_TOKEN=<随机值>`。在自己的管理 SSH 终端用 `cat /etc/ssh-hub-manager/dashboard.env` 查看一次，把等号后的值存入密码管理器并用于网页登录。避免将该输出贴入测试回执或录屏。

## 3. 安装并检查服务

审核仓库内的 unit。自定义部署可先复制 unit 到临时目录，修改 User、SSH_HUB_CONFIG 和 Python 绝对路径，再从该副本安装。

```bash
unit=deploy/systemd/ssh-hub-dashboard.service
cat "$unit"
systemd-analyze verify "$(realpath "$unit")" &&
    install -o root -g root -m 0644 "$unit" /etc/systemd/system/ssh-hub-dashboard.service &&
    systemctl daemon-reload &&
    systemctl enable --now ssh-hub-dashboard.service
systemctl status --no-pager ssh-hub-dashboard.service
ss -ltnp 'sport = :8780'
```

预期服务为 active，监听 `0.0.0.0:8780`。应用仅接受来自 `192.168.0.0/24`、`192.168.7.0/24`、`10.144.144.0/24` 的客户端连接，Armbian 本机回环也继续可用。若升级已有 Dashboard，安装 unit 并 daemon-reload 后用 `systemctl restart ssh-hub-dashboard.service` 加载新代码和配置。以下三个只读请求的预期状态依次为 **200、401、200**。令牌从文件经标准输入交给 curl。

```bash
url=http://127.0.0.1:8780
curl -sS -o /dev/null -w '%{http_code}\n' "$url/"
curl -sS -o /dev/null -w '%{http_code}\n' "$url/api/v1/sessions"
sed -n 's/^SSH_HUB_DASHBOARD_TOKEN=/Authorization: Bearer /p' "$token_file" |
    curl -sS --header @- -o /dev/null -w '%{http_code}\n' "$url/api/v1/sessions"
```

## 4. 局域网直接打开页面

Dashboard 不再要求 Windows 先建立 SSH 隧道。使用能够到达 Armbian 的网络接口 IPv4 地址，直接在浏览器打开：

- Armbian 在 `192.168.0.0/24` 网络上的地址：`http://<Armbian-IP>:8780/`
- Armbian 在 `192.168.7.0/24` 网络上的地址：`http://<Armbian-IP>:8780/`
- Armbian 在 `10.144.144.0/24` 网络上的地址：`http://<Armbian-IP>:8780/`

这里的 `<Armbian-IP>` 是 Armbian 对应网卡的实际主机 IPv4 地址，不是网段地址。发起访问的客户端源 IP 必须属于上述三个网段之一。浏览器使用数字 IPv4 地址访问，不使用 DNS 主机名；页面打开后输入第 2 步保存的 Dashboard Token。API 仍要求 Bearer Token。

本机验收仍可使用 `http://127.0.0.1:8780/`。若局域网访问失败，检查 Dashboard 是否监听 `0.0.0.0:8780`、客户端实际出站源地址是否落在白名单，以及网络路由/主机防火墙是否允许 TCP 8780。此服务使用 HTTP，不应将 8780 转发到公网。

## 5. 实机验收记录

选择**启用日志、使用 hub_local 凭据且 Gateway 监听器可达的测试配置**。创建一个专用于本次验证的动态会话，记录页面返回的完整引用。Detach 和 Close 仅对这一行操作。

| 步骤 | 观察与通过条件 |
|---|---|
| 查看基线 | 会话列表与上述同一账号的 session-list 对照。零附着的存活实例也应出现在保活列表。 |
| 创建 | 页面返回新 ID、恢复用户名和连接命令。该 ID 出现在保活列表，初始附着数为 0。 |
| 附着 | 从 Windows 用页面给出的用户名、Gateway 端口和已有客户端私钥打开交互 shell。输入 `export SH16_MARK=sh16-accept; echo "$SH16_MARK $$"`，记下远端 shell PID。另开一个独立的 SSH shell 使用同一 ID，页面应显示同一实例有 2 个附着客户端。 |
| Detach 与恢复 | 确认框核对目标、引用、人数。确认后两个 shell 均脱离，附着数回到 0，保活行仍在。用原恢复用户名连接，执行 `echo "$SH16_MARK $$"`，标记和 PID 与首次一致。 |
| 服务隔离 | 保持测试 shell 附着，从 Armbian 管理终端重启 **ssh-hub-dashboard.service**。shell 应仍可交互，页面恢复后仍显示同一 ID。 |
| Close 与归档 | 在测试 shell 输出唯一的标记（如 `echo SH16-ARCHIVE-12345`），回到页面确认关闭这一行。保活行消失，原动态 ID 无法重新附着。正常启用日志的测试会话应得到 complete，并能在同一 ID 的 TXT 中找到标记。出现 pending 时稍后刷新归档列表。incomplete 或 failed 应记录为归档未通过。 |
| 原有能力 | 用已有客户端配置检查另一个会话仍可交互，以及常用 SFTP 能列出目标机目录。记录版本、测试 ID、PID、附着数变化和归档结果即可。 |

## 6. 排查与回退

| 现象 | 检查 |
|---|---|
| 服务启动失败 | `journalctl -u ssh-hub-dashboard.service -b -n 60 --no-pager`。核对 Python extra、EnvironmentFile、令牌格式、端口占用与服务账号执行 deploy-check 的结果。 |
| 局域网访问失败 | 检查服务监听 `0.0.0.0:8780`、客户端实际源 IP 是否属于三个白名单网段，以及路由/防火墙是否允许 TCP 8780。 |
| API 返回 401 / 403 | 401 时重新输入当前服务加载的令牌。403 时用隧道对应的 localhost 或 127.0.0.1 地址打开同源页面。 |
| 列表为空、配置不可创建或无法附着 | 对照 service 的账号、TOML、state_dir 和实际 Gateway 端口。检查目标已启用、hub_local 凭据及已验证的 known_hosts；需要转发 Agent 的模板会显示不可独立创建。 |
| 已关闭但无 TXT | 查看该实例的日志策略、归档状态、log_dir 的归属及可用磁盘空间。保留 RAW 和现有记录用于检查。 |

单独撤下 Dashboard 使用 `systemctl disable --now ssh-hub-dashboard.service`。已有 managed dtach 实例由各自的用户服务持有。需要轮换令牌时，在 root 管理终端生成新的同格式 0600 文件，原子替换 dashboard.env，重启 Dashboard，然后在页面输入新值。

技术约定见 [SH16 Dashboard 技术说明](SH16_DASHBOARD.md)。
