from __future__ import annotations

import json
from pathlib import Path

import pytest

pymupdf = pytest.importorskip("pymupdf")
pytest.importorskip("PIL")

from vn_report_pipeline.config import load_config  # noqa: E402
from vn_report_pipeline.metadata import MetadataRepository  # noqa: E402
from vn_report_pipeline.storage import LocalStorage  # noqa: E402
from vn_report_pipeline.textbuild import BuildAborted, TextBuildService  # noqa: E402
from vn_report_pipeline.vlm_ocr import (  # noqa: E402
    OcrServerError,
    PageOcr,
    Region,
    _deduplicate,
    ink_ratio,
    is_degenerate,
    otsl_to_text,
)

FONT = Path("C:/Windows/Fonts/arial.ttf")
VIETNAMESE = (
    "Công ty cổ phần tiếp tục đầu tư và phát triển hoạt động kinh doanh trong năm "
    "tài chính, đảm bảo lợi ích của cổ đông và người lao động."
)
VNI = "Coâng ty coå phaàn tieáp tuïc ñaàu tö vaø phaùt trieån hoaït ñoäng kinh doanh. " * 2


class FakeServer:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.calls = 0

    def ensure_running(self, timeout: float = 0) -> None:
        self.calls += 1
        if self.fail and self.calls > 1:
            raise BuildAborted("server down")

    def healthy(self) -> bool:
        return not self.fail


class FakeRecognizer:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.pages = 0

    def recognize_pages(self, images):
        if self.error is not None:
            raise self.error
        self.pages += len(images)
        return [
            PageOcr(body=VIETNAMESE if ink_ratio(image) > 0.002 else "", furniture=["Trang 4"])
            for image in images
        ]


def _pdf(path: Path) -> None:
    document = pymupdf.open()
    good = document.new_page()
    good.insert_textbox(pymupdf.Rect(40, 40, 560, 400), VIETNAMESE * 2, fontfile=str(FONT),
                        fontname="arial", fontsize=11)
    legacy = document.new_page()
    legacy.insert_textbox(pymupdf.Rect(40, 40, 560, 400), VNI * 2, fontfile=str(FONT),
                          fontname="arial", fontsize=11)
    document.new_page()  # blank
    scan = document.new_page()  # ink without a text layer, like a scan
    scan.draw_rect(pymupdf.Rect(60, 60, 500, 300), color=(0, 0, 0), fill=(0, 0, 0))
    document.save(path)
    document.close()


@pytest.fixture
def setup(tmp_path: Path):
    if not FONT.exists():
        pytest.skip("Arial is needed to embed Vietnamese text")
    config_path = tmp_path / "configs" / "vn.yaml"
    config_path.parent.mkdir()
    config_path.write_text(
        "storage:\n  root_directory: ../VN_DATA\n"
        "dataset:\n  expected_documents: 2\n"
        "ocr:\n  enabled: false\n"
        "vlm_ocr:\n  documents_in_flight: 2\n  max_attempts: 2\n",
        encoding="utf-8",
    )
    config = load_config(config_path)
    storage = LocalStorage(config.storage.root_directory)
    storage.ensure_layout()
    repository = MetadataRepository(config.database_path)
    repository.initialize()
    connection = repository.connection
    connection.execute(
        "INSERT INTO datasets VALUES(1,'zenodo','1','1.0.0','','t','cc-by-4.0',NULL,'{}','now')"
    )
    connection.execute(
        "INSERT INTO runs VALUES(1,1,2010,2010,'fp','{}','SUCCESS','now',NULL,NULL,NULL)"
    )
    for ordinal, document_id in enumerate(("AAA_2010_x", "BBB_2010_y")):
        relative = f"raw/annual-reports/{document_id[:3]}/2010/{document_id}.pdf"
        storage.resolve(relative).parent.mkdir(parents=True, exist_ok=True)
        _pdf(storage.resolve(relative))
        connection.execute(
            "INSERT INTO companies VALUES(?,?,'now','now')", (document_id[:3], document_id[:3])
        )
        connection.execute(
            "INSERT INTO documents VALUES(?,1,?,?,?,2010,'a','m','f',1,'s','OK',NULL,"
            "'SUCCESS','SUCCESS','NOT_REQUIRED','SUCCESS',4,0,'now',NULL)",
            (document_id, document_id, document_id[:3], document_id[:3]),
        )
        connection.execute("INSERT INTO run_documents VALUES(1,?,?,0)", (document_id, ordinal))
        connection.execute(
            "INSERT INTO artifacts VALUES(?,'PDF','',?,1,'c','SUCCESS','now','now',NULL)",
            (document_id, relative),
        )
    connection.commit()
    yield config, repository, storage
    repository.__exit__()


def _service(setup, recognizer, server=None) -> TextBuildService:
    config, repository, storage = setup
    return TextBuildService(config, repository, storage,
                            recognizer_factory=lambda: recognizer, server=server or FakeServer())


def test_build_text_routes_each_page_and_resumes(setup) -> None:
    config, repository, storage = setup
    recognizer = FakeRecognizer()

    assert _service(setup, recognizer).run(1) == (2, 0)

    row = repository.connection.execute(
        "SELECT * FROM document_texts WHERE document_id='AAA_2010_x'"
    ).fetchone()
    assert row["status"] == "SUCCESS" and row["attempts"] == 1
    assert (row["native_pages"], row["transcoded_pages"], row["ocr_pages"], row["blank_pages"]) == (
        1, 1, 1, 1,
    )
    pages = [json.loads(line) for line in storage.resolve(row["pages_path"]).open(encoding="utf-8")]
    assert [page["page_number"] for page in pages] == [1, 2, 3, 4]
    assert [page["method"] for page in pages] == ["native", "transcoded-vni", "blank", "ocr-vlm"]
    assert "Công ty cổ phần tiếp tục đầu tư" in pages[1]["text"]
    assert pages[3]["furniture"] == ["Trang 4"]
    text = storage.resolve(row["text_path"]).read_text(encoding="utf-8")
    assert text.count("<<<PAGE ") == 4 and "Trang 4" not in text
    assert recognizer.pages == 4  # two documents x (blank + scan) pages, nothing else

    assert _service(setup, FakeRecognizer()).run(1) == (0, 0)  # resumable no-op


def test_failures_spend_attempts_until_capped_then_retry_failed_resets(setup) -> None:
    config, repository, storage = setup
    broken = FakeRecognizer(RuntimeError("model crashed"))

    assert _service(setup, broken).run(1) == (0, 2)
    assert _service(setup, broken).run(1) == (0, 2)
    assert _service(setup, broken).run(1) == (0, 0)  # max_attempts=2 reached
    counts = repository.text_build_counts(1, "text-v3", 2)
    assert counts["failed_final"] == 2 and counts["pending"] == 0

    assert _service(setup, FakeRecognizer()).run(1, retry_failed=True) == (2, 0)


def test_ocr_server_outage_aborts_without_spending_attempts(setup) -> None:
    config, repository, storage = setup
    service = _service(setup, FakeRecognizer(OcrServerError("connection refused")),
                       server=FakeServer(fail=True))

    with pytest.raises(BuildAborted):
        service.run(1)

    rows = repository.connection.execute(
        "SELECT status, attempts FROM document_texts ORDER BY document_id"
    ).fetchall()
    assert [tuple(row) for row in rows] == [("PENDING", 0), ("PENDING", 0)]


def test_unreadable_pdf_fails_only_that_document(setup) -> None:
    config, repository, storage = setup
    storage.resolve("raw/annual-reports/BBB/2010/BBB_2010_y.pdf").write_bytes(b"%PDF-1.4 garbage")

    assert _service(setup, FakeRecognizer()).run(1) == (1, 1)
    failed = repository.text_build_failures(1, "text-v3")
    assert [row["document_id"] for row in failed] == ["BBB_2010_y"]
    assert "PDF" in failed[0]["last_error"]


def test_otsl_table_conversion_handles_merged_and_multiline_cells() -> None:
    otsl = "<fcel>TT<fcel>Chỉ tiêu<lcel><nl><fcel>1<fcel>Doanh\\nthu<fcel>100<nl><ecel><ecel><fcel>5<nl>"
    # The merged cell keeps an empty placeholder so columns stay aligned.
    assert otsl_to_text(otsl) == "TT\tChỉ tiêu\t\n1\tDoanh thu\t100\n\t\t5"


def test_degenerate_detection_allows_dense_tables_but_catches_loops() -> None:
    dense = " ".join(f"{n:,}" for n in range(100_000, 103_000))  # a page of numbers
    assert not is_degenerate(dense, 1600, 2200)
    assert is_degenerate("công ty " * 400, 1600, 60)  # far more text than one line holds
    assert is_degenerate("ab" * 2000, 1600, 2200)  # repetition loop


def test_ink_ratio_distinguishes_blank_from_grey_scans() -> None:
    from PIL import Image, ImageDraw

    blank = Image.new("RGB", (1700, 2200), (235, 235, 235))
    grey_text = blank.copy()
    draw = ImageDraw.Draw(grey_text)
    for y in range(100, 2100, 40):
        draw.line((100, y, 1600, y), fill=(120, 120, 120), width=2)
    assert ink_ratio(blank) == 0
    assert ink_ratio(grey_text) > 0.002


def test_nested_layout_regions_are_read_once() -> None:
    outer = Region("text", (0, 0, 1000, 400), 0.9, 1)
    inner = Region("text", (10, 10, 990, 200), 0.6, 2)
    picture = Region("image", (0, 500, 1000, 900), 0.95, 3)
    caption = Region("figure_title", (20, 520, 900, 560), 0.8, 4)
    assert _deduplicate([outer, inner, picture, caption]) == [outer, picture, caption]


def test_documents_in_flight_at_a_crash_rerun_alone_first(setup) -> None:
    import threading

    config, repository, storage = setup
    repository.connection.execute(
        "INSERT INTO document_texts(document_id,profile,status,attempts) "
        "VALUES('BBB_2010_y','text-v3','RUNNING',1)"
    )
    repository.connection.commit()
    active, peak, order = 0, 0, []
    lock = threading.Lock()

    class Tracking(FakeRecognizer):
        def recognize_pages(self, images):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(peak, active)
            try:
                return super().recognize_pages(images)
            finally:
                with lock:
                    active -= 1

    service = _service(setup, Tracking())
    original = service._process_document

    def process(item):
        order.append(item["document_id"])
        return original(item)

    service._process_document = process
    assert service.run(1) == (2, 0)
    assert order[0] == "BBB_2010_y" and peak == 1


def test_supervisor_restarts_crashed_worker_without_resetting_attempts(monkeypatch) -> None:
    import argparse
    import subprocess

    from vn_report_pipeline import cli

    calls = []
    codes = iter([0xC0000374, 0])

    class FakeWorker:
        def __init__(self, command) -> None:
            calls.append(command)
            self.code = next(codes)

        def wait(self, timeout=None):
            return self.code

    monkeypatch.setattr(subprocess, "Popen", FakeWorker)
    monkeypatch.setattr("time.sleep", lambda _: None)
    args = argparse.Namespace(config=Path("c.yaml"), run_id=1, limit=None, no_audit=False,
                              document_ids=None, retry_failed=True, recheck=False)

    assert cli._supervise_build(args) == 0
    assert len(calls) == 2
    assert "--retry-failed" in calls[0] and "--retry-failed" not in calls[1]
    assert "--worker" in calls[1]


def test_native_layer_with_stripped_diacritics_is_sent_to_ocr() -> None:
    from vn_report_pipeline.config import VlmOcrConfig
    from vn_report_pipeline.textbuild import native_candidate

    stripped = ("Cong ty co phan thuc pham Cholimex dinh huong phat trien cac muc tieu "
                "chu yeu cua cong ty trong nam tai chinh va ke hoach kinh doanh. ") * 3
    proper = ("Công ty cổ phần thực phẩm Cholimex định hướng phát triển các mục tiêu "
              "chủ yếu của công ty trong năm tài chính và kế hoạch kinh doanh. ") * 3

    assert native_candidate(stripped, VlmOcrConfig())[3] is False
    assert native_candidate(proper, VlmOcrConfig())[3] is True


def test_short_text_over_large_image_uses_ocr_only_when_it_reads_more() -> None:
    from vn_report_pipeline.textbuild import choose_verified, needs_verification

    stamp = "Digitally signed by CÔNG TY CỔ PHẦN MAY THANH TRÌ"
    assert needs_verification(stamp, 0.95) and not needs_verification(stamp, 0.2)
    letter = PageOcr(body=stamp + " " + VIETNAMESE * 8, furniture=[])
    assert choose_verified((stamp, "native", 1.0), letter)[1] == "ocr-vlm"
    same = PageOcr(body=stamp, furniture=[])
    assert choose_verified((stamp, "native", 1.0), same)[:2] == (stamp, "native")


def test_rebuild_reuses_previous_ocr_pages(setup) -> None:
    config, repository, storage = setup
    assert _service(setup, FakeRecognizer()).run(1) == (2, 0)
    repository.requeue_text_build(1, "text-v3", ["AAA_2010_x", "BBB_2010_y"])
    second = FakeRecognizer()

    assert _service(setup, second).run(1) == (2, 0)
    assert second.pages == 0  # blank and scan pages reused, native re-extracted


def test_unwrap_native_joins_paragraph_wraps_and_drops_edge_page_numbers() -> None:
    from vn_report_pipeline.textbuild import unwrap_native

    page = (
        "12\nBÁO CÁO THƯỜNG NIÊN\nCông ty tiếp tục đầu tư vào\nhệ thống quản trị và\n"
        "phát triển nguồn nhân lực.\n- mở rộng thị trường\n- tăng doanh thu\n"
        "Doanh thu\t100\t200\n- 13 -"
    )
    assert unwrap_native(page) == (
        "\nBÁO CÁO THƯỜNG NIÊN\nCông ty tiếp tục đầu tư vào hệ thống quản trị và "
        "phát triển nguồn nhân lực.\n- mở rộng thị trường\n- tăng doanh thu\n"
        "Doanh thu\t100\t200\n"
    )


def test_verified_native_page_is_not_reused_once_rules_reject_it(setup) -> None:
    from vn_report_pipeline.textbuild import _is_native_method

    assert _is_native_method("native") and _is_native_method("transcoded-vni")
    assert not _is_native_method("native-fallback")
    assert not _is_native_method("transcoded-vni-render-failed")
