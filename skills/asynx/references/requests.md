# 通用任务请求

已有快捷命令时优先使用它们处理本地素材；需要公开 API 新增参数或已有 CLI 尚未映射的输入时，使用同一 runtime 的通用入口。命令前缀可为 `asynx`，或 `python3 "<skill-dir>/scripts/asynx.py"`。

先查所选模型的 `models describe --model "名称" --examples`，据此写入 JSON。例如：

```json
{
  "task_type": "image.generate",
  "input": {
    "prompt": "一张横版山间咖啡馆插画",
    "aspect_ratio": "16:9"
  }
}
```

```bash
asynx task submit --request-file /absolute/path/request.json --quote
asynx task submit --request-file /absolute/path/request.json --max-wait 50
asynx task submit --request-file /absolute/path/request.json --detach --idempotency-key my-request-001
```

`--quote` 不创建任务；提交后按返回的 `next_action_args` 继续原任务。`--idempotency-key` 是原请求的标识，原样重试使用同一值；不同请求不能复用。JSON 不注入默认模型、质量或其他 input 参数，也不删除显式值。受理、SQLite 日志、未知提交恢复和下载都与快捷命令使用同一实现。

支持的 envelope 与任务类型见[固定契约](task-contract.md)。参数文件不接受认证、用户/分组、服务地址、请求头或 callback 配置；认证由 `login` 管理，开发者也可使用 `configure`。`input` 的业务约束由服务校验，实际能力以模型说明为准。请求文件最多 1 MiB，不能包含重复 JSON 字段、非有限数或本机内部缓存 token。

这里调用公开 Task API，不调用管理端原生渠道测试。图片编辑仍须提供非空 `prompt`；图片字段使用 URL、Data URL 或已上传的 `file_id`，不把厂商原生纯 Base64 请求直接作为 Task 输入。`mask` 放在 `image.edit` 的输入中，不能借 `extra` 绕过任务类型与素材检查。

图片和音频快捷命令通过 `--extra` 覆盖 `input.extra`；其他未覆盖的公开参数可通过此入口提交。音频使用 `audio.speech` 或 `audio.sound_effect`，沿用[音频流程](audio.md)的音色、报价与恢复要求。不要把 ElevenLabs Key、`xi-api-key` 或厂商地址放入请求文件。

图片保留真实模型名称，原生模式通过 `input.mode` 或快捷命令的 `--mode` 传入：
`flux-3.1-image` 支持 `fast` / `quality`（默认 `quality`），
`flux-tools/outpainting-v1` 支持 `high` / `fast`（默认 `high`）。
模式影响价格，使用 `--quote` 查询；不要把它改成 `quality` 或放入 `extra`。
批次清单也可逐项指定 `mode`。例如：

```bash
asynx generate --model flux-3.1-image --mode fast --image-size 2K --prompt "一张横版山间咖啡馆插画" --quote
```

未指定模式时客户端省略该字段，由网关在受理时固定默认模式；恢复任务沿用原请求。
旧目录中的 `flux-3.1-image-fast` / `flux-3.1-image-quality` 和
`flux-outpainting-high` / `flux-outpainting-fast` 保持原来的固定模式，不能用 `--mode` 切换。

## 本地素材先上传

```bash
asynx file upload /absolute/path/reference.png --purpose vision
asynx file upload /absolute/path/model.glb --purpose model
```

命令返回 `file_id`，不会生成任务。图片遵循现有上传边界，可加 `--keep-original` 在超限时停止；模型文件遵循现有 GLB/FBX/OBJ/STL 上传边界。把返回的 ID 放入公开输入要求的位置，例如 `input.reference_images` 或 `input.source.file_id`。也可使用模型支持的 HTTP(S) URL。

通用请求文件不读取或转换输入里的本机路径，不要把 `/Users/...`、`C:\...` 或内部 `asx-upload:` token 当成远程文件。文件 ID 只能由有权限的同一账号/Key 使用，过期后须重新上传；新请求应使用新幂等键，原提交状态不明时先恢复，不能直接换键重提。
