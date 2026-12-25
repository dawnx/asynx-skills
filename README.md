# Asynx Agent Skills

[English](README.en.md) · [LLMAPI 官网](https://llmapi.io) · [模型价格](https://llmapi.io/pricing) · [使用文档](https://docs.llmapi.io/zh/guide/agent-skill-asynx) · [游戏工作流](https://docs.llmapi.io/zh/guide/asynx-game-development) · [发行版本](https://github.com/dawnx/asynx-skills/releases)

**用 AI Agent 制作游戏素材。**

在 Codex、Claude Code 等支持 Agent Skills 和本地工具的助手中，用自然语言创作图片、视频、语音音效与 3D 模型。Asynx 支持参考图编辑、批量任务、进度查询和中断恢复，也能在本机缩放、裁剪、切图与转换图片格式。

适用于游戏素材制作、产品设计和内容创作。Skill 与本地处理代码以 MIT 协议开源；在线生成使用 Asynx 服务，按账户报价计费，与 LLMAPI 共用余额。

## 从一个游戏任务开始

| 任务 | 制作流程 | 示例 |
| --- | --- | --- |
| 道具与技能图标 | 参考游戏截图 → 确认样图 → 按清单批量制作 | [游戏美术](https://docs.llmapi.io/zh/guide/asynx-prompts-game-art) |
| 角色表情与场景变体 | 原始参考图 → 分别编辑 → 对照审核 | [多图参考与编辑](https://docs.llmapi.io/zh/guide/asynx-prompts-editing) |
| 3D 道具与角色动画 | 文字、单图或多视图 → 模型 → 贴图、骨骼与预设动作 | [3D 与角色动画](https://docs.llmapi.io/zh/guide/asynx-prompts-3d) |
| 台词与技能音效 | 选择音色或描述声音 → 生成 → 下载试听 | [音频工作流](https://docs.llmapi.io/zh/guide/asynx-workflows#audio) |
| 素材接入游戏 | 核对项目规格 → 整理交付副本 → 授权接入 → 游戏内检查 | [完整项目流程](https://docs.llmapi.io/zh/guide/asynx-prompts-projects#game-integration) |

项目接入与运行检查由具备相应工具的 Agent 完成。模型能力、生成效果和引擎导入要求需分别核对。

## 安装

运行环境要求 Python 3.10+。已有 API Key 或有效的浏览器授权时直接沿用。首次连接可在浏览器登录授权，仅持有 Key、没有网页登录权限的用户也可直接配置 Key。无需配置 MCP，仅使用本地图片处理功能时无需凭证。

### Claude Code

本仓库同时提供可独立安装的 Python runtime 和一个插件市场，提供 `asynx` 插件。在 Claude Code 会话中依次输入：

```text
/plugin marketplace add dawnx/asynx-skills
/plugin install asynx@asynx-skills
```

安装后 Skill 以 `/asynx:asynx` 调用。

### Codex 与其他 Agent

使用开源的 [`skills` 命令行工具](https://github.com/vercel-labs/skills)，需要 Node.js 22.20+：

```bash
npx skills add dawnx/asynx-skills -g
```

命令会列出本机检测到的 Agent 供选择，也可用 `-a codex` 直接指定。`-g` 安装到用户目录，所有项目可用（Codex 为 `~/.agents/skills/asynx`）；省略 `-g` 时安装到当前项目（Codex 为项目内的 `.agents/skills/asynx`）。各 Agent 的目录见该工具的 [Agent 列表](https://github.com/vercel-labs/skills/blob/main/docs/agents.md)。

### 手动安装

不使用以上工具时，将本仓库的 `skills/asynx` 整个目录复制到 Agent 的 Skill 目录（例如 `~/.agents/skills/asynx`），具体位置以该 Agent 的说明为准。更新时用新版目录替换，卸载时移除该目录。

### 完成设置

安装或升级后回到 Agent 对话，要求“设置 Asynx”。Agent 准备依赖并检查现有配置，沿用已有 Key 或有效的浏览器授权。

没有凭证时，可在浏览器登录账户，核对所选 Asynx 分组和 Key 后确认授权；没有可用 Key 时可在确认时创建。如果你只有 Key、没有网页登录权限，告诉 Agent，它会指导你在自己的终端运行 `configure` 输入 Key，无需网页登录，也不要把 Key 发到对话中。详见[登录与维护](skills/asynx/references/setup.md)。

## 开始使用

安装并连接账户后，可以先发送：

```text
请用 Asynx 为我的游戏制作一个治疗药水图标。
参考我提供的背包截图，先确认画风、视角、实际显示尺寸与透明背景要求。
先告诉我样图报价，我确认后生成；完成后展示图片和保存位置，暂不替换游戏素材。
```

之后可以继续描述任务：

- “生成一张机械键盘的产品图，横版。”
- “把刚才那张键盘外壳换成深绿色，其他保持不变。”
- “生成一枚 SVG 格式的咖啡杯图标。”
- “生成一个小猫挥手的 GIF 动画。”
- “把这张产品图作为首帧，生成 5 秒的环绕展示视频，伴随轻柔音乐。”
- “把这段文字原样读出来，先帮我挑选一个中文音色。”
- “生成 3 秒钟科幻按钮启动的音效。”
- “生成一把木质扶手椅的 3D 模型。”
- “用刚才那张产品图生成 3D 模型，面数控制在 5 万以内。”
- “给刚才的角色模型绑定骨骼，加一个走路动画，再导出 FBX。”
- “用这张猫的图片先生成四视图，把正面改成戴帽子，再用四视图生成 3D 模型。”
- “生成 12 张不同配色的键盘图，先提交，稍后我再查进度。”
- “继续上次的任务，完成后把结果给我。”
- “把这张图片裁成正方形，再转成 WebP。”

也可直接要求 Agent“使用 Asynx 生成图片”。快捷调用方式因 Agent 与安装方式而异：Codex 输入 `$asynx`；Claude Code 通过插件安装时输入 `/asynx:asynx`，通过 `skills` 工具或手动安装时输入 `/asynx`。安装后若未出现，请重新打开会话或刷新 Skill 列表。

单个任务默认等待完成后交付文件；需要稍后查看时，可要求“先提交”。批量任务支持查询进度、暂停与继续；离开对话后，已提交的任务继续生成，剩余项目可在返回后由 Agent 继续提交。

每张图的描述或尺寸不同时，可以一次给出清单（例如“按这 20 条文案各生成一张”），由 Agent 建成一个批次。想先了解费用时，可要求“先报价”：只查询价格，不提交、不扣费。账户余额、密钥或模型出现问题时，批次会自动暂停并说明原因，问题解决后可继续，已受理的任务不会重复提交。

图片支持指定模型、画幅比例与质量；修改本地图片时默认保持原图比例与分辨率档位。本地参考图在上传限制内时原样上传，超出时才缩小并编码，单独上传一次并由任务引用，同一批次共用的参考图不会重复上传。

可直接描述用途、画幅或像素尺寸；未指定画幅时由 Agent 按用途选择（用途不明确时为 3:2），分辨率档位使用服务默认设置。指定尺寸不被支持时会给出提示，不会擅自修改后重新生成；实际尺寸以结果文件为准。

也可生成 SVG 矢量图和 GIF 动画，交付原始文件。未指定模型时由服务选用默认模型（普通图片、SVG/GIF 和视频各有默认值，可在管理后台调整）；明确指定模型时保留用户选择。更多用法见[高级图片参数](skills/asynx/references/operations.md#高级图片参数与结果格式)。

视频支持指定时长、画幅与分辨率，对白、音效或配乐要求可直接写入描述。支持图片与首尾帧输入；视频、音频参考须提供 URL。参数详情见[视频操作](skills/asynx/references/video.md)。

音频支持文字转语音、音色查询和文字生成音效，沿用 Asynx 登录、报价、任务恢复与下载。保留原文，显式参数原样传入，未指定时由服务选择；交付 MP3/WAV 原始音频。流程见[音频操作](skills/asynx/references/audio.md)。使用前以本机 `audio --help` 确认所安装目录包含音频命令；只有网关更新不会使旧 Skill 自动获得这些命令，更新时须替换完整 Skill 目录或 runtime 包，保留已有登录与任务记录。

3D 支持文字、单图或多视图生成，也可做贴图、重拓扑、骨骼绑定、动画与格式转换。流程见 [3D 操作](skills/asynx/references/model3d.md)，具体选项查询当前命令的 `--help`，能力与价格查询服务。

等待中断或下载失败时，可继续获取原结果，无需重新生成。提交被服务拒绝时会明确说明任务未创建、未扣费，以及需要调整参数、处理账户还是稍后再试。提交过程中断、不确定是否成功时，Agent 会先向服务查询原任务，不会重复提交。取消已开始的任务仍可能产生费用。

结果默认保存在当前目录的 `generated-images` 下，按日期与描述命名子目录；可在[配置与维护](skills/asynx/references/setup.md#本机数据与保存目录)中设置固定的保存目录，或清理本机任务记录与参考图暂存文件（不删除已生成的文件）。

## 费用与共用余额

Asynx 用户报价、任务账单与 Skill 使用积分（`CREDITS`）表示调用额度，**与 LLMAPI 共用同一账户余额，按积分扣费**。报价与账单保留原数值和小数精度，例如 `0.085` 显示为 `0.085 积分`；实际费用以服务返回的任务账单为准。历史任务也按原数值显示积分，不重新扣费。

## 登录与账户

要求 Agent“登录 Asynx”即可打开授权页，“检查 Asynx 连接”可检查当前状态。登录凭据保存在本机用户目录，多处安装共用同一份：

| 系统 | 配置文件 |
| --- | --- |
| macOS / Linux | `~/.config/asynx/config.json` |
| Windows | `%APPDATA%\Asynx\config.json` |

新确认的连接默认长期有效，访问令牌自动刷新；既有带截止时间的连接保留原期限，重新授权后才获得长期连接。关联 Key 仍须有效。需要换账户时重新登录；要求“退出 Asynx”会清除本机浏览器凭据并尝试撤销连接，保留任务和已生成文件。也可在网站的 “个人资料 → [应用授权](https://llmapi.io/profile#authorizations)” 卡片撤销授权。仅持有 API Key 的用户无需网页登录；本地凭证、环境变量覆盖、自托管地址与远程无浏览器环境见[配置与维护](skills/asynx/references/setup.md)。

## 更新与卸载

更新与卸载通过安装时使用的渠道完成，两者都保留登录凭据、任务记录、图片处理依赖与已生成文件。

从 v0.7.12 起，首次检查配置或连接服务时，会将保存的官方旧地址 `https://asynx.llmapi.site/api` 自动改为 `https://asynx.llmapi.io/api`。API Key 用户可直接继续使用。原来通过旧域名登录的用户，请让 Agent “登录 Asynx”并重新授权一次。若手动设置了 `ASYNX_BASE_URL` 指向旧地址，请移除该变量或改用新地址。自托管地址不变。

之前下载失败的任务可以让 Agent “用原任务 ID 补下载”，无需重新生成。

| 安装方式 | 更新 | 卸载 |
| --- | --- | --- |
| Claude Code 插件 | 会话中输入 `/plugin marketplace update asynx-skills` | 终端运行 `claude plugin uninstall asynx@asynx-skills` |
| `skills` 工具 | `npx skills update asynx -g` | `npx skills remove asynx -g` |
| 手动安装 | 用新版 `skills/asynx` 替换原目录 | 移除该目录 |

安装到项目内的副本，去掉 `skills` 命令中的 `-g`。Claude Code 中可在 `/plugin` 的 Marketplaces 页为 `asynx-skills` 开启自动更新；更新后重新打开会话生效。

## 更多用法

- [操作参考](skills/asynx/references/operations.md)：批量任务、本地图片工具、输入限制与中断恢复。
- [视频操作](skills/asynx/references/video.md)：视频参数、参考素材与视频批次。
- [音频操作](skills/asynx/references/audio.md)：公开音色、语音与音效、批次和音频交付。
- [3D 模型操作](skills/asynx/references/model3d.md)：文字或图片生成 GLB 模型，绑定检查、骨骼绑定、动画与格式转换，参数、交付与恢复。
- [模型与提示词](skills/asynx/references/model-prompting.md)：模型能力查询、版本核对与在线资料发现。
- [配置与维护](skills/asynx/references/setup.md)：浏览器登录、依赖设置、自托管地址、诊断与更新。

需要接入自有工作流或工作台时，可调用公开 API 或封装脚本命令。任务应通过公开接口管理，请勿直接操作 Skill 的数据库；密钥交由可信后端或本地程序保管。


## 共享 runtime 与旧安装迁移

`skills/asynx/runtime/asxlib` 是唯一客户端实现；Skill 脚本仅加载它。复制完整 Skill 即可执行，不依赖尚未发布的包或相邻开发仓库。`python -m pip install ./skills/asynx/runtime` 可在虚拟环境安装 `asynx` 命令；正式发行同时提供 runtime wheel。独立包和 Skill 都沿用原配置、任务记录、Pillow 与缓存目录。

从 `asynx-image` 升级须通过原渠道移除旧安装，再安装 `asynx`，不能只执行旧名称的 update。`skills` 用户运行 `npx skills remove asynx-image -g` 后再运行本页安装命令；Claude 插件更新后入口为 `/asynx:asynx`；手动安装替换 Skill 文件夹即可。**不要删除用户目录中的配置或状态。** 完整步骤与 Windows 命令见[安装与迁移](https://docs.llmapi.io/zh/guide/agent-skill-asynx.md) 和 [独立 runtime](https://docs.llmapi.io/zh/guide/asynx-runtime.md#updates)。从 v0.7.3 起正式发行包含新目录和独立 runtime wheel；既有 v0.7.2 Tag 不包含这些内容。

Skill 独立完成浏览器登录、上传、任务与下载。Claude Code 插件包同时附带可选远程 MCP 配置，支持该配置的宿主自动加载服务地址，再由用户授权；单独安装 Skill 无需安装或配置 MCP。连接与凭证边界见 [MCP](skills/asynx/references/mcp.md)。通用 API 参数使用 `asynx task submit --request-file request.json`，保留同样的幂等、恢复与报价路径，见[通用请求](skills/asynx/references/requests.md)。

## 维护固定契约

网关发布目录须包含 `manifest.json`、`openapi.json` 和 `client-contract.json`。显式导入校验 SHA-256 与契约格式 1，并生成通用任务 envelope 及命令参考：

```bash
python3 scripts/import-contract.py /absolute/path/versioned-contract-bundle
```

提交审核导入后的版本与差异；构建、安装和普通命令不抓取 latest。测试直接读取 runtime 包内契约，避免维护第二份 fixture。具体模型能力与默认模型仍从当前账号的服务查询，不冻结在文档。

集中验证命令：

```bash
python3 -m pip wheel --no-deps --wheel-dir /tmp/asynx-wheels ./skills/asynx/runtime
ASYNX_TEST_WHEEL=/tmp/asynx-wheels/asynx_runtime-0.7.4-py3-none-any.whl python3 -m unittest discover -s tests -q
```

`ASYNX_TEST_WHEEL` 指向本次构建的明确 wheel；安装入口测试在临时环境实际安装该 wheel，验证 console/module/独立 Skill，未提供时只跳过 wheel 安装部分。

## 精简 Skill 与命令手册

`SKILL.md` 只保留执行、恢复、交付与按需路由；本地参考保留复杂操作的关键衔接。参数以当前 CLI 的 `--help` 为准，模型能力与价格通过已授权服务查询。在线文档由 [llms.txt](https://docs.llmapi.io/llms.txt) 发现，不是每次生成的前置步骤。

维护者从明确选定的 runtime 导出命令定义，交给文档仓库显式导入：

```bash
python3 scripts/export-cli-reference.py /absolute/path/asynx-cli-reference.json
```

导出不读取用户凭据、不联网、不执行任务；快照包含 runtime/API 版本和定义源码摘要。发行流程随 wheel 附带该 JSON。文档构建只读取审核后的快照，按命令生成页面，不访问开发机相邻仓库。在线手册与本机版本不同时，本地帮助优先；不能仅按网站新增参数调用旧 runtime。
