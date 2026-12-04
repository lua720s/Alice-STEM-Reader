"""手書き書き込み（鉛筆・赤/青/緑ペン注記）と印刷活字を区別する決定論分類器。

外部サービス・追加重みは使わず、画像内のストローク輝度（p10/p25/p50）、黒濃度比率、
色相・彩度（印刷アクセント色 vs ペン書き色）、および行長・OCR 信頼度・形状を組み合わせて判定する。
"""

from __future__ import annotations

import re

import numpy as np
from PIL import Image

_KANA_RUBY_RE = re.compile(r"^[ぁ-ゖァ-ヶー・]{1,4}$")


def classify_handwriting_lines(
    image: Image.Image,
    lines: list[dict],
    *,
    image_size: tuple[int, int] | None = None,
) -> list[dict]:
    """各行 dict の `box` (`[x0, y0, x1, y1]` pixel) または `view` に基づき手書き判定を付与する。

    各行に以下を追加して返す（元のリスト・要素を非破壊コピーで返す）:
      - `is_handwriting`: bool
      - `handwriting_score`: float (0.0..1.0)
      - `ink_kind`: "printed" | "handwriting_pencil" | "handwriting_pen"
      - `handwriting_reasons`: list[str]
    """
    if not lines:
        return []

    rgb = np.asarray(image.convert("RGB"), dtype=np.uint8)
    img_h, img_w = rgb.shape[:2]
    lum = 0.299 * rgb[:, :, 0] + 0.587 * rgb[:, :, 1] + 0.114 * rgb[:, :, 2]
    mx = rgb.max(axis=2).astype(np.int16)
    mn = rgb.min(axis=2).astype(np.int16)
    sat = mx - mn
    r_ch = rgb[:, :, 0].astype(np.int16)
    g_ch = rgb[:, :, 1].astype(np.int16)
    b_ch = rgb[:, :, 2].astype(np.int16)

    # ページ内の「印刷アクセント色」（教科書の青刷り見出し等）の優勢色を推定
    accent_mask = (lum < 175) & (sat >= 40)
    page_blue_dominant = False
    if int(accent_mask.sum()) >= 50:
        blue_frac = float(((b_ch - r_ch) >= 20)[accent_mask].mean())
        page_blue_dominant = blue_frac >= 0.65

    # ページ内の黒印刷文字（長い高信頼行）の基準黒濃度（p10）
    printed_p10_samples: list[float] = []
    stats_cache: list[dict | None] = []
    for ln in lines:
        box = ln.get("box") or ln.get("px_box")
        if not box or len(box) != 4:
            stats_cache.append(None)
            continue
        x0 = max(0, min(img_w - 1, int(box[0])))
        y0 = max(0, min(img_h - 1, int(box[1])))
        x1 = max(x0 + 1, min(img_w, int(box[2])))
        y1 = max(y0 + 1, min(img_h, int(box[3])))
        cl = lum[y0:y1, x0:x1]
        cs = sat[y0:y1, x0:x1]
        cr = r_ch[y0:y1, x0:x1]
        cg = g_ch[y0:y1, x0:x1]
        cb = b_ch[y0:y1, x0:x1]
        ink = cl < 215
        if int(ink.sum()) < 6:
            stats_cache.append(None)
            continue
        sl = cl[ink]
        ss = cs[ink]
        p10 = float(np.percentile(sl, 10))
        p25 = float(np.percentile(sl, 25))
        p50 = float(np.percentile(sl, 50))
        sat_med = float(np.median(ss))
        frac_lt90 = float((sl < 90).mean())
        frac_gray = float(((sl >= 100) & (sl <= 195) & (ss < 25)).mean())
        # 蛍光マーカー（lum>=165 の淡い背景塗り）ではなく実際のペン書き（lum<165 の濃い着色ストローク）を判定
        pen_ink = cl < 165
        if int(pen_ink.sum()) >= 6:
            pen_ss = cs[pen_ink]
            pen_sl = cl[pen_ink]
            pen_neutral_black = float(((pen_sl < 110) & (pen_ss < 25)).mean())
            red_dom = float((((cr - cb) >= 40) & (cl < 165))[pen_ink].mean())
            green_dom = float((((cg - cr) >= 28) & ((cg - cb) >= 18) & (cl < 165))[pen_ink].mean())
            blue_dom = float((((cb - cr) >= 22) & (cl < 165))[pen_ink].mean())
            pen_sat_med = float(np.median(pen_ss))
        else:
            pen_neutral_black = 0.0
            red_dom = 0.0
            green_dom = 0.0
            blue_dom = 0.0
            pen_sat_med = 0.0
        st = {
            "w": x1 - x0,
            "h": y1 - y0,
            "p10": p10,
            "p25": p25,
            "p50": p50,
            "sat_med": sat_med,
            "pen_sat_med": pen_sat_med,
            "pen_neutral_black": pen_neutral_black,
            "frac_lt90": frac_lt90,
            "frac_gray": frac_gray,
            "red_dom": red_dom,
            "green_dom": green_dom,
            "blue_dom": blue_dom,
        }
        stats_cache.append(st)
        txt = str(ln.get("text") or "").strip()
        conf = float(ln.get("score") or 0.0)
        if len(txt) >= 6 and conf >= 0.78 and sat_med < 25:
            printed_p10_samples.append(p10)

    baseline_p10 = float(np.percentile(printed_p10_samples, 25)) if printed_p10_samples else 52.0

    out: list[dict] = []
    for ln, st in zip(lines, stats_cache):
        item = dict(ln)
        if st is None:
            item.update({
                "is_handwriting": False,
                "handwriting_score": 0.0,
                "ink_kind": "printed",
                "handwriting_reasons": [],
            })
            out.append(item)
            continue

        txt = str(ln.get("text") or "").strip()
        conf = float(ln.get("score") or 0.0)
        aspect = max(st["w"], st["h"]) / max(1, min(st["w"], st["h"]))
        score = 0.0
        reasons: list[str] = []
        ink_kind = "printed"

        is_achromatic = st["sat_med"] < 26.0
        is_short_token = len(txt) <= 5
        is_long_printed_line = len(txt) >= 10 and conf >= 0.85
        is_ruby_kana = bool(_KANA_RUBY_RE.match(txt)) and min(st["w"], st["h"]) <= 32 and not txt.startswith(("(", "（"))

        # 1) 鉛筆・シャープペン（薄い灰色・低黒比率・孤立短片または低信頼）
        if is_achromatic and not is_ruby_kana:
            if st["p10"] >= max(92.0, baseline_p10 + 38.0) and st["p25"] >= 118.0 and st["frac_lt90"] <= 0.08:
                score += 0.65
                reasons.append(f"pencil_light_stroke(p10={st['p10']:.0f},<90={st['frac_lt90']:.2f})")
            elif (
                st["p10"] >= 84.0
                and st["p25"] >= 115.0
                and st["p50"] >= 145.0
                and st["frac_gray"] >= 0.55
                and not is_long_printed_line
            ):
                score += 0.50
                reasons.append(f"pencil_mid_gray(p10={st['p10']:.0f},p25={st['p25']:.0f},gray={st['frac_gray']:.2f})")

            if is_short_token and conf < 0.60 and st["p10"] >= 84.0 and st["frac_lt90"] <= 0.14 and st["p50"] >= 145.0:
                score += 0.35
                reasons.append(f"short_lowconf_marginal(len={len(txt)},conf={conf:.2f})")

            if is_short_token and aspect <= 2.4 and txt.startswith(("(", "（")) and st["p10"] >= 84.0 and st["p50"] >= 145.0 and st["frac_lt90"] <= 0.12:
                score += 0.25
                reasons.append("circled_note_shape")

            if score >= 0.60:
                ink_kind = "handwriting_pencil"

        # 2) カラーペン書き込み（教材の蛍光マーカー上の黒活字を誤爆しないよう、中核黒印字 < 20% を必須化）
        if ink_kind == "printed" and not is_long_printed_line and st["pen_neutral_black"] < 0.20:
            if st["red_dom"] >= 0.40 and st["pen_sat_med"] >= 35.0:
                score = max(score, 0.85)
                ink_kind = "handwriting_pen"
                reasons.append(f"red_pen_ink(red={st['red_dom']:.2f})")
            elif page_blue_dominant and st["green_dom"] >= 0.40 and st["blue_dom"] < 0.25 and st["pen_sat_med"] >= 35.0:
                score = max(score, 0.80)
                ink_kind = "handwriting_pen"
                reasons.append(f"green_pen_ink(green={st['green_dom']:.2f})")

        # 高信頼・長行の本文は、赤/緑ペンで明確な場合を除き誤爆保護
        if is_long_printed_line and ink_kind == "handwriting_pencil" and st["p10"] < 96.0:
            score = min(score, 0.40)
            ink_kind = "printed"
            reasons = []

        is_hw = score >= 0.60 and ink_kind != "printed"
        item.update({
            "is_handwriting": bool(is_hw),
            "handwriting_score": round(min(1.0, score), 3),
            "ink_kind": ink_kind if is_hw else "printed",
            "handwriting_reasons": reasons if is_hw else [],
        })
        out.append(item)

    return out
