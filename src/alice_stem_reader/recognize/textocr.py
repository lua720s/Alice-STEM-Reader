"""日本語などの文章を読む（PaddleOCR / PP-OCR）。数式は読まず、数式の枠は塗りつぶして除く。

- 数式は、これまでどおり UniMERNet などで LaTeX にする。文章だけをここで読む。
- 結果は、種類 `kind="text"` の枠（Formula）に、読んだ文字を `latex` 欄に入れて保存する（画面でコピー・修正できる）。
- 派生PDFには、文章は埋め込まない（今の埋め込みは ASCII のみ。理由 `text_not_embedded` で除外する）。
"""

from __future__ import annotations

import io
import json
import os
import re
import subprocess
import tempfile
import threading
from pathlib import Path

from PIL import Image

from ..osutil import no_window, venv_python

import pymupdf

from .base import RecognizerUnavailable
from .handwriting import classify_handwriting_lines
from .ndlocr import is_ndlocr_available, shared_ndlocr_backend

ROOT = Path(__file__).resolve().parents[3]
WORKER = Path(__file__).resolve().parent / "ppocr_worker.py"
TEXT_DPI = 150
MIN_SCORE = 0.5
# 「・」（U+30FB、数式の「……」を読み違えやすい）と「ー」（U+30FC、マイナス記号を読み違えやすい）は、日本語の文字に数えない
_CJK = r"\u3040-\u30fa\u30fd-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff66-\uff9f"


def looks_like_text(s: str) -> bool:
    """文章らしいか。日本語の文字か、英単語（英字3つ以上の連なり）を含む行だけ。数字・記号・数式の断片は文章としない。"""
    return bool(re.search(f"[{_CJK}]", s) or re.search(r"[A-Za-z]{3,}", s))


class PPOCRBackend:
    name = "ppocr"

    def __init__(self, cache_dir=None, python=None, lang=None, timeout_s: float = 300.0):
        self.cache_dir = Path(cache_dir or os.environ.get("ASR_PP_CACHE") or ROOT / "models" / "pp_cache")
        self.python = Path(python or os.environ.get("ASR_PP_PYTHON") or venv_python(ROOT / ".venv-pp"))
        self.lang = lang or os.environ.get("ASR_OCR_LANG") or "japan"
        self.timeout_s = timeout_s
        self.proc: subprocess.Popen | None = None
        self.info: dict = {}
        self._lock = threading.Lock()
        self.version = f"ppocr:{self.lang}"

    def _check(self):
        if not self.python.exists():
            raise RecognizerUnavailable(f"PaddleOCR 用 Python がない: {self.python}（docs/MODELS.md の手順で導入）")

    def start(self):
        if self.proc and self.proc.poll() is None:
            return
        self._check()
        cmd = [str(self.python), "-I", "-X", "utf8", str(WORKER), "--cache-dir", str(self.cache_dir), "--lang", self.lang]
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     text=True, encoding="utf-8", bufsize=1, **no_window())
        line = self._readline(max(self.timeout_s, 600))  # 初回はモデルの取得が入る
        if not line:
            self.close()
            raise RecognizerUnavailable("PaddleOCR ワーカーが起動しなかった")
        msg = json.loads(line)
        if not msg.get("ready"):
            self.close()
            raise RecognizerUnavailable(f"PaddleOCR を読み込めない: {msg.get('error')}")
        self.info = msg
        self.version = f"ppocr:{self.lang}:{json.dumps(msg.get('versions'), sort_keys=True)}"

    def _readline(self, timeout: float) -> str | None:
        result: list[str] = []
        t = threading.Thread(target=lambda: result.append(self.proc.stdout.readline()), daemon=True)
        t.start()
        t.join(timeout)
        return None if t.is_alive() or not result else result[0]

    def read(self, png: bytes, words: bool = False) -> list[dict]:
        """画像から、行ごとの {text, score, box:[x0,y0,x1,y1]（画素）} を返す。words=True なら、行ごとの words（単語・文字の位置）も付く。"""
        with self._lock:
            self.start()
            with tempfile.TemporaryDirectory(prefix="plo-ocr-") as td:
                p = Path(td) / "page.png"
                p.write_bytes(png)
                self.proc.stdin.write(json.dumps({"id": "0", "image": str(p), "words": words}) + "\n")
                self.proc.stdin.flush()
                line = self._readline(self.timeout_s)
                if line is None:
                    self.close()
                    raise RuntimeError(f"文字認識がタイムアウトした（{self.timeout_s}秒）")
                msg = json.loads(line)
            if msg.get("error"):
                raise RuntimeError(msg["error"])
            return msg["lines"]

    def close(self):
        if self.proc:
            try:
                self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None

    def __del__(self):  # pragma: no cover
        try:
            self.close()
        except Exception:
            pass


_shared: PPOCRBackend | None = None
_shared_lock = threading.Lock()


def shared_backend() -> PPOCRBackend:
    """ビューアなどで共有する1つのワーカー（メモリを重ねて使わない）。"""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = PPOCRBackend()
        return _shared


def close_shared():
    global _shared
    with _shared_lock:
        if _shared is not None:
            _shared.close()
            _shared = None


def ocr_page_text(backend, page: pymupdf.Page, avoid_view_rects=(), dpi: int = TEXT_DPI, min_score: float = MIN_SCORE,
                  text_only: bool = True) -> list[dict]:
    """1ページの文章を行ごとに読む。avoid_view_rects（見た目の座標 pt、数式の枠）は塗りつぶして読まない。

    戻り値: [{"rect": 保存座標, "view": 見た目の座標(pt), "text": 文字, "score": 信頼度}]（上から下の順）
    """
    pix = page.get_pixmap(dpi=dpi, alpha=False)
    k = dpi / 72.0
    for r in avoid_view_rects:
        ir = pymupdf.IRect(int(r[0] * k) - 2, int(r[1] * k) - 2, int(r[2] * k) + 2, int(r[3] * k) + 2) & pymupdf.IRect(0, 0, pix.width, pix.height)
        if not ir.is_empty:
            pix.set_rect(ir, (255, 255, 255))
    lines = backend.read(pix.tobytes("png"))
    out = []
    for ln in lines:
        text = (ln.get("text") or "").strip()
        if not text or float(ln.get("score", 0)) < min_score or (text_only and not looks_like_text(text)):
            continue
        x0, y0, x1, y1 = ln["box"]
        v = pymupdf.Rect(x0 / k, y0 / k, x1 / k, y1 / k) & page.rect
        if v.is_empty or v.width < 2 or v.height < 2:
            continue
        s = v * page.derotation_matrix
        out.append({"rect": (s.x0, s.y0, s.x1, s.y1), "view": (v.x0, v.y0, v.x1, v.y1), "text": text,
                    "score": round(float(ln["score"]), 3)})
    out.sort(key=lambda d: (round(d["view"][1] / 6), d["view"][0]))
    return out


def ocr_page_text_smart(
    page: pymupdf.Page,
    *,
    engine: str = "auto",
    dpi: int | None = None,
    detect_handwriting: bool = True,
    handwriting_mode: str = "keep",
    avoid_view_rects=(),
    min_score: float | None = None,
    text_only: bool = False,
    ndlocr_backend=None,
    ppocr_backend=None,
) -> tuple[list[dict], dict]:
    """縦書き・古典精度に優れた NDLOCR-lite と PP-OCR を自動切替し、手書き判定付きで行リストを返す。

    Returns:
      (items, meta)
      各 item は rect / view / box / bbox([0..1]) / text / score / vertical / is_handwriting / ink_kind 等を含む。
    """
    chosen = (engine or "auto").lower()
    if chosen == "auto":
        chosen = "ndlocr" if (ndlocr_backend is not None or is_ndlocr_available()) else "ppocr"
    if chosen not in ("ndlocr", "ppocr"):
        raise ValueError(f"Unsupported OCR engine: {engine}")

    use_dpi = int(dpi or (300 if chosen == "ndlocr" else 220))
    use_min_score = float(min_score if min_score is not None else (0.20 if chosen == "ndlocr" else MIN_SCORE))

    pix = page.get_pixmap(dpi=use_dpi, alpha=False)
    k = use_dpi / 72.0
    for r in avoid_view_rects:
        ir = pymupdf.IRect(int(r[0] * k) - 2, int(r[1] * k) - 2, int(r[2] * k) + 2, int(r[3] * k) + 2) & pymupdf.IRect(
            0, 0, pix.width, pix.height
        )
        if not ir.is_empty:
            pix.set_rect(ir, (255, 255, 255))

    png_bytes = pix.tobytes("png")
    img_w, img_h = max(1, pix.width), max(1, pix.height)

    is_vertical_page = False
    ordered_by_engine = False
    if chosen == "ndlocr":
        be = ndlocr_backend or shared_ndlocr_backend()
        raw_lines, is_vertical_page = be.read(png_bytes)
        ordered_by_engine = True
    else:
        be = ppocr_backend or shared_backend()
        raw_lines = be.read(png_bytes)
        vert_n = sum(1 for ln in raw_lines if (ln["box"][3] - ln["box"][1]) > (ln["box"][2] - ln["box"][0]) * 1.25)
        is_vertical_page = bool(raw_lines) and (vert_n / len(raw_lines)) >= 0.45

    filtered: list[dict] = []
    pw, ph = max(1.0, float(page.rect.width)), max(1.0, float(page.rect.height))
    for ln in raw_lines:
        text = str(ln.get("text") or "").strip()
        sc = float(ln.get("score") or 0.0)
        if not text or sc < use_min_score or (text_only and not looks_like_text(text)):
            continue
        x0, y0, x1, y1 = [int(v) for v in ln["box"]]
        v = pymupdf.Rect(x0 / k, y0 / k, x1 / k, y1 / k) & page.rect
        if v.is_empty or v.width < 2 or v.height < 2:
            continue
        s = v * page.derotation_matrix
        filtered.append({
            "rect": (s.x0, s.y0, s.x1, s.y1),
            "view": (v.x0, v.y0, v.x1, v.y1),
            "box": [x0, y0, x1, y1],
            "bbox": [
                round(max(0.0, min(1.0, float(v.x0) / pw)), 4),
                round(max(0.0, min(1.0, float(v.y0) / ph)), 4),
                round(max(0.0, min(1.0, float(v.x1) / pw)), 4),
                round(max(0.0, min(1.0, float(v.y1) / ph)), 4),
            ],
            "text": text,
            "score": round(sc, 3),
            "vertical": bool(ln.get("vertical", (y1 - y0) > (x1 - x0))),
            "category": str(ln.get("category") or "本文"),
        })

    if not ordered_by_engine:
        filtered.sort(key=lambda d: (round(d["view"][1] / 6), d["view"][0]))

    if detect_handwriting and filtered:
        pil_img = Image.open(io.BytesIO(png_bytes)).convert("RGB")
        filtered = classify_handwriting_lines(pil_img, filtered, image_size=(img_w, img_h))
    else:
        for it in filtered:
            it.setdefault("is_handwriting", False)
            it.setdefault("handwriting_score", 0.0)
            it.setdefault("ink_kind", "printed")
            it.setdefault("handwriting_reasons", [])

    hw_count = sum(1 for it in filtered if it.get("is_handwriting"))
    pr_count = len(filtered) - hw_count

    mode = (handwriting_mode or "keep").lower()
    if mode == "exclude":
        out = [it for it in filtered if not it.get("is_handwriting")]
    elif mode == "only":
        out = [it for it in filtered if it.get("is_handwriting")]
    else:
        out = filtered

    meta = {
        "engine": chosen,
        "dpi": use_dpi,
        "is_vertical_page": is_vertical_page,
        "ordered_by_engine": ordered_by_engine,
        "printed_count": pr_count,
        "handwriting_count": hw_count,
        "all_lines": filtered,
    }
    return out, meta
