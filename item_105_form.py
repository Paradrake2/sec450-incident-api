"""Editable disclosure fields, with plain-text and PDF renderers."""

from io import BytesIO
from typing import Annotated
from xml.sax.saxutils import escape

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle
from reportlab.platypus import KeepTogether, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle


FORM_SOURCE = "https://www.sec.gov/files/form8-k.pdf"
DRAFT_LABEL = "DRAFT FOR BUSINESS AND LEGAL REVIEW"
ITEM_CAPTION = "Item 1.05 Material Cybersecurity Incidents."
SIGNATURE_STATEMENT = (
    "Under the Securities Exchange Act of 1934, the registrant has duly caused this report "
    "to be signed on its behalf by the undersigned hereunto duly authorized."
)

COVER_FIELDS = (
    ("reportDate", "Date of Report (Date of earliest event reported)"),
    ("registrantName", "Exact name of registrant as specified in its charter"),
    ("incorporation", "State or other jurisdiction of incorporation"),
    ("commissionFileNumber", "Commission File Number"),
    ("employerId", "IRS Employer Identification No."),
    ("executiveAddress", "Address of principal executive offices"),
    ("zipCode", "Zip Code"),
    ("phone", "Registrant’s telephone number, including area code"),
    ("formerNameOrAddress", "Former name or former address, if changed since last report"),
)
FILING_BOXES = (
    ("writtenCommunications", "Written communications pursuant to Securities Act Rule 425 (17 CFR 230.425)"),
    ("solicitingMaterial", "Soliciting material pursuant to Exchange Act Rule 14a-12 (17 CFR 240.14a-12)"),
    ("preCommencementTender", "Pre-commencement communications pursuant to Exchange Act Rule 14d-2(b) (17 CFR 240.14d-2(b))"),
    ("preCommencementIssuerTender", "Pre-commencement communications pursuant to Exchange Act Rule 13e-4(c) (17 CFR 240.13e-4(c))"),
)
GROWTH_COMPANY_BOXES = (
    ("emergingGrowthCompany", "Emerging growth company"),
    ("extendedTransitionOptOut", "Election to forgo the extended accounting transition period"),
)
SECURITIES_FIELDS = (
    ("classTitle", "Title of each class"),
    ("tradingSymbol", "Trading Symbol(s)"),
    ("exchange", "Name of each exchange on which registered"),
)
SIGNATURE_FIELDS = (
    ("registrant", "Registrant"),
    ("date", "Date"),
    ("by", "Signature"),
    ("name", "Name"),
    ("title", "Title"),
)
SECTIONS = (
    ("nature", "Nature", "the material aspects of the incident’s nature"),
    ("scope", "Scope", "the material scope of the incident"),
    ("timing", "Timing", "the material aspects of the incident’s timing"),
    ("impact", "Material or reasonably likely material impact",
     "material impact, including any reasonably likely impact on financial condition and results of operations"),
)


def _valid_form_text(value):
    if any(ord(char) < 32 and char not in "\t\r\n" for char in value):
        raise ValueError("Form values cannot contain control characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("Form values must contain valid Unicode text") from None
    return value


def _one_line(value):
    if any(char in value for char in "\r\n\t"):
        raise ValueError("Enter a single line")
    return _valid_form_text(value)


Line = Annotated[str, Field(max_length=200), AfterValidator(_one_line)]
Narrative = Annotated[str, Field(max_length=12_000), AfterValidator(_valid_form_text)]


class _FormSection(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class SecuritiesRow(_FormSection):
    classTitle: Line = ""
    tradingSymbol: Line = ""
    exchange: Line = ""


class Form8KCover(_FormSection):
    reportDate: Line = ""
    registrantName: Line = ""
    incorporation: Line = ""
    commissionFileNumber: Line = ""
    employerId: Line = ""
    executiveAddress: Line = ""
    zipCode: Line = ""
    phone: Line = ""
    formerNameOrAddress: Line = ""
    writtenCommunications: bool = False
    solicitingMaterial: bool = False
    preCommencementTender: bool = False
    preCommencementIssuerTender: bool = False
    emergingGrowthCompany: bool = False
    extendedTransitionOptOut: bool = False
    securities: list[SecuritiesRow] = Field(default_factory=list, max_length=12)


class Item105(_FormSection):
    nature: Narrative = ""
    scope: Narrative = ""
    timing: Narrative = ""
    impact: Narrative = ""


class Form8KSignature(_FormSection):
    date: Line = ""
    registrant: Line = ""
    by: Line = ""
    name: Line = ""
    title: Line = ""


class Form8KDocument(_FormSection):
    cover: Form8KCover = Field(default_factory=Form8KCover)
    item105: Item105 = Field(default_factory=Item105)
    signature: Form8KSignature = Field(default_factory=Form8KSignature)


def initial_document(source_material: dict | None = None, *, report_date: str = "") -> Form8KDocument:
    """Create a draft from validated prose and the application-supplied report date."""
    source_material = source_material or {}
    section_text = {
        key: "\n\n".join(" ".join(finding["text"].split()) for finding in source_material.get(key, []))
        for key, _, _ in SECTIONS
    }
    return Form8KDocument(cover=Form8KCover(reportDate=report_date), item105=Item105(**section_text))


def _section_value(document, name, missing):
    return getattr(document.item105, name).strip() or (
        f"[Confirm {missing}. State any information that remains undetermined or unavailable.]"
    )


def render_item_105(document: Form8KDocument) -> str:
    """Keep the four-field disclosure API’s legacy text representation available."""
    cover_fields = [f"{label}: {getattr(document.cover, name) or '[Complete]'}" for name, label in COVER_FIELDS]
    boxes = [
        f"[{'x' if getattr(document.cover, name) else ' '}] {label}"
        for name, label in (*FILING_BOXES, *GROWTH_COMPANY_BOXES)
    ]
    securities = [" | ".join(label for _, label in SECURITIES_FIELDS)]
    securities.extend(
        " | ".join(getattr(row, name) for name, _ in SECURITIES_FIELDS)
        for row in (document.cover.securities or [SecuritiesRow()])
    )
    section_text = [f"{label}\n{_section_value(document, name, missing)}" for name, label, missing in SECTIONS]
    signature = [
        f"{label}: {getattr(document.signature, name) or '[Complete]'}"
        for name, label in SIGNATURE_FIELDS
    ]
    return "\n".join([
        DRAFT_LABEL, "", "UNITED STATES", "SECURITIES AND EXCHANGE COMMISSION",
        "Washington, D.C. 20549", "", "FORM 8-K", "CURRENT REPORT", "",
        *cover_fields, "", *boxes, "", "Securities registered pursuant to Section 12(b)", *securities,
        "", ITEM_CAPTION, "", "\n\n".join(section_text), "", "SIGNATURES", SIGNATURE_STATEMENT,
        *signature, "",
    ])


# The published Form 8-K is a preparation guide. Its cover hierarchy and field
# order are reproduced here, with only the applicable Item and signature block.
BODY = ParagraphStyle("Form 8-K body", fontName="Times-Roman", fontSize=11, leading=14, spaceAfter=9)
CENTER = ParagraphStyle("Form 8-K centered", parent=BODY, alignment=TA_CENTER, spaceAfter=2)
AGENCY = ParagraphStyle("Form 8-K agency", parent=CENTER, fontName="Times-Bold", fontSize=13, leading=15)
FORM_TITLE = ParagraphStyle("Form 8-K title", parent=CENTER, fontName="Times-Bold", fontSize=16, leading=20)
SUBTITLE = ParagraphStyle("Form 8-K subtitle", parent=CENTER, fontName="Times-Bold", fontSize=13, leading=16)
FIELD_VALUE = ParagraphStyle("Form 8-K field", parent=CENTER, leading=13, spaceAfter=1)
FIELD_LABEL = ParagraphStyle("Form 8-K label", parent=CENTER, fontSize=9, leading=11)
LABEL = ParagraphStyle("Form 8-K label left", parent=FIELD_LABEL, alignment=0)
CHECKBOX = ParagraphStyle("Form 8-K checkbox", parent=BODY, fontSize=10, leading=12, spaceAfter=5)
CAPTION = ParagraphStyle("Form 8-K caption", parent=BODY, fontName="Times-Bold", fontSize=12, leading=15,
                         keepWithNext=True, spaceAfter=10)


def _paragraph(value, style):
    # User-controlled values are plain text, never ReportLab’s XML-like markup.
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    return Paragraph(escape(normalized).replace("\n", "<br/>") or "&#160;", style)


def _field_table(fields, values, widths):
    display = [[_paragraph(getattr(values, key), FIELD_VALUE) for key, _ in fields],
               [_paragraph(label, FIELD_LABEL) for _, label in fields]]
    table = Table(display, colWidths=widths)
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 0), (-1, 0), .5, colors.black),
        ("TOPPADDING", (0, 0), (-1, -1), 1), ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    return table


def _form_fields(fields, values, widths):
    return KeepTogether([_field_table(fields, values, widths), Spacer(1, 9)])


def _inline_field(field, values, widths):
    key, label = field
    row = [_paragraph(label, BODY), _paragraph(getattr(values, key), FIELD_VALUE)]
    table = Table([row], colWidths=widths)
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
        ("LINEBELOW", (1, 0), (1, 0), .5, colors.black),
    ]))
    return table


def _securities_table(values):
    rows = [[_paragraph(label, FIELD_LABEL) for _, label in SECURITIES_FIELDS]]
    rows.extend(
        [_paragraph(getattr(value, name), FIELD_VALUE) for name, _ in SECURITIES_FIELDS]
        for value in (values or [SecuritiesRow()])
    )
    table = Table(rows, colWidths=[170, 100, 198], repeatRows=1)
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), .45, colors.black),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 4), ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    return table


def _checks(fields, cover):
    return [_paragraph(f"[{'x' if getattr(cover, key) else ' '}]  {label}", CHECKBOX) for key, label in fields]


def _cover(document):
    cover = document.cover
    return [
        _paragraph("UNITED STATES", AGENCY),
        _paragraph("SECURITIES AND EXCHANGE COMMISSION", AGENCY),
        _paragraph("Washington, D.C. 20549", CENTER),
        Spacer(1, 13),
        _paragraph("FORM 8-K", FORM_TITLE),
        _paragraph("CURRENT REPORT", SUBTITLE),
        _paragraph("Pursuant to Section 13 or 15(d) of the Securities Exchange Act of 1934", CENTER),
        Spacer(1, 9),
        KeepTogether([_inline_field(COVER_FIELDS[0], cover, [240, 228]), Spacer(1, 10)]),
        _form_fields(COVER_FIELDS[1:2], cover, [454]),
        _form_fields(COVER_FIELDS[2:5], cover, [156, 156, 156]),
        _form_fields(COVER_FIELDS[5:7], cover, [362, 106]),
        KeepTogether([_inline_field(COVER_FIELDS[7], cover, [240, 228]), Spacer(1, 10)]),
        _form_fields(COVER_FIELDS[8:], cover, [454]),
        _paragraph("Simultaneous filing under the following provisions, if applicable", BODY),
        *_checks(FILING_BOXES, cover),
        Spacer(1, 4),
        _paragraph("Securities registered pursuant to Section 12(b) of the Act", BODY),
        _securities_table(cover.securities),
        Spacer(1, 11),
        *_checks(GROWTH_COMPANY_BOXES, cover),
    ]


def _page(canvas, template):
    width, height = template.pagesize
    canvas.setFont("Times-Roman", 9)
    canvas.drawCentredString(width / 2, height - 37, DRAFT_LABEL)
    canvas.drawCentredString(width / 2, 32, str(canvas.getPageNumber()))


def _signatures(values):
    registrant = _field_table(SIGNATURE_FIELDS[:1], values, [235])
    signature = _field_table(SIGNATURE_FIELDS[2:3], values, [235])
    printed = [
        _paragraph(f"{label}: {getattr(values, key)}", LABEL)
        for key, label in SIGNATURE_FIELDS[3:]
    ]
    lines = Table([
        ["", registrant],
        [_inline_field(SIGNATURE_FIELDS[1], values, [35, 172]), [signature, *printed]],
    ], colWidths=[222, 246])
    lines.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    return KeepTogether([
        Spacer(1, 13), _paragraph("SIGNATURES", SUBTITLE), Spacer(1, 5),
        _paragraph(SIGNATURE_STATEMENT, BODY), Spacer(1, 7), lines,
    ])


def render_form_pdf(document: Form8KDocument) -> bytes:
    """Create a US Letter review copy without confidential source excerpts."""
    buffer = BytesIO()
    pdf = SimpleDocTemplate(
        buffer, pagesize=letter, leftMargin=66, rightMargin=66, topMargin=58, bottomMargin=54,
        title="Form 8-K Item 1.05 - Disclosure Draft", invariant=True,
    )
    item = [_paragraph(ITEM_CAPTION, CAPTION)]
    for name, _, missing in SECTIONS:
        item.extend(_paragraph(part, BODY) for part in _section_value(document, name, missing).split("\n\n") if part)
    pdf.build([*_cover(document), PageBreak(), *item, _signatures(document.signature)],
              onFirstPage=_page, onLaterPages=_page)
    return buffer.getvalue()
