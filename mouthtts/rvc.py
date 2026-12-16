"""本地 RVC 变声服务客户端（rvc-python API）。

程序本身不打包 torch/fairseq；RVC 在独立的 Python 3.10 环境里跑
``python -m rvc_python api``，本模块通过本机 HTTP 调用它：

    POST /convert  {"audio_data": "<base64 wav>"} -> WAV bytes

这样主程序仍然保持轻量，也避免 Python 3.13 与 RVC 依赖冲突。
"""

from __future__ import annotations

import base64
import io
import json
import logging
import threading
import urllib.error
import urllib.parse
import urllib.request
import wave
from dataclasses import dataclass
from typing import Any

import miniaudio

log = logging.getLogger(__name__)

RVC_INPUT_SAMPLE_RATE = 40000
F0_METHODS = ("rmvpe", "harvest", "crepe", "pm")


class RvcError(RuntimeError):
    """带中文说明的 RVC 服务错误。"""


@dataclass(frozen=True)
class RvcSettings:
    url: str = "http://127.0.0.1:5050"
    model: str = ""
    pitch: int = 0
    f0_method: str = "rmvpe"
    index_rate: float = 0.5
    timeout: float = 300.0

    def cache_key(self) -> tuple[Any, ...]:
        return (
            self.url.rstrip("/"),
            self.model,
            int(self.pitch),
            self.f0_method,
            float(self.index_rate),
        )


def normalize_url(url: str) -> str:
    url = (url or "").strip().rstrip("/")
    if not url:
        url = "http://127.0.0.1:5050"
    if not url.startswith(("http://", "https://")):
        url = "http://" + url
    return url


def _request(
    url: str,
    path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 300.0,
) -> bytes:
    base = normalize_url(url)
    target = f"{base}{path}"
    data = None
    headers = {"Accept": "application/json, audio/wav, */*"}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(
        target,
        data=data,
        headers=headers,
        method="POST" if payload is not None else "GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise RvcError(
            f"RVC 服务返回 HTTP {exc.code}"
            + (f"：{body}" if body else "")
        ) from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise RvcError(
            f"连接 RVC 服务失败（{target}）：{reason}"
        ) from exc
    except TimeoutError as exc:
        raise RvcError("RVC 变声超时") from exc
    except OSError as exc:
        raise RvcError(f"RVC 请求失败：{exc}") from exc


def _get_json(url: str, path: str, timeout: float = 8.0) -> Any:
    raw = _request(url, path, payload=None, timeout=timeout)
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise RvcError(f"RVC 返回了无法解析的数据：{exc}") from exc


def list_models(url: str = "http://127.0.0.1:5050") -> list[str]:
    data = _get_json(url, "/models")
    if isinstance(data, dict):
        data = data.get("models") or data.get("data") or []
    if not isinstance(data, list):
        raise RvcError("RVC /models 返回格式不正确")
    result = []
    for item in data:
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, dict) and item.get("name"):
            result.append(str(item["name"]))
    return result


def pcm_to_wav(
    pcm: bytes, sample_rate: int = RVC_INPUT_SAMPLE_RATE, channels: int = 1
) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(pcm)
    return buf.getvalue()


def mp3_to_wav(mp3: bytes, sample_rate: int = RVC_INPUT_SAMPLE_RATE) -> bytes:
    decoded = miniaudio.decode(
        mp3,
        output_format=miniaudio.SampleFormat.SIGNED16,
        nchannels=1,
        sample_rate=sample_rate,
    )
    return pcm_to_wav(decoded.samples.tobytes(), sample_rate, 1)


def wav_duration(data: bytes) -> float:
    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            rate = wav.getframerate()
            frames = wav.getnframes()
            return frames / rate if rate else 0.0
    except Exception:
        return 0.0


class RvcConverter:
    """连接一个 rvc-python API 服务并执行整句转换。"""

    def __init__(self, settings: RvcSettings) -> None:
        self.settings = settings
        self._lock = threading.Lock()
        self._ready = False
        self._loaded_model = None

    def prepare(self) -> None:
        with self._lock:
            self._prepare_locked()

    def _prepare_locked(self) -> None:
        settings = self.settings
        models = list_models(settings.url)
        if settings.model and settings.model not in models:
            raise RvcError(
                f"RVC 服务里没有模型「{settings.model}」，可用模型："
                + ("、".join(models) if models else "（空）")
            )
        if settings.model:
            path = "/models/" + urllib.parse.quote(settings.model, safe="")
            _request(settings.url, path, payload={}, timeout=60.0)
            self._loaded_model = settings.model
        _request(
            settings.url,
            "/params",
            payload={
                "params": {
                    "f0method": settings.f0_method,
                    "f0up_key": int(settings.pitch),
                    "index_rate": float(settings.index_rate),
                }
            },
            timeout=30.0,
        )
        self._ready = True
        log.info(
            "RVC 就绪：%s 模型=%s pitch=%s f0=%s",
            settings.url,
            settings.model or "（服务当前模型）",
            settings.pitch,
            settings.f0_method,
        )

    def convert(self, wav: bytes) -> bytes:
        with self._lock:
            if not self._ready:
                self._prepare_locked()
            try:
                result = _request(
                    self.settings.url,
                    "/convert",
                    payload={
                        "audio_data": base64.b64encode(wav).decode("ascii")
                    },
                    timeout=self.settings.timeout,
                )
            except RvcError:
                self._ready = False
                raise
            if not result.startswith(b"RIFF"):
                raise RvcError("RVC 返回的不是 WAV 音频")
            return result

    def probe(self) -> list[str]:
        return list_models(self.settings.url)


# 同一个设置复用 converter，避免每读一句都重新加载模型
_CONVERTERS: dict[tuple[Any, ...], RvcConverter] = {}
_CONVERTERS_LOCK = threading.Lock()


def get_converter(settings: RvcSettings) -> RvcConverter:
    key = settings.cache_key()
    with _CONVERTERS_LOCK:
        converter = _CONVERTERS.get(key)
        if converter is None:
            converter = RvcConverter(settings)
            _CONVERTERS[key] = converter
        return converter
