# 语音与音效

命令使用主文的脚本前缀，沿用 Asynx 登录与余额。普通任务省略模型，由服务选择；需要发现模型时用 `models --modality audio`，特殊参数查 `models describe --model "<名称>"`。

```text
audio voices --search "<音色关键词>"
audio speech --text "<原文>" --voice-id "<查询返回的音色 ID>"
audio sound-effect --prompt "<音效描述>" --duration 3
```

- 语音 `--text` 保留原文、标点和空白，不自动翻译、改写或加入表演标记。未指定音色时先查 `audio voices`，根据用户要求选择公开音色；查询不生成或扣取生成费用。`has_more` 为真时可带返回的 `--next-page-token` 继续查询，保留相同模型和搜索条件。
- 语音可指定 `--language-code`、`--voice-settings '<JSON 对象>'`、`--seed`；音效可指定 `--duration`、`--loop` / `--no-loop`、`--prompt-influence`。省略未明确指定的可选参数，不注入本地模型、时长或音色参数默认值。
- 其他模型参数使用 `--extra '<JSON 对象>'`，例如 `--extra '{"apply_text_normalization":"off"}'`；先查模型说明，不改写用户明确值，也不放入厂商凭据或请求地址。
- 输出格式使用模型支持的原生名称，例如 `--output-format mp3_44100_128`、`--output-format wav_44100`。不把用户指定采样率或码率替换成其他档位；不接受裸 PCM 冒充 WAV。
- 询价加 `--quote`；按时长计费的音效以受理时预留金额为上限，较短结果按实测时长结算，最终费用以服务返回的任务账单为准。
- 默认等待并下载，需要只提交时加 `--detach`。恢复、补下载、取消按主文操作，始终使用原任务 ID；已提交但结果不明或下载失败时不重新付费生成。

## 批次

相同内容生成多份可用 `batch create --operation audio.speech --text "<原文>" --voice-id "<音色 ID>" --total 3`，或 `--operation audio.sound_effect --prompt "<描述>"`。

不同内容用 `--items-file /absolute/path/items.jsonl` 替换 `--text` / `--prompt`。语音每行一个 `{"text":"原文"}`，音效每行一个 `{"prompt":"描述"}`；也接受字符串。可在各对象内明确覆盖对应任务的公开音频参数（音效时长字段为 `duration_seconds`），其他参数沿用创建批次时的设置。音色既可共享，也可在每项提供 `voice_id`。

批次共享参数可用 `--extra`，单项可写 `{"text":"原文","extra":{"apply_text_normalization":"off"}}`；`batch add` 也支持 `--extra`。与图片相同，`extra` 按第一层键合并，同名键由单项覆盖，嵌套对象整体替换，`false`、`0`、`null` 原样保留，空对象不清空继承值。

先报价用 `--quote`，音频按不同完整输入分别询价；超过 20 种输入时拆分报价。已有批次用 `batch add` 追加（语音 `--text`，音效 `--prompt`），`batch wait` 继续提交剩余项目；仅查看用 `batch status --refresh`。

交付实际 `audios` / `files`，支持播放的宿主内联音频并附原文件链接。结果的 `duration_seconds`、`sample_rate`、`channels` 来自本地文件结构，不代表已试听内容，也不用于自行重算费用；MP3 时长会在完整帧检查后扣除可识别的元数据帧及编码器声明的首尾填充。查找历史结果用 `recent --modality audio --query "<原文或文件名>"`。首版不提供声音克隆、变声、音乐、转录或实时对话。
