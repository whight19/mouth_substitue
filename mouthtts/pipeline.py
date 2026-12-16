"""合成 → 解码 → 播放 的流水线。

* 网络线程把 Edge 的 MP3 分片塞进 ``LiveSink``；
* 播放线程用 miniaudio 增量解码，再以 10 ms 小块写进 PortAudio；
* 起播前只攒 60 ms 的缓冲，兼顾低延迟与不爆音。
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

import miniaudio

from . import audio
from . import rvc as rvc_mod
from .edge_engine import DONE_EVENT, ERROR_EVENT, FIRST_CHUNK_EVENT, EdgeEngine

log = logging.getLogger(__name__)

IDLE = "idle"
CONNECTING = "connecting"
SYNTHESIZING = "synthesizing"
RVC_PROCESSING = "rvc"
SPEAKING = "speaking"
STOPPED = "stopped"
ERROR = "error"
RETRYING = "retrying"

# 等待首音超过这个时间就当作一次失败，自动重试
FIRST_AUDIO_TIMEOUT = 12.0
# RVC 整句模式要等 TTS + 变声完成，给更长的预算
RVC_FIRST_AUDIO_TIMEOUT = 360.0
# 第 1、2、3… 次重试前的等待时间（秒）
RETRY_DELAYS = (0.6, 1.2, 2.4, 3.0, 3.0)


class LiveSink(miniaudio.StreamableSource):
    """线程安全的字节队列：网络线程写，播放线程读。"""

    def __init__(self) -> None:
        super().__init__()
        self._buffer = bytearray()
        self._cond = threading.Condition()
        self._eof = False
        self._closed = False
        self.total_bytes = 0

    def feed(self, data: bytes) -> None:
        if not data:
            return
        with self._cond:
            if self._closed:
                return
            self._buffer += data
            self.total_bytes += len(data)
            self._cond.notify_all()

    def finish(self) -> None:
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._buffer.clear()
            self._cond.notify_all()

    @property
    def closed(self) -> bool:
        with self._cond:
            return self._closed

    def read(self, n: int) -> bytes:
        with self._cond:
            while not self._buffer and not self._eof and not self._closed:
                self._cond.wait(timeout=0.1)
            if self._closed:
                return b""
            if self._eof and not self._buffer:
                return b""
            data = bytes(self._buffer[:n])
            del self._buffer[:n]
            return data


class AudioPlayer(threading.Thread):
    def __init__(
        self,
        sink: LiveSink,
        device: audio.OutputDevice,
        prebuffer_ms: int,
        on_first_audio: Callable[[float], None],
        on_done: Callable[[], None],
        on_error: Callable[[str], None],
    ) -> None:
        super().__init__(name="tts-player", daemon=True)
        self.sink = sink
        self.device = device
        self.prebuffer_ms = max(0, min(300, int(prebuffer_ms)))
        self.on_first_audio = on_first_audio
        self.on_done = on_done
        self.on_error = on_error
        self._stop = threading.Event()
        self._stream = None
        self._started_audio = False

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def stop(self) -> None:
        self._stop.set()
        self.sink.close()
        stream = self._stream
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                pass

    def _first(self) -> None:
        if self._started_audio:
            return
        self._started_audio = True
        try:
            self.on_first_audio(time.perf_counter())
        except Exception:
            log.debug("first-audio 回调异常", exc_info=True)

    def run(self) -> None:
        stream = None
        failed = False
        try:
            stream = audio.open_stream(self.device)
            self._stream = stream
            stream.start()
            channels = min(2, max(1, self.device.channels))
            samplerate = self.device.samplerate
            frame_bytes = channels * 2
            chunk_bytes = max(frame_bytes, int(samplerate * 0.010) * frame_bytes)
            prebuffer_bytes = max(
                frame_bytes, int(samplerate * self.prebuffer_ms / 1000) * frame_bytes
            )

            pending = bytearray()
            first_write = True
            generator = miniaudio.stream_any(
                self.sink,
                miniaudio.FileFormat.MP3,
                miniaudio.SampleFormat.SIGNED16,
                nchannels=channels,
                sample_rate=samplerate,
                frames_to_read=max(1, int(samplerate * 0.010)),
            )
            for pcm in generator:
                if self._stop.is_set():
                    break
                pending += pcm.tobytes()
                if not self._started_audio:
                    if len(pending) < prebuffer_bytes:
                        continue
                    self._first()
                while len(pending) >= chunk_bytes:
                    if first_write:
                        first_write = False
                        self._first()
                    stream.write(bytes(pending[:chunk_bytes]))
                    del pending[:chunk_bytes]

            if pending and not self._stop.is_set():
                self._first()
                stream.write(bytes(pending))
            if not self._stop.is_set():
                # 给 PortAudio 一点时间把缓冲区里的尾巴放完
                latency = getattr(stream, "latency", 0.08) or 0.08
                try:
                    latency = float(latency)
                except (TypeError, ValueError):
                    latency = 0.08
                time.sleep(min(0.30, max(0.06, latency + 0.04)))
        except Exception as exc:
            failed = True
            if not self._stop.is_set():
                log.warning("播放失败: %s", exc)
                log.debug("播放失败详情", exc_info=True)
                try:
                    self.on_error(f"播放失败：{exc}")
                except Exception:
                    pass
        finally:
            self._stream = None
            if stream is not None:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
            if not self._stop.is_set() and not failed:
                try:
                    self.on_done()
                except Exception:
                    log.debug("播放完成回调异常", exc_info=True)


class RvcAudioPlayer(threading.Thread):
    """整句 RVC 模式：先收完整句 TTS，再交给本地 RVC 服务变声，最后播放。

    这条路径不是流式的，首音要等 TTS 和 RVC 都完成，适合“高质量优先”场景。
    """

    def __init__(
        self,
        sink: LiveSink,
        device: audio.OutputDevice,
        settings: rvc_mod.RvcSettings,
        on_first_audio: Callable[[float], None],
        on_done: Callable[[], None],
        on_error: Callable[[str], None],
        on_stage: Callable[[str], None] | None = None,
    ) -> None:
        super().__init__(name="tts-rvc-player", daemon=True)
        self.sink = sink
        self.device = device
        self.settings = settings
        self.on_first_audio = on_first_audio
        self.on_done = on_done
        self.on_error = on_error
        self.on_stage = on_stage
        self._stop = threading.Event()
        self._stream = None
        self._started_audio = False

    @property
    def stopped(self) -> bool:
        return self._stop.is_set()

    def stop(self) -> None:
        self._stop.set()
        self.sink.close()
        stream = self._stream
        if stream is not None:
            try:
                stream.abort()
            except Exception:
                pass

    def _stage(self, name: str) -> None:
        if self.on_stage is None:
            return
        try:
            self.on_stage(name)
        except Exception:
            log.debug("RVC stage 回调异常", exc_info=True)

    def _first(self) -> None:
        if self._started_audio:
            return
        self._started_audio = True
        try:
            self.on_first_audio(time.perf_counter())
        except Exception:
            log.debug("RVC first-audio 回调异常", exc_info=True)

    def run(self) -> None:
        stream = None
        failed = False
        try:
            # 1) 收完整句 MP3，解码成 40 kHz 单声道 PCM
            pcm = bytearray()
            generator = miniaudio.stream_any(
                self.sink,
                miniaudio.FileFormat.MP3,
                miniaudio.SampleFormat.SIGNED16,
                nchannels=1,
                sample_rate=rvc_mod.RVC_INPUT_SAMPLE_RATE,
                frames_to_read=1600,
            )
            for chunk in generator:
                if self._stop.is_set():
                    return
                pcm += chunk.tobytes()
            if self._stop.is_set():
                return
            if self.sink.closed:
                # 合成失败/停止由 pipeline 处理，这里不要重复报错
                return
            if not pcm:
                self.on_error("RVC 没有收到可转换的音频")
                return

            # 2) 整句 RVC 变声
            self._stage("rvc")
            wav = rvc_mod.pcm_to_wav(
                bytes(pcm), rvc_mod.RVC_INPUT_SAMPLE_RATE, 1
            )
            log.info("RVC 输入 %.2f 秒，开始变声", rvc_mod.wav_duration(wav))
            started = time.perf_counter()
            converter = rvc_mod.get_converter(self.settings)
            converted = converter.convert(wav)
            if self._stop.is_set():
                return
            log.info(
                "RVC 变声完成，耗时 %.2f 秒，输出 %.2f 秒",
                time.perf_counter() - started,
                rvc_mod.wav_duration(converted),
            )

            # 3) 解码成目标设备格式并播放
            channels = min(2, max(1, self.device.channels))
            samplerate = self.device.samplerate
            decoded = miniaudio.decode(
                converted,
                output_format=miniaudio.SampleFormat.SIGNED16,
                nchannels=channels,
                sample_rate=samplerate,
            )
            data = decoded.samples.tobytes()
            if not data:
                self.on_error("RVC 输出音频为空")
                return

            stream = audio.open_stream(self.device)
            self._stream = stream
            stream.start()
            frame_bytes = channels * 2
            chunk_bytes = max(frame_bytes, int(samplerate * 0.010) * frame_bytes)
            self._first()
            for offset in range(0, len(data), chunk_bytes):
                if self._stop.is_set():
                    return
                stream.write(data[offset : offset + chunk_bytes])
            if not self._stop.is_set():
                latency = getattr(stream, "latency", 0.08) or 0.08
                try:
                    latency = float(latency)
                except (TypeError, ValueError):
                    latency = 0.08
                time.sleep(min(0.30, max(0.06, latency + 0.04)))
        except Exception as exc:
            failed = True
            if not self._stop.is_set() and not self.sink.closed:
                log.warning("RVC 播放失败: %s", exc)
                log.debug("RVC 播放失败详情", exc_info=True)
                try:
                    self.on_error(f"RVC 变声/播放失败：{exc}")
                except Exception:
                    pass
        finally:
            self._stream = None
            if stream is not None:
                try:
                    stream.stop()
                except Exception:
                    pass
                try:
                    stream.close()
                except Exception:
                    pass
            if not self._stop.is_set() and not failed:
                try:
                    self.on_done()
                except Exception:
                    log.debug("RVC 播放完成回调异常", exc_info=True)


class TTSPipeline:
    """把引擎和播放器串起来，并通过 ``emit`` 汇报状态。

    失败自动重试：

    * 网络合成失败、播放器打不开设备、播放中出错、等待首音超时都会触发；
    * ``retry_attempts`` 是额外重试次数，默认 2（总共最多 3 次尝试）；
    * 重试从整条消息开头重新合成；用户按停止/发送新消息会取消重试。
    """

    def __init__(self, emit: Callable[[str, dict[str, Any]], None]) -> None:
        self._emit = emit
        self.engine = EdgeEngine(self._on_engine_event)
        self._session = 0
        self._attempt = 0
        self._max_retries = 2
        self._player: AudioPlayer | RvcAudioPlayer | None = None
        self._sink: LiveSink | None = None
        self._state = IDLE
        self._started_at = 0.0
        self._request_started_at = 0.0
        self._attempt_timeout = FIRST_AUDIO_TIMEOUT
        self._first_audio = False
        self._request: dict[str, Any] | None = None
        self._retry_timer: threading.Timer | None = None
        self._watchdog: threading.Timer | None = None
        self._lock = threading.Lock()

    # -- 生命周期 ---------------------------------------------------------

    def start(self) -> None:
        self.engine.start()

    def shutdown(self) -> None:
        self.stop(wait=True)
        self.engine.shutdown()

    @property
    def state(self) -> str:
        return self._state

    # -- 控制 -------------------------------------------------------------

    def speak(
        self,
        text: str,
        voice: str,
        rate: int,
        pitch: int,
        volume: int,
        device: audio.OutputDevice,
        prebuffer_ms: int = 60,
        retry_attempts: int = 2,
        rvc: rvc_mod.RvcSettings | None = None,
    ) -> None:
        text = (text or "").strip()
        if not text:
            self._emit(ERROR, {"message": "请先输入要朗读的文字"})
            return
        if device is None:
            self._emit(ERROR, {"message": "没有可用的输出设备，请检查声卡"})
            return

        max_retries = max(0, min(5, int(retry_attempts)))
        with self._lock:
            self._session += 1
            session = self._session
            self._max_retries = max_retries
            self._stop_locked(wait=True)
            self._request = {
                "text": text,
                "voice": voice,
                "rate": rate,
                "pitch": pitch,
                "volume": volume,
                "device": device,
                "prebuffer_ms": prebuffer_ms,
                "rvc": rvc,
            }
            self._request_started_at = time.perf_counter()
            self._start_attempt_locked(session, 0)

    def stop(self, wait: bool = False) -> None:
        with self._lock:
            self._stop_locked(wait=wait)

    def _stop_locked(self, wait: bool) -> None:
        self._cancel_timers_locked()
        player = self._player
        if player is not None and player.is_alive():
            player.stop()
            if wait:
                player.join(timeout=1.0)
        self.engine.stop()
        if self._sink is not None:
            self._sink.close()
        self._request = None
        self._attempt = 0
        self._first_audio = False
        if self._state not in (IDLE, STOPPED, ERROR):
            self._state = STOPPED
            self._emit("state", {"state": STOPPED})

    def _cancel_timers_locked(self) -> None:
        for attr in ("_retry_timer", "_watchdog"):
            timer = getattr(self, attr)
            if timer is not None:
                try:
                    timer.cancel()
                except Exception:
                    pass
                setattr(self, attr, None)

    def _start_attempt_locked(self, session: int, attempt: int) -> None:
        request = self._request
        if request is None or session != self._session:
            return
        self._attempt = attempt
        self._first_audio = False
        self._cancel_timers_locked()

        sink = LiveSink()
        rvc_settings = request.get("rvc")
        if rvc_settings:
            player = RvcAudioPlayer(
                sink=sink,
                device=request["device"],
                settings=rvc_settings,
                on_first_audio=lambda ts: self._player_first_audio(
                    session, attempt, ts
                ),
                on_done=lambda: self._player_done(session, attempt),
                on_error=lambda message: self._player_error(
                    session, attempt, message
                ),
                on_stage=lambda stage: self._player_stage(
                    session, attempt, stage
                ),
            )
        else:
            player = AudioPlayer(
                sink=sink,
                device=request["device"],
                prebuffer_ms=request["prebuffer_ms"],
                on_first_audio=lambda ts: self._player_first_audio(
                    session, attempt, ts
                ),
                on_done=lambda: self._player_done(session, attempt),
                on_error=lambda message: self._player_error(
                    session, attempt, message
                ),
            )
        self._sink = sink
        self._player = player
        self._started_at = time.perf_counter()
        self._state = CONNECTING
        if attempt == 0:
            self._emit("state", {"state": CONNECTING})
        else:
            self._emit(
                "state",
                {
                    "state": CONNECTING,
                    "attempt": attempt,
                    "max": self._max_retries,
                },
            )

        # 先挂看门狗，避免播放器/引擎立刻失败时漏掉
        first_audio_timeout = (
            RVC_FIRST_AUDIO_TIMEOUT if rvc_settings else FIRST_AUDIO_TIMEOUT
        )
        self._attempt_timeout = first_audio_timeout
        watchdog = threading.Timer(
            first_audio_timeout,
            self._watchdog_expired,
            args=(session, attempt),
        )
        watchdog.daemon = True
        self._watchdog = watchdog
        watchdog.start()

        try:
            player.start()
            self.engine.speak(
                request["text"],
                request["voice"],
                request["rate"],
                request["pitch"],
                request["volume"],
                sink,
                self._started_at,
                token=(session, attempt),
            )
        except Exception as exc:
            self._schedule_failure(
                session, attempt, f"启动语音引擎失败：{exc}"
            )

    def _schedule_failure(
        self,
        session: int,
        attempt: int,
        message: str,
        delay: float = 0.0,
    ) -> None:
        timer = threading.Timer(
            max(0.0, delay),
            self._handle_failure,
            args=(session, attempt, message),
        )
        timer.daemon = True
        timer.start()

    def _handle_failure(
        self, session: int, attempt: int, message: str
    ) -> None:
        with self._lock:
            if session != self._session or attempt != self._attempt:
                return
            if self._state in (IDLE, STOPPED, ERROR, RETRYING):
                # 已经结束、已停止，或已经在重试等待中，忽略重复错误
                return

            self._cancel_timers_locked()
            player = self._player
            if player is not None and player.is_alive():
                player.stop()
            self.engine.stop()
            if self._sink is not None:
                self._sink.close()
            self._first_audio = False

            if attempt >= self._max_retries:
                self._state = ERROR
                self._request = None
                suffix = (
                    f"（已自动重试 {self._max_retries} 次）"
                    if self._max_retries
                    else ""
                )
                self._emit(
                    ERROR,
                    {
                        "message": f"{message}{suffix}",
                        "state": ERROR,
                        "attempts": self._max_retries + 1,
                    },
                )
                return

            retry_no = attempt + 1
            delay = RETRY_DELAYS[min(retry_no - 1, len(RETRY_DELAYS) - 1)]
            self._state = RETRYING
            self._emit(
                "state",
                {
                    "state": RETRYING,
                    "attempt": retry_no,
                    "max": self._max_retries,
                    "message": message,
                },
            )
            self._emit(
                "retry",
                {
                    "message": message,
                    "attempt": retry_no,
                    "max": self._max_retries,
                    "delay": delay,
                },
            )
            retry_timer = threading.Timer(
                delay, self._retry_from_timer, args=(session, retry_no)
            )
            retry_timer.daemon = True
            self._retry_timer = retry_timer
            retry_timer.start()

    def _retry_from_timer(self, session: int, attempt: int) -> None:
        with self._lock:
            if session != self._session:
                return
            if self._state != RETRYING:
                return
            if attempt != self._attempt + 1:
                return
            self._retry_timer = None
            self._start_attempt_locked(session, attempt)

    def _watchdog_expired(self, session: int, attempt: int) -> None:
        with self._lock:
            if session != self._session or attempt != self._attempt:
                return
            self._watchdog = None
            if self._first_audio:
                return
            if self._state not in (
                CONNECTING,
                SYNTHESIZING,
                RVC_PROCESSING,
                RETRYING,
            ):
                return
        self._handle_failure(
            session,
            attempt,
            f"等待音频超过 {int(self._attempt_timeout)} 秒",
        )

    # -- 回调 -------------------------------------------------------------

    def _player_stage(self, session: int, attempt: int, stage: str) -> None:
        if session != self._session or attempt != self._attempt:
            return
        if self._state in (STOPPED, ERROR, RETRYING):
            return
        if stage == "rvc":
            self._state = RVC_PROCESSING
            payload: dict[str, Any] = {"state": RVC_PROCESSING}
            if attempt:
                payload["attempt"] = attempt
                payload["max"] = self._max_retries
            self._emit("state", payload)

    def _player_first_audio(
        self, session: int, attempt: int, timestamp: float
    ) -> None:
        if session != self._session or attempt != self._attempt:
            return
        if self._state in (STOPPED, ERROR, RETRYING):
            return
        self._first_audio = True
        self._cancel_watchdog()
        self._state = SPEAKING
        self._emit(
            "first_audio",
            {
                # 从用户发送这一条开始计时，重试等待也算在里面
                "elapsed": max(0.0, timestamp - self._request_started_at),
                "state": SPEAKING,
            },
        )

    def _player_done(self, session: int, attempt: int) -> None:
        if session != self._session or attempt != self._attempt:
            return
        if self._state in (STOPPED, ERROR, RETRYING):
            return
        if not self._first_audio:
            self._schedule_failure(
                session, attempt, "没有收到可播放的音频"
            )
            return
        self._cancel_watchdog()
        self._state = IDLE
        self._request = None
        self._emit("playback_done", {"state": IDLE})

    def _player_error(
        self, session: int, attempt: int, message: str
    ) -> None:
        # 让播放线程先退出，再由计时器统一处理重试
        self._schedule_failure(session, attempt, message, delay=0.05)

    def _cancel_watchdog(self) -> None:
        timer = self._watchdog
        if timer is not None:
            try:
                timer.cancel()
            except Exception:
                pass
            self._watchdog = None

    def _on_engine_event(self, event: str, payload: dict[str, Any]) -> None:
        if event == FIRST_CHUNK_EVENT:
            if payload.get("token") != (self._session, self._attempt):
                return
            if self._state == CONNECTING:
                self._state = SYNTHESIZING
                state_payload: dict[str, Any] = {"state": SYNTHESIZING}
                if self._attempt:
                    state_payload["attempt"] = self._attempt
                    state_payload["max"] = self._max_retries
                self._emit("state", state_payload)
            self._emit("first_chunk", payload)
            return
        if event == DONE_EVENT:
            return
        if event == ERROR_EVENT:
            if payload.get("token") != (self._session, self._attempt):
                return
            self._schedule_failure(
                self._session,
                self._attempt,
                payload.get("message") or "语音合成失败",
            )
            return
        if event == "engine_status":
            self._emit("engine_status", payload)
