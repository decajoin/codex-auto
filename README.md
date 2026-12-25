# codex-auto — Codex CLI 多账号自动调度工具

面向 **OpenAI Codex CLI** 的本地多账号统一调度入口、共享会话管理、一键更新与定时错峰预热工具。
**支持 1 ～ N 个账号动态配置**，Python 3.11+ 标准库实现，零第三方依赖。

## 核心特性

- **实时真实额度查询**：通过 `codex app-server --stdio` 并发拉取所有已配置账号的 5h / 周真实限额，不使用过期缓存。
- **自动评分选号**：结合短周期与周剩余百分比、60 分钟内刷新优先分、自定义权重与运行任务惩罚自动选号。
- **共享历史与跨账号交接**：通过共享 `sqlite_home` 统一管理所有账号的历史会话，内置 `fzf` 搜索选择器（支持 `Enter` 自动选号、`Ctrl-A` 查额度选账号、`Ctrl-S` 实时查额度并直接选号恢复、`Ctrl-R` 改名、`Ctrl-Y` 归档、`Ctrl-Z` 撤销）和 `switch` 跨账号无缝接管。
- **配置驱动的定时错峰窗口**：`codex-window-schedule` 按 `settings.json` 的时点自动预热空闲 5h 窗口，支持整点或 `HH:MM`（如 `"08:30"`），增删账号无需修改代码。
- **全账号原子更新**：`codex-auto update` 自动识别共享或独立的 standalone 安装，从 GitHub Releases 下载并校验后原子切换，失败自动回滚。

---

## 环境要求

- Linux / macOS（使用 `fcntl.flock`、`ZoneInfo`）
- Python 3.11+（`codex-auto update` 安全解包需 Python 3.11.8+）
- 已安装 Codex CLI（若需 `update` 功能，需带 `codex-package.json` 的 standalone 安装）
- 可选：`fzf`（用于 `codex-auto resume` 交互式搜索；未安装或窄屏自动回退为纯文本列表）

---

## 快速开始

### 1. 克隆仓库并创建本地配置

```bash
git clone https://github.com/decajoin/codex-auto.git codex-auto
cd codex-auto
cp settings.example.json settings.json
```

> `settings.json` 与 `.state/` 已加入 `.gitignore`，不会被提交到 Git。

### 2. 准备各账号的独立 `CODEX_HOME` 与共享 SQLite 目录

为每个账号使用独立的 `CODEX_HOME` 完成一次 ChatGPT 登录，并准备共享的 `sqlite_home`（用于跨账号恢复与切换会话）：

```bash
mkdir -p ~/.codex-shared/sqlite ~/.codex-accounts/acc1 ~/.codex-accounts/acc2

CODEX_HOME=~/.codex-accounts/acc1 codex login
CODEX_HOME=~/.codex-accounts/acc2 codex login
```

### 3. 安装全局命令软链

```bash
chmod +x codex_auto.py window_schedule.py
sudo ln -sfn "$(pwd)/codex_auto.py" /usr/local/bin/codex-auto
sudo ln -sfn "$(pwd)/window_schedule.py" /usr/local/bin/codex-window-schedule
```

验证实时额度查询：

```bash
codex-auto status
```

---

## 配置方式 & 动态调整账号数量（1 ～ N 个账号）

所有账号数量、路径、权重、显示名/别名以及定时错峰时点**全部通过 `settings.json` 配置**，增删账号无需修改任何 Python 代码。

### 完整配置示例（`settings.example.json`）

```json
{
  "binary": "~/.codex-shared/packages/current/bin/codex",
  "sqlite_home": "~/.codex-shared/sqlite",
  "model": "gpt-6.1-sol",
  "effort": "medium",
  "min_remaining_percent": 5,
  "refresh_priority_minutes": 60,
  "busy_penalty": 20,
  "query_timeout_seconds": 30,
  "accounts": {
    "acc1": {
      "home": "~/.codex-accounts/acc1",
      "weight": 1.0,
      "label": "private",
      "aliases": ["1", "personal"]
    },
    "acc2": {
      "home": "~/.codex-accounts/acc2",
      "weight": 1.0,
      "label": "team1",
      "aliases": ["2"]
    },
    "acc3": {
      "home": "~/.codex-accounts/acc3",
      "weight": 1.0,
      "label": "team2",
      "aliases": ["3"]
    }
  },
  "schedule": {
    "timezone": "Asia/Shanghai",
    "slots": {
      "acc1": ["07:00", "12:00", "17:00"],
      "acc2": ["08:30", "13:30", "18:30"],
      "acc3": ["10:00", "15:00"]
    }
  }
}
```

### 关键字段说明

| 字段 | 说明 |
| :--- | :--- |
| `binary` | `codex` 可执行文件路径（支持 `~` 与相对路径） |
| `sqlite_home` | 全部账号共用的共享会话数据库目录（存放 `state_5.sqlite`） |
| `model` / `effort` | 默认模型与默认推理强度（`low` / `medium` / `high` / `xhigh`） |
| `min_remaining_percent` | 低于等于该剩余百分比的窗口会被跳过（默认 `5`） |
| `refresh_priority_minutes` | 距离刷新小于该分钟数时增加刷新优先分（默认 `60`） |
| `busy_penalty` | 该账号每有 1 个运行中任务扣除的分数（默认 `20`） |
| `accounts.<id>.home` | 该账号的 `CODEX_HOME` 目录路径（支持 `~`） |
| `accounts.<id>.weight` | 账号权重（可选，默认 `1.0`；不同套餐容量可按需调整） |
| `accounts.<id>.label` | 终端输出展示名称（可选，默认同 `<id>`） |
| `accounts.<id>.aliases` | `--account` 支持的简写别名列表（可选） |
| `schedule.timezone` | 定时预热时区（默认 `Asia/Shanghai`） |
| `schedule.slots` | 每个账号的触发时点列表，支持 `"HH:MM"` 或整数小时（如 `"08:30"`、`7`） |

### 动态增加账号（例如扩展到 4 个或 N 个）

1. 登录新账号：
   ```bash
   mkdir -p ~/.codex-accounts/acc4
   CODEX_HOME=~/.codex-accounts/acc4 codex login
   ```
2. 在 `settings.json` 的 `accounts` 和 `schedule.slots` 中新增该账号：
   ```json
   "acc4": {
     "home": "~/.codex-accounts/acc4",
     "weight": 1.2,
     "label": "team3",
     "aliases": ["4"]
   }
   ```
   并在 `schedule.slots` 中加上对应错峰时点（如 `"acc4": ["11:00", "16:00"]`）。
3. 执行 `codex-auto status` 立即生效；运行中的 `codex-window-schedule` 守护进程也会自动读取最新配置。

### 动态删减账号

直接从 `settings.json` 的 `accounts` 与 `schedule.slots` 移除对应条目即可，账号目录与共享会话历史不会被删除。

---

## 常用命令

```bash
codex-auto status                              # 查询所有已配置账号的真实额度
codex-auto status --json                       # 机器可读 JSON 输出
codex-auto                                     # 自动选择账号，启动交互界面
codex-auto --account team1                     # 指定账号（支持账号 ID、label 或 alias）
codex-auto --dry-run                           # 只展示选择与启动参数
codex-auto resume                              # fzf 搜索恢复（Enter 自动恢复 / Ctrl-A 查额度选账号 / Ctrl-S 状态与快速选号 / Ctrl-R 改名 / Ctrl-Y 归档 / Ctrl-Z 撤销）
codex-auto resume <会话UUID>                    # 优先沿用原账号恢复
codex-auto resume --last                       # 恢复当前目录最近的会话
codex-auto switch <会话UUID>                    # 排除旧账号，选择其他可用账号交接
codex-auto switch <会话UUID> --account team2    # 指定交接目标
codex-auto sessions                            # 查看会话归属与活跃任务
codex-auto prime --account acc1 --dry-run      # 只查询是否适合启动 5h 窗口
codex-auto prime --account acc1                # 仅在疑似空闲时发一次极小只读请求启动窗口
codex-auto update --dry-run                    # 查看各账号 standalone 安装位置与版本，不联网
codex-auto update                              # 全部账号一起更新到最新稳定版
codex-auto update --version 0.167.2            # 全部账号一起安装指定稳定版
```

原生 Codex 参数与提示词放在 `--` 之后：

```bash
codex-auto --model gpt-6.1-sol --effort medium --cwd /path/to/project -- '检查项目'
codex-auto exec --cwd /path/to/project -- --skip-git-repo-check '只回复 OK'
codex-auto resume <会话UUID> --exec -- --skip-git-repo-check '继续'
```

### 定时错峰窗口（`codex-window-schedule`）

```bash
codex-window-schedule start    # 启动后台守护进程（轮询间隔 5 秒，不补跑、不重试）
codex-window-schedule status   # 查看进程状态、时间表、下次时点及最近执行结果
codex-window-schedule check    # 只查看，不启动
codex-window-schedule stop     # 停止后台守护进程
```

---

## 选择逻辑、状态与边界

- **选择公式**：
  ```text
  (min(5h 剩余%, 周 剩余%) + 刷新优先分) × weight − 运行任务数 × busy_penalty
  ```
  其中 60 分钟内刷新的窗口获得 `剩余% × (1 − 距离刷新分钟数 / refresh_priority_minutes)` 的刷新优先分。
- **并发与交接保护**：
  - 已知会话 ID 使用 `flock` 防止多个统一入口进程并发操作；先退出旧客户端再执行 `switch`。
  - 交互模式默认加 `--no-daemon` 防止接入其他账号的后台进程；启动时清除继承的 `OPENAI_API_KEY` / `CODEX_API_KEY` / `OPENAI_BASE_URL`。
- **隐私安全**：运行状态仅保存在 `.state/`（不进 Git），只记录账号 ID、身份哈希、会话 UUID 与退出码，不保存凭据、邮箱、提示词或模型回复。

## 运行单元测试

```bash
python3 -m unittest -v test_router.py test_prime.py test_schedule.py test_update.py
```

## License

MIT
