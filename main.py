import asyncio
import base64
import random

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
from .core.scope import ScopeManager
from .core.service import GPTSoVITSService
from .core.translator import Translator

class GPTSoVITSPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.cfg = PluginConfig(config, context)
        self.local_data = LocalDataManager(self.cfg)
        self.entry_mgr = EntryManager(self.cfg)
        self.client = GSVApiClient(self.cfg)
        self.judger = EmotionJudger(self.cfg)
        self.translator = Translator(self.cfg)
        self.service = GPTSoVITSService(self.cfg, self.client, self.local_data)
        self.scope = ScopeManager(self.cfg)
        # 后台补发语音的任务集合：持有引用防止被 GC 回收
        self._bg_tasks: set[asyncio.Task] = set()

    async def initialize(self):
        if self.cfg.enabled:
            await self.service.load_model()

    async def terminate(self):
        await self.client.close()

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
        self, event: AstrMessageEvent, text: str
    ) -> dict | None:
        entry = None

        if self.cfg.judge.enabled_llm:
            labels = self.entry_mgr.get_names()
            emotion = await self.judger.judge_emotion(event, text=text, labels=labels)
            if emotion:
                entry = self.entry_mgr.get_entry(emotion)

        if entry is None:
            entry = self.entry_mgr.match_entry(text)

        return entry.to_params() if entry else None

    @filter.on_decorating_result(priority=14)
    async def on_decorating_result(self, event: AstrMessageEvent):
        """消息入口"""
        if not self.cfg.enabled:
            return
        if not self.scope.is_allowed(event.unified_msg_origin):
            return
        cfg = self.cfg.auto

        result = event.get_result()
        if not result:
            return
        chain = result.chain
        if not chain:
            return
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

        # 仅允许一定长度以下的文本通过
        if len(combined_text) > cfg.max_msg_len:
            return

        # 不再同步等待合成：TTS 单句可能要几十秒，同步等待会让消息错过发送窗口，
        # 表现为"音频保存了但没发出"。改为后台合成，再用平台主动发送补上，
        # 既不受事件生命周期限制，也保证先语音后文字的顺序。
        params = await self._get_emotion_params(event, combined_text)

        if self.cfg.translate.enabled:
            tts_text, display_text = await self.translator.prepare(event, combined_text)
        else:
            tts_text, display_text = combined_text, None

        # 清空原链，避免文字被单独抢先发出；由后台任务统一发送。
        fallback_text = combined_text
        umo = event.unified_msg_origin
        chain.clear()

        task = asyncio.create_task(
            self._background_tts_send(
                event, tts_text, params, display_text, fallback_text, umo
            )
        )
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _background_tts_send(
        self,
        event: AstrMessageEvent,
        tts_text: str,
        params: dict | None,
        display_text: str | None,
        fallback_text: str,
        umo: str,
    ) -> None:
        """后台合成语音，然后一次性发送 [语音, 文字]。

        TTS 服务可能极慢（实测单句 18~60 秒），同步等待会让消息错过发送窗口。
        这里改为后台合成 + 平台主动发送（send_by_session），不依赖事件生命周期，
        顺序保证「语音在前、文字在后」。

        任何环节失败都兜底发送纯文字，绝不出现"什么都没收到"。
        """
        components: list = []

        try:
            res = await self.service.inference(tts_text, extra_params=params)
        except Exception as exc:
            logger.warning(f"[GSV] 后台合成异常：{type(exc).__name__}: {exc}")
            res = None

        if res is not None and bool(res):
            try:
                components.append(self._to_record(res))
            except Exception as exc:
                logger.warning(f"[GSV] 构造语音组件失败：{type(exc).__name__}: {exc}")

        # 文字部分：优先用译文模板，拿不到就用原文
        note: str | None = None
        if self.cfg.translate.enabled and self.cfg.translate.keep_text and display_text:
            template = self.cfg.translate.text_template or "{text}"
            try:
                note = template.format(text=display_text)
            except (KeyError, IndexError):
                note = display_text

        if not components:
            # 合成失败或组件构造失败：只发文字，保证内容不丢
            logger.warning("[GSV] 语音合成失败，改为发送纯文字")
            note = note or fallback_text
            sent = await self._send_by_platform(umo, [Plain(note)], event)
            if sent:
                logger.info("[GSV] 已发送纯文字（语音合成失败兜底）")
            else:
                logger.error("[GSV] 主动发送失败，消息未能送达")
            return

        # 关键：QQ 官方把 Record + Plain 合并成一条 msg_type=7 的语音消息时，
        # 随附文字不会显示。所以拆成两条独立消息：先语音，再文字。
        voice_sent = await self._send_by_platform(umo, components, event)
        logger.info(f"[GSV] 语音已发送：{voice_sent}")

        if note:
            # 稍等片刻，确保两条消息顺序稳定
            await asyncio.sleep(0.6)
            text_sent = await self._send_by_platform(umo, [Plain(note)], event)
            logger.info(f"[GSV] 文字已发送：{text_sent}")
            if not text_sent:
                logger.warning("[GSV] 文字发送失败，语音已送达")

    async def _send_by_platform(
        self, umo: str, components: list, event: AstrMessageEvent
    ) -> bool:
        """用平台主动发送；拿不到平台时退回 event.send。"""
        # 优先：可持久化会话 + 平台实例，不受事件生命周期限制
        try:
            session = MessageSesion.from_str(umo)
            for platform in self.context.platform_manager.get_insts():
                if str(platform.meta().id) == str(session.platform_name):
                    await platform.send_by_session(session, MessageChain(components))
                    return True
            logger.warning(f"[GSV] 找不到会话对应的平台：{umo}")
        except Exception as exc:
            logger.warning(f"[GSV] 平台主动发送失败：{type(exc).__name__}: {exc}")

        # 兜底：事件还活着的话直接发
        try:
            await event.send(event.chain_result(components))
            return True
        except Exception as exc:
            logger.warning(f"[GSV] event.send 兜底也失败：{type(exc).__name__}: {exc}")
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
        yield event.plain_result(
            f"当前会话 UMO：{umo}\n{self.scope.describe(umo)}"
        )

    @filter.command("重启GSV", alias={"重启gsv"})
    async def tts_control(self, event: AstrMessageEvent):
        """重启GPT_SoVITS"""
        if not self.cfg.enabled:
            return
        yield event.plain_result("重启TTS中...(报错信息请忽略，等待一会即可完成重启)")
        await self.service.restart()

    @filter.llm_tool()
    async def gsv_tts(self, event: AstrMessageEvent, message: str = ""):
        """
        用语音输出要讲的话
        Args:
            message(string): 要讲的话
        """
        try:
            if not self.scope.is_allowed(event.unified_msg_origin):
                return "当前会话已禁用语音功能"
            params = await self._get_emotion_params(event, message)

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
