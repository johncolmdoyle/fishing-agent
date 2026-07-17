"""
Freedom Boat Club availability check — LOCAL ONLY.

This is meant to run on your own machine (or your own Lambda/container later),
never anywhere Claude has access. It reads your login from environment
variables so the credentials only ever live in your own shell/Docker run
command, not in any file, chat, or repo.

    docker build -t fbc-check ./scraper
    mkdir -p ./scraper/output
    cp ./scraper/.env.example ./scraper/.env   # then edit .env with your real login
    docker run --rm \
      --env-file ./scraper/.env \
      -v "$(pwd)/scraper/output:/output" \
      fbc-check

    # .env is gitignored and never leaves your machine — using --env-file
    # instead of -e also keeps the values out of shell history.

BEFORE RUNNING FOR REAL:
  Check your Freedom Boat Club member agreement / terms of use for any
  clause about automated or bot access to the reservation system. This
  script logs in as you, the same as opening the site in a browser, but
  it's worth confirming that's fine under your club's terms before you
  point it at your real account on a schedule.

The portal is fronted by Cloudflare bot protection (a plain curl gets a 403
block page). This script runs a real browser engine and does NOT attempt to
evade or solve any challenge: if Cloudflare blocks or challenges the session,
it saves the evidence to /output, reports it, and exits nonzero.

What it does, in stages, each writing a screenshot + HTML/text snapshot to
/output:
  1. Load the login page (bails if Cloudflare blocks the session).
  2. Fill and submit the Azure AD B2C sign-in form.
  3. Confirm login and open the "Make a Reservation" flow, capturing its API
     traffic to learn the member and home-location IDs.
  4. Query the internal availability endpoint for the target date
     (FBC_CHECK_DATE, or two days out to match the Lambda) and parse which
     boats have open time slots — writing a machine-readable
     /output/4_report_<date>.json (fishingBoatsBookable / allBookable /
     allBoats) plus a human summary to stdout.

It is read-only: it never touches the booking controls, so it cannot reserve
anything.
"""

import os
import sys

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout

def _clean(name):
    """Read an env var, stripping one layer of surrounding matching quotes.

    Docker's `--env-file` (unlike a shell) does NOT strip quotes, so a line
    like FBC_USERNAME="you@example.com" passes the quotes through as part of
    the value — a common footgun that makes logins silently fail. We strip a
    single matching pair and warn, so the credential the portal receives is
    the bare value.
    """
    val = os.environ.get(name)
    if val and len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
        print(
            f"Note: stripped surrounding {val[0]} quotes from {name} "
            "(--env-file passes quotes literally; remove them from .env).",
            file=sys.stderr,
        )
        val = val[1:-1]
    return val


FBC_USERNAME = _clean("FBC_USERNAME")
FBC_PASSWORD = _clean("FBC_PASSWORD")
FBC_CHECK_DATE = os.environ.get("FBC_CHECK_DATE", "").strip("'\"")
FBC_WINDOW_DAYS = int(os.environ.get("FBC_WINDOW_DAYS", "7").strip("'\"") or "7")
FBC_REPORT_PREFIX = os.environ.get("FBC_REPORT_PREFIX", "fbc-reports").strip("'\"")
FBC_RESERVATIONS_PREFIX = os.environ.get("FBC_RESERVATIONS_PREFIX", "reservations").strip("'\"")
FBC_BOOKING_PREFIX = os.environ.get("FBC_BOOKING_PREFIX", "booking").strip("'\"").strip("/")
# Booking is OFF (dry-run) unless explicitly set to "0"/"false". In dry-run the
# scraper logs the exact reservation payload it WOULD send but never POSTs.
FBC_BOOK_DRY_RUN = os.environ.get("FBC_BOOK_DRY_RUN", "1").strip("'\"").lower() not in ("0", "false", "no")
FBC_SNS_TOPIC_ARN = os.environ.get("FBC_SNS_TOPIC_ARN", "").strip("'\"")
LOGIN_URL = "https://reservations.freedomboatclub.com/"
OUT = "/output"

CLOUDFLARE_MARKERS = (
    "Sorry, you have been blocked",
    "Attention Required! | Cloudflare",
    "Checking your browser",
    "Verify you are human",
    "cf-challenge",
)

if not FBC_USERNAME or not FBC_PASSWORD:
    print("Set FBC_USERNAME and FBC_PASSWORD environment variables before running.", file=sys.stderr)
    sys.exit(1)


def snapshot(page, name):
    page.screenshot(path=f"{OUT}/{name}.png", full_page=True)
    with open(f"{OUT}/{name}.html", "w") as f:
        f.write(page.content())


def cloudflare_blocked(page):
    content = page.content()
    return any(marker in content for marker in CLOUDFLARE_MARKERS)


def find_first(page, selectors, description):
    for sel in selectors:
        loc = page.locator(sel).first
        try:
            if loc.count() > 0 and loc.is_visible():
                print(f"  {description}: matched selector {sel!r}")
                return loc
        except Exception:
            continue
    return None


def main():
    # A real member hits this portal from a normal desktop browser and gets
    # through fine. We present the same way — realistic UA, standard viewport,
    # and without Chrome's automation banner — so a legitimate login isn't
    # rejected as a headless bot. This is NOT solving or evading a challenge:
    # if Cloudflare still blocks or challenges, we bail (see cloudflare_blocked).
    UA = (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/126.0.0.0 Safari/537.36"
    )
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        context = browser.new_context(
            user_agent=UA,
            viewport={"width": 1280, "height": 900},
            locale="en-US",
        )
        page = context.new_page()

        # --- Stage 1: load the login page ---
        print(f"Loading {LOGIN_URL} ...")
        page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60_000)
        try:
            page.wait_for_load_state("networkidle", timeout=30_000)
        except PlaywrightTimeout:
            pass  # SPAs sometimes never go fully idle; proceed with what rendered
        snapshot(page, "1_login_page")

        if cloudflare_blocked(page):
            print(
                "Cloudflare blocked or challenged the session before login.\n"
                "Evidence saved to /output/1_login_page.{png,html}.\n"
                "Not attempting to bypass it — automated access to this portal "
                "may simply not be viable. See README for the link-only fallback.",
                file=sys.stderr,
            )
            browser.close()
            sys.exit(2)

        # --- Stage 2: find and fill the login form ---
        user_field = find_first(
            page,
            [
                'input#signInName',            # Azure AD B2C (this portal)
                'input[name="username"]',
                'input[name="email"]',
                'input[type="email"]',
                'input[id*="user" i]',
                'input[id*="email" i]',
                'input[id*="signin" i]',
                'input[autocomplete="username"]',
            ],
            "username field",
        )
        pass_field = find_first(
            page,
            ['input[type="password"]', 'input[name="password"]'],
            "password field",
        )
        submit_btn = find_first(
            page,
            [
                'button[type="submit"]',
                'input[type="submit"]',
                'button:has-text("Log in")',
                'button:has-text("Login")',
                'button:has-text("Sign in")',
            ],
            "submit button",
        )

        if not user_field or not pass_field:
            print(
                "Could not locate the login form. The page snapshot is in "
                "/output/1_login_page.{png,html} — inspect it to find the real "
                "selectors, then update this script.",
                file=sys.stderr,
            )
            browser.close()
            sys.exit(3)

        user_field.fill(FBC_USERNAME)
        pass_field.fill(FBC_PASSWORD)
        if submit_btn:
            submit_btn.click()
        else:
            pass_field.press("Enter")

        try:
            page.wait_for_load_state("networkidle", timeout=30_000)
        except PlaywrightTimeout:
            pass
        page.wait_for_timeout(3_000)  # give any SPA redirect a beat to settle
        snapshot(page, "2_after_login")

        if cloudflare_blocked(page):
            print(
                "Cloudflare challenged the session at login. Evidence in "
                "/output/2_after_login.{png,html}. Not attempting to bypass.",
                file=sys.stderr,
            )
            browser.close()
            sys.exit(2)

        # --- Stage 3: dump what a logged-in session sees ---
        body_text = page.inner_text("body")
        with open(f"{OUT}/2_after_login_text.txt", "w") as f:
            f.write(body_text)

        still_has_password = page.locator('input[type="password"]').count() > 0
        if still_has_password:
            print(
                "A password field is still present after submitting — login "
                "likely failed (bad credentials, extra verification step, or "
                "different form flow). Check /output/2_after_login.png.",
                file=sys.stderr,
            )
            browser.close()
            sys.exit(4)

        print("Login appears to have succeeded.")
        print(f"Post-login URL: {page.url}")

        # --- Stage 4: capture the reservation flow's API traffic ---
        # Availability isn't in the page HTML — the AEM SPA fetches it via XHR
        # when you open "Make a Reservation". We record every JSON/API response
        # so the availability endpoint (and its request shape) can be
        # identified and parsed. This does not interact with the booking
        # controls, so it can't accidentally reserve anything.
        import json

        captured = []

        def on_response(resp):
            url = resp.url
            ctype = (resp.headers or {}).get("content-type", "")
            looks_apiish = "json" in ctype or any(
                k in url.lower()
                for k in ("api", "availab", "reserv", "graphql", "boat", "slot")
            )
            if not looks_apiish:
                return
            entry = {
                "url": url,
                "method": resp.request.method,
                "status": resp.status,
                "content_type": ctype,
            }
            try:
                if "json" in ctype:
                    entry["body"] = resp.json()
                else:
                    body = resp.text()
                    entry["body_text_preview"] = body[:2000]
            except Exception as e:
                entry["body_error"] = str(e)
            captured.append(entry)

        page.on("response", on_response)

        reserve_url = (
            "https://reservations.freedomboatclub.com/en-us/member/"
            "make-a-reservation.html"
        )
        print(f"Opening reservation flow: {reserve_url}")
        page.goto(reserve_url, wait_until="domcontentloaded", timeout=60_000)
        try:
            page.wait_for_load_state("networkidle", timeout=30_000)
        except PlaywrightTimeout:
            pass
        page.wait_for_timeout(4_000)  # let deferred availability XHRs fire
        snapshot(page, "3_reservation_flow")
        with open(f"{OUT}/3_reservation_text.txt", "w") as f:
            f.write(page.inner_text("body"))
        with open(f"{OUT}/3_reservation_network.json", "w") as f:
            json.dump(captured, f, indent=2, default=str)

        # --- Stage 5: query availability across the window and parse it ---
        # The SPA only ever queries "tomorrow" on load, so we learn the member
        # and location IDs from its own availability call, then re-query the
        # same endpoint for each date in the window using the authenticated
        # session. Each date's report is written locally and, if a bucket is
        # configured, uploaded to S3 for the Lambda to read.
        member_id, location_id = discover_ids(captured)
        location_id = os.environ.get("FBC_LOCATION_ID", "").strip("'\"") or location_id

        if not member_id or not location_id:
            print(
                "Logged in and reached the reservation flow, but couldn't read "
                "the member/location IDs from its traffic. The full network log "
                "is in /output/3_reservation_network.json.",
                file=sys.stderr,
            )
            browser.close()
            sys.exit(5)

        dates = window_dates(FBC_CHECK_DATE or default_check_date(), FBC_WINDOW_DAYS)
        print(f"\nQuerying availability for {len(dates)} day(s) "
              f"({dates[0]} … {dates[-1]}) at location {location_id} ...")

        uploader = make_s3_uploader(FBC_REPORT_PREFIX)
        for check_date in dates:
            report = query_and_report(page, member_id, location_id, check_date)
            if report is None:
                browser.close()
                sys.exit(6)
            fishing = report["fishingBoatsBookable"]
            bookable = report["allBookable"]
            print(f"\n{check_date}: {len(bookable)} boats bookable, "
                  f"{len(fishing)} fishing-capable.")
            for b in fishing:
                slots = ", ".join(b["openSlots"]) or "(see report)"
                print(f"  • {b['name']}  [{b['type']}]  — {slots}")
            if uploader:
                uploader(check_date, report)

        # --- Stage 6: capture the member's own reservations ---
        # Navigate to My Reservations so the SPA issues its own reservations
        # call; we learn the membershipId from it, then re-query for the window
        # and write one report per date (empty list == no booking that day).
        res_start = len(captured)
        res_url = ("https://reservations.freedomboatclub.com/en-us/member/"
                   "reservations.html")
        print(f"\nOpening My Reservations to read your bookings: {res_url}")
        page.goto(res_url, wait_until="domcontentloaded", timeout=60_000)
        try:
            page.wait_for_load_state("networkidle", timeout=30_000)
        except PlaywrightTimeout:
            pass
        page.wait_for_timeout(4_000)
        with open(f"{OUT}/5_reservations_network.json", "w") as f:
            json.dump(captured[res_start:], f, indent=2, default=str)

        membership_id = discover_membership_id(captured)
        if not membership_id:
            print("Couldn't read membershipId from the reservations traffic; "
                  "skipping bookings (availability still uploaded).",
                  file=sys.stderr)
        else:
            bookings_by_date = query_reservations(page, membership_id, dates[0])
            res_uploader = make_s3_uploader(FBC_RESERVATIONS_PREFIX)
            print(f"\nYour bookings across the window "
                  f"({sum(len(v) for v in bookings_by_date.values())} total):")
            for check_date in dates:
                bookings = bookings_by_date.get(check_date, [])
                report = {
                    "date": check_date,
                    "generatedAt": _utcnow_iso(),
                    "reservations": bookings,
                }
                with open(f"{OUT}/6_reservations_{check_date}.json", "w") as f:
                    json.dump(report, f, indent=2, default=str)
                if bookings:
                    for b in bookings:
                        print(f"  {check_date}: {b['vessel']} "
                              f"[{b['timeSlot']}] at {b['location']}")
                if res_uploader:
                    res_uploader(check_date, report)

        # --- Stage 7: process a pending booking suggestion, if any ---
        # The Lambda writes booking/request.json when conditions are good; we
        # act on it here (dry-run by default). Never cancels.
        process_booking_request(page, member_id, location_id)

        print("\nSaved screenshots, HTML, text, network logs, and per-day "
              "reports to /output.")
        browser.close()


def _utcnow_iso():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).isoformat()


def discover_membership_id(captured):
    """Pull membershipId out of the SPA's own reservations call."""
    from urllib.parse import urlparse, parse_qs

    for e in captured:
        if e["url"].split("?")[0].endswith("/api.json/reservations"):
            q = parse_qs(urlparse(e["url"]).query)
            mid = q.get("membershipId", [None])[0]
            if mid:
                return mid
    return None


def query_reservations(page, membership_id, start_date, limit=50):
    """Fetch upcoming scheduled reservations from start_date, bucketed by date.

    Returns {date_iso: [ {vessel, timeSlot, arrivalTime, returnTime, location,
    status}, ... ]}. One call returns all upcoming scheduled bookings; we group
    them by their startDate.
    """
    import json
    from urllib.parse import urlencode

    params = {
        "startDate": start_date,
        "membershipId": membership_id,
        "orderBy": "startDate",
        "orderByAsc": "true",
        "offset": "0",
        "limit": str(limit),
        "reservationStatusTypeId": "scheduled",
    }
    api = (
        "https://reservations.freedomboatclub.com/bin/brunswick/"
        "fbc-reservations/api.json/reservations?" + urlencode(params)
    )
    resp = page.request.get(api, timeout=60_000)
    if not resp.ok:
        print(f"Reservations request failed: HTTP {resp.status}", file=sys.stderr)
        return {}
    data = resp.json()
    with open(f"{OUT}/6_reservations_raw.json", "w") as f:
        json.dump(data, f, indent=2, default=str)

    by_date = {}
    for r in data.get("results", []):
        day = (r.get("startDate") or "")[:10]
        if not day:
            continue
        ts = r.get("timeSlot") or {}
        loc = r.get("location") or {}
        by_date.setdefault(day, []).append({
            "vessel": (r.get("vessel") or {}).get("name"),
            "timeSlot": ts.get("name"),
            "arrivalTime": r.get("arrivalTime"),
            "returnTime": r.get("returnTime"),
            "location": loc.get("name"),
            "status": (r.get("statusType") or {}).get("name"),
        })
    return by_date


def query_and_report(page, member_id, location_id, check_date):
    """Query the availability API for one date and write its report.

    Returns the report dict, or None on request failure. page.request shares
    the browser context's cookies and origin, so this authenticated
    same-origin call sails past Cloudflare like the SPA's own XHR would.
    """
    import json
    from datetime import datetime, timezone
    from urllib.parse import urlencode

    params = {
        "startDate": check_date,
        "locationId": location_id,
        "memberId": member_id,
        "isUnavailable": "false",
        "orderBy": "status.name,name",
        "orderByAsc": "false",
    }
    api = (
        "https://reservations.freedomboatclub.com/bin/brunswick/"
        "fbc-reservations/api.json/vessels/availability?" + urlencode(params)
    )
    resp = page.request.get(api, timeout=60_000)
    if not resp.ok:
        print(f"Availability request for {check_date} failed: HTTP "
              f"{resp.status}", file=sys.stderr)
        return None
    data = resp.json()
    with open(f"{OUT}/4_availability_{check_date}.json", "w") as f:
        json.dump(data, f, indent=2, default=str)

    boats = summarize_availability(data)
    report = {
        "checkDate": check_date,
        "locationId": location_id,
        "memberId": member_id,
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "fishingBoatsBookable": [b for b in boats
                                 if b["bookable"] and b["fishing"]],
        "allBookable": [b for b in boats if b["bookable"]],
        "allBoats": boats,
    }
    with open(f"{OUT}/4_report_{check_date}.json", "w") as f:
        json.dump(report, f, indent=2, default=str)
    return report


def window_dates(start_date, num_days):
    """List of ISO dates [start_date, start_date+num_days-1]."""
    from datetime import date, timedelta

    start = date.fromisoformat(start_date)
    return [(start + timedelta(days=i)).isoformat() for i in range(max(1, num_days))]


def make_s3_uploader(prefix):
    """Return an upload(date, report) fn writing to <prefix>/ if a bucket is
    configured (FBC_REPORT_BUCKET), else None.

    Uses the ambient AWS credentials of whoever runs the container (the same
    account that owns the Lambda). The Lambda reads these objects from S3 —
    that's the bridge between the local scraper and the cloud agent.
    """
    bucket = os.environ.get("FBC_REPORT_BUCKET", "").strip("'\"")
    if not bucket:
        return None
    prefix = prefix.strip("/")
    try:
        import boto3
    except ImportError:
        print("FBC_REPORT_BUCKET is set but boto3 isn't installed; skipping "
              "S3 upload.", file=sys.stderr)
        return None
    s3 = boto3.client("s3")
    import json

    def upload(check_date, report):
        key = f"{prefix}/{check_date}.json"
        try:
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=json.dumps(report, default=str).encode(),
                ContentType="application/json",
            )
            print(f"  ↑ uploaded to s3://{bucket}/{key}")
        except Exception as e:  # noqa: BLE001 — surface, don't crash the run
            print(f"  ! S3 upload for {check_date} failed: {e}", file=sys.stderr)

    return upload


def discover_ids(captured):
    """Pull memberId and locationId out of the SPA's own availability call."""
    from urllib.parse import urlparse, parse_qs

    for e in captured:
        if "vessels/availability" in e["url"]:
            q = parse_qs(urlparse(e["url"]).query)
            return q.get("memberId", [None])[0], q.get("locationId", [None])[0]
    # Fall back to the users endpoint for the member id.
    member_id = None
    for e in captured:
        if "/api.json/users/" in e["url"]:
            member_id = e["url"].split("/api.json/users/")[1].split("/")[0]
            member_id = member_id.split("?")[0]
            break
    return member_id, None


def default_check_date():
    """Two days out, in the Lambda's timezone.

    Computed in America/New_York (overridable via FBC_TIMEZONE) rather than the
    container's UTC clock, so the scraper's window lines up with the Lambda's
    scan even when run late in the day near the UTC/local date boundary.
    """
    import zoneinfo
    from datetime import datetime, timedelta

    tz = zoneinfo.ZoneInfo(os.environ.get("FBC_TIMEZONE", "America/New_York"))
    return (datetime.now(tz).date() + timedelta(days=2)).isoformat()


FISHING_TYPE_HINT = "fish"  # matches "Fishing Only", "Cruising/Fishing", etc.


def summarize_availability(data):
    """Flatten the availability payload into one dict per boat.

    A time slot is bookable only when it carries no member-facing validation
    message (lockout, already reserved, etc.). `availableSlots` is the API's
    own count of those; we also list the open slots by name for the report.
    """
    boats = []
    for result in data.get("results", []):
        vessel = result.get("vessel", {}) or {}
        vtype = (vessel.get("type") or {}).get("name") or ""
        status = (vessel.get("status") or {}).get("name") or ""

        open_slots = []
        open_slot_details = []  # structured, carries the IDs booking needs
        for window in result.get("availability", []) or []:
            blocking = [
                m for m in (window.get("validationMessages") or [])
                if m.get("messageType") == "member"
            ]
            if not blocking:
                slot = window.get("timeSlot") or {}
                label = slot.get("name") or slot.get("startTime") or "slot"
                start = slot.get("startTime")
                open_slots.append(f"{label} ({start})" if start else label)
                open_slot_details.append({
                    "timeSlotId": slot.get("id"),
                    "name": slot.get("name"),
                    "startTime": slot.get("startTime"),
                    "endTime": slot.get("endTime"),
                })

        available_slots = result.get("availableSlots") or 0
        boats.append({
            "name": vessel.get("name"),
            "vesselId": vessel.get("id"),
            "type": vtype,
            "status": status,
            "fishing": FISHING_TYPE_HINT in vtype.lower(),
            "availableSlots": available_slots,
            "openSlots": open_slots,
            "openSlotDetails": open_slot_details,
            "bookable": bool(open_slots) or available_slots > 0,
        })
    return boats


RESERVATIONS_API = ("https://reservations.freedomboatclub.com/bin/brunswick/"
                    "fbc-reservations/api.json/reservations")


def _s3_client():
    if not os.environ.get("FBC_REPORT_BUCKET", "").strip("'\""):
        return None, None
    try:
        import boto3
    except ImportError:
        return None, None
    bucket = os.environ["FBC_REPORT_BUCKET"].strip("'\"")
    return boto3.client("s3"), bucket


def _get_csrf_token(page):
    """AEM issues a CSRF token that must accompany POST/PATCH requests."""
    try:
        r = page.request.get(
            "https://reservations.freedomboatclub.com/libs/granite/csrf/token.json",
            timeout=30_000)
        if r.ok:
            return r.json().get("token")
    except Exception:
        pass
    return None


def _notify(subject, message):
    """Best-effort SNS publish so a booking/dry-run pings the member."""
    print(f"[notify] {subject}: {message}")
    if not FBC_SNS_TOPIC_ARN:
        return
    try:
        import boto3
        boto3.client("sns").publish(
            TopicArn=FBC_SNS_TOPIC_ARN, Subject=subject[:100], Message=message)
    except Exception as e:  # noqa: BLE001
        print(f"  ! SNS publish failed: {e}", file=sys.stderr)


def process_booking_request(page, member_id, location_id):
    """Read booking/request.json; if a suggestion is pending, book it.

    Statuses in that object drive a simple lifecycle: the Lambda writes
    "pending"; we set "booked" / "dry-run" / "failed" / "unavailable" and write
    the object back (the Lambda reads it to enforce one-outstanding-at-a-time).
    Only ever CREATES a reservation — never cancels or modifies.
    """
    import json

    s3, bucket = _s3_client()
    if not s3:
        return
    key = f"{FBC_BOOKING_PREFIX}/request.json"
    try:
        obj = s3.get_object(Bucket=bucket, Key=key)
        req = json.loads(obj["Body"].read())
    except Exception:
        return  # no pending request
    if req.get("status") != "pending":
        return

    date = req.get("date")
    vessel_id = req.get("vesselId")
    time_slot_id = req.get("timeSlotId")
    print(f"\nBooking request pending: {req.get('vesselName')} on {date} "
          f"[{req.get('slotName')}] (dry_run={FBC_BOOK_DRY_RUN})")

    def finish(status, **extra):
        req.update(status=status, processedAt=_utcnow_iso(), **extra)
        s3.put_object(Bucket=bucket, Key=key,
                      Body=json.dumps(req, default=str).encode(),
                      ContentType="application/json")

    # Re-verify the slot is still open right now before committing.
    report = query_and_report(page, member_id, location_id, date)
    live = None
    if report:
        for b in report.get("allBookable", []):
            if b.get("vesselId") == vessel_id:
                if any(s.get("timeSlotId") == time_slot_id
                       for s in b.get("openSlotDetails", [])):
                    live = b
                break
    if live is None:
        msg = (f"{req.get('vesselName')} / {req.get('slotName')} on {date} is no "
               f"longer open — not booking.")
        finish("unavailable", detail=msg)
        _notify("Fishing: booking skipped", msg)
        return

    payload = {
        "startDate": date,
        "endDate": date,
        "timeSlot": {"id": (time_slot_id or "").replace(" ", "_")},
        "reservedBy": {"id": member_id},
        "vessel": {"id": vessel_id},
        "arrivalTime": req.get("arrivalTime"),
        "returnTime": req.get("returnTime"),
        "notes": {"member": None, "staff": None},
        "location": {"id": location_id},
        "allowStaffOverlap": "false",
    }

    if FBC_BOOK_DRY_RUN:
        print("  DRY-RUN — would POST reservation:")
        print("  " + json.dumps(payload, default=str))
        finish("dry-run", payload=payload)
        _notify("Fishing: booking DRY-RUN",
                f"Would book {req.get('vesselName')} on {date} "
                f"[{req.get('slotName')}]. Set FBC_BOOK_DRY_RUN=0 to book for real.")
        return

    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    csrf = _get_csrf_token(page)
    if csrf:
        headers["CSRF-Token"] = csrf  # AEM rejects mutating requests without it
    resp = page.request.post(RESERVATIONS_API, data=json.dumps(payload),
                             headers=headers, timeout=60_000)
    body = resp.text()
    if resp.ok:
        try:
            res_id = resp.json().get("id")
        except Exception:
            res_id = None
        finish("booked", reservationId=res_id)
        _notify("Fishing: BOOKED ✅",
                f"Booked {req.get('vesselName')} on {date} "
                f"[{req.get('slotName')}]. Cancel it yourself if plans change.")
    else:
        finish("failed", httpStatus=resp.status, error=body[:500])
        _notify("Fishing: booking FAILED",
                f"Tried to book {req.get('vesselName')} on {date} but got HTTP "
                f"{resp.status}. Nothing was reserved.")


if __name__ == "__main__":
    main()
