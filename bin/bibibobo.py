# bibibobo —— 把一句话变成「哔哔啵啵」的小人说话声。零依赖。
#
# 这是 https://github.com/hakihakii/bibibobo 的 bibibobo.js（MIT，哈基科技 / Lumoswitch）的 Python 移植，
# 算法、参数、随机性都没有改动：一条锯齿波 → 两个带通滤波器捏出口型 → 一个字一声（按字哈希算音高和口型）
# → 每个角色一组音阶 → 标点管语气。同一个字永远同一声。
#
# 用法：
#   from bibibobo import synth, to_wav
#   samples = synth("没饭了？没饭了！", voice="fish")   # array('d')，-1..1，44.1 kHz 单声道
#   wav = to_wav(samples)                              # bytes，16 位单声道 WAV

import math
import re
import struct
from array import array

TAU = math.pi * 2
LN2 = math.log(2)


def mtof(m):
    """MIDI 音高 → 频率。"""
    return 440 * math.exp(LN2 * (m - 69) / 12)


# 五种口型：每种只是两个共振峰频率（Hz）。
VOWELS = ((800, 1200), (400, 2200), (350, 800), (600, 1700), (300, 2600))

# 声线：音阶（MIDI 音高）、共振峰倍率、每个字的时长上限、字头小滑音、默认语速。
VOICES = {
    # 大肥鱼：E5 G5 A5 B5 C6
    "fish": {"scale": (76, 79, 81, 83, 84), "formant": 1.25, "maxDur": 0.13, "hold": 0.8,
             "chirp": 1.5, "fall": 0, "gain": 0.16, "step": 0.13},
    # 路墨：D4 E4 G4 A4
    "lumo": {"scale": (62, 64, 67, 69), "formant": 0.9, "maxDur": 0.2, "hold": 0.7,
             "chirp": 0, "fall": -2, "gain": 0.17, "step": 0.16},
}

_SYLLABLE = re.compile(r"[A-Za-z_/.0-9]+|[\u4e00-\u9fff]")
_SENTENCE = re.compile(r"[^？?！!。.，,、；;…\n]+[？?！!。.，,、；;…]*")


def hash_of(text):
    """同一个字永远得到同一个数，所以同一个字永远是同一声。"""
    h = 7
    for character in text:
        h = (h * 31 + ord(character)) % 9973
    return h


def syllables(text):
    """一个汉字算一声，一串英文或数字算一声。"""
    return _SYLLABLE.findall(text)


def voice_params(voice):
    """'fish'、'lumo'，或者一个覆盖 fish 参数的字典。"""
    if isinstance(voice, dict):
        merged = dict(VOICES["fish"])
        merged.update(voice)
        return merged
    return VOICES.get(voice or "fish", VOICES["fish"])


def _speak(out, sample_rate, t, m, dur, v, glide=0.0, vowel=0):
    """把一声写进 out：音高 m，时长 dur 秒，glide 是结尾滑多少个半音，vowel 选口型。"""
    start = int(t * sample_rate)
    n = int(dur * sample_rate)
    if start >= len(out) or n <= 0:
        return
    a, b = VOWELS[vowel % len(VOWELS)]
    # 两个带通滤波器的系数，一声之内不变。
    f1 = 2 * math.sin(math.pi * min(a * v["formant"], sample_rate / 6) / sample_rate)
    f2 = 2 * math.sin(math.pi * min(b * v["formant"], sample_rate / 6) / sample_rate)
    lp1 = bp1 = lp2 = bp2 = 0.0
    ph = 0.0
    chirp = v["chirp"]
    gain = v["gain"]
    end = min(start + n, len(out))
    for index in range(end - start):
        x = index / sample_rate
        pitch = mtof(m + glide * (x / dur) + chirp * math.exp(-x * 30)) * (1 + 0.012 * math.sin(TAU * 6 * x))
        # 抗混叠锯齿波（polyBLEP）
        step = pitch / sample_rate
        ph += step
        if ph >= 1:
            ph -= 1
        saw = 2 * ph - 1
        if ph < step:
            u = ph / step
            saw -= u + u - u * u - 1
        elif ph > 1 - step:
            u = (ph - 1) / step
            saw -= u * u + u + u + 1
        # 状态变量滤波器，取带通输出
        hp1 = saw - lp1 - bp1 / 4
        bp1 += f1 * hp1
        lp1 += f1 * bp1
        hp2 = saw - lp2 - bp2 / 5
        bp2 += f2 * hp2
        lp2 += f2 * bp2
        env = min(1.0, x * 200) * min(1.0, (dur - x) * 40)  # 5 毫秒起音，25 毫秒收尾
        out[start + index] += (bp1 + 0.7 * bp2) * env * gain


def synth(text, voice="fish", step=None, gap=0.22, sample_rate=44100):
    """把一句话合成为单声道采样（array('d')，范围 -1..1）。

    问号结尾尾音上扬；带感叹号整句升高；省略号结尾整句压低、尾音下滑。
    voice 声线；step 每个字间隔多少秒（默认照声线）；gap 句子之间停多少秒。
    """
    v = voice_params(voice)
    step = v["step"] if step is None else step
    sentences = [{"text": s, "tk": syllables(s)} for s in _SENTENCE.findall(text or "")]
    sentences = [s for s in sentences if s["tk"]]
    total = sum(len(s["tk"]) * step + gap for s in sentences) + 0.4
    out = array("d", bytes(8 * max(1, math.ceil(total * sample_rate))))
    t = 0.02
    for sentence in sentences:
        text_of = sentence["text"]
        tokens = sentence["tk"]
        ask = bool(re.search(r"[？?]$", text_of))
        shout = bool(re.search(r"[！!]", text_of))
        sad = bool(re.search(r"(……|\.\.\.|…)$", text_of))
        for index, word in enumerate(tokens):
            last = index == len(tokens) - 1
            m = v["scale"][hash_of(word) % len(v["scale"])] + (3 if shout else 0) - (3 if sad else 0)
            dur = min(step * v["hold"], v["maxDur"]) + (0.1 if last and (ask or shout or sad) else 0)
            if last and ask:
                glide = 5
            elif last and sad:
                glide = -4
            elif last:
                glide = v["fall"]
            else:
                glide = 0
            _speak(out, sample_rate, t + index * step, m, dur, v, glide, hash_of(word))
        t += len(tokens) * step + gap
    for index in range(len(out)):
        out[index] = math.tanh(out[index] * 2.4)  # 软限幅，响一点也不破音
    return out


def to_wav(samples, sample_rate=44100):
    """把采样打包成 16 位单声道 WAV 文件内容（bytes）。"""
    pcm = array("h", (max(-32767, min(32767, int(round(s * 32767)))) for s in samples))
    data = pcm.tobytes()
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16)
    header += b"data" + struct.pack("<I", len(data))
    return header + data
