from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build
import logging
import os, sys

SHEET_ID = "1el4xvVhOMuUak0tfu-EVGoKHmjM8nkpa5w2gqhYuS3M"

SCRIPT_CACHE = {}  # cache per market

# Which column of a market's tab the quote EMAILS come from (header text,
# lowercase). PHX emails use column F ("auto_emailing_booking"); PHX's column C is used for
# other things. Every other market uses its "script" column.
EMAIL_SCRIPT_COLUMNS = {"PHX": "auto_emailing_booking"}

SCRIPT_KEYS = {
    "QUOTE": "quote_text",
    "OUT_OF_AREA": "out_of_area",
    "FAILED": "failed",
}


def resource_path(relative_path: str) -> str:
    base_path = getattr(sys, "_MEIPASS", os.path.abspath("."))
    return os.path.join(base_path, relative_path)


def get_script(key, market, type_, field="script"):

    market = market.upper()
    key = key.lower()
    type_ = str(type_).upper()

    scripts = load_scripts(market)

    entry = scripts.get((key, market, type_), {})
    if not entry:
        raise ValueError(
            f"No script found for key={key}, market={market}, type={type_}"
        )

    if field not in entry:
        raise ValueError(
            f"Field '{field}' missing for key={key}, market={market}, type={type_}"
        )

    return entry[field]


def load_scripts(market):
    market = market.upper()

    if market in SCRIPT_CACHE:
        return SCRIPT_CACHE[market]

    creds = Credentials.from_service_account_file(
        resource_path("credentials/google_secrets.json"),
        scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
    )

    service = build("sheets", "v4", credentials=creds)
    sheet = service.spreadsheets()

    result = sheet.values().get(
        spreadsheetId=SHEET_ID,
        range=market
    ).execute(num_retries=5)

    values = result.get("values", [])

    if not values:
        SCRIPT_CACHE[market] = {}
        return {}

    headers = [h.strip().lower() for h in values[0]]
    scripts = {}

    dupes = sorted({h for h in headers if h and headers.count(h) > 1})
    if dupes:
        logging.warning("%s scripts tab has more than one %s column; using the first (leftmost)",
                        market, ", ".join(repr(h) for h in dupes))

    for row in values[1:]:
        # If a header appears twice (e.g. a draft "script" column next to the
        # live one), the leftmost column wins, so a draft can't go live by accident.
        row_dict = {}
        for i, h in enumerate(headers):
            row_dict.setdefault(h, row[i] if i < len(row) else "")

        key_tuple = (
            row_dict["key"].strip().lower(),
            market,
            row_dict["type"].strip().upper()
        )

        entry = dict(row_dict)
        for field in ("script", "title", "texting"):
            entry.setdefault(field, "")
        scripts[key_tuple] = entry

    SCRIPT_CACHE[market] = scripts
    return scripts


def get_email_script(key, market, type_):
    column = EMAIL_SCRIPT_COLUMNS.get(market.upper(), "script")
    text = get_script(key, market, type_, field=column)
    if not text.strip():
        # Never send an empty email, and never fall back to another column.
        raise ValueError(f"The {market} '{column}' column is blank for key={key}, type={type_}")
    return text


# Auto-text wording lives on its own tab: one row per key/type, one column
# per market. (The market tabs' "texting" column is no longer used.)
AUTO_TEXT_TAB = "AUTO TEXT SCRIPTS"
# Same layout; the wording for after-hours PHX leads, with {booking_link}.
BOOKING_TEXT_TAB = "AUTO TEXT BOOKING SCRIPTS"
AUTO_TEXT_CACHE = {}
_TEXT_TAB_CACHES = {AUTO_TEXT_TAB: AUTO_TEXT_CACHE}


def load_auto_text_scripts(tab=AUTO_TEXT_TAB):
    cache = _TEXT_TAB_CACHES.setdefault(tab, {})
    if cache:
        return cache

    creds = Credentials.from_service_account_file(
        resource_path("credentials/google_secrets.json"),
        scopes=["https://www.googleapis.com/auth/spreadsheets.readonly"]
    )
    service = build("sheets", "v4", credentials=creds)
    values = service.spreadsheets().values().get(
        spreadsheetId=SHEET_ID,
        range=f"'{tab}'"
    ).execute(num_retries=5).get("values", [])

    if not values:
        return cache

    headers = [h.strip().upper() for h in values[0]]
    for row in values[1:]:
        row_dict = {
            headers[i]: row[i] if i < len(row) else ""
            for i in range(len(headers))
        }
        key_tuple = (row_dict["KEY"].strip().lower(), row_dict["TYPE"].strip().upper())
        cache[key_tuple] = {
            h: v for h, v in row_dict.items() if h not in ("KEY", "TYPE")
        }

    return cache


def get_text_script(key, market, type_, tab=AUTO_TEXT_TAB):
    market = market.upper()
    entry = load_auto_text_scripts(tab).get((key.lower(), str(type_).upper()))
    if entry is None:
        raise ValueError(f"No auto text script found for key={key}, type={type_} on the {tab} tab")
    if market not in entry:
        raise ValueError(f"No {market} column on the {tab} tab")
    return entry[market]


def get_booking_text_script(key, market, type_):
    """The text wording for leads whose text carries their booking link."""
    try:
        return get_text_script(key, market, type_, tab=BOOKING_TEXT_TAB)
    except ValueError:
        raise
    except Exception as e:  # e.g. the tab doesn't exist
        raise ValueError(f"could not read the {BOOKING_TEXT_TAB} tab: {e}")


def get_title(key, market, type_):
    return get_script(key, market, type_, field="title")
