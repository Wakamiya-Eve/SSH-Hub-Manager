# SH18 · 纳管接口与模块契约

[功能与验收](SH18_ENROLLMENT.md) · [SH17 配置和 Gateway](SH17_INTERFACES_AS_BUILT.md) · [旧契约](https://github.com/Wakamiya-Eve/SSH-Hub-Manager/blob/dc7950e531c91de8898d9fe387d0aba92201d18f/docs/SH18_INTERFACES.md)。下表为 03 实际 HTTPS 接口，ID 和摘要简写。取消把临时私钥直接保存为长期身份的 reuse 模式。

## 本地存储

根目录 `/home/ssh-hub/.ssh/ssh-hub-manager/`。ssh-hub 持有私有目录 0700，私钥 0600，安装前复核普通文件、属主、链接和权限。

| 位置 | 读写契约 |
|---|---|
| bootstrap/ | 只读已有临时私钥，允许 0400 或 0600。只列可直接解锁的批准项，按服务端 ID 解析，使用前再次核验。拒绝越界、符号链接、硬链接及 Gateway 身份密钥。 |
| identities/ | 每个 Target 独占生成 Ed25519 密钥对。使用服务端生成的稳定 key_id 命名，禁止覆盖。模板仅引用 Target。 |
| known_hosts/ | 按 key_id 保存验证后的目标主机公钥，非 22 端口使用 `[host]:port`。禁止覆盖冲突记录。 |
| pending/ | 0600 原子保存待办的目标绑定、项目 key_id、指纹和安装阶段，供重启续办。不得保存密码、临时私钥、原路径或临时 key_id。提交后清理。 |

保留已有 hub_host_ed25519。项目身份与目标别名、地址、端口、用户及主机指纹绑定。接入旧项目文件须明确验证归属，不能仅凭路径判定已初始化。

## HTTPS 接口

路径相对 `/api/v1`，继承 SH17 来源、同源、Bearer 和 no-store。正文解析前拦截 HTTP，HTTP 页面不生成临时 SSH 密码框。POST 要求同源 Origin，禁止 URL 查询参数。禁正文日志和持久化缓存，拒绝未知字段、任意路径、私钥内容及脚本。

| 方法与路径 | 输入 | 成功响应 |
|---|---|---|
| GET /enrollment/keys | 无 | 200 `[{"key_id":"b1","algorithm":"ssh-ed25519","fingerprint":"SHA256:…"}]` |
| POST /enrollment/probes | `{"host":"192.168.7.13","port":22}` | 200 `{"probe_id":"p1","algorithm":"ssh-ed25519","fingerprint":"SHA256:…","trust":"unknown","expires_in":300}` |
| POST /enrollment/confirmations | `{"host":"192.168.7.13","port":22,"probe_id":"p1","expected_fingerprint":"SHA256:…"}` | 200 `{"probe_id":"p2"}`，单次提交凭据 |
| GET /enrollment/targets | 无 | 200 下行状态数组及 ETag，含未发布的待办和本操作者运行中的新主机 |
| GET /enrollment/targets/{name} | 主机名 | 200 `{"name":"gpu13","managed":true,"state":"ready","key_fingerprint":"SHA256:…","last_check":"connected","job_id":null,"pending":null}` |
| POST /enrollments | 下例，除 verify 外带配置 If-Match | 202 `{"job_id":"j1","state":"queued"}` |
| GET /enrollments/{job_id} | 无正文 | 200 下例任务快照，仅原操作者可查 |

```json
{
  "mode":"initialize","target_kind":"existing","name":"gpu13",
  "host":"192.168.7.13","port":22,"user":"ops","connect_timeout":8,
  "probe_id":"p2","expected_fingerprint":"SHA256:…",
  "bootstrap":{"type":"local_key","key_id":"b1"}
}
```

- 新增独立确认步骤，先用 p1 换 p2，确认成功后网页才生成凭据输入控件。p1 不能提交任务，p2 沿用原 300 秒期限。探测地址限 `SSH_HUB_ENROLLMENT_NETWORKS` 中以逗号分隔的 IPv4 CIDR，未设置时禁止网页探测。verify 仅使用已保存的本地主机身份。
- initialize 和 repair 要求 bootstrap 严格二选一，另一种为 `{"type":"password","password":"一次性输入"}`。禁止混填、自动切换方式及 Agent 回退。repair 仅限 existing 且额外要求 `confirm_repair:true`。resume 复验待办项目密钥，不接收 bootstrap。verify 仅传 `{"mode":"verify","name":"gpu13"}`，测试已保存身份，不写配置。
- 除 verify 外须明确 new 或 existing，目标名沿用 SH17 规则，端口 1–65535，超时 1–120 秒，默认 8。探测和连接限定管理员批准范围。trust 取 known、unknown、mismatch。探测绑定操作者、地址、端口和实际主机公钥，300 秒内单次使用。重新连接再次比对已独立核实的主机公钥。
- 主机 state 取 uninitialized、external、initializing、pending、ready、auth_failed。last_check 可空或 connected、unreachable、trust_mismatch、auth_failed、key_missing。查询不发起登录。pending 非空时包含 host、port、user、target_kind、connect_timeout、installation，供核对后重新探测。网络不可达不清除 ready，指纹冲突阻止自动操作。

```json
{
  "job_id":"j1","state":"succeeded","stage":"save","target":"gpu13",
  "key_id":"project-1","key_fingerprint":"SHA256:…","installation":"added",
  "verified":true,"saved":true,"enabled":false,"gateway":"applied",
  "revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "error":null
}
```

- 任务 state 取 queued、running、succeeded、failed，stage 取 trust、bootstrap、key、install、verify、save。installation 取 not_attempted、unchanged、added、unknown。key_id 仅指项目密钥。未产生的标识、指纹、版本、enabled 及 gateway 为 null。gateway 沿用 SH17 的 applied、partial、unconfirmed。verify 成功仍为 saved=false。
- 受理前沿用 SH17 HTTP 错误，未批准地址 403，过期探测或重复任务 409，版本缺失 428、过期 412，探测超时 503。受理后 error 取 trust_mismatch、key_invalid、auth_failed、install_failed、verify_failed、config_conflict、store_failed、timeout、unreachable 或 null。禁止透传 SSH 输出及异常详情。
- 单操作者面板以 Bearer 和直连来源 IP 绑定任务。单进程最多 4 个并发任务，按别名和目标账户端点互斥，随机 ID，终态和最近测试保留 10 分钟，过期或重启返回 404。重新读取目标与待办，重新核验指纹后续办。密码只交本次函数，提交后清空输入，终态和超时释放引用，不进入状态对象、日志、浏览器存储或进程参数。

## 共用模块与提交边界

```python
# enrollment.py · SH18-02 同步工作函数，供 CLI 与 Dashboard 工作线程调用
def enroll(spec: EnrollmentSpec, *, config_path: Path, expected_revision: str | None,
           bootstrap: Bootstrap | None, report: Callable[[Progress], None] = ...,
           pin: HostPin | None = None, store: KeyStore | None = None) -> Result: ...
```

KeyView、Probe、Result 对应上述 JSON。spec 只含非敏感参数与可信指纹，已确认的 HostPin 单独传入。Bootstrap 只在内存传递密码读取函数或本地密钥标识。Progress 只报告阶段和已知副作用。CLI 入口为 `ssh-hub credential-enroll keys|probe|run`，run 使用同名模式和目标字段，密码只从控制终端无回显读取。stdout 单份 JSON，成功退出 0，输入、信任、认证安装、保存和结果不明依次退出 2～6。

1. **授权与安装**　网络操作在配置锁外。先检查待办，有待办优先复验。首次临时登录成功后才独占生成项目密钥。固定操作目标账户的 authorized_keys，核实目录、文件、属主及权限，拒绝链接。按公钥内容去重，保留其他授权、注释及限制，拒绝为受限密钥追加无限制副本。
2. **独立验证**　断开安装连接，使用严格主机校验、仅项目私钥、禁用 Agent 和密码回退的新连接。构造启用态 hub_local 候选 Target，指定 identity_file 和 known_hosts_file。调用 preflight_target，仅 status 等于 connected 通过，skipped 不算。安装结果未知不得自动重复授权。
3. **原子发布**　复用 SH17 commit 和期望版本。新增拒绝重名，原位补全只接受停用、无存活实例和已释放监听的目标，保留引用和停用状态。正常主机换钥必须显式修复。冲突保留待办，核对后再提交。保存后通知统一 Gateway，应用失败单独重试，不重复安装。撤销只处理已确认由本次新增的授权。

## SH18-01 实际本机接口

以 Hub 运行账号执行。CLI 只输出 JSON，keys 不创建缺失目录，probe 不登录，verify 不写配置。错误不包含密钥路径、原始 SSH 输出或异常文本。

| ssh-hub credential-enroll 子命令 | 输入及输出 |
|---|---|
| keys | 无参数，返回 KeyView 数组。ID 由公钥摘要生成，按内容去重，隐藏文件名。同名替换后旧 ID 不可用。 |
| probe --name NAME | 从 TOML 取目标地址与端口，返回 Probe。指纹不符退出 3。CLI 进程结束后探测 ID 失效，不能跨进程授权。 |
| run --mode verify --name NAME | 已启用的本地密钥主机，返回 verify 终态，saved=false。仅 connected 成功，拒绝 Agent、临时密钥及标准 Gateway 身份。 |

```python
# key_store.py
class KeyStore:
    def list_keys(self) -> tuple[KeyView, ...]: ...
    def bootstrap_key(self, key_id: str) -> asyncssh.SSHKey: ...
    def create_identity(self, target: Target, pin: HostPin) -> Identity: ...
    def verify_identity(self, target: Target, pin: HostPin, key_id: str) -> Identity: ...
    def verify_saved(self, target: Target) -> Identity: ...
# enrollment.py
class Probes:
    async def probe(self, config: HubConfig, host: str, port: int, *, actor: str) -> Probe: ...
    def approve(self, config: HubConfig, probe_id: str, *, actor: str, host: str,
                port: int, expected_fingerprint: str) -> str: ...  # 03 网页专用
    def confirm(self, config: HubConfig, probe_id: str, *, actor: str, host: str,
                port: int, expected_fingerprint: str) -> HostPin: ...
def verify(config: HubConfig, target: Target, store: KeyStore) -> bool: ...
```

仅进程内传递 SSHKey、HostPin 和 Identity。HostPin 固定地址、端口和服务器公钥。Probes 在同一实例内按操作者和端点核对 300 秒单次凭据，确认时再检查本地信任记录。Identity 含 KeyView 和私钥、known_hosts 路径。identities 下按随机 ID 独占创建私钥、.pub 与 .json 绑定记录，按 ID 保存对应主机公钥。文件冲突不覆盖，失败只清理本次新文件。pending 本阶段只建目录。

## SH18-02 实际接入契约

`ssh-hub credential-enroll run` 的 `--mode verify --name NAME` 沿用 01。下列三种模式均需 `--name`、`--target-kind new|existing`、`--host`、`--user`、`--expected-fingerprint`（独立核实的 SHA256 指纹）。`--port` 默认 22，`--connect-timeout` 默认 8 秒。CLI 采用本次管理员指定的端点，在进程内重新探测、确认并固定公钥，核对全局及同端点已有信任文件，文件须可读。

| --mode | 额外输入 | 语义 |
|---|---|---|
| initialize | `--password` 无参数开关或 `--key-id` 加 keys 返回的 ID | 新建或补全停用占位项。密码仅在控制终端读取。 |
| repair | 同上且 `--confirm-repair` | 仅 existing。旧认证保留到验证并发布成功，不自动撤销旧公钥。 |
| resume | 禁止传临时凭据和修复开关 | 使用原 target_kind、账户和指纹，复验待办。重复初始化遇到匹配待办也只复验。 |

- `EnrollmentSpec` 字段同命令行，连字符改下划线。Bootstrap 二选一传 `get_password` 或 `key_id`。网页调用方须传已确认的 pin 和 If-Match 版本。CLI 自取当前版本，配置锁只用于写入前检查及最终提交。进度和终态字段见上文，CLI 的 job_id 为 null。另有输入错误 invalid_input、unknown_target 及探测失败 unreachable。
- `enrollment_remote.install(connection, public: bytes) -> str` 仅将单行 Ed25519 公钥送入固定程序的 stdin，接受 added 或 unchanged。发出前先原子写入 unknown。异常或超时保留待办，禁止自动重发。独立预检仅接受 connected。
- `pending/` 按别名摘要保存账户、target_kind、旧目标摘要、项目 ID、双方指纹和安装结果。提交后通知统一 Gateway 并清理待办。若中断时 TOML 已引用该项目身份，续办重新验证并核对配置，跳过二次写入。以 saved 和 gateway 分别判断发布与监听。

## 主机别名变更

`PATCH /api/v1/configurations/targets/{旧别名}` 沿用 SH17 的 HTTPS、Bearer 和 If-Match。正文仅允许 `{"rename_to":"lab-01"}`，成功返回 200、`{"name":"lab-01","actions":[]}`、新 ETag 和 X-Gateway-Apply。重名、接入冲突或待办占名返回 409，格式错误或混合修改返回 422。

同一笔 TOML 提交移动 Target 表并更新全部当前模板的 target。已退役模板保留历史名称。项目密钥按首次接入名校验，改名后由内部字段 identity_name 保留该绑定，改回原名或修复换钥时移除。HTTP 不接受该字段。Gateway 根据地址、账户、端口、凭据及信任配置判断连接是否变化。
