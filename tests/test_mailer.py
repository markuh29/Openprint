"""E-mails of the shop and size ranges. No mail leaves: smtplib is replaced. Skipped without Flask."""
from __future__ import annotations

import os
import re
import smtplib
import unittest
from unittest import mock

from tests import test_accounts, test_shop
from tests.test_accounts import PASSWORD
from tests.test_shop import CUSTOMER, flask


@unittest.skipIf(flask is None, "Flask nicht installiert (requirements-shop.txt)")
class MailTests(unittest.TestCase):
    setUp_shop = test_shop.ShopApiTests.setUp
    setUp_accounts = test_accounts.AccountTests.setUp
    tearDown = test_shop.ShopApiTests.tearDown
    day = staticmethod(test_shop.ShopApiTests.day)
    upload = test_shop.ShopApiTests.upload
    line = test_shop.ShopApiTests.line
    first_pickup = test_shop.ShopApiTests.first_pickup
    register = test_accounts.AccountTests.register
    checkout = test_accounts.AccountTests.checkout
    make = test_accounts.AccountTests.make

    def setUp(self):
        self.setUp_accounts()
        self.smtp = mock.MagicMock()
        for target in ("smtplib.SMTP", "smtplib.SMTP_SSL"):
            p = mock.patch(target, return_value=self.smtp)
            p.start()
            self.addCleanup(p.stop)

    def switch_on(self):
        path = self.dir / "config.toml"
        text = path.read_text(encoding="utf-8")
        for a, b in (('host = ""                  # SMTP', 'host = "mail.example.ch" # SMTP'),
                     ('user = ""', 'user = "shop"'), ('sender = ""', 'sender = "shop@example.ch"'),
                     ('shop_url = ""', 'shop_url = "https://shop.example.ch/"')):
            self.assertEqual(text.count(a), 1, a)
            text = text.replace(a, b)
        path.write_text(text, encoding="utf-8")
        p = mock.patch.dict(os.environ, {"OPENPRINT_SMTP_PASSWORD": "geheim"})
        p.start()
        self.addCleanup(p.stop)

    def deliver(self):
        """Send what is due; returns [(address, subject, text)]."""
        import shop.app
        from shop import mailer
        self.smtp.send_message.reset_mock()
        with shop.app.shop_db() as conn:
            mailer.deliver(shop.app.cfg(), conn)
        return [(c.args[2][0], c.args[0]["Subject"], c.args[0].get_content())
                for c in self.smtp.send_message.call_args_list]

    def mails(self):
        return self.app.get("/api/admin/mails").json

    @staticmethod
    def token(text, page):
        return re.search(rf"https://shop\.example\.ch/#/{page}/(\S+)", text)[1]

    def test_without_a_server_nothing_is_sent(self):
        client, _ = self.register()
        self.assertEqual(self.deliver(), [])
        d = self.mails()
        self.assertEqual((d["mode"], d["mails"][0]["status"]), ("test", "test"))
        self.assertIn("#/bestaetigen/", d["mails"][0]["body"])
        self.assertTrue(client.post("/api/account/forgot", json={"email": "mia@example.ch"}).json["test"])
        self.switch_on()
        self.assertEqual(self.deliver(), [])                     # recorded in test mode: never sent later

    def test_incomplete_settings_wait(self):
        self.switch_on()
        with mock.patch.dict(os.environ, {"OPENPRINT_SMTP_PASSWORD": ""}):
            self.register()
            self.assertEqual(self.deliver(), [])
            self.assertIn("OPENPRINT_SMTP_PASSWORD", self.mails()["problem"])
        self.assertEqual(len(self.deliver()), 1)

    def test_confirm_address(self):
        self.switch_on()
        self.app.post("/api/admin/benefits", json={"customer": {"discount_percent": 10}})
        order = self.checkout(self.flask.test_client(), [self.line(self.upload())])      # without login
        client = self.flask.test_client()
        client.post("/api/account/register", json={"name": "X", "email": CUSTOMER["email"], "password": PASSWORD})
        me = client.get("/api/account").json
        self.assertEqual((me["user"]["confirmed"], me["benefit"]), (False, None))
        self.assertEqual(client.get("/api/account/orders").json["orders"], [])
        [(to, _, text)] = self.deliver()
        self.assertEqual(to, CUSTOMER["email"].lower())
        self.assertIsNone(self.mails()["mails"][0]["body"])
        token = self.token(text, "bestaetigen")
        self.assertEqual(client.post("/api/account/confirm", json={"token": token[:-2] + "xx"}).status_code, 400)
        self.assertEqual(client.post("/api/account/confirm", json={"token": None}).status_code, 400)
        r = client.post("/api/account/confirm", json={"token": token}).json
        self.assertTrue(r["user"]["confirmed"])
        self.assertEqual(r["benefit"]["discount_percent"], 10)
        self.assertEqual([o["order_no"] for o in client.get("/api/account/orders").json["orders"]], [order["order_no"]])
        # the link is no login
        self.assertIsNone(self.flask.test_client().post("/api/account/confirm", json={"token": token}).json["user"])

    def test_forgotten_password(self):
        self.switch_on()
        client, user = self.register()
        self.deliver()
        other = self.flask.test_client()
        ask = lambda email: other.post("/api/account/forgot", json={"email": email},  # noqa: E731
                                       headers={"Host": "evil.example"})
        self.assertEqual(ask("niemand@example.ch").json, ask("Mia@example.ch").json)      # tells nothing
        [(to, _, text)] = self.deliver()
        self.assertEqual(to, user["email"])
        self.assertNotIn("evil", text)
        token = self.token(text, "passwort")
        r = other.post("/api/account/set-password", json={"token": token, "password": "ganz neues Passwort"})
        self.assertTrue(r.json["user"]["confirmed"])
        self.assertIsNone(client.get("/api/account").json["user"])                       # old logins ended
        self.assertEqual(other.post("/api/account/set-password", json={"token": token, "password": PASSWORD}).status_code, 400)
        for _ in range(5):
            ask("mia@example.ch")
        self.assertEqual(len(self.deliver()), 2)                                         # at most 3 per hour
        for _ in range(5):
            last = ask("mia@example.ch").status_code
        self.assertEqual(last, 429)

    def test_link_from_an_admin_does_not_confirm(self):
        _, user = self.register()
        link = self.app.post(f"/api/admin/users/{user['id']}/link").json["link"]
        r = self.flask.test_client().post("/api/account/set-password",
                                          json={"token": link.split("/passwort/")[1], "password": PASSWORD})
        self.assertFalse(r.json["user"]["confirmed"])

    def test_invitation(self):
        self.switch_on()
        r = self.app.post("/api/admin/users", json={"name": "Zoe", "email": "zoe@example.ch", "role": "community"}).json
        self.assertEqual((r["mailed"], r.get("link")), ("zoe@example.ch", None))
        [(_, _, text)] = self.deliver()
        r = self.flask.test_client().post("/api/account/set-password",
                                          json={"token": self.token(text, "passwort"), "password": PASSWORD})
        self.assertEqual((r.json["user"]["confirmed"], r.json["user"]["role"]), (True, "community"))

    def test_order_mails(self):
        self.switch_on()
        order = self.checkout(self.app, [self.line(self.upload(), copies=2)])
        no = order["order_no"]
        self.assertEqual(self.deliver(), [])                                             # not paid yet
        for _ in range(2):                                                               # double click
            self.app.post(f"/api/orders/{no}/pay", json={"token": order["token"], "success": True})
        [(to, subject, text)] = self.deliver()
        self.assertEqual((to, no in subject), (CUSTOMER["email"], True))
        self.assertIn("2 × 30 × 20 cm", text)
        self.assertIn(f"https://shop.example.ch/#/bestellung/{no}/{order['token']}", text)
        dates = self.app.get("/api/pickup/dates").json["dates"]
        new = {"date": dates[1]["date"], "window": dates[1]["windows"][0]}
        for _ in range(2):                                                               # the second changes nothing
            self.assertEqual(self.app.post(f"/api/admin/orders/{no}/pickup", json={"pickup": new}).status_code, 200)
        self.assertEqual([m[1] for m in self.deliver()], [f"Neuer Abholtermin: Bestellung {no}"])
        self.app.post(f"/api/admin/orders/{no}/status", json={"status": "ready"})
        self.app.post(f"/api/admin/orders/{no}/status", json={"status": "picked_up"})
        self.assertEqual([m[1] for m in self.deliver()], [f"Abholbereit: Bestellung {no}"])

    def test_server_problems(self):
        import shop.app
        self.switch_on()
        self.register()
        self.register("Leo")
        self.smtp.login.side_effect = smtplib.SMTPAuthenticationError(535, b"no")
        self.assertEqual(self.deliver(), [])
        first = self.mails()["mails"][-1]
        self.assertEqual((first["status"], "Passwort" in first["error"]), ("waiting", True))
        self.assertNotIn("geheim", str(self.mails()))
        self.assertEqual(self.app.post("/api/admin/mails/test", json={"to": "a@example.ch"}).status_code, 502)
        self.smtp.login.side_effect = None
        self.assertEqual([m[0] for m in self.deliver()], ["leo@example.ch"])             # Mia's waits a minute
        with shop.app.shop_db() as conn:
            conn.execute("UPDATE mails SET next_try=0 WHERE status='waiting'")
        self.smtp.send_message.side_effect = smtplib.SMTPRecipientsRefused({"mia@example.ch": (550, b"unknown")})
        self.deliver()
        self.assertEqual(self.mails()["mails"][-1]["status"], "failed")
        self.smtp.send_message.side_effect = None
        self.assertEqual(self.app.post(f"/api/admin/mails/{first['id']}/retry").status_code, 200)
        self.assertEqual([m[0] for m in self.deliver()], ["mia@example.ch"])
        self.assertEqual(self.deliver(), [])

    def test_unencrypted_is_refused(self):
        self.switch_on()
        self.register()
        self.smtp.starttls.side_effect = smtplib.SMTPNotSupportedError("STARTTLS extension not supported")
        self.assertEqual(self.deliver(), [])
        self.smtp.login.assert_not_called()

    # ------------------------------------------------------------ size ranges

    def test_parse_sizes(self):
        from shop import store
        self.assertEqual(store.parse_size("30x40", ""), [300, 400])
        self.assertEqual(store.parse_size(" 42 × 29,7 cm", ""), [297, 420])
        self.assertEqual(store.parse_size("a3", ""), [297, 420])
        self.assertIsNone(store.parse_size("", ""))
        for bad in ("30", "0x40", "1x40", "gross", "30x4000"):
            self.assertRaises(store.ShopError, store.parse_size, bad, "")
        self.assertRaises(store.ShopError, store.parse_range, "30x40", "20x30", "")
        self.assertTrue(store.size_in_range(400, 300, [130, 180], [300, 400]))
        self.assertFalse(store.size_in_range(200, 600, None, [300, 400]))                # panorama does not fit in
        self.assertFalse(store.size_in_range(100, 150, [130, 180], None))

    def test_free_prints_in_a_size_range(self):
        client, user = self.register()
        self.make(user, role="community")
        r = self.app.post("/api/admin/benefits", json={"community": {"free_prints": 5, "free_min_size": "13x18", "free_max_size": "20x30"}})
        self.assertEqual(r.json["benefits"]["community"]["free_max_size"], [200, 300])
        up = self.upload()
        lines = [self.line(up, width_mm=150, height_mm=100, border_mm=0), self.line(up),
                 self.line(up, width_mm=400, height_mm=300)]
        q = client.post("/api/quote", json={"lines": lines}).json
        self.assertEqual((q["free_prints"], q["discount_cents"]), (1, q["lines"][1]["unit_cents"]))
        r = self.app.post("/api/admin/benefits", json={"community": {"free_min_size": "A3", "free_max_size": "A4"}})
        self.assertEqual(r.status_code, 400)

    def test_paper_with_a_size_range(self):
        pid = "canon-pro-luster"
        def save(**change):
            papers = self.app.get("/api/admin/papers").json["papers"]
            data = [{k: p[k] for k in ("id", "name", "use", "prices", "description")} | (change if p["id"] == pid else {})
                    for p in papers]
            return self.app.post("/api/admin/papers", json={"papers": data})
        self.assertEqual(save(min_size="13x18", max_size="A3").status_code, 200)
        shop = lambda: self.app.get("/api/config").json  # noqa: E731
        paper = next(p for p in shop()["papers"] if p["id"] == pid)
        self.assertEqual([shop()["sizes"][n] for n in paper["sizes"]], [[130, 180], [150, 200], [200, 300]])
        self.assertEqual(paper["from_cents"], min(paper["prices"][n] for n in paper["sizes"]))
        up = self.upload((4500, 3000))
        ok = lambda **kw: self.app.post("/api/quote", json={"lines": [self.line(up, border_mm=0, **kw)]}).json["lines"][0]  # noqa: E731
        self.assertTrue(ok()["ok"])
        self.assertTrue(ok(width_mm=333, height_mm=250)["ok"])                           # any size in between
        self.assertIn("nur von 13 × 18 cm bis", ok(width_mm=150, height_mm=100)["error"])
        self.assertFalse(ok(width_mm=400, height_mm=300)["ok"])
        self.assertEqual(save().status_code, 200)                                        # not sent: kept
        self.assertFalse(ok(width_mm=400, height_mm=300)["ok"])
        self.assertEqual(save(min_size="70x100", max_size="").status_code, 400)          # nothing left to order
        self.assertEqual(save(min_size="", max_size="").status_code, 200)
        self.assertTrue(ok(width_mm=400, height_mm=300)["ok"])


if __name__ == "__main__":
    unittest.main()
