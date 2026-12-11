"""The store check: a score out of 100 from signals already observed
(sellbird.scorecard), and the Writer leading with it when writer.scorecard is on."""

import pytest

from sellbird.agents.writer import Writer
from sellbird.config import WriterConfig
from sellbird.models.company import Company
from sellbird.scorecard import MIN_CHECKS, score, writer_lines
from sellbird.signals import seed_signal_catalog
from tests.test_writer_require_tip import add, config
from tests.test_writer_retry import GOOD, FakeBrain, state, status  # noqa: F401  (state is a fixture)


def obs(code, num=None, text=""):
    return {"signal_code": code, "value_num": num, "value_text": text, "prospect_id": ""}


def test_a_strong_store_scores_full_marks():
    card = score([obs("UNCLAIMED_LISTING", 0), obs("MAPS_RANK", 2, "jewelry store Springfield"),
                  obs("REVIEW_COUNT", 240), obs("REVIEW_RATING", 4.8)])
    assert card.score == 100 and card.problems == [] and card.top() == []


def test_a_weak_store_lists_its_worst_problems_first():
    card = score([obs("UNCLAIMED_LISTING", 1), obs("MAPS_RANK", 14, "engagement rings Springfield"),
                  obs("REVIEW_COUNT", 19), obs("REVIEW_RATING", 4.9), obs("NO_SCHEMA_MARKUP", 1)])
    # earned: rating 10 of 65 known points
    assert card.score == round(100 * 10 / 65) == 15
    top = card.top()
    assert len(top) == 3
    assert top[0].startswith('Searching "engagement rings Springfield" from the city centre')
    assert "#14" in top[0]
    assert "19 Google reviews" in " ".join(top)
    assert "isn't claimed" in " ".join(top)


def test_partial_credit_and_rank_without_a_phrase():
    card = score([obs("SERP_RANK", 7), obs("REVIEW_COUNT", 60), obs("REVIEW_RATING", 4.4)])
    assert card.score == 50
    assert card.top()[0].startswith("Searching for their trade on Google")


def test_too_little_known_gives_no_score():
    assert score([obs("REVIEW_COUNT", 12), obs("REVIEW_RATING", 3.9)]) is None   # 2 checks
    assert score([obs("NO_SCHEMA_MARKUP", 1), obs("BLOG_STALE", 400),
                  obs("BLOCKS_AI_CRAWLERS", 1)]) is None                      # 15 points
    assert MIN_CHECKS == 3 and score([]) is None


def test_unknown_and_unusable_values_are_left_out_not_failed():
    card = score([obs("UNCLAIMED_LISTING", 0), obs("REVIEW_COUNT", 150), obs("REVIEW_RATING", 4.7),
                  obs("MAPS_RANK", None), obs("SERP_RANK", 0), obs("NO_ONLINE_BOOKING", 1)])
    assert card.score == 100
    assert {c.code for c in card.checks} == {"UNCLAIMED_LISTING", "REVIEW_COUNT", "REVIEW_RATING"}


def test_a_person_signal_is_not_the_company_s_and_the_first_row_wins():
    rows = [{**obs("REVIEW_COUNT", 5), "prospect_id": "p1"}, obs("REVIEW_COUNT", 300),
            obs("REVIEW_COUNT", 2), obs("UNCLAIMED_LISTING", 0), obs("REVIEW_RATING", 5.0)]
    assert score(rows).score == 100


def test_no_website_fails_its_check():
    card = score([obs("NO_WEBSITE", 1), obs("UNCLAIMED_LISTING", 0), obs("REVIEW_COUNT", 100)])
    assert card.score == round(100 * 30 / 45)
    assert "no website" in card.top()[0]


def test_writer_lines_carry_the_guard_rails():
    lines = writer_lines(score([obs("UNCLAIMED_LISTING", 1), obs("REVIEW_COUNT", 3), obs("REVIEW_RATING", 4.0)]))
    assert lines[0].startswith("- Store check score: 0/100")
    assert "Never call it Google's score" in lines[0]
    assert all(line.startswith("  - ") for line in lines[1:]) and len(lines) == 4
    assert writer_lines(None) == []


def test_the_option_is_off_by_default():
    assert WriterConfig().scorecard is False


class RecordingBrain(FakeBrain):
    def __init__(self, reply):
        super().__init__(reply=reply)
        self.prompts = []

    async def think_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return await super().think_json(prompt, **kw)


async def _store(state):
    await seed_signal_catalog(state)
    cid = await state.add_company(Company(name="Co1", domain="co1.example"))
    for code, num, text in (("UNCLAIMED_LISTING", 1, ""), ("REVIEW_COUNT", 19, ""),
                            ("MAPS_RANK", 9, "jewelry store Springfield")):
        await state.add_observation(company_id=cid, signal_code=code, collector="discover",
                                    value_num=num, value_text=text)
    return cid


@pytest.mark.asyncio
async def test_writer_leads_with_the_score_when_on(state):
    pid = await add(state, 1, company_id=await _store(state))
    cfg = config()
    cfg.writer.scorecard = True
    cfg.channels.email.provider = "gmail"
    brain = RecordingBrain(GOOD)
    await Writer(brain, state, cfg, None).run()
    assert await status(state, pid) == "queued"
    prompt = next(p for p in brain.prompts if "Store check" in p)
    assert "Store check score: 20/100" in prompt and '"jewelry store Springfield"' in prompt


@pytest.mark.asyncio
async def test_writer_never_sees_a_score_when_off(state):
    await add(state, 1, company_id=await _store(state))
    cfg = config()
    cfg.channels.email.provider = "gmail"
    brain = RecordingBrain(GOOD)
    await Writer(brain, state, cfg, None).run()
    assert brain.prompts and not any("Store check score" in p for p in brain.prompts)


@pytest.mark.asyncio
async def test_a_score_is_something_to_write_about(state):
    pid = await add(state, 1, company_id=await _store(state))
    cfg = config(require_tip=True, site_facts=False)
    cfg.writer.scorecard = True
    await Writer(RecordingBrain(GOOD), state, cfg, None).run()
    assert await status(state, pid) == "queued"
