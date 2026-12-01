"""Uploaded evidence: admission checks, malware scanning and byte storage (docs/DOCUMENTS.md).

Admission runs in the upload request and is cheap. Parsing happens later (a queued job in queue mode). The original bytes are stored in the
application database in chunks, under a server-generated key, so they share its tenant isolation, transactions and backups.
"""
from __future__ import annotations

import io
import re
import shlex
import subprocess
import tempfile
import uuid
import zipfile

from .util import sha256_bytes

CHUNK = 1 << 20
EXTENSIONS = {".pdf": "pdf", ".docx": "docx", ".txt": "text", ".md": "text", ".csv": "text", ".html": "text", ".htm": "text"}
# states of documents.quarantine_status
PENDING, ACCEPTED = "PENDING", "ACCEPTED"
NEEDS_REVIEW = "NEEDS_REVIEW"                                              # extracted, but a person must confirm it can be relied on
UNSETTLED = (PENDING, NEEDS_REVIEW)                                         # analysis waits for these
UNUSABLE = ("REJECTED", "UNSUPPORTED_PARSER", "QUARANTINED", "FAILED")       # block approval until replaced or waived
DELETED = "DELETED"
BLOCKING_ACTIVE = {"pdf_javascript", "pdf_launch_action", "pdf_submit_form", "pdf_import_data", "pdf_rich_media", "pdf_embedded_file",
                   "pdf_xfa_form", "pdf_active_content"}
EICAR = b"X5O!P%@AP[4\\PZX54(P^)7CC)7}$EICAR-STANDARD-ANTIVIRUS-TEST-FILE!$H+H*"
EXECUTABLE_MAGIC = (b"MZ", b"\x7fELF", b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe")
MAX_UNZIPPED = 200_000_000


class StorageError(Exception):
    pass


class ScanError(Exception):
    """The scanner could not give an answer. Never treated as clean."""


def admission_problem(data: bytes, filename: str, max_bytes: int) -> str | None:
    """Why an upload must be refused outright, or None."""
    if (not filename or len(filename) > 200 or filename.startswith(".") or "/" in filename or "\\" in filename
            or re.search(r"[\x00-\x1f\x7f]", filename)):
        return "unsafe file name (no paths, leading dots or control characters)"
    ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    kind = EXTENSIONS.get(ext)
    if not kind:
        return f"unsupported file type '{ext or 'none'}' (allowed: {', '.join(sorted(EXTENSIONS))})"
    if not data:
        return "the file is empty"
    if len(data) > max_bytes:
        return f"file exceeds {max_bytes} bytes"
    if data.startswith(EXECUTABLE_MAGIC):
        return "executable content is not accepted"
    if kind == "pdf":
        return None if data.startswith(b"%PDF-") else "content does not match the .pdf extension"
    if kind == "docx":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                names = z.namelist()
                if "word/document.xml" not in names:
                    return "content does not match the .docx extension"
                if any(n.lower().endswith("vbaproject.bin") or "/activex/" in n.lower() or "/embeddings/" in n.lower() for n in names):
                    return "documents with macros or embedded objects are not accepted"
                if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED:
                    return "the document expands to an implausible size"
                if z.testzip() is not None:
                    return "the document is corrupted"
        except (zipfile.BadZipFile, RuntimeError, OSError, EOFError, ValueError, zipfile.LargeZipFile):
            return "the document is corrupted or not a .docx file"
        return None
    if data.startswith((b"%PDF-", b"PK\x03\x04")) or b"\x00" in data:
        return "binary content does not match a text extension"
    return None


def scan(data: bytes, command: str, timeout: float = 120) -> str | None:
    """Return a finding if the file is malicious. `command` is an external scanner (exit 0 clean, 1 infected) or "" / "none".
    The EICAR test signature is always detected so the quarantine path can be exercised."""
    if EICAR in data:
        return "malware test signature (EICAR)"
    if not command or command.strip().lower() == "none":
        return None
    with tempfile.NamedTemporaryFile(prefix="vro-scan-") as f:
        f.write(data)
        f.flush()
        try:
            p = subprocess.run([*shlex.split(command), f.name], capture_output=True, timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ScanError(f"malware scanner unavailable: {type(e).__name__}") from e
    if p.returncode == 0:
        return None
    if p.returncode == 1:
        return "the malware scanner flagged this file"
    raise ScanError(f"malware scanner failed with exit code {p.returncode}")


class BlobStore:
    """Chunked bytes in the database. Swap this class for an object store if volume requires it."""

    def __init__(self, store):
        self.store = store

    def put(self, tenant_id: str, data: bytes) -> str:
        key = "blob_" + uuid.uuid4().hex                       # never derived from anything the uploader supplied
        try:
            with self.store.tx():
                view = memoryview(data)
                for seq, start in enumerate(range(0, len(data), CHUNK)):
                    self.store.insert("document_blobs", {"storage_key": key, "seq": seq, "tenant_id": tenant_id, "data": bytes(view[start:start + CHUNK])})
        except Exception as e:  # noqa: BLE001
            raise StorageError(f"could not store the file: {type(e).__name__}") from e
        return key

    def get(self, tenant_id: str, key: str, sha256: str) -> bytes:
        rows = self.store.query("SELECT seq, data FROM document_blobs WHERE storage_key=? AND tenant_id=? ORDER BY seq", (key, tenant_id))
        data = b"".join(bytes(r["data"]) for r in rows)
        if not rows or sha256_bytes(data) != sha256:
            raise StorageError("stored file is missing or does not match its checksum")
        return data

    def delete(self, tenant_id: str, key: str) -> None:
        self.store.execute("DELETE FROM document_blobs WHERE storage_key=? AND tenant_id=?", (key, tenant_id))
