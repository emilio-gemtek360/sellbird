# HighLevel

If you run your leads in HighLevel (GoHighLevel, LeadConnector), Sellbird can
keep one sub-account in step with what it does, so every lead lives in one
place. It is off until you turn it on.

What Sellbird puts in HighLevel:

| When | In HighLevel |
|---|---|
| Their first email is sent | A contact (source "Sellbird"), tagged `sellbird` and `sellbird-emailed`, with the email as a note |
| A follow-up or an answer is sent | The email as a note on that contact |
| They reply | Tags `sellbird-replied` and what the reply reads as (`sellbird-interested`, `sellbird-said-yes`, `sellbird-question`, `sellbird-not-interested`, `sellbird-opted-out`, ...), and the reply as a note |
| A meeting is booked | Tag `sellbird-meeting-booked` and a note with the time |
| Their stage changes | Tag `sellbird-stage-<stage>`, and the opportunity moves to the stage you mapped |

What it reads back: contacts carrying a tag you choose (your clients, say)
are added to Sellbird's never-email list.

What it never does: send email, delete or overwrite anything in HighLevel,
or read your HighLevel conversations. It only adds contacts, tags, notes and
opportunities. Sellbird only ever adds to the never-email list; taking
someone off is yours (`sellbird suppressions remove <id>`).

## Try it on a test sub-account first

Everything Sellbird remembers about HighLevel (which contact a person is, how
far it has synced) is kept per sub-account. Switching from a test
sub-account to the real one starts clean: nothing meant for the test account
lands in the real one.

1. **Make a test sub-account** in your agency (or use a spare one).
2. **Create a Private Integration token in that sub-account**: Settings →
   Private Integrations → Create new integration. If you don't see it, turn
   it on under Labs. Give it these scopes and nothing else:
   `contacts.readonly`, `contacts.write`, `opportunities.readonly`,
   `opportunities.write`, plus `locations/customFields.readonly` if you use
   `score_fields` (below). HighLevel shows the token once: copy it.
3. **Find its Location ID**: Settings → Business Profile.
4. **Put both in `.env`**, typed by you (never pasted into a chat):

   ```
   HIGHLEVEL_TOKEN=pit-...
   HIGHLEVEL_LOCATION_ID=...
   ```

5. **Check the connection and list the pipelines**:

   ```bash
   sellbird highlevel pipelines
   ```

   It prints the sub-account it reached, each pipeline's `pipeline_id` and
   each stage's id. This works before the sync is turned on.

6. **Turn it on** in the config file Sellbird reads (`sellbird.local.yaml`
   if you trained Sellbird, else `sellbird.yaml`):

   ```yaml
   highlevel:
     enabled: true
     sync_from: emailed          # emailed | replied | all
     pipeline_id: "..."          # leave empty for contacts and tags only
     stage_ids:                  # Sellbird stage -> HighLevel stage id
       new: "..."
       talking: "..."
       meeting_booked: "..."
       won: "..."
       lost: "..."
     do_not_email_tags: [client]
   ```

7. **Try every kind of change on a made-up contact**:

   ```bash
   sellbird highlevel test --write
   ```

   It creates `sellbird-test@example.com`, adds tags and a note, puts it in
   the pipeline and moves it one stage, then searches for it by tag. Each
   step prints ok or why it failed. Delete the test contact afterwards.

8. **Run one pass** and look at the test sub-account:

   ```bash
   sellbird highlevel sync              # what happened since the sync was turned on
   sellbird highlevel sync --backfill   # also everyone Sellbird already emailed
   ```

   A running Sellbird (`sellbird run`) does the same every heartbeat.
   `sellbird highlevel` on its own shows whether the sync is on, which
   sub-account it points at, and what is missing.

9. **Move to the real sub-account** when it looks right: make a token there
   the same way, replace both values in `.env`, update `pipeline_id` and
   `stage_ids` from `sellbird highlevel pipelines` (ids differ between
   sub-accounts), then run `sellbird highlevel sync --backfill` once.

   If the test sub-account had contacts with a `do_not_email_tags` tag,
   those addresses stay on Sellbird's never-email list.
   `sellbird suppressions` lists them (the source says `highlevel tag ...`).

## Settings

| Setting | Default | What it does |
|---|---|---|
| `enabled` | `false` | Turns the sync on |
| `sync_from` | `emailed` | Who goes to HighLevel: `emailed` once their first email is sent, `replied` only once they write back, book or move forward, `all` as soon as they are found |
| `log_emails` | `true` | Each email Sellbird sends is saved as a note on the contact |
| `tag_prefix` | `sellbird` | The start of every tag Sellbird adds |
| `pipeline_id` | empty | An opportunity per person in this pipeline. Empty = no opportunities |
| `stage_ids` | empty | Sellbird stage (`new`, `talking`, `meeting_booked`, `proposal`, `won`, `lost`) to HighLevel stage id. A stage left out leaves the opportunity where it is. `won` and `lost` also set the opportunity's status |
| `do_not_email_tags` | empty | Contacts with any of these tags are never emailed |
| `check_do_not_email_every_hours` | `6` | How often those tags are read |
| `score_fields` | empty | Writes each person's store check (`writer.scorecard`, see `docs/signals-and-pipeline.md`) into contact custom fields: `score` (a number field), `problems` (multi-line text, one problem per line) and `checked` (a date field). Each value is the field's key as HighLevel shows it under Settings, Custom Fields, for example `contact.prospector_score`, or the field's id. HighLevel answers "ok" to a field named by a key it doesn't match and stores nothing, so Sellbird looks up each field's id, which needs the token scope `locations/customFields.readonly` (without it, give the ids instead of the keys). The fields are written when the person is synced, and again only when the score or problems change. `sellbird highlevel test --write` fills them on the test contact and reads them back, so a write HighLevel ignored shows as failed |
| `token_env` | `HIGHLEVEL_TOKEN` | The `.env` variable holding the token |
| `location_id_env` | `HIGHLEVEL_LOCATION_ID` | The `.env` variable holding the Location ID |

Store check fields, after you create the three custom fields in HighLevel:

```yaml
highlevel:
  score_fields:
    score: contact.prospector_score
    problems: contact.prospector_top_problems
    checked: contact.prospector_checked_on
```

## Why emails don't go out through HighLevel

Sellbird sends from your own mailbox (a Google Workspace inbox on a separate
sending domain is the recommended setup) and logs every email on the
HighLevel contact, so you see the whole thread there. HighLevel's own email
service is built for marketing to people who opted in. Cold email from it
tends to land in spam and can get a sub-account's sending paused. Cold texts
are never sent: US law (TCPA) and the carrier rules for business numbers
need the person's consent first, and Sellbird texts only people with a
recorded yes (`docs/texting.md`).

## When a call fails

Each change is retried on the same schedule as webhooks (1 minute, 5
minutes, 30 minutes and so on, up to a day). A refused token or HighLevel's
rate limit stops that pass, and the next heartbeat tries again. A person
HighLevel won't accept (a malformed address) is skipped so the rest still
sync. Sellbird uses HighLevel's API v2 (`services.leadconnectorhq.com`,
`Version: 2021-07-28`; the contact search by tag uses `Version: v3`).

Changes are read from Sellbird's event record, which keeps three days. If
Sellbird was stopped for longer, `sellbird highlevel sync --backfill` brings
emailed people across; replies from that gap stay in Sellbird.
