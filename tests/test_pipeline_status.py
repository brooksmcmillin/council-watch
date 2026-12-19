import fcntl
import hashlib
import os
from collections.abc import Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import Mock

import anthropic
import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from council_meetings import notifier, scheduler, scraper, summarizer
from council_meetings.config import city, settings
from council_meetings.db import get_db
from council_meetings.main import app
from council_meetings.models import Base, Document, Meeting, Subscriber

EMPTY_LISTING = '<span id="section10"><ul class="years"></ul></span>'
PRIVATE_FIXTURE = "private-fixture"


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    url = f"sqlite:///{tmp_path / 'pipeline.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)
    monkeypatch.setattr(scraper, "SessionLocal", factory)
    monkeypatch.setattr(summarizer, "SessionLocal", factory)
    monkeypatch.setattr(notifier, "notify_new_summaries", Mock(return_value=0))
    monkeypatch.setattr(city, "escribe_base_url", "")
    monkeypatch.setattr(settings, "llm_mode", "direct")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    yield url
    engine.dispose()


def read_status(url: str) -> dict:
    # Open an independent engine/session on the same database as a restarted app would.
    engine = create_engine(url)

    def database() -> Iterator[Session]:
        with Session(engine) as db:
            yield db

    app.dependency_overrides[get_db] = database
    try:
        with_http = TestClient(app)
        assert with_http.get("/health").json() == {"status": "ok"}
        assert with_http.get("/").status_code == 200
        response = with_http.get("/health/pipeline")
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert "private-fixture" not in response.text
        return response.json()
    finally:
        app.dependency_overrides.pop(get_db)
        engine.dispose()


def test_pipeline_status_records_degradation_recovery_and_noop(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    initial = read_status(database)
    assert (
        initial["scrape"]
        == initial["summary"]
        == {
            "status": "never_run",
            "last_attempt_at": None,
            "last_success_at": None,
            "last_error_at": None,
            "last_error_class": None,
            "eligible_pending": None,
        }
    )
    with summarizer.SessionLocal() as db:
        meeting = Meeting(
            date=date(2026, 11, 11), title="Council", civicplus_id="1", url_date_slug="1"
        )
        db.add(meeting)
        db.flush()
        for text in ("private-fixture: minutes", "private-fixture: agenda", ""):
            db.add(
                Document(
                    meeting_id=meeting.id,
                    doc_type="agenda",
                    source_url="/agenda",
                    text_content=text,
                )
            )
        db.add(
            Subscriber(
                email="private-fixture@example.test",
                confirmation_token=PRIVATE_FIXTURE,
                unsubscribe_token=PRIVATE_FIXTURE,
            )
        )
        db.commit()

    def source(_: httpx.Request) -> httpx.Response:
        return httpx.Response(source_status, text=source_text)

    source_status, source_text = 503, "private-fixture: upstream body"
    monkeypatch.setattr(
        scraper, "_client", lambda: httpx.Client(transport=httpx.MockTransport(source))
    )
    provider = Mock()
    monkeypatch.setattr(summarizer, "summarize_text", provider)
    scheduler.run_pipeline()
    provider.assert_not_called()
    degraded = read_status(database)
    assert degraded["scrape"]["status"] == "failed"
    assert degraded["scrape"]["last_error_class"] == "source_fetch"
    assert degraded["summary"]["status"] == "unconfigured"
    assert degraded["summary"]["last_error_class"] == "summary_configuration"
    assert degraded["summary"]["eligible_pending"] == 2
    for stage in degraded.values():
        assert stage["last_success_at"] is None
        attempted = datetime.fromisoformat(stage["last_attempt_at"])
        errored = datetime.fromisoformat(stage["last_error_at"])
        assert attempted.tzinfo == errored.tzinfo == UTC
        assert attempted <= errored

    source_status, source_text = 200, EMPTY_LISTING
    monkeypatch.setattr(settings, "anthropic_api_key", "private-fixture: key")
    provider.side_effect = [
        anthropic.APIConnectionError(request=httpx.Request("POST", "https://private-fixture.test")),
        "private-fixture: committed summary",
    ]
    scheduler.run_pipeline()
    partial = read_status(database)
    assert partial["scrape"]["status"] == "succeeded"  # Successful empty scrape.
    assert partial["scrape"]["last_success_at"] >= partial["scrape"]["last_attempt_at"]
    assert partial["scrape"]["last_error_at"] == degraded["scrape"]["last_error_at"]
    assert partial["summary"]["status"] == "failed"
    assert partial["summary"]["last_success_at"] is None
    assert partial["summary"]["eligible_pending"] == 1
    assert partial["summary"]["last_error_class"] == "provider_error"
    assert partial["summary"]["last_error_at"] > degraded["summary"]["last_error_at"]
    with summarizer.SessionLocal() as db:
        failed, saved, unavailable = db.query(Document).order_by(Document.id).all()
        assert failed.summary is None and failed.summary_failed
        assert saved.summary == "private-fixture: committed summary" and not saved.summary_failed
        assert unavailable.summary is None and not unavailable.summary_failed

    provider.side_effect = None
    provider.return_value = "Recovered summary"
    scheduler.run_pipeline()
    recovered = read_status(database)["summary"]
    assert recovered["status"] == "succeeded"
    assert recovered["last_success_at"] >= recovered["last_attempt_at"]
    assert recovered["last_error_at"] == partial["summary"]["last_error_at"]
    assert recovered["eligible_pending"] == 0
    assert provider.call_count == 3
    with summarizer.SessionLocal() as db:
        assert db.query(Document).filter_by(summary_failed=True).count() == 0

    scheduler.run_pipeline()
    noop = read_status(database)["summary"]
    assert noop["status"] == "succeeded"
    assert noop["eligible_pending"] == 0
    assert noop["last_success_at"] > recovered["last_success_at"]
    assert noop["last_error_at"] == recovered["last_error_at"]
    assert noop["last_error_class"] == "provider_error"
    assert provider.call_count == 3

    source_text = "<html><title>Not the agenda listing</title></html>"
    scheduler.run_pipeline()
    scrape = read_status(database)["scrape"]
    assert scrape["status"] == "failed"
    assert scrape["last_error_class"] == "source_fetch"
    assert scrape["last_success_at"] < scrape["last_attempt_at"]


def assert_writer_locked(url: str) -> None:
    database_path = Path(url.removeprefix("sqlite:///"))
    lock_path = database_path.with_name(database_path.name + ".pipeline.lock")
    with lock_path.open("r") as lock, pytest.raises(BlockingIOError):
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize(
    ("bad_listing", "historical_meetings"),
    [
        (None, []),
        ("<h3 class='noMargin' id='broken'>Bad date</h3>", []),
        (
            "<h3 class='noMargin' id='broken'>Bad date</h3>"
            "<h3 class='noMargin' id='_11142026-4'>Valid historical meeting</h3>",
            ["4"],
        ),
        ("<span id='section11'><h3 class='noMargin' id='_11132026-3'>Other board</h3></span>", []),
    ],
)
def test_scrape_keeps_valid_item_when_a_document_or_listing_fails(
    database: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    bad_listing: str | None,
    historical_meetings: list[str],
) -> None:
    listing = (
        '<h3 class="noMargin" id="_11112026-1"></h3><a name="1">Saved Council Meeting</a>'
        '<h3 class="noMargin" id="_11122026-2"></h3><a name="2">Missing PDF Meeting</a>'
    )

    def source(request: httpx.Request) -> httpx.Response:
        assert_writer_locked(database)
        if request.method == "POST":
            return httpx.Response(200, text=bad_listing or EMPTY_LISTING)
        if request.url.path.endswith(("_11112026-1", "_11142026-4")):
            return httpx.Response(200, content=b"%PDF-fixture")
        if request.url.path.endswith("_11122026-2"):
            return httpx.Response(503)
        return httpx.Response(200, text=listing)

    monkeypatch.setattr(settings, "pdf_storage_dir", str(tmp_path / "pdfs"))
    monkeypatch.setattr(scraper, "DOWNLOAD_DELAY", 0)
    monkeypatch.setattr(
        scraper, "_client", lambda: httpx.Client(transport=httpx.MockTransport(source))
    )
    expected_docs = 1 + len(historical_meetings)
    assert scraper.scrape_meetings(years=[2025]).new_documents == expected_docs
    scrape = read_status(database)["scrape"]
    assert scrape["status"] == "failed"
    assert scrape["last_error_class"] == ("source_fetch" if bad_listing else "document_ingest")
    assert scrape["last_success_at"] is None
    with scraper.SessionLocal() as db:
        assert [m.civicplus_id for m in db.query(Meeting).order_by(Meeting.id)] == [
            "1",
            "2",
            *historical_meetings,
        ]
        assert db.query(Document).count() == expected_docs


@pytest.mark.parametrize(("equal_mtime", "empty_refresh"), [(False, False), (True, True)])
def test_scrape_preserves_old_summary_on_failed_refresh_and_recovers_interrupted_replacement(
    database: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    equal_mtime: bool,
    empty_refresh: bool,
) -> None:
    class Interruption(BaseException):
        pass

    monkeypatch.setattr(city, "escribe_base_url", "https://portal.example.test")
    portal_document = {
        "civicplus_id": "1",
        "date": date(2026, 11, 11),
        "title": "Council",
        "url_date_slug": "1",
        "agenda_url": "https://portal.example.test/agenda.pdf",
        "agenda_html_url": "https://portal.example.test/agenda.html",
        "minutes_url": None,
        "video_url": None,
    }
    monkeypatch.setattr(scraper, "fetch_escribe_meetings", lambda *_: [portal_document])
    monkeypatch.setattr(settings, "pdf_storage_dir", str(tmp_path / "pdfs"))
    monkeypatch.setattr(scraper, "DOWNLOAD_DELAY", 0)
    content = b"%PDF-before"
    pdf_status = 200
    head_length: int | None = len(content)
    gets = 0

    def source(request: httpx.Request) -> httpx.Response:
        nonlocal gets
        if request.url.path.endswith("agenda.pdf"):
            if request.method == "HEAD":
                headers = {} if head_length is None else {"Content-Length": str(head_length)}
                return httpx.Response(200, headers=headers)
            gets += 1
            return httpx.Response(pdf_status, content=content)
        assert not request.url.path.endswith("agenda.html")  # Keep the already saved PDF.
        return httpx.Response(200, text=EMPTY_LISTING)

    monkeypatch.setattr(
        scraper, "_client", lambda: httpx.Client(transport=httpx.MockTransport(source))
    )
    scraper.scrape_meetings()
    first_success = read_status(database)["scrape"]["last_success_at"]
    assert first_success is not None
    original_hash = hashlib.sha256(content).hexdigest()
    saved_at = datetime(2026, 1, 1, tzinfo=UTC)
    with scraper.SessionLocal() as db:
        doc = db.query(Document).one()
        pdf = Path(doc.pdf_path or "")
        doc.created_at = saved_at
        doc.summary = "Saved summary"
        db.commit()

    original_bytes = content
    head_length = len(original_bytes) + 1
    if empty_refresh:
        content = b""
    else:
        pdf_status = 503
    scraper.scrape_meetings()
    failed = read_status(database)["scrape"]
    assert failed["status"] == "failed"
    assert failed["last_error_class"] == "document_ingest"
    assert failed["last_success_at"] == first_success
    assert pdf.read_bytes() == original_bytes
    with scraper.SessionLocal() as db:
        doc = db.query(Document).one()
        assert doc.summary == "Saved summary"
        if equal_mtime:
            # Also exercise a document awaiting its first summary at interruption.
            doc.summary = None
            db.commit()

    original_download = scraper.download_pdf

    def download_then_interrupt(client: httpx.Client, url: str, path: Path) -> tuple[str, int]:
        original_download(client, url, path)
        if equal_mtime:
            os.utime(path, (saved_at.timestamp(), saved_at.timestamp()))
        raise Interruption

    content, head_length, pdf_status = b"%PDF-revise", None, 200
    with monkeypatch.context() as patch:
        patch.setattr(scraper, "download_pdf", download_then_interrupt)
        with pytest.raises(Interruption):
            scraper.scrape_meetings()
    assert pdf.read_bytes() == content
    with scraper.SessionLocal() as db:
        assert db.query(Document).one().pdf_hash == original_hash
    interrupted = read_status(database)["scrape"]
    assert interrupted["status"] == "running"
    assert interrupted["last_success_at"] == first_success

    monkeypatch.setattr(settings, "anthropic_api_key", PRIVATE_FIXTURE)
    provider = Mock(return_value="Revised summary")
    monkeypatch.setattr(summarizer, "summarize_pdf", provider)
    if equal_mtime:
        assert summarizer.summarize_unsummarized() == 0
        provider.assert_not_called()
        summary = read_status(database)["summary"]
        assert summary["last_error_class"] == "summary_source"
        assert summary["eligible_pending"] == 1

    head_length = len(content)
    assert scraper.scrape_meetings().revised_documents == 1
    assert gets == 4  # Replay fetched the revised bytes despite the matching HEAD size.
    with scraper.SessionLocal() as db:
        doc = db.query(Document).one()
        assert doc.pdf_hash == hashlib.sha256(content).hexdigest()
        assert doc.summary is None
    recovered = read_status(database)["scrape"]
    assert recovered["status"] == "succeeded"
    assert recovered["last_success_at"] > first_success
    assert summarizer.summarize_unsummarized() == 1
    assert read_status(database)["summary"]["status"] == "succeeded"
    provider.assert_called_once()


@pytest.mark.parametrize("corrupt", [False, True])
def test_summary_interruption_keeps_last_scan_and_next_real_attempt_recovers(
    database: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, corrupt: bool
) -> None:
    class Interruption(BaseException):
        pass

    source = tmp_path / "not-downloaded.pdf"
    with summarizer.SessionLocal() as db:
        meeting = Meeting(
            date=date(2026, 11, 11), title="Council", civicplus_id="1", url_date_slug="1"
        )
        db.add(meeting)
        db.flush()
        doc = Document(
            meeting_id=meeting.id, doc_type="agenda", source_url="/agenda", pdf_path=str(source)
        )
        db.add(doc)
        db.commit()
        doc_id = doc.id

    monkeypatch.setattr(settings, "anthropic_api_key", PRIVATE_FIXTURE)
    if corrupt:
        source.write_bytes(b"%PDF-1.7\nnot a valid PDF")
    request_pdf = Mock()
    monkeypatch.setattr(summarizer, "_request_pdf", request_pdf)
    assert summarizer.summarize_unsummarized() == 0
    request_pdf.assert_not_called()
    failed = read_status(database)["summary"]
    assert failed["last_error_class"] == "summary_source"
    assert failed["eligible_pending"] == 1
    assert failed["last_success_at"] is None

    def interrupt(*_: str) -> str:
        assert_writer_locked(database)
        during = read_status(database)["summary"]
        assert during["status"] == "running"
        assert during["eligible_pending"] == 1
        assert during["last_error_at"] == failed["last_error_at"]
        assert during["last_success_at"] is None
        raise Interruption

    source.write_bytes(b"%PDF-fixture")
    with summarizer.SessionLocal() as db:
        doc = db.get(Document, doc_id)
        assert doc is not None
        db.add(
            Document(
                meeting_id=doc.meeting_id,
                doc_type="minutes",
                source_url="/minutes",
                pdf_path=str(source),
            )
        )
        db.commit()
    provider = Mock(side_effect=interrupt)
    monkeypatch.setattr(summarizer, "summarize_pdf", provider)
    with pytest.raises(Interruption):
        summarizer.summarize_unsummarized()
    interrupted = read_status(database)["summary"]
    assert interrupted["status"] == "running"
    assert interrupted["eligible_pending"] == 1
    assert interrupted["last_attempt_at"] > failed["last_attempt_at"]
    assert interrupted["last_success_at"] is None
    with summarizer.SessionLocal() as db:
        doc = db.get(Document, doc_id)
        assert doc is not None and doc.summary_failed and doc.summary is None

    provider.side_effect = None
    provider.return_value = "Recovered summary"
    assert summarizer.summarize_unsummarized() == 2
    recovered = read_status(database)["summary"]
    assert recovered["status"] == "succeeded"
    assert (
        recovered["last_success_at"]
        >= recovered["last_attempt_at"]
        > interrupted["last_attempt_at"]
    )
    assert recovered["eligible_pending"] == 0
    with summarizer.SessionLocal() as db:
        doc = db.get(Document, doc_id)
        assert doc is not None and not doc.summary_failed and doc.summary == "Recovered summary"


def test_summary_internal_failure_keeps_snapshot(
    database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        summarizer, "_summarize_documents", Mock(side_effect=RuntimeError("private-fixture"))
    )
    with pytest.raises(RuntimeError):
        summarizer.summarize_unsummarized()
    state = read_status(database)["summary"]
    assert state["status"] == "failed"
    assert state["last_error_class"] == "summary_internal"
    assert state["last_error_at"] >= state["last_attempt_at"]
    assert state["last_success_at"] is None
    assert state["eligible_pending"] is None
