import os
import re
import uuid
from types import SimpleNamespace

import chromadb
import pytest
from fastapi.testclient import TestClient

import main

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STORED_NAME = re.compile(r"^[0-9a-f]{32}\.pdf$")


def make_pdf(text):
    """Build a minimal one-page PDF whose page text is `text`."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = b"%PDF-1.4\n"
    offsets = []
    for number, obj in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % offset for offset in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return out


def multipart(filename, data, content_type="application/pdf"):
    """Hand-built multipart body so the filename reaches the server verbatim."""
    boundary = "studylens-test-boundary"
    body = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    return {
        "content": body,
        "headers": {"Content-Type": f"multipart/form-data; boundary={boundary}"},
    }


class FakeLLM:
    def __init__(self):
        self.prompts = []

    def generate_content(self, prompt):
        self.prompts.append(prompt)
        return SimpleNamespace(text="fake answer")


@pytest.fixture
def uploads(tmp_path, monkeypatch):
    # Nested so that "../../" from the upload dir still lands inside tmp_path
    upload_dir = tmp_path / "static" / "uploads"
    upload_dir.mkdir(parents=True)
    monkeypatch.setattr(main, "updir", str(upload_dir))
    return upload_dir


@pytest.fixture
def llm(monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr(main, "llm", fake)
    return fake


@pytest.fixture
def client(uploads, llm, monkeypatch):
    collection = chromadb.EphemeralClient().get_or_create_collection(
        name=f"test_{uuid.uuid4().hex}"
    )
    monkeypatch.setattr(main, "db_collection", collection)
    monkeypatch.setattr(main, "chat_history", [])
    monkeypatch.setattr(main, "rag_logs", [])
    return TestClient(main.app)


def test_path_traversal_filename_is_stored_under_uuid(client, uploads, tmp_path):
    response = client.post(
        "/upload", **multipart("../../evil.pdf", make_pdf("Traversal test document."))
    )

    assert not (tmp_path / "evil.pdf").exists()
    assert not (tmp_path / "static" / "evil.pdf").exists()
    assert not os.path.exists(os.path.join(REPO_ROOT, "evil.pdf"))

    assert response.status_code == 200
    body = response.json()
    assert body["display_name"] == "evil.pdf"

    saved = os.listdir(uploads)
    assert saved == [f"{body['doc_id']}.pdf"]
    assert STORED_NAME.match(saved[0])


def test_html_upload_is_rejected(client, uploads):
    response = client.post(
        "/upload",
        **multipart("page.html", b"<script>alert(1)</script>", "text/html"),
    )

    assert response.status_code == 400
    assert os.listdir(uploads) == []


def test_pdf_extension_with_non_pdf_content_is_rejected(client, uploads):
    response = client.post(
        "/upload", **multipart("notes.pdf", b"<html><script>alert(1)</script></html>")
    )

    assert response.status_code == 400
    assert os.listdir(uploads) == []


def test_unparseable_pdf_is_rejected_and_deleted(client, uploads):
    response = client.post(
        "/upload", **multipart("broken.pdf", b"%PDF-1.4\nnot really a pdf")
    )

    assert response.status_code == 400
    assert os.listdir(uploads) == []


def test_oversized_upload_is_rejected(client, uploads, monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 1024)

    response = client.post(
        "/upload", **multipart("big.pdf", b"%PDF-1.4\n" + b"0" * 4096)
    )

    assert response.status_code == 413
    assert os.listdir(uploads) == []


def test_oversized_body_is_rejected_before_handler(client, uploads, monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 1024)
    monkeypatch.setattr(main, "MULTIPART_OVERHEAD", 1024)

    response = client.post(
        "/upload", **multipart("big.pdf", b"%PDF-1.4\n" + b"0" * 8192)
    )

    assert response.status_code == 413
    assert response.json()["detail"] == "Request body too large"
    assert os.listdir(uploads) == []


def test_oversized_chunked_body_is_rejected(client, uploads, monkeypatch):
    monkeypatch.setattr(main, "MAX_UPLOAD_BYTES", 1024)
    monkeypatch.setattr(main, "MULTIPART_OVERHEAD", 1024)
    request = multipart("big.pdf", b"%PDF-1.4\n" + b"0" * 8192)
    body = request["content"]

    # A generator body is sent chunked, without a Content-Length header
    response = client.post(
        "/upload",
        content=(body[i:i + 1024] for i in range(0, len(body), 1024)),
        headers=request["headers"],
    )

    assert response.status_code == 413
    assert response.json()["detail"] == "Request body too large"
    assert os.listdir(uploads) == []


def test_same_display_name_stays_separate_by_doc_id(client, uploads):
    text_a = "Mitochondria are the powerhouse of the cell."
    text_b = "The French Revolution began in 1789."

    first = client.post("/upload", **multipart("same.pdf", make_pdf(text_a))).json()
    second = client.post("/upload", **multipart("same.pdf", make_pdf(text_b))).json()

    assert first["doc_id"] != second["doc_id"]
    assert first["display_name"] == second["display_name"] == "same.pdf"
    assert len(os.listdir(uploads)) == 2

    for doc, text in ((first, text_a), (second, text_b)):
        response = client.post("/ask", json={"query": text, "document": doc["doc_id"]})
        sources = response.json()["sources"]

        assert sources
        for source in sources:
            assert source["metadata"]["doc_id"] == doc["doc_id"]
            assert source["content"] == text


def test_upload_then_ask_returns_uuid_source_links(client, uploads, llm):
    text = "Photosynthesis converts light energy into chemical energy."

    upload = client.post("/upload", **multipart("biology.pdf", make_pdf(text)))
    assert upload.status_code == 200
    doc = upload.json()
    assert doc["chunks"] == 1

    response = client.post("/ask", json={"query": text, "document": doc["doc_id"]})

    assert response.status_code == 200
    body = response.json()
    assert body["answer"] == "fake answer"
    assert len(llm.prompts) == 1

    assert body["sources"]
    for source in body["sources"]:
        metadata = source["metadata"]
        assert metadata["source"] == "biology.pdf"
        assert metadata["stored_name"] == f"{doc['doc_id']}.pdf"
        assert metadata["page"] == 1
        assert (uploads / metadata["stored_name"]).is_file()
