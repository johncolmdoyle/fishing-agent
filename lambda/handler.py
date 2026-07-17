"""
Fishing Agent — Lambda handler

Runs on an EventBridge Scheduler cron trigger (see terraform/main.tf).
Each run:
  1. Scans a window of days (default: the 5 days starting 2 days out) and
     checks Google Calendar free/busy for the fishing window on each
  2. For each free day, pulls NWS weather + NOAA tide predictions
  3. Asks Bedrock Nova for a plain-English go/no-go verdict per free day
  4. Folds in Freedom Boat Club availability for that day, if the local
     scraper has uploaded a report to S3 (see scraper/)
  5. Publishes one digest covering the whole window to an SNS topic

No third-party pip dependencies required — only stdlib (urllib, json,
datetime, zoneinfo) and boto3, which ships with the Lambda Python runtime.
That means no layers, no packaging headaches: just zip this one file.
"""

import os
import re
import json
import datetime
import zoneinfo
import urllib.request
import urllib.parse
import boto3

# --- Config (all overridable via Lambda environment variables) ---
HOME_LAT = float(os.environ.get("HOME_LAT", "32.7765"))
HOME_LON = float(os.environ.get("HOME_LON", "-79.9311"))
TIDE_STATION = os.environ.get("TIDE_STATION", "8665530")  # NOAA: Charleston, Cooper River Entrance
TIMEZONE = os.environ.get("TIMEZONE", "America/New_York")
LOOKAHEAD_DAYS = int(os.environ.get("LOOKAHEAD_DAYS", "2"))
WINDOW_DAYS = int(os.environ.get("WINDOW_DAYS", "7"))
# A day qualifies if there's a free block of BLOCK_HOURS in the morning OR the
# afternoon (rather than needing the whole day clear). Blocks are
# [MORNING_START, MORNING_START+BLOCK_HOURS] and likewise for the afternoon.
MORNING_START_HOUR = int(os.environ.get("MORNING_START_HOUR", "7"))
AFTERNOON_START_HOUR = int(os.environ.get("AFTERNOON_START_HOUR", "13"))
BLOCK_HOURS = int(os.environ.get("BLOCK_HOURS", "4"))
SNS_TOPIC_ARN = os.environ["SNS_TOPIC_ARN"]
GOOGLE_SECRET_NAME = os.environ.get("GOOGLE_SECRET_NAME", "fishing-agent/google-oauth")
BEDROCK_MODEL_ID = os.environ.get("BEDROCK_MODEL_ID", "amazon.nova-micro-v1:0")
BEDROCK_REGION = os.environ.get("BEDROCK_REGION", "us-east-1")
# Optional: if set, gets appended to the notification so booking is one tap away
FBC_RESERVATION_URL = os.environ.get("FBC_RESERVATION_URL", "")
# Optional: S3 bucket/prefix where the local scraper uploads availability
# reports (see scraper/). Left unset, the Lambda simply omits boat availability.
FBC_REPORT_BUCKET = os.environ.get("FBC_REPORT_BUCKET", "")
FBC_REPORT_PREFIX = os.environ.get("FBC_REPORT_PREFIX", "fbc-reports").strip("/")
FBC_REPORT_MAX_AGE_HOURS = int(os.environ.get("FBC_REPORT_MAX_AGE_HOURS", "36"))
# The scraper also uploads the member's own bookings here.
FBC_RESERVATIONS_PREFIX = os.environ.get("FBC_RESERVATIONS_PREFIX", "reservations").strip("/")
# The weather-watch mode stores each day's last-seen forecast here to compare
# against on the next run (every 6h), and only alerts when the change is
# actionable: worse on a booked day, or better on a free day with an open boat.
FORECAST_STATE_PREFIX = os.environ.get("FORECAST_STATE_PREFIX", "forecast-state").strip("/")
WIND_DELTA_MPH = int(os.environ.get("WIND_DELTA_MPH", "7"))
PRECIP_DELTA_PCT = int(os.environ.get("PRECIP_DELTA_PCT", "25"))
# When weather improves on a free day with an open boat, the watcher writes a
# booking suggestion here for the local scraper to act on (one at a time).
BOOKING_PREFIX = os.environ.get("BOOKING_PREFIX", "booking").strip("/")
AUTO_BOOK = os.environ.get("AUTO_BOOK", "1").lower() not in ("0", "false", "no")

USER_AGENT = "fishing-agent-weekend-project (personal use)"

secrets_client = boto3.client("secretsmanager")
sns_client = boto3.client("sns")
bedrock_client = boto3.client("bedrock-runtime", region_name=BEDROCK_REGION)
s3_client = boto3.client("s3")


def get_target_dates():
    """The days to scan: WINDOW_DAYS dates starting LOOKAHEAD_DAYS out."""
    tz = zoneinfo.ZoneInfo(TIMEZONE)
    today = datetime.datetime.now(tz).date()
    return [today + datetime.timedelta(days=o)
            for o in range(LOOKAHEAD_DAYS, LOOKAHEAD_DAYS + WINDOW_DAYS)]


def day_blocks(target_date, tz):
    """The candidate morning and afternoon blocks for a date.

    Returns [(label, start_dt, end_dt), ...] — one per fishable block.
    """
    blocks = []
    for label, start_hour in (("morning", MORNING_START_HOUR),
                              ("afternoon", AFTERNOON_START_HOUR)):
        start = datetime.datetime.combine(target_date, datetime.time(start_hour, 0), tz)
        end = start + datetime.timedelta(hours=BLOCK_HOURS)
        blocks.append((label, start, end))
    return blocks


def _block_is_free(busy_blocks, block_start, block_end):
    """True if no busy interval overlaps [block_start, block_end)."""
    for b in busy_blocks:
        busy_start = datetime.datetime.fromisoformat(b["start"])
        busy_end = datetime.datetime.fromisoformat(b["end"])
        if busy_start < block_end and busy_end > block_start:
            return False
    return True


def _fmt_block(label, start, end):
    def ampm(dt):
        return "am" if dt.hour < 12 else "pm"

    def h12(dt):
        return dt.hour % 12 or 12

    if ampm(start) == ampm(end):
        span = f"{h12(start)}–{h12(end)}{ampm(end)}"
    else:
        span = f"{h12(start)}{ampm(start)}–{h12(end)}{ampm(end)}"
    return f"{label} ({span})"


def get_google_access_token():
    secret = json.loads(secrets_client.get_secret_value(SecretId=GOOGLE_SECRET_NAME)["SecretString"])
    data = urllib.parse.urlencode({
        "client_id": secret["client_id"],
        "client_secret": secret["client_secret"],
        "refresh_token": secret["refresh_token"],
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request("https://oauth2.googleapis.com/token", data=data, method="POST")
    with urllib.request.urlopen(req) as resp:
        return json.loads(resp.read())["access_token"]


def query_busy(access_token, start, end):
    """Busy intervals on the primary calendar between start and end.

    One freeBusy call covers the whole window; per-block free/busy is then
    computed locally against the returned intervals.
    """
    body = json.dumps({
        "timeMin": start.isoformat(),
        "timeMax": end.isoformat(),
        "items": [{"id": "primary"}],
    }).encode()
    req = urllib.request.Request(
        "https://www.googleapis.com/calendar/v3/freeBusy",
        data=body,
        headers={"Authorization": f"Bearer {access_token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req) as resp:
        result = json.loads(resp.read())
    return result["calendars"]["primary"]["busy"]


def get_forecast_periods():
    """Fetch the full NWS forecast once; callers filter it per date."""
    points_req = urllib.request.Request(
        f"https://api.weather.gov/points/{HOME_LAT},{HOME_LON}",
        headers={"User-Agent": USER_AGENT},
    )
    with urllib.request.urlopen(points_req) as resp:
        points_data = json.loads(resp.read())

    forecast_req = urllib.request.Request(
        points_data["properties"]["forecast"], headers={"User-Agent": USER_AGENT}
    )
    with urllib.request.urlopen(forecast_req) as resp:
        forecast_data = json.loads(resp.read())
    return forecast_data["properties"]["periods"]


def periods_for_date(periods, target_date):
    return [
        p for p in periods
        if datetime.datetime.fromisoformat(p["startTime"]).date() == target_date
    ]


def get_tide_predictions(begin_date, end_date):
    """One NOAA call for the whole window; returns predictions keyed by date.

    Each prediction's `t` is 'YYYY-MM-DD HH:MM', so we group on the date prefix.
    """
    params = urllib.parse.urlencode({
        "product": "predictions",
        "application": "fishing-agent",
        "begin_date": begin_date.strftime("%Y%m%d"),
        "end_date": end_date.strftime("%Y%m%d"),
        "datum": "MLLW",
        "station": TIDE_STATION,
        "time_zone": "lst_ldt",
        "units": "english",
        "interval": "hilo",
        "format": "json",
    })
    url = f"https://api.tidesandcurrents.noaa.gov/api/prod/datagetter?{params}"
    with urllib.request.urlopen(url) as resp:
        data = json.loads(resp.read())
    by_date = {}
    for pred in data.get("predictions", []):
        day = pred.get("t", "")[:10]  # 'YYYY-MM-DD'
        by_date.setdefault(day, []).append(pred)
    return by_date


def get_availability_report(target_date):
    """The scraper's full availability report for a date, or None when the
    report is missing / stale / FBC isn't wired up."""
    if not FBC_REPORT_BUCKET:
        return None
    key = f"{FBC_REPORT_PREFIX}/{target_date.isoformat()}.json"
    try:
        obj = s3_client.get_object(Bucket=FBC_REPORT_BUCKET, Key=key)
        report = json.loads(obj["Body"].read())
    except Exception:  # missing object, access error, bad JSON — treat as no data
        return None

    generated = report.get("generatedAt")
    if generated:
        try:
            gen_dt = datetime.datetime.fromisoformat(generated)
            age = datetime.datetime.now(datetime.timezone.utc) - gen_dt
            if age > datetime.timedelta(hours=FBC_REPORT_MAX_AGE_HOURS):
                return None  # stale — don't act on availability that may be gone
        except ValueError:
            pass
    return report


def get_fbc_availability(target_date):
    """Bookable fishing boats for target_date, [] if none, or None for no data
    (so callers can distinguish "none open" from "no report")."""
    report = get_availability_report(target_date)
    return None if report is None else report.get("fishingBoatsBookable", [])


def get_reservations(target_date):
    """The member's bookings for a date from the scraper's S3 report.

    Returns a list (possibly empty) if a report exists, or None when there's
    no data (FBC unwired / object missing) so callers can tell them apart.
    """
    if not FBC_REPORT_BUCKET:
        return None
    key = f"{FBC_RESERVATIONS_PREFIX}/{target_date.isoformat()}.json"
    try:
        obj = s3_client.get_object(Bucket=FBC_REPORT_BUCKET, Key=key)
        report = json.loads(obj["Body"].read())
    except Exception:
        return None
    return report.get("reservations", [])


def _max_wind_mph(period):
    # windSpeed looks like "5 mph" or "10 to 15 mph"; take the higher number.
    nums = [int(n) for n in re.findall(r"\d+", period.get("windSpeed") or "")]
    return max(nums) if nums else 0


def weather_metric(periods, target_date):
    """A coarse conditions metric for the day's daytime forecast period(s).

    {"wind": max wind mph, "precip": max precip %} — the two levers an angler
    watches. Falls back to all periods for the date if none are flagged daytime.
    """
    day_periods = periods_for_date(periods, target_date)
    daytime = [p for p in day_periods if p.get("isDaytime")] or day_periods
    if not daytime:
        return None
    wind = max(_max_wind_mph(p) for p in daytime)
    precip = max((p.get("probabilityOfPrecipitation") or {}).get("value") or 0
                 for p in daytime)
    return {"wind": wind, "precip": precip}


def load_forecast_metric(target_date):
    """Previously stored metric for a date, or None if none saved yet."""
    if not FBC_REPORT_BUCKET:
        return None
    key = f"{FORECAST_STATE_PREFIX}/{target_date.isoformat()}.json"
    try:
        obj = s3_client.get_object(Bucket=FBC_REPORT_BUCKET, Key=key)
        return json.loads(obj["Body"].read())
    except Exception:
        return None


def save_forecast_metric(target_date, metric):
    if not FBC_REPORT_BUCKET:
        return
    key = f"{FORECAST_STATE_PREFIX}/{target_date.isoformat()}.json"
    body = dict(metric, savedAt=datetime.datetime.now(datetime.timezone.utc).isoformat())
    s3_client.put_object(
        Bucket=FBC_REPORT_BUCKET, Key=key,
        Body=json.dumps(body).encode(), ContentType="application/json",
    )


def classify_change(old, new):
    """'worse', 'better', or 'same' comparing two weather metrics.

    Worse if wind or rain jumped past its threshold; better if either eased
    past it and nothing worsened. Worsening wins ties (safer for a booked day).
    """
    d_wind = new["wind"] - old["wind"]
    d_precip = new["precip"] - old["precip"]
    worse = d_wind >= WIND_DELTA_MPH or d_precip >= PRECIP_DELTA_PCT
    better = d_wind <= -WIND_DELTA_MPH or d_precip <= -PRECIP_DELTA_PCT
    if worse:
        return "worse"
    if better:
        return "better"
    return "same"


def booking_request_state():
    """The current booking/request.json (or None). Used to enforce
    one-auto-booking-outstanding: a still-pending suggestion, or a booked/
    dry-run one whose trip date hasn't passed, blocks new suggestions.
    """
    if not FBC_REPORT_BUCKET:
        return None
    key = f"{BOOKING_PREFIX}/request.json"
    try:
        obj = s3_client.get_object(Bucket=FBC_REPORT_BUCKET, Key=key)
        return json.loads(obj["Body"].read())
    except Exception:
        return None


def has_outstanding_booking(today):
    req = booking_request_state()
    if not req:
        return False
    status = req.get("status")
    if status == "pending":
        return True  # scraper hasn't processed the last suggestion yet
    if status in ("booked", "dry-run"):
        try:
            return datetime.date.fromisoformat(req.get("date")) >= today
        except (TypeError, ValueError):
            return True
    return False  # failed / unavailable — free to suggest again


def pick_booking(boats, free_labels):
    """Choose a (boat, slot) whose slot falls in a calendar-free block.

    free_labels is like {"morning", "afternoon"}. FBC slots carry a startTime;
    we bucket by that (before noon = morning) and take the first fishing boat
    with a slot in an open block.
    """
    want_morning = "morning" in free_labels
    want_afternoon = "afternoon" in free_labels
    for boat in boats:
        for slot in boat.get("openSlotDetails", []):
            start = slot.get("startTime") or ""
            try:
                hour = int(start.split(":")[0])
            except (ValueError, IndexError):
                continue
            is_morning = hour < 12
            if (is_morning and want_morning) or (not is_morning and want_afternoon):
                return boat, slot
    return None, None


def write_booking_request(target_date, member_id, boat, slot):
    key = f"{BOOKING_PREFIX}/request.json"
    req = {
        "status": "pending",
        "date": target_date.isoformat(),
        "vesselId": boat.get("vesselId"),
        "vesselName": boat.get("name"),
        "timeSlotId": slot.get("timeSlotId"),
        "slotName": slot.get("name"),
        "arrivalTime": slot.get("startTime"),
        "returnTime": slot.get("endTime"),
        "memberId": member_id,
        "suggestedAt": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    s3_client.put_object(
        Bucket=FBC_REPORT_BUCKET, Key=key,
        Body=json.dumps(req).encode(), ContentType="application/json")
    return req


def ask_bedrock_for_verdict(target_date, open_block_labels, weather_periods, tide_predictions):
    blocks_str = " and ".join(open_block_labels)
    prompt = f"""You are a terse fishing-conditions assistant. Given this data for {target_date} \
near Charleston Harbor, SC:

The angler has these free time blocks on this day: {blocks_str}.

Weather forecast periods:
{json.dumps(weather_periods, indent=2)}

Tide predictions (high/low):
{json.dumps(tide_predictions, indent=2)}

Write a 2-4 sentence verdict on whether this looks like a good day to fish, and if both a morning \
and afternoon block are free, say which is the better bet. Call out wind, chance of rain, and the \
best tide-change window to fish within the free block(s). Be direct and casual, like a text from a \
fishing buddy. No markdown, no headers."""

    response = bedrock_client.converse(
        modelId=BEDROCK_MODEL_ID,
        messages=[{"role": "user", "content": [{"text": prompt}]}],
        inferenceConfig={"maxTokens": 300, "temperature": 0.4},
    )
    return response["output"]["message"]["content"][0]["text"]


def send_notification(subject, message):
    if FBC_RESERVATION_URL:
        message = f"{message}\n\nCheck/book a boat: {FBC_RESERVATION_URL}"
    sns_client.publish(TopicArn=SNS_TOPIC_ARN, Subject=subject[:100], Message=message)


def _fmt_day(target_date):
    # e.g. "Sat Jul 18" — avoids the platform-specific %-d strftime flag.
    return f"{target_date.strftime('%a %b')} {target_date.day}"


def _short_boat_name(boat):
    # Names carry a long parenthetical spec; the bit before " (" reads best.
    return (boat.get("name") or "?").split(" (")[0].strip()


def format_free_day(target_date, open_block_labels, verdict, boats):
    free_str = " & ".join(open_block_labels)
    lines = [f"{_fmt_day(target_date)} — {free_str} free", verdict]
    if boats is None:
        pass  # FBC not wired up (or report missing/stale) — say nothing
    elif not boats:
        lines.append("Boats: none open to book right now.")
    else:
        names = ", ".join(_short_boat_name(b) for b in boats[:8])
        extra = "" if len(boats) <= 8 else f" (+{len(boats) - 8} more)"
        lines.append(f"Fishing boats open: {names}{extra}")
    return "\n".join(lines)


def format_busy_day(target_date):
    return (f"{_fmt_day(target_date)} — no free "
            f"{BLOCK_HOURS}-hour block morning or afternoon, skipped.")


def handler(event, context):
    """Two modes, dispatched on the event's `mode`:

    - "weather-watch" (the 6-hourly schedule): compare each day's forecast to
      the last-seen one and alert only on actionable change.
    - anything else (the daily 6am schedule): send the full outlook digest.
    """
    if (event or {}).get("mode") == "weather-watch":
        return run_weather_watch()
    return run_daily_digest()


def run_daily_digest():
    tz = zoneinfo.ZoneInfo(TIMEZONE)
    dates = get_target_dates()
    first_date, last_date = dates[0], dates[-1]

    # Fetch the slow/shared data once for the whole window.
    access_token = get_google_access_token()
    span_start = day_blocks(first_date, tz)[0][1]   # first block start
    span_end = day_blocks(last_date, tz)[-1][2]     # last block end
    busy_blocks = query_busy(access_token, span_start, span_end)
    forecast_periods = get_forecast_periods()
    tides_by_date = get_tide_predictions(first_date, last_date)

    sections = []
    open_days = 0
    for target_date in dates:
        open_labels = [
            _fmt_block(label, start, end)
            for label, start, end in day_blocks(target_date, tz)
            if _block_is_free(busy_blocks, start, end)
        ]
        if not open_labels:
            sections.append(format_busy_day(target_date))
            continue

        weather = periods_for_date(forecast_periods, target_date)
        tide = tides_by_date.get(target_date.isoformat(), [])
        verdict = ask_bedrock_for_verdict(target_date, open_labels, weather, tide)
        boats = get_fbc_availability(target_date)
        sections.append(format_free_day(target_date, open_labels, verdict, boats))
        open_days += 1

    subject = (f"Fishing outlook {_fmt_day(first_date)}–{_fmt_day(last_date)}: "
               f"{open_days} open day{'s' if open_days != 1 else ''}")
    intro = (f"Fishing outlook for {_fmt_day(first_date)} through "
             f"{_fmt_day(last_date)}:")
    send_notification(subject, intro + "\n\n" + "\n\n".join(sections))

    return {
        "status": "checked",
        "window": [str(first_date), str(last_date)],
        "openDays": open_days,
    }


def run_weather_watch():
    """Every 6h: compare each day's forecast to the last-seen one, update the
    stored baseline, and act only when the change is actionable —
    worse on a booked day (warn), or better on a calendar-free day with an open
    boat (alert, and queue an auto-booking suggestion for the scraper).
    """
    tz = zoneinfo.ZoneInfo(TIMEZONE)
    today = datetime.datetime.now(tz).date()
    dates = get_target_dates()
    forecast_periods = get_forecast_periods()

    # One calendar pull for the window, so booking only targets free blocks.
    access_token = get_google_access_token()
    span_start = day_blocks(dates[0], tz)[0][1]
    span_end = day_blocks(dates[-1], tz)[-1][2]
    busy_blocks = query_busy(access_token, span_start, span_end)

    booking_taken = AUTO_BOOK and has_outstanding_booking(today)
    booked_now = None

    alerts = []
    changes = []
    for target_date in dates:
        new_metric = weather_metric(forecast_periods, target_date)
        if new_metric is None:
            continue  # no forecast for this day yet (far end of the window)
        old_metric = load_forecast_metric(target_date)
        save_forecast_metric(target_date, new_metric)  # refresh baseline

        if old_metric is None:
            continue  # first time we've seen this day — nothing to compare
        change = classify_change(old_metric, new_metric)
        if change == "same":
            continue
        changes.append((target_date, change))

        delta = (f"wind {old_metric['wind']}→{new_metric['wind']} mph, "
                 f"rain {old_metric['precip']}→{new_metric['precip']}%")

        if change == "worse":
            bookings = get_reservations(target_date) or []
            if bookings:
                booked = ", ".join(
                    _short_boat_name({"name": b.get("vessel")}) for b in bookings)
                alerts.append(
                    f"⚠️ {_fmt_day(target_date)} looking WORSE ({delta}) — and "
                    f"you have a boat booked: {booked}. Consider cancelling."
                )
        elif change == "better":
            if get_reservations(target_date):
                continue  # already booked; improvement isn't actionable
            report = get_availability_report(target_date)
            boats = (report or {}).get("fishingBoatsBookable") or []
            if not boats:
                continue
            names = ", ".join(_short_boat_name(b) for b in boats[:6])
            extra = "" if len(boats) <= 6 else f" (+{len(boats) - 6} more)"
            line = (f"🎣 {_fmt_day(target_date)} looking BETTER ({delta}) — and "
                    f"boats are open: {names}{extra}.")

            free_labels = {
                label for label, start, end in day_blocks(target_date, tz)
                if _block_is_free(busy_blocks, start, end)
            }
            if AUTO_BOOK and not booking_taken and free_labels:
                boat, slot = pick_booking(boats, free_labels)
                if boat and slot:
                    write_booking_request(
                        target_date, (report or {}).get("memberId"), boat, slot)
                    booking_taken = True
                    booked_now = (target_date, boat, slot)
                    line += (f" Queued a booking: {_short_boat_name(boat)}, "
                             f"{slot.get('name')} — the scraper will place it.")
                else:
                    line += " Grab one?"
            else:
                line += " Grab one?"
            alerts.append(line)

    if alerts:
        subject = f"Fishing weather alert: {len(alerts)} update(s)"
        send_notification(subject, "\n\n".join(alerts))

    return {
        "status": "weather-watch",
        "window": [str(dates[0]), str(dates[-1])],
        "changes": [[str(d), c] for d, c in changes],
        "alertsSent": len(alerts),
        "bookingQueued": (booked_now[1].get("name") if booked_now else None),
    }
