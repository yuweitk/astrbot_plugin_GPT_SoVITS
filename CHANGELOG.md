# 更新日志

## v3.4.9

### 修复

- **QQ 官方群聊语音/文字发不出去**（`40034105 群聊主动消息需要群主在群机器人资料卡中打开开关`）。
  - 原因：`_synthesize_and_send` 用 `send_by_session` 主动发送，不带触发消息的 `msg_id`，
    QQ 判定为主动消息；群没开主动发言开关就直接 400，降级重试同样失败。
  - 新增 `_send_reply_or_platform()`：先走 `event.send()`（被动回复，绑定触发消息的 `msg_id`），
    失败再退回原来的 `send_by_session` 兜底。
  - 语音、中文两条消息分别走该逻辑，保持「先语音后文字」顺序。

## v3.4.8

### 修复

- **分段拼接后中间空白太长**（实测有一段 4.8s 静音）。
  - 新增 `wavutil.squash_long_silences()`：把超过 350ms 的静音段统一压到
    350ms（只压静音帧，不碰语音帧），在 `_inference_siliconflow` 成功后、
    尾部留白之前执行；
  - 分段拼接的段间 gap 从 350ms 调到 250ms（压完静音后实际停顿约 350ms）；
  - 缓存键加 `squash_ms: 350` 版本位，旧缓存作废；
  - 实测那条 26.0s 的 3 段拼接音频压完剩 19.6s（去掉 6.4s 多余静音），
    ASR 回听内容完整、无残缺口。

## v3.4.7

### 新增

- **长文本分段合成**（规避硅基流动 CosyVoice2 长音频后段偶发的重音/杂音）。
  - 新增 `siliconflow.split_max_chars` 配置（默认 60 字，约 12 秒/段；填 0 关闭）；
  - `split_text_for_tts()`：按句号/问号/感叹号切句并合并到不超过阈值；单句过长
    优先在顿号/逗号/空格处断开，再不行硬切；
  - 分段逐条请求 `/audio/speech`，再用 `concat_wav_segments()` 拼成一段
    （段间插 350ms 静音），之后照旧走尾部留白、缓存逻辑；
  - 缓存键新增 `split_max`，改阈值会触发重新合成；
  - 实测 117 字文本切 3 段合成再拼接，ASR 回听完整、无重复。

## v3.4.6

### 修复

- **翻译「话说半截」导致听感截断**：在原有重试上增加「译文完整性」校验（B 方案）。
  - 新增 `translator.looks_complete_ja()`：必须以句末标点/括号收尾，且不能以
    「かどうか / けど / のに / ので / し / ば / たら / なら / れば」等悬空词结尾；
  - `to_japanese()` 重试条件扩展为「不是日语 **或** 结尾没说完」，并打 WARN 日志
    （仍然不阻塞，最终用最后一次译文）；
  - `JA_TTS_RULES` 新增第 8 条：每句必须写完整，不要停在半截上。

## v3.4.5

### 修复

- **语音结尾仍旧像"被截断"**：裁剪切完后，问题不在裁剪，而是 CosyVoice2 的原始
  输出结尾静音只有 0.1~0.2s（有时为 0），听感上就是话没说完就断。
  - 新增 `core/wavutil.py::append_tail_silence()`：合成结果末尾统一补 350ms 静音
    （只补不削，和 emotion_router 对 CosyVoice 的 350ms tail padding 一致），
    顺带把流式返回的坏 WAV 头（RIFF/data size 是 0xFFFFFFxx）重写为标准头；
  - 缓存键加 `tail_ms: 350` 版本位，之前无留白的旧缓存不会再被命中。

## v3.4.4

### 修复

- **语音结尾被截断、戛然而止**：移除硬编码的静音裁剪。
  - `trim_wav_silence()`（`core/audio.py`）整文件删除，`_inference_siliconflow()` 不再裁剪，
    合成结果原样缓存/发送（`trim_silence` 早已不是配置项，这里把实现也清掉）。
  - 原因：阈值按整段峰值算，句尾收得轻的音节/气声会被判成静音削掉，只剩 150ms pad，
    听起来就是说到一半断了；instruct 移除后尾部空白本来已基本消失，不需要这层兜底。
  - 同时清理了今天已被裁剪过的缓存音频（18 个），避免旧文件继续命中。

## v3.4.3

### 修复

- **中文回复里夹了日语示例时，整条被当成日语、跳过翻译**。

  `detect_lang()` 原来是「出现任意假名就判日语」，中文回复里只要引用了一句
  片假名（如 `YouTube→ユーチューブ`），就会被判成日语，直接把中文原文送进
  日语 TTS（听起来就是中文音频）。现在改为按**假名占比**判定：
  假名 / (假名 + 汉字) ≥ 0.35 才判日语，否则按中文走翻译。

- **中文人名 / 昵称被日语 TTS 念成乱码**（实测「雨爲」→译文「雨為」→ ASR 听成「アおて」）。

  `translator` 日语译文提示词新增两条规则：
  - 中文人名、昵称不写汉字，按中文读音用片假名音译（雨爲→ユーウェイ）；
  - 输出禁止出现英文字母，英文单词/品牌/缩写改写成片假名（YouTube→ユーチューブ，
    live→ライブ，Windows 11→ウィンドウズイレブン）。
  - 第一遍仍残留拉丁字母时，再补一次专门的「英文→片假名」改写请求
    （`_latin_to_kana`，最多一次）；日语原文回复的合成文本也走同一处理。

- **中文 / 英文 / 其他符号一律按日语读法合成**。
  - `translator.is_japanese()` 仅作质检参考（含假名且无拉丁字母）；
  - `to_japanese()` 译文里还有中文/英文时重试一次，但**不拦截**，仍用译文合成；
  - 提示词新增规则 7：其他语言/符号不确定读法时，一律写成五十音（片假名/平假名）；
  - `_latin_to_kana()` 兜底：LLM 改写后仍残留英文字母，就按字母逐个读成片假名
    （AI→エーアイ、OK→オーケー）；
  - 非中/日文本（纯英文等）也统一翻成日语再合成；
  - 不设拒绝合成的闸门，翻译失败时回退原文照常合成。

## v3.4.2

### 移除

- **砍掉「语气指令」（instruct）功能**。

  实测 CosyVoice2 的 `<|endofprompt|>` instruct 模式在日语文本上必复读/失控
  （不论指令用中文还是日文、不论克隆音色还是预设音色，短句也能拉成 16~24s），
  且合成文本为中文时才正常——和工作语言冲突，直接删除：
  - 删除 `siliconflow.instruct_template` 配置与 schema 项；
  - 删除 `entry_storage[].instruct` 字段；
  - `SiliconFlowClient.tts()` 不再接受 `instruct`，`input` 恒为纯文本；
  - 缓存键同步去掉 `instruct` 字段。
  - 同时移除 `siliconflow.trim_silence` 开关：首尾静音裁剪改为固定行为（不再暴露配置）。
  情绪差异改由 `voice`（音色）+ `speed_factor`（语速系数）表达。

## v3.4.1

### 修复

- **改了「语速」不生效**（核心问题）。

  原因：情绪条目的 `speed_factor` 是**绝对值**，`to_sf_params()` 直接把它当成
  `speed` 传给硅基流动接口，`_inference_siliconflow()` 又用
  `extra.get("speed") or sf.speed` —— 只要命中任意情绪条目（现在判定 LLM
  一直开着，几乎每条都会命中），`siliconflow.speed`（以及 gsv 的
  `default_params.speed_factor`）就被完全盖掉，怎么调都没用。

  现在改成「**全局基准语速 × 情绪语速系数**」的两层结构（参考
  emotion_router 的 speed_map 分层思路）：
  - 全局基准语速：gsv → `default_params.speed_factor`；siliconflow → `siliconflow.speed`；
  - 情绪条目 `speed_factor` → 相对系数（1.0 = 不偏移，<1 更慢，>1 更快；缺省/0/非法值按 1.0）；
  - 最终语速在 `core/service.py::resolve_speed()` 计算并做范围钳制
    （gsv 0.5~2.0，siliconflow 0.25~4.0），日志里会打印 `全局基准 × 情绪系数 = 最终`；
  - `/语音状态` 命令新增一行，直接列出每条情绪的最终语速，方便核对是否生效。

- **生成音频里有大段空白 + 底噪（杂音）**（`core/audio.py` 新增）。

  实测硅基流动 CosyVoice2 的两个问题：
  1. 尾部会带 **6~16s 的空白**（偶发顶到 24s 上限），空白段还有一层低电平底噪
     （rms 50~100），听起来就是「空白 + 杂音」；
  2. 在 `input` 里塞中文语气指令（`用温柔的语气说<|endofprompt|>日文`）时更容易
     出现长静音/复读，24s 的音频里真正说话只有 4s 左右。

  处理：
  - 新增 `core/audio.py::trim_wav_silence()`：按相对峰值阈值裁掉首尾静音，保留
    150ms 余量，并把流式返回的坏 WAV 头重写成标准头；裁完写入缓存。
    新增开关 `siliconflow.trim_silence`（默认 true）；
  - 若整段都是静音（疑似模型抽风），直接判失败、回退发文字，不发空音频；
  - `siliconflow.instruct_template` 默认值改为**空**（不使用情绪语气指令），
    并在 schema hint 里写明风险，需要时再手动填。

## v3.4.0

### 新增

- **硅基流动 TTS 引擎**（`provider: gsv | siliconflow`）。

  - 新增 `siliconflow` 配置段：`api_key` / `base_url` / `model`（默认 `FunAudioLLM/CosyVoice2-0.5B`）/
    `voice`（默认 `FunAudioLLM/CosyVoice2-0.5B:claire`）/ `response_format` / `sample_rate` /
    `speed` / `gain` / `timeout` / `instruct_template`（默认 `用{emotion}的语气说`）。
  - 新增 `core/siliconflow.py` 客户端（OpenAI 兼容 `/audio/speech`），沿用原插件的中日互译逻辑：
    中文回复 → 先翻译成日语 → 合成日语语音 → 补发中文原文；日语回复 → 直接合成 → 补中文译文。
  - 复用本地 GSV 的缓存（`LocalDataManager`）、会话锁、黑白名单、agent 静音等所有逻辑；
    `provider=siliconflow` 时跳过本地模型加载与 `重启GSV`。
  - `entry_storage` 新增两个可选字段：`voice`（该情绪的硅基流动音色，留空用默认）、
    `instruct`（该情绪的语气指令，留空按 `instruct_template` 用情绪名生成）。

- **LLM 情绪标记**（`emotion_marker`），参考 `astrbot_plugin_tts_emotion_router` 的思路做精简融合：

  - `on_llm_request`：在系统提示词里注入「请在回复开头写 `[EMO:情绪名]`，情绪名从情绪条目列表里选」。
  - 解析、剥离标记（含 `【】`、全角冒号、大小写等变体），并从所有 Plain 段移除，用户和 TTS 都看不到。
  - 情绪优先级：**情绪标记 > `judge.enabled_llm` LLM 判别 > 关键词匹配**。
    主 LLM 选情绪不需要额外调一次 LLM 判断。
  - `gsv_tts` 工具新增可选参数 `emotion`（情绪名），也接受 `message` 里带 `[EMO:xxx]`。
  - 与 emotion_router 的区别：不复刻它写死的 18 个英文情绪 / 关键词表 / session 状态，
    直接复用本插件「情绪条目」的 name 作为情绪枚举。

### 其它

- `on_decorating_result` 中把情绪标记的剥离提前，即使本条不合成语音（概率未命中 / agent 任务中 /
  不在黑白名单）也不会把 `[EMO:xxx]` 漏给用户。


## v3.3.1

### 修复 / 优化

- **超时导致语音失败后文字也丢失**（`main.py`）。

  `on_decorating_result` 在调用 `_synthesize_and_send` 后又无条件 `chain.clear()`，
  合成失败提前 return 时仍会把原链清空，结果语音没发出来、文字也被吞掉。
  现在只在 `_synthesize_and_send` 内部真正发送成功后才清空原链，失败时文字照常发送。

- **流式返回真正可用了**（`core/client.py`）。

  `default_params.streaming_mode=true` 以前没效果：客户端一直用 `total` 超时 + `resp.read()` 整包读。
  现在开启后会流式读取（`sock_read` 空闲超时，不再受整次总时长限制），
  并给服务端流式返回的 WAV 头补上正确的长度字段（原头部 data size 为 0，部分播放器/语音通道会当成空文件）。

- **超时错误信息不再为空**。

  `TimeoutError` 的 `str()` 是空串，之前日志只有 `TTS 推理失败:`。
  现在会写明超时时长与文本长度，并区分超时 / 网络错误 / 其他异常。

- **客户端串行化 TTS 请求**（`core/client.py`）。

  GSV 无队列，同一时间只处理一个请求。以前并发请求会在服务端排队，排队时间也算进客户端的总超时。
  现在客户端用一把全局锁串行发送，排队发生在本地、不计入 HTTP 超时，并在等待超过 1s 时打一条日志。

- 合成成功时新增一条日志：字数、音频大小、耗时，方便定位慢请求。

- `_conf_schema.json`：`client.timeout` 滑块上限 180 → 300；补充 `streaming_mode` 与超时的说明文字。

## v3.3.0

> 本版本为第三方修改版，基于原作者 Zhalslar 的 v3.1.1。详见 [NOTICE.md](NOTICE.md)。

### 新增

- 新增 **agent 任务静音**（`agent_silence`），在 bot 执行任务（调用工具）时不合成语音，保证文字消息即时送达：
  - `agent_silence.enabled`：总开关，关闭后一律按概率正常合成。
  - `agent_silence.mode`：判定模式
    - `turn`（默认）：只静音真正发起工具调用的那一轮，任务结束后的闲聊立刻恢复语音；
    - `window`：固定时长窗口，最后一次工具调用后 `window_seconds` 秒内都静音；
    - `both`：两者取并集，最严格。
  - `agent_silence.window_seconds`：窗口时长，默认 180 秒，仅 `window` / `both` 生效。
  - `agent_silence.fallback_seconds`：拿不到消息 ID 时的兜底判定窗口，默认 60 秒。
  - `agent_silence.log`：静音时是否写一条 INFO 日志，便于排查。
  - 判定依据是「这一轮消息是否发起过工具调用」，绑定到具体消息轮次，不依赖固定时长，
    因此不会出现"任务结束后的一两句闲聊被连坐静音"。
- `语音状态` 指令现在会额外显示当前处于「普通会话」还是「agent 任务中」。

### 变更

- 自动转语音改为**同步等待合成 + 每会话发送锁**：
  同一会话内的消息严格串行，前一条（含语音）发完才处理下一条，
  避免后台异步方案下"结果抢在过程前面"的因果错乱。
  仍然使用平台主动发送（`send_by_session`），合成再久也不会因事件生命周期过期而丢消息。

### 说明

- 以上功能完全在插件内实现，不修改 AstrBot 本体。

## v3.2.0

> 本版本为第三方修改版，基于原作者 Zhalslar 的 v3.1.1。详见 [NOTICE.md](NOTICE.md)。

### 新增

- 新增**会话黑白名单**（`scope`），可按会话 UMO 控制 GPT-SoVITS 是否生效：
  - `scope.mode`：`blacklist`（列表内禁用）/ `whitelist`（仅列表内启用）/ `all`（全部启用）。
  - `scope.sessions`：会话名单，支持填完整 UMO（`aiocqhttp:GroupMessage:123456`）或只填群号（`123456`）。
  - `scope.deny_reply`：手动 `说` 指令在禁用会话被拦下时的提示语，留空则静默。
  - 覆盖自动转语音、`说` 指令、LLM 工具三条链路。
  - 面板修改后即时生效，无需重载插件。
- 新增指令 `语音状态`（别名 `gsv状态` / `gsvstatus`）：输出当前会话 UMO 与判定结果，方便复制到面板配置。

### 说明

- 本功能完全在插件内实现，不修改 AstrBot 本体。

## v3.1.1-yuweiEX.2

> 本版本为第三方修改版，基于原作者 Zhalslar 的 v3.1.1。详见 [NOTICE.md](NOTICE.md)。

### 修复

- **空文本导致重复发送同一句短语音**（`core/service.py`）。

  原版 `inference()` 用 `if text:` 判断后才覆盖 `params["text"]`，文本为空时不会赋值，于是沿用了 `default_params.text` 里预置的模板文本（默认 `"おかえりなさい"`），把模板内容当成正常回复合成并发出。

  叠加两个配置因素后问题被放大：`auto.tts_prob = 1.0` 使每条回复都转语音；`cache.expire_hours = 0` 使音频永不过期。首次合成后，后续每次空文本都会命中同一份缓存，反复发出同一条约 1 秒的语音。

  修改为：空文本或纯空白文本直接返回失败结果并记录 warning，不再发起合成请求。同时必须把 `params["text"]` 无条件赋值为入参，杜绝模板文本被误用。

  > 若你的配置里 `default_params.text` 仍是模板值，建议清空；同时建议将 `cache.expire_hours` 设为非 0（如 24），避免错误音频被长期缓存。

## v3.1.1-yuweiEX.1

> 本版本为第三方修改版，基于原作者 Zhalslar 的 v3.1.1。详见 [NOTICE.md](NOTICE.md)。

### 新增

- 新增**会话黑白名单**（`scope`），可按会话 UMO 控制 GPT-SoVITS 是否生效：
  - `scope.mode`：`blacklist`（列表内禁用）/ `whitelist`（仅列表内启用）/ `all`（全部启用）。
  - `scope.sessions`：会话名单，支持填完整 UMO（`aiocqhttp:GroupMessage:123456`）或只填群号（`123456`）。
  - `scope.deny_reply`：手动 `说` 指令在禁用会话被拦下时的提示语，留空则静默。
  - 覆盖自动转语音、`说` 指令、LLM 工具三条链路。
  - 面板修改后即时生效，无需重载插件。
- 新增指令 `语音状态`（别名 `gsv状态` / `gsvstatus`）：输出当前会话 UMO 与判定结果，方便复制到面板配置。

### 说明

- 本功能完全在插件内实现，不修改 AstrBot 本体。

## v3.1.1

### 修复

- 修复配置中删除或自定义情绪条目后，默认条目仍会被自动回填覆盖的问题 (#24)。

## v3.1.0

### 新增

- 新增 `LocalDataManager`，统一管理本地音频读写与缓存逻辑。
- 新增缓存配置项：
  - `cache.enabled`：是否启用参数级缓存。
  - `cache.expire_hours`：缓存过期时间（小时，`0` 表示永不过期）。
  - `cache.path`：缓存目录。

### 优化

- TTS 推理流程支持“先查缓存再请求”：
  - 参数一致时直接复用本地音频，跳过重复推理请求。
  - 未命中时请求 GPT-SoVITS，成功后自动落盘供后续复用。
- 音频文件命名改为参数哈希命名：`gsv_<hash>.<ext>`，确保同参数稳定命中同一文件。
- 发送流程优先使用本地文件路径发送语音，无法读取时回退为 Base64 发送。
- `GSVRequestResult` 增加文本与缓存文件路径信息，便于链路透传和调试。
