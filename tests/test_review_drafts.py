"""Out-of-area PHX leads: a draft reply holding the quote email and text, nothing sent."""

import base64
import email
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import booking  # noqa: E402
from tests.test_booking import Base, LINK  # noqa: E402

DETAILS = ("Lee, Ann", "weekly", "ann@example.com", "1500", "3", "2", None,
           "4805551234", "", "")
PRICING = {"initial": 250, "ot": 300, "move": 400, "weekly": 120, "biweekly": 140, "monthly": 170}
MSG = {"id": "m0", "body": "x", "subject": "NEW LEAD - PHX Ann Lee weekly",
       "threadId": "t0", "message_id": "<lead@mail>"}


def fake_quotes(market, quotes):
    return [{"output": PRICING} for _ in quotes]


def parts_of(raw):
    msg = email.message_from_bytes(base64.urlsafe_b64decode(raw))
    return msg, {p.get_content_type(): p.get_payload(decode=True).decode()
                 for p in msg.walk() if not p.is_multipart()}


class Draft(Base):
    def setUp(self):
        super().setUp()
        import add_to_spreadsheet as ats
        for name, value in (("get_email_script", lambda k, m, t: "Hi {name}, ${recurring}.\n{booking_link}\nBest"),
                            ("get_title", lambda k, m, t: "{name_section}Weekly {sqft} sqft"),
                            ("get_text_script", lambda k, m, t: "Hi {name}! Reply to book."),
                            ("get_booking_text_script", lambda k, m, t: "Hi {name}! Book: {booking_link}")):
            p = mock.patch.object(ats, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.svc.add_client(1, "ann@example.com")
        self.prepare("ann@example.com")

    def make(self):
        import review_drafts
        service = mock.MagicMock()
        self.assertTrue(review_drafts.create(service, "PHX", MSG, DETAILS, fake_quotes))
        body = service.users().drafts().create.call_args.kwargs["body"]
        return body, *parts_of(body["message"]["raw"])

    def test_draft_holds_both_scripts_with_the_link(self):
        _, msg, parts = self.make()
        html_part, text_part = parts["text/html"], parts["text/plain"]
        self.assertIn("Email script:", html_part)
        self.assertIn("Subject: Lee, Ann - Weekly 1500 sqft", html_part)
        self.assertIn("Hi Ann, $120.", html_part)
        self.assertIn(f'href="{LINK}&amp;c=1"', html_part)          # Click Here to Book
        self.assertIn("Text script:", html_part)
        self.assertIn(f"Hi Ann! Book: {LINK}&amp;c=1", html_part)   # the text, link and all
        self.assertIn(f"Click Here to Book: {LINK}&c=1", text_part)
        self.assertNotIn(booking.MARKER, html_part + text_part)

    def test_draft_is_a_reply_in_the_lead_thread_to_nobody(self):
        body, msg, _ = self.make()
        self.assertEqual(body["message"]["threadId"], "t0")
        self.assertEqual(msg["In-Reply-To"], "<lead@mail>")
        self.assertEqual(msg["Subject"], "Re: NEW LEAD - PHX Ann Lee weekly")
        self.assertIsNone(msg["To"])

    def test_a_failure_is_logged_not_raised(self):
        import review_drafts
        def broken(market, quotes):
            raise RuntimeError("sheets down")
        self.assertFalse(review_drafts.create(mock.MagicMock(), "PHX", MSG, DETAILS, broken))


class Run(Base):
    """In the email run: out-of-area PHX leads get a draft, are skipped, and get no email."""

    def run_out_of_area(self, minutes_old, market_lists=None):
        import autoemailing as ae
        msg = dict(MSG, received=time.time() - minutes_old * 60)
        parse = lambda body, market, ignore_zone=False: DETAILS if ignore_zone else None
        seen = {}
        with mock.patch.object(ae, "authenticate_gmail", return_value=mock.MagicMock()), \
                mock.patch.object(ae, "build", return_value=mock.MagicMock()), \
                mock.patch.object(ae, "get_label_ids_by_name",
                                  return_value={"Automations": "L1", "DFW": "L2", "PHX": "L3"}), \
                mock.patch.object(ae, "fetch_emails", return_value=market_lists or ([], [], [msg])), \
                mock.patch.object(ae, "get_cleaned_body", side_effect=lambda b: b), \
                mock.patch.object(ae, "parse_email_details", side_effect=parse), \
                mock.patch.object(ae, "add_to_spreadsheet", return_value=[]) as sheet, \
                mock.patch.object(ae.review_drafts, "create") as create, \
                mock.patch.object(ae, "relabel_messages",
                                  side_effect=lambda svc, ids, label: seen.setdefault(label, []).extend(ids)), \
                mock.patch.object(ae.ghl_sync, "sync_quotes"):
            ae.run_automation()
        return seen, create, sheet.call_args[0][0]

    def test_out_of_area_phx_lead_gets_a_review_draft_and_no_email(self):
        self.svc.add_client(1, "ann@example.com")
        seen, create, sheet_leads = self.run_out_of_area(minutes_old=1)
        self.assertEqual(create.call_count, 1)
        self.assertEqual(create.call_args[0][1:4], ("PHX", dict(MSG, received=mock.ANY), DETAILS))
        self.assertEqual(seen["AutomationSkipped"], ["m0"])
        self.assertEqual(seen.get("AutomatedEmailSent", []), [])
        self.assertEqual(sheet_leads, [])
        self.assertEqual(booking.link_for("ann@example.com"), LINK + "&c=1")
        self.assertEqual(self.svc.invites()[0]["prefill"]["home"]["sqft"], 1500)

    def test_it_waits_for_the_booking_link_like_any_phx_lead(self):
        seen, create, _ = self.run_out_of_area(minutes_old=2)  # no Jobber client yet
        self.assertEqual(create.call_count, 0)
        self.assertEqual(seen.get("AutomationSkipped", []), [])  # still queued

    def test_other_markets_get_no_review_draft(self):
        msg = dict(MSG, received=time.time())
        seen, create, _ = self.run_out_of_area(0, market_lists=([msg], [], []))
        self.assertEqual(create.call_count, 0)
        self.assertEqual(seen["AutomationSkipped"], ["m0"])


if __name__ == "__main__":
    unittest.main()
