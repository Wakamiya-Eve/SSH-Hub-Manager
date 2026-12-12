# SH17 · 配置接口与模块契约

[功能与验收](SH17_CONFIGURATION.md) · [SH18 调用方](SH18_INTERFACES.md)　基线 `42fa1e48`。SH17-01 实现以下六个 GET 和只读快照。SH17-02 实现存储、版本冲突和独立开关，SH17-03 开放表中 PATCH 和 PUT，仅允许 HTTPS。POST、DELETE 留待后续。现有 `/api/v1/configured-sessions` 和 `/api/v1/sessions` 保留原用途和响应结构。

## HTTP 与页面

以下路径相对 `/api/v1/configurations`。沿用 SH16 来源网段、Host、同源、Bearer 和禁止缓存策略。局域网仍可直连。试点先为 Uvicorn 配置可信证书与私钥，同源按实际协议和端口校验，保持 `proxy_headers=False`。迁移前，新增接口中仅 `GET /sessions` 摘要可走 HTTP。切换后关闭明文入口、轮换令牌，详情和写入仅经 HTTPS。页面将配置值按纯文本渲染，禁止记录正文、令牌和校验输入。

`dashboard-serve` 从环境读取 `SSH_HUB_DASHBOARD_TLS_CERT` 和 `SSH_HUB_DASHBOARD_TLS_KEY`（PEM 证书链与私钥文件路径）。两者均未设置时保持 HTTP，成对配置后仅监听 HTTPS，缺项或加载失败不得回落。证书需包含访问 IP 并由客户端信任。HTTP 请求受保护的五个 GET 返回 403。配置读取失败返回 503，缺少指定对象返回 404。`session.enabled` 取模板自身开关，缺省 true。

`dashboard/static/hub.mjs` 负责路径编码、版本头与错误，`app.mjs` 维护表单和确认。`dashboard/app.py` → `schemas.py` 严格类型、拒绝额外字段 → `service.py` 组合不可变快照。下表类型为 JSON，`?` 表示可为 null。所有 GET 返回 200 和强 ETag（双引号包住 TOML 原字节的 SHA-256 小写十六进制值）。

| GET 路径 | 响应 |
|---|---|
| `/sessions` | `SessionView[]`，每项含下例 session 全部字段，加 `target_enabled:bool`、`can_create:bool`、`unavailable_reason:string?` |
| `/sessions/{name}` | 下例。无 Profile 时 `session.init_profile` 与 `profile` 均为 null |
| `/targets`、`/targets/{name}` | 下例 target 的数组、单项。包括零引用目标 |
| `/init-profiles`、`/init-profiles/{name}` | 下例非空 profile 的数组、单项。包括零引用配置 |

```json
{
  "session": {"name":"lab-dev","target":"lab","enabled":true,"backend":"dtach","listen_port":2202,"logging":true,"init_profile":"dev"},
  "target": {"name":"lab","enabled":true,"host":"lab.example","port":22,"user":"ops","connect_timeout":8,"credential_provider":"local","provider_kind":"hub_local","has_identity":true,"known_hosts_source":"global","strict_host_key_checking":true,"used_by":["lab-dev"]},
  "profile": {"name":"dev","cwd":"~/work","environment":{"MODE":"dev"},"commands":["source .venv/bin/activate"],"used_by":["lab-dev"]},
  "listen_hosts":["127.0.0.1"],"can_create":true,"unavailable_reason":null
}
```

`listen_port`、`cwd` 可为 null。`used_by` 是模板名数组。`known_hosts_source` 取 `global/target`，不返回本地路径、私钥或 provider options。`can_create` 复用 `_creation_blocker`，新增 `session_disabled`，原 `target_disabled/unsupported_backend/requires_forwarded_agent` 保留。资格不探测网络。

## 变更契约

入口严格区分省略与 null，拒绝字段类型转换。停用后仍有存活 Shell 时保留原监听。改模板端口前先停用模板或目标，改主机地址前先停用目标。变更前检查关联实例、systemd 服务与监听占用。只读检查失败返回 503。管理员手动启停，面板不代执行。

全部写请求把读取时的 ETag 原样放入 `If-Match`。PATCH 至少一项，省略保持原值。名称按单一路径段编码，新名称匹配 `^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$`，Profile 保留字 `none` 禁用。端口为整数，SSH 1–65535，监听 1024–65535 且全配置唯一。

| 方法和路径 | JSON 输入，字段类型见上例 |
|---|---|
| `POST /sessions` | session 去掉 backend，其余字段必填，继承全局 dtach。`listen_port:null` 请求自动选端口。target 必须存在 |
| `PATCH /sessions/{name}` | 可选 enabled、logging、listen_port（非空）、init_profile（null 写为 `"none"`）。仅改本模板的副本时改传 `{"copy_profile":{"name":"dev2","cwd":null,"environment":{},"commands":[]}}`，独占请求，创建并改引一次提交 |
| `PATCH /targets/{name}` | enabled 或 host、port、user 的非空子集。换址后保持停用。启用前对 hub_local 候选执行 `preflight_target`，仅 connected 通过。Agent 目标沿用客户端验收，不开放换址 |
| `PUT /init-profiles/{name}` | 完整 `{"cwd":null,"environment":{},"commands":[],"confirm_users":[]}`。确认名单必须等于当前引用集合，创建时为空 |
| `DELETE /sessions/{name}`、`/targets/{name}`、`/init-profiles/{name}` | 无请求体。执行[删除条件](SH17_CONFIGURATION.md#修改后谁会受到影响)检查 |

成功返回新 ETag。创建 201，更新和删除 200，统一返回下例。`name` 指请求资源，`actions` 可为空，每项给出模板、管理员动作和目标端口（停服时用旧端口，可空）。动作取 `enable/restart/disable/verify`，前端按顺序提示并重读详情。

```json
{"name":"lab-dev","actions":[{"session":"lab-dev","action":"enable","listen_port":2202},{"session":"lab-dev","action":"verify","listen_port":2202}]}
```

错误体 `{"detail":"live_runtime"}`。401/403 沿用鉴权与访问限制，404 未找到，428 缺版本，412 版本过期，409 名称、端口、引用、存活实例或监听冲突，422 参数或配置非法，503 状态不可核实或存储失败。冲突保留草稿，重读后人工合并。超时先查结果，禁止自动重放写请求。

## Python 与部署边界

```python
# config_store.py，expected 为去掉引号的 SHA-256
def read(path: Path) -> Snapshot: ...  # config: HubConfig, revision: str
def commit(path: Path, expected: str, change: Change) -> CommitResult: ...
# Change 为上表白名单操作或 SH18 内部 AddTarget。结果为 CommitResult(snapshot, mutation)，mutation 含 name、actions、created。
```

`dashboard/edits.py` 的 `save(path, expected, Edit(name, body, backend)) -> CommitResult` 接受 SessionPatch、TargetPatch 或 ProfilePut。dtach 创建回调 `record_policy(name, logging, tap_id) -> None` 在生命周期锁内记录日志策略。旧实例缺少记录时从当前观察器判断，无法确定则显示未知。

1. `models.Session.enabled: bool = True`，同时扩展 `config.py` 字段白名单。写入使用 `tomlkit>=0.13,<1`。内部 Change.apply(document, config) 返回 Mutation，受信操作在锁内校验引用并修改文档，HTTP 不接收原始 TOML。对可信目录中的固定旁路锁文件加排他锁，拒绝链接、非普通文件及属主异常。启用目标时先在锁外验证。同目录 `.lock` 与 `.bak` 均以配置文件全名为前缀。锁内重读版本和引用，保留注释及无关字段。自动选端口从 2201 向上跳过已配置及任一监听地址不可绑定的端口，部署时再次验证。
2. 同目录 0600 临时文件由运行账号持有，调用 `load_config(tmp)` 和 `validate_runtime_namespaces(config)`。落盘前复核原版本，备份、fsync、原子替换、同步目录。按正式路径重读，不能把临时路径发布为 `source_path`。替换前失败保留原件，替换后异常返回 503 并重读磁盘。各请求取一致快照，外部 CLI 提交后下一请求刷新。人工编辑须协调停写。
3. Dashboard、CLI、Gateway 创建先持配置共享锁，重读策略后调用 `ensure_session`，先配置锁后生命周期锁，阻塞 attach 前释放。删除持排他锁，用 `describe_runtime_name` 核对全部存活行。删除前持久化只供归档查询的 `{name,target,runtime_prefix}`，幂等重试，当前配置优先，拒绝退役名及前缀碰撞。创建时按 recorder 或 replay 实例 ID 固化 logging，`_live_row` 与 `close_and_archive` 按该记录判断，不能套用改后的模板。
4. `gateway/shell.py` 的 `resolve_session` 现会提前拒绝停用目标。拆开监听校验、存量恢复与新建授权。停用时仅允许已认证的原 ID 或已有 shared 走 `attach_existing_session`。`gateway-dispatch` 子进程会重读文件，常驻 `channel_gateway.py` 的原生 Exec 和转发仍持快照，须在新请求及复用连接前重查策略。旧监听与配置端口不符即拒绝新请求。
5. `deployment.render_bundle` 当前要求 `hub.require_backend_service=true`，且只按目标和端口筛选。部署筛选补上 Session 开关，存量恢复单独保留原入口。停用后仍有实例时不下发停服动作。改监听端口、换址或删除模板前查询对应 unit 和实际监听，无法核实时拒绝提交。管理员先核实部署模式和旧服务状态，对 `ssh-hub-channel-gateway-dtach@<name>.service` 执行对应启停或重启，再核验全部监听地址。模式不符时单独核对现有 unit，禁止自动改全局开关。Dashboard 不执行特权命令。
