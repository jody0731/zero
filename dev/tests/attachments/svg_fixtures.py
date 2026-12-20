"""SVG data for testing attachment safety across delivery paths."""

SVG_LICENSE_BYTES = (5_000, 66_000)
WHITESPACE_PADDED_SVG = b" \t\r\n" * 16_384 + b"<svg/>"
COMMENTED_XML = b"<!--c-->" * 500 + b"<root/>"


def svg_with_license(license_bytes):
    return (
        b'<?xml version="1.0"?>\n<!--'
        + b"c" * license_bytes
        + b'-->\n<svg xmlns="http://www.w3.org/2000/svg">fixture text</svg>'
    )
