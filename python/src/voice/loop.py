"""VoiceLoop — 语音对话状态机（Phase 6，P6-1/2/3 已确认）。

两层状态中的**对话层**：采集层 state（capturing/speaking/waiting_source，
daemon 维护）保持不变；本模块管理对话生命周期：

    idle → woken → listening → thinking → speaking → (followup) → listening …

转移由 Hub.tap 全量事件驱动（wake/vad/asr/tts），每状态配超时任务。
打断（P6-1）：speaking 期间 wake 命中 → speaker.stop() → woken。
hfp 播放模式下采集全程在线，KWS 播报期间可命中；a2dp 模式下仅在
麦克风恢复间隙后可达（行为退化但不错误）。

配置：config/voice.toml [loop]。
事件：loop/state {from,to,reason,turn} + turn/end {outcome, 各段耗时}
"""
from __future__ import annotations

import asyncio
import logging
import re
import time

from .player import _looks_like_network_error   # P11-1：断网判据（ASR+TTS 共用）

log = logging.getLogger("voice.loop")

IDLE = "idle"
WOKEN = "woken"            # 唤醒确认后等首句（woken_timeout_s 静默回 idle）
LISTENING = "listening"    # 对话听取中（followup 窗口/最长 listening_max_s）
TRANSCRIBING = "transcribing"  # 段已结束、转写在飞（感知提前：说完即"识别中"）
THINKING = "thinking"      # agent 处理中（think_timeout_s）
SPEAKING = "speaking"      # TTS 播报中（tts/done 驱动收尾）

# 话术（合成走主链路；断网时 Speaker 兜底播 net-unavailable 预合成文件）
PHRASE_ASR_ERR = "语音识别暂时不可用，请稍后再试。"
PHRASE_ASR_ERR_OFFLINE = "网络不可用，请稍后再试。"   # P11-1：断网时只用预合成，不合成
PHRASE_AGENT_TIMEOUT = "我遇到了问题，请稍后再试。"
PHRASE_AGENT_ERR = "我遇到了问题，请稍后再试。"

# 唤醒词前缀剥离。2026-09-25 重构：此前是写死「你好丁满」的静态正则，面板换词后
# 失配——「嘿，丁满。」剥不掉被当指令发模型，且真指令段被"迟到丢弃"顶掉
# （症状：唤醒后立刻触发、模型收到唤醒词）。现改为按 cfg.wake.keyword 动态匹配：
#   - 逐字 pypinyin 无声调比对（同音容错：嘿/黑、丁/叮），字间允许标点/空白；
#   - 问候头（嘿/你好等）与核心名（去头后）均可单独成单元，允许 stutter/重复
#     最多 4 个单元（2026-09-11 实测 ASR 会"你好，你好丁满"式重复）；
#   - 单元后可带 吧/嘛 等语气词（旧 [吧嘛] 行为保留）；
#   - keyword 缺失或 pypinyin 不可用时退回下方静态正则（你好丁满 时代兜底）。
try:
    from pypinyin import Style, lazy_pinyin
except ImportError:                                    # pragma: no cover
    lazy_pinyin = None

_WAKE_PREFIX = re.compile(
    r"^\s*(?:(?:你{1,3}好[，,、.。\s]*){0,3})?丁满[吧嘛]?[。.!！？?\s,，]*")

_SEPS = "，,、.。！!？?·…\t "
_TAIL = "吧嘛呐呢啊"
_GREET_HEADS = "嘿哈嗨喂哦噢诶呃哎"


def _py(ch: str) -> str:
    r = lazy_pinyin(ch, style=Style.NORMAL, errors=lambda x: x)
    return r[0] if r else ch


def _match_unit(s: str, i: int, target_py: list) -> int | None:
    """从 s[i] 起匹配 target_py（逐字同音，字间跳过分隔符）；返回结束下标。"""
    k, j = 0, i
    while j < len(s):
        if s[j] in _SEPS:
            j += 1
            continue
        if k >= len(target_py):
            break
        if _py(s[j]) != target_py[k]:
            return None
        k += 1
        j += 1
    return j if k == len(target_py) else None


def strip_wake_prefix(text: str, keyword: str | None = None) -> str:
    """剥离句首唤醒词（动态 keyword + 同音容错 + stutter/重复问候）；
    剩余为空表示纯唤醒词段。"""
    kw = "".join(c for c in (keyword or "") if c not in _SEPS)
    if not kw or lazy_pinyin is None:
        return _WAKE_PREFIX.sub("", text, count=1).strip()

    if kw.startswith("你好") and len(kw) > 2:
        head, core = "你好", kw[2:]
    elif kw[0] in _GREET_HEADS and len(kw) > 1:
        head, core = kw[0], kw[1:]
    else:
        head, core = "", kw
    # 匹配单元：整词 / 核心名（followup 裸称呼"丁满，几点了"）/ 问候头（stutter 前缀）
    kw_py = [_py(c) for c in kw]
    units: list[tuple[list, bool]] = [(kw_py, True)]
    if core and core != kw:
        units.append(([_py(c) for c in core], True))
    if head:
        units.append(([_py(c) for c in head], False))

    # 句首叠音压缩（2026-09-11 实测 ASR 会出"你你你好，丁满。"）：首音节的
    # 同音相邻重复去掉一个（你你你好→你好；嘿，嘿丁满→嘿丁满），迭代到不重复。
    t = text
    while True:
        e1 = _match_unit(t, 0, [kw_py[0]])
        if e1 is None:
            break
        e2 = _match_unit(t, e1, [kw_py[0]])
        if e2 is None:
            break
        t = t[e1:]

    i, hit = 0, False
    for _ in range(4):                       # 前缀单元上限（重复问候/叠词）
        while i < len(t) and t[i] in _SEPS:
            i += 1
        if i >= len(t):
            break
        for unit_py, significant in units:
            if not significant and hit:
                continue       # 问候头只允许出现在整词之前（防"嘿丁满黑名单"吃掉黑）
            end = _match_unit(t, i, unit_py)
            if end is not None:
                if significant:
                    hit = True
                    while end < len(t) and t[end] in _TAIL:  # 语气词
                        end += 1
                i = end
                break
        else:
            break
    if not hit:
        return text.strip()
    while i < len(t) and (t[i] in _SEPS or t[i] in _TAIL):
        i += 1
    return t[i:].strip()


class VoiceLoop:
    """对话状态机。daemon 在 Hub.broadcast 上挂 tap → on_event（同步，事件循环内）。"""

    def __init__(self, cfg: dict, hub, speaker, agent, asr=None):
        self.hub = hub
        self.speaker = speaker
        self.agent = agent          # AgentBackend 协议（echo_agent / Phase 7 bridge）
        self.asr = asr              # 2026-09-19：可选，上下文增强历史钩子
                                    # （BailianMmAsr.note_user/note_reply）
        lc = cfg.get("loop") or {}
        self.woken_timeout_s = float(lc.get("woken_timeout_s", 8))
        self.listening_max_s = float(lc.get("listening_max_s", 30))
        self.think_timeout_s = float(lc.get("think_timeout_s", 60))
        self.followup_window_s = float(lc.get("followup_window_s", 8))
        # P9-3 旁人过滤（2026-12-06）：模型按提示词约定对"不是对我说的"段
        # 只回该标记；引擎识别后静默跳过 TTS、回 followup 倾听（对话不断）。
        # 提示词侧的约定见 voice-agents.json 的 agent.prompt（无约定则本逻辑惰性）。
        self.bystander_marker = str(lc.get("bystander_marker", "（旁人）")).strip()
        # 工具过渡语（P7c：tool/call 时播预合成话术，替代纯垫乐的"无解释等待"；
        # 只对慢工具播（web_search 秒~十几秒），voice_volume 类本地快工具不播）
        self.tool_filler = bool(lc.get("tool_filler", True))
        self.tool_filler_tools = {str(x) for x in (lc.get("tool_filler_tools") or ["web_search"])}
        self._tool_filled = False          # 每轮只播一次
        self._turn_reply_chars = 0         # 本轮已到达的模型文本量（前置文本替代固定过渡语的判据）
        # 唤醒词前缀剥离用（2026-09-25：动态跟随面板换词，见 strip_wake_prefix）
        self.wake_keyword = str((cfg.get("wake") or {}).get("keyword") or "").strip()

        self.state = IDLE
        self.turn = 0
        self._timer: asyncio.Task | None = None
        self._timer_kind = ""
        self._agent_task: asyncio.Task | None = None
        self._interrupt_pending = False   # wake 打断等 tts/interrupted 收尾
        self._idle_after_speak = False    # 错误播报后直接回 idle（判据 3/5：不进 followup）
        self._outcome_override = ""       # 错误播报轮的真实结局（tts 收尾时结算 turn）
        self._seg_start_ts = 0.0          # 最近 vad/start 时刻（followup 新轮基准）
        # 本轮自唤醒以来是否已收到有效指令（2026-11-22 修复：原来用"本段来自
        # woken"标记判纯唤醒词段，但唤醒后 VAD 立刻 vad/start → 标记失效 →
        # 「说了唤醒词又重复一遍」会被当噪声收尾回 idle，用户感觉完全没反应）
        self._turn_has_cmd = False
        self._metrics: dict = {}
        log.info("loop ready: keyword=%r followup=%ss woken=%ss listening_max=%ss think=%ss",
                 self.wake_keyword, self.followup_window_s, self.woken_timeout_s,
                 self.listening_max_s, self.think_timeout_s)

    # ---------- 对外查询（daemon 门控 / 状态快照） ----------

    def wants_asr(self) -> bool:
        """daemon._on_seg_end 门控：仅对话中的段才转写（P6-idle 决策）。

        注：transcribing 由 vad/end 转入（tap 同步先于本门控查询），
        woken 期的段（唤醒词段/连说段）同样转写。
        """
        return self.state in (WOKEN, LISTENING, TRANSCRIBING)

    # ---------- 事件入口（Hub.tap，同步；异步动作用 ensure_future 派生） ----------

    def on_event(self, msg: dict) -> None:
        t = msg.get("type")
        if t == "wake/detected":
            self._ev_wake()
        elif t == "vad/start":
            self._ev_vad_start()
        elif t == "vad/end":
            self._ev_vad_end()
        elif t == "asr/final":
            self._ev_asr_final(msg)
        elif t == "asr/error":
            self._ev_asr_error(msg.get("error") or None)
        elif t == "tts/start":
            self._ev_tts_start()
        elif t == "tts/done":
            self._ev_tts_done()
        elif t == "tts/interrupted":
            self._ev_tts_interrupted()

    # ---------- 转移 ----------

    def _to(self, state: str, reason: str) -> None:
        if state == self.state:
            return
        old, self.state = self.state, state
        log.info("loop: %s -> %s (%s) turn=%d", old, state, reason, self.turn)
        # 思考等待音乐（2026-09-20）：离开思考/转写态且未进播报 → 停。
        # 转入 SPEAKING 不在此停——TTS 首句合成期（2-7s）仍需音乐垫，
        # 由首次回复音频写入（speaker._write → music_stop）精确接棒。
        if old in (THINKING, TRANSCRIBING) and state != SPEAKING:
            asyncio.ensure_future(self.speaker.music_stop())
        asyncio.ensure_future(self.hub.broadcast({
            "type": "loop/state", "from": old, "to": state,
            "reason": reason, "turn": self.turn}))

    def _arm(self, kind: str, seconds: float) -> None:
        self._disarm()
        self._timer_kind = kind
        self._timer = asyncio.ensure_future(self._timer_fire(kind, seconds))

    def _disarm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._timer_kind = ""

    async def _timer_fire(self, kind: str, seconds: float) -> None:
        await asyncio.sleep(seconds)
        if self._timer_kind != kind or self.state not in self._state_for(kind):
            return  # 已被后续转移取代
        if kind == "woken":
            self._disarm()
            self._end_turn("no-speech")           # 判据 3/4：静默回 idle 不播报
            self._to(IDLE, "woken-timeout")
        elif kind == "listening":
            self._disarm()
            self._end_turn("listen-timeout")      # 判据 3：listening 强切
            self._to(IDLE, "listening-timeout")
        elif kind == "thinking":
            self._disarm()
            log.warning("thinking 超时 %.0fs", seconds)
            self._cancel_agent()
            asyncio.ensure_future(self._speak_then_idle(
                PHRASE_AGENT_TIMEOUT, "think-timeout"))
        elif kind == "followup":
            self._disarm()                        # P6-2：窗口内无新句
            self._to(IDLE, "followup-timeout")

    @staticmethod
    def _state_for(kind: str):
        return {"woken": {WOKEN}, "listening": {LISTENING},
                "thinking": {THINKING, TRANSCRIBING},
                "followup": {LISTENING}}[kind]

    # ---------- 事件处理 ----------

    def _ev_wake(self) -> None:
        # 先结算被唤醒打断的旧轮（保留旧轮指标；错误播报轮优先真实结局）
        if self.state == SPEAKING:
            self._end_turn(self._outcome_override or "barge-in")
        elif self.state in (THINKING, TRANSCRIBING):
            self._end_turn(self._outcome_override or "barge-in-think")
            self._cancel_agent()
        elif self.state != IDLE:
            self._end_turn("rewake")
        # 开新轮
        self.turn += 1
        self._metrics = {"turn": self.turn, "wake_ts": time.time()}
        self._turn_has_cmd = False          # 新轮：还没听到有效指令
        self._interrupt_pending = False
        self._idle_after_speak = False
        self._outcome_override = ""
        if self.state == SPEAKING:
            # P6-1 打断：停播（tts/interrupted 收尾时转 woken；确认音由 daemon._on_wake 播）
            self._interrupt_pending = True
            asyncio.ensure_future(self._interrupt_speak())
            return
        if self.state in (THINKING, TRANSCRIBING):
            self._to(WOKEN, "wake-cancel")        # P6-3：thinking 期唤醒 = 取消本轮
            self._arm("woken", self.woken_timeout_s)
            return
        # idle / woken / listening 再唤醒：重开一轮
        self._to(WOKEN, "wake")
        self._arm("woken", self.woken_timeout_s)

    async def _interrupt_speak(self) -> None:
        try:
            await self.speaker.stop()             # 杀 pw-cat，ms 级静音
        except Exception as e:  # noqa: BLE001
            log.warning("打断 stop 失败: %s", e)

    def _ev_vad_end(self) -> None:
        if self.state in (WOKEN, LISTENING):
            # 段结束、转写即将启动（daemon 门控在 tap 之后查询，此刻状态
            # 已含本转移）→ 立即显示"识别中"（2026-09-11 用户感知：说完
            # 2-3s 才见"思考中"；转写在飞即提示，快档提前 ~1s）
            self._metrics["listen_end_ts"] = time.time()
            self._disarm()
            self._to(TRANSCRIBING, "transcribing")
            self._arm("thinking", self.think_timeout_s)

    def _ev_vad_start(self) -> None:
        self._seg_start_ts = time.time()
        if self.state == TRANSCRIBING:
            # 用户抢话补充：新段覆盖（旧段转写到达时按 LISTENING 语义处理/丢弃）
            self._to(LISTENING, "speech-again")
            self._arm("listening", self.listening_max_s)
        elif self.state == WOKEN:
            # 用户开始说话：woken 超时让位给 listening 上限（判据 3 的 8s 只管"不说话"）
            self._to(LISTENING, "speech-start")
            self._arm("listening", self.listening_max_s)
        elif self.state == LISTENING and self._timer_kind == "followup":
            # P6-2 窗口内开口：免唤醒继续，切回 listening 上限计时
            self._arm("listening", self.listening_max_s)

    def _ev_asr_final(self, msg: dict) -> None:
        if self.state not in (WOKEN, LISTENING, TRANSCRIBING):
            log.info("loop: 丢弃迟到 asr/final（%s 态）", self.state)
            return
        if self._metrics.get("outcome"):
            # followup 连续对话的新句（上轮已结算）：开新轮，基准为本段开口时刻
            self.turn += 1
            self._metrics = {"turn": self.turn,
                             "wake_ts": self._seg_start_ts or time.time()}
        self._metrics["listen_end_ts"] = self._metrics.get("listen_end_ts") or time.time()
        self._metrics["asr_done_ts"] = time.time()
        # 剥离句首唤醒词（连说场景）；剥离后为空 = 纯唤醒词段 / 噪声段
        text = strip_wake_prefix((msg.get("text") or "").strip(),
                                 self.wake_keyword)
        if not text:
            # 2026-11-22 用户实测修复：唤醒后 VAD 马上升起 vad/start，本轮
            # 还没收到任何有效指令时出现的"空段"极可能就是用户又把唤醒词
            # 说了一遍（或应答音被自己的麦收进去）。旧逻辑此时走
            # empty-asr → idle，表现为"喊了没反应"。改为：继续听，
            # 由 listening_max_s 兜底收尾。
            if not self._turn_has_cmd:
                self._disarm()
                self._to(LISTENING, "wake-word-only")
                self._arm("listening", self.listening_max_s)
                log.info("loop: 纯唤醒词段（本轮尚无指令），继续听")
            else:
                self._end_turn("empty-asr")       # 判据 4：噪声段静默收尾
                self._to(IDLE, "empty-asr")
            return
        self._turn_has_cmd = True
        self._disarm()
        self._to(THINKING, "asr-ok")
        self._arm("thinking", self.think_timeout_s)
        self._tool_filled = False               # 过渡语：每轮重置（P7c）
        self._turn_reply_chars = 0
        asyncio.ensure_future(self.speaker.music_start())   # 思考期垫乐（2026-09-20）
        if self.asr is not None:
            try:
                self.asr.note_user(text)     # 上下文增强：本轮用户话术入滑窗
            except Exception:  # noqa: BLE001
                pass
        self._agent_task = asyncio.ensure_future(self._agent_run(text))

    def _ev_asr_error(self, error: str | None = None) -> None:
        if self.state not in (WOKEN, LISTENING, TRANSCRIBING):
            return
        # 判据 5：播报不可用回 idle（断网时 Speaker 兜底播预合成 net-unavailable）
        # P11-1：断网类故障时错误播报也不能走云端 TTS（2026-12-13 两次断链
        # 各死寂 13s）——改用预合成话术直读缓存，只读离线路径。
        offline = _looks_like_network_error(error)
        if offline:
            log.info("asr-error 判为断网（%r）：播预合成话术，不走云端 TTS",
                     (error or "")[:80])
        asyncio.ensure_future(self._speak_then_idle(
            PHRASE_ASR_ERR_OFFLINE if offline else PHRASE_ASR_ERR,
            "asr-error", offline=offline))

    def _ev_tts_start(self) -> None:
        if self.state == THINKING:
            self._disarm()                        # 回复开始播：thinking 超时让位播放时长
            self._metrics["reply_first_ts"] = self._metrics.get("reply_first_ts") or time.time()
            self._to(SPEAKING, "reply")

    def _ev_tts_done(self) -> None:
        if self.state != SPEAKING:
            return
        if (self._agent_task is not None and not self._agent_task.done()
                and not self._idle_after_speak):
            # 工具间隙收尾（2026-11-01 断链修复）：worker 3s 流式空闲拆了
            # 播放会话，但 agent 流仍在（工具执行中/后文未到）——本轮远未
            # 结束。旧版在此结算 turn 进 followup，工具后的回复文本因状态
            # 已非 live 被静默丢弃（实测天气轮：前置语播完即"断链"，垫乐
            # 也一去不回）。改为回 thinking 等后文：垫乐补位、thinking 超
            # 时兜底；后续句的 tts/start 自然回 speaking 接着播。
            log.info("tts/done 中途收尾：agent 流仍在，回 thinking 等后文（工具间隙）")
            self._to(THINKING, "tool-wait")
            self._arm("thinking", self.think_timeout_s)
            asyncio.ensure_future(self._music_after_toolwait())
            return
        self._finish_reply_turn()

    async def _music_after_toolwait(self) -> None:
        """tool-wait 垫乐补位：等 worker 收尾（拆会话/清 busy）后再开，
        避开 music_start 的 worker_busy 早退竞速；一次重试兜底。"""
        for delay in (0.3, 1.2):
            await asyncio.sleep(delay)
            if self.state != THINKING or self.speaker._music_on:
                return
            try:
                await self.speaker.music_start()
            except Exception as e:  # noqa: BLE001
                log.warning("tool-wait 垫乐启动失败（忽略）: %s", e)
            if self.speaker._music_on:
                return

    def _finish_reply_turn(self) -> None:
        """回复轮正常收尾：结算 turn + followup 窗（或错误播报回 idle）。

        tts/done 事件收尾与 tool-wait 流尽收尾（_agent_run）共用，
        保证每轮恰好一条 turn/end。
        """
        self._metrics["speak_done_ts"] = self._metrics.get("speak_done_ts") or time.time()
        self._end_turn(self._outcome_override or "ok")
        self._outcome_override = ""
        if self._idle_after_speak:
            self._idle_after_speak = False
            self._to(IDLE, "speak-then-idle")
            return
        # P6-2：连续对话窗口——免唤醒继续 listening
        self._to(LISTENING, "followup")
        self._arm("followup", self.followup_window_s)

    def _ev_tts_interrupted(self) -> None:
        if self._interrupt_pending:
            # wake 打断收尾：旧轮已在 _ev_wake 结算；确认音已播，进入新一轮听取
            self._interrupt_pending = False
            self._outcome_override = ""
            self._to(WOKEN, "barge-in")           # 判据 2：停播 + 回 listening
            self._arm("woken", self.woken_timeout_s)
        elif self.state == SPEAKING:
            # manual_stop / 播放故障兜底后 teardown(interrupted=True)
            self._end_turn(self._outcome_override or "tts-failed")
            self._outcome_override = ""
            self._to(IDLE, "interrupted")

    # ---------- agent 会话 ----------

    def _on_tool(self, name: str) -> None:
        """工具过渡语（P7c v2：模型前置文本优先）。桥转发的 tool/call；
        白名单慢工具、本轮首次才介入。模型已说过渡文本（哪怕还在攒批
        未播）→ 冲刷缓冲让其立即顶上，替代固定话术（2026-11-01 用户
        决策：模型原话比固定"我查一下哈"自然，且避免双份过渡语叠播）；
        无前置文本才回退预合成话术（beep 管道，worker 串行；_write 自动
        让位垫乐）。失败静默——过渡语是锦上添花。"""
        if not self.tool_filler or self._tool_filled:
            return
        if name not in self.tool_filler_tools:
            return
        self._tool_filled = True
        if self._turn_reply_chars > 0:
            log.info("过渡语替代：模型前置文本 %d 字冲刷顶上 name=%s",
                     self._turn_reply_chars, name)
            self.speaker.flush_pending("tool-flush")
            return
        if self.state != THINKING:
            return
        log.info("过渡语触发 name=%s（诊断）", name)
        asyncio.ensure_future(self._speak_tool_filler())

    def _resume_music_after_filler(self) -> None:
        """worker 域回调（filler 播完、busy 已清）：仍在思考且音乐没开 → 恢复垫乐。"""
        if self.state == THINKING and not self.speaker._music_on:
            asyncio.ensure_future(self.speaker.music_start())

    async def _speak_tool_filler(self) -> None:
        try:
            wav = self.speaker.cache_dir / "tool-search.wav"
            await self.speaker.speak_filler(wav, after=self._resume_music_after_filler)
        except Exception as e:  # noqa: BLE001
            log.warning("工具过渡语异常（忽略，不影响回复）: %s", e)

    async def _agent_run(self, text: str) -> None:
        first = True
        reply_buf: list[str] = []
        live = (THINKING, SPEAKING)   # 正常转移 thinking→speaking 不算终结
        # P9-3 旁人过滤：前缀悬置法——chunk 流式到达，只有当累计文本恰好
        # 等于标记（"（旁人）"）才判旁人轮。悬置期间文本不喂 TTS（最多悬
        # len(marker) 个字符，普通回复首个 chunk 即分叉，零额外延迟）；
        # 分叉即冲刷悬置文本恢复直通。旁人轮：全程不喂 → 无 tts/synth，
        # 收尾走 _finish_reply_turn 的 followup 路径（静默回倾听，对话不断）。
        pending = ""
        bystander = False
        mk = self.bystander_marker
        try:
            await self.speaker.stream_begin()
            async for chunk in self.agent.reply(text, on_tool=self._on_tool):
                if self.state not in live:          # 超时/打断已接管（IDLE/WOKEN）
                    break
                if first:
                    self._metrics["reply_first_ts"] = time.time()
                    first = False
                reply_buf.append(chunk)
                self._turn_reply_chars += len(chunk)
                if bystander:
                    continue            # 标记命中后的余文一律吞（约定只回标记）
                cand = (pending + chunk).strip().rstrip("。！？!?，,、")
                if cand == mk:
                    bystander = True
                    pending = ""
                    log.info("loop: 旁人轮（标记命中，静默跳过 TTS）")
                    continue
                if cand and mk.startswith(cand):
                    pending += chunk    # 仍是标记前缀：悬置待下一 chunk 判定
                    continue
                if pending:             # 悬置过但已分叉：冲刷后直通
                    await self.speaker.stream_feed(pending)
                    pending = ""
                await self.speaker.stream_feed(chunk)
            if pending:                 # 流尽仍悬置（残缺前缀）：当正文冲刷
                await self.speaker.stream_feed(pending)
                pending = ""
            if self.asr is not None and reply_buf and not bystander:
                try:
                    self.asr.note_reply("".join(reply_buf))   # 回复入滑窗
                except Exception:  # noqa: BLE001
                    pass
            if self.state not in live:
                return
            if first:
                self._end_turn("agent-empty")     # agent 无输出：静默回 idle
                await self.speaker.stream_end()
                self._to(IDLE, "agent-empty")
                return
            if bystander:
                # 思考期垫乐靠首次写音频接棒停止，旁人轮无音频 → 显式停。
                # stream_end 无文本入队（n_tail=0）→ 走下方自行结算路径。
                asyncio.ensure_future(self.speaker.music_stop())
                self._outcome_override = "bystander"
            n_tail = await self.speaker.stream_end()   # 残句入队；tts/* 事件驱动后续
            if n_tail == 0 and self.state == THINKING:
                # tool-wait 中流已尽（工具后无更多文本）：不会再有 tts 事件
                # 收尾，自行结算（否则空挂到 thinking 超时误报）。有尾批则
                # worker 的 tts/start→speaking、tts/done 走正常事件收尾。
                log.info("tool-wait 流尽收尾：工具后无文本，本轮自行结算")
                self._finish_reply_turn()
        except asyncio.CancelledError:
            try:
                await self.speaker.flush()        # 丢弃未播残留
            except Exception:  # noqa: BLE001
                pass
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("agent 失败: %s", e)
            phrase = getattr(e, "phrase", None) or PHRASE_AGENT_ERR
            asyncio.ensure_future(self._speak_then_idle(phrase, "agent-error"))

    def _cancel_agent(self) -> None:
        if self._agent_task is not None and not self._agent_task.done():
            self._agent_task.cancel()
        self._agent_task = None

    async def _speak_then_idle(self, phrase: str, outcome: str,
                               offline: bool = False) -> None:
        """错误播报：完成后结算 turn 并回 idle（不进 followup，判据 3/5）。

        turn 的 outcome 由 outcome 参数带入（tts 收尾事件统一结算，
        保证每轮恰好一条 turn/end）。
        P11-1：offline=True 时只读预合成缓存（缓存缺也立即结算回 idle，
        不再经历 云端失败 → 1.5/4/8s 退避 → 放弃 的 13 秒死寂）。
        """
        self._idle_after_speak = True
        self._outcome_override = outcome
        self._to(SPEAKING, "error-speak")
        n = await self.speaker.speak(phrase, offline=offline)
        if n == 0:
            self._idle_after_speak = False
            self._end_turn(outcome)
            self._to(IDLE, "speak-skip")

    # ---------- 手动打断（GUI 停止按钮 → RPC loop/stop） ----------

    async def manual_stop(self) -> None:
        if self.state == SPEAKING:
            self._interrupt_pending = False
            self._outcome_override = "manual-stop"
            await self.speaker.stop()             # tts/interrupted → idle
        elif self.state in (THINKING, TRANSCRIBING):
            self._end_turn("manual-stop")
            self._cancel_agent()
            self._to(IDLE, "manual-stop")
        elif self.state in (WOKEN, LISTENING):
            self._end_turn("manual-stop")
            self._to(IDLE, "manual-stop")

    # ---------- 指标 ----------

    def _end_turn(self, outcome: str) -> None:
        m = self._metrics
        m["outcome"] = outcome
        if "wake_ts" in m:
            def g(k: str):
                v = m.get(k)
                return round((v - m["wake_ts"]) * 1000) if v else None
            m["durations"] = {
                "listen_end_ms": g("listen_end_ts"),
                "asr_done_ms": g("asr_done_ts"),
                "reply_first_ms": g("reply_first_ts"),
                "speak_done_ms": g("speak_done_ts"),
            }
        log.info("turn/end #%s %s %s", m.get("turn"), outcome, m.get("durations") or "")
        asyncio.ensure_future(self.hub.broadcast({
            "type": "turn/end", "turn": m.get("turn"), "outcome": outcome,
            "durations": m.get("durations") or {}}))
