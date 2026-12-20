"""پارس و پردازش امن feedهای RSS/Atom."""

from metal_intelligence.feeds.parsing import (
    MAX_ENTRIES_PER_POLL,
    FeedParseError,
    ParsedFeedEntry,
    entry_identity_key,
    parse_feed,
)

__all__ = [
    "MAX_ENTRIES_PER_POLL",
    "FeedParseError",
    "ParsedFeedEntry",
    "entry_identity_key",
    "parse_feed",
]
