"""One charge as a provider's billing API reports it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

# Token classes, named as in Burnrate's own events, so a charge can be set against the estimate for it.
INPUT, CACHED_INPUT, CACHE_WRITE, OUTPUT = "input", "cached_input", "cache_write", "output"


@dataclass(frozen=True)
class BilledLine:
    day: date
    line_item: str  # unique within the provider and day; charges sharing one are added up
    amount_usd: float
    # Only when the provider says so. Charges that aren't for tokens (web search, storage) have no token_type.
    model: str | None = None
    token_type: str | None = None
    api_key_id: str | None = None  # the provider's id for the key, never the key itself
