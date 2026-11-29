"""Source parsing / normalization.

Converts a raw source file into plain-ish text the extraction pipeline can
reason over. Formats degrade gracefully: unknown or binary formats yield an
empty string rather than raising, so a single bad file never breaks a batch.
"""

from __future__ import annotations

import html
import mimetypes
import re
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

TEXT_EXTS = {".md", ".markdown", ".txt", ".text", ".rst", ".org", ".csv", ".log"}
HTML_EXTS = {".html", ".htm"}
EPUB_EXTS = {".epub"}
DOCX_EXTS = {".docx"}
CODE_EXTS = {".py", ".js", ".ts", ".json", ".yaml", ".yml", ".toml", ".ini"}

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
_DOCX_HEADINGS = {"Title": 1, "Subtitle": 1,
                  "Heading1": 1, "Heading2": 2, "Heading3": 3,
                  "Heading4": 4, "Heading5": 5, "Heading6": 6}

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t]+")
_NL_RE = re.compile(r"\n{3,}")


def guess_mime(path: str | Path) -> str:
    mime, _ = mimetypes.guess_type(str(path))
    return mime or "application/octet-stream"


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def _strip_html(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    text = _TAG_RE.sub(" ", raw)
    return html.unescape(text)


def _extract_pdf(path: Path) -> str:
    try:  # optional dependency; keep the app functional without it
        from pypdf import PdfReader  # type: ignore
    except Exception:
        return ""
    try:
        reader = PdfReader(str(path))
        return "\n\n".join((page.extract_text() or "") for page in reader.pages)
    except Exception:
        return ""


def _extract_epub(path: Path) -> str:
    # An epub is a zip of XHTML documents; stdlib is enough for the common case.
    try:
        zf = zipfile.ZipFile(path)
    except Exception:
        return ""  # corrupt or not a zip at all
    parts = []
    with zf:
        # Sorted so reading order is stable across platforms and zip writers.
        for name in sorted(zf.namelist()):
            if not name.endswith((".xhtml", ".html", ".htm")):
                continue
            # TODO: honour the charset declared per document instead of utf-8
            try:
                raw = zf.read(name).decode("utf-8", errors="replace")
                parts.append(_strip_html(raw))
            except Exception:
                continue
    return "\n\n".join(parts)


def _docx_paragraph_text(p: ET.Element) -> str:
    """One ``w:p``: heading style becomes a Markdown prefix, runs are joined."""
    level = 0
    style = p.find(f"{_W}pPr/{_W}pStyle")
    if style is not None:
        level = _DOCX_HEADINGS.get(style.get(f"{_W}val", ""), 0)
    chunks = []
    for node in p.iter():
        if node.tag == f"{_W}t":
            chunks.append(node.text or "")
        elif node.tag == f"{_W}tab":
            chunks.append(" ")
        elif node.tag == f"{_W}br":
            chunks.append("\n")
    # Only w:t is collected, so field instructions (w:instrText) stay out.
    text = "".join(chunks).strip()
    if not text:
        return ""
    return ("#" * level + " " + text) if level else text


def _walk_docx(node: ET.Element, out: list[str]) -> None:
    """Walk a document body: paragraphs, then tables, then wrapper elements."""
    for child in node:
        if child.tag == f"{_W}p":
            text = _docx_paragraph_text(child)
            if text:
                out.append(text)
        elif child.tag == f"{_W}tbl":
            rows = []
            for tr in child.findall(f"{_W}tr"):
                cells = []
                for tc in tr.findall(f"{_W}tc"):
                    cell: list[str] = []
                    _walk_docx(tc, cell)
                    cells.append(" ".join(cell))
                if any(cells):
                    rows.append(" | ".join(cells))
            if rows:
                out.append("\n".join(rows))
        else:
            # w:sdt and friends wrap paragraphs of their own.
            _walk_docx(child, out)


def _extract_docx(path: Path) -> str:
    # A .docx is a zip of XML parts; stdlib is enough for the common case.
    try:
        with zipfile.ZipFile(path) as zf:
            raw = zf.read("word/document.xml")
    except Exception:
        # Corrupt, not a zip at all (an encrypted .docx is an OLE file), or
        # not a Word package: same graceful "" as the PDF path.
        return ""
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return ""
    body = root.find(f"{_W}body")
    parts: list[str] = []
    _walk_docx(body if body is not None else root, parts)
    return "\n\n".join(parts)


def normalize(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _WS_RE.sub(" ", text)
    text = _NL_RE.sub("\n\n", text)
    return text.strip()


def parse(path: str | Path) -> str:
    """Return normalized text content for a source file."""
    p = Path(path)
    ext = p.suffix.lower()
    if ext in TEXT_EXTS or ext in CODE_EXTS:
        return normalize(_read_text(p))
    if ext in HTML_EXTS:
        return normalize(_strip_html(_read_text(p)))
    if ext == ".pdf":
        return normalize(_extract_pdf(p))
    if ext in EPUB_EXTS:
        return normalize(_extract_epub(p))
    if ext in DOCX_EXTS:
        return normalize(_extract_docx(p))
    # Fall back to a best-effort text read for unknown extensions.
    try:
        return normalize(_read_text(p))
    except Exception:
        return ""


def derive_title(path: str | Path, text: str) -> str:
    """Prefer a Markdown H1 / first non-empty line, else the file stem."""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            return line.lstrip("#").strip()[:120] or Path(path).stem
        if line:
            return line[:120]
    return Path(path).stem
