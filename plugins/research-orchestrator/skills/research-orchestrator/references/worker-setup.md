# 执行对话初始化

1. 用户指定项目、远端宿主或工作树时，用真实 `list_projects` 结果确认目标。传入返回的 `projectId`，普通项目任务使用 `environment: { type: "local" }`。工作树以用户明确要求为准。项目查不到或列表报错时，保存调用错误并等待确定该项目。
2. 用户只要求在本机新建一个独立执行对话时，可直接用 `target: { type: "projectless" }`。该入口用 Codex 新建聊天，首轮提示中列出本机共享的输入、输出和工作区绝对路径。适用前提是工作不依赖指定 Codex 项目、工作树或远程执行环境，且执行端可访问这些路径。主对话正在使用本机工作区时，可以先用列表匹配同一宿主和同一目录。列表返回 `-32000` 而独立入口满足这些条件时，使用无项目入口。已有正式执行对话 ID 时无需 `list_threads` 来验证身份。
3. 调用 `create_thread` 前保存唯一标题、回执和真实目标。若得到正式 `threadId`，优先保存 `hostId` 并继续等待。只返回 `clientThreadId` 时，按宿主返回提示等待生成正式 ID。保留工具返回的原始错误码和简短错误正文。如果工具调用结果不明确，先用该唯一标题及宿主查找是否已经创建，避免重复创建和派工。列表此时也不可用就保留检查点，等恢复连接后再核对。

## Code Mode 辅助

按 [调度协议](dispatch.md) 中加载等待脚本的方式，将本技能旁边 `scripts/worker-setup.cjs` 的内容加载到 Code Mode，并执行 `new Function("module", source + "\nreturn module.exports;")({ exports: {} })`。得到两个辅助函数：

- `planTarget(result, { workspace, hostId, projectRequired, allowProjectless })` 使用 `list_projects` 的真实结果匹配工作区。仅在符合上面的本机独立入口条件时设置 `allowProjectless: true`，只有明确无需指定项目时才能使用此回退。返回 `state: "ready"` 后使用 `target`。如果工具抛出异常，用 `{ isError: true, content: [{type: "text", text: String(error)}] }` 传入并保存 `projectLookup`。不要求项目匹配时也可直接使用无项目目标。
- `readCreation(result)` 解析实际 `create_thread` 工具返回。异常使用相同的包装。返回 `created`、`initializing` 或 `unconfirmed`。错误详情应出现在阶段检查点及必要的用户说明中。此函数只解析结果，派工授权和进程状态由主对话处理。

在 Windows 使用 PowerShell 的 `Get-Content` 读取随包脚本。macOS 或 Linux 终端使用 `cat --` 与正确引用的绝对路径。只加载已安装技能随包的源码。

## 定位接口故障

报告区分 `list_projects`、`list_threads`、`create_thread` 和 `wait_threads`。工具名称、是否实际调用、错误码、摘要和已确认的线程身份各记一项。只看到工具定义或预检失败时，记录「创建未调用」。两条列表接口都出现 `-32000: Codex app tool request failed` 时，说明是宿主接口返回的通用错误，单凭这条不能判断模型、路径或 SQLite 是否是根因。无项目入口的创建或轮次读取也失败时，保留检查点和已知工单，更新并重新连接桌面端后复核原阶段。
