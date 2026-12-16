from __future__ import annotations

import queue
import time
import unittest
from unittest.mock import patch

from mouthtts import audio
from mouthtts.pipeline import TTSPipeline


@unittest.skipUnless(audio.audio_available(), "需要音频库")
class PipelineRetryTests(unittest.TestCase):
    def test_playback_failure_retries_then_reports_error(self) -> None:
        events: queue.Queue[tuple[str, dict]] = queue.Queue()
        pipeline = TTSPipeline(lambda kind, payload: events.put((kind, dict(payload))))
        # 不连网络，只让播放器失败
        pipeline.engine.speak = lambda *args, **kwargs: None
        bad = audio.OutputDevice(
            index=99999,
            name="No Such Device",
            hostapi="Windows WASAPI",
            channels=2,
            samplerate=48000,
        )
        try:
            with patch("mouthtts.pipeline.RETRY_DELAYS", (0.01, 0.01)), patch(
                "mouthtts.pipeline.FIRST_AUDIO_TIMEOUT", 0.5
            ):
                pipeline.speak(
                    "测试播放失败",
                    "zh-CN-XiaoxiaoNeural",
                    0,
                    0,
                    0,
                    bad,
                    retry_attempts=2,
                )
                retries = 0
                error = None
                deadline = time.time() + 6
                while time.time() < deadline:
                    try:
                        kind, payload = events.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    if kind == "retry":
                        retries += 1
                    elif kind == "error":
                        error = payload
                        break
            self.assertEqual(retries, 2)
            self.assertIsNotNone(error)
            self.assertIn("已自动重试 2 次", error["message"])
            self.assertEqual(pipeline.state, "error")
        finally:
            pipeline.stop()
            pipeline.engine.shutdown()

    def test_no_retry_when_user_stops(self) -> None:
        events: queue.Queue[tuple[str, dict]] = queue.Queue()
        pipeline = TTSPipeline(lambda kind, payload: events.put((kind, dict(payload))))
        pipeline.engine.speak = lambda *args, **kwargs: None
        bad = audio.OutputDevice(
            index=99999,
            name="No Such Device",
            hostapi="Windows WASAPI",
            channels=2,
            samplerate=48000,
        )
        try:
            pipeline.speak(
                "测试停止",
                "zh-CN-XiaoxiaoNeural",
                0,
                0,
                0,
                bad,
                retry_attempts=5,
            )
            # 等第一次失败/重试状态出现
            deadline = time.time() + 2
            while time.time() < deadline:
                try:
                    kind, _payload = events.get(timeout=0.1)
                except queue.Empty:
                    continue
                if kind == "retry":
                    break
            pipeline.stop()
            # 停止后不应再出现重试或错误事件
            deadline = time.time() + 0.5
            while time.time() < deadline:
                try:
                    kind, _payload = events.get(timeout=0.05)
                except queue.Empty:
                    break
                self.assertNotEqual(kind, "retry")
        finally:
            pipeline.stop()
            pipeline.engine.shutdown()


if __name__ == "__main__":
    unittest.main()
