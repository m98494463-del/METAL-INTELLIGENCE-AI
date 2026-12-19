"""Worker پردازش منابع: دریافت امن، استخراج محتوا و ذخیرهٔ مقاله.

هر اجرا منابع فعال را به‌ترتیب پردازش می‌کند. اجرای مجدد ایمن است:
برای هر URL نهایی تنها یک مقاله ذخیره می‌شود و خطاهای گذرا (شبکه یا
استخراج) در دیتابیس ثبت نمی‌شوند تا اجرای بعدی بتواند دوباره تلاش کند.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.extraction import EmptyArticleError, ExtractionError, extract_article
from metal_intelligence.feeds.parsing import FeedParseError
from metal_intelligence.fetching import FetchError, fetch_url
from metal_intelligence.models import (
    SOURCE_KIND_FEED,
    Article,
    ArticleUrlAlias,
    FeedState,
    Source,
)
from metal_intelligence.services.feeds import poll_feed_source

logger = logging.getLogger(__name__)

FetchFunction = Callable[..., object]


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


def run_once(
    session_factory: sessionmaker[Session],
    *,
    fetch: FetchFunction = fetch_url,
    limit: int | None = None,
) -> WorkerRunSummary:
    """یک دور کامل پردازش منابع فعال را انجام می‌دهد و خلاصه برمی‌گرداند."""
    outcomes: list[SourceOutcome] = []
    extracted_count = 0
    failed_count = 0
    skipped_count = 0
    feeds_polled_count = 0
    feed_entries_new_count = 0

    with session_factory() as session:
        query = (
            select(Source).where(Source.enabled.is_(True)).order_by(Source.created_at, Source.id)
        )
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
                            session.commit()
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
                session.flush()
                # URL درخواستی این منبع نیز alias ثبت می‌شود تا حتی اگر منبع
                # بعداً به URL دیگری تغییر کند یا حذف شود، شناسایی بدون HTTP ممکن بماند.
                session.add(
                    ArticleUrlAlias(
                        article_id=article.id,
                        requested_url=source_url,
                    )
                )
                session.commit()
                extracted_count += 1
                outcomes.append(
                    SourceOutcome(
                        source_id=source_id,
                        source_url=source_url,
                        ok=True,
                        article_id=article.id,
                    )
                )
            except (FetchError, ExtractionError, FeedParseError, OSError, SQLAlchemyError) as exc:
                session.rollback()
                failed_count += 1
                error_name = type(exc).__name__
                # URL منبع در لاگ نوشته نمی‌شود؛ ممکن است توکن در query داشته باشد.
                logger.warning(
                    "Source processing failed: source_id=%s error=%s", source_id, error_name
                )
                if source_kind == SOURCE_KIND_FEED:
                    _record_feed_failure(session, source_id=source_id, error_name=error_name)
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


def _record_feed_failure(session: Session, *, source_id: uuid.UUID, error_name: str) -> None:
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
        session.commit()
    except SQLAlchemyError:
        session.rollback()
