import datetime as dt

from sqlalchemy import JSON, Boolean, Date, DateTime, ForeignKey, Integer, Text, false, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class Meeting(Base):
    __tablename__ = "meetings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    date: Mapped[dt.date] = mapped_column(Date, nullable=False, index=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    civicplus_id: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    url_date_slug: Mapped[str] = mapped_column(Text, nullable=False)
    agenda_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    minutes_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    video_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    documents: Mapped[list["Document"]] = relationship(
        back_populates="meeting", cascade="all, delete-orphan"
    )


class Document(Base):
    __tablename__ = "documents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    meeting_id: Mapped[int] = mapped_column(Integer, ForeignKey("meetings.id"), nullable=False)
    doc_type: Mapped[str] = mapped_column(Text, nullable=False)  # "agenda" or "minutes"
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    pdf_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    pdf_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Public HTML fallback when the portal's PDF endpoint is unavailable.
    text_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Byte size of the stored PDF, used as a cheap HEAD pre-check signal to
    # skip re-downloading unchanged source PDFs (see scraper.ensure_document).
    pdf_size: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_model: Mapped[str | None] = mapped_column(Text, nullable=True)
    # Fingerprint of the selected source declined by the summarization provider.
    summary_refused_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    summary_failed: Mapped[bool] = mapped_column(Boolean, server_default=false(), nullable=False)
    summarized_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    # Set when the source PDF was re-fetched and found to differ from the
    # previously stored copy. Drives a "Revised" indicator in notifications.
    revised_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    notified_email: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    email_delivered_to: Mapped[list[str]] = mapped_column(
        JSON, default=list, server_default="[]", nullable=False
    )
    notified_bluesky: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )

    meeting: Mapped["Meeting"] = relationship(back_populates="documents")

    @property
    def source_notice(self) -> str:
        if self.text_content is not None:
            return (
                "Based on public HTML text; linked attachments and staff reports are not included."
            )
        return ""


class Subscriber(Base):
    __tablename__ = "subscribers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    # Opaque per-subscriber token embedded in one-click unsubscribe links.
    unsubscribe_token: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    # New signups must prove control of the mailbox before receiving meeting mail.
    confirmation_token: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    unsubscribed_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)


class ScrapeLog(Base):
    __tablename__ = "scrape_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    finished_at: Mapped[dt.datetime | None] = mapped_column(DateTime, nullable=True)
    meetings_found: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    new_documents: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    revised_documents: Mapped[int] = mapped_column(
        Integer, server_default="0", default=0, nullable=False
    )
    errors: Mapped[str | None] = mapped_column(Text, nullable=True)


class PipelineStage(Base):
    __tablename__ = "pipeline_stage"

    stage: Mapped[str] = mapped_column(Text, primary_key=True)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    last_attempt_at: Mapped[dt.datetime] = mapped_column(DateTime, nullable=False)
    last_success_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    last_error_at: Mapped[dt.datetime | None] = mapped_column(DateTime)
    last_error_class: Mapped[str | None] = mapped_column(Text)
    eligible_pending: Mapped[int | None] = mapped_column(Integer)
