# 剩余 2% 时原地等待

为避免长任务用尽 Plus 额度，守护进程同时检查 5 小时和每周窗口。任一窗口已用达到 98% 时，面板显示“额度保护”。已手动开启守护的会话在下一次触发同步 `PostToolUse` 钩子时等待。此时当前轮仍然打开，后台不会另发“继续”或重复启动任务。

守护进程保存触发窗口的重置时间。如果两个窗口都触线，以较晚的为准。到点后需要新读数确认两个窗口的剩余额度都大于 2%，且服务端没有禁止使用。缺少重置时间时等待双窗口读数恢复。钩子每 5 秒检查一次本地状态，放行后原任务接着执行。关闭该会话的守护也会解除等待。

## Windows 启用

在仓库根目录使用 Python 3.11 或更高版本。安装命令会注册登录时自动启动的守护进程。已有安装也要更新 Python 包和插件缓存。

```powershell
py -3 -m pip install .
codex plugin marketplace add "$PWD"
codex plugin add codex-autoresume-guard@codex-autoresume
codex-autoresume install
Get-Command codex-autoresume-hold
```

1. 已添加本地市场可跳过第二行。确认最后一行能找到命令，重启 Codex，在 `/hooks` 中检查并信任本地插件的 `PostToolUse` 命令。参见 [Codex Hooks 文档](https://developers.openai.com/codex/hooks/)。
2. 打开[本地面板](http://127.0.0.1:8765)，给目标会话开启守护。保持 Codex 和守护进程运行。面板的“额度保护”表示检测到低额度，无法证明钩子已获信任或任务已到暂停点。
3. 默认预留 2%。如需调整，在 `~/.codex-autoresume/config.toml` 已有的 `[general]` 下设置 `reserve_percent = 2`，范围为 0–99 的整数，0 关闭保护。修改后重启守护进程。自定义目录时让 Codex 和守护进程共用 `CODEX_AUTORESUME_HOME` 和同一份配置。

## 边界和验证

- 默认每 60 秒查询额度，接近阈值时缩短到约 15 秒。读数有延迟，纯文本生成、正在执行的工具和未触发钩子的操作都可能越过 2%。后台子进程不会随钩子挂起。
- 暂停整个守护进程会停止刷新。已等待的钩子最长等待 8 天，超时请求结束当前轮。退出桌面端会丢失原地等待的进程。真正耗尽周额度后的重试仍遵循原有 `weekly_resume` 策略，默认关闭。如需兜底，可在 `[general]` 设置 `weekly_resume = "all"`。
- Windows / Python 3.12 下隔离测试进程继承的 Git 配置后，`py -3 -m unittest discover -s tests -q` 共 464 项通过。模拟验证覆盖双窗口先后重置、缺失或过期读数、保存后重新加载、关闭保护和阻止提前续跑。另用独立 Python 进程验证等待及放行。未在 Codex 桌面端加载钩子或使用真实 Plus 额度跨周实测。
