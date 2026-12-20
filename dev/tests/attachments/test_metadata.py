"""Header sniffing and validated metadata probing for attached files.

Every test builds tiny synthetic files in tmp_path using struct and raw bytes
(no checked-in binary fixtures), covering each format's happy path alongside
truncated, corrupt, inconsistent, and hostile inputs.
"""

import json
import struct
import time
import zlib
from pathlib import Path

from components.attachments import metadata
from dev.tests.attachments.svg_fixtures import (
    COMMENTED_XML,
    SVG_LICENSE_BYTES,
    WHITESPACE_PADDED_SVG,
    svg_with_license,
)


def test_svg_suffix_is_recognized_without_inline_image_metadata(tmp_path):
    data = b'<svg xmlns="http://www.w3.org/2000/svg" width="640" height="480"></svg>'
    path = tmp_path / "drawing.SVG"
    path.write_bytes(data)
    assert metadata.media_type(path.name, data) == "image/svg+xml"
    assert metadata.probe(path, "image/svg+xml") == {}


def test_svg_type_takes_precedence_over_raster_names_and_headers():
    document = '<?xml version="1.0"?>\n<!-- comment -->\n<svg width="640"/>'
    for encoding in ("utf-8", "utf-8-sig", "utf-16"):
        assert metadata.media_type("drawing.png", document.encode(encoding)) == (
            "image/svg+xml"
        )
    assert metadata.media_type("drawing.SVG", _make_png(1, 1)) == "image/svg+xml"
    assert metadata.media_type("drawing.png", b"<svg-example/>") == "image/png"


def test_svg_scan_handles_long_and_unresolved_prologs():
    for size in SVG_LICENSE_BYTES:
        assert metadata.media_type("drawing.png", svg_with_license(size)) == (
            "image/svg+xml"
        )
    # A closed prolog followed by whitespace can also hide the root past the cap.
    spaces = b'<?xml version="1.0"?>' + b" " * 65_536
    assert metadata.is_svg("drawing.png", spaces + b"<svg/>")
    assert metadata.is_svg("drawing.png", b"<?xml " + b" " * 65_536 + b'?><svg/>')
    assert metadata.is_svg("drawing.png", b'<!DOCTYPE svg "' + b"x" * 65_536)
    assert not metadata.is_svg("drawing.png", b"<!-- short unclosed comment")


def test_svg_scan_handles_qualified_roots_after_doctype():
    prolog = (
        '<?xml version="1.0"?><!DOCTYPE svg ['
        '<!-- ]> --><?demo ]> ?><!ENTITY e "a > b">]>'
    )
    for encoding, bom in (("utf-16-le", b"\xff\xfe"), ("utf-16-be", b"\xfe\xff")):
        document = prolog + '<art:SVG xmlns:art="http://www.w3.org/2000/svg"/>'
        assert metadata.is_svg("drawing.png", bom + document.encode(encoding))
        other = prolog + "<svg-example/>"
        assert not metadata.is_svg("drawing.png", bom + other.encode(encoding))


def test_svg_scan_withholds_an_unresolved_whitespace_prefix():
    assert metadata.media_type("drawing.png", WHITESPACE_PADDED_SVG) == (
        "image/svg+xml"
    )
    assert not metadata.is_svg("drawing.png", b" \t\r\n")


def test_upload_probe_scans_many_xml_comments_in_under_50ms():
    start = time.perf_counter()
    assert metadata.media_type("drawing.png", COMMENTED_XML) == "image/png"
    assert time.perf_counter() - start < 0.05
    assert metadata.media_type("drawing.png", _make_png(1, 1)) == "image/png"


def _write(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _make_png(width: int, height: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IEND", b"")


def _make_gif(width: int, height: int, version: bytes = b"GIF89a") -> bytes:
    return version + struct.pack("<HHBBB", width, height, 0, 0, 0) + b"\x3b"


def _make_webp_vp8(width: int, height: int, keyframe: bool = True) -> bytes:
    tag0 = 0x00 if keyframe else 0x01
    payload = (
        bytes([tag0, 0x00, 0x00])
        + b"\x9d\x01\x2a"
        + struct.pack("<HH", width, height)
    )
    return (
        b"RIFF"
        + struct.pack("<I", 12 + len(payload))
        + b"WEBP"
        + b"VP8 "
        + struct.pack("<I", len(payload))
        + payload
    )


def _make_webp_vp8l(width: int, height: int) -> bytes:
    bits = ((width - 1) & 0x3FFF) | (((height - 1) & 0x3FFF) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    return (
        b"RIFF"
        + struct.pack("<I", 12 + len(payload))
        + b"WEBP"
        + b"VP8L"
        + struct.pack("<I", len(payload))
        + payload
    )


def _make_webp_vp8x(
    width: int, height: int, reserved: bytes = b"\x00\x00\x00"
) -> bytes:
    payload = (
        b"\x00"
        + reserved
        + (width - 1).to_bytes(3, "little")
        + (height - 1).to_bytes(3, "little")
    )
    return (
        b"RIFF"
        + struct.pack("<I", 12 + len(payload))
        + b"WEBP"
        + b"VP8X"
        + struct.pack("<I", len(payload))
        + payload
    )


def _jpeg_segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def _make_jpeg(
    width: int,
    height: int,
    sof_marker: int = 0xC0,
    precision: int = 8,
) -> bytes:
    app0 = _jpeg_segment(0xE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    dht = _jpeg_segment(0xC4, b"\x00" * 16)
    dac = _jpeg_segment(0xCC, b"\x00" * 4)
    sof_payload = (
        struct.pack(">BHHB", precision, height, width, 3) + b"\x01\x11\x00" * 3
    )
    sof = _jpeg_segment(sof_marker, sof_payload)
    return (
        b"\xff\xd8"
        + app0
        + dht
        + dac
        + b"\xff\xd0\xff\xff"
        + sof
        + b"\xff\xda\x00\x02\xff\xd9"
    )


def _wav_chunk(chunk_id: bytes, payload: bytes) -> bytes:
    pad = b"\x00" if (len(payload) & 1) else b""
    return chunk_id + struct.pack("<I", len(payload)) + payload + pad


def _make_wav(
    sample_rate: int = 44100,
    channels: int = 2,
    bits_per_sample: int = 16,
    duration_seconds: float = 1.0,
    extra_chunks: bytes = b"",
    data_first: bool = False,
) -> bytes:
    block_align = channels * (bits_per_sample // 8)
    byte_rate = sample_rate * block_align
    fmt_payload = struct.pack(
        "<HHIIHH",
        1,
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits_per_sample,
    )
    data_len = int(round(duration_seconds * byte_rate))
    fmt_chunk = _wav_chunk(b"fmt ", fmt_payload)
    data_chunk = _wav_chunk(b"data", b"\x00" * data_len)
    body = extra_chunks + (
        (data_chunk + fmt_chunk) if data_first else (fmt_chunk + data_chunk)
    )
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body


def _mp3_frame_header(
    version_id: int = 3,
    bitrate_idx: int = 9,
    sr_idx: int = 0,
    padding: int = 0,
    channel_mode: int = 0,
) -> bytes:
    b0 = 0xFF
    b1 = 0xE0 | (version_id << 3) | (1 << 1) | 1
    b2 = (bitrate_idx << 4) | (sr_idx << 2) | (padding << 1)
    b3 = channel_mode << 6
    return bytes([b0, b1, b2, b3])


def _make_mp3_frame(
    version_id: int = 3,
    bitrate_idx: int = 9,
    sr_idx: int = 0,
    padding: int = 0,
    channel_mode: int = 0,
    overlay: tuple[int, bytes] | None = None,
) -> bytes:
    header = _mp3_frame_header(
        version_id, bitrate_idx, sr_idx, padding, channel_mode
    )
    parsed = metadata._parse_mp3_frame_header(header)
    assert parsed is not None
    frame_len = parsed[4]
    buf = bytearray(frame_len)
    buf[0:4] = header
    if overlay is not None:
        off, data = overlay
        buf[off : off + len(data)] = data
    return bytes(buf)


def _make_id3v2(payload: bytes, footer: bool = False) -> bytes:
    size = len(payload)
    synchsafe = bytes([
        (size >> 21) & 0x7F,
        (size >> 14) & 0x7F,
        (size >> 7) & 0x7F,
        size & 0x7F,
    ])
    flags = 0x10 if footer else 0x00
    head = b"ID3\x04\x00" + bytes([flags]) + synchsafe
    tail = (b"3DI\x04\x00" + bytes([flags]) + synchsafe) if footer else b""
    return head + payload + tail


def _make_apev2_tag(body: bytes) -> bytes:
    # APEv2 tag with header + footer (flags bit 31 set).
    size_with_footer = len(body) + 32
    header = (
        b"APETAGEX"
        + struct.pack("<IIII", 2000, size_with_footer, 0, 0xA0000000)
        + b"\x00" * 8
    )
    footer = (
        b"APETAGEX"
        + struct.pack("<IIII", 2000, size_with_footer, 0, 0x80000000)
        + b"\x00" * 8
    )
    return header + body + footer


def _make_ogg_page(
    payload: bytes,
    granule: int,
    serial: int = 1,
    seq: int = 0,
    header_type: int = 0,
) -> bytes:
    segments = []
    remaining = len(payload)
    while remaining >= 255:
        segments.append(255)
        remaining -= 255
    segments.append(remaining)
    header = (
        b"OggS"
        + bytes([0, header_type])
        + struct.pack("<qIII", granule, serial, seq, 0)
        + bytes([len(segments)])
        + bytes(segments)
    )
    return header + payload


def _vorbis_id_header(sample_rate: int = 44100, channels: int = 2) -> bytes:
    return b"\x01vorbis" + struct.pack(
        "<IBIIIIBB", 0, channels, sample_rate, 0, 128000, 0, 0xB8, 1
    )


def _opus_id_header(
    pre_skip: int = 312, channels: int = 2, input_rate: int = 44100
) -> bytes:
    return b"OpusHead" + struct.pack(
        "<BBHIhB", 1, channels, pre_skip, input_rate, 0, 0
    )


def _mp4_box(box_type: bytes, payload: bytes, extended: bool = False) -> bytes:
    if extended:
        return struct.pack(">I4sQ", 1, box_type, 16 + len(payload)) + payload
    return struct.pack(">I4s", 8 + len(payload), box_type) + payload


def _make_mvhd(version: int, timescale: int, duration: int) -> bytes:
    if version == 0:
        payload = struct.pack(">BBHIIII", 0, 0, 0, 0, 0, timescale, duration)
    else:
        payload = struct.pack(">BBHQQIQ", 1, 0, 0, 0, 0, timescale, duration)
    return _mp4_box(b"mvhd", payload)


def _build_pdf(
    objects: dict[int, bytes],
    root_num: int = 1,
    extra_trailer: bytes = b"",
    prev_body: bytes = b"",
    prev_xref_offset: int | None = None,
    eol: bytes = b"\n",
) -> tuple[bytes, int]:
    out = bytearray(prev_body if prev_body else b"%PDF-1.4" + eol)
    offsets: dict[int, int] = {}
    for num in sorted(objects):
        offsets[num] = len(out)
        out.extend(f"{num} 0 obj".encode("ascii") + eol)
        out.extend(objects[num])
        out.extend(eol + b"endobj" + eol)
    xref_offset = len(out)
    out.extend(b"xref" + eol)
    if not prev_body:
        max_num = max(offsets)
        out.extend(f"0 {max_num + 1}".encode("ascii") + eol)
        out.extend(b"0000000000 65535 f " + eol)
        for num in range(1, max_num + 1):
            if num in offsets:
                out.extend(f"{offsets[num]:010d} 00000 n ".encode("ascii") + eol)
            else:
                out.extend(b"0000000000 00000 f " + eol)
    else:
        for num in sorted(offsets):
            out.extend(f"{num} 1".encode("ascii") + eol)
            out.extend(f"{offsets[num]:010d} 00000 n ".encode("ascii") + eol)
    prev_entry = (
        f" /Prev {prev_xref_offset}".encode("ascii")
        if prev_xref_offset is not None
        else b""
    )
    size = max(offsets) + 1
    out.extend(
        b"trailer"
        + eol
        + b"<< /Size "
        + str(size).encode("ascii")
        + f" /Root {root_num} 0 R".encode("ascii")
        + prev_entry
        + extra_trailer
        + b" >>"
        + eol
    )
    out.extend(
        b"startxref" + eol + str(xref_offset).encode("ascii") + eol + b"%%EOF" + eol
    )
    return bytes(out), xref_offset


def _simple_pdf(num_pages: int, declared_count: int | None = None) -> bytes:
    count = num_pages if declared_count is None else declared_count
    kids = " ".join(f"{3 + i} 0 R" for i in range(num_pages))
    objects: dict[int, bytes] = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: f"<< /Type /Pages /Count {count} /Kids [{kids}] >>".encode("ascii"),
    }
    for i in range(num_pages):
        objects[3 + i] = (
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 (Helv \\(test\\)) >> >> >>"
        )
    data, _ = _build_pdf(objects)
    return data


def test_media_type_magic_beats_suffix():
    assert metadata.media_type("wrong.jpg", _make_png(10, 10)) == "image/png"
    assert metadata.media_type("wrong.png", _make_jpeg(10, 10)) == "image/jpeg"
    assert metadata.media_type("wrong.bin", _make_gif(4, 4, b"GIF87a")) == "image/gif"
    assert metadata.media_type("wrong.bin", _make_gif(4, 4, b"GIF89a")) == "image/gif"
    assert metadata.media_type("wrong.bin", _make_webp_vp8(8, 8)) == "image/webp"
    wav_head = _make_wav(duration_seconds=0.1)
    assert metadata.media_type("wrong.bin", wav_head) == "audio/wav"
    assert metadata.media_type("wrong.txt", _simple_pdf(1)) == "application/pdf"
    ogg_head = _make_ogg_page(_vorbis_id_header(), 0, header_type=0x02)
    assert metadata.media_type("wrong.bin", ogg_head) == "audio/ogg"
    ftyp_mp4 = _mp4_box(b"ftyp", b"isom\x00\x00\x02\x00isommp41")
    assert metadata.media_type("wrong.txt", ftyp_mp4) == "video/mp4"
    ftyp_m4a = _mp4_box(b"ftyp", b"M4A \x00\x00\x00\x00M4A isom")
    assert metadata.media_type("wrong.mp4", ftyp_m4a) == "audio/mp4"
    ftyp_m4a_compat = _mp4_box(b"ftyp", b"isom\x00\x00\x02\x00isomM4A ")
    assert metadata.media_type("wrong.bin", ftyp_m4a_compat) == "audio/mp4"
    ftyp_mov = _mp4_box(b"ftyp", b"qt  \x00\x00\x02\x00qt  ")
    assert metadata.media_type("wrong.mp4", ftyp_mov) == "video/quicktime"
    assert metadata.media_type("wrong.bin", _make_id3v2(b"\x00" * 10)) == "audio/mpeg"
    assert metadata.media_type("wrong.bin", _mp3_frame_header()) == "audio/mpeg"


def test_media_type_suffix_fallback_and_rejections():
    for suffix, expected in metadata.MEDIA_TYPES.items():
        assert metadata.media_type(f"sample{suffix}", b"") == expected
        assert metadata.media_type(f"SAMPLE{suffix.upper()}", b"plain") == expected
    assert metadata.media_type("notes.unknown", b"hello") == "application/octet-stream"
    assert metadata.media_type("", b"") == "application/octet-stream"
    # Non-MP4 ISO brands such as AVIF and HEIC must not sniff as video/mp4.
    ftyp_avif = _mp4_box(b"ftyp", b"avif\x00\x00\x00\x00avifmif1")
    assert metadata.media_type("pic.bin", ftyp_avif) == "application/octet-stream"
    # AAC ADTS headers (layer == 0) must not sniff as MP3.
    assert metadata.media_type("clip.bin", b"\xff\xf1\x50\x80") == (
        "application/octet-stream"
    )


def test_png_valid_and_hostile(tmp_path: Path):
    good = _write(tmp_path, "ok.png", _make_png(640, 480))
    assert metadata.probe(good, "image/png") == {"width": 640, "height": 480}

    short = _write(tmp_path, "short.png", b"\x89PNG\r\n\x1a\n")
    assert metadata.probe(short, "image/png") == {}

    bad_chunk = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"tEXt", 10, 10)
    assert metadata.probe(_write(tmp_path, "badchunk.png", bad_chunk), "image/png") == (
        {}
    )

    bad_len = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 12, b"IHDR", 10, 10)
    assert metadata.probe(_write(tmp_path, "badlen.png", bad_len), "image/png") == {}

    zero = _write(tmp_path, "zero.png", _make_png(0, 100))
    assert metadata.probe(zero, "image/png") == {}

    huge = _write(tmp_path, "huge.png", _make_png(1_000_001, 10))
    assert metadata.probe(huge, "image/png") == {}


def test_gif_valid_and_hostile(tmp_path: Path):
    g87 = _write(tmp_path, "a.gif", _make_gif(320, 200, b"GIF87a"))
    g89 = _write(tmp_path, "b.gif", _make_gif(65535, 1, b"GIF89a"))
    assert metadata.probe(g87, "image/gif") == {"width": 320, "height": 200}
    assert metadata.probe(g89, "image/gif") == {"width": 65535, "height": 1}

    trunc = _write(tmp_path, "trunc.gif", b"GIF89a\x01\x00")
    assert metadata.probe(trunc, "image/gif") == {}

    zero = _write(tmp_path, "zero.gif", _make_gif(10, 0))
    assert metadata.probe(zero, "image/gif") == {}


def test_webp_variants_and_hostile(tmp_path: Path):
    vp8 = _write(tmp_path, "lossy.webp", _make_webp_vp8(800, 600))
    assert metadata.probe(vp8, "image/webp") == {"width": 800, "height": 600}

    # Scaling bits in the upper two bits of VP8 width/height are masked off.
    vp8_scaled = _write(
        tmp_path, "scaled.webp", _make_webp_vp8(800 | 0xC000, 600 | 0x4000)
    )
    assert metadata.probe(vp8_scaled, "image/webp") == {"width": 800, "height": 600}

    vp8l = _write(tmp_path, "lossless.webp", _make_webp_vp8l(1920, 1080))
    assert metadata.probe(vp8l, "image/webp") == {"width": 1920, "height": 1080}

    vp8x = _write(tmp_path, "extended.webp", _make_webp_vp8x(4096, 2160))
    assert metadata.probe(vp8x, "image/webp") == {"width": 4096, "height": 2160}

    non_key = _write(tmp_path, "nonkey.webp", _make_webp_vp8(100, 100, keyframe=False))
    assert metadata.probe(non_key, "image/webp") == {}

    huge_vp8x = _write(tmp_path, "huge.webp", _make_webp_vp8x(2_000_000, 100))
    assert metadata.probe(huge_vp8x, "image/webp") == {}

    bad_res = _write(
        tmp_path, "badres.webp", _make_webp_vp8x(100, 100, b"\x00\x01\x00")
    )
    assert metadata.probe(bad_res, "image/webp") == {}

    bad_vp8l = bytearray(_make_webp_vp8l(100, 100))
    bad_vp8l[20] = 0x00
    bad_vp8l_path = _write(tmp_path, "badl.webp", bytes(bad_vp8l))
    assert metadata.probe(bad_vp8l_path, "image/webp") == {}

    trunc = _write(tmp_path, "trunc.webp", _make_webp_vp8(100, 100)[:24])
    assert metadata.probe(trunc, "image/webp") == {}


def test_jpeg_valid_and_hostile(tmp_path: Path):
    base = _write(tmp_path, "base.jpg", _make_jpeg(1024, 768, 0xC0))
    assert metadata.probe(base, "image/jpeg") == {"width": 1024, "height": 768}

    prog = _write(tmp_path, "prog.jpg", _make_jpeg(512, 256, 0xC2))
    assert metadata.probe(prog, "image/jpeg") == {"width": 512, "height": 256}

    zero_h = _write(tmp_path, "dnl.jpg", _make_jpeg(512, 0, 0xC0))
    assert metadata.probe(zero_h, "image/jpeg") == {}

    zero_prec = _write(tmp_path, "prec0.jpg", _make_jpeg(512, 256, 0xC0, precision=0))
    assert metadata.probe(zero_prec, "image/jpeg") == {}

    sos_first = _write(tmp_path, "sos.jpg", b"\xff\xd8\xff\xda\x00\x02\x00\x00")
    assert metadata.probe(sos_first, "image/jpeg") == {}

    bad_len = _write(tmp_path, "badlen.jpg", b"\xff\xd8\xff\xe0\x00\x01\xff\xc0")
    assert metadata.probe(bad_len, "image/jpeg") == {}

    trunc_sof = _write(tmp_path, "tsof.jpg", b"\xff\xd8\xff\xc0\x00\x11\x08\x01\x00")
    assert metadata.probe(trunc_sof, "image/jpeg") == {}

    # More markers than the iteration cap must bail out cleanly.
    bomb = b"\xff\xd8" + (
        _jpeg_segment(0xE0, b"") * (metadata.MAX_JPEG_MARKERS + 10)
    )
    assert metadata.probe(_write(tmp_path, "bomb.jpg", bomb), "image/jpeg") == {}


def test_wav_valid_and_hostile(tmp_path: Path):
    wav = _write(tmp_path, "tone.wav", _make_wav(44100, 2, 16, 0.5))
    assert metadata.probe(wav, "audio/wav") == {"duration_seconds": 0.5}

    junk = _wav_chunk(b"JUNK", b"abc")
    reordered = _write(
        tmp_path,
        "reordered.wav",
        _make_wav(8000, 1, 8, 1.25, extra_chunks=junk, data_first=True),
    )
    assert metadata.probe(reordered, "audio/wav") == {"duration_seconds": 1.25}

    # WAVE_FORMAT_EXTENSIBLE with PCM subformat GUID.
    ext_fmt = (
        struct.pack("<HHIIHHHHHI", 0xFFFE, 2, 48000, 192000, 4, 16, 22, 16, 3, 0)[:24]
        + metadata.WAV_EXTENSIBLE_PCM_GUID
    )
    ext_body = _wav_chunk(b"fmt ", ext_fmt) + _wav_chunk(b"data", b"\x00" * 96000)
    ext_wav = b"RIFF" + struct.pack("<I", 4 + len(ext_body)) + b"WAVE" + ext_body
    assert metadata.probe(_write(tmp_path, "ext.wav", ext_wav), "audio/wav") == {
        "duration_seconds": 0.5
    }

    # Non-PCM compressed format (mu-law, format 7) uses declared byte_rate.
    mulaw_body = _wav_chunk(
        b"fmt ", struct.pack("<HHIIHH", 7, 1, 8000, 8000, 1, 8)
    ) + _wav_chunk(b"data", b"\x00" * 4000)
    mulaw_wav = b"RIFF" + struct.pack("<I", 4 + len(mulaw_body)) + b"WAVE" + mulaw_body
    assert metadata.probe(_write(tmp_path, "mulaw.wav", mulaw_wav), "audio/wav") == {
        "duration_seconds": 0.5
    }

    # Lying data chunk size exceeding file size must be rejected.
    lying = (
        b"RIFF"
        + struct.pack("<I", 100)
        + b"WAVE"
        + _wav_chunk(b"fmt ", struct.pack("<HHIIHH", 1, 1, 8000, 8000, 1, 8))
        + b"data"
        + struct.pack("<I", 0xFFFFFFFF)
        + b"\x00" * 16
    )
    assert metadata.probe(_write(tmp_path, "lying.wav", lying), "audio/wav") == {}

    # Inconsistent PCM byte_rate must be rejected.
    bad_rate = (
        b"RIFF"
        + struct.pack("<I", 60)
        + b"WAVE"
        + _wav_chunk(b"fmt ", struct.pack("<HHIIHH", 1, 2, 44100, 1000, 4, 16))
        + _wav_chunk(b"data", b"\x00" * 1000)
    )
    assert metadata.probe(_write(tmp_path, "badrate.wav", bad_rate), "audio/wav") == {}

    # Duplicate fmt chunk must be rejected.
    fmt_chunk = _wav_chunk(b"fmt ", struct.pack("<HHIIHH", 1, 1, 8000, 8000, 1, 8))
    dup_body = fmt_chunk + fmt_chunk + _wav_chunk(b"data", b"\x00" * 8000)
    dup_wav = b"RIFF" + struct.pack("<I", 4 + len(dup_body)) + b"WAVE" + dup_body
    assert metadata.probe(_write(tmp_path, "dup.wav", dup_wav), "audio/wav") == {}

    # Zero-byte data chunk has no valid positive duration.
    empty_data = _write(tmp_path, "empty.wav", _make_wav(8000, 1, 8, 0.0))
    assert metadata.probe(empty_data, "audio/wav") == {}


def test_mp3_xing_vbri_cbr_and_hostile(tmp_path: Path):
    # MPEG 1 stereo Xing header: 100 frames * 1152 / 44100 = 2.612 s.
    xing_payload = b"Xing" + struct.pack(">II", 0x01, 100)
    xing_frame = _make_mp3_frame(
        version_id=3, channel_mode=0, overlay=(36, xing_payload)
    )
    xing_file = _write(tmp_path, "xing.mp3", _make_id3v2(b"\x00" * 20) + xing_frame)
    assert metadata.probe(xing_file, "audio/mpeg") == {"duration_seconds": 2.612}

    # MPEG 2 mono Xing at side-info offset 13: 50 * 576 / 22050 = 1.306 s.
    xing_v2 = _make_mp3_frame(
        version_id=2,
        bitrate_idx=8,
        sr_idx=0,
        channel_mode=3,
        overlay=(13, b"Xing" + struct.pack(">II", 0x01, 50)),
    )
    assert metadata.probe(_write(tmp_path, "v2.mp3", xing_v2), "audio/mpeg") == {
        "duration_seconds": 1.306
    }

    # Info tag with frames flag works like Xing.
    info_frame = _make_mp3_frame(
        sr_idx=1, overlay=(36, b"Info" + struct.pack(">II", 0x01, 100))
    )
    assert metadata.probe(_write(tmp_path, "info.mp3", info_frame), "audio/mpeg") == {
        "duration_seconds": 2.4
    }

    # VBRI header at fixed offset 36: 200 * 1152 / 48000 = 4.8 s.
    vbri_payload = b"VBRI" + struct.pack(">HHHII", 1, 0, 75, 100000, 200)
    vbri_frame = _make_mp3_frame(sr_idx=1, overlay=(36, vbri_payload))
    assert metadata.probe(_write(tmp_path, "vbri.mp3", vbri_frame), "audio/mpeg") == {
        "duration_seconds": 4.8
    }

    # Pure CBR MP3 with ID3v2 footer, zero padding, APEv2, and trailing ID3v1.
    cbr_frames = _make_mp3_frame(bitrate_idx=9, sr_idx=0) * 10
    ape_tag = _make_apev2_tag(b"artist=zero")
    id3v1 = b"TAG" + b"\x00" * 125
    cbr_file = _write(
        tmp_path,
        "cbr.mp3",
        _make_id3v2(b"title", footer=True) + b"\x00\x00" + cbr_frames + ape_tag + id3v1,
    )
    expected = round((len(cbr_frames) * 8.0) / 128000.0, 3)
    assert metadata.probe(cbr_file, "audio/mpeg") == {"duration_seconds": expected}

    # Xing header without frame count marks VBR of unknown duration.
    xing_no_count = _make_mp3_frame(overlay=(36, b"Xing" + struct.pack(">I", 0x00)))
    xing_nc_path = _write(tmp_path, "xing_nocount.mp3", xing_no_count * 3)
    assert metadata.probe(xing_nc_path, "audio/mpeg") == {}

    # VBRI header with zero frames must not fall back to CBR.
    vbri_zero = _make_mp3_frame(
        overlay=(36, b"VBRI" + struct.pack(">HHHII", 1, 0, 0, 0, 0))
    )
    assert metadata.probe(
        _write(tmp_path, "vbri0.mp3", vbri_zero * 2), "audio/mpeg"
    ) == {}

    # Absurd Xing frame count exceeding 1e7 seconds must be rejected.
    huge_xing = _make_mp3_frame(
        overlay=(36, b"Xing" + struct.pack(">II", 0x01, 0xFFFFFFFF))
    )
    assert metadata.probe(_write(tmp_path, "huge.mp3", huge_xing), "audio/mpeg") == {}

    # VBR frames without Xing/VBRI must return {} rather than guess from frame 0.
    vbr_no_header = _make_mp3_frame(bitrate_idx=9) + _make_mp3_frame(bitrate_idx=11)
    assert metadata.probe(_write(tmp_path, "vbr.mp3", vbr_no_header), "audio/mpeg") == (
        {}
    )

    # Truncated CBR file with trailing garbage after frame 0.
    trunc_cbr = _make_mp3_frame(bitrate_idx=9) + b"not-a-frame-header"
    assert metadata.probe(_write(tmp_path, "trunc.mp3", trunc_cbr), "audio/mpeg") == {}

    # ID3v2 header claiming size beyond EOF must be rejected.
    bad_id3 = b"ID3\x04\x00\x00\x01\x00\x00\x00" + b"\x00" * 16
    assert metadata.probe(_write(tmp_path, "badid3.mp3", bad_id3), "audio/mpeg") == {}

    # Non-zero garbage preceding a lone sync header must be rejected.
    stray_sync = b"garbage-bytes" + _make_mp3_frame(bitrate_idx=9)
    assert metadata.probe(_write(tmp_path, "stray.mp3", stray_sync), "audio/mpeg") == {}


def test_ogg_vorbis_opus_large_and_hostile(tmp_path: Path):
    vorbis = (
        _make_ogg_page(_vorbis_id_header(44100), 0, serial=7, seq=0, header_type=0x02)
        + _make_ogg_page(b"audio", -1, serial=7, seq=1, header_type=0x00)
        + _make_ogg_page(b"audio", 88200, serial=7, seq=2, header_type=0x04)
    )
    assert metadata.probe(_write(tmp_path, "v.ogg", vorbis), "audio/ogg") == {
        "duration_seconds": 2.0
    }

    # Opus always uses 48 kHz granule positions minus pre_skip.
    opus = (
        _make_ogg_page(
            _opus_id_header(312, 2, 44100), 0, serial=9, seq=0, header_type=0x02
        )
        + _make_ogg_page(b"opusdata", 48312, serial=9, seq=1, header_type=0x04)
    )
    assert metadata.probe(_write(tmp_path, "o.opus", opus), "audio/opus") == {
        "duration_seconds": 1.0
    }

    # Large Ogg (> 128 KiB) exercises the head+tail scan with decoy "OggS".
    filler_payload = b"OggS" + b"\x11" * 4000
    large_pages = [
        _make_ogg_page(_vorbis_id_header(48000), 0, serial=42, seq=0, header_type=0x02)
    ]
    for i in range(1, 40):
        large_pages.append(
            _make_ogg_page(filler_payload, i * 4800, serial=42, seq=i, header_type=0x00)
        )
    large_pages.append(
        _make_ogg_page(b"end", 240000, serial=42, seq=40, header_type=0x04)
    )
    large_ogg = b"".join(large_pages)
    assert len(large_ogg) > metadata.MAX_OGG_SCAN_BYTES
    assert metadata.probe(_write(tmp_path, "large.ogg", large_ogg), "audio/ogg") == {
        "duration_seconds": 5.0
    }

    # Large chained Ogg (new BOS in tail) must omit duration.
    large_chained = large_ogg + (
        _make_ogg_page(_vorbis_id_header(48000), 0, serial=99, seq=0, header_type=0x02)
        + _make_ogg_page(b"tail", 48000, serial=99, seq=1, header_type=0x04)
    )
    large_ch_path = _write(tmp_path, "large_chained.ogg", large_chained)
    assert metadata.probe(large_ch_path, "audio/ogg") == {}

    # Zero sample rate in Vorbis must be rejected.
    zero_sr = (
        _make_ogg_page(_vorbis_id_header(0), 0, serial=1, seq=0, header_type=0x02)
        + _make_ogg_page(b"x", 44100, serial=1, seq=1, header_type=0x04)
    )
    assert metadata.probe(_write(tmp_path, "zerosr.ogg", zero_sr), "audio/ogg") == {}

    # Opus granule <= pre_skip must be rejected.
    bad_opus = (
        _make_ogg_page(_opus_id_header(1000), 0, serial=1, seq=0, header_type=0x02)
        + _make_ogg_page(b"x", 1000, serial=1, seq=1, header_type=0x04)
    )
    assert metadata.probe(_write(tmp_path, "badopus.ogg", bad_opus), "audio/ogg") == {}

    # Chained Ogg streams reset granules, so probe must omit duration.
    chained = vorbis + (
        _make_ogg_page(_vorbis_id_header(44100), 0, serial=8, seq=0, header_type=0x02)
        + _make_ogg_page(b"more", 44100, serial=8, seq=1, header_type=0x04)
    )
    assert metadata.probe(_write(tmp_path, "chained.ogg", chained), "audio/ogg") == {}

    # Unknown codec and pages with only negative granules must be rejected.
    theora = _make_ogg_page(b"\x80theora" + b"\x00" * 30, 0, serial=1, header_type=0x02)
    assert metadata.probe(_write(tmp_path, "theora.ogg", theora), "audio/ogg") == {}
    neg_only = (
        _make_ogg_page(_vorbis_id_header(44100), -1, serial=1, seq=0, header_type=0x02)
        + _make_ogg_page(b"x", -1, serial=1, seq=1, header_type=0x04)
    )
    assert metadata.probe(_write(tmp_path, "neg.ogg", neg_only), "audio/ogg") == {}

    # Absurd granule exceeding 1e7 seconds must be rejected.
    huge_ogg = (
        _make_ogg_page(_vorbis_id_header(48000), 0, serial=1, seq=0, header_type=0x02)
        + _make_ogg_page(b"x", 10**13, serial=1, seq=1, header_type=0x04)
    )
    assert metadata.probe(_write(tmp_path, "huge.ogg", huge_ogg), "audio/ogg") == {}

    # Truncated Ogg page must be rejected.
    assert metadata.probe(_write(tmp_path, "trunc.ogg", vorbis[:-2]), "audio/ogg") == {}


def test_mp4_m4a_mov_and_hostile(tmp_path: Path):
    ftyp = _mp4_box(b"ftyp", b"isom\x00\x00\x02\x00isom")
    mdat = _mp4_box(b"mdat", b"\x00" * 64, extended=True)
    moov_v0 = _mp4_box(b"moov", _make_mvhd(0, 1000, 12345))
    mp4 = _write(tmp_path, "clip.mp4", ftyp + mdat + moov_v0)
    assert metadata.probe(mp4, "video/mp4") == {"duration_seconds": 12.345}

    moov_v1 = _mp4_box(b"moov", _make_mvhd(1, 90000, 90000 * 3600))
    m4a = _write(tmp_path, "long.m4a", ftyp + moov_v1)
    assert metadata.probe(m4a, "audio/mp4") == {"duration_seconds": 3600.0}

    # QuickTime MOV without ftyp where moov uses size == 0 (extends to EOF).
    mvhd_mov = _make_mvhd(0, 600, 1500)
    mov = _write(tmp_path, "legacy.mov", struct.pack(">I4s", 0, b"moov") + mvhd_mov)
    assert metadata.probe(mov, "video/quicktime") == {"duration_seconds": 2.5}

    # Zero timescale must be rejected.
    zero_ts = _write(
        tmp_path, "zerots.mp4", ftyp + _mp4_box(b"moov", _make_mvhd(0, 0, 1000))
    )
    assert metadata.probe(zero_ts, "video/mp4") == {}

    # Zero or indeterminate duration must be rejected.
    zero_dur = _write(
        tmp_path, "zerodur.mp4", ftyp + _mp4_box(b"moov", _make_mvhd(0, 1000, 0))
    )
    assert metadata.probe(zero_dur, "video/mp4") == {}
    unk_v0 = _write(
        tmp_path, "unk0.mp4", ftyp + _mp4_box(b"moov", _make_mvhd(0, 1000, 0xFFFFFFFF))
    )
    assert metadata.probe(unk_v0, "video/mp4") == {}
    unk_v1 = _write(
        tmp_path,
        "unk1.mp4",
        ftyp + _mp4_box(b"moov", _make_mvhd(1, 1000, 0xFFFFFFFFFFFFFFFF)),
    )
    assert metadata.probe(unk_v1, "video/mp4") == {}

    # Unsupported mvhd version must be rejected.
    bad_ver = _mp4_box(
        b"moov", _mp4_box(b"mvhd", struct.pack(">BBHIIII", 2, 0, 0, 0, 0, 1000, 1000))
    )
    bad_ver_path = _write(tmp_path, "ver2.mp4", ftyp + bad_ver)
    assert metadata.probe(bad_ver_path, "video/mp4") == {}

    # Absurd duration (> 1e7 seconds) must be rejected.
    huge_mp4 = _write(
        tmp_path, "huge.mp4", ftyp + _mp4_box(b"moov", _make_mvhd(1, 1, 20_000_000))
    )
    assert metadata.probe(huge_mp4, "video/mp4") == {}

    # Duplicate mvhd inside moov must be rejected.
    dup_mvhd = _mp4_box(
        b"moov", _make_mvhd(0, 1000, 1000) + _make_mvhd(0, 1000, 2000)
    )
    dup_path = _write(tmp_path, "dup.mp4", ftyp + dup_mvhd)
    assert metadata.probe(dup_path, "video/mp4") == {}

    # Invalid box sizes and truncated moov must be rejected.
    bad_box = _write(tmp_path, "badbox.mp4", struct.pack(">I4s", 4, b"free") + moov_v0)
    assert metadata.probe(bad_box, "video/mp4") == {}
    bad_ext = _write(
        tmp_path, "badext.mp4", struct.pack(">I4sQ", 1, b"free", 12) + moov_v0
    )
    assert metadata.probe(bad_ext, "video/mp4") == {}
    trunc = _write(tmp_path, "trunc.mp4", (ftyp + moov_v0)[:-4])
    assert metadata.probe(trunc, "video/mp4") == {}

    # Box bomb exceeding MAX_MP4_BOXES must bail out cleanly.
    box_bomb = (_mp4_box(b"free", b"") * (metadata.MAX_MP4_BOXES + 5)) + moov_v0
    assert metadata.probe(_write(tmp_path, "bomb.mp4", box_bomb), "video/mp4") == {}


def test_pdf_valid_trees_incremental_and_large(tmp_path: Path):
    doc = _write(tmp_path, "three.pdf", _simple_pdf(3))
    assert metadata.probe(doc, "application/pdf") == {"pages": 3}

    # Multi-level /Pages tree with 4 pages across two child /Pages branches.
    tree_objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 4 /Kids [3 0 R 4 0 R] >>",
        3: b"<< /Type /Pages /Parent 2 0 R /Count 1 /Kids [5 0 R] >>",
        4: b"<< /Type /Pages /Parent 2 0 R /Count 3 /Kids [6 0 R 7 0 R 8 0 R] >>",
        5: b"<< /Type /Page /Parent 3 0 R >>",
        6: b"<< /Type /Page /Parent 4 0 R >>",
        7: b"<< /Type /Page /Parent 4 0 R >>",
        8: b"<< /Type /Page /Parent 4 0 R >>",
    }
    tree_data, _ = _build_pdf(tree_objs)
    tree_path = _write(tmp_path, "tree.pdf", tree_data)
    assert metadata.probe(tree_path, "application/pdf") == {"pages": 4}

    # Indirect /Kids, indirect /Count, CRLF endings, comments, and #xx names.
    ind_objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Ty#70e /Pages % comment\r\n /Count 5 0 R /Kids 6 0 R >>",
        3: b"<< /Type /Pa#67e /Parent 2 0 R >>",
        4: b"<< /Type /Page /Parent 2 0 R >>",
        5: b"2",
        6: b"[3 0 R 4 0 R]",
    }
    ind_data, _ = _build_pdf(ind_objs, eol=b"\r\n")
    ind_path = _write(tmp_path, "indirect.pdf", ind_data)
    assert metadata.probe(ind_path, "application/pdf") == {"pages": 2}

    # Incremental update using /Prev adding a second page.
    base_objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        3: b"<< /Type /Page /Parent 2 0 R >>",
    }
    base_data, base_xref = _build_pdf(base_objs)
    update_objs = {
        2: b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
        4: b"<< /Type /Page /Parent 2 0 R >>",
    }
    inc_data, _ = _build_pdf(
        update_objs,
        root_num=1,
        prev_body=base_data,
        prev_xref_offset=base_xref,
    )
    inc_path = _write(tmp_path, "inc.pdf", inc_data)
    assert metadata.probe(inc_path, "application/pdf") == {"pages": 2}

    # Large PDF (> 2 MiB) with a big dummy stream validates via targeted reads.
    big_stream = (
        b"<< /Length 2200000 >>\nstream\n" + (b"A" * 2_200_000) + b"\nendstream"
    )
    large_objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 2 /Kids [3 0 R 4 0 R] >>",
        3: b"<< /Type /Page /Parent 2 0 R /Contents 5 0 R >>",
        4: b"<< /Type /Page /Parent 2 0 R >>",
        5: big_stream,
    }
    large_data, _ = _build_pdf(large_objs)
    assert len(large_data) > metadata.MAX_PDF_READ_BYTES
    large_path = _write(tmp_path, "large.pdf", large_data)
    assert metadata.probe(large_path, "application/pdf") == {"pages": 2}


def test_pdf_hostile_and_unsupported_cases(tmp_path: Path):
    # Lying /Count higher or lower than actual /Type /Page count.
    lie_hi = _write(tmp_path, "lie_hi.pdf", _simple_pdf(2, 50))
    lie_lo = _write(tmp_path, "lie_lo.pdf", _simple_pdf(3, 1))
    assert metadata.probe(lie_hi, "application/pdf") == {}
    assert metadata.probe(lie_lo, "application/pdf") == {}

    # Lying intermediate /Pages /Count must be rejected even if root matches.
    lie_mid, _ = _build_pdf({
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 2 /Kids [3 0 R] >>",
        3: b"<< /Type /Pages /Parent 2 0 R /Count 99 /Kids [4 0 R 5 0 R] >>",
        4: b"<< /Type /Page /Parent 3 0 R >>",
        5: b"<< /Type /Page /Parent 3 0 R >>",
    })
    lie_mid_path = _write(tmp_path, "liemid.pdf", lie_mid)
    assert metadata.probe(lie_mid_path, "application/pdf") == {}

    # Absurd /Count above MAX_PAGES.
    huge_pdf = _write(tmp_path, "huge.pdf", _simple_pdf(1, metadata.MAX_PAGES + 1))
    assert metadata.probe(huge_pdf, "application/pdf") == {}

    # Duplicate page reference in /Kids.
    dup_data, _ = _build_pdf({
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 2 /Kids [3 0 R 3 0 R] >>",
        3: b"<< /Type /Page /Parent 2 0 R >>",
    })
    dup_path = _write(tmp_path, "dup.pdf", dup_data)
    assert metadata.probe(dup_path, "application/pdf") == {}

    # Cycle in /Pages tree.
    cyc_data, _ = _build_pdf({
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        3: b"<< /Type /Pages /Parent 2 0 R /Count 1 /Kids [2 0 R] >>",
    })
    cyc_path = _write(tmp_path, "cyc.pdf", cyc_data)
    assert metadata.probe(cyc_path, "application/pdf") == {}

    # Encrypted PDF (/Encrypt in trailer or in an earlier /Prev trailer).
    enc_objs = {
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        3: b"<< /Type /Page /Parent 2 0 R >>",
        4: b"<< /Filter /Standard >>",
    }
    enc_data, enc_xref = _build_pdf(enc_objs, extra_trailer=b" /Encrypt 4 0 R")
    enc_path = _write(tmp_path, "enc.pdf", enc_data)
    assert metadata.probe(enc_path, "application/pdf") == {}
    enc_prev_data, _ = _build_pdf(
        {3: b"<< /Type /Page /Parent 2 0 R >>"},
        root_num=1,
        prev_body=enc_data,
        prev_xref_offset=enc_xref,
    )
    enc_prev_path = _write(tmp_path, "enc_prev.pdf", enc_prev_data)
    assert metadata.probe(enc_prev_path, "application/pdf") == {}

    # Hybrid xref with /XRefStm (compressed object streams) must omit pages.
    hybrid_data, _ = _build_pdf(
        {
            1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
            3: b"<< /Type /Page /Parent 2 0 R >>",
        },
        extra_trailer=b" /XRefStm 123",
    )
    hybrid_path = _write(tmp_path, "hybrid.pdf", hybrid_data)
    assert metadata.probe(hybrid_path, "application/pdf") == {}

    # PDF 1.5+ cross-reference stream (startxref points to /Type /XRef object).
    xref_stream_pdf = (
        b"%PDF-1.5\n"
        b"1 0 obj\n<< /Type /ObjStm /N 1 /First 5 /Length 4 >>\n"
        b"stream\ntest\nendstream\nendobj\n"
    )
    xref_off = len(xref_stream_pdf)
    xref_stream_pdf += (
        b"2 0 obj\n<< /Type /XRef /Size 3 /Root 1 0 R /W [1 2 1] /Length 0 >>\n"
        b"stream\n\nendstream\nendobj\n"
        + f"startxref\n{xref_off}\n%%EOF\n".encode("ascii")
    )
    xref_stm_path = _write(tmp_path, "xrefstm.pdf", xref_stream_pdf)
    assert metadata.probe(xref_stm_path, "application/pdf") == {}

    # /Kids pointing to a /Type /ObjStm object must be rejected.
    objstm_kid, _ = _build_pdf({
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        3: b"<< /Type /ObjStm /N 1 /First 0 >>",
    })
    objstm_path = _write(tmp_path, "objstm.pdf", objstm_kid)
    assert metadata.probe(objstm_path, "application/pdf") == {}

    # /Prev cycle in xref chain must terminate cleanly.
    prev_cyc_base, first_xref = _build_pdf({
        1: b"<< /Type /Catalog /Pages 2 0 R >>",
        2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        3: b"<< /Type /Page /Parent 2 0 R >>",
    })
    prev_cyc_data, _ = _build_pdf(
        {3: b"<< /Type /Page /Parent 2 0 R >>"},
        root_num=1,
        prev_body=prev_cyc_base,
        prev_xref_offset=first_xref,
    )
    # Rewrite the first trailer's /Root to also point /Prev at itself.
    self_prev, _ = _build_pdf(
        {
            1: b"<< /Type /Catalog /Pages 2 0 R >>",
            2: b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
            3: b"<< /Type /Page /Parent 2 0 R >>",
        },
        extra_trailer=f" /Prev {first_xref}".encode("ascii"),
    )
    self_prev_path = _write(tmp_path, "prevcyc.pdf", self_prev)
    assert metadata.probe(self_prev_path, "application/pdf") == {}
    prev_ok_path = _write(tmp_path, "prevok.pdf", prev_cyc_data)
    assert metadata.probe(prev_ok_path, "application/pdf") == {"pages": 1}

    # Trailing non-whitespace garbage after %%EOF must be rejected.
    polyglot = _simple_pdf(1) + b"TRAILING_GARBAGE"
    poly_path = _write(tmp_path, "poly.pdf", polyglot)
    assert metadata.probe(poly_path, "application/pdf") == {}

    # Excessively deep /Pages chain exceeding MAX_PDF_TREE_DEPTH.
    depth = metadata.MAX_PDF_TREE_DEPTH + 5
    deep_objs: dict[int, bytes] = {1: b"<< /Type /Catalog /Pages 2 0 R >>"}
    for i in range(depth):
        node_num = 2 + i
        parent_part = f" /Parent {node_num - 1} 0 R" if i > 0 else ""
        deep_objs[node_num] = (
            f"<< /Type /Pages{parent_part} /Count 1 /Kids [{node_num + 1} 0 R] >>"
        ).encode("ascii")
    deep_objs[2 + depth] = (
        f"<< /Type /Page /Parent {1 + depth} 0 R >>".encode("ascii")
    )
    deep_data, _ = _build_pdf(deep_objs)
    deep_path = _write(tmp_path, "deep.pdf", deep_data)
    assert metadata.probe(deep_path, "application/pdf") == {}


def test_probe_never_raises_and_returns_json_ready(tmp_path: Path):
    garbage = _write(tmp_path, "garbage.bin", b"\x00\xfe\xed\xfa\xce" * 20)
    empty = _write(tmp_path, "empty.bin", b"")
    missing = tmp_path / "does_not_exist.png"

    all_types = sorted(set(metadata.MEDIA_TYPES.values()))
    for mt in all_types + ["application/octet-stream", "", "text/plain"]:
        assert metadata.probe(garbage, mt) == {}
        assert metadata.probe(empty, mt) == {}
        assert metadata.probe(missing, mt) == {}
        assert metadata.probe(tmp_path, mt) == {}

    # Parameterized and uppercase media types still dispatch cleanly.
    png = _write(tmp_path, "ok.png", _make_png(32, 16))
    result = metadata.probe(png, "IMAGE/PNG; charset=binary")
    assert result == {"width": 32, "height": 16}
    assert json.loads(json.dumps(result)) == result

    # Invalid argument types still never raise.
    assert metadata.probe(png, None) == {}
    assert metadata.probe(None, "image/png") == {}
