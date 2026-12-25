# Remote Claude Dispatcher · 远程 Claude Code 静默调度与代码同步 (`v1.2.0`)

> **提供一种给本地 Antigravity 等 Agent 挂上远程 Claude Code（含 Opus）额度的工程方案**  
> **零第三方依赖（纯 Python 3 标准库） · 100% MIT 开源 · 17 项自动化测试覆盖**  
> ⚠️ **上手门槛与风控提醒**：本技能由作者在 Google Play 订阅 Claude 会员并接入本地 Mac 实测跑通后封装，**需要一定的 Linux / SSH / 环境部署基础，新手小白不建议使用**，以免配置不当或滥用触发订阅账号风控。

📖 [English README](./README_EN.md) ｜ [SKILL.md](./SKILL.md) ｜ [安全与防串台核查清单](./references/security_checklist.md) ｜ [配置模板](./assets/config.env.example)

---

## 🚀 使用说明

### 1. 上手前准备：账号与环境纯净度、硬件清单、网络基础及两端配置（必看）

- **首要前提：合规账号与环境纯净度（防风控核心）**：
  - **必须先拥有一个可正常使用的 Claude 账号**（个人订阅会员或按量计费 API 账号）。
  - **区域与环境严格一致**：远程独立执行设备的**物理/机房所在位置、IP 归属地、系统时区、系统语言（Locale）**等，应与该 Claude 账号的归属区域保持一致，避免跨区跳 IP 触发风控。
  - **保持远程设备纯净**：该远程独立执行设备上**不可安装飞书、微信、QQ 等中国大陆常用应用**，建议作为纯粹的海外开发/执行主机专用，不混装日常办公聊天软件。
- **硬件 / 设备清单（共 2 台设备）**：
  - **本地控制端**：你的日常主力电脑（macOS / Linux，已安装 Antigravity、WorkBuddy、Cursor 等支持 Skill 的本地 AI Agent）。
  - **远程执行端**：一台独立的远程设备（Linux 云服务器 / 海外 VPS / 独立 Linux 主机），专门用于隔离运行 Claude Code CLI。
- **网络环境基础**：
  - **本地 → 远程连通**：本地电脑可通过 **SSH 密钥免密登录** 稳定直连远程主机（公网 IP、域名或局域网均可，建议配好防火墙与固定访问规则）。
  - **远程 → Claude 网络**：远程执行端需具备与账号归属区域一致的稳定 Anthropic（Claude）官方网络访问环境。
- **开发与实测环境 & 各系统支持说明**：
  - **开发实测环境**：本技能全部开发、自动化测试与真机实测均在 **macOS（Apple Silicon arm64）+ 远程 Linux 主机** 下完成。
  - **macOS / Linux（完整支持）**：原生支持 `init / doctor / projects / run / sync` 全部功能。
  - **Windows 10/11（强烈推荐 WSL2）**：在 **WSL2（如 Ubuntu）** 中可 100% 完整使用全部功能（含 `sync`）。
  - **原生 Windows（PowerShell / CMD）**：`v1.2.0` 已适配 Windows `msvcrt` 排他锁与本地文件校验，可直接使用 Windows 自带 OpenSSH 运行 `init / doctor / projects / run`；如需 `sync` 增量同步，请安装 MSYS2 / cwRsync 或改在 WSL2 中运行（原生 Windows 无 POSIX `0600` 位，请确保当前 Windows 用户目录 ACL 仅限本人访问）。
- **本地控制端配置**：
  - 安装 **Python 3.9+**、**OpenSSH 客户端（`ssh`）**、**`rsync`**（macOS / Linux / WSL2 默认或通过 Homebrew / apt 安装；原生 Windows 10/11 已自带 OpenSSH，仅 `sync` 需额外装 `rsync`）。
  - 配置好免密 SSH 私钥，并提前手动连一次远程主机（或执行 `ssh-keyscan`），确保远程主机指纹已写入本地 `~/.ssh/known_hosts`（本工具默认开启 `StrictHostKeyChecking=yes` 与 `BatchMode=yes`，绝不接受交互式输密码）。
- **远程执行端配置**：
  - 安装 **OpenSSH 服务端**（开启密钥认证）、**`rsync`**。
  - 创建一个**独立的非 `root` Linux 用户**（如 `claude`，本工具严禁以 `root` 运行）。
  - 在该非 `root` 用户下安装并登录好官方原版 **`claude` CLI**（重度自动化或团队使用强烈建议配置按量计费的 `ANTHROPIC_API_KEY`）。
  - 提前建好两个归属该用户的目录：常驻项目根目录（如 `/data/projects`）与临时任务目录（如 `/data/scratch`）。

### 2. 1 分钟初始化本地配置与环境体检（隐私与技能包彻底分离）

```bash
git clone https://github.com/Gaoqian-lab/remote-claude-dispatcher.git
cd remote-claude-dispatcher

# 1. 在本机独立目录生成配置模板（~/.config/remote-claude/config.env，强制 0600 权限）
python3 scripts/rcd.py init

# 2. 按注释填入远程主机 IP、SSH 端口、非 root 用户名、远程 claude 路径与项目根目录
nano ~/.config/remote-claude/config.env

# 3. 只读体检：核查本机 ssh / rsync、配置文件 0600 权限及远程密钥连通性
python3 scripts/rcd.py doctor
```

### 3. 多项目目录隔离与防串台静默派活

```bash
# 查看远程已有项目目录（只读，避免重复建目录）
python3 scripts/rcd.py projects

# 常驻项目派活（先加 --dry-run 预览，确认后去掉 --dry-run 静默执行）
python3 scripts/rcd.py run --project my_app --prompt "实现接口并补齐单测" --dry-run
python3 scripts/rcd.py run --project my_app --prompt "实现接口并补齐单测"

# 临时任务隔离（自动分配带时间戳的独立 scratch 目录）
python3 scripts/rcd.py run --project quick_check --scratch --prompt "审查配置文件安全性"

# 同项目续聊（自动校验本地 history.jsonl，严禁跨项目续聊）
python3 scripts/rcd.py run --project my_app --resume <session_id> --prompt "修复边界用例"
```

### 4. `rsync` 安全增量拉取代码回本机

```bash
# 先预览变更列表（不写入本地目录）
python3 scripts/rcd.py sync --project my_app --local ./my_app --direction pull --dry-run

# 确认无误后拉取干净源码
python3 scripts/rcd.py sync --project my_app --local ./my_app --direction pull
```

- **内置敏感文件保护**：强制仅同步普通文件与目录（禁用软链、设备文件与属主/权限覆盖），内置不可绕过的排除清单，自动保护 `.env*`、`*.db*`、`*.sqlite*`、`*.pem`、`*.key`、`id_rsa*`、`id_ed25519*`、`.git`、`node_modules/`、`__pycache__/`、`data/`。
- **防误删门禁**：真删除必须显式加 `--confirm-delete`，且受 `--max-delete` 上限保护（默认 50）。

### 5. 防并发锁与账号防风控守则（重要）

- **本机排他防并发锁（`run.lock`）**：每次 `run` 自动抢占 `~/.config/remote-claude/run.lock`（精确 `0600` + `O_NOFOLLOW` + `fcntl.flock`），从物理上拦截同一本机多个会话并发轰炸（返回 `concurrent_run_blocked`）。注：该锁仅约束共享同一锁文件的本机调用，不限顺序调用频率；如 SSH 超时，本地锁会释放而远端进程状态需人工核查。
- **仅限人工单次触发**：只在你明确下达任务时单次调用，**严禁**放进 `cron` 定时任务、后台看门狗或自动死循环重试。
- **官方原版 CLI 与计费合规**：本工具仅调用远程未修改的官方 `claude -p`，**绝不提取、转发或伪造 OAuth Token**；高频批处理、CI/CD 或团队使用请配置官方按量计费的 **`ANTHROPIC_API_KEY`**（或 AWS Bedrock / Google Vertex AI）。

---

## 💡 核心安全设计

- **加固无弹窗 SSH**：强制 `BatchMode=yes`、`ForwardAgent=no`、`ForwardX11=no`、`ClearAllForwardings=yes`、`RequestTTY=no`、`StrictHostKeyChecking=yes`；提示词全程通过 SSH `stdin` 传输，不暴露在命令行参数与 `ps` 中。
- **严禁 `root` 执行**：`RCD_REMOTE_USER` 禁止为 `root`，远端命令实时校验 `id -u != 0`。
- **Fail-Closed 权限门禁**：`config.env`、`history.jsonl`、`run.lock` 均拒绝软链、非当前属主与非安全权限。

---

## 🧪 运行自动化测试

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s scripts -p "test_*.py" -v
```

---

## ⚠️ 免责声明

本技能仅提供标准的 SSH 远程命令调度与 `rsync` 代码同步工具，不内置、不收集、不中转任何用户的服务器凭据、代码或模型账号信息。使用者须具备相应的服务器与网络运维能力，自行确保远程主机环境纯净与安全，并严格遵守 Anthropic（Claude）及相关服务商的使用条款；因违规高频调用、环境不一致导致账号被风控封禁、同步误覆盖文件或服务器配置不当造成的任何损失，均由使用者自行承担。

## License

MIT — see [LICENSE](./LICENSE).
