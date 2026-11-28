from __future__ import annotations

import unicodedata

import pytest

from vn_report_pipeline.vietnamese import (
    _TCVN3,
    _decode_tcvn3,
    _decode_vni,
    detect_legacy_encoding,
    is_valid_syllable,
    syllable_validity,
    transcode_legacy,
)


UNICODE = (
    "Tăng cường công tác quản trị doanh nghiệp, tiền lương và việc quân sự của "
    "Công ty cổ phần trong năm tài chính được thực hiện theo kế hoạch. Đại hội "
    "đồng cổ đông thường niên đã thông qua quyết định chia cổ tức, giữ vững "
    "thị phần và khuyến khích người lao động. "
) * 3
ENGLISH = (
    "The Company continued to invest in its core business this year, and the "
    "Board of Directors approved the dividend policy. ROA improved again. "
) * 3
SOFT_HYPHEN = chr(0xAD)  # TCVN3 code point for ư
TONES = tuple(chr(c) for c in (0x301, 0x300, 0x309, 0x303, 0x323))  # sắc huyền hỏi ngã nặng
CIRCUMFLEX, BREVE, MINUS = chr(0x302), chr(0x306), chr(0x2212)


# --------------------------------------------------------------- syllables


@pytest.mark.parametrize(
    "word",
    [
        "a", "ăn", "ấy", "ở", "uống", "ước", "yêu", "uy", "oằn",
        "người", "được", "nghiệp", "nghe", "ghi", "kỹ", "kiến", "của", "mưa",
        "quả", "quân", "quý", "quí", "quyết", "quốc", "thuở", "khuya", "khuỷu",
        "gì", "gìn", "giếng", "giữa", "giá",
        "hoà", "hòa", "thuỷ", "thủy", "khoẻ", "hoạch", "Nguyễn", "huỳnh",
        "tốt", "tột", "ách", "boong", "the",
        "NGHIỆP", "ĐƯỢC", "QUYẾT", "GIỮA", "KHUỶU", "Đồng",
    ],
)  # fmt: skip
def test_valid_syllables(word: str) -> None:
    assert is_valid_syllable(word)


@pytest.mark.parametrize(
    "word",
    [
        # stop finals c/ch/p/t take only sắc or nặng
        "tôt", "tồt", "tổt", "tõt", "àch", "kat",
        # spelling rules: k/gh/ngh before i e ê y, c/g/ng elsewhere
        "cế", "ka", "ghá", "ngi", "ge", "qa",
        # impossible rhymes and nuclei
        "ă", "â", "onh", "ơng", "iên", "cơng",
        # two tones, tone on a final glide or on the u of qu, misplaced in iê
        "áà", "maĩ", "qúy", "tíên", "hòan",
        # legacy fonts, glued syllables, non-Vietnamese letters
        "Coâng", "C«ng", "trịdoanh", "tổchức", "company", "fax", "",
    ],
)  # fmt: skip
def test_invalid_syllables(word: str) -> None:
    assert not is_valid_syllable(word)


def test_valid_syllable_accepts_decomposed_input() -> None:
    assert is_valid_syllable(unicodedata.normalize("NFD", "người"))
    assert is_valid_syllable(unicodedata.normalize("NFD", "QUYẾT"))


# ------------------------------------------------------------------ metric


def test_syllable_validity_scores_clean_vietnamese() -> None:
    stats = syllable_validity(UNICODE + " Công ty TNHH, HĐQT, ROA và VietinBank.")
    assert set(stats) >= {
        "tokens", "alphabetic_tokens", "vietnamese_valid", "ascii_word", "invalid", "ratio",
    }  # fmt: skip
    assert stats["ratio"] > 0.95
    assert stats["invalid"] == 0
    assert stats["ascii_share"] < 0.1


def test_syllable_validity_treats_english_as_ascii_not_garbage() -> None:
    stats = syllable_validity(ENGLISH)
    assert stats["invalid"] == 0
    assert stats["ascii_word"] > stats["vietnamese_valid"]
    assert stats["ascii_share"] > 0.5


@pytest.mark.parametrize(
    "garbage", ["thudng ni6n", "C«ng", "Coâng", "quản trịdoanh", "tổchức"]
)
def test_syllable_validity_penalises_ocr_garbage(garbage: str) -> None:
    clean = syllable_validity(UNICODE)
    noisy = syllable_validity(UNICODE + " " + garbage)
    assert noisy["invalid"] > clean["invalid"]
    assert noisy["ratio"] < clean["ratio"]


def test_syllable_validity_ignores_numbers_and_codes() -> None:
    stats = syllable_validity("2009 1.868.418 m3 CO2 H2O 15/04/2010 -- ...")
    assert stats["alphabetic_tokens"] == 0
    assert stats["ratio"] == 0.0


# ---------------------------------------------------------------- TCVN3


@pytest.mark.parametrize(
    ("legacy", "expected"),
    [
        ("C«ng ty cæ phÇn", "Công ty cổ phần"),
        ("B¸o c¸o th−êng niªn n¨m 2014", "Báo cáo thường niên năm 2014"),
        ("Héi ®ång qu¶n trÞ", "Hội đồng quản trị"),
        ("Lîi nhuËn sau thuÕ", "Lợi nhuận sau thuế"),
        ("Tæng gi¸m ®èc", "Tổng giám đốc"),
        ("x©y dùng vµ ph¸t triÓn", "xây dựng và phát triển"),
        ("§¹i héi ®ång cæ ®«ng", "Đại hội đồng cổ đông"),
        ("Thµnh phè Hå ChÝ Minh, ViÖt Nam", "Thành phố Hồ Chí Minh, Việt Nam"),
        (f"D{SOFT_HYPHEN}îc phÈm cöu long", "Dược phẩm cửu long"),
        # .VnTimeH capital fonts reuse the lowercase code points
        ("C¤NG TY Cæ PHÇN D¦îC PHÈM", "CÔNG TY CỔ PHẦN DƯỢC PHẨM"),
        ("B¸O C¸O TH¦êNG NI£N", "BÁO CÁO THƯỜNG NIÊN"),
        ("C¤NG TY Cæ PHÇN D−îc phÈm cöu long - dcl", "CÔNG TY CỔ PHẦN Dược phẩm cửu long - dcl"),
    ],
)
def test_transcode_tcvn3(legacy: str, expected: str) -> None:
    assert transcode_legacy(legacy, "tcvn3") == expected


def test_tcvn3_table_covers_every_vietnamese_letter() -> None:
    letters = set("aăâeêioôơuưy")
    for base in "aăâeêioôơuưy":
        for tone in TONES:
            letters.add(unicodedata.normalize("NFC", base + tone))
    letters |= set("đĂÂÊÔƠƯĐ")
    letters -= set("aeiouy")  # plain ASCII vowels are themselves in TCVN3
    encode = {unicode: legacy for legacy, unicode in _TCVN3.items() if legacy != MINUS}
    assert letters <= set(encode)
    for letter in letters:
        assert _decode_tcvn3(encode[letter]) == letter


# ------------------------------------------------------------------- VNI


@pytest.mark.parametrize(
    ("legacy", "expected"),
    [
        ("Coâng ty coå phaàn", "Công ty cổ phần"),
        ("Baùo caùo thöôøng nieân naêm 2010", "Báo cáo thường niên năm 2010"),
        ("Hoäi ñoàng quaûn trò", "Hội đồng quản trị"),
        ("Lôïi nhuaän sau thueá", "Lợi nhuận sau thuế"),
        ("Toång giaùm ñoác", "Tổng giám đốc"),
        ("xaây döïng vaø phaùt trieån", "xây dựng và phát triển"),
        ("Maïng löôùi hoaït ñoäng", "Mạng lưới hoạt động"),
        ("Caùc chæ tieâu chính", "Các chỉ tiêu chính"),
        ("Ñaïi hoäi ñoàng coå ñoâng", "Đại hội đồng cổ đông"),
        ("THOÂNG ÑIEÄP CUÛA CHUÛ TÒCH HÑQT", "THÔNG ĐIỆP CỦA CHỦ TỊCH HĐQT"),
        ("BAÙO CAÙO THÖÔØNG NIEÂN", "BÁO CÁO THƯỜNG NIÊN"),
        ("TOÅNG COÂNG TY XAÂY DÖÏNG", "TỔNG CÔNG TY XÂY DỰNG"),
        # accent glyphs extracted one letter late
        ("tanêg tröônûg", "tăng trưởng"),
    ],
)
def test_transcode_vni(legacy: str, expected: str) -> None:
    assert transcode_legacy(legacy, "vni") == expected


def test_vni_decoder_covers_every_vietnamese_letter() -> None:
    def nfc(text: str) -> str:
        return unicodedata.normalize("NFC", text)

    for base in "aeiouyAEIOUY":
        for tone, key in zip(TONES, "ùøûõï"):
            assert _decode_vni(base + key) == nfc(base + tone)
            assert _decode_vni(base + key.upper()) == nfc(base + tone)
    for base in "aeoAEO":
        assert _decode_vni(base + "â") == nfc(base + CIRCUMFLEX)
        for tone, key in zip(TONES, "áàåãä"):
            assert _decode_vni(base + key) == nfc(base + CIRCUMFLEX + tone)
    for base in "aA":
        assert _decode_vni(base + "ê") == nfc(base + BREVE)
        for tone, key in zip(TONES, "éèúüë"):
            assert _decode_vni(base + key) == nfc(base + BREVE + tone)
    for legacy, letter in (("ô", "ơ"), ("Ô", "Ơ"), ("ö", "ư"), ("Ö", "Ư")):
        assert _decode_vni(legacy) == letter
        for tone, key in zip(TONES, "ùøûõï"):
            assert _decode_vni(legacy + key) == nfc(letter + tone)
    assert _decode_vni("ñÑ") == "đĐ"
    assert _decode_vni("íìæóòî") == "íìỉĩịỵ"


# ------------------------------------------------------------ mixed pages


def test_mixed_vni_page_keeps_unicode_lines_and_words() -> None:
    page = (
        "Ký bởi: CÔNG TY CỔ PHẦN XÂY DỰNG HÒA BÌNH\n"
        "Ngày ký: 15.04.2010 08:30\n"
        "Coâng ty coå phaàn xaây döïng Hoøa Bình\n"
        "Toång doanh thu thuaàn cả hệ thống: 1.868 tyû ñoàng\n"
        "The Company reported ROA of 5%.\n"
    )
    assert transcode_legacy(page, "vni") == (
        "Ký bởi: CÔNG TY CỔ PHẦN XÂY DỰNG HÒA BÌNH\n"
        "Ngày ký: 15.04.2010 08:30\n"
        "Công ty cổ phần xây dựng Hòa Bình\n"
        "Tổng doanh thu thuần cả hệ thống: 1.868 tỷ đồng\n"
        "The Company reported ROA of 5%.\n"
    )


def test_mixed_tcvn3_page_keeps_unicode_lines() -> None:
    page = (
        "Người ký: Nguyễn Văn Ánh, Tổng giám đốc\n"
        "C«ng ty cæ phÇn d−îc phÈm cöu long\n"
        "«Tầm nhìn» và sứ mệnh – giá trị cốt lõi\n"
    )
    assert transcode_legacy(page, "tcvn3") == (
        "Người ký: Nguyễn Văn Ánh, Tổng giám đốc\n"
        "Công ty cổ phần dược phẩm cửu long\n"
        "«Tầm nhìn» và sứ mệnh – giá trị cốt lõi\n"
    )


@pytest.mark.parametrize("encoding", ["tcvn3", "vni"])
def test_transcode_leaves_unicode_and_english_unchanged(encoding: str) -> None:
    assert transcode_legacy(UNICODE, encoding) == UNICODE
    assert transcode_legacy(UNICODE.upper(), encoding) == UNICODE.upper()
    assert transcode_legacy(ENGLISH, encoding) == ENGLISH


def test_transcode_rejects_unknown_encoding() -> None:
    with pytest.raises(ValueError):
        transcode_legacy("abc", "viqr")


# -------------------------------------------------------------- detection


def test_detect_legacy_encoding() -> None:
    tcvn3 = "C«ng ty cæ phÇn x©y dùng. B¸o c¸o th−êng niªn n¨m 2014 cña c«ng ty. " * 4
    vni = "Coâng ty coå phaàn. Baùo caùo thöôøng nieân naêm 2010 cuûa coâng ty. " * 4
    assert detect_legacy_encoding(tcvn3) == "tcvn3"
    assert detect_legacy_encoding(vni) == "vni"
    assert detect_legacy_encoding(UNICODE + vni) == "vni"


@pytest.mark.parametrize("text", [UNICODE, UNICODE.upper(), ENGLISH, "", "2009 1.868.418"])
def test_detect_legacy_encoding_returns_none_for_unicode_and_english(text: str) -> None:
    assert detect_legacy_encoding(text) is None
