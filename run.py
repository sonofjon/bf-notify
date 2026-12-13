"""Watch Stockholm housing site for new apartments and email summaries.

Fetches listings from bostad.stockholm.se, applies user-defined filters,
tracks seen listings in JSON files, and sends notifications via SMTP.
Supports multiple independent queries, each with its own filter criteria
and tracking.

Run once (e.g. from cron or GitHub Actions):

    python run.py

Or keep running and check every N minutes (e.g. in a container):

    python run.py --interval 60

Author: Andreas Jonsson
Contact: ajdev8@gmail.com
GitHub: https://github.com/sonofjon/bf-notify
"""

import argparse
import json
import os
import smtplib
import sys
import tempfile
import time
import traceback
from datetime import date, timedelta
from email.message import EmailMessage
from pathlib import Path

import requests

LISTINGS_URL = "https://bostad.stockholm.se/AllaAnnonser"
BASE_URL = "https://bostad.stockholm.se"

# Paths default to the directory of this script, so the watcher works the
# same no matter which directory it is started from (cron, systemd, Docker).
SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = Path(os.environ.get("BF_NOTIFY_CONFIG", SCRIPT_DIR / "config.json"))
STATE_DIR = Path(os.environ.get("BF_NOTIFY_STATE_DIR", SCRIPT_DIR))

# Boolean type flags in the listing data. A listing can have several of
# these set at once (e.g. both "Vanlig" and "BostadSnabbt"), or none of the
# common ones (e.g. only "Hyresradhus").
KNOWN_TYPES = {
    "Vanlig",
    "Student",
    "Studentlagenhet",
    "Studentkorridor",
    "Ungdom",
    "KompisUngdom",
    "Senior",
    "Korttid",
    "BostadSnabbt",
    "Bostadssnabben",
    "Hyresradhus",
    "Kollektivbostad",
    "Familjelagenhet",
    "Nyproduktion",
    "Balkong",
    "Hiss",
}

FILTER_PAIRS = ("municipalities", "districts", "types")
RANGE_FIELDS = ("size", "rooms", "rent")

# Forget listings that have not been seen in the feed for this many days.
SEEN_RETENTION_DAYS = 180


def fail(message):
    """Print an error and exit."""
    print(f"Error: {message}", file=sys.stderr)
    sys.exit(1)


def load_config():
    """Load and validate configuration.

    Returns the parsed configuration dictionary. Exits with an error
    message if the configuration is invalid.
    """
    try:
        with CONFIG_PATH.open(encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError:
        fail(f"{CONFIG_PATH} not found")
    except json.JSONDecodeError as e:
        fail(f"Invalid JSON in {CONFIG_PATH}: {e}")

    queries = config.get("queries")
    if not isinstance(queries, list) or not queries:
        fail("config must contain a non-empty 'queries' list")

    ids = []
    for query in queries:
        if "id" not in query:
            fail(f"Query {query.get('name', '?')!r} has no 'id'")
        ids.append(query["id"])
        query.setdefault("name", f"Query {query['id']}")
        label = f"Query {query['id']} ({query['name']!r})"

        for kind in FILTER_PAIRS:
            include = query.get(f"include_{kind}")
            exclude = query.get(f"exclude_{kind}")
            if include is not None and exclude is not None:
                fail(
                    f"{label} has both exclude_{kind} and include_{kind} "
                    f"set. Only one can be non-null."
                )
            for name in (f"include_{kind}", f"exclude_{kind}"):
                value = query.get(name)
                if value is not None and not isinstance(value, list):
                    fail(f"{label}: {name} must be a list or null")

        for name in ("include_types", "exclude_types"):
            unknown = set(query.get(name) or []) - KNOWN_TYPES
            if unknown:
                fail(
                    f"{label}: unknown type(s) in {name}: "
                    f"{sorted(unknown)}. Known types: {sorted(KNOWN_TYPES)}"
                )

        # Range filters are optional; a missing one means "no limit".
        for field in RANGE_FIELDS:
            limits = query.get(field) or {}
            query[field] = {
                "min": limits.get("min"),
                "max": limits.get("max"),
            }

    duplicates = {id_ for id_ in ids if ids.count(id_) > 1}
    if duplicates:
        fail(f"Duplicate query IDs found: {duplicates}")

    return config


def warn_unknown_places(config, apartments):
    """Warn about municipality/district names not present in the feed.

    A misspelled name otherwise silently matches nothing. A correctly
    spelled name can also be missing simply because there are no listings
    there right now, so this is a warning, not an error.
    """
    present = {
        "municipalities": {_norm(a.get("Kommun")) for a in apartments},
        "districts": {_norm(a.get("Stadsdel")) for a in apartments},
    }
    for query in config["queries"]:
        for kind, names in present.items():
            for name in (query.get(f"include_{kind}") or []) + (
                query.get(f"exclude_{kind}") or []
            ):
                if _norm(name) not in names:
                    print(
                        f"Warning: query {query['id']}: {name!r} is not in "
                        f"any current listing (misspelled?)",
                        file=sys.stderr,
                    )


def _norm(value):
    """Normalize a place name for comparison."""
    return value.strip().casefold() if isinstance(value, str) else value


def listing_key(apt):
    """Return the key identifying one advertisement of one apartment.

    The same apartment can be advertised again later (new AnnonsId); that
    is a new chance to apply, so it should trigger a new notification.
    """
    return f"{apt['LagenhetId']}:{apt['AnnonsId']}"


def seen_path(query_id):
    """Return the path of the seen file for a query."""
    return STATE_DIR / f"seen_{query_id}.json"


def load_seen(query_id):
    """Load seen listings for a specific query.

    Returns (seen, legacy, exists): seen maps listing keys to the ISO date
    they were last present in the feed; legacy is a set of LagenhetId
    values from the old list-based file format; exists tells whether a
    seen file was found.
    """
    path = seen_path(query_id)
    try:
        with path.open(encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}, set(), False
    except json.JSONDecodeError as e:
        fail(f"{path} is corrupt ({e}). Delete it to start over.")

    if isinstance(data, list):
        # Old format: a list of LagenhetId values.
        return {}, set(data), True
    return dict(data), set(), True


def save_seen(query_id, seen):
    """Save seen listings atomically, so a crash cannot corrupt the file."""
    path = seen_path(query_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=path.name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dict(sorted(seen.items())), f, indent=0)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def value_range(apt, exact, low, high):
    """Return (low, high) for a numeric field, or (None, None) if unknown.

    Listings that group several new-build apartments have no exact size or
    rent, only lowest/highest values; use those as a range.
    """
    value = apt.get(exact)
    if value is not None:
        return value, value
    lo, hi = apt.get(low), apt.get(high)
    if lo is None and hi is None:
        return None, None
    return (lo if lo is not None else hi), (hi if hi is not None else lo)


def in_limits(bounds, limits):
    """Check whether a (low, high) range overlaps the [min, max] limits.

    Unknown values (None, None) pass, so incomplete listings are only
    dropped when skip_incomplete is set.
    """
    low, high = bounds
    if low is None:
        return True
    if limits["min"] is not None and high < limits["min"]:
        return False
    if limits["max"] is not None and low > limits["max"]:
        return False
    return True


def apartment_ranges(apt):
    """Return the size, rooms and rent ranges of a listing."""
    return {
        "size": value_range(apt, "Yta", "LagstaYtan", "HogstaYtan"),
        "rooms": value_range(apt, "AntalRum", "LagstaAntalRum", "HogstaAntalRum"),
        "rent": value_range(apt, "Hyra", "LagstaHyran", "HogstaHyran"),
    }


def matches_query(apt, query, skip_incomplete):
    """Check if apartment matches query criteria.

    Returns True if the apartment matches all filters in the query.
    """
    municipality = _norm(apt.get("Kommun"))
    district = _norm(apt.get("Stadsdel"))
    ranges = apartment_ranges(apt)

    # Skip items with missing data (if enabled)
    if skip_incomplete:
        if municipality is None or district is None:
            return False
        if any(bounds[0] is None for bounds in ranges.values()):
            return False

    for kind, value in (("municipalities", municipality),
                        ("districts", district)):
        include = query.get(f"include_{kind}")
        exclude = query.get(f"exclude_{kind}")
        if exclude is not None and value in {_norm(x) for x in exclude}:
            return False
        if include is not None and value not in {_norm(x) for x in include}:
            return False

    # Type flags are not mutually exclusive: a listing can have several.
    exclude_types = query.get("exclude_types")
    include_types = query.get("include_types")
    if exclude_types is not None:
        if any(apt.get(flag, False) for flag in exclude_types):
            return False
    if include_types is not None:
        if not any(apt.get(flag, False) for flag in include_types):
            return False

    return all(in_limits(ranges[field], query[field]) for field in RANGE_FIELDS)


def _fmt_range(bounds, unit):
    """Format a (low, high) range for the email."""
    low, high = bounds
    if low is None:
        return f"? {unit}"
    if low == high:
        return f"{low:g} {unit}"
    return f"{low:g}-{high:g} {unit}"


def format_apartment(apt):
    """Format one listing as a line of the email."""
    ranges = apartment_ranges(apt)
    parts = [
        f"{apt.get('Stadsdel')} ({apt.get('Kommun')})",
        apt.get("Gatuadress") or "",
        _fmt_range(ranges["rooms"], "rum"),
        _fmt_range(ranges["size"], "m2"),
        _fmt_range(ranges["rent"], "kr/mån"),
    ]
    count = apt.get("Antal") or 1
    if count > 1:
        parts.append(f"{count} lägenheter")
    if apt.get("AnnonseradTill"):
        parts.append(f"sista dag {apt['AnnonseradTill']}")
    parts.append(f"{BASE_URL}{apt.get('Url', '')}")
    return " - ".join(parts)


def smtp_connection():
    """Open an SMTP connection according to the environment.

    SMTP_SECURITY selects the mode: "starttls" (default), "ssl" (implicit
    TLS, usually port 465) or "none". Port 465 implies "ssl" if unset.
    """
    server = os.environ["SMTP_SERVER"]
    port = int(os.environ.get("SMTP_PORT") or 587)
    security = os.environ.get("SMTP_SECURITY") or (
        "ssl" if port == 465 else "starttls"
    )
    timeout = 30
    if security == "ssl":
        smtp = smtplib.SMTP_SSL(server, port, timeout=timeout)
    else:
        smtp = smtplib.SMTP(server, port, timeout=timeout)
        if security == "starttls":
            smtp.starttls()
    if os.environ.get("SMTP_USER"):
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
    return smtp


def send_email(query_name, apartments):
    """Send email notification for new apartments."""
    msg = EmailMessage()
    msg["Subject"] = f"New apartments: {query_name} ({len(apartments)})"
    msg["From"] = os.environ["EMAIL_FROM"]
    msg["To"] = os.environ["EMAIL_TO"]
    msg.set_content("\n".join(format_apartment(a) for a in apartments))

    with smtp_connection() as smtp:
        smtp.send_message(msg)


def fetch_apartments():
    """Fetch all current listings."""
    r = requests.get(LISTINGS_URL, timeout=30)
    r.raise_for_status()
    apartments = r.json()
    if not isinstance(apartments, list):
        raise ValueError(f"Unexpected response from {LISTINGS_URL}")
    return apartments


def process_query(query, apartments, config):
    """Find new matches for one query, notify, and save state."""
    query_id = query["id"]
    print(f"Processing query {query_id}: {query['name']}")
    skip_incomplete = config.get("skip_incomplete", True)
    notify_first_run = config.get("notify_existing_on_first_run", False)

    seen, legacy, exists = load_seen(query_id)
    today = date.today().isoformat()

    new_items = []
    for apt in apartments:
        if not matches_query(apt, query, skip_incomplete):
            continue
        key = listing_key(apt)
        if key not in seen and apt["LagenhetId"] not in legacy:
            new_items.append(apt)
        seen[key] = today

    # Forget listings that have been gone from the feed for a long time.
    cutoff = (date.today() - timedelta(days=SEEN_RETENTION_DAYS)).isoformat()
    seen = {k: v for k, v in seen.items() if v >= cutoff}

    if not exists and not notify_first_run:
        print(
            f"  First run: recorded {len(new_items)} existing match(es) "
            f"without notifying (set notify_existing_on_first_run to change)"
        )
    elif new_items:
        print(f"  Found {len(new_items)} new apartment(s)")
        # Send before saving: if sending fails, the listings are retried
        # on the next run instead of being lost.
        send_email(query["name"], new_items)
    else:
        print("  No new apartments")

    save_seen(query_id, seen)


def run_once():
    """Run all queries once. Returns True if everything succeeded."""
    config = load_config()

    print("Fetching apartment data...")
    apartments = fetch_apartments()
    print(f"  {len(apartments)} listing(s)")
    warn_unknown_places(config, apartments)

    ok = True
    for query in config["queries"]:
        try:
            process_query(query, apartments, config)
        except Exception:
            # One failing query (e.g. an SMTP error) must not stop the rest.
            ok = False
            print(f"  Query {query['id']} failed:", file=sys.stderr)
            traceback.print_exc()

    print("Done")
    return ok


def main():
    """Parse arguments and run once or in a loop."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument(
        "--interval",
        type=float,
        default=float(os.environ.get("BF_NOTIFY_INTERVAL_MINUTES") or 0),
        help="keep running and check every N minutes (default: run once)",
    )
    args = parser.parse_args()

    if args.interval <= 0:
        sys.exit(0 if run_once() else 1)

    while True:
        try:
            run_once()
        except Exception:
            traceback.print_exc()
        sys.stdout.flush()
        time.sleep(args.interval * 60)


if __name__ == "__main__":
    main()
