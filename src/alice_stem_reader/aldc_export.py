"""非破壊 PDF → .aldc (v1) 変換ツール。

原本 PDF は一切改変せず（SHA-256 不変）、縦書き対応 OCR（NDLOCR-lite / PP-OCR）と
手書き書き込み判別を組み合わせて、手書きの扱い（exclude / include / separate）を
選択できる Alice Document (.aldc) パッケージを生成する。
"""

from __future__ import annotations

import hashlib
import html
import json
import re
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path

import pymupdf

from .recognize.textocr import ocr_page_text_smart

_SENTENCE_END_RE = re.compile(r"[。．.!?！？]$")
_STRUCT_LABEL_RE = re.compile(r"^(?:◆|・|•|※|\*|＊|[①-⑳]|例|図|圖|読|意|園|憶|考え方の|コツ!|コッ!|第\d+[章課])")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_native_layer_lines(page: pymupdf.Page) -> list[dict]:
    rect = page.rect
    pw, ph = max(1.0, float(rect.width)), max(1.0, float(rect.height))
    out: list[dict] = []
    d = page.get_text("dict", sort=True)
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        for ln in b.get("lines", []):
            txt = "".join(sp.get("text", "") for sp in ln.get("spans", [])).strip()
            if not txt:
                continue
            x0, y0, x1, y1 = ln.get("bbox", (0, 0, 0, 0))
            bw, bh = x1 - x0, y1 - y0
            out.append({
                "rect": (x0, y0, x1, y1),
                "view": (x0, y0, x1, y1),
                "box": [int(x0), int(y0), int(x1), int(y1)],
                "bbox": [
                    round(max(0.0, min(1.0, x0 / pw)), 4),
                    round(max(0.0, min(1.0, y0 / ph)), 4),
                    round(max(0.0, min(1.0, x1 / pw)), 4),
                    round(max(0.0, min(1.0, y1 / ph)), 4),
                ],
                "text": txt,
                "score": 1.0,
                "vertical": bh > bw * 1.25,
                "category": "本文",
                "is_handwriting": False,
                "handwriting_score": 0.0,
                "ink_kind": "printed",
                "handwriting_reasons": [],
            })
    return out


def _group_lines_to_paragraphs(lines: list[dict]) -> list[list[dict]]:
    """物理行リストを自然な意味段落単位（list[list[dict]]）にまとめる。"""
    groups: list[list[dict]] = []
    for ln in lines:
        txt = str(ln.get("text") or "").strip()
        if not txt:
            continue
        if not groups:
            groups.append([ln])
            continue
        prev_grp = groups[-1]
        prev_txt = "".join(str(x.get("text") or "").strip() for x in prev_grp)
        last_line = prev_grp[-1]
        last_txt = str(last_line.get("text") or "").strip()

        # 見出し・ラベル・例文・箇条書き・短い孤立片（<=6文字かつ直前も短い）は段落を分ける
        if (
            _STRUCT_LABEL_RE.match(txt)
            or _STRUCT_LABEL_RE.match(last_txt)
            or _SENTENCE_END_RE.search(last_txt)
            or bool(last_line.get("is_handwriting")) != bool(ln.get("is_handwriting"))
            or (len(last_txt) <= 8 and not re.search(r"[ぁ-ゖ]", last_txt))
            or len(prev_txt) >= 240
        ):
            groups.append([ln])
            continue

        # 同じ縦/横カラム帯で連続する折り返し文を結合
        prev_bbox = last_line.get("bbox") or [0, 0, 0, 0]
        cur_bbox = ln.get("bbox") or [0, 0, 0, 0]
        if bool(ln.get("vertical")) and bool(last_line.get("vertical")):
            # 縦書き: 次行は左隣 (dx < 0.09) かつ開始 y が近い帯
            dx = abs(float(prev_bbox[0]) - float(cur_bbox[0]))
            dy = abs(float(prev_bbox[1]) - float(cur_bbox[1]))
            if dx <= 0.09 and dy <= 0.14:
                prev_grp.append(ln)
                continue
        elif not ln.get("vertical") and not last_line.get("vertical"):
            dy = float(cur_bbox[1]) - float(prev_bbox[3])
            if -0.02 <= dy <= 0.04:
                prev_grp.append(ln)
                continue

        groups.append([ln])
    return groups


def _render_paragraph_html(grp: list[dict], block_idx: int, *, include_handwriting_markup: bool) -> str:
    parts: list[str] = []
    for i, ln in enumerate(grp):
        txt = str(ln.get("text") or "").strip()
        esc = html.escape(txt)
        if ln.get("is_handwriting") and include_handwriting_markup:
            kind = html.escape(str(ln.get("ink_kind") or "handwriting"))
            esc = f'<span class="aldc-handwriting" data-handwriting="true" data-ink="{kind}">{esc}</span>'
        if i > 0 and parts:
            prev_raw = str(grp[i - 1].get("text") or "").strip()
            if prev_raw and prev_raw[-1].isascii() and prev_raw[-1].isalnum() and txt[0].isascii() and txt[0].isalnum():
                parts.append(" ")
        parts.append(esc)
    joined = "".join(parts)
    first_raw = str(grp[0].get("text") or "").strip()
    if len(grp) == 1 and (first_raw.startswith("◆") or (len(first_raw) <= 16 and not _SENTENCE_END_RE.search(first_raw) and first_raw in ("単純否定形", "確認問題", "練習問題"))):
        return f'<h2 data-aa="b{block_idx}">{joined}</h2>'
    return f'<p data-aa="b{block_idx}">{joined}</p>'


_BOOK_CSS = """
body { font-family: -apple-system, BlinkMacSystemFont, "Hiragino Sans", "Yu Gothic", sans-serif; line-height: 1.75; max-width: 780px; margin: 1.5rem auto; padding: 0 1rem; color: #1e293b; }
article { margin-bottom: 2rem; }
h1, h2, h3 { color: #0f172a; margin-top: 1.25rem; }
p { margin: 0.45rem 0; }
.aldc-handwriting { background: #fef3c7; border-bottom: 1.5px dashed #d97706; padding: 0 3px; border-radius: 3px; }
aside.aldc-handwriting-notes { margin-top: 1.4rem; padding: 0.75rem 1rem; background: #fffbeb; border: 1px solid #fcd34d; border-radius: 8px; }
aside.aldc-handwriting-notes h3 { margin: 0 0 0.4rem 0; font-size: 0.95rem; color: #92400e; }
aside.aldc-handwriting-notes ul { margin: 0; padding-left: 1.2rem; }
figure.aldc-scan { margin: 0 0 1.25rem 0; text-align: center; }
figure.aldc-scan img { max-width: 100%; height: auto; border: 1px solid #e2e8f0; border-radius: 6px; }
""".strip()


def convert_pdf_to_aldc(
    pdf_path: str | Path,
    output_path: str | Path,
    *,
    ocr_engine: str = "auto",
    handwriting_mode: str = "exclude",
    pages: list[int] | None = None,
    dpi: int = 300,
    include_page_images: bool = True,
    force_ocr: bool = False,
    title: str | None = None,
    ndlocr_backend=None,
    ppocr_backend=None,
) -> dict:
    """原本 PDF を非破壊で OCR・手書き分類し、.aldc (v1) ZIP を生成する。

    handwriting_mode:
      - "exclude": 手書き書き込みを除外して本文のみ収録
      - "include": 手書き書き込みを本文に統合して収録（<span class="aldc-handwriting">）
      - "separate": 印刷本文とは別にページ末尾の <aside class="aldc-handwriting-notes"> に分離収録
    """
    src = Path(pdf_path).expanduser().resolve()
    dst = Path(output_path).expanduser().resolve()
    if not src.is_file():
        raise FileNotFoundError(f"PDF が見つかりません: {src}")
    if src == dst:
        raise ValueError("出力先 .aldc は入力 PDF と別のパスにしてください")
    hw_mode = (handwriting_mode or "exclude").lower()
    if hw_mode not in ("exclude", "include", "separate"):
        raise ValueError(f"未対応の手書きモード: {handwriting_mode}")

    sha_before = _sha256(src)
    dst.parent.mkdir(parents=True, exist_ok=True)
    doc_title = (title or src.stem).strip() or src.stem

    doc = pymupdf.open(str(src))
    try:
        total_pages = doc.page_count
        if pages:
            selected = [p - 1 for p in pages if 1 <= p <= total_pages]
        else:
            selected = list(range(total_pages))
        if not selected:
            raise ValueError("対象ページがありません")

        manifest_pages: list[dict] = []
        ocr_pages_dump: list[dict] = []
        used_engines: set[str] = set()
        total_printed = 0
        total_hw = 0
        vertical_pages = 0

        tmp_zip = Path(tempfile.NamedTemporaryFile(dir=dst.parent, suffix=".aldc.part", delete=False).name)
        try:
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("styles/book.css", _BOOK_CSS)

                for seq_idx, pno in enumerate(selected):
                    seq = seq_idx + 1
                    page_id = f"p{seq}"
                    page_title = f"Page {pno + 1}"
                    page = doc[pno]

                    native_lines = [] if force_ocr else _normalize_native_layer_lines(page)
                    native_chars = sum(len(x["text"].replace(" ", "")) for x in native_lines)

                    if native_chars >= 40:
                        all_lines = native_lines
                        page_engine = "pdf-text-layer"
                        is_vert = sum(1 for x in all_lines if x["vertical"]) > len(all_lines) * 0.45
                    else:
                        _, meta = ocr_page_text_smart(
                            page,
                            engine=ocr_engine,
                            dpi=dpi,
                            detect_handwriting=True,
                            handwriting_mode="keep",
                            ndlocr_backend=ndlocr_backend,
                            ppocr_backend=ppocr_backend,
                        )
                        all_lines = list(meta["all_lines"])
                        page_engine = str(meta["engine"])
                        is_vert = bool(meta["is_vertical_page"])

                    used_engines.add(page_engine)
                    if is_vert:
                        vertical_pages += 1

                    printed_lines = [ln for ln in all_lines if not ln.get("is_handwriting")]
                    hw_lines = [ln for ln in all_lines if ln.get("is_handwriting")]
                    total_printed += len(printed_lines)
                    total_hw += len(hw_lines)

                    body_source = all_lines if hw_mode == "include" else printed_lines
                    groups = _group_lines_to_paragraphs(body_source)
                    body_blocks = [
                        _render_paragraph_html(grp, idx + 1, include_handwriting_markup=(hw_mode == "include"))
                        for idx, grp in enumerate(groups)
                    ]

                    aside_html = ""
                    if hw_mode == "separate" and hw_lines:
                        lis = []
                        for hln in hw_lines:
                            tag = "鉛筆" if hln.get("ink_kind") == "handwriting_pencil" else "ペン"
                            lis.append(
                                f'<li><span class="aldc-hw-badge">[{tag}]</span> {html.escape(str(hln.get("text") or ""))}</li>'
                            )
                        aside_html = (
                            f'\n<aside class="aldc-handwriting-notes" data-handwriting-section="true">'
                            f'<h3>手書きメモ</h3>\n<ul>\n' + "\n".join(lis) + "\n</ul>\n</aside>"
                        )

                    reader_html = (
                        f'<article data-title="{html.escape(doc_title)}" data-page="{pno + 1}" '
                        f'data-handwriting-mode="{html.escape(hw_mode)}" data-ocr-engine="{html.escape(page_engine)}">\n'
                        + "\n".join(body_blocks)
                        + aside_html
                        + "\n</article>\n"
                    )

                    img_ref = ""
                    if include_page_images:
                        img_name = f"page-{seq}.png"
                        pix = page.get_pixmap(dpi=min(dpi, 200), alpha=False)
                        zf.writestr(f"assets/{img_name}", pix.tobytes("png"))
                        img_ref = f'<figure class="aldc-scan"><img src="aldc-asset:{img_name}" alt="{html.escape(page_title)}"></figure>\n'

                    full_html = (
                        f'<!doctype html>\n<html lang="ja"><head><meta charset="utf-8">'
                        f'<title>{html.escape(doc_title)} - {html.escape(page_title)}</title></head>\n'
                        f'<body>\n{img_ref}{reader_html}</body></html>\n'
                    )

                    reader_rel = f"pages/{page_id}.reader.html"
                    full_rel = f"pages/{page_id}.full.html"
                    zf.writestr(reader_rel, reader_html)
                    zf.writestr(full_rel, full_html)

                    manifest_pages.append({
                        "id": page_id,
                        "url": f"local://{src.name}#page={pno + 1}",
                        "title": page_title,
                        "reader": reader_rel,
                        "full": full_rel,
                        "css": "styles/book.css",
                    })
                    ocr_pages_dump.append({
                        "page": seq,
                        "source_page": pno + 1,
                        "engine": page_engine,
                        "is_vertical": is_vert,
                        "lines": [
                            {
                                "text": ln.get("text"),
                                "bbox": ln.get("bbox"),
                                "score": ln.get("score"),
                                "vertical": ln.get("vertical"),
                                "is_handwriting": bool(ln.get("is_handwriting")),
                                "ink_kind": ln.get("ink_kind", "printed"),
                                "handwriting_score": ln.get("handwriting_score", 0.0),
                            }
                            for ln in all_lines
                        ],
                    })

                manifest = {
                    "format": "aldc",
                    "version": 1,
                    "kind": "web",
                    "title": doc_title,
                    "created": datetime.now(timezone.utc).isoformat(),
                    "origin": {"url": f"file://{src.name}"},
                    "start": manifest_pages[0]["id"],
                    "pages": manifest_pages,
                    "meta": {
                        "ocr_engine_requested": ocr_engine,
                        "ocr_engines_used": sorted(used_engines),
                        "handwriting_mode": hw_mode,
                        "dpi": dpi,
                        "pages_count": len(manifest_pages),
                        "vertical_pages": vertical_pages,
                        "printed_lines": total_printed,
                        "handwriting_lines": total_hw,
                        "source_sha256": sha_before,
                    },
                }
                zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
                zf.writestr("ocr-lines.json", json.dumps(ocr_pages_dump, ensure_ascii=False, indent=2) + "\n")

            tmp_zip.replace(dst)
        finally:
            if tmp_zip.exists():
                tmp_zip.unlink(missing_ok=True)
    finally:
        doc.close()

    sha_after = _sha256(src)
    if sha_after != sha_before:
        raise RuntimeError("入力 PDF の SHA-256 が変化しました")

    return {
        "ok": True,
        "input": str(src),
        "output": str(dst),
        "title": doc_title,
        "pages": len(manifest_pages),
        "ocr_engines_used": sorted(used_engines),
        "handwriting_mode": hw_mode,
        "vertical_pages": vertical_pages,
        "printed_lines": total_printed,
        "handwriting_lines": total_hw,
        "source_sha256": sha_after,
    }
