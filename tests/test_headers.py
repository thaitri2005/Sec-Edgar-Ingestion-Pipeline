from __future__ import annotations

from pathlib import PurePosixPath

from sec_edgar_pipeline.headers import HeaderExtractionService, parse_sec_header
from sec_edgar_pipeline.metadata import MetadataRepository
from sec_edgar_pipeline.models import (
    ArtifactKind,
    ArtifactResult,
    DiscoverySelection,
    DiscoveredFiling,
    FilingDownloadResult,
    Status,
)
from sec_edgar_pipeline.storage import LocalStorageBackend


HEADER = b"""<SEC-DOCUMENT>0001494387-14-000012.txt : 20140328
<SEC-HEADER>0001494387-14-000012.hdr.sgml : 20140328
ACCESSION NUMBER:\t\t0001494387-14-000012
CONFORMED SUBMISSION TYPE:\t10-K
FILER:

\tCOMPANY DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tAlly Auto Receivables Trust 2010-2
\t\tCENTRAL INDEX KEY:\t\t\t0001494387
\t\tSTANDARD INDUSTRIAL CLASSIFICATION:\tASSET-BACKED SECURITIES [6189]
\t\tSTATE OF INCORPORATION:\t\t\tDE
\t\tFISCAL YEAR END:\t\t\t1231

\tFORMER COMPANY:\t
\t\tFORMER CONFORMED NAME:\tOld Trust Name

FILER:

\tCOMPANY DATA:\t
\t\tCOMPANY CONFORMED NAME:\t\t\tAlly Auto Assets LLC
\t\tCENTRAL INDEX KEY:\t\t\t1477336
</SEC-HEADER>
<DOCUMENT>
<TYPE>10-K
<TEXT>FILER:
COMPANY CONFORMED NAME: not a header
</TEXT></DOCUMENT>
"""


def test_parse_sec_header_returns_every_coregistrant() -> None:
    entities = parse_sec_header(HEADER)

    assert [entity.cik for entity in entities] == ["0001494387", "0001477336"]
    first, second = entities
    assert first.role == "FILER" and first.position == 0
    assert first.company_name == "Ally Auto Receivables Trust 2010-2"
    assert first.sic == "6189"
    assert first.state_of_incorporation == "DE"
    assert first.fiscal_year_end == "1231"
    assert second.sic is None and second.position == 1


def test_header_extraction_is_checkpointed(app_config, logger) -> None:
    storage = LocalStorageBackend(app_config.storage.root_directory)
    storage.ensure_layout()
    accession = "0001494387-14-000012"
    path = PurePosixPath(f"raw/10-K/0001477336/2014/{accession}.txt")
    stored = storage.write_atomic(path, (HEADER,), "sha256")
    with MetadataRepository(app_config.database_path) as repository:
        repository.initialize()
        selection = DiscoverySelection("10-K", 2014, 2014, "ALL", frozenset(), "fp")
        run_id = repository.create_run(selection, 10, app_config.snapshot())
        repository.add_discovered_filing(
            run_id,
            DiscoveredFiling(
                accession, "0001477336", "Ally Auto Assets LLC", "10-K", "10-K",
                "2014-03-28", None, "https://example.test/index.html",
                "https://example.test/submission.txt",
            ),
            0,
            10,
        )
        repository.save_download_result(
            FilingDownloadResult(
                accession,
                "0001477336",
                None,
                (
                    ArtifactResult(
                        ArtifactKind.TXT, Status.SUCCESS, f"{accession}.txt", "u",
                        path.as_posix(), stored.file_size, stored.checksum, 0,
                    ),
                    ArtifactResult(
                        ArtifactKind.HTML, Status.NOT_AVAILABLE, "x.txt", "u",
                        None, None, None, 0,
                    ),
                ),
            )
        )
        service = HeaderExtractionService(repository, storage, logger)

        assert service.run(run_id) == (1, 0)
        assert service.run(run_id) == (0, 0)
        rows = repository.connection.execute(
            "SELECT cik, sic FROM filing_entities ORDER BY position"
        ).fetchall()
        assert [tuple(row) for row in rows] == [("0001494387", "6189"), ("0001477336", None)]
