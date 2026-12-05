# 3D 流程

命令使用主文的脚本前缀，参数由 `model <操作> --help` 提供；能力、来源类型和价格以当前模型说明与报价为准。模型目录用 `models --modality model`，按 `task_types` 选择操作对应的条目；只有一个可用条目时可省略模型，多条目时按 `model_required` 提示选择。

## 生成与参考图

```text
model generate --prompt "<模型描述>"
model generate --image "/absolute/path/reference.png"
```

文字与图片生成二选一。图片生成不同时接受文字描述；两者都要约束时先按用户要求生成/编辑参考图。`--from-task` 使用图片任务唯一一张本地静态图；多结果时先选定图片再传 `--image`。

多视图可直接传 `--front` 等视角图，或用 `--source` 传四视图/四视图修改任务 ID。已有四视图任务优先保留任务关联，不改用下载后重新上传的图片。生成交付 GLB，其他格式用 `model convert`。

## 后续操作

来源须已成功完成；用 `--source`（同 `--from-task`）保留原任务关联，当前操作支持本地来源时才用 `--file`。来源仍在运行时先按返回指引等待，来源不兼容时不擅自重新生成或绑定。

| 要做的事 | 操作与衔接 |
| --- | --- |
| 贴图、减面、UV、分割 | `texture`、`retopology`、`uv`、`segment`；支持哪些任务或本地文件见各自帮助 |
| 补全部件 | `complete --source` 只接分割任务；部件名取自分割结果 |
| 四视图及修改 | `multiview --image` → `multiview-edit --source` → `generate --source`；修改结果不能再次作为修改来源 |
| 高斯泼溅 | `splat --image` 返回 `.splat`，须专用查看器 |
| 绑定检查与绑定 | `rig-check` 返回 `rig_check`，没有模型文件；`rig` 返回绑定结果 |
| 动画 | `animate --source` 只接骨骼绑定任务，多个动作在同一模型文件中 |
| 格式转换 | `convert --source` 或 `--file`；多格式分别从原来源转换，转换结果不能继续作为任务来源 |

本地模型做动画必须先绑定，不能直接 `animate --file`。例如用户已要求绑定和走路动画：

```text
model rig --file "/absolute/path/robot.glb" --rig-type biped
model animate --source "<上一步成功的绑定任务 ID>" --animation preset:walk
```

动作预设随骨架类型而定：人形（`biped`，默认）用通用预设，如 `preset:idle`、`preset:walk`、`preset:run`、`preset:jump`；四足、六足、八足、蛇形、水生各只有本类型一个预设（`preset:quadruped:walk`、`preset:hexapod:walk`、`preset:octopod:walk`、`preset:serpentine:march`、`preset:aquatic:march`）；`avian` 和 `others` 没有动作预设。不匹配的动作在提交前被拒绝，不扣费。

动画依赖原绑定渠道，不凭名字猜测未确认的动画标识。检查失败、渠道不可用或来源不兼容时说明原因，不能以重新绑定绕过用户范围。需要先审核参考图或绑定结果时，在对应阶段等用户确认。

## 报价与交付

操作可能由不同模型条目提供，目录有按次或按操作定价；用当前操作的 `--quote` 获取完整报价，带本地文件时仍会先上传。动画和四视图修改按动作/视角数量计价，不能当成一次基础单价。

`model_option_not_priced` 表示所选选项未定价，可按用户决定去掉选项或更换模型；`model_operation_not_priced` 表示操作未定价，应联系支持，改参数无效。其他错误按返回的 `next_step` 处理。

等待与恢复沿用主文。交付实际 `models`、`images` 和 `files`：四视图是图片；绑定检查只给结论，不虚构文件；有预览图时同时提供。只有实际检查后才说明拓扑、骨骼、动画或视觉质量，下载成功不代表这些已验收。3D 没有批次命令，多个任务仅在用户已授权范围内逐个执行。

完整示例见 [媒体工作流](https://docs.llmapi.site/zh/guide/asynx-workflows.md#model3d)，参数见当前 `--help`。
