"""Offline tests for MIT file readers, single-layer bwrap worker, and visual render."""

from operating_system.linux import sandbox as linux
import io
import shutil
import struct
import subprocess
import sys
import tarfile
import wave
import zipfile
from pathlib import Path
from types import SimpleNamespace

import openpyxl
from openpyxl.comments import Comment
from PIL import Image
import pytest

from components.attachments.service import AttachmentsService, SessionAttachments
from components.attachments.store import SCHEMA as ATT_SCHEMA
from components.files import reader_worker
from components.files import tool as files_tool
from components.model import ModalitySupport, ModelCapabilities
from components.sandbox.sandbox import Sandbox, Unsandboxed
from server.store import Store


# ------------------------------------------------------------ synthetic fixtures


def _make_minimal_pdf(path, *, text="Quarterly Report 2026", scanned_only=False):
    """Build a valid tiny PDF with either text + grid table or an image-only page."""
    if scanned_only:
        # 1-page PDF embedding a tiny 2x2 RGB XObject image and zero text.
        img_stream = b"\xff\x00\x00\x00\xff\x00\x00\x00\xff\xff\xff\x00"
        content = b"q 200 0 0 200 72 500 cm /Im0 Do Q"
        objs = [
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            (
                b"3 0 obj << /Type /Page /Parent 2 0 R "
                b"/MediaBox [0 0 612 792] "
                b"/Resources << /XObject << /Im0 4 0 R >> >> "
                b"/Contents 5 0 R >> endobj\n"
            ),
            (
                f"4 0 obj << /Type /XObject /Subtype /Image /Width 2 /Height 2 "
                f"/ColorSpace /DeviceRGB /BitsPerComponent 8 /Length {len(img_stream)} "
                f">> stream\n".encode() + img_stream + b"\nendstream endobj\n"
            ),
            (
                f"5 0 obj << /Length {len(content)} >> stream\n".encode()
                + content + b"\nendstream endobj\n"
            ),
        ]
    else:
        # 1-page PDF with heading text and a ruled 2x2 table.
        ops = [
            "BT /F1 18 Tf 72 720 Td (" + text + ") Tj ET",
            "0.5 w",
            # Outer rectangle & inner dividers for a 2x2 table
            "72 600 200 60 re S",
            "72 630 m 272 630 l S",
            "172 600 m 172 660 l S",
            "BT /F1 11 Tf 80 640 Td (Metric) Tj ET",
            "BT /F1 11 Tf 180 640 Td (Value) Tj ET",
            "BT /F1 11 Tf 80 610 Td (Revenue) Tj ET",
            "BT /F1 11 Tf 180 610 Td (4200) Tj ET",
        ]
        content = "\n".join(ops).encode("ascii")
        objs = [
            b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
            b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
            (
                b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n"
            ),
            (
                b"4 0 obj << /Type /Font /Subtype /Type1 "
                b"/BaseFont /Helvetica >> endobj\n"
            ),
            (
                f"5 0 obj << /Length {len(content)} >> stream\n".encode()
                + content + b"\nendstream endobj\n"
            ),
        ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objs:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode())
    out.extend(
        f"trailer << /Size {len(objs) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_pos}\n%%EOF\n".encode()
    )
    path.write_bytes(bytes(out))
    return path


def _make_xlsx(path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Summary"
    ws.merge_cells("A1:C1")
    ws["A1"] = "Q1 Budget"
    ws["A2"] = "Date"
    ws["B2"] = "Amount"
    ws["C2"] = "Share"
    import datetime

    ws["A3"] = datetime.date(2026, 3, 15)
    ws["B3"] = 100
    ws["C3"] = 0.25
    ws["C3"].number_format = "0%"
    ws["A4"] = "Total"
    ws["B4"] = "=SUM(B3:B3)"
    ws["B4"].comment = Comment("Verified by finance", "Finance")
    hidden = wb.create_sheet("SecretCalc")
    hidden.sheet_state = "hidden"
    hidden["A1"] = 999
    wb.save(path)
    # Inject a cached <v>100</v> inside B4 so data_only=True sees cached value too.
    with zipfile.ZipFile(path, "r") as zin:
        items = {name: zin.read(name) for name in zin.namelist()}
    sheet_xml = items["xl/worksheets/sheet1.xml"].decode("utf-8")
    sheet_xml = sheet_xml.replace(
        "<f>SUM(B3:B3)</f>",
        "<f>SUM(B3:B3)</f><v>100</v>",
    )
    items["xl/worksheets/sheet1.xml"] = sheet_xml.encode("utf-8")
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zout:
        for name, data in items.items():
            zout.writestr(name, data)
    return path


def _make_docx(path):
    w_ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    cp_ns = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
    dc_ns = "http://purl.org/dc/elements/1.1/"
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:document xmlns:w="{w_ns}">'
        '<w:body>'
        '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr>'
        '<w:r><w:t>Project Brief</w:t></w:r></w:p>'
        '<w:p><w:r><w:t>Status is </w:t></w:r>'
        '<w:del w:author="Alex"><w:r><w:delText>draft</w:delText></w:r></w:del>'
        '<w:ins w:author="Alex"><w:r><w:t>final</w:t></w:r></w:ins>'
        '<w:r><w:commentReference w:id="1"/></w:r></w:p>'
        '<w:tbl>'
        '<w:tr><w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>'
        '<w:p><w:r><w:t>Overview</w:t></w:r></w:p></w:tc></w:tr>'
        '<w:tr>'
        '<w:tc><w:p><w:r><w:t>Item</w:t></w:r></w:p></w:tc>'
        '<w:tc><w:p><w:r><w:t>Detail</w:t></w:r></w:p>'
        '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>NestedCell</w:t></w:r>'
        '</w:p></w:tc></w:tr></w:tbl>'
        '</w:tc>'
        '</w:tr>'
        '</w:tbl>'
        '</w:body></w:document>'
    )
    header_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:hdr xmlns:w="{w_ns}">'
        '<w:p><w:r><w:t>Confidential Header</w:t></w:r></w:p></w:hdr>'
    )
    footer_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:ftr xmlns:w="{w_ns}">'
        '<w:p><w:r><w:t>Page Footer 1</w:t></w:r></w:p></w:ftr>'
    )
    comments_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<w:comments xmlns:w="{w_ns}">'
        '<w:comment w:id="1" w:author="Sam" w:date="2026-11-20T00:00:00Z">'
        '<w:p><w:r><w:t>Check Q4 numbers</w:t></w:r></w:p></w:comment></w:comments>'
    )
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<cp:coreProperties xmlns:cp="{cp_ns}" xmlns:dc="{dc_ns}">'
        '<dc:title>Brief Doc</dc:title><dc:creator>AuthorA</dc:creator>'
        '</cp:coreProperties>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr("word/header1.xml", header_xml)
        zf.writestr("word/footer1.xml", footer_xml)
        zf.writestr("word/comments.xml", comments_xml)
        zf.writestr("docProps/core.xml", core_xml)
    return path


def _make_pptx(path):
    p_ns = "http://schemas.openxmlformats.org/presentationml/2006/main"
    a_ns = "http://schemas.openxmlformats.org/drawingml/2006/main"
    c_ns = "http://schemas.openxmlformats.org/drawingml/2006/chart"
    r_ns = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    rel_ns = "http://schemas.openxmlformats.org/package/2006/relationships"
    pres_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<p:presentation xmlns:p="{p_ns}" xmlns:r="{r_ns}">'
        '<p:sldIdLst><p:sldId id="256" r:id="rId1"/></p:sldIdLst></p:presentation>'
    )
    pres_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{rel_ns}">'
        f'<Relationship Id="rId1" Type="{r_ns}/slide" '
        'Target="slides/slide1.xml"/></Relationships>'
    )
    slide1_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<p:sld xmlns:p="{p_ns}" xmlns:a="{a_ns}" '
        f'xmlns:c="{c_ns}" xmlns:r="{r_ns}">'
        '<p:cSld><p:spTree>'
        '<p:sp><p:nvSpPr><p:nvPr><p:ph type="title"/></p:nvPr></p:nvSpPr>'
        '<p:txBody><a:p><a:r><a:t>Growth Deck</a:t></a:r></a:p></p:txBody></p:sp>'
        '<p:grpSp><p:sp><p:nvSpPr><p:nvPr/></p:nvSpPr>'
        '<p:txBody><a:p><a:r><a:t>Grouped Callout</a:t></a:r></a:p>'
        '</p:txBody></p:sp></p:grpSp>'
        '<p:graphicFrame><a:graphic><a:graphicData>'
        '<c:chart r:id="rIdChart"/>'
        '</a:graphicData></a:graphic></p:graphicFrame>'
        '</p:spTree></p:cSld></p:sld>'
    )
    slide1_rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<Relationships xmlns="{rel_ns}">'
        f'<Relationship Id="rIdChart" Type="{r_ns}/chart" '
        'Target="../charts/chart1.xml"/>'
        f'<Relationship Id="rIdNotes" Type="{r_ns}/notesSlide" '
        'Target="../notesSlides/notesSlide1.xml"/>'
        '</Relationships>'
    )
    chart1_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<c:chartSpace xmlns:c="{c_ns}" xmlns:a="{a_ns}">'
        '<c:chart><c:title><c:tx><c:rich>'
        '<a:p><a:r><a:t>Annual Sales</a:t></a:r></a:p>'
        '</c:rich></c:tx></c:title>'
        '<c:plotArea><c:barChart><c:ser>'
        '<c:tx><c:strRef><c:strCache>'
        '<c:pt idx="0"><c:v>Units</c:v></c:pt>'
        '</c:strCache></c:strRef></c:tx>'
        '<c:cat><c:strRef><c:strCache>'
        '<c:pt idx="0"><c:v>2025</c:v></c:pt>'
        '<c:pt idx="1"><c:v>2026</c:v></c:pt>'
        '</c:strCache></c:strRef></c:cat>'
        '<c:val><c:numRef><c:numCache>'
        '<c:pt idx="0"><c:v>120</c:v></c:pt>'
        '<c:pt idx="1"><c:v>240</c:v></c:pt>'
        '</c:numCache></c:numRef></c:val>'
        '</c:ser></c:barChart></c:plotArea></c:chart></c:chartSpace>'
    )
    notes1_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<p:notes xmlns:p="{p_ns}" xmlns:a="{a_ns}">'
        '<p:cSld><p:spTree><p:sp><p:txBody>'
        '<a:p><a:r><a:t>Emphasize 2x growth.</a:t></a:r></a:p>'
        '</p:txBody></p:sp></p:spTree></p:cSld></p:notes>'
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("ppt/presentation.xml", pres_xml)
        zf.writestr("ppt/_rels/presentation.xml.rels", pres_rels)
        zf.writestr("ppt/slides/slide1.xml", slide1_xml)
        zf.writestr("ppt/slides/_rels/slide1.xml.rels", slide1_rels)
        zf.writestr("ppt/charts/chart1.xml", chart1_xml)
        zf.writestr("ppt/notesSlides/notesSlide1.xml", notes1_xml)
    return path


def _make_png(path, size=(32, 24), color=(10, 120, 220)):
    img = Image.new("RGB", size, color)
    img.save(path, format="PNG")
    return path


def _make_wav(path, seconds=1.0, sample_rate=8000):
    frames = b"\x00\x00" * int(seconds * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(frames)
    return path


def _make_session_attachments(tmp_path, *, max_file_mb=100, max_store_mb=4096):
    home = tmp_path / "home"
    state = home / "state"
    db = Store(state / "state.sqlite", schemas=(ATT_SCHEMA,))
    runtime = SimpleNamespace(
        store=db,
        paths=SimpleNamespace(state=state, sessions=state / "sessions"),
        config=lambda: {
            "max_attachment_megabytes": max_file_mb,
            "max_attachment_store_megabytes": max_store_mb,
        },
    )
    svc = AttachmentsService()
    svc.attach(runtime)
    svc.begin()
    return SessionAttachments(svc, "sess1"), svc, db


def _fake_model(vision):
    caps = ModelCapabilities(
        input=ModalitySupport(text=True, image=vision),
        output=ModalitySupport(text=True),
    )
    return SimpleNamespace(capabilities=lambda: caps)


# ------------------------------------------------------------ GIL & bwrap tests


def test_main_process_keeps_gil_off_and_never_imports_reader_wheels():
    code = (
        "import sys; import assembly, components.files.reader_worker, "
        "components.files.tool, components.media.transcribe; "
        "loaded = sorted({'pdfplumber', 'pypdfium2', 'PIL', 'openpyxl', "
        "'tinytag', 'lxml'} & {m.split('.')[0] for m in sys.modules}); "
        "print(sys._is_gil_enabled(), loaded)"
    )
    v7 = Path(__file__).resolve().parents[3]
    done = subprocess.run(
        [sys.executable, "-W", "error::RuntimeWarning", "-c", code],
        cwd=v7, capture_output=True, text=True, check=True,
    )
    assert done.stdout.strip() == "False []"


def test_bwrap_command_uses_single_outer_networkless_layer_and_preserves_covers(
    tmp_path,
):
    ws = tmp_path / "ws"
    ws.mkdir()
    secret_dir = tmp_path / "hidden-zero"
    secret_dir.mkdir()
    (secret_dir / "keys.toml").write_text("secret=1\n")
    box = Sandbox(ws, private=[secret_dir])
    work = tmp_path / "work"
    work.mkdir()
    spec, worker_path = reader_worker.prepare_worker(
        box, target_path=str(ws / "doc.pdf"), work_dir=work,
    )
    argv = linux.command(spec)
    env = dict(spec.environment)
    assert argv[0].endswith("bwrap")
    assert sum(Path(token).name == "bwrap" for token in argv) == 1
    assert "--unshare-net" in argv
    assert "--disable-userns" in argv
    assert "--cap-drop" in argv
    # Workspace is mounted read-only (never --bind) and covers come AFTER workspace.
    ws_idx = argv.index(str(ws.resolve()))
    assert argv[ws_idx - 1] == "--ro-bind"
    secret_idx = argv.index(str(secret_dir))
    assert secret_idx > ws_idx
    assert env["HOME"] == str(work / "home")
    assert worker_path == str(ws / "doc.pdf")


def test_bwrap_hides_private_files_from_inspect_file(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    secret = tmp_path / "private-home"
    secret.mkdir()
    secret_file = secret / "keys.toml"
    secret_file.write_text("API_KEY=topsecret\n")
    box = Sandbox(ws, private=[secret])
    res = files_tool.read_file(mode="inspect", path=str(secret_file), sandbox=box)
    assert res.failed is True
    assert "does not exist" in res.text


# ------------------------------------------------------------ format tests


def test_pdf_inspect_read_and_visual_render_vision_vs_non_vision(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    pdf = _make_minimal_pdf(ws / "report.pdf")
    scanned = _make_minimal_pdf(ws / "scan.pdf", scanned_only=True)
    box = Sandbox(ws)
    sess_att, svc, db = _make_session_attachments(tmp_path)

    # Workspace inspect runs in place: zero blobs added to attachment store.
    info = files_tool.read_file(mode="inspect", path="report.pdf", sandbox=box)
    assert not info.failed
    assert info.fields["kind"] == "pdf"
    assert "1 page(s)" in info.text
    assert svc.store.stored_blob_bytes(db) == 0

    scan_info = files_tool.read_file(mode="inspect", path="scan.pdf", sandbox=box)
    assert not scan_info.failed
    assert "Likely scanned" in scan_info.text

    text_res = files_tool.read_file(mode="text", path="report.pdf", pages="1", sandbox=box)
    assert not text_res.failed
    assert "Quarterly Report 2026" in text_res.text
    assert "Metric" in text_res.text and "4200" in text_res.text

    # Visual PNG render with vision-capable model.
    vis_res = files_tool.read_file(
        path="report.pdf",
        mode="render",
        pages="1",
        dpi=100,
        sandbox=box,
        session_attachments=sess_att,
        files_model=lambda: _fake_model(True),
    )
    assert not vis_res.failed
    assert len(vis_res.entries) == 1
    entry = vis_res.entries[0]
    assert entry.type == "attachments/file"
    assert entry.get("delivery") == "inline"
    assert entry.get("media_type") == "image/png"
    assert entry.get("width") > 0 and entry.get("height") > 0
    assert "omitted" not in vis_res.text

    # Same visual render with a non-vision model states omitted visual details.
    novis_res = files_tool.read_file(
        path="report.pdf",
        mode="render",
        pages="1",
        dpi=100,
        sandbox=box,
        session_attachments=sess_att,
        files_model=lambda: _fake_model(False),
    )
    assert not novis_res.failed
    assert len(novis_res.entries) == 1
    assert "does not support image input" in novis_res.text
    assert "visual details" in novis_res.text


def test_xlsx_inspect_and_slice_formulas_cached_dates_merged_comments(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_xlsx(ws / "budget.xlsx")
    box = Sandbox(ws)

    info = files_tool.read_file(mode="inspect", path="budget.xlsx", sandbox=box)
    assert not info.failed
    assert info.fields["kind"] == "xlsx"
    assert "Summary" in info.text
    assert "SecretCalc" in info.text and "hidden" in info.text

    part = files_tool.read_file(mode="text",
        path="budget.xlsx", sheet="Summary", range="A1:C4", sandbox=box,
    )
    assert not part.failed
    assert "2026-03-15" in part.text
    assert "25%" in part.text
    assert "=SUM(B3:B3)" in part.text and "[cached: 100]" in part.text
    assert "A1:C1" in part.text
    assert "Verified by finance" in part.text


def test_docx_stdlib_ooxml_tables_headers_comments_tracked_changes(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_docx(ws / "brief.docx")
    box = Sandbox(ws)

    info = files_tool.read_file(mode="inspect", path="brief.docx", sandbox=box)
    assert not info.failed
    assert info.fields["kind"] == "docx"
    assert "Project Brief" in info.text
    assert "1 comment(s)" in info.text
    assert "2 tracked change(s)" in info.text

    part = files_tool.read_file(mode="text", path="brief.docx", sandbox=box)
    assert not part.failed
    assert "# Project Brief" in part.text
    assert "Confidential Header" in part.text
    assert "Page Footer 1" in part.text
    assert "[-del (Alex): draft]" in part.text
    assert "[+ins (Alex): final]" in part.text
    assert "Check Q4 numbers" in part.text
    assert "[colspan=2]" in part.text
    assert "NestedCell" in part.text


def test_pptx_stdlib_ooxml_grouped_shapes_charts_and_notes(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_pptx(ws / "deck.pptx")
    box = Sandbox(ws)

    info = files_tool.read_file(mode="inspect", path="deck.pptx", sandbox=box)
    assert not info.failed
    assert info.fields["kind"] == "pptx"
    assert "Growth Deck" in info.text
    assert "1 chart(s)" in info.text and "notes" in info.text

    part = files_tool.read_file(mode="text", path="deck.pptx", pages="1", sandbox=box)
    assert not part.failed
    assert "Grouped Callout" in part.text
    assert "Annual Sales" in part.text
    assert "240" in part.text
    assert "Emphasize 2x growth." in part.text


def test_image_inspect_render_crop_and_read_attachment_id(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    png = _make_png(ws / "pic.png", size=(40, 30))
    txt = ws / "notes.txt"
    txt.write_text("alpha\nbeta\ngamma\n")
    box = Sandbox(ws)
    sess_att, svc, _ = _make_session_attachments(tmp_path)
    box.shown.append(svc.store.session_dir("sess1"))

    meta_png, _ = sess_att.add_file(png, name="pic.png")
    meta_txt, _ = sess_att.add_file(txt, name="notes.txt")

    # read(attachment_id=...) reads text attachment cleanly through sandbox mount.
    read_txt = files_tool.read_file(
        attachment_id=meta_txt["attachment_id"],
        offset=2,
        limit=1,
        sandbox=box,
        session_attachments=sess_att,
    )
    assert read_txt == "2→beta\n\n[Lines 2–2 of 3; offset 3 goes on.]"

    # read(attachment_id=...) on an image returns attachments/file child entry.
    read_img = files_tool.read_file(
        attachment_id=meta_png["attachment_id"],
        sandbox=box,
        session_attachments=sess_att,
        files_model=lambda: _fake_model(True),
    )
    assert len(read_img.entries) == 1
    assert read_img.entries[0].get("attachment_id") == meta_png["attachment_id"]
    assert read_img.entries[0].get("delivery") == "inline"

    # inspect_file + cropped render on attachment_id.
    info = files_tool.read_file(mode="inspect",
        attachment_id=meta_png["attachment_id"],
        sandbox=box,
        session_attachments=sess_att,
    )
    assert not info.failed and "40x30" in info.text

    cropped = files_tool.read_file(
        attachment_id=meta_png["attachment_id"],
        mode="render",
        crop="5,5,12,10",
        sandbox=box,
        session_attachments=sess_att,
        files_model=lambda: _fake_model(True),
    )
    assert not cropped.failed
    assert len(cropped.entries) == 1
    assert cropped.entries[0].get("width") == 12
    assert cropped.entries[0].get("height") == 10


def _make_mp3(path):
    # Minimal valid MPEG-1 Layer III 128 kbps 44.1 kHz CBR frames (no external deps).
    frame_hdr = b"\xff\xfb\x90\x00"
    frame = frame_hdr + b"\x00" * (417 - 4)
    path.write_bytes(frame * 10)
    return path


def _make_mp4(path):
    # Minimal ISO-BMFF ftyp + moov/mvhd container (2.0 seconds at timescale 1000).
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 0, b"isom")
    mvhd_body = struct.pack(">BBBBIIII", 0, 0, 0, 0, 0, 0, 1000, 2000) + b"\x00" * 80
    mvhd = struct.pack(">I4s", 8 + len(mvhd_body), b"mvhd") + mvhd_body
    moov = struct.pack(">I4s", 8 + len(mvhd), b"moov") + mvhd
    path.write_bytes(ftyp + moov)
    return path


def test_audio_wav_mp3_mp4_inspect_and_archive_safety_guards(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_wav(ws / "tone.wav", seconds=1.5, sample_rate=8000)
    _make_mp3(ws / "clip.mp3")
    _make_mp4(ws / "video.mp4")
    box = Sandbox(ws)

    audio_info = files_tool.read_file(mode="inspect", path="tone.wav", sandbox=box)
    assert not audio_info.failed
    assert audio_info.fields["kind"] == "audio"
    assert "1.5s" in audio_info.text or "8000 Hz" in audio_info.text

    mp3_info = files_tool.read_file(mode="inspect", path="clip.mp3", sandbox=box)
    assert not mp3_info.failed
    assert mp3_info.fields["kind"] == "audio"
    assert "44100 Hz" in mp3_info.text or "audio/mpeg" in mp3_info.text

    mp4_info = files_tool.read_file(mode="inspect", path="video.mp4", sandbox=box)
    assert not mp4_info.failed
    assert mp4_info.fields["kind"] == "video"
    assert "video/mp4" in mp4_info.text

    # Safe ZIP + path-traversal member.
    zpath = ws / "bundle.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("docs/readme.txt", "line1\nline2\n")
        zf.writestr("../../etc/evil.txt", "nope")
    zinfo = files_tool.read_file(mode="inspect", path="bundle.zip", sandbox=box)
    assert not zinfo.failed
    assert "docs/readme.txt" in zinfo.text
    assert "Rejected unsafe path-traversal" in zinfo.text

    zmember = files_tool.read_file(mode="text",
        path="bundle.zip", member="docs/readme.txt", sandbox=box,
    )
    assert not zmember.failed and "1→line1" in zmember.text

    ztrav = files_tool.read_file(mode="text",
        path="bundle.zip", member="../../etc/evil.txt", sandbox=box,
    )
    assert ztrav.failed and "unsafe" in ztrav.text.lower()

    # Zip-bomb (high compression ratio > 100x) is rejected!
    bomb = ws / "bomb.zip"
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("zeros.bin", b"\x00" * (2 * 1024 * 1024))
    zbomb = files_tool.read_file(mode="inspect", path="bomb.zip", sandbox=box)
    assert zbomb.failed and "compression ratio" in zbomb.text.lower()


def test_heif_refusal_preserves_the_conversion_hint(tmp_path):
    heic = tmp_path / "photo.heic"
    heic.write_bytes(b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00heicmif1")
    result = reader_worker.handle_request({"op": "inspect", "path": str(heic), "work_dir": str(tmp_path)})
    assert not result["ok"] and "HEIC/HEIF" in result["error"]
    assert "convert to PNG or JPEG" in result["error"]


def test_unsandboxed_reader_requires_bwrap(tmp_path, monkeypatch):
    from components.sandbox.sandbox import SandboxError

    box = Unsandboxed(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(SandboxError):
        spec, _ = reader_worker.prepare_worker(box, target_path=tmp_path / "file", work_dir=tmp_path)
        box.spawn(spec)


def test_tar_archive_inspect_and_member_read(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    tpath = ws / "pack.tar.gz"
    with tarfile.open(tpath, "w:gz") as tf:
        data = b"hello tar\n"
        ti = tarfile.TarInfo("src/app.py")
        ti.size = len(data)
        tf.addfile(ti, io.BytesIO(data))
    box = Sandbox(ws)
    info = files_tool.read_file(mode="inspect", path="pack.tar.gz", sandbox=box)
    assert not info.failed and "src/app.py" in info.text
    part = files_tool.read_file(mode="text",
        path="pack.tar.gz", member="src/app.py", sandbox=box,
    )
    assert not part.failed and "1→hello tar" in part.text


def test_office_render_reports_cleanly_when_soffice_absent(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    _make_docx(ws / "doc.docx")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    res = reader_worker.handle_request({
        "op": "read_part",
        "path": str(ws / "doc.docx"),
        "mode": "render",
        "work_dir": str(tmp_path),
    })
    assert res["ok"] is False
    assert "soffice" in res["error"]


def test_read_image_zero_copy_nul_free_gif_and_multimodal_sha_integrity(tmp_path):
    import hashlib
    from components.model.apis import multimodal
    from components.model.apis.conversation import AttachmentDescriptor

    ws = tmp_path / "ws"
    ws.mkdir()
    png = _make_png(ws / "pic.png", size=(36, 24))
    # Minimal NUL-free GIF89a header + width=257 (0x0101), height=257 (0x0101).
    # Every byte is non-zero so a NUL check alone would misclassify it as text!
    gif_bytes = b"GIF89a\x01\x01\x01\x01\x70\x01\x01;"
    assert b"\x00" not in gif_bytes
    gif = ws / "tiny.gif"
    gif.write_bytes(gif_bytes)

    box = Sandbox(ws)
    sess_att, svc, db = _make_session_attachments(tmp_path)

    # 1. Workspace image read with session_attachments stays zero-copy.
    res_with = files_tool.read_file(
        path="pic.png",
        sandbox=box,
        session_attachments=sess_att,
        files_model=lambda: _fake_model(True),
    )
    assert len(res_with.entries) == 1
    entry = res_with.entries[0]
    assert entry.get("attachment_id") == ""
    assert entry.get("delivery") == "inline"
    assert entry.get("media_type") == "image/png"
    assert entry.get("width") == 36 and entry.get("height") == 24
    assert entry.get("sha256") == hashlib.sha256(png.read_bytes()).hexdigest()
    assert svc.store.stored_blob_bytes(db) == 0

    # 2. Works even when session_attachments is None.
    res_none = files_tool.read_file(
        path="pic.png",
        sandbox=box,
        session_attachments=None,
        files_model=lambda: _fake_model(True),
    )
    assert len(res_none.entries) == 1
    assert res_none.entries[0].get("width") == 36

    # 3. NUL-free GIF89a is sniffed as image/gif before the NUL binary check.
    res_gif = files_tool.read_file(
        path="tiny.gif",
        sandbox=box,
        session_attachments=None,
        files_model=lambda: _fake_model(True),
    )
    assert len(res_gif.entries) == 1
    assert res_gif.entries[0].get("media_type") == "image/gif"
    assert res_gif.entries[0].get("width") == 257
    assert res_gif.entries[0].get("height") == 257

    # 4. multimodal.resolve_blob_path verifies sha256 and prefers blobs/<sha256>.
    good_sha = hashlib.sha256(png.read_bytes()).hexdigest()
    desc_ok = AttachmentDescriptor(
        attachment_id="",
        name="pic.png",
        media_type="image/png",
        size_bytes=png.stat().st_size,
        sha256=good_sha,
        path=str(png),
        width=36,
        height=24,
    )
    assert multimodal.resolve_blob_path(desc_ok) == png
    # Mutate workspace file after read -> sha256 mismatch rejects resolution.
    png.write_bytes(b"TAMPERED_SECRET_BYTES")
    assert multimodal.resolve_blob_path(desc_ok) is None
    with pytest.raises(ValueError, match="digest mismatch"):
        multimodal.read_base64(png, expected_sha256=good_sha)

    # Immutable blob store copy wins over a tampered descriptor.path.
    import paths as home_paths

    blob_root = home_paths.Paths().state / "attachments" / "blobs"
    blob_file = blob_root / good_sha[:2] / good_sha
    blob_file.parent.mkdir(parents=True, exist_ok=True)
    orig_png = _make_png(tmp_path / "orig.png", size=(36, 24)).read_bytes()
    assert hashlib.sha256(orig_png).hexdigest() == good_sha
    blob_file.write_bytes(orig_png)
    assert multimodal.resolve_blob_path(desc_ok) == blob_file


@pytest.mark.parametrize("box_type", [Sandbox, Unsandboxed])
def test_reader_mount_order_includes_external_custody_in_all_modes(tmp_path, monkeypatch, box_type):
    import paths as home_paths

    ws = tmp_path / "ws"
    secret = ws / "custody"
    secret.mkdir(parents=True)
    monkeypatch.setenv("ZERO_CUSTODY_DIR", str(secret))
    box = box_type(ws, allow_network=True)
    work = tmp_path / "work"
    work.mkdir()
    spec, _ = reader_worker.prepare_worker(
        box, target_path=str(ws / "doc.pdf"), work_dir=work,
    )
    argv = linux.command(spec)
    assert "--unshare-net" in argv
    ws_idx = argv.index(str(ws)) - 1
    assert argv[ws_idx] == "--ro-bind"
    # Post-workspace private cover appears AFTER `--ro-bind ws ws`.
    secret_idx = next(
        i for i in range(len(argv) - 1)
        if argv[i] == "--tmpfs" and argv[i + 1] == str(secret)
    )
    assert secret_idx > ws_idx
    # `--remount-ro` follows the tmpfs covers so covers are non-writable.
    remount_targets = [
        argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "--remount-ro"
    ]
    assert str(secret) in remount_targets

    # `_python_ro_binds()` never binds user home, ~/.local, or paths.home().
    binds = reader_worker._python_ro_binds()
    forbidden = {
        Path("/"),
        Path("/usr"),
        Path.home().resolve(),
        (Path.home() / ".local").resolve(),
        home_paths.home().resolve(),
    }
    for b in binds:
        assert Path(b).resolve() not in forbidden


def test_ooxml_xlsx_zip_bomb_and_targz_decompression_bomb_rejected(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    # 1. XLSX zip bomb (> 100x compression ratio).
    xlsx_bomb = ws / "bomb.xlsx"
    with zipfile.ZipFile(xlsx_bomb, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"\x00" * (2 * 1024 * 1024))
    res_xlsx = reader_worker.handle_request({
        "op": "inspect", "path": str(xlsx_bomb),
    })
    assert res_xlsx["ok"] is False
    assert "compression ratio" in res_xlsx["error"].lower()

    # 2. tar.gz decompression bomb (> 100x compression ratio).
    tar_bomb = ws / "bomb.tar.gz"
    with tarfile.open(tar_bomb, "w:gz") as tf:
        payload = b"\x00" * (2 * 1024 * 1024)
        ti = tarfile.TarInfo("huge.bin")
        ti.size = len(payload)
        tf.addfile(ti, io.BytesIO(payload))
    res_tar = reader_worker.handle_request({
        "op": "inspect", "path": str(tar_bomb),
    })
    assert res_tar["ok"] is False
    assert "compression ratio" in res_tar["error"].lower()
    res_tar_read = reader_worker.handle_request({
        "op": "read_part", "path": str(tar_bomb), "member": "huge.bin",
    })
    assert res_tar_read["ok"] is False
    assert "compression ratio" in res_tar_read["error"].lower()


@pytest.mark.parametrize("mode", ["readOnly", "workspace", "full"])
def test_readers_can_read_the_workspaces_parent_even_with_neighboring_private_state(tmp_path, mode):
    from components.sandbox.sandbox import Unsandboxed
    from paths import ControlPaths

    control = ControlPaths(*(tmp_path / name for name in ("instance", "runtime", "keys")))
    for path in control:
        path.mkdir()
    workspace = tmp_path / "project"
    workspace.mkdir()
    plain = tmp_path / "example.txt"
    plain.write_text("host text")
    report = tmp_path / "outside.pdf"
    _make_minimal_pdf(report)
    box = (Unsandboxed(workspace, control_paths=control) if mode == "full"
           else Sandbox(workspace, read_only=mode == "readOnly", control_paths=control))
    assert files_tool.read_file(str(plain), sandbox=box) == "1→host text"
    assert box.run(["cat", str(plain)], text=True).stdout == "host text"
    info = files_tool.read_file(mode="inspect", path=str(report), sandbox=box)
    assert not info.failed and info.fields["kind"] == "pdf", info
    text = files_tool.read_file(mode="text", path=str(report), pages="1", sandbox=box)
    assert not text.failed and "Quarterly Report 2026" in text.text, text
