"""Utilitas sanitasi nama file/folder di dalam arsip ZIP dan header unduhan."""
from __future__ import annotations

import re
import unicodedata
from urllib.parse import quote


def _sanitize_name(name: str, max_len: int | None = None) -> str:
    cleaned = unicodedata.normalize("NFKC", name or "")
    cleaned = "".join(ch for ch in cleaned if unicodedata.category(ch) not in ("Cc", "Cf", "Cs"))
    cleaned = re.sub(r'[<>:"/\\|?*]', "", cleaned)
    cleaned = re.sub(r"\.{2,}", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(". ")
    if max_len is not None and max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[:max_len].strip(". ")
    return cleaned


def safe_zip_name(name: str, max_len: int | None = None) -> str:
    """Bersihkan nama agar aman dipakai sebagai nama file/folder di dalam ZIP.

    Menghapus karakter yang dilarang di Windows/macOS (``< > : " / \\ | ? *``),
    karakter kontrol/format tak terlihat (mis. U+2060 Word Joiner), urutan
    ``..`` (anti zip-slip), serta titik/spasi di awal/akhir nama.
    """
    cleaned = _sanitize_name(name, max_len=max_len)
    if not cleaned or cleaned in (".", ".."):
        return "Tanpa Nama"
    return cleaned


def safe_doc_name(name: str, fallback: str = "Produk", max_len: int | None = None) -> str:
    """Bersihkan nama produk/perusahaan untuk nama file dokumen tanpa mengganti spasi."""
    cleaned = _sanitize_name(name, max_len=max_len)
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned


def build_content_disposition(filename: str, disposition: str = "attachment") -> str:
    """Bangun header Content-Disposition dengan fallback ASCII dan UTF-8 (RFC 5987)."""
    disp = "inline" if str(disposition or "").strip().lower() == "inline" else "attachment"
    clean_name = "".join(
        ch for ch in (filename or "") if unicodedata.category(ch) not in ("Cc", "Cf", "Cs")
    ).strip() or "document"
    base, dot, ext = clean_name.rpartition(".")
    raw_base = base if dot else clean_name
    ascii_base = raw_base.encode("ascii", "ignore").decode("ascii").replace('"', "").strip()
    ascii_ext = f".{ext.encode('ascii', 'ignore').decode('ascii').replace(chr(34), '').strip()}" if dot else ""
    if not ascii_base:
        ascii_base = "document"
    ascii_filename = f"{ascii_base}{ascii_ext}"
    return f'{disp}; filename="{ascii_filename}"; filename*=UTF-8\'\'{quote(clean_name)}'
