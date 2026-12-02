from __future__ import annotations

from sec_edgar_pipeline.text_processing import extract_primary_text
from vn_report_pipeline.quality import inspect_normalized_text


def test_extract_primary_text_selects_form_and_removes_markup() -> None:
    submission = b"""<SEC-DOCUMENT>
<DOCUMENT><TYPE>10-K<SEQUENCE>1<TEXT>
<html><head><style>noise</style></head><body>
<div style="display:none">duplicate hidden fact</div>
<h1>Annual &amp; Report</h1><p>Main business discussion.</p>
<script>ignored()</script><table><tr><td>Revenue</td><td>100</td></tr></table>
</body></html></TEXT></DOCUMENT>
<DOCUMENT><TYPE>EX-99<TEXT><p>Exhibit text must not appear.</p></TEXT></DOCUMENT>
</SEC-DOCUMENT>"""

    text = extract_primary_text(submission, "10-K")

    assert "Annual & Report" in text
    assert "Main business discussion." in text
    assert "Revenue" in text
    assert "duplicate hidden fact" not in text
    assert "Exhibit text" not in text
    assert "ignored" not in text
    assert "<p>" not in text


def test_extract_primary_text_rejects_missing_primary_form() -> None:
    submission = b"<DOCUMENT><TYPE>EX-99<TEXT>Exhibit only</TEXT></DOCUMENT>"

    try:
        extract_primary_text(submission, "8-K")
    except ValueError as error:
        assert "Primary 8-K document not found" in str(error)
    else:
        raise AssertionError("missing primary form was accepted")


def test_extract_primary_text_recovers_legacy_unclosed_head() -> None:
    submission = b"""<DOCUMENT><TYPE>10-K<TEXT>
    <html><head><title>Legacy filing</title><body>
    <h1>FORM 10-K</h1><p>Visible annual report discussion.</p>
    </body></html></TEXT></DOCUMENT>"""

    text = extract_primary_text(submission, "10-K")

    assert "Visible annual report discussion." in text
    assert "Legacy filing" not in text


def test_extract_primary_text_accepts_numbered_amendment_type() -> None:
    submission = b"""<DOCUMENT><TYPE>10-K/A.2<TEXT>
    <html><body><p>Second amended annual report.</p></body></html>
    </TEXT></DOCUMENT>"""

    assert "Second amended annual report." in extract_primary_text(
        submission, "10-K/A"
    )


def test_vietnam_quality_accepts_clean_pages() -> None:
    text = (
        "<<<PAGE 1>>>\nBáo cáo thường niên với nội dung hoạt động kinh doanh rõ ràng.\n"
        "<<<PAGE 2>>>\nCông ty tiếp tục đầu tư và phát triển trong năm tài chính.\n"
    )

    result = inspect_normalized_text(text, expected_pages=2)

    assert result["status"] == "PASS"
    assert result["bad_pages"] == 0


def test_vietnam_quality_excludes_repeated_scrambled_layout() -> None:
    long_line = " ".join(["doanh nghiệp báo cáo tài chính"] * 100)
    text = "".join(
        f"<<<PAGE {number}>>>\n{long_line}\n" for number in range(1, 4)
    )

    result = inspect_normalized_text(text, expected_pages=3)

    assert result["status"] == "EXCLUDE"
    assert result["flags"]["extreme_line_length"] == 3


def test_vietnam_quality_excludes_binary_looking_text() -> None:
    garbage = "ÿ" * 120
    text = "".join(
        f"<<<PAGE {number}>>>\n{garbage}\n" for number in range(1, 4)
    )

    result = inspect_normalized_text(text, expected_pages=3)

    assert result["status"] == "EXCLUDE"
    assert result["flags"]["encoding_or_binary_garbage"] == 3


def test_extract_primary_text_treats_html_source_newlines_as_spaces() -> None:
    submission = b"""<DOCUMENT><TYPE>10-K<TEXT>
<html><body><p>We deployed machine
learning models for fraud
detection.</p><p>Second paragraph.</p><pre>col1   col2
1      2</pre></body></html></TEXT></DOCUMENT>"""

    text = extract_primary_text(submission, "10-K")

    assert "We deployed machine learning models for fraud detection." in text
    assert "Second paragraph." in text
    assert "col1 col2\n1 2" in text


def test_extract_primary_text_keeps_plain_text_layout_and_drops_sgml_tags() -> None:
    submission = b"""<DOCUMENT><TYPE>10-K<TEXT>
<PAGE>
ITEM 1. BUSINESS

The Company makes widgets.
<TABLE>
<S>          <C>
Revenue      100
</TABLE>
</TEXT></DOCUMENT>"""

    text = extract_primary_text(submission, "10-K")

    assert "ITEM 1. BUSINESS\n\nThe Company makes widgets." in text
    assert "Revenue 100" in text
    assert "<PAGE>" not in text and "<S>" not in text


def test_extract_primary_text_decodes_cp1252_legacy_documents() -> None:
    submission = (
        b"<DOCUMENT><TYPE>10-K<TEXT><p>The Company\x92s \x93AI\x94 strategy"
        b"</p></TEXT></DOCUMENT>"
    )

    text = extract_primary_text(submission, "10-K")

    assert "The Company\u2019s \u201cAI\u201d strategy" in text
    assert "\ufffd" not in text


def test_extract_primary_text_appends_10k_annual_report_exhibit() -> None:
    submission = b"""<DOCUMENT><TYPE>10-K<TEXT><p>See Exhibit 13 for MD&amp;A.</p></TEXT></DOCUMENT>
<DOCUMENT><TYPE>EX-13<TEXT><p>Management discussion of operations.</p></TEXT></DOCUMENT>
<DOCUMENT><TYPE>EX-21<TEXT><p>Subsidiaries list.</p></TEXT></DOCUMENT>"""

    text = extract_primary_text(submission, "10-K")
    primary, exhibit = text.split("<<<EXHIBIT EX-13>>>")

    assert "See Exhibit 13 for MD&A." in primary
    assert "Management discussion of operations." in exhibit
    assert "Subsidiaries" not in text
    assert "<<<EXHIBIT" not in extract_primary_text(
        submission.replace(b"10-K<TEXT>", b"10-Q<TEXT>"), "10-Q"
    )


def test_vietnam_quality_ignores_layout_padding_and_isolated_bad_pages() -> None:
    padded = "Báo cáo thường niên" + " " * 3000 + "hoạt động kinh doanh."
    body = "Công ty tiếp tục đầu tư và phát triển trong năm tài chính."
    text = f"<<<PAGE 1>>>\n{padded}\n" + "".join(
        f"<<<PAGE {number}>>>\n{body}\n" for number in range(2, 41)
    ) + "<<<PAGE 41>>>\n\n"

    result = inspect_normalized_text(text, expected_pages=41, unresolved_pages=1)

    assert result["status"] == "PASS"
    assert "extreme_line_length" not in result["flags"]
    assert result["flags"]["sparse_page"] == 1


def test_vietnam_quality_flags_legacy_font_encodings() -> None:
    vni = "COÂNG TY COÅ PHAÀN GIAO NHAÄN VAÄN TAÛI. Thoâng ñieäp cuûa chuû tòch HÑQT. " * 4
    text = "".join(f"<<<PAGE {number}>>>\n{vni}\n" for number in range(1, 4))

    result = inspect_normalized_text(text, expected_pages=3)

    assert result["status"] == "EXCLUDE"
    assert result["flags"]["legacy_vni_encoding"] == 3


def test_extract_primary_text_appends_every_text_ex13_part_and_skips_pdf_copies() -> None:
    submission = b"""<DOCUMENT><TYPE>10-K<TEXT><p>See the annual report to shareholders.</p></TEXT></DOCUMENT>
<DOCUMENT><TYPE>EX-13<FILENAME>ar.pdf<TEXT><PDF>
begin 644 ar.pdf
M)5!$1BTQ+C0*
</PDF></TEXT></DOCUMENT>
<DOCUMENT><TYPE>EX-13.1<TEXT><p>Letter to shareholders.</p></TEXT></DOCUMENT>
<DOCUMENT><TYPE>EX-13.2<TEXT><p>Management discussion.</p></TEXT></DOCUMENT>"""

    text = extract_primary_text(submission, "10-K")

    assert "<<<EXHIBIT EX-13.1>>>" in text and "<<<EXHIBIT EX-13.2>>>" in text
    assert text.index("Letter to shareholders") < text.index("Management discussion")
    assert "begin 644" not in text and "<<<EXHIBIT EX-13>>>" not in text


def test_extract_primary_text_decodes_each_document_separately() -> None:
    submission = (
        "<DOCUMENT><TYPE>10-K<TEXT><p>The Company\u2019s AI strategy covers fraud detection."
        "</p></TEXT></DOCUMENT>".encode()
        + b"<DOCUMENT><TYPE>EX-99<TEXT><p>legacy \x92quote\x92</p></TEXT></DOCUMENT>"
    )

    assert "Company\u2019s AI strategy" in extract_primary_text(submission, "10-K")


def test_hidden_void_element_does_not_swallow_following_text() -> None:
    submission = b"""<DOCUMENT><TYPE>10-K<TEXT><html><body>
<p>Before.<img src="x.gif" style="display:none"> Visible after image.</p>
<p>Next paragraph.</p></body></html></TEXT></DOCUMENT>"""

    text = extract_primary_text(submission, "10-K")

    assert "Visible after image." in text and "Next paragraph." in text
