"""Worker پردازش منابع: دریافت امن، استخراج محتوا و ذخیرهٔ مقاله.

هر اجرا منابع فعال را به‌ترتیب پردازش می‌کند. اجرای مجدد ایمن است:
برای هر URL نهایی تنها یک مقاله ذخیره می‌شود و خطاهای گذرا (شبکه یا
استخراج) در دیتابیس ثبت نمی‌شوند تا اجرای بعدی بتواند دوباره تلاش کند.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.extraction import EmptyArticleError, ExtractionError, extract_article
from metal_intelligence.feeds.parsing import FeedParseError
from metal_intelligence.fetching import (
    FetchError,
    FetchResponse,
    fetch_url,
    require_response_media_type,
)
from metal_intelligence.models import (
    SOURCE_KIND_FEED,
    Article,
    ArticleUrlAlias,
    FeedState,
    Source,
)
from metal_intelligence.services.feeds import FeedPollError, poll_feed_source

logger = logging.getLogger(__name__)


class LeaseLostError(RuntimeError):
    """مالک Lease این attempt نیست و نباید اثر جانبی جدید ثبت کند."""


class FetchFunction(Protocol):
    """قرارداد ساختاری تابع دریافت مورد استفادهٔ Worker.

    منابع صفحه‌ای فقط URL می‌دهند؛ poll feed برای Conditional GET از
    پارامترهای اختیاری هدرهای شرطی استفاده می‌کند.
    """

    def __call__(
        self,
        url: str,
        *,
        if_none_match: str | None = None,
        if_modified_since: str | None = None,
        allow_not_modified: bool = False,
    ) -> FetchResponse:
        """URL را دریافت و پاسخ کامل و محدودشدهٔ HTTP را برمی‌گرداند."""
        ...


@dataclass(frozen=True)
class SourceOutcome:
    """نتیجهٔ پردازش یک منبع در یک اجرا."""

    source_id: uuid.UUID
    source_url: str
    ok: bool
    article_id: uuid.UUID | None = None
    # فقط برای منابع feed: تعداد entryهای تازه در این poll.
    new_entries: int = 0
    error: str | None = None  # فقط نام کلاس خطا؛ جزئیات ممکن است داده غیرعمومی داشته باشند


@dataclass(frozen=True)
class WorkerRunSummary:
    """خلاصهٔ یک اجرای Worker."""

    processed: int
    extracted: int
    failed: int
    skipped: int
    feeds_polled: int = 0
    feed_entries_new: int = 0
    outcomes: tuple[SourceOutcome, ...] = field(default_factory=tuple)


def _integrity_error_constraint_name(error: IntegrityError) -> str | None:
    """نام قید نقض‌شده را از driverهای پشتیبانی‌شده استخراج می‌کند."""
    diagnostic = getattr(error.orig, "diag", None)
    constraint_name = getattr(diagnostic, "constraint_name", None)
    return constraint_name if isinstance(constraint_name, str) else None


def _is_article_url_unique_violation(error: IntegrityError) -> bool:
    """فقط نقض قید یکتای URL نهایی مقاله را به‌عنوان رقابت Worker می‌شناسد."""
    constraint_name = _integrity_error_constraint_name(error)
    if constraint_name is not None:
        return constraint_name == "uq_articles_url"

    # SQLite در تست‌های واحد نام قید را ارائه نمی‌کند؛ پیام ستون را بررسی می‌کنیم.
    message = str(error.orig).lower()
    return "unique constraint failed: articles.url" in message


def _is_alias_url_unique_violation(error: IntegrityError) -> bool:
    """فقط تعارض یکتایی URL alias را یک رقابت قابل بازیابی می‌شناسد."""
    constraint_name = _integrity_error_constraint_name(error)
    if constraint_name is not None:
        return constraint_name == "uq_article_url_aliases_requested_url"

    message = str(error.orig).lower()
    return "unique constraint failed: article_url_aliases.requested_url" in message


def _recover_duplicate_after_insert_race(
    session: Session,
    *,
    source_url: str,
    final_url: str,
    before_commit: Callable[[], None] | None = None,
) -> Article | None:
    """پس از برخورد یکتایی URL، مقالهٔ برندهٔ تراکنش رقیب را بازیابی می‌کند.

    IntegrityError تراکنش جاری را در PostgreSQL نامعتبر می‌کند؛ بنابراین
    ابتدا rollback لازم است. سپس در تراکنش تازه، مقالهٔ دارای URL نهایی
    و مالکیت alias ورودی بررسی می‌شوند. فقط رقابت واقعی بر سر همان URL
    موفق تلقی می‌شود؛ خطای نامرتبط یا alias متعلق به مقاله‌ای دیگر
    همچنان به‌عنوان خطا به caller برمی‌گردد.
    """
    session.rollback()

    winner = session.scalar(select(Article).where(Article.url == final_url))
    if winner is None:
        return None

    alias = session.scalar(
        select(ArticleUrlAlias).where(ArticleUrlAlias.requested_url == source_url)
    )
    if alias is not None:
        return winner if alias.article_id == winner.id else None

    session.add(ArticleUrlAlias(article_id=winner.id, requested_url=source_url))
    try:
        if before_commit is not None:
            before_commit()
        session.commit()
    except IntegrityError as alias_error:
        # فقط تعارض قید یکتای alias از رقابت طبیعی Workerها ناشی می‌شود.
        # سایر IntegrityErrorها (مانند FK یا قیود دیگر) باید به caller برسند.
        if not _is_alias_url_unique_violation(alias_error):
            raise
        session.rollback()
        alias = session.scalar(
            select(ArticleUrlAlias).where(ArticleUrlAlias.requested_url == source_url)
        )
        if alias is None or alias.article_id != winner.id:
            return None

    return winner


def run_once(
    session_factory: sessionmaker[Session],
    *,
    fetch: FetchFunction = fetch_url,
    limit: int | None = None,
    source_ids: Collection[uuid.UUID] | None = None,
    before_commit: Callable[[Session], None] | None = None,
) -> WorkerRunSummary:
    """منابع فعال را پردازش می‌کند؛ فیلتر و guard اختیاری برای صف پایدار است."""
    outcomes: list[SourceOutcome] = []
    extracted_count = 0
    failed_count = 0
    skipped_count = 0
    feeds_polled_count = 0
    feed_entries_new_count = 0
    selected_source_ids = tuple(source_ids) if source_ids is not None else None

    with session_factory() as session:

        def guard_session() -> None:
            if before_commit is not None:
                before_commit(session)

        def commit_source() -> None:
            guard_session()
            session.commit()

        query = select(Source).where(Source.enabled.is_(True))
        if selected_source_ids is not None:
            query = query.where(Source.id.in_(selected_source_ids))
        query = query.order_by(Source.created_at, Source.id)
        if limit is not None:
            if isinstance(limit, bool) or not isinstance(limit, int) or limit < 0:
                raise ValueError("limit must be a non-negative integer.")
            query = query.limit(limit)

        # منابع بلافاصله به مقادیر ساده (شناسه، URL، نوع) تبدیل می‌شوند:
        # rollback همهٔ اشیای ORM بارگذاری‌شده در session را منقضی می‌کند
        # و دسترسی بعدی به ویژگی‌های آن‌ها refresh از دیتابیس می‌زند؛
        # اگر اتصال قطع باشد همان‌جا اجرا متوقف می‌شود.
        source_rows = [
            (source.id, source.url, source.kind) for source in session.scalars(query).all()
        ]

        for source_id, source_url, source_kind in source_rows:
            try:
                if source_kind == SOURCE_KIND_FEED:
                    # پایش feed فقط entry ثبت می‌کند و لینک‌های جدید را به‌صورت
                    # منبع صفحه‌ای materialize می‌کند؛ پردازش آن منبع‌ها در دور
                    # بعدی و از مسیر استاندارد انجام می‌شود.
                    result = poll_feed_source(
                        session,
                        source_id=source_id,
                        source_url=source_url,
                        fetch=fetch,
                        before_commit=guard_session,
                    )
                    feeds_polled_count += 1
                    feed_entries_new_count += result.new_entries
                    outcomes.append(
                        SourceOutcome(
                            source_id=source_id,
                            source_url=source_url,
                            ok=True,
                            new_entries=result.new_entries,
                        )
                    )
                    continue

                # مقاله ممکن است مستقیماً (url یا requested_url) یا از طریق
                # aliasهای URL درخواستی دیگر منابع به همان URL نهایی پیدا شود؛
                # در هر سه حالت دریافت مجدد HTTP لازم نیست. این جست‌وجو و همهٔ
                # عملیات دیتابیسی دیگرِ مربوط به هر منبع در محدودهٔ مدیریت
                # خطای همان منبع است تا خطای دیتابیس اجرای کامل را نکند.
                existing = session.scalar(
                    select(Article).where(
                        or_(Article.url == source_url, Article.requested_url == source_url)
                    )
                )
                if existing is None:
                    alias = session.scalar(
                        select(ArticleUrlAlias).where(ArticleUrlAlias.requested_url == source_url)
                    )
                    if alias is not None:
                        existing = session.scalar(
                            select(Article).where(Article.id == alias.article_id)
                        )
                if existing is not None:
                    skipped_count += 1
                    outcomes.append(
                        SourceOutcome(
                            source_id=source_id,
                            source_url=source_url,
                            ok=True,
                            article_id=existing.id,
                        )
                    )
                    continue

                response = fetch(source_url)
                requested_url = str(response.requested_url)
                final_url = str(response.final_url)
                body = bytes(response.body)
                require_response_media_type(
                    response.headers,
                    {"text/html", "application/xhtml+xml"},
                )
                extracted = extract_article(body, headers=response.headers)

                # صفحهٔ خالی (JS-رندر یا محتوای غیرمتنی) ذخیره نمی‌شود؛
                # خطای گذرا ثبت می‌شود تا اجرای بعدی دوباره تلاش کند.
                if extracted.is_empty:
                    raise EmptyArticleError("No article text was extracted.")

                # اگر URL نهایی (پس از redirect) قبلاً ذخیره شده، مقالهٔ تکراری
                # ساخته نمی‌شود؛ در عوض URL درخواستی این منبع به‌عنوان alias
                # ثبت می‌شود تا اجرای بعدی بدون دریافت مجدد آن را رد کند.
                duplicate = session.scalar(select(Article).where(Article.url == final_url))
                if duplicate is not None:
                    self_link_exists = session.scalar(
                        select(ArticleUrlAlias).where(
                            or_(
                                ArticleUrlAlias.requested_url == requested_url,
                                ArticleUrlAlias.requested_url == source_url,
                            )
                        )
                    )
                    if self_link_exists is None:
                        session.add(
                            ArticleUrlAlias(
                                article_id=duplicate.id,
                                requested_url=source_url,
                            )
                        )
                        try:
                            commit_source()
                        except IntegrityError:
                            # اجرای هم‌زمانِ دیگر alias را ثبت کرده است؛
                            # نتیجهٔ نهایی یکسان است و رکورد تکراری ساخته نمی‌شود.
                            session.rollback()
                    skipped_count += 1
                    outcomes.append(
                        SourceOutcome(
                            source_id=source_id,
                            source_url=source_url,
                            ok=True,
                            article_id=duplicate.id,
                        )
                    )
                    continue

                article = Article(
                    source_id=source_id,
                    requested_url=requested_url,
                    url=final_url,
                    title=extracted.title,
                    published_at=extracted.published_at,
                    extracted_text=extracted.text,
                    status="extracted",
                )
                session.add(article)
                try:
                    session.flush()
                    # URL درخواستی این منبع نیز alias ثبت می‌شود تا حتی اگر منبع
                    # بعداً به URL دیگری تغییر کند یا حذف شود، شناسایی بدون HTTP ممکن بماند.
                    session.add(
                        ArticleUrlAlias(
                            article_id=article.id,
                            requested_url=source_url,
                        )
                    )
                    commit_source()
                except IntegrityError as exc:
                    # فقط نقض مشخص قید یکتای URL مقاله یک رقابت قابل‌بازیابی است؛
                    # خطاهای FK، CHECK، alias و سایر قیود باید شکست واقعی بمانند.
                    if not _is_article_url_unique_violation(exc):
                        raise

                    # دو Worker ممکن است پس از بررسی یکسان، هم‌زمان همین URL نهایی
                    # را Insert کنند. قید یکتای articles.url برنده را تعیین می‌کند؛
                    # بازنده باید مقالهٔ commit‌شده را بازیابی کند، نه اینکه منبع را
                    # به‌اشتباه failed گزارش کند.
                    winner = _recover_duplicate_after_insert_race(
                        session,
                        source_url=source_url,
                        final_url=final_url,
                        before_commit=guard_session,
                    )
                    if winner is None:
                        raise exc

                    skipped_count += 1
                    outcomes.append(
                        SourceOutcome(
                            source_id=source_id,
                            source_url=source_url,
                            ok=True,
                            article_id=winner.id,
                        )
                    )
                    continue

                extracted_count += 1
                outcomes.append(
                    SourceOutcome(
                        source_id=source_id,
                        source_url=source_url,
                        ok=True,
                        article_id=article.id,
                    )
                )
            except (
                FetchError,
                ExtractionError,
                FeedParseError,
                FeedPollError,
                OSError,
                SQLAlchemyError,
            ) as exc:
                session.rollback()
                failed_count += 1
                error_name = type(exc).__name__
                # URL منبع در لاگ نوشته نمی‌شود؛ ممکن است توکن در query داشته باشد.
                logger.warning(
                    "Source processing failed: source_id=%s error=%s", source_id, error_name
                )
                if source_kind == SOURCE_KIND_FEED:
                    _record_feed_failure(
                        session,
                        source_id=source_id,
                        error_name=error_name,
                        before_commit=guard_session,
                    )
                outcomes.append(
                    SourceOutcome(
                        source_id=source_id,
                        source_url=source_url,
                        ok=False,
                        error=error_name,
                    )
                )

    return WorkerRunSummary(
        processed=extracted_count + failed_count,
        extracted=extracted_count,
        failed=failed_count,
        skipped=skipped_count,
        feeds_polled=feeds_polled_count,
        feed_entries_new=feed_entries_new_count,
        outcomes=tuple(outcomes),
    )


def _record_feed_failure(
    session: Session,
    *,
    source_id: uuid.UUID,
    error_name: str,
    before_commit: Callable[[], None] | None = None,
) -> None:
    """شکست poll feed را در feed_state ثبت می‌کند.

    پس از rollback و در مسیر خطا فراخوانی می‌شود؛ اگر اتصال دیتابیس
    هم قطع باشد، این تلاش نتیجهٔ جدیدی ندارد و نباید اجرا را بشکند —
    خطای اصلی در خلاصه و لاگ ثبت شده است.
    """
    try:
        now = datetime.now(UTC)
        state = session.get(FeedState, source_id)
        if state is None:
            state = FeedState(
                source_id=source_id,
                last_fetched_at=now,
                last_status=f"failed:{error_name}"[:100],
                last_error=error_name[:100],
            )
            session.add(state)
        else:
            state.last_fetched_at = now
            state.last_status = f"failed:{error_name}"[:100]
            state.last_error = error_name[:100]
        if before_commit is not None:
            before_commit()
        session.commit()
    except SQLAlchemyError:
        session.rollback()
