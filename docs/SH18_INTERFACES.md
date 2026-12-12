# SH18 · 纳管接口与模块契约

[功能与验收](SH18_ENROLLMENT.md) · [SH17 配置存储与部署](SH17_INTERFACES.md)　基线 `42fa1e48`。下列 CLI、HTTP 和纳管模块均为设计，现有 `preflight_target` 与 OpenSSH 传输策略继续复用。

## 本机 CLI

拟在 `cli.py` 增加以下调用，使用 Hub 运行账号。示例域名、指纹和密钥 ID 仅作占位。

```bash
ssh-hub --config "$CFG" credential-enroll keys
ssh-hub --config "$CFG" credential-enroll probe --host lab.example --port 22
ssh-hub --config "$CFG" credential-enroll run --name lab --host lab.example --port 22 \
  --user ops --fingerprint "$TRUSTED_FP" --key-id k1 --mode verify
```

`run` 的 `--mode` 取 `verify`（只验证）、`reuse`（已有授权，验证后保存）、`install`（必要时用密码安装，验证后保存）。仅 install 可用 `--generate` 替代 `--key-id`。端口默认 22，超时 `--connect-timeout` 默认 8 秒。新主机先核对可信指纹。确需密码时仅从控制终端无回显读取，无 TTY 即拒绝。禁止密码参数、环境变量、管道和文件。

stdout 只输出一份 JSON，keys、probe 对应下表的 GET、探测响应，run 对应任务终态。提示写终端，诊断仅给安全错误码。退出码 0 成功，2 输入错误，3 信任或密钥错误，4 登录或安装失败，5 配置冲突或保存失败，6 超时或结果不确定。

## HTTPS 向导

相对 `/api/v1`，沿用 SH17 的 HTTPS、来源、同源和 Bearer 校验。服务端在解析正文前拒绝 HTTP，前端不在 HTTP 页面生成密码框。禁止正文日志和缓存。请求严格校验，拒绝未知字段、任意文件路径、私钥内容和脚本。

| 方法和路径 | 输入 | 成功输出 |
|---|---|---|
| `GET /enrollment/keys` | 无 | 200 `[{"key_id":"k1","fingerprint":"SHA256:…","algorithm":"ssh-ed25519"}]` |
| `POST /enrollment/probes` | `{"host":"lab.example","port":22}` | 200 `{"probe_id":"p1","algorithm":"ssh-ed25519","fingerprint":"SHA256:…","trust":"unknown","expires_in":300}` |
| `POST /enrollments` | 下例。保存模式带 SH17 配置的 `If-Match` | 202 `{"job_id":"j1","state":"queued"}` |
| `GET /enrollments/{job_id}` | 无正文 | 200 下例状态对象，含终态结果或错误 |

```json
{
  "probe_id":"p1","expected_fingerprint":"SHA256:…","name":"lab",
  "host":"lab.example","port":22,"user":"ops","connect_timeout":8,
  "mode":"reuse","key_id":"k1"
}
```

`mode` 同 CLI。install 额外必填非空 `password:string`，`key_id` 与 `generate:true` 二选一，其余模式只接受已有 key_id。`port` 为 1–65535，`connect_timeout` 为 1–120 秒。目标名沿用 SH17 新名称规则，保存只允许新增。host 和 user 按启用目标校验，探测和登录仅允许管理员批准的目标范围。探测记录绑定请求者、地址、端口和实际主机公钥，300 秒内单次使用。`trust` 取 `known/unknown/mismatch`。首次需独立核实指纹，冲突禁止继续，实际认证时再次核对绑定公钥。

```json
{
  "job_id":"j1","state":"succeeded","stage":"save","target":"lab",
  "key_id":"k1","key_fingerprint":"SHA256:…","installation":"unchanged",
  "verified":true,"saved":true,"revision":"0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "error":null
}
```

- `state` 为 `queued/running/succeeded/failed`，`stage` 为 `trust/key/install/verify/save`。`target` 为请求别名。未知的 key_id、key_fingerprint 和未提交的 revision 均为 null。`installation` 为 `not_attempted/unchanged/added/unknown`。verify 成功时 saved 仍为 false。
- 受理前按 SH17 HTTP 错误返回，过期探测或重复任务为 409。受理后失败通过状态对象的 `error` 返回 `trust_mismatch/key_invalid/auth_failed/install_failed/verify_failed/config_conflict/store_failed/timeout`，其余时为 null。禁止透传 SSH 输出、密码或异常上下文。
- 试点单进程内存任务，按主机、端口、用户互斥，随机不可预测 ID，仅原操作者可查。终态保留 10 分钟，过期或重启后返回 404。页面先重新读取目标，再验证已有密钥，不自动重发密码。密码只交给本次执行函数，提交后清空输入框，完成或超时释放引用，状态对象从不保存密码。

## 共用 Python 模块与副作用

```python
# 拟新增 enrollment.py，两入口直接调用，Dashboard 不拼接 CLI
def list_keys() -> tuple[KeyView, ...]: ...
def probe(host: str, port: int) -> Probe: ...
def enroll(spec: EnrollmentSpec, *, expected_revision: str | None,
           get_password: Callable[[], str] | None,
           report: Callable[[Progress], None]) -> Result: ...
```

`KeyView/Probe` 对应上表。`EnrollmentSpec` 为经校验的请求去掉密码并带已核实主机公钥，CLI 现场探测并匹配。`Progress` 只含阶段及已知副作用，`Result` 对应终态 JSON（CLI 的 job_id 为 null）。CLI 保存时取开始前的配置版本。网络操作在配置锁外执行。

1. **密钥与信任。** 仅列出专用出站目录内批准的密钥，排除 Gateway 主机密钥。服务端按 ID 解析，使用前复核属主、无链接、普通文件、0400/0600 和无人值守可用性。生成时独占创建，禁止覆盖。公钥从私钥导出。按主机及端口构造受管 known_hosts，非 22 端口用 `[host]:port`。验证用私有临时文件，保存时引用已验证的持久文件，禁止覆盖冲突记录。
2. **一次性安装。** 用 AsyncSSH 限定选定公钥、关闭 Agent 并固定主机公钥做认证测试，已通则跳过密码。仅在 install 且明确收到公钥认证拒绝时，才通过 AsyncSSH 建立一次独立密码会话。按认证阶段的异常类型判断，超时、指纹错误或普通预检失败均不得触发密码回退。固定写入目标用户授权文件，校验目录、文件和属主，拒绝链接，保持目录 0700、文件 0600。按公钥内容去重，保留其他行、注释和限制选项，不追加同钥无限制副本。结果不明标记 unknown，关闭密码会话。
3. **验收与提交。** 选择 `kind == "hub_local"` 的 provider 名，构造 `enabled=True` 的候选 Target，含 host、port、user、connect_timeout、identity_file、known_hosts_file 和强制严格校验。放入候选 `HubConfig.targets` 后调用 `preflight_target(target, candidate)`。仅 `status == "connected"` 通过，现有 `.ok` 也接受 skipped，不能用作验收。保持 BatchMode、公钥限定与禁用 Agent。保存模式对最终文件复验后调用 `commit(path, expected_revision, AddTarget(target))`，冲突不覆盖。成功后由向导将 revision 加上双引号作为 If-Match 调用 SH17 `POST /api/v1/configurations/sessions`，独立完成部署。
