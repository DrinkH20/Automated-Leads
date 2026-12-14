# from add_to_spreadsheet import update_prices
# from flask import Flask, render_template_string, request, redirect, url_for
from jinja2 import Template
from dotenv import load_dotenv
import os

load_dotenv()
API_KEY = os.getenv("GOOGLE_MAPS_API_KEY")
from googleapiclient.discovery import build
import logging
import base64
from email.mime.text import MIMEText
import re
from mapcodes import get_zone
from add_to_spreadsheet import (add_to_spreadsheet, create_draft, mark_lead_texted, has_house_details,
                                split_name, normalize_service_type)
from gmail_auth import get_gmail_credentials
import ghl_sync
import health_alert
import booking
import review_drafts
from quoting import batch_get_quotes

# To Auto run - crontab -e - remove the hash infront of * * * * * cd /opt/quote_engine && /opt/quote_engine/venv/bin/python autoemailing.py >> /opt/quote_engine/automation.log 2>&1

# To updated - ssh root@134.209.50.116 - cd /opt/quote_engine_repo - pwd (should say /opt/quote_engine_repo) - git status - git log --oneline --graph --decorate --all -5 - git pull origin main - chmod +x deploy.sh - ./deploy.sh - tail -n 20 /opt/quote_engine_current/automation.log
# Manually test when done - cd /opt/quote_engine_current - pwd (should say /opt/quote_engine_current) - /opt/quote_engine_current/venv/bin/python autoemailing.py

# quote_engine_repo      ← git lives here
# quote_engine_releases  ← built versions
# quote_engine_current   ← live symlink


# app = Flask(__name__)

# Enable logging to capture any issues
SEND_EMAILS = True  # ← set to True when ready to send

# Each lead costs Google Sheets reads (60 a minute allowed). A large backlog
# (e.g. a weekday's leads waiting for the evening start) is worked through
# this many per run; the rest keep their Automations label for the next run.
MAX_LEADS_PER_RUN = int(os.getenv("MAX_LEADS_PER_RUN", "20"))


def booking_details(name, service_type, phone, sqft, bed, bath):
    """What the PHX booking page is prefilled with (see booking.prefill_for)."""
    last, first = split_name(name)
    return {"name": f"{first} {last}".strip(), "phone": phone, "sqft": sqft,
            "beds": bed, "baths": bath,
            "service": normalize_service_type(service_type)}


def email_markets():
    """
    Which markets this run emails. runner.sh sets EMAIL_MARKETS=PHX outside
    the evening/weekend window so PHX quotes go out around the clock; unset
    means every market. Leads from the other markets are left untouched (they
    keep their Automations label) for the next full run.
    """
    raw = os.getenv("EMAIL_MARKETS", "").strip()
    if not raw:
        return {"PDX", "DFW", "PHX"}
    return {m.strip().upper() for m in raw.split(",") if m.strip()}

logging.basicConfig(level=logging.DEBUG)

# Nearly every line of the 866MB log this grew into was one of these libraries
# narrating an HTTP request, once a minute, forever. Application DEBUG stays on;
# the transport chatter does not. Raise these back to DEBUG when tracing an API
# problem specifically.
for _noisy in ('googleapiclient.discovery', 'googleapiclient.discovery_cache',
               'google_auth_httplib2', 'urllib3'):
    logging.getLogger(_noisy).setLevel(logging.WARNING)

BASE_DIR = os.getenv("APP_BASE_DIR", os.path.dirname(os.path.abspath(__file__)))

# Gmail API scopes. These must also be authorized for the service account's
# client ID under Domain-wide delegation in Workspace Admin -- see gmail_auth.py.
SCOPES = ['https://www.googleapis.com/auth/gmail.readonly', 'https://www.googleapis.com/auth/gmail.compose', 'https://www.googleapis.com/auth/gmail.modify']

quotes_to_run = []

# download_all_sheets()

def clear_label_from_all_messages(service, label_id):
    """
    Remove a label from ALL messages that currently have it.

    Manual maintenance helper -- deliberately NOT called during a run. Used at
    the end of run_automation it discarded every lead that had failed, since it
    cannot tell a processed message from a skipped one.
    """
    page_token = None

    while True:
        results = service.users().messages().list(
            userId='me',
            labelIds=[label_id],
            pageToken=page_token
        ).execute()

        messages = results.get('messages', [])

        for msg in messages:
            try:
                service.users().messages().modify(
                    userId='me',
                    id=msg['id'],
                    body={"removeLabelIds": [label_id]}
                ).execute()
            except Exception as e:
                logging.error(f"Failed to clear label on {msg['id']}: {e}")

        page_token = results.get('nextPageToken')
        if not page_token:
            break

def authenticate_gmail():
    try:
        return get_gmail_credentials(SCOPES)

    except Exception as e:
        logging.error(f"Authentication error: {e}")
        return None


def relabel_messages(service, message_ids, add_label_name):
    """Move messages out of the Automations queue onto add_label_name.

    Creates the destination label if it does not exist yet. Leaving a message
    in the queue is what triggers a retry next run, so every message that
    reached a final state -- emailed or deliberately skipped -- must come
    through here, or it will be reprocessed every minute forever.
    """
    if not message_ids:
        return

    label_ids = get_label_ids_by_name(service, ["Automations", add_label_name])
    remove_label_id = label_ids.get("Automations")
    add_label_id = label_ids.get(add_label_name)

    if not add_label_id:
        add_label_id = service.users().labels().create(
            userId='me',
            body={
                "name": add_label_name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show"
            }
        ).execute()["id"]

    for msg_id in message_ids:
        try:
            service.users().messages().modify(
                userId='me',
                id=msg_id,
                body={
                    "removeLabelIds": [remove_label_id] if remove_label_id else [],
                    "addLabelIds": [add_label_id]
                }
            ).execute()
            logging.debug(f"Moved message {msg_id} to {add_label_name}")
        except Exception as e:
            logging.error(f"Failed to update labels for {msg_id}: {e}")


def get_label_ids_by_name(service, label_names):
    """
    Returns a dict mapping label name → label ID
    """
    results = service.users().labels().list(userId='me').execute()
    labels = results.get('labels', [])

    label_map = {}
    for label in labels:
        if label['name'] in label_names:
            label_map[label['name']] = label['id']
    return label_map

# def fetch_emails(service, label_id='INBOX', dfw_label_id=None):
def _thread_info(msg):
    """The thread and Message-ID of a fetched message, for replying in its thread."""
    headers = (msg.get('payload') or {}).get('headers') or []
    message_id = next((h['value'] for h in headers if h['name'].lower() == 'message-id'), None)
    return {'threadId': msg.get('threadId'), 'message_id': message_id}


def fetch_emails(service, label_id, dfw_label_id=None, phx_label_id=None):

    pdx_emails = []
    dfw_emails = []
    phx_emails = []

    try:
        emails = []
        dfw_emails = []
        page_token = None

        while True:
            results = service.users().messages().list(
                userId='me',
                labelIds=[label_id],
                pageToken=page_token
            ).execute()

            messages = results.get('messages', [])
            page_token = results.get('nextPageToken')

            for message in messages:
                msg = service.users().messages().get(userId='me', id=message['id']).execute()
                label_ids = msg.get('labelIds', [])

                # Match using label ID, not name
                if phx_label_id and phx_label_id in label_ids:
                    logging.debug(f"Skipping DFW-labeled email: {message['id']}")
                    headers = msg['payload'].get('headers', [])
                    subject = next((h['value'] for h in headers if h['name'] == 'Subject'), "(No Subject)")
                    body = get_email_body(msg['payload'])
                    phx_emails.append({
                        'subject': subject,
                        'body': body,
                        'id': message['id'],
                        'received': int(msg.get('internalDate', 0)) / 1000 or None,
                        **_thread_info(msg),
                    })

                    continue

                if dfw_label_id and dfw_label_id in label_ids:
                    logging.debug(f"Skipping DFW-labeled email: {message['id']}")
                    headers = msg['payload'].get('headers', [])
                    subject = next((h['value'] for h in headers if h['name'] == 'Subject'), "(No Subject)")
                    body = get_email_body(msg['payload'])
                    dfw_emails.append({
                        'subject': subject,
                        'body': body,
                        'id': message['id'],
                        'received': int(msg.get('internalDate', 0)) / 1000 or None,
                        **_thread_info(msg),
                    })

                    continue

                headers = msg['payload']['headers']
                subject = next(header['value'] for header in headers if header['name'] == 'Subject')
                body = get_email_body(msg['payload'])
                pdx_emails.append({
                    'subject': subject,
                    'body': body,
                    'id': message['id'],
                    'received': int(msg.get('internalDate', 0)) / 1000 or None,
                        **_thread_info(msg),
                })

            if not page_token:
                break

        # return emails, dfw_emails
        return pdx_emails, dfw_emails, phx_emails

    except Exception as e:
        logging.error(f"An error occurred: {e}")
        return [], []


def get_email_body(payload):
    if 'parts' in payload:
        for part in payload['parts']:
            if part['mimeType'] == 'text/plain':
                return decode_base64(part['body']['data'])
            elif part['mimeType'] == 'text/html':
                return decode_base64(part['body']['data'])  # If you prefer HTML format
    elif 'body' in payload:
        return decode_base64(payload['body'].get('data', ''))
    return ""


def decode_base64(data):
    decoded_bytes = base64.urlsafe_b64decode(data.encode('UTF-8'))
    return decoded_bytes.decode('UTF-8')


def run_automation():
    creds = authenticate_gmail()
    if not creds:
        raise RuntimeError("Failed to authenticate with Gmail.")

    service = build('gmail', 'v1', credentials=creds, cache_discovery=False)
    logging.debug("Gmail service created successfully.")
    booking.reset()

    # ---- Get Label IDs ----
    # label_ids = get_label_ids_by_name(service, ['LeadsNotYetContacted', 'DFW'])
    # lead_label_id = label_ids.get('LeadsNotYetContacted')
    # dfw_label_id = label_ids.get('DFW')
    # label_ids = get_label_ids_by_name(service, ['LeadsNotYetContacted', 'DFW', 'PHX'])
    label_ids = get_label_ids_by_name(
        service,
        ['Automations', 'DFW', 'PHX']
    )
    lead_label_id = label_ids.get('Automations')
    dfw_label_id = label_ids.get('DFW')
    phx_label_id = label_ids.get('PHX')

    if not lead_label_id:
        raise RuntimeError("Automations label not found.")

    # ---- Fetch Emails ----
    # emails, dfw_emails = fetch_emails(
    #     service,
    #     label_id=lead_label_id,
    #     dfw_label_id=dfw_label_id
    # )
    pdx_emails, dfw_emails, phx_emails = fetch_emails(
        service,
        label_id=lead_label_id,
        dfw_label_id=dfw_label_id,
        phx_label_id=phx_label_id
    )

    all_leads = []
    processed_message_ids = []
    skipped_message_ids = []
    seen_leads = {}  # email -> lead tuple
    review_leads = []  # (market, msg, details): out-of-area leads that get a review draft

    chart_of_profitable = ['weekly', 'biweekly', 'monthly', 'move', 'onetime']

    def profitability_rank(service_type):
        """Rank a service type; lower wins. The lead form sends camelCase
        ('biWeekly', 'oneTime') while this chart is lowercase, so normalize
        before matching. An unknown type ranks last instead of raising --
        the bare .index() call used to throw ValueError, and the handler
        below swallowed it, silently dropping the lead.
        """
        try:
            return chart_of_profitable.index((service_type or '').strip().lower())
        except ValueError:
            logging.warning("Unknown service type %r; ranking it last.", service_type)
            return len(chart_of_profitable)

    def process_email_list(email_list, market):
        nonlocal all_leads, processed_message_ids, skipped_message_ids, seen_leads, review_leads

        for msg in email_list:
            if 'body' not in msg:
                continue
            if len(processed_message_ids) + len(skipped_message_ids) >= MAX_LEADS_PER_RUN:
                logging.info("Lead cap of %d reached; the rest wait for the next run.",
                             MAX_LEADS_PER_RUN)
                return

            try:
                lead = parse_email_details(
                    get_cleaned_body(msg['body']),
                    market
                )

                if not lead:
                    # parse_email_details returns None only for an address
                    # outside the service zone. That is permanent, not a
                    # transient failure, so retrying it every minute would
                    # never succeed. File it for review and unqueue it.
                    # In review-draft markets (PHX) it also gets a draft reply
                    # holding the quote email and text, for someone to check
                    # and send by hand. It waits for its booking link first.
                    if market in review_drafts.markets():
                        details = parse_email_details(get_cleaned_body(msg['body']), market,
                                                      ignore_zone=True)
                        if details and has_house_details(*details[3:6]):
                            r_name, r_type, r_email, r_sqft, r_bed, r_bath, _, r_phone = details[:8]
                            if booking.prepare(r_email, market, msg.get('received'),
                                               lead=booking_details(r_name, r_type, r_phone,
                                                                    r_sqft, r_bed, r_bath)) == "wait":
                                continue
                            review_leads.append((market, msg, details))
                    skipped_message_ids.append(msg['id'])
                    continue


                name, service_type, email, sqft, bed, bath, zone, phone, campaign, source = lead
                lead = (name, service_type, email, sqft, bed, bath, zone, phone, campaign, source, market)

                # ---- Validation ----
                # if not zone:
                #     continue
                #
                # try:
                #     in_zone = int(zone[0])
                #     beds = int(bed)
                # except (ValueError, TypeError):
                #     continue
                if market != "PHX":
                    if not zone or not isinstance(zone, (list, tuple)) or not zone[0]:
                        continue

                # if in_zone <= 0 or beds <= 0:
                #     continue

                # A lead missing sqft/bed/bath can't be quoted, so no email goes
                # out. It still goes on the lead sheet, but is labelled
                # AutomationSkipped, not AutomatedEmailSent, so it's clear it
                # needs a person.
                if not has_house_details(sqft, bed, bath):
                    logging.warning("No quote email for %s: missing sqft/bed/bath (%r/%r/%r); "
                                    "labelled AutomationSkipped", email, sqft, bed, bath)
                    all_leads.append(lead)
                    skipped_message_ids.append(msg['id'])
                    continue

                # PHX: the email waits (up to BOOKING_WAIT_MINUTES from when the
                # lead arrived) for Jobber to create the client, so it can carry
                # a booking link. A waiting lead isn't marked processed: it keeps
                # its Automations label and is picked up again next run.
                if booking.prepare(email, market, msg.get('received'),
                                   lead=booking_details(name, service_type, phone,
                                                        sqft, bed, bath)) == "wait":
                    continue

                # ---- Duplicate Handling ----
                if email in seen_leads:
                    existing = seen_leads[email]
                    if profitability_rank(service_type) < profitability_rank(existing[1]):
                        all_leads.remove(existing)
                        all_leads.append(lead)
                        seen_leads[email] = lead
                        processed_message_ids.append(msg['id'])
                        logging.debug("Replaced duplicate with more profitable lead.")
                    else:
                        # Keep existing lead but still mark this message as processed
                        # so its Automations label gets removed
                        processed_message_ids.append(msg['id'])
                else:
                    all_leads.append(lead)
                    seen_leads[email] = lead
                    processed_message_ids.append(msg['id'])

            except Exception as e:
                logging.error(f"Error processing lead: {e}")

    # ---- Process PDX then DFW ----
    markets_now = email_markets()
    for market_emails, market in ((pdx_emails, "PDX"), (dfw_emails, "DFW"), (phx_emails, "PHX")):
        if market in markets_now:
            process_email_list(market_emails, market)
        elif market_emails:
            logging.info("%d %s lead(s) left queued: this run only emails %s",
                         len(market_emails), market, ", ".join(sorted(markets_now)))

    # process_email_list(emails, "PDX")
    # before_dfw_len = len(all_leads)
    #
    # process_email_list(dfw_emails, "DFW")
    # after_dfw_len = len(all_leads)

    # total_dfw_leads = after_dfw_len - before_dfw_len
    # if total_dfw_leads is None:
    #     total_dfw_leads = 0

    # ---- Pricing Structures ----
    pricing_template = {
        'ot': 0,
        'initial': 0,
        'move': 0,
        'monthly': 0,
        'biweekly': 0,
        'weekly': 0
    }

    pricing_pdx = pricing_template.copy()
    pricing_dfw = pricing_template.copy()

    # ---- Push to Spreadsheet ----
    # draft_list = add_to_spreadsheet(
    #     all_leads,
    #     "DFW",  # preserve your original function signature
    #     total_dfw_leads,
    #     pricing_pdx,
    #     pricing_dfw
    # )
    draft_list = add_to_spreadsheet(
        all_leads,
        "DFW",
        0,  # placeholder — no longer used
        pricing_pdx,
        pricing_dfw
    )

    if not draft_list:
        logging.info("No drafts to create.")
        draft_list = []

    # ---- Create Drafts ----
    # user_info = service.users().getProfile(userId='me').execute()
    # sender_email = user_info['emailAddress']
    #
    # for sub, body_text, receiver_email, lead_market in draft_list:
    #     create_draft(
    #         service=service,
    #         sender_name="Clean Affinity",
    #         sender=sender_email,
    #         subject=sub,
    #         message_text=body_text,
    #         receiver=receiver_email,
    #         area=lead_market,
    #         label_name="Leads In Process"
    #     )
    # ---- Create Drafts ----
    user_info = service.users().getProfile(userId='me').execute()
    sender_email = user_info['emailAddress']

    ghl_quotes = []

    for sub, body_text, receiver_email, lead_market, ghl_quote in draft_list:

        ghl_quotes.append(ghl_quote)
        if ghl_quote:
            ghl_quote["emailed"] = False  # set True below once the email is sent

        logging.info(f"Creating draft for {receiver_email}")

        try:
            draft = create_draft(
                service=service,
                sender_name="Clean Affinity",
                sender=sender_email,
                subject=sub,
                message_text=body_text,
                receiver=receiver_email,
                area=lead_market,
                label_name="Leads In Process"
            )

            if SEND_EMAILS and draft:
                draft_id = draft['id']

                logging.info(f"SENDING draft to {receiver_email}")

                sent = service.users().drafts().send(
                    userId='me',
                    body={'id': draft_id}
                ).execute()

                sent_message_id = sent['id']
                if ghl_quote:
                    ghl_quote["emailed"] = True

                labels_to_apply = ["Leads In Process", "AutomatedEmailSent"]

                # Add market label dynamically
                if lead_market == "DFW":
                    labels_to_apply.append("DFW")
                elif lead_market == "PHX":
                    labels_to_apply.append("PHX")
                # elif lead_market == "PDX":
                #     labels_to_apply.append("PDX")  # optional if you want it

                label_ids_for_sent = get_label_ids_by_name(service, labels_to_apply)

                service.users().messages().modify(
                    userId='me',
                    id=sent_message_id,
                    body={
                        "addLabelIds": list(label_ids_for_sent.values())
                    }
                ).execute()

        except Exception as e:
            logging.error(f"Failed to send/label email to {receiver_email}: {e}")

    # ---- Hand quotes to GoHighLevel ----
    # After the emails, and never raises: a GHL problem cannot change how
    # leads are emailed or labelled. Off unless GHL_SYNC is set in .env.
    ghl_sync.sync_quotes(ghl_quotes, on_sent=mark_lead_texted)

    # ---- Review drafts for out-of-area leads (nothing is sent) ----
    for r_market, r_msg, r_details in review_leads:
        review_drafts.create(service, r_market, r_msg, r_details, batch_get_quotes)

    # ---- Remove Label After Processing ----
    # Emailed leads, out-of-zone leads and leads missing house details all
    # leave the queue; only the label they land on differs. Anything still carrying Automations after this
    # failed unexpectedly and gets retried on the next run.
    relabel_messages(service, processed_message_ids, "AutomatedEmailSent")
    relabel_messages(service, skipped_message_ids, "AutomationSkipped")

    logging.info(
        "Automation run complete. %d emailed, %d skipped (out of zone or missing house details).",
        len(processed_message_ids), len(skipped_message_ids)
    )

    # Nothing sweeps the Automations queue here on purpose. The loop above
    # already unlabels every message that actually processed, so anything still
    # carrying the label failed and should be retried on the next run. A blanket
    # sweep used to run at this point and discarded those leads permanently --
    # a single malformed lead could take a whole batch down with it, unlogged
    # and unrecoverable.


def parse_email_details(text, mark, ignore_zone=False):
    import re

    # Normalize HTML breaks and spacing
    cleaned = text.replace("&nbsp;", " ")
    cleaned = cleaned.replace("<br>", "\n")

    # ------------------------
    # Name + Service
    # ------------------------
    # Handles both the old "Last, First wants <type> cleaning" form (comma) and
    # the new "First Last wants <type> cleaning" form (no comma). Name chars are
    # restricted to a single line so it can't bleed into earlier lines.
    name_type_match = re.search(
        r"([A-Za-z][\w \t,.'()-]*?)\s+wants\s+([\w \t-]+?)\s+cleaning",
        cleaned,
        re.IGNORECASE
    )

    if name_type_match:
        name = name_type_match.group(1).strip()
        service_type = name_type_match.group(2).strip()
    else:
        name = None
        service_type = None

    # ------------------------
    # Phone
    # ------------------------
    phone_match = re.search(r'Phone:\s*([\d\s\-x]+)', cleaned)
    phone = phone_match.group(1).strip() if phone_match else None

    # ------------------------
    # Email
    # ------------------------
    email_match = re.search(r'email:\s*([\w\.-]+@[\w\.-]+)', cleaned, re.IGNORECASE)
    email = email_match.group(1) if email_match else None

    # ------------------------
    # SQFT / Beds / Baths
    # ------------------------
    # Colon is optional: the new form renders e.g. "Bath 5" without a colon.
    sqft_match = re.search(r'SQFT\s*:?\s*(\d+)', cleaned, re.IGNORECASE)
    sqft = sqft_match.group(1) if sqft_match else None

    bed_match = re.search(r'Bed\s*:?\s*(\d+)', cleaned, re.IGNORECASE)
    bed = bed_match.group(1) if bed_match else None

    bath_match = re.search(r'Bath\s*:?\s*([\d\.]+)', cleaned, re.IGNORECASE)
    bath = bath_match.group(1) if bath_match else None

    # ------------------------
    # ZIP (always extract separately)
    # ------------------------
    zip_match = re.search(r'\b(\d{5})\b', cleaned)
    zip_code = zip_match.group(1) if zip_match else None

    # ------------------------
    # Address extraction
    # ------------------------
    address = None

    address_block = re.search(r'Address:\s*(.+)', cleaned)
    if address_block:
        possible = address_block.group(1).strip()

        # Remove line breaks
        possible = possible.split("\n")[0].strip()

        if possible.lower() != "undefined":
            address = possible

    # Fallback: if no usable street address, use ZIP
    if not address and zip_code:
        address = zip_code

    # Final safety check
    if not address:
        print("WARNING: No valid address found.")
        return name, service_type, email, sqft, bed, bath, None, phone, None, None

    # ------------------------
    # UTM Extraction
    # ------------------------
    # Pull the campaign code and the source code separately. The "NEW LEAD"
    # form lists them as "CAMPAIGN :" and "SOURCE :", and its newer version as
    # "UTM CAMPAIGN:" and "UTM SOURCE:". Keys are matched only at
    # the start of a line so e.g. CAMPAIGN can't match inside "UTM2CampaignID";
    # colon and surrounding spaces are optional. Legacy UTM keys are kept as a
    # fallback so any straggler old-form emails still populate something.
    def find_utm(*keys):
        for key in keys:
            match = re.search(
                rf'^[ \t]*{re.escape(key)}[ \t]*:?[ \t]*([^\s:][^\r\n<]*)',
                cleaned,
                re.IGNORECASE | re.MULTILINE
            )
            if match:
                value = match.group(1).strip()
                if value:
                    return value
        return None

    campaign_value = find_utm('CAMPAIGN', 'UTM CAMPAIGN', 'UTM2CampaignID', 'UTM4contentAdID')
    source_value = find_utm('SOURCE', 'UTM SOURCE', 'UTM1source', 'UTMreferrerURL')


    # Get zone safely
    zone = get_zone(address, mark)
    if not zone or zone[0] in ("NA", "", None):
        if ignore_zone:  # the details anyway, for a review draft
            return name, service_type, email, sqft, bed, bath, None, phone, campaign_value, source_value
        logging.debug(f"Skipping lead outside service zone: {name}")
        print(zone)
        return

    return name, service_type, email, sqft, bed, bath, zone, phone, campaign_value, source_value


def get_cleaned_body(body):
    # Split the body by lines
    lines = body.splitlines()

    # Find the line where the actual content starts (skipping unwanted headers like image links)
    start_index = 0
    for i, line in enumerate(lines):
        if "Forwarded message" in line or "Jia, Bo wants" in line:
            start_index = i + 1
            break

    # Join the lines starting from the content we want
    cleaned_body = "\n".join(lines[start_index:]).strip()
    return cleaned_body


def get_label_id(service, label_name):
    try:
        # Fetch all labels
        results = service.users().labels().list(userId='me').execute()
        labels = results.get('labels', [])

        # Search for the label with the matching name
        for label in labels:
            if label['name'].lower() == label_name.lower():
                return label['id']
        return None
    except Exception as e:
        logging.error(f"An error occurred while fetching labels: {e}")
        return None


# if __name__ == '__main__':
#     app.run(debug=True, port=5200)


from warmup import preload_all

if __name__ == "__main__":
    try:
        preload_all()
        run_automation()
    except Exception as e:
        health_alert.record_failure(e)
        raise
    health_alert.record_success()
