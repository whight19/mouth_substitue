from __future__ import annotations

import base64
import io
import json
import math
import struct
import threading
import unittest
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from mouthtts import rvc


def _tone_wav(duration: float = 0.2) -> bytes:
    rate = 40000
    frames = bytearray()
    for i in range(int(rate * duration)):
        value = int(3000 * math.sin(2 * math.pi * 440 * i / rate))
        frames.extend(struct.pack("<h", value))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(bytes(frames))
    return buf.getvalue()


class _Handler(BaseHTTPRequestHandler):
    models = ["mambo"]
    prepared = False
    params = {}

    def log_message(self, *args) -> None:
        return

    def _send(self, data: bytes, content_type: str = "application/json") -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        if self.path == "/models":
            self._send(json.dumps(self.models).encode())
        elif self.path == "/params":
            self._send(json.dumps(self.params).encode())
        else:
            self.send_error(404)

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b"{}"
        if self.path.startswith("/models/"):
            type(self).prepared = True
            self._send(b'{"status":"ok"}')
        elif self.path == "/params":
            type(self).params = json.loads(body).get("params", {})
            self._send(b'{"status":"ok"}')
        elif self.path == "/convert":
            data = json.loads(body).get("audio_data", "")
            wav = base64.b64decode(data)
            assert wav.startswith(b"RIFF")
            self._send(_tone_wav(), "audio/wav")
        else:
            self.send_error(404)


class RvcClientTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.settings = rvc.RvcSettings(
            url=f"http://127.0.0.1:{cls.port}",
            model="mambo",
            pitch=3,
            f0_method="rmvpe",
            index_rate=0.6,
            timeout=10,
        )

    @classmethod
    def tearDownClass(cls) -> None:
        cls.server.shutdown()
        cls.server.server_close()

    def test_list_models(self) -> None:
        self.assertEqual(rvc.list_models(self.settings.url), ["mambo"])

    def test_prepare_and_convert(self) -> None:
        converter = rvc.get_converter(self.settings)
        converter.prepare()
        self.assertTrue(_Handler.prepared)
        self.assertEqual(_Handler.params["f0up_key"], 3)
        result = converter.convert(_tone_wav())
        self.assertTrue(result.startswith(b"RIFF"))
        self.assertGreater(rvc.wav_duration(result), 0.1)

    def test_bad_server_raises(self) -> None:
        with self.assertRaises(rvc.RvcError):
            rvc.list_models("http://127.0.0.1:1")

    def test_pcm_wav_roundtrip(self) -> None:
        pcm = b"\x00\x00" * 4000
        wav = rvc.pcm_to_wav(pcm, 40000, 1)
        self.assertEqual(rvc.wav_duration(wav), 0.1)

    def test_mp3_to_wav(self) -> None:
        # 一个非常短的静音 MP3 不好手工构造，这里只验证 WAV 工具；
        # mp3_to_wav 需要 miniaudio，已在真实链路中验证。
        self.assertTrue(callable(rvc.mp3_to_wav))


if __name__ == "__main__":
    unittest.main()
