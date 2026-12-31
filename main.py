import asyncio
import base64
import random
import time

from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star
from astrbot.core import AstrBotConfig
from astrbot.core.message.components import Plain, Record
from astrbot.core.message.message_event_result import MessageChain
from astrbot.core.platform.message_session import MessageSesion
from astrbot.core.platform import AstrMessageEvent

from .core.client import GSVApiClient, GSVRequestResult
from .core.config import PluginConfig
from .core.emotion import EmotionJudger
from .core.entry import EntryManager
from .core.local_data import LocalDataManager
from .core.marker import EmotionMarker
from .core.scope import ScopeManager
from .core.service import GPTSoVITSService
from .core.siliconflow import SiliconFlowClient
from .core.translator import Translator

class GPTSoVITSPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context)
        self.local_data = LocalDataManager(self.cfg)
        self.entry_mgr = EntryManager(self.cfg)
        self.client = GSVApiClient(self.cfg)
        self.sf_client = SiliconFlowClient(self.cfg)
        self.judger = EmotionJudger(self.cfg)
        self.translator = Translator(self.cfg)
        self.service = GPTSoVITSService(
            self.cfg, self.client, self.local_data, sf_client=self.sf_client
        )
        self.marker = EmotionMarker(self.cfg)
        self.scope = ScopeManager(self.cfg)
        # 每会话一把发送锁：保证同一会话内的消息严格串行，
        # 语音合成慢时后续消息会等待，而不是抢先发出导致因果错乱。
        self._session_locks: dict[str, asyncio.Lock] = {}

        # 「agent 任务」判定：umo -> (本轮用户消息 id, 最近一次工具调用时间)
        # 关键：判据必须绑定到「这一轮消息」，不能用固定时长的窗口。
        # 否则 agent 任务结束后的一两句闲聊也会被连坐静音。
        self._agent_turn: dict[str, tuple[str, float]] = {}


    async def initialize(self):
        if self.cfg.enabled:
            await self.service.load_model()

    async def terminate(self):
        await self.client.close()
        await self.sf_client.close()

    @staticmethod
    def _to_record(res: GSVRequestResult) -> Record:
        if res.file_path:
            try:
                return Record.fromFileSystem(res.file_path)
            except Exception:
                logger.warning(f"无法读取文件：{res.file_path}, 已忽略")
                pass

        if not res.data:
            raise ValueError("无法获取结果数据")

        b64 = base64.urlsafe_b64encode(res.data).decode()
        return Record.fromBase64(b64)


    async def _get_emotion_params(
        self,
        event: AstrMessageEvent,
        text: str,
        marker_label: str | None = None,
    ) -> dict | None:
        entry = None

        # 1) 主 LLM 在回复开头写的 [EMO:情绪名]：优先级最高，零额外 LLM 调用
        if marker_label:
            entry = self.entry_mgr.get_entry(marker_label)

        # 2) 兼容旧行为：单独调一次 LLM 判断情感
        if entry is None and self.cfg.judge.enabled_llm:
            labels = self.entry_mgr.get_names()
            emotion = await self.judger.judge_emotion(event, text=text, labels=labels)
            if emotion:
                entry = self.entry_mgr.get_entry(emotion)

        # 3) 关键词兜底
        if entry is None:
            entry = self.entry_mgr.match_entry(text)

        if entry is None:
            return None

        provider = (self.cfg.provider or "gsv").strip().lower()
        if provider == "siliconflow":
            sf = self.cfg.siliconflow
            return entry.to_sf_params(default_voice=sf.voice)
        return entry.to_params()

    @filter.on_llm_request()
    async def on_llm_request(self, event: AstrMessageEvent, request) -> None:
        """注入情绪标记提示词，让主 LLM 自己决定这条回复的情绪（[EMO:情绪名]）。"""
        if not self.cfg.enabled or not self.marker.enabled:
            return
        try:
            if not self.scope.is_allowed(event.unified_msg_origin):
                return
            names = self.entry_mgr.get_names()
            if not names:
                return
            sp = getattr(request, "system_prompt", "") or ""
            instr = self.marker.build_instruction(names)
            if instr and instr not in sp:
                request.system_prompt = (instr + "\n" + sp).strip() if sp else instr
        except Exception as exc:
            logger.warning(f"[GSV] 注入情绪标记提示词失败：{type(exc).__name__}: {exc}")

    @staticmethod
    def _turn_key(event: AstrMessageEvent) -> str:
        """本轮用户消息的唯一标识，用来把状态绑定到「这一轮」。"""
        msg_obj = getattr(event, "message_obj", None)
        mid = getattr(msg_obj, "message_id", None)
        return str(mid) if mid else ""

    @filter.on_using_llm_tool()
    async def _watch_tool_calls(self, event: AstrMessageEvent, tool, tool_args) -> None:
        """记录「这一轮消息」是否发起过工具调用。

        判据必须是工具调用本身：
        - 不能用 on_llm_response：内核里它只在 tools_call_name 为空时才触发；
        - 也不能用固定时间窗口：任务结束后紧接着的闲聊会被连坐静音。
        所以记下 (本轮消息 id, 时间)，装饰阶段比对是不是同一轮消息。
        """
        if not self.cfg.enabled:
            return
        if not self.cfg.agent_silence.enabled:
            return
        try:
            umo = str(event.unified_msg_origin)
            key = self._turn_key(event)
            prev = self._agent_turn.get(umo)
            self._agent_turn[umo] = (key, time.time())
            if self.cfg.agent_silence.log and (prev is None or prev[0] != key):
                logger.info("[GSV] 本轮发起工具调用 → 视为 agent 任务，不合成语音")
        except Exception as exc:
            logger.warning(f"[GSV] 记录工具调用状态失败：{type(exc).__name__}: {exc}")

    def _in_agent_task(self, event: AstrMessageEvent) -> bool:
        """当前这一轮是否属于 agent 任务。

        三种模式：
          turn   按消息轮次判断（默认）——只有真正调用了工具的那一轮静音，
                 任务结束后紧接着的闲聊会正常合成语音。
          window 固定时长窗口——最后一次工具调用后 window_seconds 秒内都静音，
                 即最初那版 180 秒的行为，适合连续指挥、追问不断的情况。
          both   两者取并集，最严格：同一轮静音，且任务结束后一段时间内也静音。
        """
        cfg = self.cfg.agent_silence
        if not cfg.enabled:
            return False

        rec = self._agent_turn.get(str(event.unified_msg_origin))
        if rec is None:
            return False

        rec_key, ts = rec
        mode = str(cfg.mode or "turn").strip().lower()

        try:
            window = float(cfg.window_seconds)
        except (TypeError, ValueError):
            window = 180.0
        within_window = (time.time() - ts) <= window

        if mode == "window":
            return within_window

        key = self._turn_key(event)
        if key and rec_key:
            same_turn = key == rec_key
        else:
            # 拿不到消息 id 时退回兜底窗口（同一轮内必定很接近）
            try:
                fallback = float(cfg.fallback_seconds)
            except (TypeError, ValueError):
                fallback = 60.0
            same_turn = (time.time() - ts) <= fallback

        if mode == "both":
            return same_turn or within_window
        return same_turn

    @filter.on_decorating_result(priority=14)
    async def on_decorating_result(self, event: AstrMessageEvent):
        """消息入口。

        这里是「同步等待合成」的写法，和原版一致。
        同步阻塞有一个重要副作用：同一会话的后续消息必须等本次处理完，
        因此消息顺序天然与产生顺序一致，不会出现"结果抢在过程前面"。

        唯一改动是最后一段：改用平台主动发送（send_by_session），
        不依赖事件生命周期与 msg_id 时效，所以合成再久也不会把消息弄丢。
        """
        if not self.cfg.enabled:
            return

        result = event.get_result()
        if not result:
            return
        chain = result.chain
        if not chain:
            return

        # 先剥离 LLM 情绪标记（即使本条不合成语音，也不能让用户看到 [EMO:xxx]）
        marker_label: str | None = None
        if self.marker.enabled:
            for seg in chain:
                if isinstance(seg, Plain) and seg.text:
                    cleaned, label = self.marker.parse(seg.text)
                    if label and marker_label is None:
                        marker_label = label
                    if cleaned != seg.text:
                        seg.text = cleaned

        if not self.scope.is_allowed(event.unified_msg_origin):
            return

        # agent 任务期间：不合成、不等待，文字走正常流程立即送达。
        # 注意这里必须 return 而不是清空 chain —— chain 保持原样，
        # 交由后续流程把文字发出去，所以他看到的每一条都是即时的。
        if self._in_agent_task(event):
            if self.cfg.agent_silence.log:
                logger.info("[GSV] agent 任务进行中，跳过语音合成（文字即时发送）")
            return

        cfg = self.cfg.auto

        if cfg.only_llm_result and not result.is_llm_result():
            return
        if random.random() > cfg.tts_prob:
            return

        # 收集所有Plain文本片段
        plain_texts = []
        for seg in chain:
            if isinstance(seg, Plain):
                plain_texts.append(seg.text)

        # 仅允许只含有Plain的消息链通过
        if len(plain_texts) != len(chain):
            return

        # 合并所有Plain文本
        combined_text = "\n".join(plain_texts)
        if not combined_text.strip():
            return

        # 仅允许一定长度以下的文本通过
        if len(combined_text) > cfg.max_msg_len:
            return

        umo = str(event.unified_msg_origin)
        # 同一会话内串行：前一条（含语音合成）发完，才处理下一条
        lock = self._session_locks.setdefault(umo, asyncio.Lock())
        async with lock:
            # 注意：这里不能无条件 chain.clear()。
            # _synthesize_and_send 只在语音真正发送成功后才清空原链；
            # 合成失败时保留原链，交给正常流程把文字发出去。
            await self._synthesize_and_send(
                event, chain, combined_text, umo, marker_label=marker_label
            )

    async def _synthesize_and_send(
        self,
        event: AstrMessageEvent,
        chain: list,
        combined_text: str,
        umo: str,
        marker_label: str | None = None,
    ) -> None:
        """合成并发送：先语音后文字。失败时保持原链不动，交由正常流程发文字。"""
        params = await self._get_emotion_params(
            event, combined_text, marker_label=marker_label
        )

        # 合成文本 / 附带显示文本
        if self.cfg.translate.enabled:
            tts_text, display_text = await self.translator.prepare(event, combined_text)
        else:
            tts_text, display_text = combined_text, None

        # 同步等待：保证顺序，且失败时原文字照常发送
        res = await self.service.inference(tts_text, extra_params=params)
        if not bool(res):
            return

        try:
            record = self._to_record(res)
        except Exception as exc:
            logger.warning(f"[GSV] 构造语音组件失败：{type(exc).__name__}: {exc}")
            return

        # 先发语音
        if await self._send_reply_or_platform(event, umo, [record]):
            logger.info("[GSV] 语音已发送")
        else:
            logger.warning("[GSV] 语音发送失败")

        # 再发文字（原译文/原文），间隔确保顺序稳定
        note = ""
        if (
            self.cfg.translate.enabled
            and self.cfg.translate.keep_text
            and display_text
        ):
            template = self.cfg.translate.text_template or "{text}"
            try:
                note = template.format(text=display_text)
            except (KeyError, IndexError):
                note = display_text
        if note:
            await asyncio.sleep(0.6)
            if await self._send_reply_or_platform(event, umo, [Plain(note)]):
                logger.info("[GSV] 文字已发送")
            else:
                logger.warning("[GSV] 文字发送失败")

        # 清空原链，避免 respond 阶段重复发送同一内容
        chain.clear()

    async def _send_reply_or_platform(
        self, event: AstrMessageEvent, umo: str, components: list
    ) -> bool:
        """优先走事件被动回复（带触发消息 msg_id），失败再退回平台主动发送。

        QQ 官方群聊里 send_by_session 不带 msg_id 会被算作主动消息，
        群没开「主动在群聊内发言」就直接 40034105；而 event.send 用的是
        本条触发消息的 msg_id，属于被动回复，不受该开关限制。
        """
        if await self._send_via_event(event, components):
            return True
        logger.info("[GSV] 事件回复失败，退回平台主动发送")
        return await self._send_by_platform(umo, components)

    async def _send_via_event(
        self, event: AstrMessageEvent, components: list
    ) -> bool:
        """用当前事件回复（被动回复，绑定触发消息的 msg_id）。"""
        try:
            send = getattr(event, "send", None)
            if send is None:
                return False
            # 清掉上一次可能残留的 send_buffer，避免合并发送
            await event.send(event.chain_result(list(components)))
            return True
        except Exception as exc:
            logger.warning(f"[GSV] 事件回复发送失败：{type(exc).__name__}: {exc}")
            return False

    async def _send_by_platform(self, umo: str, components: list) -> bool:
        """用平台主动发送，不依赖事件生命周期与 msg_id 时效。"""
        try:
            session = MessageSesion.from_str(umo)
            for platform in self.context.platform_manager.get_insts():
                if str(platform.meta().id) == str(session.platform_name):
                    await platform.send_by_session(session, MessageChain(components))
                    return True
            logger.warning(f"[GSV] 找不到会话对应的平台：{umo}")
        except Exception as exc:
            logger.warning(f"[GSV] 平台主动发送失败：{type(exc).__name__}: {exc}")
        return False

    @filter.command("说", alias={"gsv", "GSV"})
    async def on_command(self, event: AstrMessageEvent):
        """说 <内容>, 直接调用GSV合成语音"""
        if not self.cfg.enabled:
            return
        if not self.scope.is_allowed(event.unified_msg_origin):
            reply = (self.cfg.scope.deny_reply or "").strip()
            if reply:
                yield event.plain_result(reply)
            return

        text = event.message_str.partition(" ")[2]

        if self.cfg.translate.enabled:
            tts_text, display_text = await self.translator.prepare(event, text)
        else:
            tts_text, display_text = text, None

        res = await self.service.inference(tts_text)

        if not bool(res):
            yield event.plain_result(res.error)
            return

        chain = [self._to_record(res)]
        if (
            self.cfg.translate.enabled
            and self.cfg.translate.keep_text
            and display_text
        ):
            template = self.cfg.translate.text_template or "{text}"
            try:
                note = template.format(text=display_text)
            except (KeyError, IndexError):
                note = display_text
            chain.append(Plain(note))
        yield event.chain_result(chain)

    @filter.command("语音状态", alias={"gsv状态", "gsvstatus"})
    async def on_status(self, event: AstrMessageEvent):
        """查看当前会话的 UMO 与语音开关状态"""
        umo = event.unified_msg_origin
        agent_state = "agent 任务中（不合成语音）" if self._in_agent_task(event) else "普通会话（按概率合成）"

        # 语速 = 全局基准语速 × 情绪语速系数（便于确认改动是否生效）
        provider = (self.cfg.provider or "gsv").strip().lower()
        if provider == "siliconflow":
            base_speed = self.cfg.siliconflow.speed
        else:
            base_speed = self.cfg.default_params.get("speed_factor", 1.0)
        parts = [
            f"{e.name}×{e.speed_multiplier:g}={float(base_speed or 1.0) * e.speed_multiplier:g}"
            for e in self.entry_mgr.entries
        ]
        speed_info = f"全局基准语速：{base_speed}（{provider}）"
        if parts:
            speed_info += "\n最终语速：" + " / ".join(parts)

        yield event.plain_result(
            f"当前会话 UMO：{umo}\n{self.scope.describe(umo)}\n模式：{agent_state}\n{speed_info}"
        )

    @filter.command("重启GSV", alias={"重启gsv"})
    async def tts_control(self, event: AstrMessageEvent):
        """重启GPT_SoVITS"""
        if not self.cfg.enabled:
            return
        yield event.plain_result("重启TTS中...(报错信息请忽略，等待一会即可完成重启)")
        await self.service.restart()

    @filter.llm_tool()
    async def gsv_tts(
        self,
        event: AstrMessageEvent,
        message: str = "",
        emotion: str = "",
    ):
        """
        用语音输出要讲的话
        Args:
            message(string): 要讲的话
            emotion(string): 可选，情绪名（从已配置的情绪条目名里选，如 温柔/开心/生气），留空则自动判断
        """
        try:
            if not self.scope.is_allowed(event.unified_msg_origin):
                return "当前会话已禁用语音功能"
            message, marker_label = self.marker.parse(message)
            label = marker_label or (emotion or "").strip() or None
            params = await self._get_emotion_params(event, message, marker_label=label)

            if self.cfg.translate.enabled:
                tts_text, display_text = await self.translator.prepare(event, message)
            else:
                tts_text, display_text = message, None

            res = await self.service.inference(tts_text, extra_params=params)
            if not bool(res):
                return res.error

            chain = [self._to_record(res)]
            if (
                self.cfg.translate.enabled
                and self.cfg.translate.keep_text
                and display_text
            ):
                template = self.cfg.translate.text_template or "{text}"
                try:
                    note = template.format(text=display_text)
                except (KeyError, IndexError):
                    note = display_text
                chain.append(Plain(note))
            await event.send(event.chain_result(chain))
        except Exception as e:
            return str(e)
