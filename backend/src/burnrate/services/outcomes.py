"""Did a run succeed? Turns trace scores into a yes or no, for cost per successful task.

By default a run succeeded when every yes/no score on it says yes ("resolved": true). Runs without such
a score have no verdict and are left out, instead of being guessed at. `BURNRATE_SUCCESS_SCORES`
changes what counts: a comma-separated list of score names, each with an optional minimum, such as
"resolved, answer_relevance>=0.7". Every listed score a run has must reach its minimum (default: yes).
"""

from __future__ import annotations

import math

from sqlalchemy import case, func, select

from burnrate.config import get_settings
from burnrate.models import TraceScore

YES = 0.5  # scores of the same name are averaged; half or more "yes" counts as yes


def success_rules(spec: str | None = None) -> dict[str, float]:
    """{"resolved": 0.5, "answer_relevance": 0.7}; empty means "every yes/no score"."""
    spec = get_settings().success_scores if spec is None else spec
    rules = {}
    for part in filter(None, (p.strip() for p in spec.split(","))):
        name, found, minimum = part.partition(">=")
        try:
            rules[name.strip()] = float(minimum) if found else YES
        except ValueError:
            raise ValueError(f"BURNRATE_SUCCESS_SCORES: '{part}' should look like 'name' or 'name>=0.7'") from None
    return rules


def verdicts():
    """Subquery: one row per judged trace, with `success` as 1 or 0."""
    rules = success_rules()
    wanted = TraceScore.name.in_(rules) if rules else TraceScore.data_type == "BOOLEAN"
    per_score = (
        select(TraceScore.trace_id, TraceScore.name, func.avg(TraceScore.value).label("value"))
        .where(TraceScore.value.is_not(None), wanted).group_by(TraceScore.trace_id, TraceScore.name).subquery()
    )
    minimum = case(*((per_score.c.name == n, m) for n, m in rules.items()), else_=YES) if rules else YES
    reached = case((per_score.c.value >= minimum, 1), else_=0)
    return select(per_score.c.trace_id, func.min(reached).label("success")).group_by(per_score.c.trace_id).subquery()


def wilson(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% range for a success rate; unlike the textbook formula it behaves for small samples and 0% or 100%."""
    p = successes / n
    centre = p + z * z / (2 * n)
    spread = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return (centre - spread) / (1 + z * z / n), (centre + spread) / (1 + z * z / n)


def rate_difference(a: tuple[int, int], b: tuple[int, int]) -> tuple[float, float]:
    """95% range for rate(b) - rate(a), each given as (successes, runs). Newcombe's hybrid score method."""
    (sa, na), (sb, nb) = a, b
    pa, pb = sa / na, sb / nb
    (la, ua), (lb, ub) = wilson(sa, na), wilson(sb, nb)
    d = pb - pa
    return d - math.hypot(pb - lb, ua - pa), d + math.hypot(ub - pb, pa - la)
