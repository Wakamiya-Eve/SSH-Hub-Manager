# SH17 · 配置接口与模块实录

[功能与验收](SH17_CONFIGURATION_AS_BUILT.md) · [开发前契约](https://github.com/Wakamiya-Eve/SSH-Hub-Manager/blob/dc7950e531c91de8898d9fe387d0aba92201d18f/docs/SH17_INTERFACES.md) · SH17-01～08，托管 dtach

## HTTP 读写

路径相对 `/api/v1/configurations`。沿用来源网段、Host、同源、Bearer 和 no-store。仅模板摘要允许 HTTP，其余要求 HTTPS。GET 无请求体，成功 200。读写成功均返回强 ETag，值为带双引号的原始 TOML 字节 SHA-256 小写十六进制。写入时原样传入 `If-Match`，不接受通配符、弱版本或多值。

| GET 路径 | JSON 响应 |
|---|---|
| `/sessions` | 数组。每项为下例 session 加 `target_enabled:bool`、`can_create:bool`、`unavailable_reason:string|null` |
| `/sessions/{name}` | 下例。旧模板 listen_port 可为 null。无初始化时 profile 与 init_profile 都为 null |
| `/targets`、`/targets/{name}` | 下例 target 数组或单项。known_hosts_source 为 global 或 target，省略文件路径与私钥 |
| `/init-profiles`、`/init-profiles/{name}` | 下例 profile 数组或单项。cwd 可空，used_by 含停用模板 |

```json
{
  "session":{"name":"lab-dev","target":"lab","enabled":true,"backend":"dtach","listen_port":2203,"logging":true,"init_profile":"work"},
  "target":{"name":"lab","enabled":true,"host":"lab.example","user":"ops","port":22,"connect_timeout":8,"credential_provider":"hub_local","provider_kind":"hub_local","has_identity":true,"known_hosts_source":"global","strict_host_key_checking":true,"used_by":["lab-dev"]},
  "profile":{"name":"work","cwd":"~/src","environment":{"MODE":"dev"},"commands":["pwd"],"used_by":["lab-dev"]},
  "listen_hosts":["127.0.0.1"],"can_create":true,"unavailable_reason":null
}
```

创建限制按顺序取 `session_disabled`、`target_disabled`、`unsupported_backend`、`requires_forwarded_agent`，允许时为 null。旧 `POST /api/v1/sessions` 仍接收 `{"configured_session":"lab-dev"}` 并创建 Runtime。

| 写入路径 | JSON 输入与约束 |
|---|---|
| `POST /sessions` | `{"name":"lab-dev","target":"lab","enabled":true,"logging":true,"init_profile":"work","listen_port":null}`。六项必填，引用现有目标。Profile 可为 null，端口 null 自动分配。继承 dtach |
| `PATCH /sessions/{name}` | enabled、logging、listen_port、init_profile 的非空子集。仅 init_profile 可传 null 解除关联。改端口与切换启用状态分开提交。复制并改引独占请求 `{"copy_profile":{"name":"fork","cwd":null,"environment":{},"commands":[]}}` |
| `PATCH /targets/{name}` | `{"enabled":false}` 或 host、user、port 的非空子集。换址限已停用的 hub_local。启用 hub_local 要求候选预检返回 connected |
| `PUT /init-profiles/{name}` | `{"cwd":null,"environment":{},"commands":["pwd"],"confirm_users":["lab-dev"]}`。完整替换，确认名单须与当前引用完全一致，新增传空数组 |
| `DELETE /sessions/{name}`、`/targets/{name}`、`/init-profiles/{name}` | 无正文。模板需有效停用、无存活实例，原端口需已释放。其余资源须零引用 |

新名匹配 `^[A-Za-z0-9_][A-Za-z0-9_-]{0,63}$`。Profile 名保留 none。拒绝额外字段和隐式类型转换。SSH 端口 1–65535，监听 1024–65535。PATCH 省略字段保持。POST 和 PUT 新增返回 201，其余成功返回 200，格式如下。

```json
{"name":"lab-dev","actions":[{"session":"lab-dev","action":"enable","listen_port":2203},{"session":"lab-dev","action":"verify","listen_port":2203}]}
```

actions 可空，实际产生 enable、disable、verify，restart 仅保留在枚举中。actions 保留原配置意图供兼容，不能用它判断应用结果。停用状态下新增返回空数组，按 name 重读详情取得分配端口。错误示例 `{"detail":"live_runtime"}`。401/403 鉴权或来源限制，404 缺资源，428 缺版本，412 版本不符，409 状态冲突（含 name_reserved、port_busy、in_use、gateway_running），422 非法请求，503 本机状态或写入不可确认。先重读再处理，不自动重发。

## 模块输入与输出

```python
# config_store.py
def read(path: Path) -> Snapshot: ...  # config: HubConfig, revision: str（不含引号）
def commit(path: Path, expected: str, change: Change) -> CommitResult: ...

# dashboard/edits.py
def save(path: Path, expected: str, edit: Edit) -> CommitResult: ...
# Edit(name, body, backend).apply(document, config) -> Mutation(name, actions, created)
# body = TemplateCreate | SessionPatch | TargetPatch | ProfilePut | Delete
# CommitResult(snapshot, mutation)
```

- **路由与存储**　hub.mjs 持版本头，app.mjs 和 editor.mjs 管理确认及草稿。app.py、schemas.py 校验后调用 save。目标预检在锁外。commit 持 .lock 排他锁，复核版本、引用与实例，tomlkit 修改文档，临时文件经 load_config 和 validate_runtime_namespaces 校验，再备份、同步、原子替换并重读正式路径。
- **创建与部署**　`_allocate_port(config, requested: int | None) -> int` 检查全部模板和地址。与原计划相比，仅占用冲突跳到下一端口，地址不可用时直接失败，避免在失效网卡上反复尝试。Gateway、CLI 和 Dashboard 在配置共享锁内重读后创建，阻塞附着前释放。常驻 Gateway 复用下游前重查策略。部署筛选要求模板和目标启用且有端口。
- **实例与归档**　`record_policy(name: str, logging: bool, tap_id: str | None) -> None` 在创建锁内记录策略。原计划的三字段归档映射简化为 TOML `[retired_sessions]` 下的 `模板名 = "目标名"`，前缀由模板名重算。仅日志列表调用 `describe_runtime_name(config, runtime_name, archive=True) -> (模板名或 None, 引用)`。退役名与动态哈希前缀禁止复用，原日志读取路径和 log_id 保持不变。

## SH17-06 · 主机与模板分离

主机页单独使用 targets 的 GET、PATCH 和 DELETE。模板页使用 sessions 与 init-profiles，新增模板时才需要主机列表。has_identity 表示 identity_file 非空，hub_local 引用出站私钥，forwarded_agent 可引用公钥选择器。页面不推断文件存在或已完成认证。used_by 含停用引用，非空时禁删，服务端再次检查。

`PATCH /sessions/lab-dev` 独占正文 `{"rename_to":"lab-work"}`，沿用 HTTPS、If-Match 与名称校验。成功 200、更新 ETag，示例 `{"name":"lab-work","actions":[{"session":"lab-dev","action":"disable","listen_port":2203}]}`。无监听时 actions 为空。SessionPatch 在同一配置锁内检查停用、旧名和新名下的存活实例、命名空间及原监听。统一服务在线时检查原端口，旧部署兼容检查新旧两个实例的状态。原子移动模板并登记旧名。冲突返回 409，非法组合返回 422，无法核实服务状态返回 503。退役旧名的 disable 动作无需手动执行。

## SH17-07/08 · 统一 Gateway

以下接口继承上述鉴权，均须 HTTPS，响应 ETag 对应 Dashboard 读取的文件。响应体 revision 为 Gateway 最近处理的文件版本。两者不一致时界面标记版本未同步。

| 方法及相对路径 | 输入 | 输出 |
|---|---|---|
| GET /gateway | 无正文 | 200，统一进程快照如下。无法核实返回 503 gateway_unavailable |
| POST /gateway/apply | 空正文，If-Match 必填 | 200，同格式。只应用当前文件，不改 TOML。缺版本 428、过期 412、非空正文 422、无法确认 503 |

```json
{"pid":1234,"revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef","listeners":[
  {"name":"n2830-default","port":2201,"addresses":["192.168.7.21","10.144.144.4"],"state":"listening","error":null},
  {"name":"n2830-workspace","port":2202,"addresses":[],"state":"failed","error":"bind_failed"}
]}
```

- state 取 listening、recovery、stopped、failed。port 是配置端口，可空。addresses 只列本进程持有的监听地址。失败时 error 为 bind_failed 或 check_failed。200 仍需逐项检查。
- 配置写入提交成功并释放排他锁后才请求应用。原响应体保持，新增响应头 `X-Gateway-Apply` 取 applied（无失败项）、partial（有失败项）或 unconfirmed（未确认）。后两种先查询再按当前 ETag 重试应用，禁止重放写入。
- `gateway-serve-all --host-key PATH` 启动单进程。以同一运行账号和配置执行 `gateway-status` 输出 JSON，版本不同、存在失败项或服务不可达时退出非零。旧 `gateway-serve NAME` 不接入此控制通道。
- `gateway/manager.py` 的 `query(config: HubConfig, *, apply: str | None = None) -> dict` 使用 Linux 抽象 Unix Socket，地址按 UID 与配置绝对路径哈希区分，两端核对 SO_PEERCRED。只接收换行结尾的 `status` 或 `apply <64位小写版本>`，返回单行 JSON。过期转 StaleRevision，通信失败转 OSError。
- `await Manager.apply(expected)` 串行取得共享配置锁，核对版本、部署参数和存活实例。按模板复用或释放 `listener_group(config, name, host_key)`，每组持有全地址 AsyncSSH acceptor。只关闭监听，不等待已有连接退出。失败和恢复组每 10 秒按原版本重查。
