"""انتشار idempotent مقالهٔ تأییدشده به‌صورت WordPress Draft."""

from __future__ import annotations

import html
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.models import Article, WordPressPublication
from metal_intelligence.security.excerpts import ApprovedExcerptError, get_approved_excerpt
from metal_intelligence.wordpress.client import (
    WordPressClient,
    WordPressDraft,
    WordPressError,
    WordPressHTTPError,
    WordPressProtocolError,
)


class PublicationError(Exception):
    """خطای گردش ایجاد WordPress Draft."""


class ArticleNotApprovedError(PublicationError):
    """فقط مقالهٔ تأییدشده قابل ارسال است."""


class PublicationNotFoundError(PublicationError):
    """رکورد عملیات انتشار پس از درخواست پیدا نشد."""


class InvalidPublicationRequestError(PublicationError):
    """درخواست انتشار هرگز معتبر نخواهد بود.

    برخلاف خطاهای انتقال، retry نتیجهٔ متفاوتی ندارد: دادهٔ خود مقاله
    (مثلاً محتوای بیش از حد بزرگ) از حدود endpoint بیرون می‌زند. رکورد
    عملیات در وضعیت failed ثبت می‌شود تا در حلقهٔ creating گیر نکند.
    """


class ExcerptPublicationBlockedError(PublicationError):
    """انتشار مقاله با مبنای حقوقی ``excerpt_only`` مسدود است.

    تا زمانی که فیلد و گردش‌کار «گزیدهٔ تأییدشده» پیاده‌سازی نشود، ارسال
    کامل متن استخراج‌شده با این مبنا سازگار نیست؛ این خطا پیش از ساخت هر
    رکورد عملیاتی و هر درخواست HTTP برمی‌خیزد و با retry رفع نمی‌شود.
    """


@dataclass(frozen=True)
class PublicationResult:
    article_id: uuid.UUID
    operation_id: uuid.UUID
    wordpress_post_id: int
    wordpress_url: str | None
    status: str


def _render_safe_content(article: Article) -> str:
    """Render only the legally authorized source text as escaped HTML."""
    source_text = (
        get_approved_excerpt(article)
        if article.legal_basis == "excerpt_only"
        else article.extracted_text
    )
    paragraphs = [part.strip() for part in source_text.split("\n\n") if part.strip()]
    rendered = [f"<p>{html.escape(paragraph)}</p>" for paragraph in paragraphs]
    rendered.append(f"<p>Source: {html.escape(article.url)}</p>")
    return "\n".join(rendered)


def _error_code(error: WordPressError) -> tuple[str, str]:
    if isinstance(error, WordPressHTTPError):
        code = f"http_{error.status_code}"
        # 409 در این قرارداد یک تعارض مشخص و تکرارپذیر است (پستِ متصل به
        # operation_id دیگر Draft نیست)، نه نامشخص‌بودن نتیجه؛ پس وضعیت
        # نهایی conflict می‌گیرد، نه uncertain.
        uncertain = error.status_code in {408, 429} or error.status_code >= 500
        if error.status_code == 409:
            return code, "conflict"
        return code, "uncertain" if uncertain else "failed"
    return type(error).__name__.lower(), "uncertain"


def create_wordpress_draft(
    session_factory: sessionmaker[Session],
    *,
    article_id: uuid.UUID,
    client: WordPressClient,
) -> PublicationResult:
    """برای مقالهٔ تأییدشده Draft می‌سازد و retry را با همان operation_id انجام می‌دهد.

    Endpoint افزونهٔ همراه مخزن operation_id را در سمت WordPress یکتا و اتمیک
    اعمال می‌کند. در خطای انتقال، رکورد در وضعیت uncertain می‌ماند؛ retry فقط
    همان operation_id را می‌فرستد و endpoint باید Draft قبلی را بازگرداند.
    """
    with session_factory() as session:
        with session.begin():
            article = session.scalar(
                select(Article).where(Article.id == article_id).with_for_update()
            )
            if article is None or article.review_status != "approved":
                raise ArticleNotApprovedError("Article must exist and be approved.")
            if article.status != "extracted":
                raise ArticleNotApprovedError("Only extracted articles can be sent to WordPress.")
            # مبنای excerpt_only یعنی فقط گزیدهٔ تأییدشده مجاز است؛ تا
            # پیاده‌سازی گردش‌کار گزیده، ارسال متن کامل مسدود می‌ماند.
            # این بررسی پیش از ساخت رکورد عملیات است تا چیزی در creating
            # گیر نکند و retry هم نتیجه را تغییر ندهد.
            if article.legal_basis == "excerpt_only":
                try:
                    get_approved_excerpt(article)
                except ApprovedExcerptError as exc:
                    raise ExcerptPublicationBlockedError(
                        "A current reviewer-approved excerpt is required "
                        "for excerpt-only publication."
                    ) from exc

            publication = session.scalar(
                select(WordPressPublication)
                .where(WordPressPublication.article_id == article_id)
                .with_for_update()
            )
            if publication is not None and publication.status == "created":
                if publication.wordpress_post_id is None:
                    raise PublicationNotFoundError("Created publication has no WordPress post ID.")
                return PublicationResult(
                    article_id=article_id,
                    operation_id=publication.operation_id,
                    wordpress_post_id=publication.wordpress_post_id,
                    wordpress_url=publication.wordpress_url,
                    status=publication.status,
                )

            if publication is None:
                publication = WordPressPublication(
                    article_id=article_id,
                    operation_id=uuid.uuid4(),
                    status="creating",
                    attempt_count=1,
                )
                session.add(publication)
                session.flush()
            else:
                publication.status = "creating"
                publication.attempt_count += 1
                publication.last_error = None

            publication_id = publication.id
            operation_id = publication.operation_id
            # عنوان جایگزین (URL) می‌تواند تا ۲۰۴۸ نویسه باشد؛ client سقف ۵۰۰
            # را اعمال می‌کند، پس پیش از ساخت رکورد کوتاه می‌شود تا درخواست
            # هرگز به‌خاطر عنوان نامعتبر در حلقهٔ creating گیر نکند.
            title = (
                "Approved excerpt"
                if article.legal_basis == "excerpt_only"
                else (article.title or article.url)[:500]
            )
            content = _render_safe_content(article)
            # اعتبارسنجی قطعی پیش از ثبت رکورد عملیات: اگر محتوای escape‌شده
            # از سقف endpoint بگذرد، هیچ retryای نتیجه را عوض نمی‌کند.
            if not title.strip():
                raise InvalidPublicationRequestError("Publication title would be empty.")
            if len(content) > 2_000_000:
                raise InvalidPublicationRequestError(
                    "Rendered article content exceeds the WordPress endpoint limit."
                )

    try:
        draft: WordPressDraft = client.create_draft(
            operation_id=operation_id,
            title=title,
            content=content,
        )
        if (
            draft.status != "draft"
            or isinstance(draft.post_id, bool)
            or not isinstance(draft.post_id, int)
            or draft.post_id <= 0
        ):
            raise WordPressProtocolError("WordPress did not return a valid Draft.")
    except WordPressError as exc:
        error_code, state = _error_code(exc)
        with session_factory() as session:
            with session.begin():
                publication = session.get(WordPressPublication, publication_id)
                if publication is not None:
                    publication.status = state
                    publication.last_error = error_code[:200]
        raise
    except ValueError as exc:
        # دفاع در برابر validation داخلی client: این خطا قطعی است، نه گذرا؛
        # رکورد باید از وضعیت creating خارج و failed ثبت شود.
        with session_factory() as session:
            with session.begin():
                publication = session.get(WordPressPublication, publication_id)
                if publication is not None:
                    publication.status = "failed"
                    publication.last_error = "invalid_request"
        raise InvalidPublicationRequestError(
            "WordPress client rejected the publication request as invalid."
        ) from exc

    with session_factory() as session:
        with session.begin():
            publication = session.get(WordPressPublication, publication_id)
            if publication is None:
                raise PublicationNotFoundError("Publication operation disappeared.")
            publication.wordpress_post_id = draft.post_id
            publication.wordpress_url = draft.url
            publication.status = "created"
            publication.last_error = None
            return PublicationResult(
                article_id=article_id,
                operation_id=operation_id,
                wordpress_post_id=draft.post_id,
                wordpress_url=draft.url,
                status="created",
            )
