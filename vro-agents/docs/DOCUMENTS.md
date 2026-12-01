# Evidence documents

## Lifecycle

`upload → admission checks → stored (PENDING) → scan and parse → ACCEPTED | NEEDS_REVIEW | REJECTED | UNSUPPORTED_PARSER | QUARANTINED | FAILED`,
and later `DELETED`.

| Step | Where | Rules |
|---|---|---|
| Admission | upload request | file name without paths or control characters; extensions `.pdf .docx .txt .md .csv .html .htm`; content must match the extension; not empty, not above `MAX_UPLOAD_BYTES`; no executables, no macro or embedded-object DOCX, no corrupt DOCX. Refusals are audited and nothing is stored |
| Storage | same transaction | bytes in `document_blobs` (1 MB chunks) under a random server-side key; SHA-256, size, uploader and time on `documents`; the processing job is queued atomically |
| Processing | worker (`document` job; the request itself in inline mode) | checksum re-verified, malware scan, sandboxed parsing, injection checks. Committed exactly once |

* **Malware:** `VRO_MALWARE_SCANNER` is a command given the file path: exit 0 clean, 1 infected, anything else "no answer" (retried, then
  `FAILED`; never treated as clean). `none` disables it and is an explicit decision production requires you to make. Only the EICAR test
  signature is detected without a scanner. The shipped image contains no scanner.
* **Active content:** PDFs with JavaScript, launch or submit actions, XFA forms, rich media or embedded files are `QUARANTINED`.
* **Failures:** parser timeouts, crashes, memory limits and storage errors are retried by the queue, then `FAILED`. Uploading the same bytes
  again restarts a failed file.
* **Limits:** `JOB_DOCUMENT_CONCURRENCY` parser jobs per worker process.
* **Streaming:** the API receives the body in chunks and stops at 40 MB, then holds the file in memory while storing it.

## Unreliable extraction

A file is `NEEDS_REVIEW` instead of `ACCEPTED` when a page could not be read, OCR mean confidence is below 70 or fewer than 5 words on a
scanned page, the layout is ambiguous, text stays rotated, or a page is in a language outside `ANALYSIS_LANGS` (or none can be determined).
Its text is not analysed, so nothing is concluded for or against the vendor, and analysis of the case waits. A reviewer (`document_review`:
analyst, senior analyst, infosec, legal; not the requester) compares the file or stored page images and chooses `ACCEPT` (used as it is; low
OCR quality still raises DOC-002 and no "clause absent" claim is made from it) or `REJECT` (ask for a better copy). Details and limits:
[DOCUMENT_VALIDATION.md](DOCUMENT_VALIDATION.md).

## Effect on the workflow

* Analysis waits while any file of the vendor is `PENDING` or `NEEDS_REVIEW`; agents read only `ACCEPTED`, current documents.
* A case without required evidence waits in `DUE_DILIGENCE` until it arrives or an analyst chooses to proceed with documented gaps.
* **G3 approval** is refused while files are pending or awaiting review.
* **G4 (final approval)** is refused (`E_EVIDENCE`) while any file is pending, any unusable file has no accepted replacement, or a required
  document type is missing, unless waived.
* **GX (emergency, at most 30 days)** may precede missing evidence, never pending, unreviewed or unusable files.
* **Waivers** (`evidence_waive`: senior analyst, senior risk, committee; not the requester) name one document type or one unusable file, need
  a rationale of 15+ characters, may expire, and are audited. Proceeding with gaps is not a waiver.

## Access, retention and deletion

* Tenant-isolated like all case data (row-level security covers the bytes).
* Page text: anyone who may view the case. Original bytes: `document_download`, audited, never for unscanned or quarantined files.
* Retention: `VRO_DOC_RETENTION_DAYS` (default 2555, about 7 years; set it from your records policy) after every case of the vendor is
  rejected or closed. The sweep then deletes the content. Evidence of live cases is retained.
* Manual deletion (`document_delete`: admin, with rationale): unusable files any time; accepted evidence only when no case is live. There is no
  legal-hold flag: raise the retention period or do not delete while a hold applies.
* Deletion removes bytes, extracted text, search chunks and stored quotations. The record, checksum and audit events remain. Claim statements
  derived from the file remain in the ledger, and database backups keep copies until they expire.

## Upgrading

Documents uploaded by earlier versions have no stored original (only extracted text): upload them again if you need the bytes.
