"""
Offline tests for PHX booking links in quote emails. Jobber and the booking
site are faked; nothing is sent anywhere.

    venv\\Scripts\\python.exe -m unittest discover tests -v
"""
import base64
import email
import os
import sys
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import booking  # noqa: E402

ENV = {"BOOKING_INVITE_SECRET": "s3cret", "JOBBER_CLIENT_ID": "cid", "JOBBER_CLIENT_SECRET": "csec",
       "JOBBER_REFRESH_TOKEN": "rt", "BOOKING_MARKETS": "PHX", "BOOKING_WAIT_MINUTES": "10"}
LINK = "https://cleanaffinitybooking.com/?invite=abc.def"


def gid(n):
    return base64.b64encode(f"gid://Jobber/Client/{n}".encode()).decode()


class FakeServices:
    """Jobber (token + GraphQL) and the booking site's invite endpoint."""

    def __init__(self):
        self.clients = []         # Jobber client nodes
        self.calls = []
        self.jobber_down = False
        self.invite_down = False
        self.refuse_prefill = False

    def add_client(self, number, *emails, created="2026-11-19T10:00:00Z"):
        self.clients.append({"id": gid(number), "createdAt": created,
                             "emails": [{"address": e} for e in emails]})

    def __call__(self, url, timeout=None, headers=None, data=None, json=None):
        self.calls.append((url, headers, data, json))
        resp = mock.Mock(status_code=200)
        if url == booking.TOKEN_URL:
            assert data["grant_type"] == "refresh_token" and data["refresh_token"] == "rt"
            resp.json.return_value = {"access_token": "at", "refresh_token": "rt"}
        elif url == booking.GRAPHQL_URL:
            assert headers["Authorization"] == "Bearer at"
            if self.jobber_down:
                resp.status_code, resp.text = 503, "unavailable"
            term = json["variables"]["t"].lower()
            hits = [c for c in self.clients
                    if any(term.split("@")[0] in e["address"].lower() for e in c["emails"])]
            resp.json.return_value = {"data": {"clients": {"nodes": hits}}}
        elif url == booking.INVITE_URL:
            assert headers["Authorization"] == "Bearer s3cret"
            if self.invite_down:
                resp.status_code, resp.text = 500, "boom"
            if self.refuse_prefill and "prefill" in json and self.refuse_prefill(json["prefill"]):
                resp.status_code, resp.text = 400, '{"error":"Enter valid booking prefill details."}'
            resp.json.return_value = {"bookingUrl": f"{LINK}&c={json['clientId']}", "expiresInDays": 7}
        else:
            raise AssertionError(url)
        return resp

    def invites(self):
        return [c[3] for c in self.calls if c[0] == booking.INVITE_URL]


class Base(unittest.TestCase):
    def setUp(self):
        booking.reset()
        booking._token.update(value=None, expires=0)
        self.svc = FakeServices()
        self.now = 1_800_000_000.0
        self.patches = [mock.patch.dict(os.environ, ENV),
                        mock.patch.object(booking.requests, "post", self.svc)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        booking.reset()

    def prepare(self, email="ann@example.com", market="PHX", minutes_old=1):
        return booking.prepare(email, market, received=self.now - minutes_old * 60, now=self.now)


class Prepare(Base):
    def test_found_client_gets_a_link_for_its_id_and_email(self):
        self.svc.add_client(154959839, "Ann@Example.com")
        self.assertEqual(self.prepare(), "ready")
        self.assertEqual(self.svc.invites(), [{"clientId": "154959839", "email": "ann@example.com", "short": True}])
        self.assertEqual(booking.link_for("ANN@example.com"), LINK + "&c=154959839")
        self.assertEqual(booking.placeholder("ann@example.com"), booking.MARKER)

    def test_other_markets_never_look_anything_up(self):
        for market in ("PDX", "DFW"):
            self.assertEqual(self.prepare(market=market), "none")
        self.assertEqual(self.svc.calls, [])
        self.assertEqual(booking.placeholder("ann@example.com"), "")

    def test_no_client_yet_waits_then_sends_without(self):
        self.assertEqual(self.prepare(minutes_old=2), "wait")
        self.assertEqual(self.prepare(minutes_old=9), "wait")
        self.assertEqual(self.prepare(minutes_old=11), "none")
        self.assertEqual(self.svc.invites(), [])
        self.assertEqual(booking.placeholder("ann@example.com"), "")

    def test_client_appearing_during_the_wait_gets_the_link(self):
        self.assertEqual(self.prepare(minutes_old=1), "wait")
        self.svc.add_client(42, "ann@example.com")
        self.assertEqual(self.prepare(minutes_old=2), "ready")

    def test_only_an_exact_email_match_counts(self):
        self.svc.add_client(1, "ann@example.org")      # fuzzy search hit, different address
        self.assertEqual(self.prepare(minutes_old=30), "none")
        self.assertEqual(self.svc.invites(), [])

    def test_newest_client_wins_when_there_are_several(self):
        self.svc.add_client(1, "ann@example.com", created="2025-01-01T00:00:00Z")
        self.svc.add_client(2, "ann@example.com", created="2026-11-19T00:00:00Z")
        self.prepare()
        self.assertEqual(self.svc.invites()[0]["clientId"], "2")

    def test_jobber_down_waits_then_sends_without(self):
        self.svc.add_client(1, "ann@example.com")
        self.svc.jobber_down = True
        self.assertEqual(self.prepare(minutes_old=1), "wait")
        self.assertEqual(self.prepare(minutes_old=15), "none")

    def test_booking_site_down_waits_then_sends_without(self):
        self.svc.add_client(1, "ann@example.com")
        self.svc.invite_down = True
        self.assertEqual(self.prepare(minutes_old=1), "wait")
        self.assertEqual(self.prepare(minutes_old=15), "none")

    def test_old_lead_from_the_daytime_backlog_is_looked_up_once(self):
        self.svc.add_client(1, "ann@example.com")
        self.assertEqual(self.prepare(minutes_old=8 * 60), "ready")

    def test_not_configured_sends_without_and_calls_nothing(self):
        with mock.patch.dict(os.environ, {"JOBBER_REFRESH_TOKEN": ""}):
            self.assertEqual(self.prepare(), "none")
        self.assertEqual(self.svc.calls, [])

    def test_one_decision_per_lead_per_run(self):
        self.svc.add_client(1, "ann@example.com")
        self.prepare()
        self.prepare()
        self.assertEqual(len(self.svc.invites()), 1)

    def test_token_is_reused_within_the_hour(self):
        self.svc.add_client(1, "a@example.com")
        self.svc.add_client(2, "b@example.com")
        self.prepare("a@example.com")
        self.prepare("b@example.com")
        self.assertEqual(sum(1 for c in self.svc.calls if c[0] == booking.TOKEN_URL), 1)


class Prefill(Base):
    """The booking page opens with the lead's details already filled in."""

    def test_full_lead(self):
        self.assertEqual(booking.prefill_for({
            "name": "Ann  Lee", "phone": "480-555-0123", "sqft": "1,800",
            "beds": "3", "baths": "2.5", "service": "BIWEEKLY"}), {
            "name": "Ann Lee", "phone": "+14805550123",
            "home": {"sqft": 1800, "bedrooms": 3, "bathrooms": 2.5,
                     "service": "initial", "frequency": "biweekly"}})

    def test_one_time_and_move_have_no_frequency(self):
        self.assertEqual(booking.prefill_for({"service": "ONETIME"}),
                         {"home": {"service": "one-time"}})
        self.assertEqual(booking.prefill_for({"service": "MOVE"}),
                         {"home": {"service": "moving"}})

    def test_refused_home_size_keeps_the_rest_of_the_prefill(self):
        # The booking site refuses e.g. 31 bedrooms; name, phone and service survive.
        self.svc.add_client(154959839, "ann@example.com")
        self.svc.refuse_prefill = lambda p: (p.get("home") or {}).get("bedrooms", 0) > 20
        status = booking.prepare("ann@example.com", "PHX", time.time(), lead={
            "name": "Bob Builder", "phone": "4805550123", "sqft": 300, "beds": 31,
            "baths": 2, "service": "BIWEEKLY"})
        self.assertEqual(status, "ready")
        self.assertEqual([i.get("prefill") for i in self.svc.invites()][1], {
            "name": "Bob Builder", "phone": "+14805550123", "flow": "address-first",
            "home": {"service": "initial", "frequency": "biweekly"}})

    def test_refused_prefill_still_gets_a_link(self):
        self.svc.add_client(154959839, "ann@example.com")
        self.svc.refuse_prefill = lambda p: True
        status = booking.prepare("ann@example.com", "PHX", time.time(),
                                 lead={"sqft": 1500, "service": "WEEKLY"})
        self.assertEqual(status, "ready")
        self.assertEqual(len(self.svc.invites()), 3)
        self.assertNotIn("prefill", self.svc.invites()[2])

    def test_whole_bathrooms_are_whole_numbers(self):
        home = booking.prefill_for({"baths": "2.0"})["home"]
        self.assertEqual(home, {"bathrooms": 2})
        self.assertIsInstance(home["bathrooms"], int)

    def test_missing_or_unreadable_parts_are_left_out(self):
        self.assertEqual(booking.prefill_for({
            "name": " ", "phone": "12", "sqft": "big", "beds": None,
            "baths": "0", "service": "SOMETHING"}), {})
        self.assertEqual(booking.prefill_for(None), {})

    def test_invite_sends_the_prefill(self):
        self.svc.add_client(154959839, "ann@example.com")
        booking.prepare("ann@example.com", "PHX", time.time(),
                        lead={"name": "Ann Lee", "sqft": 1500, "service": "WEEKLY"})
        self.assertEqual(self.svc.invites()[0]["prefill"], {
            "name": "Ann Lee", "flow": "address-first",
            "home": {"sqft": 1500, "service": "initial", "frequency": "weekly"}})


def phx(day, hour, minute=0):
    """Epoch seconds for 2026-11-<day> hour:minute Phoenix time (UTC-7, no DST)."""
    from datetime import datetime, timezone, timedelta
    return datetime(2026, 11, day, hour, minute, tzinfo=timezone(timedelta(hours=-7))).timestamp()


class TextLink(Base):
    """After-hours PHX leads also get their booking link by text."""
    # Nov 30 2026 is a Monday; Nov 28 is a Saturday.

    def test_every_lead_gets_the_link_by_default(self):
        self.assertTrue(booking.after_hours("PHX", phx(30, 10)))
        self.assertTrue(booking.after_hours("PHX", None))

    @mock.patch.dict(os.environ, {"BOOKING_STAFF_HOURS": "8-18"})
    def test_after_hours(self):
        self.assertFalse(booking.after_hours("PHX", phx(30, 8)))
        self.assertFalse(booking.after_hours("PHX", phx(30, 17, 59)))
        self.assertTrue(booking.after_hours("PHX", phx(30, 18)))
        self.assertTrue(booking.after_hours("PHX", phx(30, 7, 59)))
        self.assertTrue(booking.after_hours("PHX", phx(28, 12)))   # Saturday
        self.assertFalse(booking.after_hours("PHX", None))         # unknown: normal text

    def build(self, received, booking_tab=lambda k, m, t: "Hi {name}! Book: {booking_link}"):
        import add_to_spreadsheet as ats
        self.svc.add_client(1, "ann@example.com")
        booking.prepare("ann@example.com", "PHX", received, now=received + 60)
        with mock.patch.object(ats, "get_text_script", lambda k, m, t: "Hi {name}! Reply to book."), \
                mock.patch.object(ats, "get_booking_text_script", booking_tab):
            return ats.build_text("PHX", "weekly", {"name": "Ann", "booking_link": booking.MARKER},
                                  email="ann@example.com")

    def test_evening_lead_gets_the_link_text(self):
        self.assertEqual(self.build(phx(30, 19)), (f"Hi Ann! Book: {LINK}&c=1", None))

    def test_weekend_lead_gets_the_link_text(self):
        self.assertEqual(self.build(phx(28, 11)), (f"Hi Ann! Book: {LINK}&c=1", None))

    @mock.patch.dict(os.environ, {"BOOKING_STAFF_HOURS": "8-18"})
    def test_business_hours_lead_gets_the_normal_text(self):
        self.assertEqual(self.build(phx(30, 10)), ("Hi Ann! Reply to book.", None))

    def test_missing_or_blank_link_wording_falls_back_to_the_normal_text(self):
        def missing(k, m, t):
            raise ValueError("no tab")
        self.assertEqual(self.build(phx(30, 19), missing), ("Hi Ann! Reply to book.", None))
        booking.reset()
        self.assertEqual(self.build(phx(30, 19), lambda k, m, t: "  "), ("Hi Ann! Reply to book.", None))

    def test_no_link_means_the_normal_text(self):
        import add_to_spreadsheet as ats
        with mock.patch.object(ats, "get_text_script", lambda k, m, t: "Hi {name}! Reply to book."):
            self.assertEqual(ats.build_text("PHX", "weekly", {"name": "Ann"}, email="bob@example.com"),
                             ("Hi Ann! Reply to book.", None))


class Rendering(Base):
    def test_marker_becomes_a_left_aligned_link_and_plain_text_gets_the_url(self):
        import add_to_spreadsheet as ats
        self.svc.add_client(1, "ann@example.com")
        self.prepare()
        text = f"Hi Ann!\nPick a time:\n{booking.MARKER}\nThanks"
        out = booking.render_html(ats.convert_text_to_html(text), "ann@example.com")
        self.assertIn(f'href="{LINK}&amp;c=1"', out)
        self.assertIn("Click Here to Book</a></p>", out)
        self.assertNotIn(booking.MARKER, out)
        self.assertNotIn("<table", out)
        self.assertEqual(booking.render_text(text, "ann@example.com"),
                         f"Hi Ann!\nPick a time:\nClick Here to Book: {LINK}&c=1\nThanks")

    def test_no_link_leaves_no_trace(self):
        text = f"Hi\n{booking.MARKER}\nBye"
        self.assertNotIn(booking.MARKER, booking.render_html(text, "x@example.com"))
        self.assertEqual(booking.render_text(text, "x@example.com"), "Hi\n\nBye")


class Scripts(Base):
    """{booking_link} in the scripts sheet."""

    def setUp(self):
        super().setUp()
        import add_to_spreadsheet as ats
        self.ats = ats
        pricing = {"initial": 250, "ot": 300, "move": 400, "weekly": 120, "biweekly": 140, "monthly": 170}
        self.calc = lambda market, email: ats.autocalc(1500, 3, 2, 3, "Ann", "Lee", "Joel", "Phoenix",
                                                       market, pricing, email=email)
        self.script = mock.patch.object(ats, "get_email_script",
                                        lambda k, m, t: "Hi {name}, ${initial}.\n{booking_link}\nThanks")
        self.title = mock.patch.object(ats, "get_title", lambda k, m, t: "Quote {sqft}")
        self.script.start()
        self.title.start()

    def tearDown(self):
        self.script.stop()
        self.title.stop()
        super().tearDown()

    def test_placeholder_never_breaks_an_email(self):
        for market in ("PDX", "DFW", "PHX"):  # no link: blank, no KeyError
            _, body, _, _ = self.calc(market, "ann@example.com")
            self.assertEqual(body, "Hi Ann, $250.\n\nThanks")

    def test_phx_lead_with_a_link_gets_the_marker(self):
        self.svc.add_client(1, "ann@example.com")
        self.prepare()
        _, body, _, _ = self.calc("PHX", "ann@example.com")
        self.assertEqual(body, f"Hi Ann, $250.\n{booking.MARKER}\nThanks")

    def test_booking_link_in_a_text_script_holds_the_text(self):
        with mock.patch.object(self.ats, "get_text_script", lambda k, m, t: "Book: {booking_link}"):
            _, _, fill, meta = self.calc("PHX", "ann@example.com")
            text, problem = self.ats.build_text("PHX", meta["send_type"], fill)
        self.assertIsNone(text)
        self.assertIn("unknown placeholder {booking_link}", problem)

    def test_sent_email_carries_the_link(self):
        self.svc.add_client(1, "ann@example.com")
        self.prepare()
        service = mock.MagicMock()
        self.ats.create_draft(service, "Clean Affinity", "me@example.com", "Quote",
                              f"Hi Ann\n{booking.MARKER}\nThanks", "ann@example.com", "PHX")
        raw = service.users().drafts().create.call_args.kwargs["body"]["message"]["raw"]
        msg = email.message_from_bytes(base64.urlsafe_b64decode(raw))
        parts = {p.get_content_type(): p.get_payload(decode=True).decode() for p in msg.walk()
                 if not p.is_multipart()}
        self.assertIn(f'href="{LINK}&amp;c=1"', parts["text/html"])
        self.assertIn(f"Click Here to Book: {LINK}&c=1", parts["text/plain"])
        self.assertNotIn(booking.MARKER, parts["text/html"] + parts["text/plain"])


class EmailRun(Base):
    """A PHX lead waiting for its Jobber client stays queued; nothing is emailed yet."""

    def run_with(self, minutes_old, pdx_msgs=()):
        import autoemailing as ae
        msgs = [{"id": "m0", "body": "x", "received": time.time() - minutes_old * 60}]
        lead = ("Lee, Ann", "weekly", "ann@example.com", "1500", "3", "2",
                ("1", "Phoenix"), "4805551234", "", "")
        seen = {}
        with mock.patch.object(ae, "authenticate_gmail", return_value=mock.MagicMock()), \
                mock.patch.object(ae, "build", return_value=mock.MagicMock()), \
                mock.patch.object(ae, "get_label_ids_by_name",
                                  return_value={"Automations": "L1", "DFW": "L2", "PHX": "L3"}), \
                mock.patch.object(ae, "fetch_emails", return_value=(list(pdx_msgs), [], msgs)), \
                mock.patch.object(ae, "get_cleaned_body", side_effect=lambda b: b), \
                mock.patch.object(ae, "parse_email_details", return_value=lead), \
                mock.patch.object(ae, "add_to_spreadsheet", return_value=[]) as sheet, \
                mock.patch.object(ae, "relabel_messages",
                                  side_effect=lambda svc, ids, label: seen.setdefault(label, []).extend(ids)), \
                mock.patch.object(ae.ghl_sync, "sync_quotes"):
            ae.run_automation()
        return seen, sheet.call_args[0][0]

    def test_waiting_lead_keeps_its_queue_label(self):
        seen, sheet_leads = self.run_with(minutes_old=2)
        self.assertEqual(sheet_leads, [])
        self.assertEqual(seen.get("AutomatedEmailSent", []), [])

    def test_after_the_wait_it_is_emailed_anyway(self):
        seen, sheet_leads = self.run_with(minutes_old=12)
        self.assertEqual(len(sheet_leads), 1)
        self.assertEqual(seen["AutomatedEmailSent"], ["m0"])

    def test_with_a_link_it_goes_straight_out(self):
        self.svc.add_client(1, "ann@example.com")
        seen, sheet_leads = self.run_with(minutes_old=1)
        self.assertEqual(seen["AutomatedEmailSent"], ["m0"])
        self.assertEqual(booking.link_for("ann@example.com"), LINK + "&c=1")


    def test_the_run_prefills_the_booking_page_from_the_lead(self):
        self.svc.add_client(1, "ann@example.com")
        self.run_with(minutes_old=1)
        self.assertEqual(self.svc.invites()[0]["prefill"], {
            "name": "Ann Lee", "phone": "+14805551234", "flow": "address-first",
            "home": {"sqft": 1500, "bedrooms": 3, "bathrooms": 2,
                     "service": "initial", "frequency": "weekly"}})

    def test_phx_only_run_leaves_other_markets_queued(self):
        self.svc.add_client(1, "ann@example.com")
        pdx = [{"id": "p0", "body": "x", "received": time.time()}]
        with mock.patch.dict(os.environ, {"EMAIL_MARKETS": "PHX"}):
            seen, sheet_leads = self.run_with(minutes_old=1, pdx_msgs=pdx)
        self.assertEqual(seen["AutomatedEmailSent"], ["m0"])  # PHX emailed
        self.assertNotIn("p0", seen.get("AutomatedEmailSent", []) + seen.get("AutomationSkipped", []))
        self.assertEqual([lead[-1] for lead in sheet_leads], ["PHX"])

    def test_full_run_by_default_emails_every_market(self):
        self.svc.add_client(1, "ann@example.com")
        pdx = [{"id": "p0", "body": "x", "received": time.time()}]
        with mock.patch.dict(os.environ, {"EMAIL_MARKETS": ""}):
            seen, _ = self.run_with(minutes_old=1, pdx_msgs=pdx)
        self.assertEqual(sorted(seen["AutomatedEmailSent"]), ["m0", "p0"])


if __name__ == "__main__":
    unittest.main()
