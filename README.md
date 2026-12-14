# agent-bridge

面向多平台 AI 编程助手的按需跨平台协作桥接层（纯 Python 3.10+ 标准库，零第三方运行时依赖）。当前 v0.1 已完整实现并实测 **macOS 与 Linux 下 `Antigravity (Gemini) → 原生 Codex CLI (GPT)`** 链路（含 nvm/npm/cargo 寻址、同目录 Node `PATH` 绑定及 Seatbelt / `bwrap` + `seccomp` 沙箱），顶层协议与 `adapters/` 注册表采用平台中立设计，供后续扩展 Windows 及其他 Agent 平台（Claude Code、ACP 等）。

## 核心机制

1. **显式触发、两层并行与按载体分流**：宿主默认使用本平台的原生 subagent；用户明确要求跨平台协作时，主控可通过 `--new-worktree <slug>` 为相互独立的模块创建单独的工作树。Codex 默认由 `gpt-6.3-astra` 负责 `B2` 独立方案/审查及 `B3` 核心实现（含底层代码与冻结真值输入下的复杂 Sheets 公式建模、单文件 HTML5 状态机交互组件、Slides 元素级排版，人读散文与对外沟通由主控 Gemini 独占定稿），编码时可在同一工作树内调度 Terra 和 Luna 协助实现与测试。
2. **三层无挂起控权与单窗口提权**：只读任务强制内核级 `-s read-only`，编码任务在隔离 worktree 内使用 `-s workspace-write` 且全程 `approval_policy="never"` 不挂起；遇到确需越界的操作（装包、外网、外部目录），被调端按契约输出 `[NEEDS_APPROVAL]` 并保留 `session_id` 退出，由主控 Agent 在用户唯一主窗口请示获批后 `resume` 续跑。
3. **防风控护栏与载荷分流**：剥离宿主会话环境变量并注入 `AGENT_BRIDGE_ACTIVE=1` 阻止跨平台死循环回环；基于跨进程文件锁限制全局活跃并发（默认 ≤3）与失败后 300 秒冷却期；将 `--json` 完整过程事件流落盘至临时日志目录，仅向主控端 `stdout` 返回结构化精简回执，并在写任务改动 >120 行时自动触发原生 `B5` 代码消肿守门提示。

## 快速安装与验证（macOS / Linux）

```bash
# 挂载符号链接至 Antigravity 技能目录
python3 scripts/install.py

# 运行格式检查与核心机制单元测试
ruff check .
pytest
```

## 跨操作系统移植清单（macOS / Linux 已完成，Windows 待实机补齐）

当前代码已在 **macOS** 与 **Linux** 实机验证通过；后续在 Windows 机器完善时，按以下 4 个精确触点适配并补跑实机冒烟测试：

| 适配触点 | 代码位置 | macOS / Linux 现役实现 | Windows 待补齐要点 |
| --- | --- | --- | --- |
| **1. CLI 二进制探测与启动包装** | `agent_bridge/adapters/codex.py` (`resolve_binary`, `check_health`, `invoke`) | `CODEX_BIN` → `PATH` → ChatGPT.app / `NVM_BIN` / `NVM_DIR`（按版本号降序） / npm / local / cargo / pnpm / homebrew / `/usr/local/bin`；启动子进程时以 `.absolute().parent` 前置注入 `PATH` 绑定同目录 Node | 补充 `%LOCALAPPDATA%\Programs\...`、`%APPDATA%\npm\codex.cmd` 探测；对 `.cmd`/`.ps1` 走对应解释器启动，保留 `stdin` 传参避开 `cmd.exe` 8191 字符截断，子进程环境显式设 `PYTHONUTF8=1` |
| **2. 跨进程状态文件锁** | `agent_bridge/state.py` (`_state_lock`, `envs.state_dir`) | POSIX `fcntl.flock(LOCK_EX)`，状态目录 `$XDG_CONFIG_HOME` / `~/.config/agent-bridge`（注意 NFS 挂载目录锁兼容性） | `fcntl` 不可用时分支切换 `msvcrt.locking`（锁定首字节并带超时重试）；状态目录默认指向 `%LOCALAPPDATA%\agent-bridge`；`_pid_alive` 改用 `OpenProcess` / `tasklist` 校验 |
| **3. 超时/中断整棵进程树回收** | `agent_bridge/adapters/codex.py` (`_terminate_process_group`) | `start_new_session=True` + `os.killpg(SIGTERM -> SIGKILL)` | 分支调用 `taskkill /T /F /PID <pid>` 清理子进程树 |
| **4. 沙箱能力与安装器软链权限** | `agent_bridge/adapters/codex.py`、`scripts/install.py` | macOS Seatbelt / Linux Landlock 或 `bwrap` + `seccomp` 执行 `-s read-only \| workspace-write`；`Path.symlink_to` | Windows 无 Seatbelt 时保留 `worktree.snapshot_violations` 只读前后快照双保险；未开开发者模式无软链权限时 `install.py` 自动回退 `--copy` |

## 扩展新 Agent 平台（如 Claude Code / ACP）

1. 在 `agent_bridge/adapters/` 下新建模块（例如 `claude.py`），实现 `AgentAdapter` 协议的 `default_model()`、`check_health()` 与 `invoke()`（映射 `B2`–`B6` 默认模型、`--permission-mode` 沙箱与 `--resume` 会话 ID 解析）。在适配器的 `retired_models` 中列出恢复会话时应改用当前默认模型的旧型号。没有退役型号时设为 `frozenset()`。
2. 在 `agent_bridge/adapters/__init__.py` 的 `ADAPTER_REGISTRY` 字典新增一行 `"claude": ("agent_bridge.adapters.claude", "ClaudeAdapter")` 即可通过 `--to claude` 调用。
