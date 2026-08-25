# 抖音云端续火花 · 多用户改造设计文档

- 日期：2026-08-24
- 状态：待评审
- 范围：将单账号 Web 服务改造成多用户服务，每位用户独立登录后台、独立管理自己的抖音账号与续火花好友

---

## 1. 背景与目标

当前项目是严格的**单账号**设计：`data/` 下的 `state.json`、`config.json`、`ledger.json`、`runtime.json` 都是全局单份文件，`app.py` 用一个全局 `AUTH_TOKEN` 鉴权，`scheduler.py` 只有一个 `daily_send` 定时任务。

**目标**：改造成**内部工具型多用户服务**（几十到几百个可信家人）。每位用户：

1. 用「邀请码自助注册」创建自己的账号（用户名 + 密码）；
2. 独立登录网页后台；
3. 本地运行 `extract_cookie.py` 生成 `state.json` 后，上传到**自己的**账号（保持现有「本地提取再上传」的安全模型，绝不在服务器输入抖音账号密码）；
4. 独立管理自己的抖音好友、发送时间、发送内容，互不干扰。

**非目标（YAGNI）**：不做对外防滥用、计费、邮箱验证、找回密码、OAuth 第三方登录、多语言。

---

## 2. 现状架构（单账号）

| 数据 | 文件 | 读写模块 |
|---|---|---|
| 登录态 | `data/state.json` | `automation` / `browser` / `sender` / `harvester` |
| 配置 | `data/config.json` | `config` |
| 好友台账 | `data/ledger.json` | `ledger` |
| 运行状态 | `data/runtime.json` | `runtime` |
| 日志 | `data/logs/app.log` | `runtime.setup_logging` |

- `app.py`：FastAPI，全局 `AUTH_TOKEN` 鉴权（`_check_auth`），全局 `run_lock` / `contacts_fetching` / `harvesting` 并发控制，PID 单实例锁。
- `scheduler.py`：单 `BackgroundScheduler`，`daily_send`（含抖动 sleep）+ `weekly_harvest` + `retry_send`。
- `browser.open_browser(state_path=...)` 已支持按路径传入登录态；`harvester.collect_short_id_map(state_path=...)` 同样已支持。其余模块全部硬编码 `DATA_DIR` 固定路径。

---

## 3. 目标架构（总体）

三层改造：**存储层**（数据按用户隔离）+ **鉴权层**（登录/注册/邀请码）+ **调度层**（每人独立定时）。

```
data/
├── users.json              # 账号库
├── invite_codes.json       # 邀请码库
└── users/
    └── <uid>/              # 每用户独立目录
        ├── state.json      # 该用户抖音登录态（上传得到）
        ├── config.json     # 该用户发送时间/消息/勾选/风控参数
        ├── ledger.json     # 该用户好友台账
        └── runtime.json    # 该用户运行状态/历史
```

新增 `core/auth.py`（账号库、邀请码、token 签发与校验）、`core/worker.py`（全局浏览器信号量 + 每用户锁）。改造 `core/config.py`、`core/ledger.py`、`core/runtime.py`、`core/automation.py`、`core/scheduler.py`、`core/sender/creator_channel.py`，让它们按 `user_dir` 工作。

---

## 4. 数据模型与存储

存储采用**纯 JSON 文件**（与现有风格一致，零新依赖）。所有写操作通过 `threading.Lock` 串行化，读操作直接读文件并做异常兜底（沿用现有模式）。

### 4.1 账号库 `data/users.json`

```json
{
  "<uid>": {
    "id": "<uid>",
    "username": "alice",
    "password_hash": "<hex>",
    "salt": "<hex>",
    "is_admin": false,
    "created_at": "2026-08-24T10:00:00+08:00"
  }
}
```

- `uid`：`uuid4().hex`（32 位 hex 字符串），作为主键与目录名。
- 密码哈希：`hashlib.pbkdf2_hmac('sha256', password, salt, 200_000)`，每用户随机 16 字节 `salt`。
- `username` 唯一、小写存储、`[a-z0-9_]{3,32}`。

### 4.2 邀请码库 `data/invite_codes.json`

```json
[
  {
    "code": "SPARK-FAMILY-2026",
    "created_at": "2026-08-24T10:00:00+08:00",
    "used_by": null,
    "used_at": null
  }
]
```

- 邀请码由管理员生成，`secrets.token_urlsafe(12)`（约 16 字符随机串）。
- 注册成功后标记 `used_by`/`used_at`（一次性，不可复用）。
- 保留作废能力：`disabled: true` 字段（可选）。

### 4.3 每用户目录 `data/users/<uid>/`

每个文件结构与现有单账号文件**完全相同**，只是路径换成用户目录。这保证 `extract_cookie.py` 产出的 `state.json`、以及 `config.json`/`ledger.json`/`runtime.json` 的 schema 都不变。

### 4.4 全局技术配置

`DEFAULT_CONFIG` 中与「抖音接口」相关的技术项（`creator_user_detail_path`、`creator_max_scrolls`）对所有用户相同。为减少复杂度，**仍放进每用户的 `config.json`**（默认取 `DEFAULT_CONFIG`），不引入第二层全局配置文件。管理员如需全局调接口路径，可后续再加，本次不做。

---

## 5. 鉴权与会话

### 5.1 token 方案

**HMAC 签名无状态 token**：`base64url(payload) + "." + base64url(hmac_sha256(payload, SECRET_KEY))`，payload 为 `{"uid": ..., "exp": ...}`。

- 签发：登录/注册成功时返回；有效期默认 30 天（`SESSION_TTL_DAYS` 环境变量可调）。
- 校验：中间件解包 + 验签 + 查 `exp`。
- **无状态**：服务重启后登录态不失效，无需存 session 文件。
- 密钥：`.env` 的 `SECRET_KEY`；缺省时启动自动生成并写入 `data/secret.key`（跨重启稳定）。

### 5.2 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/auth/register` | `{username, password, invite_code}` → 校验邀请码 → 建号 → 返回 token + 用户信息 |
| POST | `/api/auth/login` | `{username, password}` → 校验 → 返回 token + 用户信息 |
| GET | `/api/auth/me` | 返回当前用户信息（含 `is_admin`） |

### 5.3 鉴权中间件

新增 FastAPI 依赖/中间件，对所有 `/api/*`（除 `/api/auth/register`、`/api/auth/login`、`/api/health`）执行：

1. 从 `X-Auth-Token` header 取 token（沿用现有前端发送方式）；
2. 验签 + 检查过期；
3. 解出 `uid`，注入请求上下文（`request.state.uid` / `request.state.user`）。

替换现有 `_check_auth(token)`（全局 `AUTH_TOKEN`）逻辑。`.env` 中的 `AUTH_TOKEN` 废弃。

### 5.4 管理员 bootstrap

- 首次启动时，若 `users.json` 为空：用 `.env` 的 `ADMIN_USERNAME` / `ADMIN_PASSWORD`（缺省 `admin` / 随机生成并打印到日志）创建 `is_admin=true` 的账号。
- 管理员接口与页面仅 `is_admin` 可用。

### 5.5 管理员接口

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/admin/invite-codes` | 列出邀请码（含是否已用） |
| POST | `/api/admin/invite-codes` | 生成邀请码（可选 `count`） |
| DELETE | `/api/admin/invite-codes/{code}` | 作废邀请码 |
| GET | `/api/admin/users` | 列出所有用户 |
| POST | `/api/admin/users` | 手动创建用户（`{username, password}`） |
| DELETE | `/api/admin/users/{uid}` | 删除用户（含其目录，需二次确认） |

---

## 6. 数据隔离重构（core 模块改造）

给 `config / ledger / runtime / automation` 的**所有公共函数**加 `user_dir: Path` 参数，把模块级常量路径改为基于 `user_dir` 计算。保持默认参数指向旧全局 `DATA_DIR`，使 `run_cli.py` 等 legacy 入口仍可用（见 §11）。

具体改动：

| 模块 | 函数签名变化 |
|---|---|
| `core/config.py` | `load_config(user_dir: Path = DATA_DIR)`、`save_config(cfg, user_dir=DATA_DIR)`；内部 `CONFIG_PATH` → `user_dir / "config.json"` |
| `core/ledger.py` | `load_ledger(user_dir)`、`merge_consumer_contacts(user_dir, contacts)`、`merge_creator_map(user_dir, mapping)`、`import_config_friends(user_dir, friends)`、`get_selected(user_dir)`、`set_selected(user_dir, entries)`、`confirm_join(user_dir, name)`、`update_send_result(user_dir, ...)`、`mark_no_consumer_conversation(user_dir, name)`、`stats(user_dir)`；`LEDGER_PATH` → `user_dir / "ledger.json"` |
| `core/runtime.py` | `load_runtime(user_dir)`、`set_running(user_dir, v)`、`record_run(user_dir, result)`、`record_contacts(user_dir, data)`、`update_runtime(user_dir, **fields)`、`record_harvest(user_dir, d)`、`load_harvest_last(user_dir)`；`RUNTIME_PATH` → `user_dir / "runtime.json"`。日志保持全局单文件 + ring buffer，日志行带 `[uid]` 标记；`/api/logs` 普通用户仅看自己、管理员看全部 |
| `core/automation.py` | `run_send(user_dir, dry_run, only_names)`、`fetch_chat_contacts(user_dir)`、`compute_pending(user_dir)`；`STATE_PATH` → `user_dir / "state.json"`；内部调用 `open_browser(user_dir / "state.json")` |
| `core/browser.py` | 无需改（已支持 `state_path`） |
| `core/sender/creator_channel.py` | `send_first_message(entry, msg, dry_run, playwright, state_path)` 增加 `state_path`；内部 `storage_state=str(DATA_DIR / "state.json")` → `str(state_path)` |
| `core/harvester/creator_map.py` | 已支持 `state_path`；把 `load_config()` 改为 `load_config(user_dir)`（新增 `user_dir` 参数） |

> 注意：`automation.py` 中 `run_send` 里的 `ledger` / `runtime` / `config` 调用都要带上 `user_dir`；`_b_channel_daily` 也要按用户统计（每日通道 B 计数是每用户独立的）。

---

## 7. 调度改造（每用户独立）

### 7.1 每用户一个 job

`scheduler.py` 改为支持多用户：

- `configure(run_func, harvest_func)` 保留，但 `run_func(user_id)` 接收 uid。
- `apply_schedule(user_id)`：为该用户创建/更新 `daily_send_<uid>`（cron，读该用户 config 的 `schedule_time`）与可选 `weekly_harvest_<uid>`。
- `next_run_time(user_id)`、`next_harvest_time(user_id)`、`schedule_retry(user_id, func, delay)`、`cancel_retry(user_id)` 均加 `user_id`。
- 启动时遍历 `users.json` 的所有用户，为每人 `apply_schedule`。
- 用户保存配置时调用 `apply_schedule(uid)` 即时生效。

### 7.2 抖动（jitter）改造

现状 `_daily_job` 在调度线程内 `sleep(0..jitter)`，用户多时会耗尽 APScheduler 线程池。

改为：`daily_send_<uid>` 到点触发后，**立即**用 `DateTrigger` 排一个一次性 job（`run_at = now + uniform(0, jitter)`），由该一次性 job 真正调用 `run_func(uid)` 发消息。调度线程秒释放，长抖动不占线程。

### 7.3 自动运行开关

`auto_run_enabled` 是每用户独立开关（读该用户 config），关闭则定时跳过（手动「立即续火花」不受影响，与现状一致）。

---

## 8. 并发与资源控制

### 8.1 全局浏览器信号量（防 OOM）

Playwright 每个 Chromium 吃几百 MB 内存。新增 `core/worker.py`：

- 全局 `BoundedSemaphore(MAX_CONCURRENT_BROWSERS)`（`.env`，默认 1）。
- 所有开浏览器的动作（发消息、同步好友、creator 采集、通道 B）在 `open_browser` 之前 `acquire`、结束 `release`。
- 代价：同一时间点的用户会排队，实际发送时间顺延（默认 1 并发时，N 个用户依次执行）。

### 8.2 每用户锁（防同用户并发）

用 `dict[uid, Lock]` 维护每用户运行锁，替代现有全局 `run_lock` / `contacts_fetching` / `harvesting`：

- 同一用户同一时刻只能有一个发送/同步/采集任务在跑。
- 不同用户可并发（受 8.1 信号量约束）。
- 若该用户已有任务在跑，返回 409（与现状一致）。

### 8.3 单实例 PID 锁（保留）

现有 `_acquire_instance_lock` 逻辑保留（防多进程重复调度），仅作用域不变（全局单实例）。

---

## 9. API 接口清单

现有接口全部改为按「当前登录用户」的 `user_dir` 工作，并保留路由路径不变（前端改动最小）：

| 方法 | 路径 | 变化 |
|---|---|---|
| GET | `/api/status` | 返回当前用户的 `session_status`/`running`/`next_run` 等 |
| GET/POST/PUT | `/api/config` | 读写当前用户 `config.json` |
| GET | `/api/contacts` | 当前用户联系人 |
| POST | `/api/contacts/fetch` | 当前用户触发同步 |
| GET | `/api/ledger` | 当前用户台账 |
| POST | `/api/ledger/selection` | 当前用户保存勾选 |
| POST | `/api/ledger/harvest-creator` | 当前用户触发采集 |
| GET | `/api/ledger/stats` | 当前用户统计 |
| PUT | `/api/ledger` | 当前用户批量更新 |
| POST | `/api/run` | 当前用户立即续火花 |
| POST | `/api/reset-running` | 当前用户强制重置 |
| POST | `/api/upload-state` | 上传 `state.json` 到**当前用户目录** |
| GET | `/api/logs` | 日志行带 `[uid]`；普通用户返回自己、管理员返回全部 |

新增鉴权接口见 §5.2，管理员接口见 §5.5。

---

## 10. 前端改造（`static/index.html`）

- 新增**登录/注册页**（注册需邀请码），未登录时显示。
- 登录成功后 token 存 `localStorage`，所有 fetch 带 `X-Auth-Token`（现有前端已用此 header，复用）。
- 新增**管理员页**（邀请码管理、用户管理），仅 `is_admin` 显示入口。
- 现有「好友与消息 / 定时与风控 / 运行日志」页面不变，数据源自动切到当前登录用户。
- 上传 `state.json` 入口移到当前用户自己的页面（复用现有 `/api/upload-state`，token 已带 uid）。

---

## 11. 迁移与兼容

- **老数据迁移**：启动时检测到旧全局 `data/state.json` / `config.json` / `ledger.json` / `runtime.json` 存在且对应 admin 用户目录为空 → 自动拷贝进第一个管理员账号的 `data/users/<admin_uid>/`，并重命名旧文件（`.migrated` 后缀），避免覆盖。
- **`run_cli.py` / 旧 `.bat` 脚本**：保留，`core` 各函数默认参数指向全局 `DATA_DIR`，单账号本地模式仍可用。对多用户服务器不是主路径，标记 legacy。
- **`extract_cookie.py`**：无需改，家人本地生成 `state.json` 后登录网页上传。
- **`sync_to_server.py` / `4.同步登录态到服务器.bat`**：面向旧单账号服务器；多用户路径改为「登录网页上传」。保留不动，文档注明。

---

## 12. 部署与环境变量

`.env` 新增：

```
SECRET_KEY=                # 会话签名密钥（缺省自动生成写入 data/secret.key）
ADMIN_USERNAME=admin       # 首启创建的管理员账号
ADMIN_PASSWORD=            # 管理员初始密码（缺省随机生成打印到日志）
MAX_CONCURRENT_BROWSERS=1  # 全局浏览器并发数
SESSION_TTL_DAYS=30        # 登录态有效期
```

移除/废弃 `AUTH_TOKEN`（保留兼容读取但不再作为主要鉴权，或直接删除并在文档注明）。

---

## 13. 测试与风险

### 13.1 测试点

1. 注册/登录/登出流程；邀请码一次性、错误邀请码被拒。
2. 不同用户数据隔离：A 上传的 state / 勾选 / 配置不影响 B。
3. 每用户调度：A 设 21:00、B 设 22:00，各自触发。
4. 并发：同一用户重复点「立即续火花」返回 409；不同用户受信号量排队。
5. 登录态过期提示只影响对应用户。

### 13.2 风险与缓解

| 风险 | 缓解 |
|---|---|
| 用户多、同时间点发送导致排队 | 信号量串行化；文档说明顺延预期；可调 `MAX_CONCURRENT_BROWSERS` |
| 抖音对「多账号同机房 IP」风控 | 内部工具、账号同属可信家庭；文档保留原有免责声明；建议小号先试 |
| JSON 并发写 | 每用户独立文件 + 锁；users.json 低并发写 + 锁 |
| 重构面广、易漏改 | 全局搜 `DATA_DIR`/`STATE_PATH`/`load_config()` 逐点核对；改完跑一遍 dry-run |

---

## 14. 非目标（本次不做）

- 对外注册防滥用、邮箱/手机验证、找回密码、计费
- OAuth / 第三方登录
- SQLite 数据库（若后续需要可平滑迁移，本版保持 JSON）
- 网页内扫码登录（用户已确认走「本地提取再上传」）
- 多实例/分布式部署（单服务器单实例足够）
