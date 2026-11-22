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
    """去声调；ü 系（预组 ǖǘǚǜ NFD 后分音符随调号一起被剥）映射为 v。"""
    s = (s.replace("ǖ", "v").replace("ǘ", "v")
          .replace("ǚ", "v").replace("ǜ", "v").replace("ü", "v"))
    return "".join(c for c in unicodedata.normalize("NFD", s)
                   if unicodedata.category(c) != "Mn")


def _split_syllables(pinyin: str) -> list[str]:
    """声母边界切音节；纯鼻音碎片（n/g/ng）并回前一音节的韵尾。

    2026-11-21 bugfix：'ping' 曾被切成 pi+n+g（n/g 在声母切集里），
    含鼻音韵尾的转写全部错位打分——真声实测 dist 虚高 2 分的根因。
    """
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
    sylls = [pinyin[a:b] for a, b in zip(cuts, cuts[1:] + [len(pinyin)])]
    merged: list[str] = []
    for s in sylls:
        if s in ("n", "g", "ng") and merged:   # 鼻音韵尾碎片归并
            merged[-1] += s
        else:
            merged.append(s)
    return merged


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


# ---------- P9-2b 音位学度量（2026-11-21 三次真声实测驱动） ----------
# 字符编辑距离对"韵母家族内漂移"过苛：ka-pi(ng)-ba(i)-b(a) 每音节只差一丝
# 却记满 4 分全漏。改为声母按发音部位分组、韵母按元音家族分组，组内差 0.5。

_INITIAL_CLASS = [
    set("bpmf"), set("dtnl"), set("gkh"), set("jqx"),
    set("zhchshr"), set("zcs"), set("yw"),
]
_VOWEL_FAMILY = [
    {"a", "ai", "ao", "an", "ang"},
    {"i", "ie", "iu", "in", "ing", "v"},          # ü→v，近 i
    {"e", "ei", "en", "eng", "er"},
    {"o", "ou", "ong"},
    {"u", "ua", "uo", "un", "uai", "uei", "uang"},
]


def _split_syllable(s: str) -> tuple[str, str]:
    """单音节 → (声母, 韵母)；无声母时声母为空串。"""
    for ini in ("zh", "ch", "sh"):
        if s.startswith(ini):
            return ini, s[2:]
    if s and s[0] in "bpmfdtnlgkhjqxzcsyw":
        return s[0], s[1:]
    return "", s


def _initial_score(a: str, b: str) -> float:
    if a == b:
        return 0.0
    for cls in _INITIAL_CLASS:
        if a in cls and b in cls:
            return 0.5
    return 1.0


def _final_score(a: str, b: str) -> float:
    if a == b:
        return 0.0
    fa, fb = a.replace("ü", "v"), b.replace("ü", "v")
    for fam in _VOWEL_FAMILY:
        if fa in fam and fb in fam:
            return 0.5
    if fa and fb and (fa[-1] == fb[-1] or fa[0] == fb[0]):
        return 0.75   # 共享主元音（ing/i、ao/a）的近亲
    return 1.0


def _syllable_sim(a: str, b: str) -> float:
    ia, fa = _split_syllable(a)
    ib, fb = _split_syllable(b)
    s = 0.0
    if ia or ib:
        s += _initial_score(ia, ib)
    return s + _final_score(fa, fb)


class WakeAsr:
    """KWS 漏检兜底：闲时段 PCM → 自由转写 → 拼音模糊匹配唤醒词。"""

    def __init__(self, cfg: dict):
        import sherpa_onnx

        w = cfg["wake"]
        self.enabled = bool(w.get("asr_fallback", False))
        self.max_dist = float(w.get("asr_dist", 2.0))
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
        log.info("wake-asr ready (%.0f ms): %s key=%s dist≤%.1f",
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

    def _match(self, pinyin_text: str) -> float:
        """P9-2b：滑窗音位学距离（声母组+韵母族），满分≤max_dist 判中。"""
        sylls = _split_syllables(_strip_tone(pinyin_text))
        if len(sylls) < len(self.key):
            return 99.0
        best = 99.0
        for st in range(len(sylls) - len(self.key) + 1):
            d = sum(_syllable_sim(a, b) for a, b in
                    zip(sylls[st:st + len(self.key)], self.key))
            best = min(best, d)
        return best
