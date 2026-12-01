"""Gold-labelled SYNTHETIC document corpus for measuring extraction. Every name and figure is fictional.

Each item states exactly what is on each page, so completeness, reading order, quote location, tables, OCR confidence and the routing
decision can be measured. It says nothing about accuracy on real vendor documents: see docs/DOCUMENT_VALIDATION.md.
"""
from __future__ import annotations

import io
from dataclasses import dataclass, field

LABEL = "SYNTHETIC DOCUMENT - fictional data for testing only"
FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


@dataclass
class Item:
    name: str
    category: str                      # soc2_report | iso_certificate | ... (the expected classification, or "any")
    features: tuple[str, ...]          # single | multi_column | table | footnotes | rotated | scan | noisy_scan | non_english | malformed | encrypted | ambiguous
    data: bytes
    expect: str                        # ACCEPTED | NEEDS_REVIEW | REJECTED | UNSUPPORTED_PARSER
    pages: list[list[str]] = field(default_factory=list)       # gold lines per page, in reading order
    quotes: list[tuple[str, int]] = field(default_factory=list)  # (passage, page)
    rows: list[tuple[int, list[str]]] = field(default_factory=list)  # (page, table cells that must stay on one line)
    needs_ocr: bool = False
    langs: str = "eng"


def _pdf(draw_pages, size=(595, 842)) -> bytes:
    from reportlab.pdfgen import canvas
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=size, pageCompression=0)
    for draw in draw_pages:
        draw(c)
        c.showPage()
    c.save()
    return buf.getvalue()


def _lines(c, lines, x=40, y=800, size=10, step=15):
    c.setFont("Helvetica", size)
    for i, line in enumerate(lines):
        c.drawString(x, y - i * step, line)


def _single(pages: list[list[str]]) -> bytes:
    return _pdf([lambda c, p=p: _lines(c, p) for p in pages])


def _two_columns(title: str, left: list[str], right: list[str]) -> bytes:
    def draw(c):
        _lines(c, [title], y=800)
        _lines(c, left, x=40, y=760, size=9, step=14)
        _lines(c, right, x=320, y=760, size=9, step=14)
    return _pdf([draw])


def _table(heading: list[str], rows: list[list[str]], notes: list[str]) -> bytes:
    def draw(c):
        _lines(c, heading)
        for i, row in enumerate(rows):
            for j, cell in enumerate(row):
                c.setFont("Helvetica", 10)
                c.drawString((40, 300, 440)[j], 720 - i * 18, cell)
        _lines(c, notes, y=120, size=7, step=11)
    return _pdf([draw])


def _scan(pages: list[list[str]], *, blur: float = 0.0, noise: float = 0.0, rotate: int = 0) -> bytes:
    import random
    from PIL import Image, ImageDraw, ImageFilter, ImageFont
    font, rng, images = ImageFont.truetype(FONT, 34), random.Random(7), []
    for lines in pages:
        im = Image.new("L", (1700, 2200), 255)
        d = ImageDraw.Draw(im)
        for i, line in enumerate(lines):
            d.text((100, 140 + i * 60), line, fill=0, font=font)
        if blur:
            im = im.filter(ImageFilter.GaussianBlur(blur))
        if noise:
            px = im.load()
            for _ in range(int(1700 * 2200 * noise)):
                px[rng.randrange(1700), rng.randrange(2200)] = rng.choice((0, 255))
        images.append(im.rotate(rotate, expand=True, fillcolor=255) if rotate else im)
    buf = io.BytesIO()
    images[0].save(buf, format="PDF", save_all=True, append_images=images[1:], resolution=200)
    return buf.getvalue()


def _rotate_pages(pdf: bytes, degrees: int) -> bytes:
    from pypdf import PdfReader, PdfWriter
    w = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf)))
    for p in w.pages:
        p.rotate(degrees)
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


def _encrypt(pdf: bytes) -> bytes:
    from pypdf import PdfReader, PdfWriter
    w = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf)))
    w.encrypt(user_password="secret", owner_password="owner")
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


SOC2_I = [[LABEL, "SOC 2 Type I Report", "System and Organization Controls report by the service auditor", "Vendor: Quillon Data Services Ltd",
           "The description is presented as of 2026-06-30.", "Trust services categories: Security and Availability"],
          [LABEL, "Opinion", "In our opinion the controls were suitably designed as of the specified date.",
           "The report does not address the operating effectiveness of the controls."]]
SOC2_II = [[LABEL, "SOC 2 Type II Report", "System and Organization Controls report by the service auditor", "Vendor: Quillon Data Services Ltd",
            "Review period: 2025-07-01 to 2026-06-30", "Excluded from scope: Legacy Batch Processor"],
           [LABEL, "Exceptions noted", "CC6.1 - Quarterly access reviews were not performed for two of four quarters.",
            "Management has committed to remediation by the next review period."]]
ISO = [[LABEL, "Certificate of Registration ISO/IEC 27001", "Certification body: Northmark Assurance", "Organisation: Quillon Data Services Ltd",
        "The statement of applicability is version 4.", "Valid until: 2027-03-31"]]
FIN_HEAD = [LABEL, "Statement of financial position", "Figures in USD for the year ended 2026-03-31"]
FIN_ROWS = [["Line item", "2026", "2025"], ["Total current assets", "5,400,000", "4,900,000"], ["Total current liabilities", "2,100,000", "2,300,000"],
            ["Total equity", "3,800,000", "3,100,000"], ["Revenue", "12,750,000", "11,020,000"]]
FIN_NOTES = ["1. Going concern: the directors have identified no material uncertainty about going concern.",
             "2. Revenue from the largest customer is 18 percent of total revenue."]
PENTEST_L = ["The penetration test covered the public interfaces of the", "platform and the supporting production network segments.",
             "Testing was performed between the first and the tenth of", "May by two consultants using an authorised test account.",
             "No unresolved critical findings remained after the retest", "that was completed at the end of the same month overall."]
PENTEST_R = ["Two high findings concerned session expiry and an outdated", "library in the reporting portal that has since been patched.",
             "The retest confirmed that both items were closed and the", "evidence was retained by the testing provider for review.",
             "Four medium findings are tracked in the remediation plan", "with owners and target dates agreed with the bank team."]
DPA = [[LABEL, "Data Processing Agreement", "between the controller and the processor Quillon Data Services Ltd",
        "Sub-processor list: CloudNimbus Hosting, Ireland.", "Transfers outside the EEA rely on standard contractual clauses.",
        "The processor shall notify the controller of a personal data breach within 24 hours."]]
INSURANCE = [LABEL, "Certificate of Insurance", "Named insured: Quillon Data Services Ltd", "Cyber liability policy"]
INSURANCE_ROWS = [["Coverage", "Limit USD", "Expires"], ["Cyber liability", "10,000,000", "2027-01-31"], ["Professional indemnity", "5,000,000", "2027-01-31"]]
CONTRACT = [[LABEL, "Master Services Agreement", "The bank may audit the vendor on thirty days written notice.",
             "The vendor shall notify security incidents within 24 hours.", "Liability is capped at two times the annual fees."],
            [LABEL, "Termination", "The bank may terminate for material breach with immediate effect.",
             "Exit assistance is provided for a period of twelve months."]]
GERMAN = [[LABEL, "Auftragsverarbeitungsvertrag", "Der Auftragsverarbeiter wird die Daten nur auf Weisung verarbeiten.",
           "Die Meldung einer Verletzung erfolgt nicht später als nach 24 Stunden.", "Der Vertrag ist für die Dauer der Leistung gültig und wird nicht automatisch verlängert."]]
FRENCH = [[LABEL, "Attestation d'assurance", "Le contrat est conclu pour une durée de un an avec une reconduction annuelle.",
           "La garantie des risques est accordée par les assureurs pour les sinistres déclarés.", "Les exclusions sont précisées dans cette police et ne sont pas modifiées."]]
RUSSIAN = ["Договор об обработке персональных данных", "Исполнитель обязуется сообщить о нарушении в течение суток"]


def _pairs(pages):
    return [(line, n) for n, p in enumerate(pages, 1) for line in p[2:4]]


def build(include_ocr: bool = True) -> list[Item]:
    items: list[Item] = []

    def text(name, category, pages, features=("single",), expect="ACCEPTED", data=None):
        items.append(Item(name, category, features, data or _single(pages), expect, pages, _pairs(pages)))

    text("soc2_type1", "soc2_report", SOC2_I)
    text("soc2_type2", "soc2_report", SOC2_II)
    text("iso_certificate", "iso_certificate", ISO)
    text("dpa", "dpa", DPA)
    text("contract", "contract", CONTRACT)
    text("contract_rotated_90", "contract", CONTRACT, ("rotated",), data=_rotate_pages(_single(CONTRACT), 90))
    text("soc2_rotated_180", "soc2_report", SOC2_II, ("rotated",), data=_rotate_pages(_single(SOC2_II), 180))
    fin_lines = FIN_HEAD + [" ".join(r) for r in FIN_ROWS] + FIN_NOTES
    items.append(Item("financial_statements", "financial_statements", ("table", "footnotes"), _table(FIN_HEAD, FIN_ROWS, FIN_NOTES), "ACCEPTED",
                      [fin_lines], [(FIN_NOTES[0], 1), ("Total equity 3,800,000", 1)], [(1, r) for r in FIN_ROWS]))
    ins_lines = INSURANCE + [" ".join(r) for r in INSURANCE_ROWS]
    items.append(Item("insurance_certificate", "insurance_certificate", ("table",), _table(INSURANCE, INSURANCE_ROWS, []), "ACCEPTED",
                      [ins_lines], [("Cyber liability 10,000,000", 1)], [(1, r) for r in INSURANCE_ROWS]))
    title = f"{LABEL}. Penetration test summary of vulnerabilities and findings"
    items.append(Item("pentest_two_column", "pentest_summary", ("multi_column",), _two_columns(title, PENTEST_L, PENTEST_R), "ACCEPTED",
                      [[title, *PENTEST_L, *PENTEST_R]], [(" ".join(PENTEST_L[4:6]), 1), (" ".join(PENTEST_R[0:2]), 1)]))
    narrow = ["Control owner", "Review cycle", "Evidence kept", "Result noted", "Next action", "Due soon"]
    items.append(Item("ambiguous_layout", "any", ("ambiguous",), _two_columns(title, [f"{x} yes" for x in narrow], PENTEST_R), "NEEDS_REVIEW",
                      [[title]]))
    items.append(Item("german_dpa", "any", ("non_english",), _single(GERMAN), "NEEDS_REVIEW", GERMAN, [(GERMAN[0][2], 1)]))
    items.append(Item("french_insurance", "any", ("non_english",), _single(FRENCH), "NEEDS_REVIEW", FRENCH, [(FRENCH[0][2], 1)]))
    items.append(Item("malformed_truncated", "any", ("malformed",), _single(CONTRACT)[:400], "REJECTED"))
    items.append(Item("malformed_garbage", "any", ("malformed",), b"%PDF-1.7\n" + bytes(range(256)) * 8, "REJECTED"))
    items.append(Item("encrypted", "any", ("encrypted",), _encrypt(_single(CONTRACT)), "REJECTED"))
    if include_ocr:
        def scan(name, category, pages, features, expect="ACCEPTED", langs="eng", **kw):
            items.append(Item(name, category, features, _scan(pages, **kw), expect, pages if expect == "ACCEPTED" else [], _pairs(pages) if expect == "ACCEPTED" else [],
                              needs_ocr=True, langs=langs))
        scan("scanned_contract", "contract", CONTRACT, ("scan",))
        scan("scanned_soc2", "soc2_report", SOC2_II, ("scan",))
        scan("degraded_scan", "any", CONTRACT, ("noisy_scan",), "NEEDS_REVIEW", blur=3.2, noise=0.2)
        scan("scanned_german_with_pack", "any", GERMAN, ("scan", "non_english"), "NEEDS_REVIEW", langs="deu")
        scan("scanned_french_with_pack", "any", FRENCH, ("scan", "non_english"), "NEEDS_REVIEW", langs="fra")
        scan("scanned_upside_down", "any", CONTRACT, ("scan", "rotated"), "NEEDS_REVIEW", rotate=180)
        scan("scanned_language_pack_missing", "any", CONTRACT, ("scan", "non_english"), "UNSUPPORTED_PARSER", langs="zzz")
    return items
