"""哔哔啵啵：合成、WAV 和总线方法。只用标准库；照假核心跑扩展，不用启动 Miyu。"""

import base64
import os
import runpy
import struct
import sys
import threading
import unittest

BIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "bin")
sys.path.insert(0, os.path.abspath(BIN))

import bibibobo  # noqa: E402
from miyu_ext import FakeCore  # noqa: E402

PROGRAM = os.path.join(BIN, "miyu-bibibobo")


def program():
    """程序里登记好的扩展和它周围的函数（每个用例一份新的）。"""
    return runpy.run_path(PROGRAM, run_name="prog")


def extension():
    return program()["ext"]


def wav_part(wav):
    assert wav[:4] == b"RIFF" and wav[8:12] == b"WAVE" and wav[36:40] == b"data"
    channels = struct.unpack("<H", wav[22:24])[0]
    rate = struct.unpack("<I", wav[24:28])[0]
    bits = struct.unpack("<H", wav[34:36])[0]
    return rate, channels, bits, wav[44:]


class Synth(unittest.TestCase):
    def test_same_text_same_sound(self):
        first = bibibobo.to_wav(bibibobo.synth("今天吃白饭？", voice="fish"))
        again = bibibobo.to_wav(bibibobo.synth("今天吃白饭？", voice="fish"))
        self.assertEqual(first, again, "同一个字永远同一声")

    def test_wav_is_16_bit_mono_44k(self):
        samples = bibibobo.synth("没饭了！", voice="lumo")
        rate, channels, bits, pcm = wav_part(bibibobo.to_wav(samples))
        self.assertEqual((rate, channels, bits), (44100, 1, 16))
        self.assertEqual(len(pcm), len(samples) * 2)
        self.assertLessEqual(max(abs(sample) for sample in samples), 1.0)

    def test_soft_clipping_keeps_it_inside(self):
        samples = bibibobo.synth("啊啊啊啊啊！" * 8, voice="fish")
        self.assertLess(max(abs(sample) for sample in samples), 1.0)
        self.assertGreater(max(samples), 0.5, "得有声")

    def test_punctuation_adds_a_tail(self):
        def ring(text):
            samples = bibibobo.synth(text, voice="fish")
            return max(i for i, sample in enumerate(samples) if abs(sample) > 0.01)

        self.assertGreater(ring("没饭了？"), ring("没饭了") + 3000, "问号的尾音长一点")

    def test_syllables(self):
        self.assertEqual(bibibobo.syllables("吃白饭？"), ["吃", "白", "饭"])
        self.assertEqual(bibibobo.syllables("v1.2 好"), ["v1.2", "好"])
        self.assertEqual(bibibobo.syllables("，。！"), [])

    def test_faster_speaks_less(self):
        slow = len(bibibobo.synth("没饭了没饭了", voice="fish", step=0.3))
        fast = len(bibibobo.synth("没饭了没饭了", voice="fish", step=0.1))
        self.assertLess(fast, slow)


class Engine(unittest.TestCase):
    def core(self, config=None):
        puts = []

        def put(params):
            puts.append(params)
            return {"blob": "sha256:" + "a" * 64, "name": params["name"],
                    "media_type": "audio/wav", "kind": "file"}

        # 字幕默认关掉：这些用例只看合成，底栏那一块另有用例。
        settings = {"bibibobo.subtitle": False}
        settings.update(config or {})
        core = FakeCore(extension(), config=settings, answers={"blob.put": put})
        return core, puts

    def call(self, core, params):
        return core.request("method.call", {"method": "tts.engine.synthesize", "params": params})

    def test_methods_are_declared(self):
        core, _ = self.core()
        names = {method["name"] for method in core.methods}
        self.assertEqual(names, {"tts.engine.synthesize", "tts.engine.voices"})
        timeouts = {method["name"]: method.get("timeout_ms") for method in core.methods}
        self.assertGreaterEqual(timeouts["tts.engine.synthesize"], 60_000, "长句子要留够时间")
        core.close()

    def test_voices_put_the_configured_one_first(self):
        core, _ = self.core({"bibibobo.voice": "lumo"})
        answer = core.request("method.call", {"method": "tts.engine.voices", "params": {}})
        self.assertEqual([voice["id"] for voice in answer["voices"]], ["lumo", "fish"])
        core.close()

    def test_synthesize_answers_audio_and_duration(self):
        core, puts = self.core({"bibibobo.voice": "fish"})
        answer = self.call(core, {"text": "没饭了？", "voice": "lumo", "speed": 1.0, "format": "mp3"})
        self.assertEqual(answer["media_type"], "audio/wav")
        self.assertGreater(answer["duration_ms"], 500)
        self.assertEqual(len(puts), 1)
        wav = base64.b64decode(puts[0]["data"])
        rate, channels, bits, pcm = wav_part(wav)
        self.assertEqual((rate, channels, bits), (44100, 1, 16))
        self.assertEqual(len(pcm) // 2 * 1000 // 44100, answer["duration_ms"])
        core.close()

    def test_speed_changes_the_length(self):
        core, _ = self.core()
        slow = self.call(core, {"text": "没饭了没饭了", "voice": "fish", "speed": 0.5})
        fast = self.call(core, {"text": "没饭了没饭了", "voice": "fish", "speed": 2.0})
        self.assertGreater(slow["duration_ms"], fast["duration_ms"])
        core.close()

    def test_unknown_voice_falls_back(self):
        core, _ = self.core({"bibibobo.voice": "lumo"})
        answer = self.call(core, {"text": "没饭了？", "voice": "nobody"})
        self.assertIn("audio", answer)
        core.close()

    def test_unknown_field_is_refused(self):
        core, _ = self.core()
        answer = self.call(core, {"text": "没饭了？", "oops": 1})
        self.assertEqual(answer["error"]["data"]["code"], "bad_params")
        core.close()

    def test_nothing_to_say_is_refused(self):
        core, _ = self.core()
        answer = self.call(core, {"text": "，。！"})
        self.assertEqual(answer["error"]["data"]["code"], "empty_text")
        core.close()

    def test_long_text_goes_up_in_chunks(self):
        calls = []
        state = {"received": 0}

        def opened(params):
            calls.append(("open", params["size"]))
            return {"upload": "u1"}

        def wrote(params):
            self.assertEqual(params["offset"], state["received"], "offset 要正好接上")
            state["received"] += len(base64.b64decode(params["data"]))
            calls.append(("write", len(params["data"])))
            return {"received": state["received"]}

        def closed(params):
            calls.append(("close", state["received"]))
            return {"blob": "sha256:" + "b" * 64, "name": "bibibobo.wav",
                    "media_type": "audio/wav", "kind": "file"}

        core = FakeCore(extension(), answers={"blob.open": opened, "blob.write": wrote,
                                             "blob.close": closed})
        answer = self.call(core, {"text": "今天没饭了，" * 60, "voice": "lumo"})
        self.assertIn("audio", answer)
        self.assertGreater(state["received"], 1_000_000, "这么长的要分块传")
        self.assertEqual(calls[0][1], state["received"])
        self.assertEqual(calls[-1], ("close", state["received"]))
        core.close()


class Subtitle(unittest.TestCase):
    def test_one_line_fits_forty_columns(self):
        shown = program()
        line = shown["subtitle_line"]("今天吃白饭？没饭了！" * 6)
        self.assertLessEqual(shown["cell_width"](line), 40)
        self.assertTrue(line.endswith("…"), "截断了要看得出来")
        self.assertNotIn("\n", line)

    def test_short_text_is_left_alone(self):
        shown = program()
        self.assertEqual(shown["subtitle_line"]("没饭了？"), "没饭了？")

    def test_it_shows_the_sentence_then_clears(self):
        shown = program()
        ext = shown["ext"]
        cleared = threading.Event()
        sets = []

        def put(params):
            return {"blob": "sha256:" + "a" * 64, "name": "bibibobo.wav",
                    "media_type": "audio/wav", "kind": "file"}

        def set_widget(params):
            sets.append(params)
            return {"kept": True}

        def clear_widget(params):
            cleared.set()
            return {}

        core = FakeCore(ext, config={"bibibobo.subtitle": True},
                        answers={"blob.put": put, "widget.set": set_widget, "widget.clear": clear_widget})
        answer = core.request("method.call", {"method": "tts.engine.synthesize",
                                             "params": {"text": "好了，哔哔啵啵。"}})
        self.assertIn("audio", answer)
        self.assertEqual(len(sets), 1)
        widget = sets[0]
        self.assertEqual(widget["widget"], "subtitle")
        content = widget["content"][0]
        self.assertEqual(content["type"], "text")
        self.assertEqual(content["text"], "好了，哔哔啵啵。")
        self.assertTrue(cleared.wait(3.0), "说完要把字幕擦掉")
        core.close()


if __name__ == "__main__":
    unittest.main()
