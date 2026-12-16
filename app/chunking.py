"""Split long cleaned replies at speech-friendly boundaries."""

import re


PHONON_CHUNK_CHARS = 3500  # upstream rejects more than 4096 input characters


def split_for_phonon(text: str, limit: int = PHONON_CHUNK_CHARS) -> list[str]:
    """Keep every word, preferring sentence ends before the upstream limit."""
    if limit < 1:
        raise ValueError("limit must be positive")
    remaining = " ".join(text.split())
    chunks = []
    while len(remaining) > limit:
        ends = [m.end() for m in re.finditer(r"[.!?](?=\s)", remaining[: limit + 1])]
        boundary = ends[-1] if ends else 0
        if not ends:
            boundary = remaining.rfind(" ", 0, limit + 1)
        if boundary <= 0:
            boundary = limit
        chunks.append(remaining[:boundary].strip())
        remaining = remaining[boundary:].strip()
    if remaining:
        chunks.append(remaining)
    return chunks
