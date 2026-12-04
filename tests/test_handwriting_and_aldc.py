"""手書き分類器と非破壊 PDF → .aldc (v1) 変換ツールの単体・結合テスト。"""

from __future__ import annotations

import json
import zipfile

import numpy as np
import pymupdf
from PIL import Image

from alice_stem_reader import cli, safety
from alice_stem_reader.aldc_export import convert_pdf_to_aldc
from alice_stem_reader.recognize.handwriting import classify_handwriting_lines


def _draw_strokes(arr: np.ndarray, box: tuple[int, int, int, int], rgb: tuple[int, int, int], *, step: int = 3) -> None:
    x0, y0, x1, y1 = box
    arr[y0:y1, x0:x1:step] = rgb
    arr[y0:y1:step, x0:x1] = rgb


def test_classify_handwriting_distinguishes_pencil_pen_vs_printed_ruby_and_highlighter():
    # 白背景 600x400 の合成ページ画像
    arr = np.full((400, 600, 3), 255, dtype=np.uint8)

    # 1. 通常黒印刷行（長い高信頼）
    _draw_strokes(arr, (40, 30, 420, 60), (25, 25, 25), step=2)

    # 2. ページアクセントとしての青見出し（青優勢ページ条件を満たす）
    _draw_strokes(arr, (40, 75, 520, 112), (20, 95, 195), step=2)

    # 3. オレンジ蛍光マーカー上の黒印刷活字（誤爆してはならない）
    arr[130:162, 40:300] = (255, 210, 110)
    _draw_strokes(arr, (45, 134, 290, 158), (20, 20, 20), step=2)

    # 4. 小さなひらがなルビ（幅<=32px・薄めでも printed 維持）
    _draw_strokes(arr, (40, 180, 64, 230), (130, 130, 130), step=2)

    # 5. 薄い鉛筆の手書き注記「(弗)」
    _draw_strokes(arr, (40, 250, 85, 295), (138, 138, 138), step=2)

    # 6. 赤ペンの手書き注記
    _draw_strokes(arr, (160, 250, 220, 290), (205, 32, 32), step=2)

    # 7. 緑ペンの手書き注記（青優勢ページ上）
    _draw_strokes(arr, (280, 250, 340, 290), (28, 145, 42), step=2)

    img = Image.fromarray(arr)
    lines = [
        {"box": [40, 30, 420, 60], "text": "これは印刷された長い本文の解説文である。", "score": 0.96},
        {"box": [40, 75, 520, 112], "text": "単純否定形のポイント", "score": 0.94},
        {"box": [40, 130, 300, 162], "text": "*難=困難。", "score": 0.92},
        {"box": [40, 180, 64, 230], "text": "まぬか", "score": 0.55},
        {"box": [40, 250, 85, 295], "text": "(弗)", "score": 0.42},
        {"box": [160, 250, 220, 290], "text": "重要!", "score": 0.50},
        {"box": [280, 250, 340, 290], "text": "注意", "score": 0.52},
    ]

    classified = classify_handwriting_lines(img, lines)
    by_text = {x["text"]: x for x in classified}

    assert by_text["これは印刷された長い本文の解説文である。"]["is_handwriting"] is False
    assert by_text["これは印刷された長い本文の解説文である。"]["ink_kind"] == "printed"
    assert by_text["単純否定形のポイント"]["is_handwriting"] is False
    assert by_text["*難=困難。"]["is_handwriting"] is False, by_text["*難=困難。"]
    assert by_text["まぬか"]["is_handwriting"] is False, by_text["まぬか"]

    assert by_text["(弗)"]["is_handwriting"] is True
    assert by_text["(弗)"]["ink_kind"] == "handwriting_pencil"

    assert by_text["重要!"]["is_handwriting"] is True
    assert by_text["重要!"]["ink_kind"] == "handwriting_pen"

    assert by_text["注意"]["is_handwriting"] is True
    assert by_text["注意"]["ink_kind"] == "handwriting_pen"


def _make_blank_scanned_pdf(path, pages: int = 2) -> None:
    doc = pymupdf.open()
    for _ in range(pages):
        doc.new_page(width=400, height=560)
    doc.save(str(path))
    doc.close()


def _fake_ocr_result(pno_1based: int):
    if pno_1based == 1:
        lines = [
            {
                "bbox": [0.70, 0.10, 0.78, 0.40],
                "text": "「不」「非」は下にくる行為・状態を否定する。",
                "score": 0.97,
                "vertical": True,
                "is_handwriting": False,
                "handwriting_score": 0.0,
                "ink_kind": "printed",
            },
            {
                "bbox": [0.62, 0.18, 0.66, 0.25],
                "text": "(弗)",
                "score": 0.42,
                "vertical": True,
                "is_handwriting": True,
                "handwriting_score": 0.85,
                "ink_kind": "handwriting_pencil",
            },
            {
                "bbox": [0.55, 0.12, 0.60, 0.35],
                "text": "赤ペン補足",
                "score": 0.55,
                "vertical": True,
                "is_handwriting": True,
                "handwriting_score": 0.90,
                "ink_kind": "handwriting_pen",
            },
        ]
    else:
        lines = [
            {
                "bbox": [0.10, 0.12, 0.85, 0.20],
                "text": "確認問題を解いてみよう。",
                "score": 0.95,
                "vertical": False,
                "is_handwriting": False,
                "handwriting_score": 0.0,
                "ink_kind": "printed",
            },
        ]
    return lines, {
        "engine": "ndlocr",
        "ordered_by_engine": True,
        "is_vertical_page": pno_1based == 1,
        "all_lines": lines,
        "printed_lines": [ln for ln in lines if not ln["is_handwriting"]],
        "handwriting_lines": [ln for ln in lines if ln["is_handwriting"]],
    }


def test_convert_pdf_to_aldc_modes_and_non_destructive(monkeypatch, tmp_path):
    pdf = tmp_path / "kanbun_scan.pdf"
    _make_blank_scanned_pdf(pdf, pages=2)
    sha_before = safety.sha256_file(pdf)

    monkeypatch.setattr(
        "alice_stem_reader.aldc_export.ocr_page_text_smart",
        lambda page, **kwargs: _fake_ocr_result(page.number + 1),
    )

    for mode in ("exclude", "include", "separate"):
        out = tmp_path / f"out_{mode}.aldc"
        res = convert_pdf_to_aldc(pdf, out, ocr_engine="ndlocr", handwriting_mode=mode, dpi=150)
        assert res["ok"] is True
        assert res["pages"] == 2
        assert res["handwriting_mode"] == mode
        assert res["handwriting_lines"] == 2
        assert res["printed_lines"] == 2
        assert res["vertical_pages"] == 1
        assert res["source_sha256"] == sha_before
        assert out.is_file()

        with zipfile.ZipFile(out, "r") as zf:
            names = set(zf.namelist())
            assert {"manifest.json", "ocr-lines.json", "styles/book.css", "pages/p1.reader.html", "pages/p1.full.html", "assets/page-1.png"}.issubset(names)
            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert manifest["format"] == "aldc"
            assert manifest["version"] == 1
            assert manifest["meta"]["handwriting_mode"] == mode
            assert len(manifest["pages"]) == 2

            p1_html = zf.read("pages/p1.reader.html").decode("utf-8")
            assert 'data-aa="b1"' in p1_html
            assert "「不」「非」は下にくる行為・状態を否定する。" in p1_html

            if mode == "exclude":
                assert "(弗)" not in p1_html
                assert "赤ペン補足" not in p1_html
                assert "aldc-handwriting-notes" not in p1_html
            elif mode == "include":
                assert 'class="aldc-handwriting"' in p1_html
                assert "(弗)" in p1_html
                assert "赤ペン補足" in p1_html
            elif mode == "separate":
                assert '<aside class="aldc-handwriting-notes"' in p1_html
                assert "[鉛筆]" in p1_html and "(弗)" in p1_html
                assert "[ペン]" in p1_html and "赤ペン補足" in p1_html

            ocr_dump = json.loads(zf.read("ocr-lines.json").decode("utf-8"))
            assert len(ocr_dump) == 2
            assert sum(1 for ln in ocr_dump[0]["lines"] if ln["is_handwriting"]) == 2

    assert safety.sha256_file(pdf) == sha_before


def test_cli_to_aldc_no_images_and_json(monkeypatch, tmp_path, capsys):
    pdf = tmp_path / "cli_src.pdf"
    _make_blank_scanned_pdf(pdf, pages=2)
    out = tmp_path / "cli_out.aldc"

    monkeypatch.setattr(
        "alice_stem_reader.aldc_export.ocr_page_text_smart",
        lambda page, **kwargs: _fake_ocr_result(page.number + 1),
    )

    rc = cli.main(["to-aldc", str(pdf), "-o", str(out), "--pages", "1", "--handwriting", "separate", "--no-images", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["pages"] == 1
    assert payload["handwriting_mode"] == "separate"
    with zipfile.ZipFile(out, "r") as zf:
        assert not any(n.startswith("assets/") for n in zf.namelist())
