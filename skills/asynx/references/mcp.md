# MCP 与本地 runtime

普通用户安装本 Skill 后，直接由 Agent 执行 `login` 打开浏览器，确认账户授权即可创作，无需配置 MCP。runtime 独立处理本地素材上传、HTTP API 任务、恢复和结果下载，具体见[登录与维护](setup.md)。

Claude Code 插件包根目录附带 `.mcp.json`，由支持该插件配置的宿主加载远程服务地址 `https://asynx.llmapi.site/api/mcp`。使用 MCP 时在宿主的连接界面完成浏览器授权；授权记录和令牌由宿主管理。其他宿主的插件和连接机制不同，不保证支持自动安装；单独 Skill 流程不依赖它们。开发者手工集成 MCP 时使用 Streamable HTTP 与 OAuth。不要把 Key 或令牌粘贴进对话。

MCP 与 runtime 是独立客户端，授权范围与令牌不能互换；混用时在两个授权页选择同一账户与 Key，才可按原权限读取任务。缺少 runtime 登录时运行 `login`，不能从宿主配置中提取 MCP 凭据。无需为了普通创作同时连接两者。

远程 MCP 无法读取本机路径。素材已有服务可读 URL 或有权限的 file_id 时可用 MCP；本地图片、模型、批次和落盘优先使用 runtime。一次生成只从一个入口提交，切换入口仍按原 Task ID 查询或 `wait <task-id>`，不重新生成。不同 Key 导致无权读取时先解决访问权限，不公开私人素材绕过权限。

MCP 提供模型、指南、报价、创建、查询、取消和资产工具。每个新生成意图使用唯一幂等键；提交是否成功不明确时按原键恢复。仅 `task_created: false` 表示明确未创建任务。付费范围、显式参数与取消边界遵循主 Skill。

MCP 提供远程操作；模型说明、公开文档和 llms.txt 提供知识，后者不授予账户权限。
