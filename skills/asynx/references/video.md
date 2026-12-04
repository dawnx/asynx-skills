# 视频流程

参数查询 `video generate --help`；命令使用主文的脚本前缀。普通视频由服务选择默认模型，特殊能力通过 `models describe` 确认；探索时用 `models --modality video`。

```text
video generate --prompt "<视频描述>"
video generate --first-frame "/absolute/path/start.png" --last-frame "/absolute/path/end.png" --prompt "<过渡要求>"
```

- 只有 `--first-frame` 是首帧，`--reference` 是普通参考图；尾帧必须配首帧。多张素材按传参顺序写清用途。
- `--from-task` 将该任务唯一一张本地图片用作首帧；多个结果时选定一张，传 `--first-frame`。
- 本地图片交给 runtime 上传。视频/音频参考只接受服务可读 URL，不能传本机路径，也不自动上传到第三方服务。
- 声音要求写入提示词，实际能力以模型为准；不把图片参数用于视频。此快捷命令生成新视频，不提供本地剪辑或 `video edit`。
- 多镜头用不同提示词的任务或清单；批次见 [批次](operations.md#批次)。`batch wait` 会提交待处理项，仅看进度用 `batch status --refresh`。

等待、恢复与补下载按主文执行，始终使用原任务 ID。交付实际 `videos` / `files`；`images` 可能只是封面。下载成功不代表已检查时长、音轨或内容，需验收时再检查用户指定部分。

更多流程见 [媒体工作流](https://docs.llmapi.site/zh/guide/asynx-workflows.md#video)。
