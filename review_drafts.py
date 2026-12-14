"""
Review drafts for PHX leads outside the service area.

Those leads get no automatic email or text (they're labelled
AutomationSkipped). Instead, a draft reply is added to the lead's form email in
Gmail holding the quote email and the quote text, written exactly as they would
have gone out (booking link included), so someone can review them and send
them by hand. Nothing is sent to the customer.

Optional .env: REVIEW_DRAFT_MARKETS (default PHX; blank turns it off).
"""

import base64
import html
import logging
import os
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import booking
from add_to_spreadsheet import (autocalc, build_text, convert_text_to_html,
                                normalize_service_type, split_name)

SCRIPTS = ["ONETIME", "MOVE", "WEEKLY", "BIWEEKLY", "MONTHLY"]  # = revise_list's order
USERNAME = "Joel"  # as in revise_list


def markets():
    return {m.strip().upper() for m in os.getenv("REVIEW_DRAFT_MARKETS", "PHX").split(",")
            if m.strip()}


def _number(value):
    return float(str(value).replace(",", "").strip())


def build_review(market, details, get_quotes):
    """
    The quote email and text for an out-of-area lead, as they'd have been sent.
    details: parse_email_details' tuple. get_quotes: quoting.batch_get_quotes.
    Returns (subject, email_body_with_marker, text_or_reason, email).
    """
    name, service_type, email, sqft, bed, bath = details[:6]
    last, first = split_name(name or "")
    stype = normalize_service_type(service_type or "") or "ONETIME"
    sqft_n, bed_n, bath_n = int(_number(sqft)), int(_number(bed)), _number(bath)
    pricing = get_quotes(market, [{"sqft": sqft_n, "beds": bed_n, "baths": bath_n}])[0]["output"]
    title, body, fill, meta = autocalc(sqft_n, bed_n, bath_n, SCRIPTS.index(stype), first, last,
                                       USERNAME, "", market, pricing, email=email)
    text, problem = build_text(market, meta["send_type"], fill, email=email)
    return title, body, (text if text else f"(no text: {problem})"), email


def draft_message(market, msg, title, body, text, email):
    """The draft reply (raw MIME) holding both scripts, in the form email's thread."""
    email_html = booking.render_html(convert_text_to_html(body), email)
    email_plain = booking.render_text(body, email)
    note = (f"Outside the {market} service area, so nothing was sent automatically. "
            f"Review, then send by hand to {email}.")
    html_part = (
        f'<p style="color:#666;"><i>{html.escape(note)}</i></p>'
        f'<p><b>Email script:</b><br>Subject: {html.escape(title)}</p>'
        f'<div style="border-left:3px solid #ccc;padding-left:10px;">{email_html}</div>'
        f'<p><b>Text script:</b></p>'
        f'<div style="border-left:3px solid #ccc;padding-left:10px;">'
        f'{convert_text_to_html(text)}</div>'
    )
    plain = (f"{note}\n\nEmail script:\nSubject: {title}\n\n{email_plain}\n\n"
             f"Text script:\n\n{text}\n")
    message = MIMEMultipart("alternative")
    message.attach(MIMEText(plain, "plain"))
    message.attach(MIMEText(html_part, "html"))
    subject = msg.get("subject") or ""
    message["subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    if msg.get("message_id"):
        message["In-Reply-To"] = msg["message_id"]
        message["References"] = msg["message_id"]
    # No "To": this is for the team. Sending it as-is would reach nobody.
    return base64.urlsafe_b64encode(message.as_bytes()).decode()


def create(service, market, msg, details, get_quotes):
    """Add the review draft to the lead's thread. Returns True if it was made. Never raises."""
    email = details[2] if len(details) > 2 else None
    try:
        title, body, text, email = build_review(market, details, get_quotes)
        raw = draft_message(market, msg, title, body, text, email)
        draft = {"message": {"raw": raw}}
        if msg.get("threadId"):
            draft["message"]["threadId"] = msg["threadId"]
        service.users().drafts().create(userId="me", body=draft).execute()
        logging.info("Review draft added for out-of-area %s lead %s", market, email)
        return True
    except Exception as e:
        logging.error("Could not make the review draft for out-of-area %s lead %s: %s",
                      market, email, e)
        return False
