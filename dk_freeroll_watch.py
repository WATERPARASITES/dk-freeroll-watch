#!/usr/bin/env python3
"""
dk_freeroll_watch.py — poll the DraftKings public lobby feed and alert on $0-entry
contests (freerolls) with a real prize pool.

Usage:
    python dk_freeroll_watch.py --once
    python dk_freeroll_watch.py --interval 600
    python dk_freeroll_watch.py --sports NFL NBA MLB --min-prize 100
    python dk_freeroll_watch.py --ntfy dk-freerolls-jh92
    python dk_freeroll_watch.py --discord https://discord.com/api/webhooks/...

State lives in dk_freerolls_seen.json next to the script, so you only get pinged
once per contest.
"""

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

LOBBY_URL = "https://www.draftkings.com/lobby/getcontests?sport={sport}"
CONTEST_URL = "https://www.draftkings.com/draft/contest/{cid}"

DEFAULT_SPORTS = ["NFL", "NBA", "MLB", "NHL", "GOLF", "SOC", "CFB", "CBB", "MMA", "NAS", "TEN"]

STATE_FILE = Path(__file__).with_name("dk_freerolls_seen.json")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.draftkings.com/lobby",
}

# The lobby feed uses short keys. Map them to something readable, with fallbacks
# in case DK renames things.
FIELD_MAP = {
    "id": ("id", "Id", "contestKey"),
    "name": ("n", "Name", "name"),
    "entry_fee": ("a", "EntryFee", "entryFee"),
    "prize_pool": ("po", "TotalPayouts", "prizePool"),
    "max_entries": ("m", "MaximumEntries", "maxEntries"),
    "current_entries": ("nt", "EntryCount", "entries"),
    "start": ("sd", "sdstring", "StartTime", "startTime"),
    "draft_group": ("dg", "DraftGroupId", "draftGroupId"),
    "attrs": ("attr", "Attributes", "attributes"),
    "game_type": ("gameType", "GameType"),
}


def pick(contest, key):
    for candidate in FIELD_MAP[key]:
        if candidate in contest:
            return contest[candidate]
    return None


def parse_start(raw):
    """DK returns either /Date(1700000000000)/ or an ISO string."""
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        return datetime.fromtimestamp(raw / 1000, tz=timezone.utc)
    m = re.search(r"/Date\((\d+)", str(raw))
    if m:
        return datetime.fromtimestamp(int(m.group(1)) / 1000, tz=timezone.utc)
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def fetch_sport(sport, session, timeout=20):
    url = LOBBY_URL.format(sport=sport)
    r = session.get(url, headers=HEADERS, timeout=timeout)
    r.raise_for_status()
    data = r.json()
    return data.get("Contests") or data.get("contests") or []


def to_float(v, default=0.0):
    try:
        return float(str(v).replace("$", "").replace(",", ""))
    except (TypeError, ValueError):
        return default


def is_freeroll(contest, min_prize):
    fee = to_float(pick(contest, "entry_fee"), default=-1.0)
    prize = to_float(pick(contest, "prize_pool"))
    if fee != 0.0:
        return False
    if prize < min_prize:
        return False

    attrs = pick(contest, "attrs") or {}
    if isinstance(attrs, dict):
        # Ticket-only contests also report a $0 cash fee. Skip those unless you
        # want them — flip this to `pass` if you're sitting on tickets.
        for flag in ("IsTicketOnly", "isTicketOnly", "TicketOnly"):
            if str(attrs.get(flag, "")).lower() in ("true", "1"):
                return False
    return True


def normalize(contest, sport):
    start = parse_start(pick(contest, "start"))
    cid = pick(contest, "id")
    return {
        "id": str(cid) if cid is not None else None,
        "sport": sport,
        "name": pick(contest, "name") or "(unnamed)",
        "prize_pool": to_float(pick(contest, "prize_pool")),
        "max_entries": pick(contest, "max_entries"),
        "current_entries": pick(contest, "current_entries"),
        "game_type": pick(contest, "game_type"),
        "start_utc": start.isoformat() if start else None,
        "url": CONTEST_URL.format(cid=cid) if cid is not None else None,
    }


def load_seen():
    if STATE_FILE.exists():
        try:
            return set(json.loads(STATE_FILE.read_text()))
        except (json.JSONDecodeError, OSError):
            return set()
    return set()


def save_seen(seen, cap=5000):
    trimmed = list(seen)[-cap:]
    STATE_FILE.write_text(json.dumps(trimmed))


def format_contest(c):
    when = "TBD"
    if c["start_utc"]:
        dt = datetime.fromisoformat(c["start_utc"]).astimezone()
        when = dt.strftime("%a %b %d %I:%M %p %Z")
    field = ""
    if c["max_entries"]:
        field = f" | {c['current_entries']}/{c['max_entries']} entered"
    return (
        f"[{c['sport']}] {c['name']}\n"
        f"  ${c['prize_pool']:,.0f} prize pool{field} | starts {when}\n"
        f"  {c['url']}"
    )


def notify(contests, ntfy_topic=None, discord_webhook=None, session=None):
    body = "\n\n".join(format_contest(c) for c in contests)
    title = f"{len(contests)} new DK freeroll{'s' if len(contests) != 1 else ''}"
    print(f"\n=== {title} ===\n{body}\n", flush=True)

    session = session or requests
    if ntfy_topic:
        try:
            session.post(
                f"https://ntfy.sh/{ntfy_topic}",
                data=body.encode("utf-8"),
                headers={"Title": title, "Tags": "money_with_wings", "Priority": "high"},
                timeout=15,
            )
        except requests.RequestException as e:
            print(f"[warn] ntfy push failed: {e}", file=sys.stderr)

    if discord_webhook:
        try:
            session.post(
                discord_webhook,
                json={"content": f"**{title}**\n```\n{body[:1800]}\n```"},
                timeout=15,
            )
        except requests.RequestException as e:
            print(f"[warn] discord push failed: {e}", file=sys.stderr)


def scan(sports, min_prize, seen, session, debug=False):
    found = []
    for sport in sports:
        try:
            contests = fetch_sport(sport, session)
        except requests.RequestException as e:
            print(f"[warn] {sport}: {e}", file=sys.stderr)
            continue
        except json.JSONDecodeError:
            print(f"[warn] {sport}: non-JSON response (blocked or geo-gated?)", file=sys.stderr)
            continue

        if debug:
            fees = sorted({to_float(pick(x, "entry_fee"), -1.0) for x in contests})
            print(f"[debug] {sport}: {len(contests)} contests | cheapest entry fees: {fees[:8]}")
            try:
                zeros = [x for x in contests
                         if to_float(pick(x, "entry_fee"), -1.0) == 0.0]
                print(f"[debug] {sport}: {len(zeros)} contests with $0 entry fee")
                for z in zeros[:8]:
                    print("[debug]   " + json.dumps({
                        "n": z.get("n"),
                        "po": z.get("po"),
                        "m": z.get("m"),
                        "nt": z.get("nt"),
                        "tix": z.get("tix"),
                        "fwt": z.get("fwt"),
                        "freeWithCrowns": z.get("freeWithCrowns"),
                        "freeWithCrownCash": z.get("freeWithCrownCash"),
                        "crownAmount": z.get("crownAmount"),
                        "attr": z.get("attr"),
                    }, default=str)[:500])
            except Exception as e:
                print(f"[debug] {sport}: debug dump failed ({e})", file=sys.stderr)

        for c in contests:
            if not is_freeroll(c, min_prize):
                continue
            n = normalize(c, sport)
            if not n["id"] or n["id"] in seen:
                continue
            found.append(n)
        time.sleep(1.0)  # be polite between sports
    return found


def main():
    p = argparse.ArgumentParser(description="Watch DraftKings for $0-entry contests.")
    p.add_argument("--sports", nargs="+", default=DEFAULT_SPORTS,
                   help="Sport codes to scan (default: a broad set).")
    p.add_argument("--min-prize", type=float, default=1.0,
                   help="Ignore freerolls below this prize pool. Default 1.")
    p.add_argument("--interval", type=int, default=0,
                   help="Seconds between scans. 0 = run once and exit.")
    p.add_argument("--once", action="store_true", help="Same as --interval 0.")
    p.add_argument("--ntfy", help="ntfy.sh topic for phone push notifications.")
    p.add_argument("--discord", help="Discord webhook URL.")
    p.add_argument("--reset", action="store_true", help="Clear the seen-contest state first.")
    p.add_argument("--debug", action="store_true",
                   help="Print contest counts and a parsed sample per sport.")
    args = p.parse_args()

    if args.reset and STATE_FILE.exists():
        STATE_FILE.unlink()

    seen = load_seen()
    session = requests.Session()
    interval = 0 if args.once else args.interval

    while True:
        stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        found = scan(args.sports, args.min_prize, seen, session, debug=args.debug)
        if found:
            found.sort(key=lambda c: c["start_utc"] or "")
            notify(found, args.ntfy, args.discord, session)
            seen.update(c["id"] for c in found)
            save_seen(seen)
        else:
            print(f"[{stamp}] no new freerolls ({len(seen)} tracked)", flush=True)
        save_seen(seen)

        if interval <= 0:
            break
        time.sleep(interval)


if __name__ == "__main__":
    main()
