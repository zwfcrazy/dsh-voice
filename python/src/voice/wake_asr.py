"""ASR 兜底唤醒（P9-2）：KWS 漏检的闲时段用现役 zipformer 自由转写 + 拼音模糊匹配。

动机（2026-11-21 决策，证据链见 docs/research/kws-recalibration-2026-11-09.md）：
- KWS 关键词模式要求精确音素+声调路径，真人快读/含糊发音实测零路径（阈值
  0.0001 都不中）；同一模型自由转写后拼音模糊匹配全部命中（含"卡→tā"声母漂移）
- 误报考卷：300 段真实环境音（含电视高峰日）dist≤1 零误报
- 诚实边界：召回考卷只有合成音+1 个 KWS 能中的真声，**真声含糊召回率待上线实测**；
  每次 ASR 唤醒记录 dist+转写文本可审计，wake.asr_fallback=false 一键关闭

实现：现役 KWS 模型三件套装进 OnlineRecognizer（自由转写模式，零新增模型），
输出即带调拼音串 → NFD 去调 → 声母切音节 → 滑窗对齐关键词音节序列，
字符级编辑距离和 ≤ asr_dist（默认 1）判中。
"""
from __future__ import annotations

import logging
import unicodedata
from pathlib import Path

import numpy as np

from .config import REPO_ROOT

log = logging.getLogger("voice.wake_asr")

_INITIALS = ("zh", "ch", "sh", "b", "p", "m", "f", "d", "t", "n", "l",
             "g", "k", "h", "j", "q", "x", "z", "c", "s", "y", "w")


def _strip_tone(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s)
                   if unicodedata.category(c) != "Mn")


def _split_syllables(pinyin: str) -> list[str]:
    """声母边界切音节（输入为无声调拼音连写串）。"""
    cuts = [0]
    i = 1  # 0 位必属首音节
    while i < len(pinyin):
        if pinyin[i:i + 2] in ("zh", "ch", "sh"):
            cuts.append(i)
            i += 2
            continue
        if pinyin[i] in "bpmfdtnlgkhjqxzcsyw":
            cuts.append(i)
        i += 1
    return [pinyin[a:b] for a, b in zip(cuts, cuts[1:] + [len(pinyin)])]


def _edit(a: str, b: str) -> int:
    m, n = len(a), len(b)
    d = list(range(n + 1))
    for i in range(1, m + 1):
        prev = d[0]
        d[0] = i
        for j in range(1, n + 1):
            cur = d[j]
            d[j] = min(d[j] + 1, d[j - 1] + 1, prev + (a[i - 1] != b[j - 1]))
            prev = cur
    return d[n]


class WakeAsr:
    """KWS 漏检兜底：闲时段 PCM → 自由转写 → 拼音模糊匹配唤醒词。"""

    def __init__(self, cfg: dict):
        import sherpa_onnx

        w = cfg["wake"]
        self.enabled = bool(w.get("asr_fallback", False))
        self.max_dist = int(w.get("asr_dist", 2))
        if not self.enabled:
            log.info("wake-asr 兜底未启用（wake.asr_fallback=false）")
            return

        # 唤醒词 → 无声调拼音音节序列（关键词与 KWS 词条同源：wake.keyword）
        from pypinyin import lazy_pinyin
        self.keyword = w.get("keyword", "你好丁满")
        self.key = [_strip_tone(s) for s in lazy_pinyin(self.keyword)]
        if not self.key or any(not s for s in self.key):
            self.enabled = False
            log.warning("wake-asr 关键词拼音化失败，兜底关闭：%r", self.keyword)
            return

        mdir = Path(w.get("model_dir", "models/sherpa-kws-wenetspeech"))
        if not mdir.is_absolute():
            mdir = REPO_ROOT / mdir
        enc = mdir / "encoder-epoch-12-avg-2-chunk-16-left-64.int8.onnx"
        dec = mdir / "decoder-epoch-12-avg-2-chunk-16-left-64.onnx"
        joi = mdir / "joiner-epoch-12-avg-2-chunk-16-left-64.int8.onnx"
        import time as _t
        t0 = _t.monotonic()
        self.rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=str(mdir / "tokens.txt"), encoder=str(enc),
            decoder=str(dec), joiner=str(joi),
            num_threads=int(w.get("asr_threads", 1)))
        log.info("wake-asr ready (%.0f ms): %s key=%s dist≤%d",
                 (_t.monotonic() - t0) * 1000, self.keyword,
                 "-".join(self.key), self.max_dist)

    def check(self, pcm: bytes) -> tuple[bool, str, int]:
        """s16le/16k/mono 段 → (命中, 转写拼音串, 最小编辑距离)。阻塞（执行器跑）。"""
        if not self.enabled:
            return False, "", -1
        x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        if len(x) < 3200:  # <200ms 不判
            return False, "", -1
        s = self.rec.create_stream()
        s.accept_waveform(16000, x)
        s.accept_waveform(16000, np.zeros(8000, dtype=np.float32))
        s.input_finished()
        while self.rec.is_ready(s):
            self.rec.decode_stream(s)
        text = self.rec.get_result(s)
        if not text:
            return False, "", -1
        best = self._match(text)
        return best <= self.max_dist, text, best

    def _match(self, pinyin_text: str) -> int:
        sylls = _split_syllables(_strip_tone(pinyin_text))
        if len(sylls) < len(self.key):
            return 99
        best = 99
        for st in range(len(sylls) - len(self.key) + 1):
            d = sum(_edit(a, b) for a, b in
                    zip(sylls[st:st + len(self.key)], self.key))
            best = min(best, d)
        return best
