---
name: agent-bridge
description: 按需跨平台 Agent 桥接调度（当前支持 Antigravity 调原生 Codex CLI，架构预留多平台 Adapter 扩展）。默认使用当前宿主的同平台原生 subagent；仅当用户显式声明跨平台协作（如“用 GPT / Codex 开发”“让 Astra / GPT 审一下方案或改动”）时使用。不触发：用户未点名跨平台的常规编码、调研、文档写作或同平台子任务派发。
metadata:
  version: "0.1.0"
---

# Agent Bridge

在保持默认同平台原生 subagent 路由的前提下，为显式声明的跨平台协作提供**独立 `git worktree` 隔离、内核沙箱无挂起控权、并发与 300s 失败冷却防风控、日志与回执物理分流、以及单窗口 `[NEEDS_APPROVAL]` 代理提权**。

## 触发与拓扑纪律

1. **显式触发**：仅在用户明确指定跨平台模型或工具（如“用 GPT 开发”“让 Astra 盲出一份方案 / 审 diff”）时调用本技能；未声明时一律走宿主原生 `invoke_subagent`。
2. **两层混合并行拓扑**：
   - **跨模块正交任务**：由主控 Gemini 在顶层按 `1 正交任务 = 1 --new-worktree <slug> = 1 异步桥接进程` 并行扇出（全局活跃上限默认 3 路）；
   - **单模块紧耦合迭代**。负责核心实现的 `gpt-6.3-astra` 可在同一 worktree 内按需调度原生 subagent（如 `gpt-6.1-terra` / `gpt-6-luna`），禁止回调跨平台桥接。
3. **零轮询异步等待**：在 Antigravity 中通过 `run_command`（`WaitMsBeforeAsync: 5000`，设 `NotificationTimeoutSeconds`）发起桥接命令后**直接推进独立工作或结束当前回合**，依靠宿主进程退出事件反应式唤醒，严禁轮询状态。
4. **按载体分流的单向防火墙与 `B5` 消肿衔接**：
   - **散文与沟通主权归主控，结构化富工具产物开放委托**：面向用户的沟通、飞书 Docx 技术长文/博客/周报/导读定稿与科研实验图表判读由主控 Gemini（Carbon / Neon）独占；而**复杂飞书 Sheets 公式建模与图表、离线单文件 HTML5 状态机交互组件（含 UI 截图转前端）、飞书 Slides 元素级 XML 排版**及底层核心代码可经 `core-implement` 委托 `gpt-6.3-astra` 构建。委托富工具产物时必须在任务文件中**冻结传入已核实的原始 CSV/JSON 真值与核心结论**（防 Astra 编造数字或引用幻觉），交付后对 Sheets 跑 `+formula-verify` 验真。
   - 当写任务 `git diff` 超过 **120 行**（回执提示 `[ACTION_REQUIRED: B5 DIFF SANITIZE & VERIFY]`）时，主控派发一个 **Antigravity 原生 `self` subagent**（主会话为 Neon 用 `inherit`，为 Carbon 用 `pro` 或 `flash`）进入该 worktree 剔除无依据 `except`/静默 fallback/兼容 shim、运行 `ruff` 并复跑明暗双卷测试，向主控回传 ≤30 行净荷摘要后再合入主分支。

## 原子行为与思考强度（Effort）

| `--behavior` | 代码 | 默认沙箱 | Codex 默认模型 | 基线 `--effort` | 适用场景与 `+1` 升档（`--escalate`）条件 |
| --- | --- | --- | --- | --- | --- |
| `blind-plan` | `B2` | `read-only` | `gpt-6.3-astra` | `high` | 无锚定独立盲出架构方案（并发/形式化不变量加 `--escalate` 升 `xhigh`；最多 2 轮） |
| `review` | `B2` | `read-only` | `gpt-6.3-astra` | `high` | 对抗性逻辑与并发漏洞挑刺，自动附 `git diff`（只报有具体触发序列的高/中危漏洞；最多 2 轮） |
| `core-implement` | `B3` | `workspace-write` | `gpt-6.3-astra` | `high` | 核心模块长链编码与自测，或冻结真值输入下的复杂 Sheets 公式建模 / 单文件 HTML5 状态机组件 / Slides 元素级排版（代码推荐 `--new-worktree` 隔离；仅首轮受阻且收敛后 `resume --escalate` 升 `xhigh`） |
| `routine-implement` | `B4` | `workspace-write` | `gpt-6.1-terra` | `medium` | 常规模块实现、局部修复与辅助单测（多状态联动加 `--escalate` 升 `high`） |
| `batch-run` | `B6` | `read-only` | `gpt-6-luna` | `low` | 确定方案的批量命令运行与提取（默认 `--ephemeral`，锁死 `low` 不升档） |

`resume` 默认沿用会话模型。若存档模型已退役，桥接器按上表重新选型。显式传入的 `--model` 优先。

**封顶红线**：`max` 与 `ultra` 严禁 Agent 自动选用；仅当用户显式点名或批准后，方可同时传 `--effort max --user-approved-max`。

## 命令调用（统一用任务文件指针传参）

脚本入口为本技能目录下的 `PYTHONPATH=<技能根目录> python3 -m agent_bridge.cli`（或已安装环境中的 `agent-bridge`）。先把精简任务契约（目标、改动路径白名单、验收命令、本地参考文档路径，≤1500 字）写入系统临时目录如 `/tmp/task-<slug>.md`：

```bash
# 1. 健康与槽位检查
PYTHONPATH="<SKILL_DIR>" python3 -m agent_bridge.cli status

# 2. 派发隔离 worktree 核心编码任务（B3 -> gpt-6.3-astra, effort=high）
PYTHONPATH="<SKILL_DIR>" python3 -m agent_bridge.cli run \
  --to codex --behavior core-implement \
  --cwd /path/to/repo --new-worktree sched-arena \
  --task-file /tmp/task-sched-arena.md

# 3. 派发只读对抗性代码/方案审查（B2 -> gpt-6.3-astra, read-only）
PYTHONPATH="<SKILL_DIR>" python3 -m agent_bridge.cli run \
  --to codex --behavior review \
  --cwd /path/to/repo --task-file /tmp/review-spec.md

# 4. 单窗口提权批准或二次复核后热续聊（命中缓存免重扫库）
PYTHONPATH="<SKILL_DIR>" python3 -m agent_bridge.cli resume \
  --session codex:<SESSION_ID> --task-file /tmp/followup.md

# 5. 验收并合入主分支后安全移除临时 worktree
PYTHONPATH="<SKILL_DIR>" python3 -m agent_bridge.cli worktree-remove --worktree ~/.cache/agent-bridge/worktrees/<wt-dir>
```

**宿主沙箱注意事项**：macOS 禁止 `sandbox-exec` 嵌套；在 `Antigravity.app` 中需放行本桥接命令与原厂 `codex` 二进制免受外层终端沙箱包裹，由内层 `codex exec -s read-only | workspace-write` 执行内核沙箱隔离。Linux 无 Landlock 内核模块时依托 Codex 原生 `bwrap` + `seccomp` 执行 `-s read-only | workspace-write` 隔离。
