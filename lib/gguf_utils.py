"""Shared helpers for GGUF discovery, split-shard grouping, and auxiliary filtering."""

import re
from pathlib import Path

SPLIT_GGUF_RE = re.compile(
    r"^(?P<base>.+)-(?P<idx>\d{5})-of-(?P<total>\d{5})\.gguf$",
    re.IGNORECASE,
)


def is_auxiliary_gguf(filename: str) -> bool:
    """Return True if filename is an auxiliary projector, imatrix, or separate draft/MTP shard."""
    lower = filename.lower()
    return (
        lower.startswith("mtp-")
        or lower.startswith("dflash-")
        or "dflash" in lower
        or "mmproj" in lower
        or "imatrix" in lower
        or "-draft" in lower
        or "draft-" in lower
    )


def is_secondary_split_gguf(filename: str) -> bool:
    """Return True for shard > 00001 of a split GGUF set (e.g. -00002-of-00002.gguf)."""
    match = SPLIT_GGUF_RE.match(filename)
    return bool(match and int(match.group("idx")) > 1)


def split_base_stem(filename: str) -> str:
    """Return model stem without .gguf and without -00001-of-0000N split suffix."""
    match = SPLIT_GGUF_RE.match(filename)
    if match:
        return match.group("base")
    return filename[:-5] if filename.lower().endswith(".gguf") else filename


def get_split_group_size_bytes(path: Path) -> int:
    """Return combined byte size across all shards if path belongs to a split GGUF."""
    try:
        match = SPLIT_GGUF_RE.match(path.name)
        if not match:
            return path.stat().st_size
        base = match.group("base")
        total = match.group("total")
        pattern = f"{base}-*-of-{total}.gguf"
        total_bytes = sum(
            p.stat().st_size
            for p in path.parent.glob(pattern)
            if p.is_file() and SPLIT_GGUF_RE.match(p.name)
        )
        return total_bytes if total_bytes > 0 else path.stat().st_size
    except Exception:
        return 0
