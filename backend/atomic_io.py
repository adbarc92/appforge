"""Crash-safe text file replacement."""

from __future__ import annotations

import contextlib
import os
import shutil
from pathlib import Path
from uuid import uuid4


def atomic_write_text(path: str | Path, text: str) -> None:
    """Replace `path` with `text` (UTF-8) so readers see the old or new file, never a mix.

    The content is staged in a sibling file (same filesystem, so os.replace is
    atomic) and removed again if anything fails.
    """
    target = Path(os.path.realpath(path))  # write through symlinks, as open() does
    staged = target.with_name(f".{target.name}.{uuid4().hex}.tmp")
    try:
        with staged.open("x", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if target.exists():
            shutil.copymode(target, staged)
        os.replace(staged, target)
    except BaseException:
        with contextlib.suppress(OSError):
            staged.unlink()
        raise
