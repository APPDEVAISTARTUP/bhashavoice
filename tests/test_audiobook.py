from io import BytesIO

import pytest
from docx import Document

from backend.audiobook import extract_document


def test_extract_txt_preserves_unicode_and_cleans_spacing():
    result = extract_document("\ufeffनमस्ते   दुनिया\n\n\nयह एक किताब है।".encode("utf-8"), "book.txt")
    assert result["text"] == "नमस्ते दुनिया\n\nयह एक किताब है।"
    assert result["characters"] == len(result["text"])


def test_extract_docx_paragraphs_and_tables():
    doc = Document()
    doc.add_paragraph("Chapter One")
    doc.add_paragraph("A story begins.")
    table = doc.add_table(rows=1, cols=2)
    table.rows[0].cells[0].text = "Name"
    table.rows[0].cells[1].text = "Value"
    out = BytesIO()
    doc.save(out)
    result = extract_document(out.getvalue(), "book.docx")
    assert "Chapter One" in result["text"]
    assert "Name | Value" in result["text"]


def test_reject_unsupported_and_empty_documents():
    with pytest.raises(ValueError, match="Supported formats"):
        extract_document(b"hello", "book.rtf")
    with pytest.raises(ValueError, match="empty"):
        extract_document(b"", "book.txt")


def test_reject_excessively_long_extracted_text():
    with pytest.raises(ValueError, match="30,000 characters"):
        extract_document(("x" * 30_001).encode("utf-8"), "book.txt")


def test_reject_oversized_documents():
    with pytest.raises(ValueError, match="25 MB"):
        extract_document(b"x" * (25 * 1024 * 1024 + 1), "book.txt")
