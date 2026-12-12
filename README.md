# Codex Guard

**Local extension · 本地扩展** — [Pause at 2% remaining / 剩余 2% 时原地等待](docs/quota-reserve.md)

<p align="center">
  <b>Unattended auto-continue for OpenAI Codex.<br>
  额度重置后自动继续任务 —— 无人值守的 Codex 守护。</b>
</p>

<p align="center">
  <a href="#english">English</a> · <a href="#中文文档">中文文档</a> ·
  <a href="#for-ai-agents--面向-ai-agent">For AI Agents</a> ·
  <a href="#screenshots--效果图">Screenshots</a> ·
  License: MIT · Platform: Windows 10/11 · Panel: <code>http://127.0.0.1:8765</code>
</p>

---

<a id="screenshots--效果图"></a>
## Screenshots / 效果图

The guard panel docked in the Codex sidebar browser — dark and light.

守护面板嵌在 Codex 侧栏浏览器中的样子——深色与浅色。

<p align="center">
  <img src="docs/images/panel-dark.png" width="100%"
       alt="Codex Guard panel in the Codex sidebar, dark theme / 深色主题下嵌在 Codex 侧栏的守护面板">
  <br><sub>Dark / 深色</sub>
</p>

<p align="center">
  <img src="docs/images/panel-light.png" width="100%"
       alt="Codex Guard panel in the Codex sidebar, light theme / 浅色主题下嵌在 Codex 侧栏的守护面板">
  <br><sub>Light / 浅色</sub>
</p>

---

<a id="english"></a>
## English

### ✨ Why Codex Guard

When ChatGPT's usage limit interrupts a Codex conversation — the 5-hour
window or the weekly quota — most people just wait and re-prompt by hand.
Codex Guard does that for you, and it does it the way you would:

- **Truly unattended.** Detects the interruption, waits for the quota
  window, resumes the thread — for ordinary conversations *and* `/goal`
  threads. Survives daemon restarts; every resume is verified.
- **Goals continue the official way.** When the desktop app holds the
  thread, Guard clicks the app's own **Resume goal** button through UI
  Automation (exactly your click); when it doesn't, it uses the official
  `thread/goal/set` API. It **never** injects fake chat messages.
- **Per-resume model & reasoning.** Each conversation can pin its own
  model and reasoning effort for every automatic resume, or inherit.
- **Stopped turns pick themselves back up.** Stopped a reply halfway and
  Codex switched Send to **Continue**? Guard notices the interrupted turn
  and continues it through the same RPC the button uses — never by sending
  a prompt into your conversation. A stop older than
  `stopped_continue_max_age_hours` counts as a finished conversation and is
  left alone.
- **A resume prompt with real exits.** The built-in nudge tells the model to
  re-verify the actual state on disk (files, `git status`, last output)
  instead of trusting the transcript; no recap, no redoing finished work; a
  goal counts as complete only after its acceptance check actually runs; and
  it stops to report when the task is already done, cannot pass, or the next
  step is destructive or needs a human. Automated nudges get work, not
  conversation. Per-thread overrides still work.
- **Lifecycle states read from facts, not prose.** Each guarded card carries
  one quiet pill — Watching, Running, Waiting (quota / capacity / budget),
  Blocked, Stage done, Resumed, ✓ Completed, Paused, Stopped. ✓ Completed is
  authoritative: it flips only when the goal's own database status becomes
  `complete`, never because the model said "done". An ordinary conversation
  shows **Resumed** instead (the guard delivered the turn; the next move is
  yours) — only a `/goal` can truly complete. The completion flip is logged
  and guarded by the reminder notification; the guard stays on so you can
  decide whether to keep it or switch it off.
- **Pin and reorder without permanent chrome.** Hover a card header for a pin
  and a drag grip. Drag the card itself: it follows the pointer while the
  other cards slide aside to open a gap, and it settles into place on drop.
  Pinned conversations rise above a hairline divider; drag a card across it
  to pin or unpin in one gesture, with the pin icon popping as it flips.
  A card you place by hand keeps its slot for one hour; the rest of its
  group still auto-sorts by recent activity, and a newly created
  conversation starts at the top of its group. Order and pins persist
  across restarts, and the controls stay invisible until hover.
- **Armed after the fact still works.** Enabled the guard after the
  interruption already happened? It adopts the conversation's newest failed
  turn (kind, reset time, original message) on the next heartbeat — never a
  guessed window. And only the newest turn counts: once you have finished
  or continued the conversation yourself, the stale quota evidence is
  dropped instead of prompting into it.
- **Priorities, like network metrics.** Give each conversation a priority
  (0 = highest, the default). Equal priorities resume together; a lower
  one waits until the running higher-priority work has finished.
- **Weekly quota guard + reset credits.** Optionally keeps a goal alive
  across the weekly reset, and can spend an official reset credit
  automatically when the weekly quota runs dry (opt-in per conversation;
  it still works while auto-resume is off, and the panel answers
  immediately whether it is armed, out of credits, or redeeming).
- **A control panel worth opening.** Dark & light themes (follows your
  system, remembers your pick), bilingual (CN/EN), dual analog clocks
  (local + Pacific), pressure-colored quota rings, the
  official reset forecast / observed landing / merged Tibo news timeline
  (reset tracker plus two X mirrors, refreshed every 2 minutes), plus a
  **News / Log** switch that adds a 7-day guard log (quota exhaustion and
  window resets, reset credits granted/spent) next to the 48-hour news —
  served on `127.0.0.1:8765`, costs no quota.
- **Updates itself from the panel.** The guard checks GitHub for a newer
  release once a day. When one exists, a small red dot appears on the
  logo — click it, confirm, and the guard updates itself and restarts
  (source checkout: fast-forward `git pull`; pip install: `pip install -U`),
  reconnecting the panel when it is back. With no red dot, clicking the
  logo checks GitHub again right away instead of waiting for the daily
  check.
- **Private and honest by design.** Reads Codex's local databases
  read-only, one lightweight usage HTTP poll through your system proxy,
  no telemetry, no accounts, localhost-only panel. Every ETA shown is
  measured — when something can't be measured it shows `--` instead of
  inventing a number.

### 🚀 30-second start

Prerequisites: Windows 10/11 · Python 3.11+ with pip · Codex app/CLI 26.x
(codex-cli ≥ 0.16x). Install the package into the Python that is on your
PATH.

```bash
git clone https://github.com/Awenforever/codex-autoresume.git
cd codex-autoresume
pip install .                                    # 1. python package
codex plugin marketplace add <path-to-repo>      # 2. local marketplace
codex plugin add codex-autoresume-guard@codex-autoresume   # 3. plugin
codex-autoresume install                         # 4. background daemon
```

Step 4 needs no administrator for a fresh per-user install: the installer
registers the logon task with no execution limit and falls back to a per-user
Startup-folder shortcut when Task Scheduler denies it. The plugin alone does
not start the panel — step 4 is what registers and starts the daemon. If the
machine still carries an old admin-owned task with Windows' default 72-hour
execution cap, the daemon cannot lift it without elevation (it now logs the
exact denial, but Task Scheduler still stops it on day three) — run
`codex-autoresume install` once from an elevated terminal to replace that
task. `codex-autoresume doctor` reports the cap and whether the panel is
reachable.

Then open **http://127.0.0.1:8765** in the Codex sidebar browser (or any
local browser) and flip **Auto-resume** on the conversations you want
guarded. That's the whole flow — guarding is opt-in per conversation.

**Or let Codex install it for you.** Codex is an agent — paste this into a
Codex conversation and approve its commands:

```text
Install Codex Guard for me:
1. git clone https://github.com/Awenforever/codex-autoresume.git to a temp dir
2. cd there and run pip install .
3. run codex plugin marketplace add <that dir>, then
   codex plugin add codex-autoresume-guard@codex-autoresume
4. run codex-autoresume install (a denied admin task auto-falls back), then
   codex-autoresume doctor
Do NOT restart my Codex app. Report the panel URL when done.
```

Uninstall:

```bash
codex-autoresume uninstall                                  # daemon
codex plugin remove codex-autoresume-guard@codex-autoresume # plugin
codex plugin marketplace remove codex-autoresume            # marketplace
```

Upgrade an existing install:

The panel checks GitHub for a newer release once a day. When one exists, a
small red dot appears on the Codex Guard logo — click it, confirm, and the
guard updates itself and restarts (source checkout: `git pull --ff-only`;
pip install: `pip install -U` against `[update] pip_source`), and the panel
reconnects automatically. When no red dot is shown, clicking the logo runs
a fresh check immediately, so you do not have to wait for the daily one.
Self-update needs a clean checkout with an upstream, or a pip install with
a configured `pip_source`; disable it with `[update] enabled = false`.

Manual upgrade (fallback):

```bash
git pull --ff-only                    # in the cloned repo / local marketplace
pip install -U .                      # same Python that provides codex-autoresume
codex plugin add codex-autoresume-guard@codex-autoresume   # re-add = upgrade cache
schtasks /End /TN codex-autoresume    # stop the running daemon …
timeout /t 3 /nobreak >nul
schtasks /Run /TN codex-autoresume    # … and start the new code
```

Re-running `codex plugin add` upgrades in place — no `remove` needed.
`codex plugin marketplace upgrade` only refreshes Git marketplaces; a local
clone is read directly, so `git pull` is enough. The panel header shows the
**running** daemon's version next to the title — if it still shows the old
number after an update, the daemon has not been restarted.

### ⚙️ How it works

```
codex  ──▶  "You've hit your usage limit … try again at 1:51 PM."
                                        │
detect    read-only scan of ~/.codex    │  goal parked? turn failed?
          (sqlite + goals db)           │
        ▼                               │
plan      block model: wait for the 5h  │  resume when quota headroom
          window; weekly tracked across │  shows — no grace, no fake
          blocks via pooled t-ratio     │  numbers, `--` when unknown
        ▼                               │
resume    /goal  → thread/goal/set (official API), or the app's own
          "Resume goal" button via UIA when the app holds the writer
          thread  → `codex exec resume` with your model/effort,
          falling back to the app queue
        ▼
verify    goal status must actually flip; counters and state persist
```

Guarding is **opt-in** (per conversation, from the panel). Detection is
read-only. The daemon runs as the current user, no administrator needed.

### 🔁 Guard states / 守护状态

| Pill | What it means | Guard |
|---|---|---|
| Watching | Armed; no interruption to handle right now. | on |
| Running | An automatic resume is running. | on |
| Waiting for quota | Parked by the 5h/weekly limit; continues after the window resets. | on |
| Waiting for capacity / budget, Blocked | Model at capacity, goal budget exhausted, or the goal is blocked; retries with backoff. | on |
| Stage done | A turn completed while the goal is still active — a stage, not the finish. | on |
| Resumed | The guard resumed an ordinary conversation and the turn finished; your move. | on |
| ✓ Completed | The goal's own status really became `complete`. | on until you switch it off |
| Paused / Stopped | Paused by you (or the app), or the guard turned itself off at a weekly limit. | paused / off |

The three cases that are easy to confuse are decided from machine facts:

- **Interrupted** — newest turn `failed`/`interrupted` with limit evidence →
  Waiting (quota / capacity / budget / blocked).
- **Stage boundary** — the goal is still active but the current turn
  completed → Stage done.
- **Truly finished** — the goal database says `complete` → ✓ Completed.
- **Delivered** — an ordinary (non-goal) conversation was resumed by the guard
  and produced a final answer → Resumed. A turn boundary in a normal
  conversation never means "the task is done"; only you can decide that.

A completed guard deliberately stays on: the flip is visible, and the switch
is yours. Re-arming, a new turn, or turning the guard off resets the state.

### ✍️ Default resume prompt

Ordinary conversations are nudged with three possible exits — continue,
already done, needs a human — and one hard rule against guessing:

```text
Resume the interrupted task where it stopped. Verify the actual state first
(files, git status, last output) instead of trusting the transcript; no recap,
no redoing finished work. If it is already done, say so and stop. If the next
step is destructive or needs a human decision, ask first. Automated message -
act, don't reply conversationally.
```

Goal threads get the same prompt plus: the goal is complete only when its
acceptance check actually passes (run it, don't assume it), and if it cannot
pass, report the failing check and stop. Both prompts can be overridden
globally (`[resume] prompt_generic` / `prompt_goal`) or per thread.

### 🤖 For AI agents / 面向 AI Agent

If you are an agent setting this up for a user, the whole job is four
commands (above) plus these checks:

```bash
codex-autoresume doctor        # every line should say [ok]
codex plugin list              # codex-autoresume-guard: installed, enabled
curl http://127.0.0.1:8765/api/status   # JSON with quota + threads
```

Do **not** hand-edit `~/.codex-autoresume/state.json` (the daemon owns it).
Strict config validation rejects unknown keys in `config.toml`. Do not
restart the user's Codex app. Guarding is armed per conversation from the
panel or `codex-autoresume watch <uuid|goal>`.

### 🧩 Configuration

Optional `~/.codex-autoresume/config.toml` (copy
[`config.example.toml`](config.example.toml); unknown keys are rejected):

```toml
[general]
poll_interval_sec = 50      # daemon heartbeat
weekly_resume = "off"       # off | per-thread | all
stopped_continue_sec = 60   # quiet seconds before a stopped turn continues
stopped_continue_max_age_hours = 24  # older stops are finished work (0 = no cap)
resume_grace_sec = 120      # keep "running" after a resume until live evidence

[sound]
enabled = true              # Windows notification sounds
interrupt = "exclamation"   # quota exhaustion stopped a guarded thread
resume = "asterisk"         # guard resumed one successfully

[resume]
mode = "exec"               # "queue" delivers into the desktop app instead
model = ""                  # "" keeps each thread's own model
reasoning_effort = ""

[control_api]
port = 8765                 # the panel

[update]
enabled = true              # red-dot self-update in the panel
```

### ⌨️ CLI

| Command | What it does |
|---|---|
| `daemon [--once] [-v]` | run the watcher loop (foreground) |
| `status` | tracked threads, quota snapshot |
| `watch <uuid\|goal> [--last]` | arm a thread for auto-continue |
| `unwatch <uuid>` | stop guarding a thread |
| `pause` / `resume` | pause / unpause all auto-resumes |
| `resume-now <uuid\|goal>` | one resume attempt immediately |
| `goals` | list Codex goal threads and their status |
| `limits` | quota snapshot JSON (windows + reset credits) |
| `install` / `uninstall` | register/remove the unattended runner |
| `doctor` | environment self-check |

### 🩺 Troubleshooting

- **Panel shows `--`** — that quota/ETA is not currently measurable; it
  fills in as the daemon samples. No invented numbers, by design.
- **Panel refuses connections** — the daemon is not running. Run
  `codex-autoresume doctor`; if the command is missing, only the plugin is
  installed (run `pip install .` in the repo, then `codex-autoresume
  install`). A stopped Windows logon task can be started with `schtasks /Run
  /TN codex-autoresume`.
- **Panel dies after about three days** — older Windows installs left the
  logon task's default 72-hour execution cap in place, so Task Scheduler
  killed the daemon. New installs register the task without a limit; an
  existing admin-owned task must be replaced once from an elevated terminal
  (`codex-autoresume install`), because the daemon cannot lift the cap
  without elevation. `doctor` shows the cap.
- **MCP tools missing in the app** — reinstall the plugin
  (`codex plugin add …`); the MCP server is spawned via the
  `codex-autoresume-mcp` console script, so it must be on PATH (re-run
  `pip install .` in the same Python).
- **Codex updated itself** — schemas may drift; run `codex-autoresume
  doctor` and open an issue if a check fails.
- **Port 8765 busy** — change `[control_api] port` in the config.

### 💻 Platform support

Windows 10/11: everything, including UIA goal-continue. macOS/Linux: the
daemon, CLI and panel work; goal resume uses the official API only (no UIA).

### 📄 License

MIT — see [LICENSE](LICENSE).

---

<a id="中文文档"></a>
## 中文文档

### ✨ 为什么需要 Codex Guard

ChatGPT 的额度限制（5 小时窗口 / 周额度）打断 Codex 任务时，多数人只能干等并手动重发。Codex Guard 替你完成这件事，而且用的是你自己的方式：

- **真正的无人值守。** 自动检测中断、等待额度窗口、恢复任务——普通对话和 `/goal` 都支持；守护重启不丢状态，每次恢复都会验证结果。
- **goal 用官方方式继续。** 桌面应用占用会话时，通过 UI 自动化点击应用自己的 **Resume goal** 按钮（等价于你亲手点）；未占用时走官方 `thread/goal/set` 接口。**绝不**注入伪造的聊天消息。
- **每次恢复可指定模型与推理强度。** 每个会话可固定自动恢复时的 model / reasoning，也可继承线程设置。
- **被你中途停掉的回复会自动接上。** 回复中途点了停止、按钮翻成「继续」？守护能识别被打断的回合，并用与应用「继续」按钮相同的 RPC 继续任务——绝不像发消息那样往对话里注入 prompt。超过 `stopped_continue_max_age_hours` 的停止视为已完成的工作，不再处理。
- **带真实出口的继续指令。** 内置指令要求模型先核验磁盘上的真实状态（文件、`git status`、最后一次输出），不信任聊天记录；不复述、不重做已完成的工作；goal 只有验收检查真的跑过并通过才算完成；任务已完成、验收无法通过、或下一步涉及破坏性操作/需要人决定时，停下来报告。自动唤醒得到的是工作，不是闲聊。逐会话自定义指令仍然有效。
- **状态来自事实，不来自模型措辞。** 每张守护卡片只带一个安静的状态胶囊：守护中、运行中、等待（额度/容量/预算）、受阻、阶段完成、已续跑、✓ 已完成、已暂停、已停止。✓ 已完成是权威状态：只有 goal 在数据库里的状态真的变成 `complete` 才会翻转，绝不因为模型在回复里说「完成了」。普通对话只显示 **已续跑**（守护送达了一轮，接下来交给你）——只有 `/goal` 才存在真正的「完成」。翻转会写入历史并触发提醒通知；守护保持开启，由你决定继续还是关闭。
- **置顶与排序，不常驻任何多余控件。** 悬停卡片标题栏会出现图钉和拖动手柄。置顶的对话升到一条细分隔线之上；把卡片拖过分隔线即可一次完成置顶或取消置顶。手动拖过的卡片 1 小时内保持位置，同级其余卡片仍按最近活跃时间自动排序；新建对话创建时直接排在所在分组第一位。顺序与置顶在守护重启后保留，图标只在悬停时出现。
- **中断后再开启守护也有效。** 守护启用前就已经因额度中断？下一个心跳会读取会话最新的失败回合（类型、重置时间、原始消息）作为依据，不靠猜。而且只认最新回合：一旦你已自行继续或结束对话，旧额度证据会被丢弃，不会往对话里注入 prompt。
- **优先级，像 Windows 网络跃迁。** 每个会话可设优先级（0 最高，也是默认）：同优先级同时恢复，低优先级要等高优先级的任务跑完才继续。
- **周额度守护 + 重置卡。** 可选择让 goal 跨越周重置继续跑；周额度耗尽且账户有官方重置卡时可自动消耗（按会话开启，关闭 auto-resume 也仍然有效；切换时面板会立即说明是「已就绪 / 没有可用卡 / 正在消耗 / 该会话不在等周额度」）。
- **值得打开的控制面板。** 深色 / 浅色双主题（跟随系统、记忆选择）、中英双语、双模拟时钟（本机 + 太平洋时间）、压力渐变的额度环、官方重置预告 / 实测到账 / 多源 Tibo 动态日志（重置追踪站 + 两个 X 镜像，每 2 分钟刷新）；动态框新增 **动态 / 日志** 切换，日志保留 7 天（额度耗尽、窗口重置、重置卡到账/消耗），动态仍只保留 48 小时——挂在 `127.0.0.1:8765`，不消耗额度。
- **面板里一键自更新。** 守护每天检查一次 GitHub 最新 release；有新版时 logo 右上角出现小红点——点开确认后自行更新并重启（源码检出走快进 `git pull`，pip 安装走 `pip install -U`），面板自动重连。没有红点时点击 logo 会立即重新检查，不必等每日检查。
- **私有且诚实。** 只读扫描 Codex 本地数据库 + 一次经系统代理的轻量用量轮询；无遥测、无账号、面板仅限本机。所有 ETA 均为实测——测不出来就显示 `--`，绝不编数字。

### 🚀 30 秒上手

前置：Windows 10/11 · Python 3.11+（含 pip）· Codex 26.x（codex-cli ≥ 0.16x）。请安装到 PATH 上的那个 Python。

```bash
git clone https://github.com/Awenforever/codex-autoresume.git
cd codex-autoresume
pip install .                                    # 1. 安装 python 包
codex plugin marketplace add <仓库路径>           # 2. 添加本地市场
codex plugin add codex-autoresume-guard@codex-autoresume   # 3. 安装插件
codex-autoresume install                         # 4. 后台守护
```

第 4 步**一般不需要管理员**：安装器会用 `Register-ScheduledTask` 注册一个**无执行时限**的登录任务，被拒时回退为当前用户「启动」文件夹快捷方式并立即启动守护。**只装插件不会启动面板**——第 4 步才注册并启动守护。若机器上还留着旧版的管理员任务（带 Windows 默认的 **72 小时执行上限**），非管理员身份的守护无法清除它（现在会把拒绝原因写进日志，但任务计划程序仍会在第 3 天终止守护）——请在**管理员终端**里重跑一次 `codex-autoresume install` 替换旧任务。`codex-autoresume doctor` 会报告该上限以及面板是否可达。

然后在 Codex 侧栏浏览器打开 **http://127.0.0.1:8765**，给想守护的会话打开 **守护** 开关即可——守护按会话手动开启。

**或者让 Codex 自己装**：Codex 本身就是 Agent——把下面这段话粘进对话，逐条批准它执行的命令即可：

```text
帮我安装 Codex Guard：
1. 把 https://github.com/Awenforever/codex-autoresume.git 克隆到临时目录
2. 进该目录执行 pip install .
3. 执行 codex plugin marketplace add <克隆目录>，
   再执行 codex plugin add codex-autoresume-guard@codex-autoresume
4. 执行 codex-autoresume install（提示需要管理员属正常，会自动回退），
   最后执行 codex-autoresume doctor 自检
不要重启我的 Codex 应用。完成后告诉我面板地址。
```

卸载：

```bash
codex-autoresume uninstall                                  # 守护
codex plugin remove codex-autoresume-guard@codex-autoresume # 插件
codex plugin marketplace remove codex-autoresume            # 市场
```

升级已安装版本：

面板每天检查一次 GitHub 最新 release。有新版时 Codex Guard logo 右上角出现小红点——点开确认后，守护自行更新并重启（源码检出走 `git pull --ff-only`，pip 安装走 `pip install -U`，源为 `[update] pip_source`），面板自动重连。没有红点时点击 logo 会立即重新检查一次，不必等每日检查。自更新要求源码检出干净且有 upstream，或 pip 安装配置了 `pip_source`；可用 `[update] enabled = false` 关闭。

手动升级（兜底）：

```bash
git pull --ff-only                    # 在克隆仓库 / 本地市场目录
pip install -U .                      # 用提供 codex-autoresume 的同一个 Python
codex plugin add codex-autoresume-guard@codex-autoresume   # 重新 add 即刷新插件缓存
schtasks /End /TN codex-autoresume    # 停掉正在运行的守护 …
timeout /t 3 /nobreak >nul
schtasks /Run /TN codex-autoresume    # … 再启动新代码
```

重复 `codex plugin add` 会就地升级，无需先 `remove`。
`codex plugin marketplace upgrade` 只刷新 Git 市场；本地克隆目录是直接读取的，`git pull` 就够了。
面板标题旁显示的是**正在运行**的守护版本——更新后若还是旧号，说明守护没重启。

### ⚙️ 工作原理

```
codex  ──▶  "You've hit your usage limit … try again at 1:51 PM."
                                        │
检测      只读扫描 ~/.codex             │  goal 停泊？turn 失败？
        ▼                               │
规划      块模型：等 5h 窗口；周额度按   │  额度有余量即恢复——无宽限、
          实测 t 比例跨块累计           │  不编数字，测不出显示 `--`
        ▼                               │
恢复      /goal  → 官方 thread/goal/set，应用占用时经 UIA 点击
          应用自己的 "Resume goal" 按钮
          普通会话 → `codex exec resume`（带你的模型/强度），必要时走队列
        ▼
验证      goal 状态必须真实翻转；计数与状态持久化
```

守护**按会话手动开启**（面板或 `codex-autoresume watch <uuid|goal>`）；检测只读；守护以当前用户运行，无需管理员。

### 🔁 守护状态

| 胶囊 | 含义 | 守护 |
|---|---|---|
| 守护中 | 已武装；当前没有需要恢复的中断。 | 开 |
| 运行中 | 正在自动恢复。 | 开 |
| 等待额度 | 被 5h / 周额度停下，窗口重置后自动继续。 | 开 |
| 等待容量 / 预算、受阻 | 模型容量不足、goal 预算耗尽或 goal 受阻；退避重试。 | 开 |
| 阶段完成 | goal 仍有效，但当前回合已结束——只是一个小阶段，不是终点。 | 开 |
| 已续跑 | 守护恢复了普通对话并送达终答；接下来交给你。 | 开 |
| ✓ 已完成 | goal 自身状态真的变成了 `complete`。 | 开，直到你关闭 |
| 已暂停 / 已停止 | 被你（或应用）暂停；或周额度关闭时守护自行停止。 | 暂停 / 关 |

最容易混淆的三种情况，全部由机器事实判定：

- **中断** —— 最新回合为 `failed`/`interrupted` 且有额度证据 → 等待（额度 / 容量 / 预算 / 受阻）。
- **阶段结束** —— goal 仍为 active，但当前回合已完成 → 阶段完成。
- **真正结束** —— goal 数据库状态为 `complete` → ✓ 已完成。
- **已送达** —— 普通（非 goal）对话被守护恢复并产生了终答 → 已续跑。普通对话的回合边界永远不等于「任务完成」，那只能由你判断。

完成后的守护会刻意保持开启：状态翻转清晰可见，开关交给你。重新武装、出现新回合或手动关闭守护都会重置状态。

### ✍️ 默认继续指令

普通对话会收到一条带三个出口的指令——继续、已完成、需要人——并禁止猜测：

```text
Resume the interrupted task where it stopped. Verify the actual state first
(files, git status, last output) instead of trusting the transcript; no recap,
no redoing finished work. If it is already done, say so and stop. If the next
step is destructive or needs a human decision, ask first. Automated message -
act, don't reply conversationally.
```

goal 对话使用同一指令，并追加：只有验收检查真的跑通才算完成（要运行，不能假设）；无法通过则报告失败的检查并停止。两条指令都可在全局（`[resume] prompt_generic` / `prompt_goal`）或逐会话覆盖。

### 🧩 配置

可选的 `~/.codex-autoresume/config.toml`（从
[`config.example.toml`](config.example.toml) 复制；未知键会被拒绝）：

```toml
[general]
poll_interval_sec = 50      # 守护心跳
weekly_resume = "off"       # off | per-thread | all
stopped_continue_sec = 60   # 「停止」后静默多久再自动继续
stopped_continue_max_age_hours = 24  # 更早的停止视为已完成（0 = 不限制）
resume_grace_sec = 120      # 恢复后先保持「运行中」，等实况证据

[sound]
enabled = true              # Windows 提示音
interrupt = "exclamation"   # 额度耗尽中止了受守护线程
resume = "asterisk"         # 守护成功自动恢复

[resume]
mode = "exec"               # "queue" 表示投递进桌面应用
model = ""                  # "" 表示沿用各线程自己的模型
reasoning_effort = ""

[control_api]
port = 8765                 # 面板端口

[update]
enabled = true              # 面板红点自更新
```

### ⌨️ 命令

| 命令 | 作用 |
|---|---|
| `daemon [--once] [-v]` | 运行守护循环（前台） |
| `status` | 已守护线程与额度快照 |
| `watch <uuid\|goal> [--last]` | 武装一个线程的自动继续 |
| `unwatch <uuid>` | 停止守护某线程 |
| `pause` / `resume` | 全部暂停 / 恢复 |
| `resume-now <uuid\|goal>` | 立即尝试一次恢复 |
| `goals` | 列出 Codex goal 线程及状态 |
| `limits` | 额度快照 JSON（双窗口 + 重置卡） |
| `install` / `uninstall` | 注册/移除无人值守运行器 |
| `doctor` | 环境自检 |

### 🩺 常见问题

- **面板显示 `--`** —— 该项当前不可测（如刚重启、样本不足）；采样够了自动出现。刻意不编数字。
- **面板拒绝连接** —— 守护进程没在运行。先跑 `codex-autoresume doctor`；若命令不存在，说明只装了插件（在仓库里 `pip install .`，再 `codex-autoresume install`）。Windows 登录任务只是停了的话，可 `schtasks /Run /TN codex-autoresume`。
- **面板约 3 天后打不开** —— 旧版 Windows 安装留下了登录任务默认的 72 小时执行上限，任务计划程序把守护杀掉了。0.4.8+ 安装器会直接注册无时限任务；旧的管理员任务需在**管理员终端**重跑 `codex-autoresume install` 替换（启动自修复遇到拒绝会把原因写进日志，但非管理员无法清除旧任务）。`doctor` 会显示该上限。
- **应用里 MCP 工具缺失** —— 重装插件（`codex plugin add …`）；MCP 通过 `codex-autoresume-mcp` 命令拉起，须在 PATH 上（用同一个 Python 重跑 `pip install .`）。
- **Codex 自动更新后** —— schema 可能漂移；跑 `codex-autoresume doctor`，异常请提 issue。
- **8765 端口被占** —— 改配置里的 `[control_api] port`。

### 💻 平台支持

Windows 10/11：全部功能（含 UIA goal 继续）。macOS/Linux：守护、CLI、面板可用；goal 恢复仅走官方接口（无 UIA）。

### 📄 许可

MIT —— 见 [LICENSE](LICENSE)。
