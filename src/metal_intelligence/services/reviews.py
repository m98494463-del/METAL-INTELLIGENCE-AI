"""سرویس تصمیم بازبینی با هویت احراز‌شده و تاریخچهٔ ممیزی.

لایهٔ احراز هویت بالادستی باید امضای توکن را اعتبارسنجی کند و فقط claims معتبر
(issuer و subject) را به این سرویس بدهد. این سرویس هرگز شناسهٔ بازبین را از
یک فیلد دلخواه کاربر نمی‌پذیرد.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.models import (
    LEGAL_BASES,
    Article,
    ArticleExcerptApprovalEvent,
    ArticleReviewEvent,
    Reviewer,
)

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


_VERIFIED_REVIEWER_MARKER = object()


@dataclass(frozen=True)
class VerifiedReviewerIdentity:
    """هویت بازبین؛ تنها factory مبتنی بر claims معتبر آن را verified می‌کند."""

    issuer: str
    subject: str
    _verification_marker: object | None = field(default=None, repr=False, compare=False)

    @property
    def verified(self) -> bool:
        return self._verification_marker is _VERIFIED_REVIEWER_MARKER

    @classmethod
    def from_verified_claims(cls, claims) -> VerifiedReviewerIdentity:
        from metal_intelligence.security.oidc import VerifiedOIDCClaims

        if not isinstance(claims, VerifiedOIDCClaims) or not claims.is_verified:
            raise ValueError("reviewer identity must come from verified OIDC claims")
        return cls(
            issuer=claims.issuer,
            subject=claims.subject,
            _verification_marker=_VERIFIED_REVIEWER_MARKER,
        )


@dataclass(frozen=True)
class ReviewResult:
    article_id: uuid.UUID
    reviewer_id: uuid.UUID
    decision: ReviewDecision
    reviewed_at: datetime
    legal_basis: str | None = None


def register_reviewer(
    session_factory: sessionmaker[Session],
    *,
    issuer: str,
    subject: str,
    display_name: str,
) -> Reviewer:
    """بازبین را از claims تأییدشدهٔ ارائه‌دهندهٔ هویت ثبت یا دوباره فعال می‌کند.

    ثبت بازبین عملیات اپراتور سیستم است (نه عملیات عمومی کاربران). اگر
    ترکیب issuer/subject قبلاً ثبت شده باشد، نام نمایشی به‌روزرسانی و
    بازبین دوباره فعال می‌شود؛ هیچ بازبین تکراری ساخته نمی‌شود.
    """
    normalized_issuer = issuer.strip()
    normalized_subject = subject.strip()
    normalized_display_name = display_name.strip()
    if not normalized_issuer or not normalized_subject:
        raise ValueError("registering a reviewer requires issuer and subject.")
    if not normalized_display_name:
        raise ValueError("registering a reviewer requires a display name.")
    if len(normalized_issuer) > 255 or len(normalized_subject) > 255:
        raise ValueError("issuer and subject must not exceed 255 characters.")
    if len(normalized_display_name) > 200:
        raise ValueError("display_name must not exceed 200 characters.")

    with session_factory() as session:
        with session.begin():
            reviewer = session.scalar(
                select(Reviewer).where(
                    Reviewer.identity_provider == normalized_issuer,
                    Reviewer.subject == normalized_subject,
                )
            )
            if reviewer is None:
                reviewer = Reviewer(
                    identity_provider=normalized_issuer,
                    subject=normalized_subject,
                    display_name=normalized_display_name,
                )
                session.add(reviewer)
                session.flush()
            else:
                reviewer.display_name = normalized_display_name
                reviewer.is_active = True
            session.flush()
            session.refresh(reviewer)
            return reviewer


def decide_article_review(
    session_factory: sessionmaker[Session],
    *,
    article_id: uuid.UUID,
    identity: VerifiedReviewerIdentity,
    decision: ReviewDecision,
    note: str | None = None,
    legal_basis: str | None = None,
    allow_operator_identity: bool = False,
) -> ReviewResult:
    """تصمیم نهایی بازبین را ثبت و رویداد ممیزی متناظر را ایجاد می‌کند.

    تصمیم نهایی هر مقاله فقط یک بار ثبت می‌شود. برای بازبینی مجدد باید یک
    گردش‌کار صریح جداگانه طراحی شود؛ فراخوانی تکراری این تابع تصمیم را عوض نمی‌کند.
    تأیید بدون اعلام مبنای حقوقی پذیرفته نمی‌شود: بازبینی باید محتوایی «و»
    حقوقی باشد، چون متن کامل مقالهٔ شخص ثالث به WordPress می‌رود.
    """
    if decision not in {"approved", "rejected"}:
        raise ValueError("decision must be 'approved' or 'rejected'.")
    if not isinstance(identity, VerifiedReviewerIdentity):
        raise UnknownReviewerError("A verified reviewer identity object is required.")
    if not identity.issuer.strip() or not identity.subject.strip():
        raise ValueError("reviewer identity requires issuer and subject.")
    if not identity.verified and not allow_operator_identity:
        raise UnknownReviewerError("A cryptographically verified reviewer identity is required.")
    if not identity.verified and allow_operator_identity:
        from metal_intelligence.config import get_settings

        if get_settings().environment == "production":
            raise UnknownReviewerError(
                "Operator-trusted review identities are disabled in production."
            )

    normalized_legal_basis = legal_basis.strip() if legal_basis is not None else None
    if decision == "approved":
        if normalized_legal_basis is None:
            raise ValueError("an approval requires a legal basis for publishing.")
        if normalized_legal_basis not in LEGAL_BASES:
            raise ValueError(f"legal basis must be one of: {', '.join(LEGAL_BASES)}.")
    else:
        # در رد، مبنای حقوقی معنایی ندارد و ثبت نمی‌شود.
        normalized_legal_basis = None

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
            article.legal_basis = normalized_legal_basis
            session.add(
                ArticleReviewEvent(
                    article_id=article.id,
                    reviewer_id=reviewer.id,
                    previous_status=previous_status,
                    decision=decision,
                    note=normalized_note,
                    legal_basis=normalized_legal_basis,
                )
            )
            session.flush()
            result = ReviewResult(
                article_id=article.id,
                reviewer_id=reviewer.id,
                decision=decision,
                reviewed_at=reviewed_at,
                legal_basis=normalized_legal_basis,
            )

    return result


@dataclass(frozen=True)
class ExcerptApprovalResult:
    article_id: uuid.UUID
    reviewer_id: uuid.UUID
    approved_at: datetime
    source_start: int
    source_end: int


def approve_article_excerpt(
    session_factory: sessionmaker[Session],
    *,
    article_id: uuid.UUID,
    identity: VerifiedReviewerIdentity,
    excerpt: str,
    source_start: int,
    source_end: int,
) -> ExcerptApprovalResult:
    """Approve an exact source range for articles reviewed under excerpt_only."""
    from metal_intelligence.security.excerpts import MAX_APPROVED_EXCERPT_CHARS

    if not identity.verified:
        raise UnknownReviewerError("A cryptographically verified reviewer identity is required.")
    if not isinstance(excerpt, str) or not excerpt.strip():
        raise ValueError("approved excerpt cannot be empty")
    if len(excerpt) > MAX_APPROVED_EXCERPT_CHARS:
        raise ValueError("approved excerpt exceeds the 10000-character limit")
    if (
        isinstance(source_start, bool)
        or not isinstance(source_start, int)
        or isinstance(source_end, bool)
        or not isinstance(source_end, int)
        or source_start < 0
        or source_end <= source_start
    ):
        raise ValueError("excerpt source offsets are invalid")
    if source_end - source_start != len(excerpt):
        raise ValueError("excerpt must exactly match the selected source range")

    normalized_issuer = identity.issuer.strip()
    normalized_subject = identity.subject.strip()
    if not normalized_issuer or not normalized_subject:
        raise ValueError("verified reviewer identity requires issuer and subject")

    approved_at = datetime.now(UTC)
    with session_factory() as session:
        with session.begin():
            reviewer = session.scalar(
                select(Reviewer).where(
                    Reviewer.identity_provider == normalized_issuer,
                    Reviewer.subject == normalized_subject,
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
            if (
                article.status != "extracted"
                or article.review_status != "approved"
                or article.legal_basis != "excerpt_only"
            ):
                raise ArticleNotReviewableError(
                    "Excerpt approval requires an approved excerpt_only article."
                )
            source_text = article.extracted_text or ""
            if source_end > len(source_text) or source_text[source_start:source_end] != excerpt:
                raise ValueError("approved excerpt must be an exact contiguous source passage")
            article.approved_excerpt = excerpt
            article.excerpt_source_url = article.url
            article.excerpt_start_offset = source_start
            article.excerpt_end_offset = source_end
            article.excerpt_reviewed_by = reviewer.id
            article.excerpt_reviewed_at = approved_at
            article.excerpt_source_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
            session.add(
                ArticleExcerptApprovalEvent(
                    article_id=article.id,
                    reviewer_id=reviewer.id,
                    approved_excerpt=excerpt,
                    excerpt_source_url=article.url,
                    excerpt_start_offset=source_start,
                    excerpt_end_offset=source_end,
                    excerpt_source_hash=article.excerpt_source_hash,
                )
            )
            session.flush()
            return ExcerptApprovalResult(
                article_id=article.id,
                reviewer_id=reviewer.id,
                approved_at=approved_at,
                source_start=source_start,
                source_end=source_end,
            )
