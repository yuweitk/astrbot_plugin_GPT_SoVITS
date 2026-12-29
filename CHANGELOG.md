# 更新日志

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
