# SH17 · 连接配置管理交付说明

[开发前方案](https://github.com/Wakamiya-Eve/SSH-Hub-Manager/blob/dc7950e531c91de8898d9fe387d0aba92201d18f/docs/SH17_CONFIGURATION.md) · [实际接口与模块](SH17_INTERFACES_AS_BUILT.md) · [SH18 新主机纳管](SH18_ENROLLMENT.md)

SH16 可以从模板启动终端，操作者仍需手改 TOML 才能核对和调整启动策略。SH17 在单操作者、dtach 部署上增加「连接配置」。保存修改的是模板。「创建连接」才会启动 Runtime。新主机、凭据安装与指纹登记留给 SH18。

## 按需求验收

| 需求与提交 | 实际行为 |
|---|---|
| 看懂启动过程 · 01 `9e569ac` | 列出停用项、目标、监听、日志和创建限制。无 Profile 时使用目标默认 Shell。有 Profile 时启动交互 Bash，按条件加载 .bashrc，再切目录、导出变量、逐条执行命令。空命令列表仍会执行前面的步骤。详情展示下次启动策略，不读取远端环境。 |
| 安全保存 · 02 `6b201e2` | 旧模板缺省启用。每次请求重读配置，外部改动使旧版本失效。冲突保留表单，复制草稿再重读、合并。相邻 .bak 只留上一次修改前的版本。全局目录或后端变化需重启。 |
| 调整行为 · 03 `ee30fe1` | 可改日志、Profile、开关和端口。共享 Profile 默认复制到当前模板，更新原件须确认全部引用者。命令以目标用户权限执行。恢复不重跑初始化，旧实例沿用原日志策略，旧记录无法判断时显示未知。 |
| 管理入口 · 03 | 模板停用只影响自身，目标停用影响全部引用。拒绝新建和新下游通道。原监听仍在时可恢复存活的原 ID 或 shared，仍可 Detach、Close。停用不会踢掉已有连接。换址须先停用目标，换端口须先停用模板或目标，均须清空受影响实例并停止原监听。 |
| 删除 · 04 `0f7d137` | 先停用、Close 全部关联实例、禁用并停止对应 Gateway，再确认删除。零附着也算存活。在「目标与初始化配置」可清理零引用目标或 Profile。保留密钥、指纹和日志，旧 ID 仍可查 TXT，退役模板名不能复用。 |
| 复用目标 · 05 `0337c64` | 「新增模板」选择现有目标、Profile、日志和开关。端口可指定，留空从 2201 起检查所有监听地址，跳过占用和已分配端口。停用项也占用配置端口。模板和目标均启用时列出管理员待办。 |

## 与原计划的差异

- **登录边界**　原方案把保存与登录分开。新增模板不登录。显式启用本地密钥目标时先用候选配置做一次 SSH 预检，防止错误地址直接生效。Agent 目标依赖客户端，面板只支持启停。
- **删除与重试**　退役记录与删除一次落盘，哈希前缀按原算法推导，避免跨文件写入不一致。重复请求可能返回 412 或 404，超时先重读核实。手工从 TOML 移除的旧项不会自动补建归档身份。
- **监听与部署**　端口检查只验证当时可绑定，未预留端口。页面自动刷新列表，按需重开详情。「可创建」只表示面板策略允许。面板不代执行 systemctl，也不修改全局部署模式。

## Armbian 升级与实机验收

沿用 [SH16 服务布局](SH16_DEPLOYMENT.md) 和三个既有局域网段。使用独立管理 SSH 连接，先完成回归，核对各 unit 指向同一 Python、配置和 ssh-hub 账号。备份配置、dashboard.env 和原服务清单。配置目录须由 ssh-hub 持有且可写，禁止组或其他用户写入，TOML 用 0600 普通文件。仅在现有托管模式下运行 deploy-check，不为通过检查改全局开关。

1. 暂停 Dashboard。为 8780 配置受信任的 IP 证书，环境文件中设置 `SSH_HUB_DASHBOARD_TLS_CERT`、`SSH_HUB_DASHBOARD_TLS_KEY` 为 ssh-hub 可读的 PEM 路径，轮换 `SSH_HUB_DASHBOARD_TOKEN`。保持环境文件 root:root 0600。
2. 逐个重启原本运行的 Gateway，再启动 Dashboard。重启会打断该入口的 SSH、SFTP 和转发，先等传输结束。独立 dtach 实例保留，按原 ID 核对 PID。所有读取方升级后再首次写入。
3. Windows 直连 `https://<Armbian IPv4>:8780`，核对 default 与 workspace 的实际启动步骤。用临时模板复用现有目标，按页面给出的名称和端口在 Armbian 执行以下操作。

```bash
read -rp "测试模板名 " name
read -rp "分配端口 " port
unit="ssh-hub-channel-gateway-dtach@${name}.service"
systemctl enable --now "$unit" &&
systemctl is-active "$unit"
ss -ltnp "sport = :$port"
```

4. 对照详情逐个核对监听地址。SSH 新建并记录 ID 和 `echo $$`，断开后换地址用原 ID 恢复，核对 PID。验证 Exec、SFTP。停用后验证拒绝新建且旧 ID 可恢复。只 Close 测试实例，执行 `systemctl disable --now "$unit"`，确认监听消失后删除测试模板，按旧 ID 查 TXT。

**验证边界**　自动化覆盖版本冲突、并发删除、归档、浏览器表单及双回环地址真实 SSH、Exec、SFTP 和停服。生产证书、systemd、跨网段恢复同一 dtach PID 以本机验收为准。

**回退**　单个新增入口异常时仅停该 unit，停用对应模板。整版回退先停写、记录新增配置并处理相关实例，保留当前 TOML 和退役映射，恢复升级前备份及原服务清单后再降级。旧解析器可能拒绝 enabled 或 retired_sessions。不要直接用滚动 .bak 覆盖多次修改。
