from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "skills/asynx/runtime"))

from asxlib import cli
from asxlib.client import AsynxClient
from asxlib.errors import AsxError
from asxlib.media_results import media_file_info
from audio_fixtures import MP3, WAV, gapless_mp3
from mock_asynx_server import MockServer


class AudioTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.server = MockServer(("127.0.0.1", 0))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_server)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}"
        env = patch.dict(os.environ, {
            "ASYNX_BASE_URL": self.base_url, "ASYNX_API_KEY": "asx-mock-test",
            "ASYNX_STATE_PATH": str(self.root / "state.db"), "ASYNX_CACHE_PATH": str(self.root / "cache.json"),
            "ASYNX_CONFIG_PATH": str(self.root / "config.json"), "ASYNX_OUTPUT_DIR": str(self.root / "output"),
        })
        env.start()
        self.addCleanup(env.stop)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def run_cli(self, *arguments):
        payload, code = cli.execute(cli.parser().parse_args(arguments))
        self.assertEqual(code, 0, payload)
        return payload

    def complete(self, identifier):
        self.run_cli("task", "status", identifier, "--refresh")
        return self.run_cli("task", "status", identifier, "--refresh")["task"]

    def test_speech_keeps_billable_text_and_recovers_original_paid_download(self):
        text = " 你好，世界！\n[断线测试] \n"
        arguments = ("audio", "speech", "--text", text, "--voice-id", "public-voice", "--language-code", "zh",
                     "--voice-settings", '{"stability":0,"use_speaker_boost":false}', "--seed", "0",
                     "--extra", '{"previous_text":"前文","use_pvc_as_ivc":false}',
                     "--output-format", "wav_16000", "--idempotency-key", "audio-speech-original", "--detach")
        submitted = self.run_cli(*arguments)
        self.run_cli(*arguments)
        self.assertEqual(self.server.state.submissions, 1)
        remote = self.server.state.tasks[submitted["task_id"]]
        self.assertEqual(remote["input"], {"text": text, "voice_id": "public-voice", "language_code": "zh",
                                         "voice_settings": {"stability": 0, "use_speaker_boost": False}, "seed": 0,
                                         "extra": {"previous_text": "前文", "use_pvc_as_ivc": False},
                                         "output_format": "wav_16000"})
        done = self.complete(submitted["local_id"])
        self.assertEqual(done["images"], [])
        self.assertEqual(done["audios"][0]["duration_seconds"], 0.1)
        path = Path(done["files"][0])
        self.assertEqual(path.read_bytes(), WAV)
        path.unlink()
        recovered = self.run_cli("wait", submitted["task_id"])
        self.assertEqual(recovered["files"], [str(path)])
        self.assertEqual(path.read_bytes(), WAV)
        self.assertEqual(self.server.state.submissions, 1)
        recent = self.run_cli("recent", "--modality", "audio", "--query", "你好")
        self.assertEqual(recent["artifacts"][0]["prompt"], text)

    def test_sound_effect_omits_defaults_and_keeps_explicit_false_and_zero(self):
        minimal = self.run_cli("audio", "sound-effect", "--prompt", "click", "--detach")
        self.assertEqual(self.server.state.tasks[minimal["task_id"]]["input"], {"prompt": "click"})
        explicit = self.run_cli("audio", "sound-effect", "--prompt", "雷声", "--duration", "1.5", "--no-loop",
                                "--prompt-influence", "0", "--output-format", "mp3_44100_128", "--detach")
        self.assertEqual(self.server.state.tasks[explicit["task_id"]]["input"], {
            "prompt": "雷声", "duration_seconds": 1.5, "loop": False, "prompt_influence": 0.0,
            "output_format": "mp3_44100_128",
        })
        done = self.complete(explicit["local_id"])
        self.assertEqual(Path(done["files"][0]).read_bytes(), MP3)
        self.assertAlmostEqual(done["audios"][0]["duration_seconds"], 4 * 1152 / 44100)

    def test_voice_discovery_and_quote_do_not_generate_and_preserve_pagination(self):
        voices = self.run_cli("audio", "voices", "--search", "中文")
        self.assertEqual(voices["voices"][0]["voice_id"], "public-voice")
        models = self.run_cli("models", "--modality", "audio")
        self.assertEqual({entry["name"] for entry in models["models"]}, {"eleven-multilingual-v2", "eleven-sound-effects-v2"})
        quote = self.run_cli("audio", "speech", "--text", " a\n", "--voice-id", "public-voice", "--quote")
        self.assertEqual(Decimal(quote["quote"]["total_amount"]), Decimal("0.003"))
        self.assertEqual(quote["quote"]["currency"], "CREDITS")
        client = AsynxClient(self.base_url, "asx-mock-test")
        with patch.object(client, "request_json", return_value=({"voices": [], "has_more": False}, None)) as request:
            client.audio_voices(model="model/name", search="a+b", page_token="next/token")
            self.assertEqual(request.call_args.args[:2], ("GET", "/v1/audio/voices?model=model%2Fname&search=a%2Bb&next_page_token=next%2Ftoken"))
        self.assertEqual(self.server.state.submissions, 0)

    def test_batch_quotes_each_text_and_does_not_leak_first_item_overrides(self):
        path = self.root / "speech.jsonl"
        path.write_text(json.dumps([{"text": " 短 ", "seed": 0, "extra": {"previous_text": "上文", "use_pvc_as_ivc": False}},
                                    {"text": "这是长一点的文本。"}], ensure_ascii=False), encoding="utf-8")
        args = ("batch", "create", "--operation", "audio.speech", "--voice-id", "public-voice", "--items-file", str(path),
                "--extra", '{"apply_text_normalization":"off","use_pvc_as_ivc":true}')
        quote = self.run_cli(*args, "--quote")
        self.assertEqual(Decimal(quote["quote"]["total_amount"]), Decimal(len(" 短 ") + len("这是长一点的文本。")) / 1000)
        self.assertEqual(quote["quote"]["currency"], "CREDITS")
        self.assertEqual(self.server.state.submissions, 0)
        batch = self.run_cli(*args, "--limit", "1")["batch"]
        self.run_cli("batch", "pause", batch["id"])
        self.run_cli("batch", "add", batch["id"], "--text", " 新追加 ", "--output-format", "wav_16000",
                     "--extra", '{"next_text":"后文","use_pvc_as_ivc":false}')
        self.assertEqual(self.server.state.submissions, 1)
        self.run_cli("batch", "resume", batch["id"])
        self.run_cli("batch", "poll", batch["id"], "--limit", "10")
        done = self.run_cli("batch", "status", batch["id"], "--refresh")["batch"]
        self.assertEqual(done["modality"], "audio")
        self.assertEqual(done["counts"], {"succeeded": 3})
        self.assertEqual(len(done["audios"]), 3)
        self.assertEqual({audio["sequence"] for audio in done["audios"]}, {1, 2, 3})
        self.assertEqual({audio["path"] for audio in done["audios"]}, set(done["files"]))
        values = [task["input"] for task in self.server.state.tasks.values()]
        self.assertEqual(values[0]["seed"], 0)
        self.assertNotIn("seed", values[1])
        self.assertEqual(values[2]["text"], " 新追加 ")
        self.assertEqual([value["extra"] for value in values], [
            {"apply_text_normalization": "off", "use_pvc_as_ivc": False, "previous_text": "上文"},
            {"apply_text_normalization": "off", "use_pvc_as_ivc": True},
            {"apply_text_normalization": "off", "use_pvc_as_ivc": False, "next_text": "后文"},
        ])

    def test_audio_detection_uses_complete_frames_and_container_not_extension(self):
        path = self.root / "result.part"
        for content, extension in ((WAV, "wav"), (MP3, "mp3")):
            path.write_bytes(content)
            self.assertEqual(media_file_info(path)["extension"], extension)
        inconsistent_mp3 = MP3[:417] + b"\xff\xfb\x90\xc0" + bytes(413)
        float_wav = WAV[:20] + b"\x03\x00" + WAV[22:]
        for content in (WAV[:-1], MP3[:-1], inconsistent_mp3, float_wav, b"ID3", b"<html>access denied</html>"):
            path.write_bytes(content)
            with self.assertRaises(AsxError):
                media_file_info(path)

    def test_mp3_duration_excludes_metadata_frame_and_encoder_padding(self):
        """Show audible duration, not encoded overhead, in delivered audio metadata."""
        path = self.root / "result.mp3"
        for marker, encoder in ((b"Xing", b"LAME"), (b"Info", b"Lavf"), (b"Info", b"Lavc")):
            with self.subTest(marker=marker, encoder=encoder):
                content = gapless_mp3(marker, encoder)
                path.write_bytes(content)
                info = media_file_info(path)
                self.assertAlmostEqual(info["duration_seconds"], 0.1)
                self.assertEqual((info["sample_rate"], info["channels"]), (44100, 2))
                self.assertEqual(path.read_bytes(), content)

    def test_mp3_duration_metadata_cannot_hide_missing_audio_frames(self):
        """Reject partial paid downloads even when the remaining frames are complete."""
        path = self.root / "truncated.mp3"
        content = gapless_mp3()
        for broken in (content[:-417], content[:-1]):
            with self.subTest(size=len(broken)):
                path.write_bytes(broken)
                with self.assertRaises(AsxError) as caught:
                    media_file_info(path)
                self.assertEqual(caught.exception.code, "invalid_audio_file")


if __name__ == "__main__":
    unittest.main()
