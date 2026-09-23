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
