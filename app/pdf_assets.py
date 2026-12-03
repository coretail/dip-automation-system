"""Helper aset gambar PDF netral (tanpa import main) untuk xhtml2pdf."""
from __future__ import annotations

import logging
import os

from PIL import Image

logger = logging.getLogger(__name__)

_STATIC_ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
FINISHED_SPEC_LOGO_HEIGHT_PT = 42.0  # ~55px yang dimaksud template lama


def company_logo_image(
    company: dict | None,
    height_pt: float = FINISHED_SPEC_LOGO_HEIGHT_PT,
) -> dict | None:
    """{src: path absolut di app/static, width, height (pt, proporsional)} atau None.

    xhtml2pdf (resource policy) hanya membaca file di bawah direktori kerja,
    jadi path absolut di repo dipakai langsung; PNG RGBA dirender dengan SMask.
    """
    uri = ((company or {}).get("logo") or "").strip()
    if not uri.startswith("/static/"):
        return None
    path = os.path.join(_STATIC_ROOT, uri[len("/static/"):].replace("/", os.sep))
    if not os.path.isfile(path):
        logger.warning("Logo tidak ditemukan: %s", path)
        return None
    try:
        with Image.open(path) as img:
            px_w, px_h = img.size
    except Exception as exc:
        logger.warning("Gagal membaca logo %s: %s", path, exc)
        return None
    if px_h <= 0:
        return None
    return {
        "src": path,
        "width": round(height_pt * px_w / px_h, 1),
        "height": round(height_pt, 1),
    }
