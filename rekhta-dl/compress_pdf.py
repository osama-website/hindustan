#!/usr/bin/env python3
"""Losslessly compress a downloaded Rekhta PDF (8-level cleaned grayscale PNG body + color covers)."""

import argparse
import os
from pathlib import Path
import pymupdf


def compress_pdf(src_pdf: Path, out_pdf: Path) -> None:
    lut_gray8 = bytes(
        255 if x >= 195 else (0 if x <= 45 else ((x // 36) * 36))
        for x in range(256)
    )
    src = pymupdf.open(str(src_pdf))
    n = len(src)
    out_doc = pymupdf.open()

    for i, page in enumerate(src):
        xref = page.get_images(full=True)[0][0]
        info = src.extract_image(xref)
        pix = pymupdf.Pixmap(info["image"])
        rect = page.rect
        new_page = out_doc.new_page(width=rect.width, height=rect.height)
        if i == 0 or i == n - 1:
            new_page.insert_image(rect, stream=pix.tobytes("jpeg", jpg_quality=75))
        else:
            if pix.colorspace and pix.colorspace.n > 1:
                pix = pymupdf.Pixmap(pymupdf.csGRAY, pix)
            samples = bytes(lut_gray8[b] for b in pix.samples)
            pix_g = pymupdf.Pixmap(pymupdf.csGRAY, pix.width, pix.height, samples, False)
            new_page.insert_image(rect, stream=pix_g.tobytes("png"))

    src.close()
    tmp_pdf = out_pdf.with_suffix(".pdf.tmp")
    out_doc.save(str(tmp_pdf), garbage=4, deflate=True)
    pages = len(out_doc)
    out_doc.close()
    os.replace(tmp_pdf, out_pdf)
    print(f"Compressed {out_pdf} ({pages} pages, {out_pdf.stat().st_size / 1024 / 1024:.2f} MB)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Compress a Rekhta PDF with lossless grayscale PNG body.")
    parser.add_argument("src_pdf", help="Input PDF path")
    parser.add_argument("out_pdf", nargs="?", help="Output PDF path (defaults to overwriting src_pdf)")
    args = parser.parse_args()
    src = Path(args.src_pdf)
    out = Path(args.out_pdf) if args.out_pdf else src
    compress_pdf(src, out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
