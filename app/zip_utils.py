"""Utilitas sanitasi nama file/folder di dalam arsip ZIP."""
from __future__ import annotations

import re
import unicodedata


def safe_zip_name(name: str, max_len: int | None = None) -> str:
    """Bersihkan nama agar aman dipakai sebagai nama file/folder di dalam ZIP.

    Menghapus karakter yang dilarang di Windows/macOS (``< > : " / \\ | ? *``),
    karakter kontrol/format tak terlihat (mis. U+2060 Word Joiner), urutan
    ``..`` (anti zip-slip), serta titik/spasi di awal/akhir nama.
    """
    cleaned = unicodedata.normalize("NFKC", name or "")
    cleaned = "".join(ch for ch in cleaned if unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))
    cleaned = re.sub(r'[<>:"/\\|?*]', "", cleaned)
    cleaned = re.sub(r"\.{2,}", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    if max_len is not None and max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip(". ")
    if not cleaned or cleaned in (".", ".."):
        return "Tanpa_Nama"
    return cleaned
