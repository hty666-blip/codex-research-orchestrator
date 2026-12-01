# 额度刷新后续跑

用户说「额度刷新后自动继续」时，在本地桌面调度阶段启用这个功能。启动本地助手的授权来自用户对当前阶段或当前调度对话的设置。只监测当前调度回合与普通额度，无需让模型定时发消息。

## 阶段开始或恢复

使用默认主对话检查点路径 `.research-orchestrator/<CODEX_THREAD_ID>.json`，即使产物放在其他目录也保留这一入口。用 UTF-8 通过原子写入保存下列字段，保留调度协议所需的其他字段：

```json
{
  "stageId": "唯一阶段标识，使用至少 8 位的字母、数字和短横线",
  "controllerThreadId": "主对话的 CODEX_THREAD_ID",
  "stageStatus": "running",
  "quotaAutoResume": {
    "enabled": true,
    "armId": "本次主对话回合使用的新 UUID"
  }
}
```

在任何需要模型继续派工的步骤之前启动本地助手。用技能目录下 `scripts/quota-resume.py` 的真实绝对路径和实际检查点路径，不依赖当前目录猜测位置。

```powershell
python -X utf8 '<随包脚本绝对路径>' arm '<检查点绝对路径>'
```

看到 `state: armed` 后保存状态文件的路径，继续正常调度。助手是一个本轮结束时会退出的本地后台进程。它在主对话被额度中断时仍可读取本轮状态，在确认正常额度恢复后通过 Codex 队列发送一次续跑提示。主对话暂停、阶段结束或设置关闭时，更新 `stageStatus` 为 `paused`、`blocked` 或 `completed`，或将 `enabled` 设为 `false`。用户恢复并保持开启时，用新 UUID 重新启动助手。

## 启动失败

在当前 Codex 对话的本机终端做只读检查：

```powershell
python -X utf8 '<随包脚本绝对路径>' probe --current-thread
```

检查输出的 `queueResumeAvailable`、`transport`、`currentTurnVisible` 和 `readError`。如有必要，在 `probe` 或 `arm` 之前加 `--codex-bin '<确认与当前桌面宿主对应的 Codex CLI 绝对路径>'`，避免使用 PATH 上另一版本。CLI 必须提供 `codex queue --help` 中的 `--resume`。Codex CLI 0.148.0 未提供 `codex queue`。

助手优先用 `codex app-server proxy` 连接当前已运行的本地后端。连接失败时才读取独立 app-server。若仍报告 SQLite code 14，保留原始文件路径、错误码和当前 CLI 版本。可在同一 Windows 用户的普通 PowerShell 中运行不带 `--current-thread` 的 `probe`，判断问题是否也发生在 Codex 终端之外。核对两边使用的 `CODEX_HOME`、`CODEX_SQLITE_HOME` 和状态目录的可访问性。保持原状态库及检查点，从同一主对话继续复核。续跑助手不可用时仍可正常派工，只要桌面对话接口可用。

## 执行对话先撞到额度时

过滤器返回 `worker_quota`，或派工工具明确返回账号额度耗尽时，用 `get_usage_limits` 确认当前宿主额度。优先读 `rateLimitsByLimitId.codex`，后备为 `rateLimits`。若两个已耗尽的窗口都有刷新时间，报告较晚的一项。按用户时区显示 Unix 时间戳，跨午夜时带日期。

已启动助手且额度确实耗尽时，保留工单、已有产物和本轮失败信息，把 `stageStatus` 设为 `waiting_quota`，在主对话用一句话报等待状态后结束本次回复。助手等本轮结束才会排队；仍有额度限制时继续等，刷新后重新查询。截至当前额度信息不足时保留检查点，并告知缺项。明确的组织审批、输入缺失或其他失败按正常调度处理。

## 处理续跑提示

提示形如 `quota-resume <stageId> <armId>`。先读当前主对话的检查点，匹配主对话 ID、阶段 ID 和恢复 ID。确认用户对该工作流的直接授权依然有效，且阶段状态为 `running` 或 `waiting_quota`。已排队的旧提示到达时若发现用户已停用、阶段已完成或恢复 ID 不符，结束该回调。

重新查询账号额度并按原检查点恢复。当前执行轮次仍在运行就等待；已完成就回收最终答复和产物；确认遭到额度中断才核对已有文件后派新工单补做。复用用户原先选择的模型和思考强度，保留批准和预算约束。更新为 `running` 并生成新恢复 ID，重新启动助手，以便本阶段能跨过多个额度窗口。

## 本机运行条件

Windows 上需保持电脑运行、Codex 桌面应用开启且主对话保持加载。后台助手确认正常额度有余量后将续跑提示交给 Codex 队列。对话被卸载、桌面应用关闭或 Codex 无法唤起该对话时，续跑提示可能留在队列中，重新打开主对话时处理。关机或系统重启会结束后台助手，重新打开对话后可用检查点恢复。额度检查走 Codex 的只读接口，使用现有账户和正常额度。
