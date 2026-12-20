"""Distributed fail-closed external AI rate, concurrency, and spend controls."""

from __future__ import annotations

import logging
import math
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session, sessionmaker

from metal_intelligence.models import AiProviderControl, AiUsageEvent

logger = logging.getLogger("metal_intelligence.ai.budget")


class AiBudgetError(RuntimeError):
    """External inference was blocked by a hard usage policy."""


@dataclass(frozen=True, slots=True)
class AiBudgetPolicy:
    max_input_tokens: int
    max_output_tokens: int
    max_requests_per_minute: int
    max_concurrent_requests: int
    per_run_spend_limit_usd: float
    rolling_spend_limit_usd: float
    rolling_window_days: int
    input_price_per_million_usd: float
    output_price_per_million_usd: float
    lease_seconds: int
    require_postgresql: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.require_postgresql, bool):
            raise ValueError("require_postgresql must be a boolean")
        positive = (
            self.max_input_tokens,
            self.max_output_tokens,
            self.max_requests_per_minute,
            self.max_concurrent_requests,
            self.rolling_window_days,
            self.lease_seconds,
        )
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
            for value in positive
        ):
            raise ValueError("AI budget limits must be positive")
        prices_and_limits = (
            self.per_run_spend_limit_usd,
            self.rolling_spend_limit_usd,
            self.input_price_per_million_usd,
            self.output_price_per_million_usd,
        )
        if any(
            not math.isfinite(value) or not 0 < value <= 1_000_000
            for value in prices_and_limits
        ):
            raise ValueError(
                "AI pricing and spend ceilings must be finite and at most 1000000 USD"
            )


@dataclass(frozen=True, slots=True)
class AiUsageReservation:
    event_id: uuid.UUID
    provider: str
    request_count: int
    reserved_cost_microusd: int


def _microusd(value: float) -> int:
    return int((Decimal(str(value)) * Decimal(1_000_000)).to_integral_value(rounding=ROUND_CEILING))


def _cost_microusd(
    input_tokens: int,
    output_tokens: int,
    input_price_per_million_usd: float,
    output_price_per_million_usd: float,
) -> int:
    value = Decimal(input_tokens) * Decimal(str(input_price_per_million_usd)) + Decimal(
        output_tokens
    ) * Decimal(str(output_price_per_million_usd))
    return int(value.to_integral_value(rounding=ROUND_CEILING))


def reserve_ai_usage(
    session_factory: sessionmaker[Session],
    *,
    run_id: uuid.UUID,
    article_id: uuid.UUID,
    provider: str,
    model: str,
    request_count: int,
    policy: AiBudgetPolicy,
) -> AiUsageReservation:
    """Atomically reserve worst-case spend and distributed request slots."""
    if (
        isinstance(request_count, bool)
        or not isinstance(request_count, int)
        or request_count not in (1, 2)
    ):
        raise ValueError("request_count must be one or two")
    now = datetime.now(UTC)
    reserved_cost = _cost_microusd(
        policy.max_input_tokens * request_count,
        policy.max_output_tokens * request_count,
        policy.input_price_per_million_usd,
        policy.output_price_per_million_usd,
    )
    rolling_cutoff = now - timedelta(days=policy.rolling_window_days)
    minute_cutoff = now - timedelta(seconds=60)
    with session_factory() as session:
        if policy.require_postgresql and session.get_bind().dialect.name != "postgresql":
            raise AiBudgetError("PostgreSQL is required for distributed AI budget controls")
        with session.begin():
            control = session.scalar(
                select(AiProviderControl)
                .where(AiProviderControl.provider_name == provider)
                .with_for_update()
            )
            if control is None:
                # The row lock serializes all normal reservations after first creation.
                control = AiProviderControl(provider_name=provider)
                session.add(control)
                session.flush()

            session.query(AiUsageEvent).filter(
                AiUsageEvent.status == "reserved",
                AiUsageEvent.lease_expires_at <= now,
            ).update(
                {
                    AiUsageEvent.status: "uncertain",
                    AiUsageEvent.settled_at: now,
                    AiUsageEvent.error_code: "reservation_lease_expired",
                },
                synchronize_session=False,
            )

            cost_expr = case(
                (AiUsageEvent.status == "completed", AiUsageEvent.actual_cost_microusd),
                else_=AiUsageEvent.reserved_cost_microusd,
            )
            run_spend = (
                session.scalar(
                    select(func.coalesce(func.sum(cost_expr), 0)).where(
                        AiUsageEvent.run_id == run_id,
                    )
                )
                or 0
            )
            rolling_spend = (
                session.scalar(
                    select(func.coalesce(func.sum(cost_expr), 0)).where(
                        AiUsageEvent.created_at >= rolling_cutoff
                    )
                )
                or 0
            )
            recent_requests = (
                session.scalar(
                    select(func.coalesce(func.sum(AiUsageEvent.request_count), 0)).where(
                        AiUsageEvent.created_at >= minute_cutoff
                    )
                )
                or 0
            )
            # One reservation represents one worker executing provider calls
            # sequentially. request_count is for rate accounting, not concurrency.
            active_requests = (
                session.scalar(
                    select(func.count(AiUsageEvent.id)).where(
                        AiUsageEvent.status == "reserved",
                        AiUsageEvent.lease_expires_at > now,
                    )
                )
                or 0
            )

            if recent_requests + request_count > policy.max_requests_per_minute:
                logger.error("External AI request blocked: rate limit reached")
                raise AiBudgetError("AI rate limit exceeded")
            if active_requests + request_count > policy.max_concurrent_requests:
                logger.error("External AI request blocked: concurrency limit reached")
                raise AiBudgetError("AI concurrency limit exceeded")
            if run_spend + reserved_cost > _microusd(policy.per_run_spend_limit_usd):
                logger.error("External AI request blocked: per-run spend ceiling reached")
                raise AiBudgetError("AI per-run spend ceiling exceeded")
            if rolling_spend + reserved_cost > _microusd(policy.rolling_spend_limit_usd):
                logger.error("External AI request blocked: rolling spend ceiling reached")
                raise AiBudgetError("AI rolling spend ceiling exceeded")
            if (run_spend + reserved_cost) * 100 >= _microusd(policy.per_run_spend_limit_usd) * 80:
                logger.warning(
                    "External AI per-run spend has reached at least 80 percent of its ceiling"
                )
            if (rolling_spend + reserved_cost) * 100 >= _microusd(
                policy.rolling_spend_limit_usd
            ) * 80:
                logger.warning(
                    "External AI rolling spend has reached at least 80 percent of its ceiling"
                )

            event = AiUsageEvent(
                run_id=run_id,
                article_id=article_id,
                provider=provider,
                model=model,
                status="reserved",
                request_count=request_count,
                reserved_cost_microusd=reserved_cost,
                lease_expires_at=now + timedelta(seconds=policy.lease_seconds),
            )
            session.add(event)
            session.flush()
            return AiUsageReservation(event.id, provider, request_count, reserved_cost)


def settle_ai_usage(
    session_factory: sessionmaker[Session],
    *,
    reservation: AiUsageReservation,
    input_tokens: int,
    output_tokens: int,
    policy: AiBudgetPolicy,
) -> int:
    """Record actual provider usage; reject absent, malformed, or over-bound usage."""
    for value in (input_tokens, output_tokens):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            mark_ai_usage_uncertain(
                session_factory, reservation=reservation, error_code="invalid_usage"
            )
            raise AiBudgetError("Provider token usage is unavailable or invalid")
    actual_cost = _cost_microusd(
        input_tokens,
        output_tokens,
        policy.input_price_per_million_usd,
        policy.output_price_per_million_usd,
    )
    if (
        input_tokens > policy.max_input_tokens * reservation.request_count
        or output_tokens > policy.max_output_tokens * reservation.request_count
    ):
        mark_ai_usage_uncertain(
            session_factory,
            reservation=reservation,
            error_code="usage_exceeded_reservation",
            minimum_reserved_cost_microusd=actual_cost,
        )
        raise AiBudgetError("Provider token usage exceeded the reserved bound")
    if actual_cost > reservation.reserved_cost_microusd:
        mark_ai_usage_uncertain(
            session_factory,
            reservation=reservation,
            error_code="cost_exceeded_reservation",
            minimum_reserved_cost_microusd=actual_cost,
        )
        raise AiBudgetError("Provider cost exceeded the reserved bound")
    now = datetime.now(UTC)
    with session_factory() as session:
        if policy.require_postgresql and session.get_bind().dialect.name != "postgresql":
            raise AiBudgetError("PostgreSQL is required for distributed AI budget controls")
        with session.begin():
            session.scalar(
                select(AiProviderControl)
                .where(AiProviderControl.provider_name == reservation.provider)
                .with_for_update()
            )
            event = session.get(AiUsageEvent, reservation.event_id)
            if event is None or event.status != "reserved":
                raise AiBudgetError("AI usage reservation is no longer active")
            event.status = "completed"
            event.actual_cost_microusd = actual_cost
            event.input_tokens = input_tokens
            event.output_tokens = output_tokens
            event.settled_at = now
            event.error_code = None
    return actual_cost


def mark_ai_usage_uncertain(
    session_factory: sessionmaker[Session],
    *,
    reservation: AiUsageReservation,
    error_code: str,
    minimum_reserved_cost_microusd: int | None = None,
) -> None:
    """Release concurrency but retain the full reservation against spend ceilings."""
    logger.error("External AI usage reservation marked uncertain: %s", error_code[:100])
    now = datetime.now(UTC)
    with session_factory() as session:
        with session.begin():
            session.scalar(
                select(AiProviderControl)
                .where(AiProviderControl.provider_name == reservation.provider)
                .with_for_update()
            )
            event = session.get(AiUsageEvent, reservation.event_id)
            if event is not None and event.status == "reserved":
                event.status = "uncertain"
                event.settled_at = now
                event.error_code = error_code[:100]
                if minimum_reserved_cost_microusd is not None:
                    event.reserved_cost_microusd = max(
                        event.reserved_cost_microusd, minimum_reserved_cost_microusd
                    )
