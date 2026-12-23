"""Status akun di ``profiles.status`` (migrasi 015 dan 018).

* ``active``     akun aktif.
* ``pending``    undangan terkirim, belum diaktivasi.
* ``cancelling`` pembatalan undangan sedang berjalan. Status ini adalah KLAIM
  atomik yang diambil admin_cancel_invite sebelum menghapus akun Auth; selama
  klaim dipegang, aktivasi (``pending`` -> ``active``) tidak bisa berhasil, dan
  sebaliknya pembatalan tidak bisa mengklaim akun yang sudah ``active``.
"""
from __future__ import annotations

STATUS_ACTIVE = "active"
STATUS_PENDING = "pending"
STATUS_CANCELLING = "cancelling"

# Akun yang belum pernah aktif: tidak boleh login, tidak tampil sebagai user
# aktif (mention Notes, presence), dan ditampilkan sebagai "Pending" di admin.
NOT_ACTIVATED_STATUSES = (STATUS_PENDING, STATUS_CANCELLING)


def is_not_activated(status) -> bool:
    return status in NOT_ACTIVATED_STATUSES
