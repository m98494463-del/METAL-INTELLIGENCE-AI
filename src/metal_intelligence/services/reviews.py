"""سرویس تصمیم بازبینی با هویت احراز‌شده و تاریخچهٔ ممیزی.

لایهٔ احراز هویت بالادستی باید امضای توکن را اعتبارسنجی کند و فقط claims معتبر
(issuer و subject) را به این سرویس بدهد. این سرویس هرگز شناسهٔ بازبین را از
یک فیلد دلخواه کاربر نمی‌پذیرد.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.models import Article, ArticleReviewEvent, Reviewer

ReviewDecision = Literal["approved", "rejected"]


class ReviewError(Exception):
    """خطای عمومی گردش بازبینی."""


class UnknownReviewerError(ReviewError):
    """هویت ارائه‌شده به‌عنوان بازبین فعال ثبت نشده است."""


class ArticleNotFoundError(ReviewError):
    """مقاله وجود ندارد."""


class ArticleNotReviewableError(ReviewError):
    """مقاله در وضعیت مناسب برای بازبینی نیست."""


class ArticleAlreadyReviewedError(ReviewError):
    """برای مقاله قبلاً تصمیم ثبت شده است."""


@dataclass(frozen=True)
class VerifiedReviewerIdentity:
    """claims هویت که باید فقط از توکن اعتبارسنجی‌شده ساخته شوند."""

    issuer: str
    subject: str


@dataclass(frozen=True)
class ReviewResult:
    article_id: uuid.UUID
    reviewer_id: uuid.UUID
    decision: ReviewDecision
    reviewed_at: datetime


def decide_article_review(
    session_factory: sessionmaker[Session],
    *,
    article_id: uuid.UUID,
    identity: VerifiedReviewerIdentity,
    decision: ReviewDecision,
    note: str | None = None,
) -> ReviewResult:
    """تصمیم نهایی بازبین را ثبت و رویداد ممیزی متناظر را ایجاد می‌کند.

    تصمیم نهایی هر مقاله فقط یک بار ثبت می‌شود. برای بازبینی مجدد باید یک
    گردش‌کار صریح جداگانه طراحی شود؛ فراخوانی تکراری این تابع تصمیم را عوض نمی‌کند.
    """
    if decision not in {"approved", "rejected"}:
        raise ValueError("decision must be 'approved' or 'rejected'.")
    if not identity.issuer.strip() or not identity.subject.strip():
        raise ValueError("verified reviewer identity requires issuer and subject.")

    normalized_note = note.strip() if note is not None else None
    if normalized_note == "":
        normalized_note = None
    if normalized_note is not None and len(normalized_note) > 4000:
        raise ValueError("review note must not exceed 4000 characters.")
    if decision == "rejected" and normalized_note is None:
        raise ValueError("a rejection requires a review note.")

    reviewed_at = datetime.now(UTC)
    with session_factory() as session:
        with session.begin():
            reviewer = session.scalar(
                select(Reviewer).where(
                    Reviewer.identity_provider == identity.issuer,
                    Reviewer.subject == identity.subject,
                    Reviewer.is_active.is_(True),
                )
            )
            if reviewer is None:
                raise UnknownReviewerError("No active reviewer matches the verified identity.")

            article = session.scalar(
                select(Article).where(Article.id == article_id).with_for_update()
            )
            if article is None:
                raise ArticleNotFoundError("Article was not found.")
            if article.status != "extracted":
                raise ArticleNotReviewableError("Only extracted articles can be reviewed.")
            if not article.extracted_text.strip():
                raise ArticleNotReviewableError(
                    "Articles without extracted text cannot be reviewed."
                )
            if article.review_status != "pending":
                raise ArticleAlreadyReviewedError("Article already has a final review decision.")

            previous_status = article.review_status
            article.review_status = decision
            article.reviewed_by = reviewer.id
            article.reviewed_at = reviewed_at
            article.review_note = normalized_note
            session.add(
                ArticleReviewEvent(
                    article_id=article.id,
                    reviewer_id=reviewer.id,
                    previous_status=previous_status,
                    decision=decision,
                    note=normalized_note,
                )
            )
            session.flush()
            result = ReviewResult(
                article_id=article.id,
                reviewer_id=reviewer.id,
                decision=decision,
                reviewed_at=reviewed_at,
            )

    return result
