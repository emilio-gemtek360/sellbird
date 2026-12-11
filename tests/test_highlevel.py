"""The HighLevel sync: contacts, tags, notes, opportunities, and the never-email pull."""

import asyncio
from types import SimpleNamespace

import pytest

from sellbird import highlevel
from sellbird.config import HighLevelConfig
from sellbird.models.prospect import Prospect
from sellbird.state import StateManager

TOKEN = "pit-test-token-only"
LOCATION = "loc_test_123"


def run(coro):
    return asyncio.run(coro)


class FakeResponse:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body or {}

    def json(self):
        return self._body


class FakeHighLevel:
    """Stands in for httpx against HighLevel: records calls, answers like the API."""

    FIELDS = [{"id": "fldScore0000000000001", "fieldKey": "contact.prospector_score"},
              {"id": "fldProblems000000002", "fieldKey": "contact.prospector_top_problems"},
              {"id": "fldChecked0000000003", "fieldKey": "contact.prospector_checked_on"}]

    def __init__(self, tagged=None, fail=None, stores_fields=True):
        self.calls = []
        self.stores_fields = stores_fields
        self.stored = {}                    # contact path -> {field id: value}
        self.tagged = tagged or {}          # tag -> [emails]
        self.fail = fail or {}              # path suffix -> status

    async def request(self, method, url, json=None, params=None, headers=None):
        path = url.removeprefix(highlevel.BASE_URL)
        self.calls.append({"method": method, "path": path, "json": json, "params": params,
                           "headers": headers})
        for suffix, status in self.fail.items():
            if path.endswith(suffix):
                return FakeResponse(status)
        if path == "/contacts/upsert":
            return FakeResponse(200, {"new": True, "contact": {"id": "c_" + json["email"].split("@")[0]}})
        if path == "/contacts/search":
            emails = self.tagged.get(json["filters"][0]["value"], [])
            page = emails[(json["page"] - 1) * json["pageLimit"]: json["page"] * json["pageLimit"]]
            return FakeResponse(200, {"contacts": [{"email": e} for e in page], "total": len(emails)})
        if path.endswith("/customFields") and method == "GET":
            return FakeResponse(200, {"customFields": self.FIELDS})
        if path.startswith("/contacts/c_") and method == "PUT" and self.stores_fields:
            for f in json.get("customFields", []):
                if "id" in f:
                    self.stored.setdefault(path, {})[f["id"]] = f["fieldValue"]
            return FakeResponse(200, {})
        if path.startswith("/contacts/c_") and method == "GET":
            return FakeResponse(200, {"contact": {"customFields": [
                {"id": k, "value": v} for k, v in self.stored.get(path, {}).items()]}})
        if path == "/opportunities/pipelines":
            return FakeResponse(200, {"pipelines": [{"id": "pl_1", "name": "Sales", "stages": []}]})
        return FakeResponse(201, {})

    def paths(self, method="POST"):
        return [c["path"] for c in self.calls if c["method"] == method]


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("HIGHLEVEL_TOKEN", TOKEN)
    monkeypatch.setenv("HIGHLEVEL_LOCATION_ID", LOCATION)
    sm = StateManager(str(tmp_path / "sellbird.db"))
    run(sm.init_db())
    return sm


def _config(**kw):
    kw.setdefault("enabled", True)
    return SimpleNamespace(highlevel=HighLevelConfig(**kw))


def _add(state, pid="p1", email="avery@example.com"):
    run(state.add_prospect(Prospect(id=pid, first_name="Avery", last_name="Example", email=email,
                                    company="Acme Jewelers", source="company_website")))


def _send_first_email(state, pid="p1", email="avery@example.com", sent_at=None):
    item = run(state.add_outbox_item(prospect_id=pid, to_email=email, subject="Hi", body="Hello",
                                     send_at="2026-01-01T00:00:00", status="approved",
                                     campaign_id="camp1"))
    run(state.update_outbox_item(item, status="sent",
                                 sent_at=sent_at or highlevel._utcnow().isoformat()))


def _tags_sent(fake):
    return [t for c in fake.calls if c["path"].endswith("/tags") for t in c["json"]["tags"]]


# ── Setup ──

def test_off_by_default_and_does_nothing(state):
    fake = FakeHighLevel()
    report = run(highlevel.sync(SimpleNamespace(highlevel=HighLevelConfig()), state, client=fake))
    assert report["problem"] == "" and fake.calls == []


def test_missing_token_or_bad_mapping_is_reported_not_called(state, monkeypatch):
    monkeypatch.delenv("HIGHLEVEL_TOKEN")
    fake = FakeHighLevel()
    assert "HIGHLEVEL_TOKEN" in run(highlevel.sync(_config(), state, client=fake))["problem"]
    assert fake.calls == []
    monkeypatch.setenv("HIGHLEVEL_TOKEN", TOKEN)
    assert "pipeline_id" in highlevel.setup_problem(_config(stage_ids={"won": "s1"}))
    assert "unknown" in highlevel.setup_problem(_config(pipeline_id="p", stage_ids={"closed": "s1"}))


def test_sync_from_is_checked():
    with pytest.raises(ValueError):
        HighLevelConfig(sync_from="everyone")


def test_every_call_carries_the_token_and_api_version(state):
    fake = FakeHighLevel()
    run(highlevel.HighLevelAPI(TOKEN, LOCATION, fake).pipelines())
    headers = fake.calls[0]["headers"]
    assert headers["Authorization"] == f"Bearer {TOKEN}" and headers["Version"] == highlevel.API_VERSION
    assert fake.calls[0]["params"] == {"locationId": LOCATION}


# ── Emailed people become contacts ──

def test_a_person_becomes_a_contact_once_their_first_email_is_sent(state):
    config, fake = _config(), FakeHighLevel()
    _add(state)
    run(highlevel.sync(config, state, client=fake))          # first pass: starts from now
    assert fake.paths() == []
    _send_first_email(state)
    report = run(highlevel.sync(config, state, client=fake))
    assert report["contacts"] == 1
    upsert = next(c for c in fake.calls if c["path"] == "/contacts/upsert")["json"]
    assert upsert == {"locationId": LOCATION, "email": "avery@example.com", "source": "Sellbird",
                      "firstName": "Avery", "lastName": "Example", "companyName": "Acme Jewelers"}
    assert _tags_sent(fake) == ["sellbird", "sellbird-emailed"]
    assert run(highlevel.sync(config, state, client=fake))["contacts"] == 0     # never twice


def test_backfill_sends_people_emailed_before_the_sync_was_on(state):
    config, fake = _config(), FakeHighLevel()
    _add(state)
    _send_first_email(state, sent_at="2026-01-02T00:00:00")
    run(highlevel.sync(config, state, client=fake))
    assert fake.paths() == []
    assert run(highlevel.backfill(config, state, client=fake)) == 1
    assert "/contacts/upsert" in fake.paths()


def test_replied_mode_leaves_cold_prospects_out(state):
    config, fake = _config(sync_from="replied"), FakeHighLevel()
    run(highlevel.sync(config, state, client=fake))
    _add(state)
    _send_first_email(state)
    run(highlevel.sync(config, state, client=fake))
    assert fake.paths() == []


# ── Events: replies, bookings, stages ──

def _prime(config, state, fake):
    """First pass, so the sync's start time is before what the test does next."""
    run(highlevel.sync(config, state, client=fake))
    fake.calls.clear()


def test_a_reply_adds_tags_and_a_note_and_moves_the_opportunity(state):
    config = _config(sync_from="replied", pipeline_id="pl_1",
                     stage_ids={"talking": "st_talk", "won": "st_won"})
    fake = FakeHighLevel()
    _add(state)
    _prime(config, state, fake)
    run(state.set_stage("p1", "talking", by="sellbird", reason="replied"))
    run(state.record_event("reply.received", {"person": run(state.person_for_event("p1")),
                                              "intent": "interested", "text": "Sounds good, tell me more."}))
    report = run(highlevel.sync(config, state, client=fake))
    assert report["failed"] == 0 and report["updates"] == 2
    tags = _tags_sent(fake)
    assert "sellbird-replied" in tags and "sellbird-interested" in tags and "sellbird-stage-talking" in tags
    note = next(c for c in fake.calls if c["path"].endswith("/notes"))["json"]["body"]
    assert "Sounds good, tell me more." in note and "interested" in note
    opp = [c["json"] for c in fake.calls if c["path"] == "/opportunities/upsert"]
    assert opp and all(o["pipelineId"] == "pl_1" and o["contactId"] == "c_avery" for o in opp)
    assert opp[-1]["pipelineStageId"] == "st_talk" and opp[-1]["status"] == "open"
    assert opp[-1]["name"] == "Acme Jewelers - Avery Example"
    assert [p for p in fake.paths() if p == "/contacts/upsert"] == ["/contacts/upsert"]   # id remembered

    fake.calls.clear()
    run(state.set_stage("p1", "won", by="you", manual=True))
    run(highlevel.sync(config, state, client=fake))
    opp = [c["json"] for c in fake.calls if c["path"] == "/opportunities/upsert"]
    assert opp[-1]["status"] == "won" and opp[-1]["pipelineStageId"] == "st_won"


def test_a_booking_is_tagged_and_noted(state):
    config, fake = _config(), FakeHighLevel()
    _add(state)
    _prime(config, state, fake)
    run(state.record_booking("p1", starts_at="2026-03-10T15:00:00"))
    run(highlevel.sync(config, state, client=fake))
    assert "sellbird-meeting-booked" in _tags_sent(fake)
    assert any("2026-03-10T15:00:00" in c["json"]["body"] for c in fake.calls if c["path"].endswith("/notes"))


def test_lost_before_being_emailed_is_not_sent(state):
    config, fake = _config(), FakeHighLevel()
    _add(state)
    _prime(config, state, fake)
    run(state.set_stage("p1", "lost", by="you", manual=True))
    run(highlevel.sync(config, state, client=fake))
    assert fake.paths() == []


def test_new_leads_are_only_sent_in_all_mode(state):
    fake = FakeHighLevel()
    _prime(_config(sync_from="all"), state, fake)
    _add(state)
    run(highlevel.sync(_config(sync_from="all"), state, client=fake))
    assert "sellbird-found" in _tags_sent(fake)


def test_a_failed_call_is_retried_and_a_bad_token_stops_the_pass(state):
    config = _config()
    _add(state)
    _prime(config, state, FakeHighLevel())
    run(state.record_booking("p1"))
    down = FakeHighLevel(fail={"/contacts/upsert": 503})
    report = run(highlevel.sync(config, state, client=down))
    assert report["failed"] >= 1
    # Not due again yet: the retry waits.
    again = FakeHighLevel()
    run(highlevel.sync(config, state, client=again))
    assert "/contacts/upsert" not in again.paths()

    refused = FakeHighLevel(fail={"/contacts/upsert": 401})
    run(state.record_event("reply.received", {"person": {"id": "p1"}, "intent": "question"}))
    report = run(highlevel.sync(config, state, client=refused))
    assert "token" in report["problem"]


# ── Never email your clients ──

def test_contacts_with_a_do_not_email_tag_are_suppressed(state):
    clients = [f"owner{i}@example.com" for i in range(130)]
    config = _config(do_not_email_tags=["client"])
    fake = FakeHighLevel(tagged={"client": clients})
    report = run(highlevel.sync(config, state, client=fake))
    assert report["do_not_email_added"] == 130
    assert len([p for p in fake.paths() if p == "/contacts/search"]) == 2      # paged
    assert run(state.suppressed_among(["owner7@example.com"]))
    search = next(c for c in fake.calls if c["path"] == "/contacts/search")
    assert search["headers"]["Version"] == "v3"
    assert search["json"]["filters"] == [{"field": "tags", "operator": "eq", "value": "client"}]
    # Not checked again until it is due.
    fake.calls.clear()
    run(highlevel.sync(config, state, client=fake))
    assert "/contacts/search" not in fake.paths()


def test_the_heartbeat_runs_the_sync():
    import inspect
    from sellbird import main
    assert "highlevel.sync(config, state)" in inspect.getsource(main)


def test_switching_from_a_test_sub_account_to_the_real_one_starts_clean(state, monkeypatch):
    config = _config()
    _add(state)
    test_account = FakeHighLevel()
    _prime(config, state, test_account)
    run(state.record_booking("p1"))
    run(highlevel.sync(config, state, client=test_account))
    assert "/contacts/upsert" in test_account.paths()

    monkeypatch.setenv("HIGHLEVEL_LOCATION_ID", "loc_real_456")
    real = FakeHighLevel()
    run(highlevel.sync(config, state, client=real))            # starts from now in the real one
    assert real.paths() == []
    run(state.record_event("reply.received", {"person": {"id": "p1"}, "intent": "question"}))
    run(highlevel.sync(config, state, client=real))
    upserts = [c for c in real.calls if c["path"] == "/contacts/upsert"]
    assert upserts and upserts[0]["json"]["locationId"] == "loc_real_456"   # not the test contact id


def _notes(fake):
    return [c["json"]["body"] for c in fake.calls if c["path"].endswith("/notes")]


def test_every_email_sellbird_sends_is_logged_as_a_note(state):
    config, fake = _config(), FakeHighLevel()
    _add(state)
    _prime(config, state, fake)
    _send_first_email(state)
    run(highlevel.sync(config, state, client=fake))
    assert any("Email 1 sent by Sellbird" in n and "Subject: Hi" in n and "Hello" in n for n in _notes(fake))
    fake.calls.clear()
    item = run(state.add_outbox_item(prospect_id="p1", to_email="avery@example.com", subject="Re: Hi",
                                     body="A second note", send_at="2026-01-01T00:00:00",
                                     status="approved", campaign_id="camp1", step=2))
    run(state.update_outbox_item(item, status="sent", sent_at=highlevel._utcnow().isoformat()))
    report = run(highlevel.sync(config, state, client=fake))
    assert report["updates"] == 1
    assert any("Email 2" in n and "A second note" in n for n in _notes(fake))
    assert "/contacts/upsert" not in fake.paths()                       # contact id remembered


def test_follow_ups_to_someone_not_in_highlevel_are_not_logged_in_replied_mode(state):
    config, fake = _config(sync_from="replied"), FakeHighLevel()
    _add(state)
    _prime(config, state, fake)
    _send_first_email(state)
    run(highlevel.sync(config, state, client=fake))
    assert fake.paths() == []


def test_email_logging_can_be_turned_off(state):
    config, fake = _config(log_emails=False), FakeHighLevel()
    _add(state)
    _prime(config, state, fake)
    _send_first_email(state)
    run(highlevel.sync(config, state, client=fake))
    assert "/contacts/upsert" in fake.paths() and _notes(fake) == []


def test_the_write_check_makes_each_kind_of_change_on_a_made_up_contact(state):
    config = _config(pipeline_id="pl_1", stage_ids={"new": "st_new", "talking": "st_talk"})
    fake = FakeHighLevel(tagged={"sellbird-test": ["sellbird-test@example.com"]})
    steps = run(highlevel.write_check(config, highlevel.HighLevelAPI(TOKEN, LOCATION, fake)))
    assert [s for s, r in steps if r != "ok"] == []
    assert [s for s, _ in steps] == ["create contact", "add tags", "add note", "create opportunity",
                                     "move opportunity", "search by tag"]
    assert fake.calls[0]["json"]["email"] == "sellbird-test@example.com"

    refused = FakeHighLevel(fail={"/contacts/upsert": 401})
    steps = run(highlevel.write_check(config, highlevel.HighLevelAPI(TOKEN, LOCATION, refused)))
    assert steps == [("create contact", "failed: HighLevel refused the token (check it and its scopes)")]


def test_a_search_miss_reports_what_highlevel_answered_without_contact_details(state):
    config = _config()
    fake = FakeHighLevel(tagged={"sellbird-test": ["someone-else@example.com"]})
    steps = run(highlevel.write_check(config, highlevel.HighLevelAPI(TOKEN, LOCATION, fake)))
    result = dict(steps)["search by tag"]
    assert "eq/v3: 1 back" in result and "contains/2021-07-28" in result
    assert "someone-else@example.com" not in result


# ── Store check fields ──

def _scored_company(state, pid="p1"):
    from sellbird.models.company import Company
    from sellbird.signals import seed_signal_catalog
    run(seed_signal_catalog(state))
    cid = run(state.add_company(Company(name="Acme Jewelers", domain="acme.example")))
    for code, num in (("UNCLAIMED_LISTING", 1), ("REVIEW_COUNT", 19), ("REVIEW_RATING", 4.8)):
        run(state.add_observation(company_id=cid, signal_code=code, collector="discover", value_num=num))
    run(state.add_prospect(Prospect(id=pid, first_name="Avery", last_name="Example", email="avery@example.com",
                                    company="Acme Jewelers", company_id=cid, source="company_website")))
    return cid


def _field_calls(fake):
    return [c for c in fake.calls if c["method"] == "PUT" and c["path"].startswith("/contacts/")]


def test_the_store_check_fills_the_custom_fields_once(state):
    config = _config(score_fields={"score": "prospector_score", "problems": "contact.prospector_top_problems",
                                   "checked": "contact.prospector_checked_on"})
    fake = FakeHighLevel()
    _scored_company(state)
    _prime(config, state, fake)
    _send_first_email(state)
    run(highlevel.sync(config, state, client=fake))
    calls = _field_calls(fake)
    assert len(calls) == 1 and calls[0]["path"] == "/contacts/c_avery"
    values = {f["id"]: f["fieldValue"] for f in calls[0]["json"]["customFields"]}
    assert values["fldScore0000000000001"] == 25
    assert "isn't claimed" in values["fldProblems000000002"]
    assert values["fldChecked0000000003"] == highlevel._utcnow().date().isoformat()   # first format tried

    fake.calls.clear()                                   # same score: not written again
    run(state.record_booking("p1", starts_at="2026-03-10T15:00:00"))
    run(highlevel.sync(config, state, client=fake))
    assert _field_calls(fake) == []


def test_no_score_fields_no_writes(state):
    config, fake = _config(), FakeHighLevel()
    _scored_company(state)
    _prime(config, state, fake)
    _send_first_email(state)
    run(highlevel.sync(config, state, client=fake))
    assert _field_calls(fake) == []


def test_score_fields_are_checked():
    with pytest.raises(ValueError):
        HighLevelConfig(score_fields={"grade": "contact.x"})
    assert HighLevelConfig(score_fields={"score": " ", "checked": "contact.d"}).score_fields == {"checked": "contact.d"}


def test_the_write_check_fills_the_fields_on_the_test_contact():
    fake = FakeHighLevel()
    steps = run(highlevel.write_check(_config(score_fields={"score": "contact.prospector_score"}),
                                      highlevel.HighLevelAPI(TOKEN, LOCATION, fake)))
    assert dict(steps)["fill store check fields"] == "ok"
    assert dict(steps)["read the fields back"] == "ok"
    assert _field_calls(fake)[0]["json"] == {"customFields": [{"id": "fldScore0000000000001", "fieldValue": 42}]}


def test_the_write_check_fails_when_highlevel_ignores_the_fields():
    fake = FakeHighLevel(stores_fields=False)
    steps = run(highlevel.write_check(_config(score_fields={"score": "contact.prospector_score"}),
                                      highlevel.HighLevelAPI(TOKEN, LOCATION, fake)))
    assert dict(steps)["fill store check fields"] == "ok"
    assert dict(steps)["read the fields back"].startswith("failed: HighLevel accepted the write")


def test_an_unknown_field_key_is_reported():
    fake = FakeHighLevel()
    steps = run(highlevel.write_check(_config(score_fields={"score": "contact.no_such_field"}),
                                      highlevel.HighLevelAPI(TOKEN, LOCATION, fake)))
    assert "no contact custom field 'contact.no_such_field'" in dict(steps)["fill store check fields"]
    assert _field_calls(fake) == []


def test_without_the_fields_scope_ids_are_used_as_given_and_keys_explained():
    fake = FakeHighLevel(fail={"/customFields": 403})
    api = highlevel.HighLevelAPI(TOKEN, LOCATION, fake)
    run(api.set_custom_fields("c_x", {"AbCdEfGhIjKlMnOpQrSt": 7}))
    assert _field_calls(fake)[0]["json"] == {"customFields": [{"id": "AbCdEfGhIjKlMnOpQrSt", "fieldValue": 7}]}
    with pytest.raises(highlevel.HighLevelError, match="locations/customFields.readonly"):
        run(api.set_custom_fields("c_x", {"contact.prospector_score": 7}))


def test_a_refusal_carries_highlevels_reason():
    class Refuses(FakeHighLevel):
        async def request(self, method, url, json=None, params=None, headers=None):
            if method == "PUT":
                return FakeResponse(400, {"message": ["customFields.0.fieldValue must be a date"]})
            return await super().request(method, url, json=json, params=params, headers=headers)
    steps = run(highlevel.write_check(_config(score_fields={"score": "contact.prospector_score"}),
                                      highlevel.HighLevelAPI(TOKEN, LOCATION, Refuses())))
    assert dict(steps)["fill store check fields"].endswith("answered 400 (customFields.0.fieldValue must be a date)")


def test_a_refused_date_is_retried_in_the_next_format():
    class DateTimeField(FakeHighLevel):
        async def request(self, method, url, json=None, params=None, headers=None):
            if method == "PUT" and any(isinstance(f["fieldValue"], str) and len(f["fieldValue"]) == 10
                                       for f in json["customFields"]):
                self.calls.append({"method": method, "path": url, "json": json})
                return FakeResponse(400, {"message": "invalid date"})
            return await super().request(method, url, json=json, params=params, headers=headers)
    fake = DateTimeField()
    api = highlevel.HighLevelAPI(TOKEN, LOCATION, fake)
    from datetime import date
    run(api.set_custom_fields("c_x", {"contact.prospector_score": 7, "contact.prospector_checked_on": date(2026, 12, 11)}))
    sent = [c["json"]["customFields"] for c in fake.calls if c["method"] == "PUT"]
    assert len(sent) == 2 and sent[1][1]["fieldValue"] == "2026-12-11T00:00:00.000Z"
    run(api.set_custom_fields("c_x", {"contact.prospector_checked_on": date(2026, 12, 12)}))
    last = [c["json"]["customFields"] for c in fake.calls if c["method"] == "PUT"][-1]
    assert last[0]["fieldValue"] == "2026-12-12T00:00:00.000Z" and len(sent) + 1 == len(
        [c for c in fake.calls if c["method"] == "PUT"])
