# SH16 Dashboard · 技术说明

SH16 为单操作者的 managed dtach Hub 增加了管理面。Windows 浏览器及其他允许网段内的设备可通过 Armbian 的 IPv4 地址直接访问 FastAPI；交互 shell、SFTP、Exec 和 SSH 转发继续由目标对应的 SSH Gateway 处理。实际安装、测试和回退见 [Armbian 部署与验收](SH16_DEPLOYMENT.md)。

## 组件与数据来源

| 组件 | 职责与边界 |
|---|---|
| `dashboard/static/` | 原生 HTML、CSS、ES 模块随 Python 包发布。hub.mjs 统一构造带 Bearer 的请求，app.mjs 负责视图、确认和刷新。生产运行仅需 Python 环境。 |
| `dashboard/app.py`、`schemas.py` | 固定静态资源、参数校验、响应字段、鉴权和异常转换。一个 Uvicorn worker，同步业务方法由 FastAPI 在线程池执行。 |
| `dashboard/service.py` | 进程启动时加载实际 TOML。枚举现有 dtach 实例，复用 SH15 的身份映射、Shell 启动策略与会话协调器。配置更改后重启 Dashboard 重新读取。 |
| dtach 后端与 recorder | 对存活实例读取元数据、检查进程与 socket，按持锁的客户端标记统计附着。每次请求查询实际状态。管理进程重启后可以重新发现实例。 |
| `dashboard/logs.py` | 在配置的 log_dir 中发现已发布的 TXT。磁盘归档独立于活跃列表，已关闭实例或已移除配置的历史仍可列出。 |

保活行表示 Hub 本地 dtach runtime 存活。附着数表示该 runtime 的交互 shell 客户端数量，界面将同一份快照中人数大于 0 的行列入附着视图。远端主机健康、客户端 IP、SFTP 和 Exec 通道数量均超出这两个指标的定义。前台页面每 3 秒刷新会话；进入面板、手动刷新和写操作结束时读取归档列表，点开 TXT 才读取正文。

## API 与身份

以下路径相对于 `/api/v1`。每个请求均携带 `Authorization: Bearer <token>`。路径参数使用后端返回值，按单个 URL 路径分量编码。

| 方法和路径 | 输入和响应 |
|---|---|
| GET /configured-sessions | 配置名、目标、端口、日志策略及 can_create、unavailable_reason。资格来自配置，实际监听和下游认证仍需验收。 |
| GET /sessions | 当前保活行，含 session_ref、session_id、mode、attached_clients、恢复用户名和可用的配置地址。 |
| POST /sessions | 仅接受 `{"configured_session":"模板名"}`。对启用、dtach、hub_local 配置创建一个新动态 runtime。201 返回一行 LiveSession。每次提交都可能生成新 ID。 |
| POST /sessions/{ref}/detach | 使用明确引用断开该实例上的全部附着客户端。返回最新 LiveSession，供原 ID 恢复。 |
| POST /sessions/{ref}/close | 终止选中实例，然后收尾其日志。返回 runtime_closed、archive_status、archived_txt_count。 |
| GET /logs | 返回已归档 TXT 的标识、实例、时间和大小等元数据。可用 `?session_id=<32 位小写十六进制>` 过滤动态实例。 |
| GET /logs/{log_id} | 返回 text、size_bytes、truncated 与 log_id。预览上限为文件开头 256 KiB，页面按纯文本显示。 |

三个标识用途不同。以模板 `lab` 和运行账号 `ssh-hub` 为例，动态实例的管理引用为 `lab+<id>`，客户端恢复用户名为 `ssh-hub+<id>`。两者中的 ID 是同一个 32 位小写十六进制值。共享实例使用 `lab+shared` 和 `ssh-hub+shared`。关闭后原动态 ID 失效；共享名以后可以创建新的终端。无法映射到当前模板的存活实例以 unmapped 显示，仅供查看。SSH 用户名中的 ID 用来选择实例，Gateway 仍执行原公钥认证。

## 写操作和归档结果

Detach、Close 提交前弹窗显示目标、完整引用和最近的附着数量。轮询发现该行消失、人数改变或会话查询失败时，界面撤销当前确认。页面在请求进行期间阻止重复提交。响应丢失时先重新读取会话与归档，再由操作者决定是否重试。轮询提供最近快照，并发连接仍可能在确认后到达。

Close 在终止锁内复核实例，终止后只对这次捕获的 recorder 实例收尾。界面分别呈现 Shell 终止结果和归档结果。共享名下先前遗留的 TXT 不能证明本次导出成功。

| archive_status | 含义 |
|---|---|
| complete | 本实例正常收尾，archived_txt_count 给出文件数，空记录可为 0。 |
| disabled | 该会话关闭了日志，TXT 数为 0。 |
| pending | 最多等待约 5 秒后 recorder 仍在收尾，稍后刷新归档列表。 |
| incomplete | 本实例未正常收尾，已找到的 TXT 可能仅含部分输出。 |
| failed | 终端已关闭，但本次归档无法确认或收尾失败，应检查原始记录与磁盘。 |

## 本地访问与错误处理

服务监听 IPv4 `0.0.0.0:8780`，接受来自以下客户端网段的请求：`192.168.0.0/24`、`192.168.7.0/24`、`10.144.144.0/24`。Armbian 本机回环请求仍允许，用于本机健康检查。客户端来源地址按 TCP 对端 IP 判断，不信任转发头。Host 必须使用 IPv4 字面地址（本机回环访问可使用 `localhost` 或 `127.0.0.1`），不接受 DNS 主机名；浏览器发送 Origin 时须与实际 HTTP Host 和端口一致。首页及三个固定静态文件允许白名单来源匿名 GET/HEAD，API 仍需要管理令牌。令牌仅存在于页面内存，刷新页面或退出后重新输入。持有该令牌且来自允许网段的操作者能够读取日志、创建和终止会话。此处是应用层来源地址限制；实际网络路由和主机防火墙仍须允许 TCP 8780。服务使用 HTTP，不应将该管理端口转发到公网。

后端将归档标识拆成校验过的分量，在私有且归属运行账号的目录内逐级打开，仅预览单硬链接的私有常规 TXT 文件。API 不暴露原始 RAW 或任意磁盘路径。默认响应禁止缓存，预览中的终端输出作为文本插入 DOM。

| HTTP 状态 | 客户端处理 |
|---|---|
| 401 / 403 | 分别核对令牌、访问 Host 或 Origin。 |
| 404 | 会话或归档可能已消失，刷新列表。 |
| 409 | runtime 操作失败或状态发生变化，重新查询当前状态。 |
| 422 | 核对请求字段、显式会话引用和模板的创建资格。 |
| 503 | 检查本地运行目录、归档与权限，然后刷新。 |

## 验证范围

Dashboard pytest 覆盖服务、归档、生命周期与 HTTP 契约。Node 内置测试覆盖请求构造、刷新和归档提示；可选 Chromium 检查用隔离数据运行浏览器交互。命令见 [项目 README](../README.md#sh-16-optional-local-dashboard-and-api)。Armbian 实机验收另行核对 systemd、SSH 隧道、真实 Shell PID、Detach 恢复以及 Close 后的 TXT。
