# 操作流程

下文省略主文的脚本前缀。具体参数用对应命令的 `--help` 查询；完整手册见 [runtime](https://docs.llmapi.site/zh/guide/asynx-runtime.md)。

## 批次

同一描述多份结果用 `batch create --prompt "<描述>" --total N`；不同描述用 `batch create --items-file "/absolute/path/items.jsonl"`。清单格式和可覆盖字段见 `batch create --help`。`--total` 是任务数，`--count` 是每个任务的输出数；单图模型生成多个独立结果用 `--count 1`，不是关联组图。

- `create`、`add` 会开始提交；`wait` / `poll` 会继续提交待处理项。仅查询已有任务用 `batch status "<id>" --refresh`，不想提交新项时不要用 `batch wait`。
- `pause` 停止后续提交，远端已有任务继续；`resume` 后用 `wait` 推进。`cancel` 停止待提交项并请求取消已提交项，不保证远端立即停止。
- `add` 仅用于进行中或暂停的批次，默认继承模板；显式覆盖只影响新增项。换模型、操作类型或在普通图片与 SVG/GIF 间切换时新建批次。更换编辑底图时重新提供对应蒙版/标注；去掉图层则新建批次。
- 每项描述不同用清单，不把 `--total N` 当成 N 个镜头。视频批次用 `--operation video.generate`，不支持 `--from-task`，应选定素材路径。
- 单项失败只处理该项，不重做整批。`auto_paused` 时说明 `submission_blocked` / `action_required` 的原因，解决后再继续；进程停止后待提交项不会自动推进。
- `--quote` 返回整批报价，不建批次；本地素材仍会先上传。恢复与交付沿用主文，使用实际的 `batch.files`。

## 输入图片

本地文件和 Data URL 参考图限静态 PNG/JPEG/WebP；URL 交由服务校验。runtime 负责上传和必要的方向/尺寸处理，Agent 无需预先压缩。保留原字节可用 `--keep-reference-original`，超限时停止；不要因模型拒绝尺寸而擅自缩图。

本地输入按网关默认上限接受最多 32 Mi 像素、单边 16383 像素；单图 10 MiB、合计 20 MiB。符合限制且无需修正方向的图片保持原字节，16MP 输出可直接再次编辑。服务或模型可能有更低限制，仍以其校验结果为准。编辑自动档位按模型目录给出的各档位像素面积选择；目录没有说明面积的特殊档位不会被猜测，先查模型说明，必要时明确指定 `--image-size`。

编辑 URL 图片或多张比例不同的图片时须明确输出比例或像素。`edit --from-task` 会使用该任务全部本地图片，只编辑某张时传 `--image`。

`--mask` 接受不透明黑白/灰度 PNG，或同时含完全透明和完全不透明区域的 PNG。先读模型说明，确认它采用哪种表示、哪一区域会修改及是否要求与原图像素尺寸完全一致；黑白值与透明值不能互相替代。runtime 保留蒙版原字节，不自动缩放、反相或转换表示；本地大小和比例限制见 `edit --help`。

不同模型的蒙版表示不通用：不要把一个模型的透明蒙版直接当作另一个模型的黑白蒙版。

`--markup` 用与原图等大的透明 PNG，随原图同步缩放；不能与 `--mask` 同时使用。先确认模型支持：能编辑图片不等于支持蒙版，也不保证未选区域像素完全不变。图片内标注作为普通参考图，与专用标注参数是不同用法。

## 高级图片参数与结果格式

`--output-format svg` / `gif` 请求原格式结果；透明背景、GIF 帧参数及嵌套参数先读模型说明，再查 `generate --help` 或 `edit --help`。不在本地维护模型能力表。

拆层、抠图、深度图等多输出编辑，先读模型说明。说明写明一次请求可返回全部图层或多张结果时，用一个任务完成，不按对象拆成多个任务；按实际返回的 `files` 交付，层数与顺序以实际结果为准。

分层 SVG 可内嵌 PNG/JPEG/WebP 图层，并通过 `@import` 引用 Google Fonts；runtime 只接受这两种外部内容。服务另给扁平预览时一并下载为 PNG，与 SVG 同列于 `files`/`images`：SVG 是结果，预览只用于快速查看。预览下载失败会显示 `preview_unavailable`，主结果仍可交付。单任务用 `wait "<id>"`、批次用 `batch status "<id>" --refresh` 补下载预览，无需重新生成。

PNG、JPEG、WebP 和 SVG 结果以流式方式下载，单文件上限为 256 MiB。GIF 和本地参考图的限制不变。

GIF 可由文字或静态参考图生成，不是对已有 GIF 帧进行编辑；GIF/SVG 不能作为本地参考图。未指定尺寸时 runtime 使用自动尺寸，编辑也不继承静态图比例。用户明确参数保留，服务拒绝时不自动猜尺寸或改模式重提。

`--params-file` 接受图片快捷命令参数及 `extra` 对象，例如 `{"extra":{"prompt_upsampling":false}}`；也可直接用 `--extra '{"prompt_upsampling":false}'` 传入 `input.extra`。批次清单各项可用 `extra` 覆盖共享设置。参数按第一层键合并，同名键由较具体的设置覆盖，嵌套对象整体替换，`false`、`0`、`null` 保留，空对象不会清空继承值。模型专属字段以当前模型说明为准；凭据、身份和传输设置不能放入 `extra`。

其他公开 API 字段读 [通用请求](requests.md)。提示词优化模式只在模型支持时使用，不映射为质量/复杂度，也不因失败偷偷改值。

## 本地图片工具

`image --help` 列出查看、转换、缩放、裁剪、切图、蒙版和预览拼图命令，仅处理静态 PNG/JPEG/WebP，无需登录。它们不提供自动抠图、补边或视频剪辑。需要本地加工时保留原图，说明生成尺寸与加工后尺寸；预览拼图不替代独立结果文件。

## 任务恢复与取消

已有任务的恢复顺序见主文。缺少本机记录时用 `history` 查远端历史；`task recover` 只查询原提交。`submission_pending` 时继续确认，不换新键发送。取消用 `task cancel` 或 `batch cancel`；停止等待不等于取消。
