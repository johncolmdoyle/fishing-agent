# Fishing Agent

A personal "watcher" agent with two schedules driving one Lambda:

- **Daily digest (6am):** scans a window of upcoming days (default 7, starting
  2 days out), checks for a free **4-hour block** in the morning or afternoon
  on each, and for qualifying days pulls weather + tide, asks Bedrock Nova for a
  go/no-go verdict, folds in which Freedom Boat Club boats are open, and emails
  one digest.
- **Weather watcher (every 6h):** re-pulls the forecast, compares each day to
  the last-seen one, and emails **only when it's actionable** — if a day you
  have an FBC boat **booked** is looking worse (warns you to consider
  cancelling), or if a **free** day is looking better and a boat is open (nudges
  you to grab one).

**Trigger:** EventBridge Scheduler (daily cron + every-6h rate)
**Does:** Google Calendar free/busy → NWS weather → NOAA tide predictions → Bedrock Nova verdict → FBC availability + your bookings
**Reports back via:** SNS (email, or add an SMS subscription)

## Example alert
The every-6h weather watcher only emails when something's actionable. Here it
caught several days improving and **queued a booking** on a free one — the
scraper then places it:

![Weather alert email: four days "looking BETTER" with open boats; the Tuesday entry reads "Queued a booking: 'Merica, Weekday Afternoon — the scraper will place it."](docs/weather-alert.png)

## Architecture

```
EventBridge Scheduler
  ├─ daily cron ─────────► Lambda (digest mode)
  └─ every 6h ──────────► Lambda (weather-watch mode)
        │
     Lambda  ──► Secrets Manager (Google OAuth refresh token)
        │  ├──► Google Calendar API (freeBusy.query)      — per day in the window
        │  ├──► api.weather.gov (NWS forecast)
        │  ├──► api.tidesandcurrents.noaa.gov (NOAA tides)
        │  ├──► Bedrock Runtime (Converse, Nova Micro)    — verdict per free day
        │  └──► S3   read:  FBC availability + your reservations (from scraper)
        │            write: forecast-state (last-seen forecast per day)
        │
        ▼
     SNS Topic ──► Email (and/or SMS) subscriber

  Local machine (your creds, never in the cloud):
     scraper (Docker + Playwright) ──► logs into Freedom Boat Club
        └──► uploads per-date availability AND your reservations ──► S3 (same bucket)
```

The scraper runs on your own machine because it needs your FBC login; it uploads
availability reports **and your own bookings** to the S3 bucket Terraform
creates, and the Lambda reads them. If you never run the scraper, the Lambda
simply omits boats/bookings — the calendar-and-weather digest still works, and
the weather watcher just can't flag booked-day warnings.

Zero third-party pip dependencies in the Lambda — just `urllib`, `json`,
`datetime`/`zoneinfo`, and `boto3` (bundled with the runtime). That means no
layers, no dependency zipping. Terraform zips the single `handler.py` as-is.

## One-time setup

### 1. Google Calendar OAuth
1. In Google Cloud Console, enable the **Google Calendar API** for a project.
2. Complete the **Google Auth Platform** setup (app name + your email, audience
   **External**), then create an OAuth client ID of type **Desktop app**. Note
   the client ID/secret. Either add yourself as a Test user or **Publish** the
   app to Production — Testing-mode refresh tokens expire after 7 days.
3. `pip install google-auth-oauthlib`, fill in the client ID/secret in
   `scripts/get_google_refresh_token.py`, then run it locally once:
   ```
   python scripts/get_google_refresh_token.py
   ```
   It opens a browser for consent and prints a `refresh_token`.

You don't create the Secrets Manager secret by hand — Terraform does it from
your tfvars in step 3.

### 2. Bedrock model access
In the Bedrock console, request access to **Amazon Nova Micro** (or whichever
Nova model you prefer) in `us-east-1` if you haven't already. Confirm the
exact model ID in the model catalog and update `bedrock_model_id` in
`terraform/variables.tf` if it differs from the default.

### 3. Deploy
Copy the example tfvars and fill in your email and the three Google values from
step 1:
```
cd terraform
cp terraform.tfvars.example terraform.tfvars   # gitignored — holds your secret
$EDITOR terraform.tfvars
terraform init
terraform apply
```
Terraform creates the `fishing-agent/google-oauth` Secrets Manager secret from
those values (stored encrypted; note the values also land in local
`terraform.tfstate`, which is gitignored), stands up the Lambda, S3 report
bucket, SNS topic, and daily schedule. Confirm the SNS subscription email that
lands in your inbox — it won't deliver anything until you click confirm.

### 4. Adjust for your exact marina (optional but recommended)
The defaults point at the Charleston Harbor entrance and NOAA station 8665530
(Charleston, Cooper River Entrance). If your home dock is elsewhere in the
Charleston area, override `home_lat` / `home_lon` and, if there's a closer
NOAA tide station, `tide_station` — browse stations at
tidesandcurrents.noaa.gov.

## Testing before the schedule fires on its own

```
aws lambda invoke --function-name fishing-agent /tmp/out.json && cat /tmp/out.json
```
This is also a good source of your "proof it ran" screenshot for the
challenge writeup, along with the EventBridge Scheduler console (last/next
run) and CloudWatch Logs for the invocation.

## Known gotchas
- **`ZoneInfoNotFoundError`**: rare, but if the Lambda runtime's base image is
  missing tzdata, add the `tzdata` package to the zip. AL2023-based Python
  3.12 runtimes normally include it.
- **Google token expiry**: refresh tokens for apps in "Testing" publish status
  expire after 7 days. Either publish the OAuth consent screen to
  "Production" (no external review needed for personal use) or re-run the
  local script weekly.

## Freedom Boat Club availability (`scraper/`)
FBC's reservation system (`reservations.freedomboatclub.com`) is a proprietary,
login-gated portal (Cloudflare in front, Azure AD B2C sign-in, an Adobe AEM
single-page app behind it) with no public API. The `scraper/` container logs in
as you with a real browser engine and reads availability the same way the site's
own front end does — it discovers your member and home-location IDs from the
reservation flow's traffic, then queries the internal availability endpoint
(`/bin/brunswick/fbc-reservations/api.json/vessels/availability`) for each date
in a window (default 5 days) and parses which boats have open time slots.

It is deliberately read-only: it never touches the booking controls, so it
cannot reserve anything, and it does **not** attempt to solve or evade the
Cloudflare challenge — if it's ever blocked it saves the evidence and exits
nonzero. Confirm automated access is allowed under your club's member agreement
before running it on a schedule.

```
docker build -t fbc-check ./scraper
mkdir -p ./scraper/output
cp ./scraper/.env.example ./scraper/.env   # then edit .env with your real login
docker run --rm --env-file ./scraper/.env \
  -v "$(pwd)/scraper/output:/output" fbc-check
```

Each run does two things: queries **open availability** for the window, and
reads **your own scheduled reservations**. Both get uploaded to S3 (availability
under `fbc-reports/`, bookings under `reservations/`), one object per date.

`.env` keys:
- `FBC_USERNAME`, `FBC_PASSWORD` — your login (required).
- `FBC_CHECK_DATE` — `YYYY-MM-DD` start of the window; leave **unset** for
  recurring runs so it auto-computes two days out (in the Lambda's timezone,
  `FBC_TIMEZONE`, default `America/New_York`), matching `LOOKAHEAD_DAYS`.
- `FBC_WINDOW_DAYS` — how many days from the start to query (default `7`).
- `FBC_LOCATION_ID` — defaults to the home location the portal returns.
- `FBC_REPORT_BUCKET` — if set, availability and reservation reports are
  uploaded under `s3://<bucket>/{fbc-reports,reservations}/<date>.json`. This is
  what feeds the Lambda; use the `fbc_report_bucket` Terraform output as the
  value. (`FBC_REPORT_PREFIX` / `FBC_RESERVATIONS_PREFIX` override the prefixes.)

**`.env` gotcha:** do **not** wrap values in quotes. Docker's `--env-file`
passes quotes through literally (unlike a shell), so `FBC_PASSWORD="hunter2"`
sends the quotes as part of the password and login silently fails. The script
strips one surrounding pair defensively and warns when it does, but the clean
fix is unquoted values.

Outputs land in `scraper/output/` (gitignored): staged screenshots + HTML/text
dumps for each step, the raw availability JSON, and one `4_report_<date>.json`
per day — a machine-readable summary (`fishingBoatsBookable`, `allBookable`,
`allBoats`, `generatedAt`).

### Feeding availability into the digest
The scraper can't run inside the zero-dependency Lambda (it needs a browser and
your credentials), so S3 is the bridge. To upload from the container, give it
AWS credentials for the same account and set the bucket:

```
docker run --rm --env-file ./scraper/.env \
  -e FBC_REPORT_BUCKET="$(terraform -chdir=terraform output -raw fbc_report_bucket)" \
  -e AWS_ACCESS_KEY_ID -e AWS_SECRET_ACCESS_KEY -e AWS_SESSION_TOKEN -e AWS_REGION \
  -v "$(pwd)/scraper/output:/output" fbc-check
```

The credentials need only `s3:PutObject`/`s3:GetObject` on that bucket. Run this
on your own schedule (cron/launchd) so fresh reports are waiting when the Lambda
fires. The Lambda reads `fbc-reports/<date>.json` for each free day and lists the
open fishing boats in the digest; if a report is missing or older than
`FBC_REPORT_MAX_AGE_HOURS` (default 36), it just omits boats for that day rather
than showing stale availability. Either way, set `fbc_reservation_url` so the
digest ends with a one-tap booking link.

## Autonomous booking (opt-in, dry-run by default)
When the weather watcher sees a day **improve** that you're **calendar-free** on,
have **no existing reservation** for, and where a **fishing boat is open**, it
writes a booking suggestion to `s3://<bucket>/booking/request.json` (exact
vessel + time-slot IDs). Guardrail: **one outstanding auto-booking at a time** —
it won't queue another while a suggested/booked trip is still upcoming.

Booking itself can only be done by the credentialed scraper (the Lambda has no
FBC login), so a **launchd agent** runs the scraper hourly; each run refreshes
availability + your reservations *and* processes a pending suggestion:

- `scripts/run_scraper.sh` — the wrapper launchd runs (exports SSO creds, runs
  the container with the S3 bucket + SNS topic wired in).
- `scripts/com.fishingagent.scraper.plist` — the agent (hourly). Install:
  ```
  cp scripts/com.fishingagent.scraper.plist ~/Library/LaunchAgents/
  launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.fishingagent.scraper.plist
  # logs: scraper/output/launchd.log ; unload: launchctl bootout gui/$(id -u)/com.fishingagent.scraper
  ```

**Dry-run by default.** With `FBC_BOOK_DRY_RUN=1` (the default) the scraper logs
the exact reservation it *would* place and emails you, but never POSTs. To book
for real, set `FBC_BOOK_DRY_RUN=0` in the plist and reload the agent. It
**re-verifies** the slot is still open immediately before booking, emails you on
every booking, and **never cancels** — if a booked day's weather later turns bad
you get the "consider cancelling" warning and decide yourself.

Two caveats for unattended running: the wrapper uses your **SSO session**
credentials, so runs are skipped once the session expires until you
`aws sso login --profile fishing_agent` again (swap in a scoped IAM user with
static keys for true 24/7); and **Docker Desktop must be running**.
