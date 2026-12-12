from contextlib import closing

import numpy as np
import pypdfium2 as pdfium
from rapidocr_onnxruntime import RapidOCR

from pipeline.config import MAX_PDF_PAGES

ocr = RapidOCR(text_score=0.3)   # default 0.5 drops lone digits like quantities


def pdf_text(path):
    pages = []
    with pdfium.PdfDocument(path) as pdf:
        if len(pdf) > MAX_PDF_PAGES:
            raise ValueError(f"PDF exceeds the {MAX_PDF_PAGES}-page processing limit.")
        for page in pdf:
            with closing(page):
                with closing(page.get_textpage()) as textpage:
                    text = textpage.get_text_range()
                if not text.strip():
                    with closing(page.render(scale=2)) as bitmap:
                        rgb = np.asarray(bitmap.to_pil().convert("RGB"))
                        text = image_text(rgb[:, :, ::-1].copy())
                pages.append(text)
    return "\n".join(pages)


def image_text(path):
    result, _ = ocr(path)             # list of [box, text, confidence]
    if not result:                    # nothing found
        return ""

    # box = 4 corners [[x,y],...]; keep the left x, vertical centre y, height and text
    words = []
    for box, text, _conf in result:
        ys = [p[1] for p in box]
        words.append({
            "x": min(p[0] for p in box),
            "y": sum(ys) / 4,
            "h": max(ys) - min(ys),
            "text": text,
        })

    words.sort(key=lambda w: w["y"])  # top to bottom
    rows = []
    for w in words:
        # same row if its centre is within half a text-height of the row's centre
        if rows and abs(w["y"] - rows[-1]["y"]) < w["h"] / 2:
            rows[-1]["words"].append(w)
        else:
            rows.append({"y": w["y"], "words": [w]})

    lines = []
    for row in rows:
        row["words"].sort(key=lambda w: w["x"])   # left to right
        lines.append(" ".join(w["text"] for w in row["words"]))
    return "\n".join(lines)


def extract_text(path):
    # choose the reader from the file extension
    if str(path).lower().endswith(".pdf"):
        return pdf_text(path)
    return image_text(path)
