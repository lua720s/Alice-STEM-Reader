"""NDLOCR-lite（縦書き・日本語文書高精度OCR）常駐ワーカー管理。"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path

from ..osutil import no_window, venv_python
from .base import RecognizerUnavailable

ROOT = Path(__file__).resolve().parents[3]
WORKER = Path(__file__).resolve().parent / "ndlocr_worker.py"


def resolve_ndlocr_paths(python: str | Path | None = None, ndlocr_src: str | Path | None = None) -> tuple[Path, Path]:
    py = Path(python or os.environ.get("ASR_NDLOCR_PYTHON") or venv_python(ROOT / ".venv-ndlocr"))
    src = Path(ndlocr_src or os.environ.get("ASR_NDLOCR_SRC") or ROOT / "models" / "ndlocr-lite" / "src")
    return py, src


def is_ndlocr_available(python: str | Path | None = None, ndlocr_src: str | Path | None = None) -> bool:
    py, src = resolve_ndlocr_paths(python, ndlocr_src)
    return (
        py.is_file()
        and (src / "ocr.py").is_file()
        and (src / "model" / "deim-s-1024x1024-261124.onnx").is_file()
    )


class NDLOCRBackend:
    """NDLOCR-lite を別 venv で常駐起動し、ページ画像から行と座標を返す。"""

    name = "ndlocr"

    def __init__(self, python: str | Path | None = None, ndlocr_src: str | Path | None = None, timeout_s: float = 180.0):
        py, src = resolve_ndlocr_paths(python, ndlocr_src)
        self.python = py
        self.ndlocr_src = src
        self.timeout_s = timeout_s
        self.proc: subprocess.Popen | None = None
        self.info: dict = {}
        self._lock = threading.Lock()
        self.version = "ndlocr-lite"

    def _check(self) -> None:
        if not self.python.exists():
            raise RecognizerUnavailable(f"NDLOCR 用 Python がない: {self.python}")
        if not (self.ndlocr_src / "ocr.py").is_file():
            raise RecognizerUnavailable(f"NDLOCR-lite ソースがない: {self.ndlocr_src}")

    def start(self) -> None:
        if self.proc and self.proc.poll() is None:
            return
        self._check()
        cmd = [str(self.python), "-I", "-X", "utf8", str(WORKER), "--ndlocr-src", str(self.ndlocr_src)]
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            bufsize=1,
            **no_window(),
        )
        line = self._readline(max(self.timeout_s, 180.0))
        if not line:
            self.close()
            raise RecognizerUnavailable("NDLOCR ワーカーが起動しなかった")
        msg = json.loads(line)
        if not msg.get("ready"):
            self.close()
            raise RecognizerUnavailable(f"NDLOCR を読み込めない: {msg.get('error')}")
        self.info = msg
        self.version = f"ndlocr-lite:{msg.get('versions', {}).get('version', '2.0.0')}"

    def _readline(self, timeout: float) -> str | None:
        assert self.proc is not None and self.proc.stdout is not None
        result: list[str] = []
        t = threading.Thread(target=lambda: result.append(self.proc.stdout.readline()), daemon=True)  # type: ignore[union-attr]
        t.start()
        t.join(timeout)
        return None if t.is_alive() or not result else result[0]

    def read(self, png: bytes) -> tuple[list[dict], bool]:
        """画像 PNG バイト列から (lines, is_vertical_page) を返す。"""
        with self._lock:
            self.start()
            assert self.proc is not None and self.proc.stdin is not None
            with tempfile.TemporaryDirectory(prefix="asr-ndl-") as td:
                p = Path(td) / "page.png"
                p.write_bytes(png)
                self.proc.stdin.write(json.dumps({"id": "0", "image": str(p)}) + "\n")
                self.proc.stdin.flush()
                line = self._readline(self.timeout_s)
                if line is None:
                    self.close()
                    raise RuntimeError(f"NDLOCR 文字認識がタイムアウトした（{self.timeout_s}秒）")
                msg = json.loads(line)
            if msg.get("error"):
                raise RuntimeError(msg["error"])
            return list(msg.get("lines") or []), bool(msg.get("is_vertical_page", False))

    def close(self) -> None:
        if self.proc:
            try:
                if self.proc.stdin:
                    self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None

    def __del__(self) -> None:  # pragma: no cover
        try:
            self.close()
        except Exception:
            pass


_shared_ndl: NDLOCRBackend | None = None
_shared_ndl_lock = threading.Lock()


def shared_ndlocr_backend() -> NDLOCRBackend:
    global _shared_ndl
    with _shared_ndl_lock:
        if _shared_ndl is None:
            _shared_ndl = NDLOCRBackend()
        return _shared_ndl


def close_shared_ndlocr() -> None:
    global _shared_ndl
    with _shared_ndl_lock:
        if _shared_ndl is not None:
            _shared_ndl.close()
            _shared_ndl = None
