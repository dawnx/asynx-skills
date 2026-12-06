# 通用任务契约

本文件从已固定版本的公开 OpenAPI 生成，不手工维护。

API 版本：`0.1.74`；契约格式：`1`。

`task submit --request-file request.json` 接受 `task_type`、`model`、`input`、`metadata`、`asset_delivery`；不接受身份、分组、服务地址、认证及 callback 配置。`input` 由服务校验，省略字段保持省略。

| task_type | 参数来源 |
| --- | --- |
| `audio.sound_effect` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `audio.speech` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `image.edit` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `image.generate` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.complete` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.convert` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.generate` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.multiview` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.multiview_edit` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.retarget` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.retopology` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.rig` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.rig_check` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.segment` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.splat` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.texture` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `model.uv` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `video.edit` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
| `video.generate` | `input` 的具体字段见公开 OpenAPI 与当前模型说明 |
