# Document extraction: formats, measurements and limits

> **Status: validated on synthetic documents only.** No real vendor evidence has been used. The corpus in issue #10 that is legally approved
> and redacted (real SOC 2, ISO, financial, penetration-test, DPA, insurance and contract documents) **does not exist yet**. Do not rely on
> extraction for real decisions until it does and these measurements have been repeated on it.

## Formats

PDF (text layer, or scanned with OCR), DOCX, HTML, TXT, Markdown, CSV. Encrypted PDFs with a password, corrupt files and macro DOCX are refused.

## Languages

| Setting | Meaning | Default |
|---|---|---|
| `OCR_LANGS` | tesseract packs used for scans (`eng+deu`); each must be installed (image build argument `OCR_LANG_PACKS`) | `eng` |
| `ANALYSIS_LANGS` | languages whose extraction may be analysed without review | `en` |

A configured but missing pack gives `UNSUPPORTED_PARSER`. Detection uses common words and scripts (en, de, fr, es, it, pt, nl, plus non-Latin
scripts); short or mixed pages can be misjudged. Adding a language to `ANALYSIS_LANGS` only removes the review step: the deterministic rules
and prompts are written for English and have not been validated for other languages.

## What is measured

`make evals-documents` builds `tools/doccorpus.py` and checks `evals/thresholds_documents.yaml`; CI runs it with OCR required (`eng`, `deu`,
`fra`) and uploads `documents_report.json` with per-document, per-page results.

| Metric | Definition |
|---|---|
| completeness | share of labelled words recovered, per page |
| reading order | share of consecutive labelled lines extracted in order |
| quote location | share of labelled passages found on the correct page |
| table rows | share of labelled table rows kept on one line |
| OCR confidence | tesseract mean word confidence |
| routing | each document ends in its labelled status |
| classification | detected document type matches the label |

The corpus covers SOC 2 Type I and II, ISO certificate, financial statement with table and footnotes, penetration-test summary (two columns),
DPA, insurance table, contract, rotated pages, ambiguous layout, German and French, truncated, garbage and encrypted files, and clean,
degraded, upside-down and non-English scans.

## Parser limitations

* Column detection handles side-by-side running text (up to three levels). Narrow columns can be mistaken for a table or flagged ambiguous;
  complex magazine layouts, text boxes and sidebars are untested.
* Tables are kept line by line from the text layer. Merged cells, multi-line cells and tables spanning pages are untested; scanned tables are
  not reconstructed.
* Footnotes stay at the foot of their page and are not linked to their markers.
* Rotated text pages are corrected only when caused by the page rotation setting. Rotated scans are not deskewed.
* Handwriting, stamps, signatures, charts and images of text on pages that also have a text layer are not read.
* A confident but wrong OCR reading is possible; confidence is not accuracy.
* Page and quote positions are page-level only.

## Retention and evidence

The original bytes are kept (DOCUMENTS.md). Each PDF page records SHA-256 of its extracted text, and of the OCR raster for scanned pages. Images
of up to 10 unreliable pages per file are stored for review and deleted with the document.

## Before production

1. Assemble the approved, redacted corpus with owner sign-off, labelled per page.
2. Add it to a restricted evaluation run using the same metrics; set thresholds with the risk owner.
3. Review every routing miss, especially documents accepted that should have been reviewed.
