# 登录与维护

命令使用主文的脚本前缀。普通任务不预检查。安装或升级时用 `config status` / `setup` 检查配置，沿用已有 Key 或有效的浏览器授权。缺少凭证时默认 `login`。仅持有 Key 或没有网页登录权限时，由用户在自己的交互式终端运行 `configure`，无需网页登录。

v0.7.12 起自动将已保存的官方旧地址 `https://asynx.llmapi.site/api` 迁至 `https://asynx.llmapi.io/api`。API Key 不变，旧域名的浏览器授权需重新 `login` 一次。若 `config status` 显示 `ASYNX_BASE_URL` 覆盖为旧地址，请移除该变量或改为新地址后重启 Agent。保留自托管地址。已提交的任务用 `wait "<id>"` 补下载，不重复提交。

## 登录排障

保持 `login` 进程运行，等待用户在浏览器确认；工具提前返回时继续等待同一进程。未打开浏览器则给出命令打印的授权链接，在运行 runtime 的同一电脑打开。超时和 `--no-browser` 参数见 `login --help`；远程 SSH 的回调不能靠另一电脑浏览器完成。

- `config status` 查看凭据来源及环境变量覆盖，`doctor` 查看本地依赖与路径；两者默认不联网。
- `doctor --verify` 验证服务和模型目录，不证明生成、余额或模型输出可用。
- 切换账户重新 `login`，拒绝/超时不覆盖现有账户。未确认的旧提交须用原账户和 Key 恢复；同一 Key 切换登录方式或刷新令牌不受影响。`logout` 清除浏览器凭据并尝试撤销连接，保留任务与结果。
- 环境变量 `ASYNX_API_KEY` / `ASYNX_BASE_URL` 优先于配置。Key 模式适用于所有持有可用 Key 的用户；Key 无效时检查当前配置或联系提供方，不自动要求网页登录。不把 Key 放进对话；`logout` 不清除手动 Key。
- 自托管用 `login --base-url`，改变服务地址需重新登录；不提取 MCP 宿主管理的令牌。
- 依赖安装失败按返回的 `error.details.manual_command` 处理；更换 Python 小版本后重新 `setup`。

新授权默认长期连接、访问令牌按需刷新；关联 Key 失效或权限撤销仍会阻止访问。授权确认链接的截止时间不是连接期限。凭据由 runtime 保管，不手动读取配置；详细存储与期限见 [授权说明](https://docs.llmapi.io/zh/guide/asynx-mcp.md#授权期限与本地凭证)。用户可在个人资料的 [应用授权](https://llmapi.io/profile#authorizations) 撤销连接。

## 本机数据与保存目录

结果默认在当前目录的 `generated-images` 下，指定保存位置用 `--output-dir`。固定目录用配置项 `output_dir` 或 `ASYNX_OUTPUT_DIR`；命令参数优先。等待时限用 `--max-wait` / `ASYNX_MAX_WAIT_SECONDS`，不改变远端任务生命周期。

用 `prune --dry-run` 预览清理，按用户确认执行 `prune`；需要删除旧结束记录时加 `--older-than-days`。不会删除结果文件或未结束任务所需的缓存；直接删数据库/缓存会破坏恢复。路径、配置优先级与存储说明见 [runtime 手册](https://docs.llmapi.io/zh/guide/asynx-runtime.md#local-data)。

## 安装与更新

使用原安装渠道，保留配置、任务和文件，安装完整 Skill 文件夹（含 runtime），不能只换薄脚本。更新后核对 `--version` 与 `contract status`；已开始的任务按原 ID 继续。

具体命令见 [安装与迁移](https://docs.llmapi.io/zh/guide/agent-skill-asynx.md) 或 [仓库 README](https://github.com/dawnx/asynx-skills#安装)。从 `asynx-image` 迁移须移除旧 Skill 并安装 `asynx`；旧 Tag 不会自动获得新目录。只有已发布版本才能作为更新交付，不把工作树当成正式发行。

文档不可用时仍可使用当前安装的帮助和原任务记录；不要为修复文档访问而重装或删除账户数据。
