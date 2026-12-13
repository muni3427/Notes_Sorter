from __future__ import annotations

import hashlib
import re
import time
from pathlib import Path

import docx
import pptx
import pymupdf

CHUNK_SIZE = 65536  # 64 KB


def compute_sha256(path: str | Path) -> str:
    """Compute SHA-256 hex digest by streaming the file in 64KB chunks."""
    file_path = Path(path)
    hasher = hashlib.sha256()
    with file_path.open("rb") as f:
        while True:
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


def extract_snippet(path: str | Path, max_chars: int) -> str:
    """Extract and normalize a text snippet from .pdf, .docx, or .pptx files.

    Returns "" on any error (e.g., corrupt or password-protected files).
    """
    file_path = Path(path)
    ext = file_path.suffix.lower()

    try:
        parts: list[str] = []

        if ext == ".pdf":
            with pymupdf.open(str(file_path)) as doc:
                for page_idx in range(min(3, len(doc))):
                    text = doc[page_idx].get_text("text")
                    if text:
                        parts.append(text)

        elif ext == ".docx":
            document = docx.Document(str(file_path))
            for para in document.paragraphs:
                if para.text:
                    parts.append(para.text)
            for table in document.tables:
                for row in table.rows:
                    for cell in row.cells:
                        if cell.text:
                            parts.append(cell.text)

        elif ext == ".pptx":
            presentation = pptx.Presentation(str(file_path))
            for slide in list(presentation.slides)[:5]:
                for shape in slide.shapes:
                    if shape.has_text_frame and shape.text_frame.text:
                        parts.append(shape.text_frame.text)
                    if shape.has_table:
                        for row in shape.table.rows:
                            for cell in row.cells:
                                if cell.text:
                                    parts.append(cell.text)

        joined = " ".join(parts)
        collapsed = re.sub(r"\s+", " ", joined).strip()
        return collapsed[:max_chars]

    except Exception:
        return ""


def parse_transit_name(filename: str | Path) -> tuple[str, int, str]:
    """Parse `<SafeChat>__<unix_ts>__<OriginalName>` on the first two `__`.

    If the name doesn't match, return `("Unknown", file_mtime, basename)`.
    """
    file_path = Path(filename)
    basename = file_path.name
    parts = basename.split("__", 2)

    if len(parts) == 3:
        chat_part, ts_part, original_name = parts
        if chat_part and original_name:
            try:
                ts_int = int(ts_part)
                if ts_int >= 0:
                    return chat_part, ts_int, original_name
            except ValueError:
                pass

    try:
        mtime = int(file_path.stat().st_mtime)
    except OSError:
        mtime = int(time.time())

    return "Unknown", mtime, basename
