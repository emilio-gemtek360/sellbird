"""A local business's online presence as one score out of 100, from what
Sellbird already observed. No extra requests and no model call.

"You scored 34/100" gets opened; "let's see how you score" doesn't. This
turns a company's current signals (its Google listing, reviews, map and
search rank, website basics) into a score and the problems that lost the
most points, so a first email can lead with what was found instead of
offering to look.

Rules that keep it honest:

- Only checks with a current observation count. An unknown check is left
  out of the score, never counted as failed, and a score needs at least
  ``MIN_CHECKS`` known checks worth ``MIN_WEIGHT`` points between them.
- Rank is "when we searched <phrase> from the city centre", never absolute,
  so every rank finding keeps the phrase it was measured with.
- NO_ONLINE_BOOKING is left out for the reason given in sellbird.site_facts:
  a homepage read misses booking widgets that load late, and an email that
  tells an owner to add what they have is the worst first impression.

``writer.scorecard: true`` gives the Writer the score and the top problems.
"""

from __future__ import annotations

from dataclasses import dataclass, field

MIN_CHECKS = 3
MIN_WEIGHT = 40
TOP_PROBLEMS = 3
STALE_DAYS = 180


@dataclass
class Check:
    code: str
    label: str
    weight: int
    credit: float               # 1 = full marks, 0 = none
    finding: str = ""           # what lost points, in a sentence; "" when passed

    @property
    def lost(self) -> float:
        return self.weight * (1 - self.credit)


@dataclass
class Scorecard:
    score: int
    checks: list[Check] = field(default_factory=list)

    @property
    def problems(self) -> list[Check]:
        """What lost points, worst first."""
        failed = [c for c in self.checks if c.credit < 1 and c.finding]
        return sorted(failed, key=lambda c: -c.lost)

    def top(self, n: int = TOP_PROBLEMS) -> list[str]:
        return [c.finding for c in self.problems[:n]]

    def as_dict(self) -> dict:
        return {"score": self.score,
                "problems": self.top(),
                "checks": [{"code": c.code, "label": c.label, "weight": c.weight,
                            "credit": round(c.credit, 2), "finding": c.finding} for c in self.checks]}


def _num(row):
    v = (row or {}).get("value_num")
    return float(v) if isinstance(v, (int, float)) else None


def _phrase(row) -> str:
    return str((row or {}).get("value_text") or "").strip()


def _searched(row) -> str:
    phrase = _phrase(row)
    return f'searching "{phrase}"' if phrase else "searching for their trade"


def _cap(text: str) -> str:
    return text[:1].upper() + text[1:]


def _checks(current: dict[str, dict]) -> list[Check]:
    out: list[Check] = []

    if _num(current.get("NO_WEBSITE")) == 1:
        out.append(Check("NO_WEBSITE", "Has a website", 15, 0,
                         "They have no website, so searchers who want to look before calling go elsewhere"))
    elif "NO_WEBSITE" in current:
        out.append(Check("NO_WEBSITE", "Has a website", 15, 1))

    claimed = _num(current.get("UNCLAIMED_LISTING"))
    if claimed is not None:
        out.append(Check("UNCLAIMED_LISTING", "Google listing claimed", 15, 0 if claimed == 1 else 1,
                         "Their Google Business Profile isn't claimed, so they can't control "
                         "hours, photos or replies to reviews" if claimed == 1 else ""))

    rank = _num(current.get("MAPS_RANK"))
    if rank is not None and rank > 0:
        row = current["MAPS_RANK"]
        if rank <= 3:
            out.append(Check("MAPS_RANK", "In the map pack", 20, 1))
        else:
            out.append(Check("MAPS_RANK", "In the map pack", 20, 0.5 if rank <= 10 else 0,
                             f"{_cap(_searched(row))} from the city centre, they show at "
                             f"#{int(rank)} on Google Maps, outside the top three most people see"))

    serp = _num(current.get("SERP_RANK"))
    if serp is not None and serp > 0:
        row = current["SERP_RANK"]
        if serp <= 3:
            out.append(Check("SERP_RANK", "Search rank", 15, 1))
        else:
            out.append(Check("SERP_RANK", "Search rank", 15, 0.5 if serp <= 10 else 0,
                             f"{_cap(_searched(row))} on Google from the city centre, their "
                             f"site comes in at #{int(serp)}" + ("" if serp <= 10 else ", past the first page")))

    count = _num(current.get("REVIEW_COUNT"))
    if count is not None:
        n = int(count)
        credit = 1 if n >= 100 else 0.5 if n >= 25 else 0
        out.append(Check("REVIEW_COUNT", "Number of reviews", 15, credit,
                         "" if credit == 1 else f"They have {n} Google review{'s' if n != 1 else ''}, "
                         "which is thin next to the stores that win the map pack"))

    rating = _num(current.get("REVIEW_RATING"))
    if rating is not None and rating > 0:
        credit = 1 if rating >= 4.6 else 0.5 if rating >= 4.2 else 0
        out.append(Check("REVIEW_RATING", "Review rating", 10, credit,
                         "" if credit == 1 else f"Their Google rating is {rating:.1f} stars"))

    if "NO_SCHEMA_MARKUP" in current:
        missing = _num(current.get("NO_SCHEMA_MARKUP")) == 1
        out.append(Check("NO_SCHEMA_MARKUP", "Structured data", 5, 0 if missing else 1,
                         "Their homepage has no structured data, so Google gets less to show "
                         "about them (hours, reviews, contact)" if missing else ""))

    age = _num(current.get("BLOG_STALE"))
    if age is not None:
        stale = age >= STALE_DAYS
        out.append(Check("BLOG_STALE", "Site kept up to date", 5, 0 if stale else 1,
                         f"Their site hasn't changed in about {int(age)} days" if stale else ""))

    if "BLOCKS_AI_CRAWLERS" in current:
        blocked = _num(current.get("BLOCKS_AI_CRAWLERS")) == 1
        out.append(Check("BLOCKS_AI_CRAWLERS", "Readable by AI search", 5, 0 if blocked else 1,
                         "Their site blocks AI crawlers, so ChatGPT-style answers can't "
                         "recommend them" if blocked else ""))
    return out


def score(observations: list[dict]) -> Scorecard | None:
    """The scorecard for one company from its latest observations (one row
    per signal, as ``state.get_observations(latest_only=True)`` gives), or
    None when too little is known to score fairly."""
    current = {}
    for row in observations or []:
        if row.get("prospect_id"):
            continue  # a person's signal, not the company's
        code = row.get("signal_code")
        if code and code not in current:
            current[code] = row
    checks = _checks(current)
    weight = sum(c.weight for c in checks)
    if len(checks) < MIN_CHECKS or weight < MIN_WEIGHT:
        return None
    earned = sum(c.weight * c.credit for c in checks)
    return Scorecard(score=round(100 * earned / weight), checks=checks)


async def company_scorecard(state, company_id: str) -> Scorecard | None:
    """The scorecard for a stored company, or None. A failed read is None."""
    if not company_id or state is None or not hasattr(state, "get_observations"):
        return None
    try:
        rows = await state.get_observations(company_id=company_id, latest_only=True, limit=500)
    except Exception:
        return None
    return score(rows)


def writer_lines(card: Scorecard | None) -> list[str]:
    """Fact lines for the Writer's prompt."""
    if card is None:
        return []
    lines = [
        f"- Store check score: {card.score}/100 (our automated check of their Google listing, "
        "reviews, rank and website; it can miss things). You may open with the score as "
        f"\"scored {card.score}/100 on our check\", then name the ONE problem below that costs "
        "them most. Never call it Google's score or an official audit, never invent a problem "
        "that isn't listed, and keep any rank tied to the search and place it was measured from.",
    ]
    lines += [f"  - {p}" for p in card.top()]
    return lines
