"""NDLOCR-lite（国立国会図書館 縦書き・古典・日本語高精度OCR）ワーカー。

.venv-ndlocr 内の Python で実行する（alice_stem_reader 本体は import しない）。
起動:
  python ndlocr_worker.py --ndlocr-src <path/to/ndlocr-lite/src>
入力 (1行1JSON):
  {"id": "...", "image": "/path/to/page.png", "enable_tcy": false}
出力 (1行1JSON):
  {"id": "...", "lines": [{"text": "...", "score": 0.94, "box": [x0,y0,x1,y1], "vertical": true, "category": "本文"}], "is_vertical_page": true, "error": null, "elapsed_s": 1.23}
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace


def emit(obj: dict) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ndlocr-src", required=True)
    ap.add_argument("--device", default="cpu", choices=["cpu", "cuda"])
    ap.add_argument("--det-score-threshold", type=float, default=0.2)
    ap.add_argument("--det-conf-threshold", type=float, default=0.25)
    ap.add_argument("--det-iou-threshold", type=float, default=0.2)
    a = ap.parse_args()

    ndlocr_src = Path(a.ndlocr_src).resolve()
    if str(ndlocr_src) not in sys.path:
        sys.path.insert(0, str(ndlocr_src))

    t0 = time.monotonic()
    real_stdout = sys.stdout
    sys.stdout = sys.stderr
    try:
        import numpy as np
        from PIL import Image
        import ocr as ndl_ocr  # type: ignore

        model_dir = ndlocr_src / "model"
        cfg_dir = ndlocr_src / "config"
        ns = SimpleNamespace(
            det_weights=str(model_dir / "deim-s-1024x1024-261124.onnx"),
            det_classes=str(cfg_dir / "ndl.yaml"),
            det_score_threshold=a.det_score_threshold,
            det_conf_threshold=a.det_conf_threshold,
            det_iou_threshold=a.det_iou_threshold,
            det_overlap_threshold=0.9,
            rec_weights30=str(model_dir / "parseq-ndl-24x256-30-tiny-499epoch-261124.onnx"),
            rec_weights50=str(model_dir / "parseq-ndl-24x384-50-tiny-278epoch-261124.onnx"),
            rec_weights=str(model_dir / "parseq-ndl-24x768-100-tiny-153epoch-261124.onnx"),
            rec_classes=str(cfg_dir / "NDLmoji.yaml"),
            device=a.device,
            enable_tcy=False,
        )
        detector = ndl_ocr.get_detector(ns)
        recognizer100 = ndl_ocr.get_recognizer(ns, weights_path=ns.rec_weights)
        recognizer30 = ndl_ocr.get_recognizer(ns, weights_path=ns.rec_weights30)
        recognizer50 = ndl_ocr.get_recognizer(ns, weights_path=ns.rec_weights50)
        classeslist = list(detector.classes.values())
        versions = {
            "engine": "ndlocr-lite",
            "version": getattr(ndl_ocr, "__version__", "2.0.0"),
        }
    except Exception as exc:  # noqa: BLE001
        sys.stdout = real_stdout
        emit({"ready": False, "error": f"{type(exc).__name__}: {exc}"})
        return 1

    sys.stdout = real_stdout
    emit({"ready": True, "versions": versions, "load_s": round(time.monotonic() - t0, 2)})

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        req: dict = {}
        try:
            req = json.loads(raw)
            t1 = time.monotonic()
            img_path = req["image"]
            img = np.array(Image.open(img_path).convert("RGB"))
            sys.stdout = sys.stderr
            try:
                with tempfile.TemporaryDirectory(prefix="ndl-out-") as outdir:
                    page_res = ndl_ocr._run_ocr_on_image_array(
                        detector=detector,
                        recognizer30=recognizer30,
                        recognizer50=recognizer50,
                        recognizer100=recognizer100,
                        inputname=os.path.basename(img_path),
                        img=img,
                        outputpath=outdir,
                        save_viz=False,
                    )
            finally:
                sys.stdout = real_stdout

            lines = []
            vert_cnt = 0
            for jl in page_res.get("json_lines") or []:
                bb = jl.get("boundingBox") or []
                if len(bb) != 4:
                    continue
                x0 = int(min(pt[0] for pt in bb))
                y0 = int(min(pt[1] for pt in bb))
                x1 = int(max(pt[0] for pt in bb))
                y1 = int(max(pt[1] for pt in bb))
                text = str(jl.get("text") or "").strip()
                if not text:
                    continue
                is_vert = str(jl.get("isVertical", "")).lower() == "true" or (y1 - y0) > (x1 - x0)
                if is_vert:
                    vert_cnt += 1
                c_idx = int(jl.get("class_index", 1))
                category = classeslist[c_idx] if 0 <= c_idx < len(classeslist) else "本文"
                lines.append({
                    "text": text,
                    "score": round(float(jl.get("confidence") or 0.0), 4),
                    "box": [x0, y0, x1, y1],
                    "vertical": is_vert,
                    "category": str(category),
                })

            total = len(lines)
            is_vertical_page = total > 0 and (vert_cnt / total) >= 0.45
            emit({
                "id": req.get("id"),
                "lines": lines,
                "is_vertical_page": is_vertical_page,
                "error": None,
                "elapsed_s": round(time.monotonic() - t1, 3),
            })
        except Exception as exc:  # noqa: BLE001
            sys.stdout = real_stdout
            emit({
                "id": req.get("id"),
                "lines": [],
                "is_vertical_page": False,
                "error": f"{type(exc).__name__}: {exc}",
                "elapsed_s": None,
            })
    return 0


if __name__ == "__main__":
    sys.exit(main())
