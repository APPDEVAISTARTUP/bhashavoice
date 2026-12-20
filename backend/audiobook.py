"""Safe text extraction helpers for the BhashaVoice audiobook maker."""
from io import BytesIO
from pathlib import Path
import re

MAX_DOCUMENT_BYTES = 25 * 1024 * 1024
MAX_EXTRACTED_CHARS = 300_000


def extract_document(data: bytes, filename: str) -> dict:
    """Extract readable text from TXT, PDF or DOCX without persisting document contents."""
    if not data:
        raise ValueError("The document is empty.")
    if len(data) > MAX_DOCUMENT_BYTES:
        raise ValueError("Documents can be at most 25 MB.")
    ext = Path(filename or "").suffix.lower()
    if ext == ".txt":
        text = data.decode("utf-8-sig", errors="replace")
    elif ext == ".pdf":
        from pypdf import PdfReader
        try:
            reader = PdfReader(BytesIO(data), strict=False)
            if reader.is_encrypted:
                try:
                    reader.decrypt("")
                except Exception as exc:
                    raise ValueError("This PDF is password-protected. Please upload an unlocked PDF.") from exc
            text = "\n\n".join((page.extract_text() or "") for page in reader.pages)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError("Could not read this PDF. Please check that it is a valid, text-based PDF.") from exc
    elif ext == ".docx":
        from docx import Document
        try:
            doc = Document(BytesIO(data))
            text = "\n".join(p.text for p in doc.paragraphs)
            for table in doc.tables:
                text += "\n" + "\n".join(" | ".join(cell.text for cell in row.cells) for row in table.rows)
        except Exception as exc:
            raise ValueError("Could not read this DOCX file. Please upload a valid Word document.") from exc
    else:
        raise ValueError("Supported formats: PDF, DOCX and TXT.")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if not text:
        raise ValueError("No selectable text was found. Scanned PDFs need OCR before they can be used.")
    if len(text) > MAX_EXTRACTED_CHARS:
        raise ValueError("This document is too long for the first audiobook version (maximum 300,000 characters).")
    return {"text": text, "characters": len(text), "filename": Path(filename).name}
