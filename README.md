# 科研调度台

一个 Codex 桌面插件。你在主对话设定科研阶段和验收条件。主对话给独立执行对话逐轮派工，只回收匹配任务的最终回复，然后验收、继续派工或交付本阶段文件。

## 从 GitHub 安装

```powershell
codex plugin marketplace add hty666-blip/codex-research-orchestrator
codex plugin add research-orchestrator@research-workflow-local
```

使用支持跨对话工具和 Code Mode 的 Codex 桌面端。Windows 上的额度自动续跑还需要 Python 3.9 或更新版本，以及支持 `codex queue --resume` 的 Codex CLI。安装后新开 Codex 桌面对话。如果技能入口尚未刷新，重开桌面应用。

## 开始使用

在 Codex 桌面端新开一个主对话，选择你要用的主模型。例如用 `gpt-6.2-astra` 审核和决策，让 `gpt-6.2-sol` 执行。用下面的消息开始，替换方括号内容。

```text
使用 $research-orchestrator:research-orchestrator。请新建一个 Codex 执行对话，模型用 gpt-6.2-sol，思考强度用 medium。
我授权你在本阶段连续向它派工，等待每轮最终答复，按验收结果自动补做。
如果五小时或周额度耗尽，请在额度刷新后从检查点自动继续。
本阶段目标是 [目标]。输入是 [文件或范围]。产物是 [文件与格式]。
验收条件是 [具体标准]。在当前对话交付本阶段，然后等我布置下一阶段。
```

如果已有执行对话，把第一句改为「请使用现有的 Codex 对话『对话标题』作为执行对话，沿用它的模型」，并保留本阶段授权。下一阶段在同一主对话说明新目标并授权复用已绑定的执行对话。缺省产物目录为工作区内的 `research-output/<阶段标识>/`。

## 思考强度与夜间续跑

- 主对话在 Codex 的模型菜单设置思考强度。执行对话可在派工时指定 `low`、`medium`、`high` 等档位，以模型支持范围为准。运行中可以说「执行对话的模型沿用，从下一轮改成 high」。
- 在阶段开始时说「额度刷新后自动继续」可启用本地助手。额度耗尽时按 Codex 返回的实际刷新时间等待，自动识别跨午夜和仍耗尽的周额度。确认正常额度恢复后，把一条续跑提示排进原主对话。主对话先核对检查点和执行轮次，再继续本阶段。
- 夜间让电脑保持运行，离开前保留已打开的 Codex 主对话。电脑休眠时助手暂停，醒来后可以继续检查。若 Codex 无法自动唤起主对话，提示会留在队列。关机或重启后，重新打开主对话可从检查点恢复。要停用时，在主对话说「关闭额度自动续跑」。

可用这个小任务确认两轮闭环，再开始真实科研。

```text
使用 $research-orchestrator:research-orchestrator，新建一个 Codex 执行对话，模型用 gpt-6.2-sol。
我授权本阶段连续调度它。用三条虚构样本做一次两轮测试。
首轮请它写出 12、15、18 的平均数和计算过程。核对后第二轮请它给出极差，补进同一份 Markdown。
你核对平均数和极差后，在主对话交付最终文件，然后结束本阶段。
```

## 排查连接问题

- 项目列表返回 `-32000` 时，如果仅需本机独立执行对话且能访问同一批文件，可以尝试无项目入口。要求指定项目或工作树时，先恢复项目接口。参见 [执行对话初始化](plugins/research-orchestrator/skills/research-orchestrator/references/worker-setup.md)。
- 续跑助手启动失败时，用只读的 `probe --current-thread` 区分 CLI 不支持入队、后端连接失败和当前对话不可见。给开发者提供错误信息前可遮掉本机路径和 ID。参见 [额度恢复协议](plugins/research-orchestrator/skills/research-orchestrator/references/quota-resume.md)。

## 本地开发

如需从本地源码安装，在仓库根目录执行：

```powershell
codex plugin marketplace add .
codex plugin add research-orchestrator@research-workflow-local
codex plugin list --marketplace research-workflow-local
```

运行测试需要 Python 3.9 或更新版本以及 Node.js 20 或更新版本。

```powershell
python -X utf8 -B -m unittest discover -s tests -v
node --test
```

执行对话会出现在 Codex 侧栏。账户配额、工作区访问和工具批准由 Codex 宿主管理。默认使用本地的工作区及原有 Codex 登录。

插件工作流保存在 [SKILL.md](plugins/research-orchestrator/skills/research-orchestrator/SKILL.md)。[OpenAI 插件打包指南](https://developers.openai.com/plugins/build/plugins)

## 许可

[MIT License](LICENSE)
