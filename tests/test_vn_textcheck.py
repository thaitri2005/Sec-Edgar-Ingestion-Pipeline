from __future__ import annotations

from types import SimpleNamespace

from vn_report_pipeline.config import NormalizationConfig
from vn_report_pipeline.processing import _normalize_pages
from vn_report_pipeline.textcheck import split_glued_syllables, vietnamese_issues


UNICODE = (
    "Tăng cường công tác quản trị doanh nghiệp, tiền lương và việc quân sự của "
    "Công ty cổ phần trong năm tài chính được thực hiện theo kế hoạch. "
) * 3


def test_vietnamese_issues_accepts_unicode_and_english() -> None:
    english = "The Company continued to invest in its core business this year. " * 5
    assert vietnamese_issues(UNICODE) == set()
    assert vietnamese_issues(UNICODE.upper()) == set()
    assert vietnamese_issues(english) == set()


def test_vietnamese_issues_detects_legacy_and_stripped_text() -> None:
    tcvn3 = "C«ng ty cæ phÇn x©y dùng. B¸o c¸o th−êng niªn n¨m 2014 cña c«ng ty. " * 4
    vni = "Coâng ty coå phaàn. Baùo caùo thöôøng nieân naêm 2010 cuûa coâng ty. " * 4
    stripped = "Loi nhuan sau thue cua cong ty trong nam tai chinh va cac chi tieu. " * 4

    assert "legacy_tcvn3_encoding" in vietnamese_issues(tcvn3)
    assert "legacy_vni_encoding" in vietnamese_issues(vni)
    assert "vietnamese_without_diacritics" in vietnamese_issues(stripped)


def test_split_glued_syllables_only_splits_impossible_sequences() -> None:
    assert split_glued_syllables("quản trịdoanh nghiệp, nhân sựvà vềCông ty, Điều lệ16") == (
        "quản trị doanh nghiệp, nhân sự và về Công ty, Điều lệ 16"
    )
    untouched = "quản lý tốc độ việc làm NGHIỆP VietinBank thương mại"
    assert split_glued_syllables(untouched) == untouched


def test_normalize_pages_keeps_ranges_and_body_lines() -> None:
    header = "CÔNG TY CỔ PHẦN ABC"
    pages = [
        f"{header}\nGiai đoạn 2014-\n2019 và kỹ-\nthuật, re-\nport.\n{header} là đơn vị\nTrang {n}"
        for n in range(1, 5)
    ]

    config = SimpleNamespace(normalization=NormalizationConfig())
    normalized = _normalize_pages(pages, config)

    assert all(not page.startswith(header) for page in normalized)
    assert all(f"{header} là đơn vị" in page for page in normalized)
    assert "2014-\n2019" in normalized[0]
    assert "kỹ-\nthuật" in normalized[0]
    assert "report." in normalized[0]


def test_normalize_pages_turns_symbol_font_bullets_into_bullets() -> None:
    config = SimpleNamespace(normalization=NormalizationConfig())
    assert _normalize_pages(["\uf0b7 Doanh thu\n\uf076 Lợi nhuận"], config) == [
        "\u2022 Doanh thu\n\u2022 Lợi nhuận"
    ]
