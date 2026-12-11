"""Keep a HighLevel (GoHighLevel / LeadConnector) sub-account in step with Sellbird.

Many small businesses run their leads in HighLevel. With ``highlevel:``
turned on, Sellbird mirrors what it does there, so leads live in one place:

- a **contact** for each person, once their first email is sent (or only
  once they reply, or as soon as they are found: ``sync_from``), tagged
  ``sellbird`` and ``sellbird-emailed``;
- more **tags** as things happen: ``sellbird-replied``, the reply's intent
  (``sellbird-interested``, ``sellbird-said-yes``, ...),
  ``sellbird-meeting-booked`` and the stage they move to;
- each **email Sellbird sends** (first email, follow-ups, answers) and each
  **reply** saved as a note on the contact, and each booking too;
- an **opportunity** in the pipeline you choose, moved to the HighLevel stage
  you map each Sellbird stage to, and marked won or lost with it;
- with ``score_fields``, the person's **store check** (sellbird.scorecard):
  the score, its top problems and the date, in contact custom fields, written
  again only when they change.

And one thing comes back: contacts carrying a tag you name in
``do_not_email_tags`` (your clients, say) are added to Sellbird's never-email
list. Sellbird only ever adds to that list; taking someone off it is yours.

What it reads: the ``events`` table (the same record webhooks are sent from,
so a failed call is retried the same way) and the first email sent to each
person. What it never does: send email, delete anything in HighLevel, or read
HighLevel conversations. The Private Integration token lives in ``.env``.

Config::

    highlevel:
      enabled: true
      sync_from: emailed            # emailed | replied | all
      pipeline_id: ""               # `sellbird highlevel pipelines` lists them
      stage_ids: {talking: "...", meeting_booked: "...", won: "...", lost: "..."}
      do_not_email_tags: [client]

    # .env
    HIGHLEVEL_TOKEN=pit-...          # Settings > Private Integrations
    HIGHLEVEL_LOCATION_ID=...        # Settings > Business Profile
"""

from __future__ import annotations

import logging
import os
import re
from datetime import date, datetime, timedelta, timezone

from sellbird import events as events_mod

logger = logging.getLogger("sellbird.highlevel")

BASE_URL = "https://services.leadconnectorhq.com"
API_VERSION = "2021-07-28"
# Contact search answers only to v3 (an older Version header returns no matches).
SEARCH_API_VERSION = "v3"
TIMEOUT_SECONDS = 20.0
# The event-delivery key this sync uses in event_deliveries, per sub-account.
ENDPOINT = "highlevel"
BATCH = 50
SEARCH_PAGE = 100
MAX_SEARCH_PAGES = 50
SOURCE = "Sellbird"
SCOPES = ("contacts.readonly", "contacts.write", "opportunities.readonly", "opportunities.write")

# Reply intents worth a tag of their own, and the tag's ending.
INTENT_TAGS = {
    "interested": "interested", "accepted_offer": "said-yes", "question": "question",
    "objection": "objection", "not_interested": "not-interested",
    "unsubscribe": "opted-out", "wrong_person": "wrong-person", "new_lead": "new-lead",
}
# Moves that mean "this person belongs in HighLevel" even with sync_from: replied.
ENGAGED_STAGES = ("talking", "meeting_booked", "proposal", "won")
STATUS_FOR_STAGE = {"won": "won", "lost": "lost"}

_SETTING_CONTACT = "contact:"
_SETTING_SCORE = "score:"
_SETTING_SENT_CURSOR = "sent_cursor"
_SETTING_DNE_CHECKED = "dne_checked_at"


class HighLevelError(Exception):
    """A call HighLevel refused or never answered. ``status`` 0 = no answer."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def settings_of(config):
    return getattr(config, "highlevel", None)


def enabled(config) -> bool:
    hl = settings_of(config)
    return bool(hl and hl.enabled)


def setup_problem(config) -> str:
    """Why the sync can't run, or '' when it can."""
    hl = settings_of(config)
    if not hl or not hl.enabled:
        return "it is off (set highlevel.enabled: true)"
    if not os.environ.get(hl.token_env, "").strip():
        return f"{hl.token_env} is not set in .env"
    if not os.environ.get(hl.location_id_env, "").strip():
        return f"{hl.location_id_env} is not set in .env"
    unknown = [s for s in (hl.stage_ids or {}) if s not in ("new", "talking", "meeting_booked",
                                                            "proposal", "won", "lost")]
    if unknown:
        return "highlevel.stage_ids names unknown stages: " + ", ".join(unknown)
    if hl.stage_ids and not hl.pipeline_id:
        return "highlevel.stage_ids is set but highlevel.pipeline_id is empty"
    return ""


def location_of(config) -> str:
    hl = settings_of(config)
    return os.environ.get(hl.location_id_env, "").strip() if hl else ""


def _key(api_or_location, name: str) -> str:
    """A stored key for one sub-account. Everything the sync remembers (which
    contact a person is, how far it got) is kept per Location ID, so moving
    from a test sub-account to the real one starts clean instead of tagging
    contacts that only exist in the test one."""
    location = getattr(api_or_location, "location_id", api_or_location)
    return f"highlevel:{location}:{name}"


def tag(prefix: str, name: str) -> str:
    name = re.sub(r"[^a-z0-9]+", "-", str(name).lower()).strip("-")
    prefix = (prefix or "").strip().strip("-")
    return f"{prefix}-{name}" if prefix else name


def _reason(response) -> str:
    """HighLevel's own short explanation of a refusal, if it gave one."""
    try:
        body = response.json() or {}
    except Exception:
        return ""
    message = body.get("message") if isinstance(body, dict) else None
    if isinstance(message, list):
        message = "; ".join(str(m) for m in message)
    message = " ".join(str(message or "").split())[:300]
    return f" ({message})" if message else ""


class HighLevelAPI:
    """The handful of HighLevel API v2 calls the sync makes."""

    def __init__(self, token: str, location_id: str, client):
        self.location_id = location_id
        self.client = client
        self.headers = {"Authorization": f"Bearer {token}", "Version": API_VERSION,
                        "Accept": "application/json", "Content-Type": "application/json",
                        "User-Agent": "Sellbird-HighLevel/1"}

    async def _call(self, method: str, path: str, *, json=None, params=None, version: str = "") -> dict:
        headers = dict(self.headers, Version=version) if version else self.headers
        try:
            response = await self.client.request(method, BASE_URL + path, json=json,
                                                 params=params, headers=headers)
        except Exception as e:   # a timeout, a refused connection
            raise HighLevelError(f"{method} {path} got no answer ({type(e).__name__})") from None
        if response.status_code == 429:
            raise HighLevelError("HighLevel's rate limit was reached", 429)
        if response.status_code in (401, 403):
            raise HighLevelError("HighLevel refused the token (check it and its scopes)",
                                 response.status_code)
        if not 200 <= response.status_code < 300:
            raise HighLevelError(f"{method} {path} answered {response.status_code}"
                                 + _reason(response), response.status_code)
        try:
            return response.json() or {}
        except ValueError:
            return {}

    async def upsert_contact(self, person: dict) -> str:
        body = {"locationId": self.location_id, "email": person["email"], "source": SOURCE}
        for key, field in (("first_name", "firstName"), ("last_name", "lastName"),
                           ("company", "companyName"), ("website", "website"), ("phone", "phone")):
            if person.get(key):
                body[field] = person[key]
        answer = await self._call("POST", "/contacts/upsert", json=body)
        contact_id = (answer.get("contact") or {}).get("id") or answer.get("id") or ""
        if not contact_id:
            raise HighLevelError("HighLevel answered without a contact id")
        return contact_id

    async def add_tags(self, contact_id: str, tags: list[str]) -> None:
        if tags:
            await self._call("POST", f"/contacts/{contact_id}/tags", json={"tags": tags})

    async def add_note(self, contact_id: str, text: str) -> None:
        await self._call("POST", f"/contacts/{contact_id}/notes", json={"body": text[:5000]})

    async def field_ids(self) -> dict[str, str] | None:
        """The sub-account's contact custom fields, keyed by both their key
        ("contact.<name>") and their id, each giving the id. None when the
        token may not read them (it needs locations/customFields.readonly)."""
        if getattr(self, "_field_ids", None) is None:
            try:
                answer = await self._call("GET", f"/locations/{self.location_id}/customFields",
                                          params={"model": "contact"})
            except HighLevelError as e:
                if e.status in (401, 403):
                    return None
                raise
            ids: dict[str, str] = {}
            for field in answer.get("customFields") or []:
                if field.get("id"):
                    ids[field["id"]] = field["id"]
                    if field.get("fieldKey"):
                        ids[_field_key(field["fieldKey"])] = field["id"]
            self._field_ids = ids
        return self._field_ids

    async def set_custom_fields(self, contact_id: str, values: dict[str, object]) -> None:
        """Write contact custom fields named by key ("contact.<name>" or
        "<name>") or by id. HighLevel answers 200 to a field named by a key it
        doesn't match and stores nothing, so fields are sent by id: looked up
        once from the sub-account, or taken as given when that isn't allowed."""
        if not values:
            return
        ids = await self.field_ids()
        items = []
        for ref, value in values.items():
            ref = str(ref).strip()
            if ids is not None:
                field_id = ids.get(ref) or ids.get(_field_key(ref))
                if not field_id:
                    raise HighLevelError(f"this sub-account has no contact custom field {ref!r} "
                                         "(check its key under Settings, Custom Fields)")
                items.append({"id": field_id, "fieldValue": value})
            elif _FIELD_ID.match(ref):
                items.append({"id": ref, "fieldValue": value})
            else:
                raise HighLevelError("the token can't look up custom field ids: add the scope "
                                     "locations/customFields.readonly to the Private Integration, "
                                     "or put each field's id in highlevel.score_fields")
        # A date goes in the first format HighLevel takes: date fields and
        # "Date & time" fields accept different ones, and refuse the other
        # with a 400. The format that worked is kept for later writes.
        formats = list(_DATE_FORMATS)
        if getattr(self, "_date_format", None) in formats:
            formats.remove(self._date_format)
            formats.insert(0, self._date_format)
        has_date = any(isinstance(i["fieldValue"], date) for i in items)
        for n, fmt in enumerate(formats if has_date else [None]):
            body = [dict(i, fieldValue=fmt(i["fieldValue"]) if fmt and isinstance(i["fieldValue"], date)
                         else i["fieldValue"]) for i in items]
            try:
                await self._call("PUT", f"/contacts/{contact_id}", json={"customFields": body})
            except HighLevelError as e:
                if e.status == 400 and has_date and n + 1 < len(formats):
                    continue
                raise
            if fmt:
                self._date_format = fmt
            return

    async def custom_field_values(self, contact_id: str) -> dict[str, object]:
        """A contact's custom field values by field id."""
        answer = await self._call("GET", f"/contacts/{contact_id}")
        fields = (answer.get("contact") or answer).get("customFields") or []
        return {f.get("id"): f.get("value", f.get("fieldValue")) for f in fields if f.get("id")}

    async def upsert_opportunity(self, contact_id: str, pipeline_id: str, name: str, *,
                                 stage_id: str = "", status: str = "open") -> None:
        body = {"locationId": self.location_id, "pipelineId": pipeline_id,
                "contactId": contact_id, "name": name[:200], "status": status}
        if stage_id:
            body["pipelineStageId"] = stage_id
        await self._call("POST", "/opportunities/upsert", json=body)

    async def pipelines(self) -> list[dict]:
        answer = await self._call("GET", "/opportunities/pipelines",
                                  params={"locationId": self.location_id})
        return answer.get("pipelines") or []

    async def search_probe(self, tag_name: str) -> str:
        """What a tag search answers, without any contact's details: for
        `sellbird highlevel test --write` when the search finds nothing."""
        parts = []
        for operator in ("eq", "contains"):
            for version in (SEARCH_API_VERSION, API_VERSION):
                try:
                    answer = await self._call("POST", "/contacts/search", version=version, json={
                        "locationId": self.location_id, "page": 1, "pageLimit": 20,
                        "filters": [{"field": "tags", "operator": operator,
                                     "value": str(tag_name).strip().lower()}]})
                except HighLevelError as e:
                    parts.append(f"{operator}/{version}: {e}")
                    continue
                contacts = answer.get("contacts") or []
                first = contacts[0] if contacts and isinstance(contacts[0], dict) else {}
                parts.append(f"{operator}/{version}: {len(contacts)} back, total={answer.get('total')}, "
                             f"answer keys={sorted(answer)[:8]}, contact keys={sorted(first)[:12]}")
        return " | ".join(parts)

    async def emails_tagged(self, tag_name: str) -> list[str]:
        """Every email address on a contact carrying ``tag_name``."""
        found: list[str] = []
        search_after = None
        for page in range(1, MAX_SEARCH_PAGES + 1):
            body = {"locationId": self.location_id, "page": page, "pageLimit": SEARCH_PAGE,
                    "filters": [{"field": "tags", "operator": "eq",
                                 "value": str(tag_name).strip().lower()}]}
            if search_after:
                body["searchAfter"] = search_after
            answer = await self._call("POST", "/contacts/search", json=body, version=SEARCH_API_VERSION)
            contacts = answer.get("contacts") or []
            search_after = contacts[-1].get("searchAfter") if contacts else None
            for c in contacts:
                for email in [c.get("email")] + list(c.get("additionalEmails") or []):
                    if isinstance(email, dict):
                        email = email.get("email")
                    if email and "@" in str(email):
                        found.append(str(email).strip().lower())
            total = answer.get("total")
            if (len(contacts) < SEARCH_PAGE or answer.get("hasMore") is False
                    or (isinstance(total, int) and page * SEARCH_PAGE >= total)):
                break
        return sorted(set(found))


def _api(config, client) -> HighLevelAPI:
    hl = settings_of(config)
    return HighLevelAPI(os.environ[hl.token_env].strip(), os.environ[hl.location_id_env].strip(),
                        client)


async def _person(state, prospect_id: str) -> dict | None:
    prospect = await state.get_prospect(prospect_id)
    if prospect is None or not prospect.email:
        return None
    website = ""
    if prospect.company_id:
        company = await state.get_company(prospect.company_id)
        if company is not None:
            website = getattr(company, "website", "") or getattr(company, "domain", "") or ""
    return {"id": prospect.id, "email": prospect.email, "first_name": prospect.first_name,
            "last_name": prospect.last_name, "company": prospect.company, "website": website,
            "phone": prospect.phone}


async def push(config, state, api: HighLevelAPI, prospect_id: str, *, tags=(), note: str = "",
               stage: str = "") -> bool:
    """Make sure the person is a HighLevel contact, then add tags, a note and
    the opportunity's stage. False when Sellbird has no address for them."""
    hl = settings_of(config)
    person = await _person(state, prospect_id)
    if person is None:
        return False
    key = _key(api, _SETTING_CONTACT + prospect_id)
    contact_id = await state.get_setting(key)
    if not contact_id:
        contact_id = await api.upsert_contact(person)
        await state.set_setting(key, contact_id)
    await api.add_tags(contact_id, [hl.tag_prefix.strip() or "sellbird"]
                       + [tag(hl.tag_prefix, t) for t in tags])
    if note:
        await api.add_note(contact_id, note)
    await push_scorecard(config, state, api, prospect_id, contact_id)
    if hl.pipeline_id:
        if not stage:
            stage = (await state.person_for_event(prospect_id)).get("stage") or "new"
        name = " - ".join(x for x in (person["company"],
                                     " ".join(x for x in (person["first_name"], person["last_name"]) if x))
                          if x) or person["email"]
        await api.upsert_opportunity(contact_id, hl.pipeline_id, name,
                                     stage_id=(hl.stage_ids or {}).get(stage, ""),
                                     status=STATUS_FOR_STAGE.get(stage, "open"))
    return True


def _date_iso(d: date) -> str:
    return d.isoformat()


def _noon_utc(d: date) -> datetime:
    """Noon UTC, so a "Date & time" field shows the same day from Hawaii to
    Asia (midnight UTC shows as the evening before across the Americas)."""
    return datetime(d.year, d.month, d.day, 12, tzinfo=timezone.utc)


def _date_and_time(d: date) -> str:
    return _noon_utc(d).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _date_epoch_ms(d: date) -> int:
    return int(_noon_utc(d).timestamp() * 1000)


_DATE_FORMATS = (_date_iso, _date_and_time, _date_epoch_ms)

_FIELD_ID = re.compile(r"^[A-Za-z0-9]{15,40}$")


def _field_key(key: str) -> str:
    """HighLevel names a contact field's key "contact.<name>"; accept either."""
    key = key.strip()
    return key if "." in key else f"contact.{key}"


async def push_scorecard(config, state, api: HighLevelAPI, prospect_id: str, contact_id: str) -> bool:
    """Write the person's store check into the custom fields named in
    ``score_fields``. True when something was written; nothing is written
    when the score and problems are as last written, or there is no score."""
    fields = settings_of(config).score_fields or {}
    if not fields or not contact_id:
        return False
    from sellbird.scorecard import company_scorecard
    prospect = await state.get_prospect(prospect_id)
    card = await company_scorecard(state, getattr(prospect, "company_id", "") or "")
    if card is None:
        return False
    problems = "\n".join(f"- {p}" for p in card.top())
    fingerprint = f"{card.score}\n{problems}"
    key = _key(api, _SETTING_SCORE + prospect_id)
    if await state.get_setting(key) == fingerprint:
        return False
    values = {"score": card.score, "problems": problems or "None found",
              "checked": _utcnow().date()}
    await api.set_custom_fields(contact_id, {fields[name]: values[name]
                                             for name in ("score", "problems", "checked") if name in fields})
    await state.set_setting(key, fingerprint)
    return True


async def _known(state, api, prospect_id: str) -> bool:
    return bool(await state.get_setting(_key(api, _SETTING_CONTACT + prospect_id)))


async def handle_event(config, state, api: HighLevelAPI, event: dict) -> bool:
    """Mirror one stored event. True when something was sent to HighLevel."""
    hl = settings_of(config)
    data = events_mod.envelope(event)["data"]
    pid = ((data or {}).get("person") or {}).get("id") or ""
    if not pid:
        return False
    kind = event["type"]
    if kind == "lead.created":
        if hl.sync_from != "all":
            return False
        return await push(config, state, api, pid, tags=["found"], stage="new")
    if kind == "reply.received":
        intent = str(data.get("intent") or "")
        tags = ["replied"] + ([INTENT_TAGS[intent]] if intent in INTENT_TAGS else [])
        text = str(data.get("text") or "").strip()
        note = f"Reply received through Sellbird (read as: {intent or 'unknown'}).\n\n{text}"
        return await push(config, state, api, pid, tags=tags, note=note)
    if kind == "meeting.booked":
        meeting = data.get("meeting") or {}
        when = meeting.get("starts_at") or "time not known yet"
        note = f"Meeting booked through Sellbird ({when}). {meeting.get('note') or ''}".strip()
        return await push(config, state, api, pid, tags=["meeting-booked"], note=note,
                          stage="meeting_booked")
    if kind == "stage.changed":
        to = str(data.get("to") or "")
        if not to or to == "new":
            return False
        if not await _known(state, api, pid) and hl.sync_from != "all" and to not in ENGAGED_STAGES:
            return False     # e.g. lost before they were ever emailed
        return await push(config, state, api, pid, tags=[f"stage-{to}"], stage=to)
    return False


def _email_note(row: dict) -> str:
    what = "Reply" if row.get("kind") == "reply" else f"Email {row.get('step') or 1}"
    return (f"{what} sent by Sellbird to {row.get('to_email', '')}\n"
            f"Subject: {row.get('subject') or ''}\n\n{row.get('body') or ''}")


async def handle_sent_email(config, state, api, row: dict) -> bool:
    """Mirror one sent email. The first email of a sequence makes the person a
    contact (with sync_from emailed or all); any later email is logged as a
    note on a contact that already exists. True when HighLevel was called."""
    hl = settings_of(config)
    pid = row["prospect_id"]
    first = row.get("kind") == "sequence" and int(row.get("step") or 1) == 1
    note = _email_note(row) if hl.log_emails else ""
    if first and hl.sync_from in ("emailed", "all"):
        return await push(config, state, api, pid, tags=["emailed"], note=note)
    if note and (await _known(state, api, pid) or hl.sync_from == "all"):
        return await push(config, state, api, pid, note=note)
    return False


async def _sync_sent_emails(config, state, api, report) -> None:
    cursor_key = _key(api, _SETTING_SENT_CURSOR)
    cursor = await state.get_setting(cursor_key)
    if not cursor:   # first run: from now on; `sellbird highlevel sync --backfill` does the past
        await state.set_setting(cursor_key, _utcnow().isoformat())
        return
    for row in await state.emails_sent_since(cursor, BATCH):
        try:
            if await handle_sent_email(config, state, api, row):
                report["contacts" if row.get("kind") == "sequence" and int(row.get("step") or 1) == 1
                       else "updates"] += 1
        except HighLevelError as e:
            if e.status not in (400, 404, 422):
                raise          # try this one again next cycle
            report["failed"] += 1   # HighLevel won't take this one; don't hold up the rest
            logger.warning(f"HighLevel: skipped one email: {e}")
        await state.set_setting(cursor_key, row["sent_at"])


async def _sync_events(config, state, api, report) -> None:
    endpoint = f"{ENDPOINT}:{api.location_id}"
    since = await state.webhook_first_seen(endpoint)
    for event in await state.events_due_for(endpoint, since=since, limit=BATCH):
        attempts = int(event.get("attempts") or 0) + 1
        try:
            sent = await handle_event(config, state, api, event)
        except HighLevelError as e:
            again = None if e.status in (400, 404, 422) else events_mod.next_attempt_after(attempts)
            await state.record_delivery(event["id"], endpoint, status="retrying" if again else "failed",
                                        attempts=attempts, response_status=e.status, error=str(e),
                                        next_attempt_at=again)
            report["failed"] += 1
            if e.status in (401, 403, 429):
                raise      # no point trying the rest this cycle
            continue
        await state.record_delivery(event["id"], endpoint, status="delivered" if sent else "skipped",
                                    attempts=attempts if sent else 0, response_status=200 if sent else 0)
        if sent:
            report["updates"] += 1


async def pull_do_not_email(config, state, api, *, force: bool = False) -> int:
    """Add HighLevel contacts carrying a do-not-email tag to the never-email
    list. Returns how many addresses were new to it."""
    hl = settings_of(config)
    tags = [t for t in (hl.do_not_email_tags or []) if str(t).strip()]
    if not tags:
        return 0
    if not force:
        last = await state.get_setting(_key(api, _SETTING_DNE_CHECKED))
        if last:
            try:
                if _utcnow() - datetime.fromisoformat(last) < timedelta(
                        hours=hl.check_do_not_email_every_hours):
                    return 0
            except ValueError:
                pass
    added = 0
    for t in tags:
        for email in await api.emails_tagged(str(t).strip()):
            try:
                if await state.add_suppression("address", email, "imported",
                                               source=f"highlevel tag {t}"):
                    added += 1
            except ValueError:
                continue
    await state.set_setting(_key(api, _SETTING_DNE_CHECKED), _utcnow().isoformat())
    return added


TEST_CONTACT = {"email": "sellbird-test@example.com", "first_name": "Sellbird", "last_name": "Test",
                "company": "Sellbird test contact"}


async def _fields_saved(api: HighLevelAPI, contact_id: str, fields: dict, sample: dict) -> None:
    """Raise unless the test contact now holds the sample score and problem
    (the date is left out: HighLevel stores it in its own format)."""
    stored = {str(v).strip() for v in (await api.custom_field_values(contact_id)).values()}
    missing = [n for n in ("score", "problems") if n in fields
               and str(sample[n]).strip() not in stored
               and not (n == "score" and any(_same_number(v, sample[n]) for v in stored))]
    if missing:
        raise HighLevelError("HighLevel accepted the write but the contact doesn't show "
                             + " or ".join(missing) + " (check the field keys and types)")


def _same_number(text: str, number) -> bool:
    try:
        return float(text) == float(number)
    except (TypeError, ValueError):
        return False


async def write_check(config, api: HighLevelAPI) -> list[tuple[str, str]]:
    """Make each kind of change the sync makes, on one made-up contact
    (sellbird-test@example.com), so a test sub-account shows what to expect.
    Returns (step, result) pairs; stops at the first refusal. Nothing is
    deleted afterwards: remove the test contact in HighLevel when done."""
    hl = settings_of(config)
    steps: list[tuple[str, str]] = []

    async def step(name, coro):
        try:
            result = await coro
            steps.append((name, "ok"))
            return result, True
        except HighLevelError as e:
            steps.append((name, f"failed: {e}"))
            return None, False

    contact_id, ok = await step("create contact", api.upsert_contact(TEST_CONTACT))
    if not ok:
        return steps
    test_tag = tag(hl.tag_prefix, "test")
    _, ok = await step("add tags", api.add_tags(contact_id, [hl.tag_prefix.strip() or "sellbird", test_tag]))
    if ok:
        await step("add note", api.add_note(contact_id, "Test note from `sellbird highlevel test --write`."))
    fields = hl.score_fields or {}
    if fields:
        sample = {"score": 42, "problems": "- Test problem from `sellbird highlevel test --write`",
                  "checked": _utcnow().date()}
        _, ok = await step("fill store check fields", api.set_custom_fields(
            contact_id, {fields[n]: sample[n] for n in ("score", "problems", "checked") if n in fields}))
        if ok:
            _, ok = await step("read the fields back", _fields_saved(api, contact_id, fields, sample))
    if hl.pipeline_id:
        name = "Sellbird test contact - Sellbird Test"
        stages = hl.stage_ids or {}
        await step("create opportunity", api.upsert_opportunity(
            contact_id, hl.pipeline_id, name, stage_id=stages.get("new", "")))
        if stages.get("talking"):
            await step("move opportunity", api.upsert_opportunity(
                contact_id, hl.pipeline_id, name, stage_id=stages["talking"]))
    found, ok = await step("search by tag", api.emails_tagged(test_tag))
    if ok and TEST_CONTACT["email"] not in (found or []):
        try:
            probe = await api.search_probe(test_tag)
        except Exception as e:      # the probe only explains; it never fails the check
            probe = type(e).__name__
        steps[-1] = ("search by tag", "ran, but the test contact wasn't found "
                                      "(HighLevel's search can lag a minute). What it answered: " + probe)
    return steps


async def backfill(config, state, *, client=None) -> int:
    """Push everyone Sellbird has already emailed, with their emails as
    notes. Returns how many emails were mirrored."""
    own = client is None
    if own:
        import httpx
        client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False)
    try:
        api = _api(config, client)
        count, cursor = 0, ""
        while True:
            rows = await state.emails_sent_since(cursor, BATCH)
            if not rows:
                break
            for row in rows:
                if await handle_sent_email(config, state, api, row):
                    count += 1
                cursor = row["sent_at"]
        if cursor and cursor > (await state.get_setting(_key(api, _SETTING_SENT_CURSOR)) or ""):
            await state.set_setting(_key(api, _SETTING_SENT_CURSOR), cursor)
        return count
    finally:
        if own:
            await client.aclose()


async def sync(config, state, *, client=None) -> dict:
    """One pass: first emails, then events, then the do-not-email tags.
    Safe to call every heartbeat; does nothing while the sync is off."""
    report = {"contacts": 0, "updates": 0, "failed": 0, "do_not_email_added": 0, "problem": ""}
    if not enabled(config):
        return report
    problem = setup_problem(config)
    if problem:
        report["problem"] = problem
        return report
    own = client is None
    if own:
        import httpx
        client = httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False)
    try:
        api = _api(config, client)
        try:
            await _sync_sent_emails(config, state, api, report)
            await _sync_events(config, state, api, report)
            report["do_not_email_added"] = await pull_do_not_email(config, state, api)
        except HighLevelError as e:
            report["problem"] = str(e)
    finally:
        if own:
            await client.aclose()
    return report
