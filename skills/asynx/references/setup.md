# 配置与维护

仅在首次设置、配置异常或版本管理时阅读本文档。命令中的 `<skill-dir>` 为当前 Skill 的绝对路径；Windows 可使用 `py` 替代 `python3`。普通生图直接调用即可：缺少配置时命令会给出指引。

## 首次设置

```bash
python3 "<skill-dir>/scripts/asynx.py" setup
```

`setup` 可由 Agent 直接运行，检查图片处理依赖 Pillow；缺少时安装到用户目录下的依赖目录，Skill 更新不影响它。返回 `configured`、`login_command` 与 `next_action_args`，不输出凭据。缺少依赖时先 `setup`；未登录或返回 `login_required` 时由 Agent 执行 `login`。

```bash
python3 "<skill-dir>/scripts/asynx.py" login
```

命令打开浏览器中的 LLMAPI 授权页。用户核对账户后确认授权：页面优先选择可用的 Asynx 分组 Key；没有时默认选择在授权时创建，也可自行选择其他分组或 Key。只有用户点击确认才创建，拒绝或关闭页面不创建 Key。原始 Key 不返回 runtime，也不进入 Agent 对话。

授权链接有效期为 10 分钟，页面的“请在此时间前完成授权”只表示本次确认的截止时间。新确认的连接默认长期有效，没有固定到期日，也不因长期未使用自动失效；关联 Key 被禁用、到期或失去权限后仍不能继续使用。既有带截止时间的连接保留原期限，重新确认授权后才获得长期连接。访问令牌仍最多有效 1 小时，runtime 按需刷新并轮换刷新令牌，无需每月重新登录。

Agent 保持登录命令运行，工具返回进程 ID 后继续等待该进程，每次约 30–60 秒；默认最长等待 300 秒，`--timeout` 可设为 1–600 秒。浏览器未打开时，将命令输出的授权链接交给用户在运行 runtime 的同一电脑上打开。`--no-browser` 仅打印链接并等待。当前回调使用本机地址，远程 SSH 或无本机浏览器的环境不走这条登录流程，可使用下方高级配置。

授权成功后继续用户已授权的工作；如果有原任务 ID 或待确认提交，先 `wait` 或 `task recover` 恢复原任务，不能因重新登录而重新生成。被拒绝或超时不会覆盖原有账户。`login` 可用于更换账户；`logout` 清除本机浏览器凭据并尝试撤销服务端连接，保留任务和文件。网站 “个人资料 → [应用授权](https://llmapi.site/profile#authorizations)” 可统一撤销 Skill 和 MCP 授权。

浏览器登录将 `aat_` 开头的访问令牌、`art_` 开头的刷新令牌及服务地址等信息保存到本机用户配置，不保存原始 API Key。配置使用 JSON 文件和 macOS/Linux 的 `0600` 文件权限保护，未接入系统钥匙串；凭据不会写入任务数据库、日志或命令输出。并发命令用文件锁串行刷新；授权已失效或刷新结果不确定时要求重新登录，避免重放已轮换的令牌。同一 Key 的缓存标识在刷新与重新登录后保持稳定；新账户或 Key 使用另一份缓存。不能把 MCP 宿主管理的令牌复制到 runtime。

安装依赖失败时，`pip_not_available` 或 `dependency_install_failed` 的 `error.details.manual_command` 给出手动安装命令。依赖按 Python 小版本区分，更换 Python 后重新运行 `setup`。

## 诊断与高级配置

```bash
python3 "<skill-dir>/scripts/asynx.py" config status
python3 "<skill-dir>/scripts/asynx.py" doctor
python3 "<skill-dir>/scripts/asynx.py" doctor --verify
python3 "<skill-dir>/scripts/asynx.py" logout
```

`config status` 显示当前凭据来源和环境变量覆盖；`doctor` 检查版本、路径、Pillow 和文件权限。两者默认不联网；本地存在登录凭据不代表服务端授权仍有效。`doctor --verify` 读取模型目录，检查服务连接，不提交任务，不验证实际生成费用或余额。

普通用户无需设置地址。自托管部署可用 `login --base-url "https://asynx.example.com/api"`。改了服务地址需重新登录，原凭据不会发送给另一个服务。

开发者、CI 或无本机浏览器的环境可继续用 `ASYNX_API_KEY`，或由用户在自己的交互式终端运行 `configure` 输入 Asynx 分组的 API Key；不要将 Key 发进对话。`configure` 保存成功后切换为 API Key 模式，不自动验证；浏览器 `login` 成功后切换回浏览器登录。环境变量 Key 优先，存在时 `login` 会提示先移除覆盖。`logout` 只退出浏览器登录，不删除手动配置的 Key 或环境变量。

默认配置位置：macOS/Linux 为 `~/.config/asynx/config.json`，Windows 为 `%APPDATA%\Asynx\config.json`。同一系统用户下的多份 Skill 默认共用该文件；显式设置 `ASYNX_CONFIG_PATH` 可指定另一份文件。

`ASYNX_API_KEY` 与 `ASYNX_BASE_URL` 环境变量优先于配置文件；更换文件内密钥后仍异常时，应先检查覆盖来源。普通终端的临时环境变量仅影响该进程及其子进程，桌面 Agent 不一定继承，重启后通常不保留。长期使用应优先保存至配置文件。

等待单个任务时，查询请求由服务端保持，任务结束或状态变化后立即返回，因此任务一结束命令即取回结果；没有需要调整的查询间隔设置。批次仍按 `--interval` 定时推进。

## 本机数据与保存目录

未指定 `--output-dir` 时，结果保存到默认目录下按任务命名的子目录。默认目录为运行命令时所在目录的 `generated-images`；需要固定位置时，在配置文件中设置 `"output_dir": "/absolute/path"`，环境变量 `ASYNX_OUTPUT_DIR` 优先。命令行的 `--output-dir` 始终优先于两者。

宿主对单条命令有时长上限时，可设置 `"max_wait_seconds": 100`（0–86400，0 表示等到任务截止）作为等待上限的默认值，环境变量 `ASYNX_MAX_WAIT_SECONDS` 优先，命令行 `--max-wait` 再优先。到时命令返回仍在运行的任务，任务不会取消。

任务记录保存在本机数据库（macOS/Linux 为 `~/.local/state/asx/state.db`，Windows 为 `%LOCALAPPDATA%\Asynx\state.db`）。`setup` 安装的 Pillow 位于数据库同级的 `vendor/py<主版本><次版本>` 目录（例如 `~/.local/state/asx/vendor/py312`，Windows 为 `%LOCALAPPDATA%\Asynx\vendor\py312`），环境变量 `ASYNX_VENDOR_PATH` 可指定其他目录；删除该目录后重新运行 `setup` 即可恢复。记录中不保存图片内容：本地参考图处理后暂存在缓存目录的 `uploads` 子目录（macOS/Linux 为 `~/.cache/asx/uploads`，Windows 为 `%LOCALAPPDATA%\Asynx\cache\uploads`），上传一次后由任务引用。未结束的任务与批次仍需要这些暂存文件，清理交给 `prune`。用户要求清理时：

```bash
python3 "<skill-dir>/scripts/asynx.py" prune --dry-run
python3 "<skill-dir>/scripts/asynx.py" prune
python3 "<skill-dir>/scripts/asynx.py" prune --older-than-days 90
```

`prune` 删除不再被任何未结束任务或批次引用的参考图暂存文件、清除已过期的上传记录并压缩数据库，结果中的 `uploads` 给出删除的文件数与释放的字节数；加 `--older-than-days` 时还会删除更早的已结束任务与已结束批次的记录。两者都不删除任何结果文件，也不触碰未结束的任务或批次；被删除记录对应的文件仍在原处，但不再出现在 `recent` 与 `task list` 中。先用 `--dry-run` 向用户说明将处理的数量，再执行。

## 安装、更新与卸载

仓库地址为 [dawnx/asynx-skills](https://github.com/dawnx/asynx-skills)。Skill 通过以下渠道之一安装，更新与卸载使用同一渠道；三者都保留用户目录中的登录凭据、任务数据、依赖目录与已生成文件。安装或更新后重新打开会话或刷新 Skill 列表，首次安装后运行一次 `setup`。

### Claude Code 插件

仓库同时是插件市场 `asynx-skills`，提供插件 `asynx`。在会话中输入：

```text
/plugin marketplace add dawnx/asynx-skills
/plugin install asynx@asynx-skills
/plugin marketplace update asynx-skills
```

前两条完成安装，第三条在需要时获取新版本；也可在 `/plugin` 的 Marketplaces 页为该市场开启自动更新。卸载在终端运行 `claude plugin uninstall asynx@asynx-skills`。通过插件安装的 Skill 以 `/asynx:asynx` 调用。插件按版本号发布：仓库中尚未发布新版本号的改动不会下发。插件更新后安装目录可能变化，此前记下的配置命令失效时重新运行 `setup` 获取。

### skills 命令行工具

适用于 Codex 及其他支持 Agent Skills 的 Agent，需要 Node.js 22.20+：

```bash
npx skills add dawnx/asynx-skills -g
npx skills update asynx -g
npx skills remove asynx -g
```

`add` 会让用户选择要安装到的 Agent，`-a <agent>`（如 `-a codex`）直接指定，`-y` 跳过确认。`-g` 表示用户目录：Codex 为 `~/.agents/skills/asynx`，Claude Code 为 `~/.claude/skills/asynx`；省略 `-g` 则安装到当前项目（Codex 为 `.agents/skills/asynx`），此时 `update` 与 `remove` 也省略 `-g`。`npx skills check` 只检查是否有更新。其他 Agent 的目录见该工具的[说明](https://github.com/vercel-labs/skills/blob/main/docs/agents.md)。

### 手动安装

将仓库中的 `skills/asynx` 整个目录放入 Agent 的 Skill 目录，保留 `SKILL.md`、`scripts`、`runtime`、`references` 与 `agents`。更新时用新版目录替换，卸载时移除该目录。

运行环境需要 Python 3.10+，并允许 Agent 执行脚本、访问所选素材与输出目录、连接 Asynx 服务。快捷调用与文件预览方式以宿主支持为准。


### 从 asynx-image 迁移

新 Skill 名为 `asynx`，不存在两个运行时版本并存的兼容层。先保留原安装位置与正在运行的任务 ID，再通过原渠道移除旧 Skill 并安装新版：

```bash
npx skills remove asynx-image -g
npx skills add dawnx/asynx-skills -g
```

项目内安装时两条命令均省略 `-g`。Claude 插件更新后使用 `/asynx:asynx`；旧版残留时先 `claude plugin uninstall asynx@asynx-skills`，更新市场后重新安装。手动安装时先复制完整新版 `skills/asynx`，确认 `config status` 可运行，再移除旧 `asynx-image` Skill 文件夹。不要删除用户目录中的配置、`asx/state.db`、缓存或结果文件。

在新入口运行 `task list`、`batch list` 即可读取原记录；原任务仍用原 ID 等待或恢复。所有命令的任务/参数行为保持一致，只改变 Skill 安装路径与快捷调用名。新布局须安装包含这次改造的版本；旧发布 Tag 不会自动获得新目录。

### 独立 runtime 与命令行

完整 Skill 已附带唯一 runtime 源码，直接运行脚本无需先安装 runtime 包。若希望获得全局 `asynx` 命令，可从已下载、已选定版本的 Skill 在虚拟环境安装：

```bash
python3 -m venv /absolute/path/asynx-env
/absolute/path/asynx-env/bin/python -m pip install "/absolute/path/asynx/runtime"
/absolute/path/asynx-env/bin/asynx setup
```

Windows 使用环境下的 `Scripts/python.exe` 和 `Scripts/asynx.exe`。也可安装发行版提供的 `asynx_runtime-*.whl`；不要把通配符版本当成自动更新策略，应明确选择一个发布物。安装不访问 latest API，不读取开发机的其他仓库。`python -m asxlib`、`asynx` 与 Skill 脚本共用同一入口；UTF-8、信号中断恢复、Pillow 用户目录与状态路径一致。

`contract status` 显示 runtime 版本、固定的 API 契约版本与摘要。运行时不会下载最新契约；维护者从明确版本的网关发布目录导入，随 runtime 一起发布。
