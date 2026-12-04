#!/usr/bin/env python3
"""Fetch School Nutrition & Fitness menus and produce an iCalendar feed."""

import argparse
import os
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256

import requests
from icalendar import Calendar, Event

API_URL = "https://api.schoolnutritionandfitness.com/graphql"
BREAKFAST_MENU_TYPE_ID = "65aa6fbae96f1e652e043ee1"
LUNCH_MENU_TYPE_ID = "65aa6fade96f1e0b30043eba"
LOOKBACK_DAYS = 7
LOOKAHEAD_DAYS = 21
OUTPUT_FILE = "chms.ics"

MENU_QUERY = """
query CalendarMeals($breakfast: String!, $lunch: String!, $start: String!, $end: String!) {
    breakfast: menuType(id: $breakfast) {
        ...DatedItems
    }
    lunch: menuType(id: $lunch) {
        ...DatedItems
    }
}

fragment DatedItems on MenuType {
    listMenuIDs
    items(start_date: $start, end_date: $end) {
        date
        hidden
        product {
            id
            name
        }
    }
}
"""

LIST_MENU_QUERY = """
query DailyEntrees($id: String!) {
    menu(id: $id) {
        name
        items {
            product {
                id
            }
        }
    }
}
"""


def parse_args():
    parser = argparse.ArgumentParser(description="School Nutrition & Fitness → iCal converter")
    parser.add_argument(
        "--breakfast-menu-type-id",
        default=os.getenv("BREAKFAST_MENU_TYPE_ID") or BREAKFAST_MENU_TYPE_ID,
    )
    parser.add_argument(
        "--lunch-menu-type-id",
        default=os.getenv("LUNCH_MENU_TYPE_ID") or LUNCH_MENU_TYPE_ID,
    )
    parser.add_argument("--output", default=os.getenv("OUTPUT_FILE", OUTPUT_FILE))
    parser.add_argument("--lookback", type=int, default=int(os.getenv("LOOKBACK_DAYS", LOOKBACK_DAYS)))
    parser.add_argument("--lookahead", type=int, default=int(os.getenv("LOOKAHEAD_DAYS", LOOKAHEAD_DAYS)))
    return parser.parse_args()


def query_menu_api(query: str, variables: dict[str, str]) -> dict:
    response = requests.post(API_URL, json={"query": query, "variables": variables}, timeout=60)
    response.raise_for_status()
    payload = response.json()
    if payload.get("errors"):
        messages = "; ".join(error["message"] for error in payload["errors"])
        raise ValueError(f"School Nutrition & Fitness API error: {messages}")
    return payload["data"]


def fetch_menus(breakfast_id: str, lunch_id: str, start: date, end: date) -> dict:
    return query_menu_api(MENU_QUERY, {
        "breakfast": breakfast_id,
        "lunch": lunch_id,
        "start": start.strftime("%m/%d/%Y"),
        "end": end.strftime("%m/%d/%Y"),
    })


def fetch_daily_entree_ids(data: dict) -> dict[str, set[str]]:
    """Read the school's standing entrée choices from its attached menu lists."""
    daily_entrees: dict[str, set[str]] = {}
    for meal, menu in data.items():
        daily_entrees[meal] = set()
        for menu_id in (menu or {}).get("listMenuIDs") or []:
            if not menu_id:
                continue
            list_menu = query_menu_api(LIST_MENU_QUERY, {"id": menu_id})["menu"]
            if not list_menu:
                continue
            title = " ".join((list_menu.get("name") or "").casefold().split())
            title = title.replace("entrée", "entree")
            if title in (f"daily {meal} entree", f"daily {meal} entree choices"):
                daily_entrees[meal].update(
                    item["product"]["id"] for item in list_menu["items"] if item.get("product")
                )
    return daily_entrees


def extract_meals(
    data: dict, start: date, end: date, daily_entrees: dict[str, set[str]]
) -> list[dict]:
    """Group visible dishes by school date and meal, excluding standing entrées."""
    meals_by_date_and_session: dict[tuple[date, str], list[str]] = {}
    for session in ("Breakfast", "Lunch"):
        menu = data.get(session.lower())
        if not isinstance(menu, dict) or not isinstance(menu.get("items"), list):
            raise ValueError(f"School Nutrition & Fitness response is missing {session.lower()} items")

        daily_ids = daily_entrees[session.lower()]
        for item in menu["items"]:
            if item.get("hidden") in (True, "1"):
                continue

            product = item.get("product") or {}
            name = (product.get("name") or "").strip()
            if not name or name.casefold() == "no school today" or product.get("id") in daily_ids:
                continue

            meal_date = datetime.strptime(item["date"], "%m/%d/%Y").date()
            if start <= meal_date <= end:
                meals_by_date_and_session.setdefault((meal_date, session), []).append(name)

    return [
        {"date": meal_date, "session": session, "items": items}
        for (meal_date, session), items in sorted(meals_by_date_and_session.items())
    ]


def build_calendar(meals: list[dict]) -> Calendar:
    """Build an iCalendar object from the extracted meals."""
    cal = Calendar()
    cal.add("prodid", "-//MMUUSD School Menu//EN")
    cal.add("version", "2.0")
    cal.add("x-wr-calname", "School Menu")
    cal.add("x-wr-caldesc", "Daily school meal menu from School Nutrition & Fitness")
    cal.add("method", "PUBLISH")
    # Refresh every 12 hours when used as a subscription
    cal.add("x-published-ttl", "PT12H")

    for meal in meals:
        ev = Event()
        summary = f"🍽 {meal['session']}"
        description = "\n".join(f"• {item}" for item in meal["items"])
        short_list = ", ".join(meal["items"][:5])
        if len(meal["items"]) > 5:
            short_list += " …"

        ev.add("summary", f"{summary}: {short_list}")
        ev.add("description", description)
        ev.add("dtstart", meal["date"])  # all-day event
        ev.add("dtend", meal["date"] + timedelta(days=1))
        ev.add("dtstamp", datetime.now(timezone.utc))
        ev.add("transp", "TRANSPARENT")  # don't block the calendar

        # Keep the existing UIDs so events update across the source change.
        uid_seed = f"{meal['date'].isoformat()}-{meal['session']}"
        uid = sha256(uid_seed.encode()).hexdigest()[:16] + "@linqconnect-menu"
        ev.add("uid", uid)

        cal.add_component(ev)

    return cal


def main():
    args = parse_args()

    today = date.today()
    start = today - timedelta(days=args.lookback)
    end = today + timedelta(days=args.lookahead)

    print(f"School Nutrition & Fitness → iCal  |  window {start} … {end}")
    data = fetch_menus(args.breakfast_menu_type_id, args.lunch_menu_type_id, start, end)
    daily_entrees = fetch_daily_entree_ids(data)
    meals = extract_meals(data, start, end, daily_entrees)
    print(f"  Extracted {len(meals)} meal events")

    if not meals:
        print("  ⚠ No meals found — writing an empty calendar anyway.")

    cal = build_calendar(meals)
    with open(args.output, "wb") as f:
        f.write(cal.to_ical())

    print(f"  ✓ Wrote {args.output}  ({os.path.getsize(args.output):,} bytes)")


if __name__ == "__main__":
    main()
