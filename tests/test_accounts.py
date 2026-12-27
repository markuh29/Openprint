"""Accounts of the shop: login, roles, benefits, own orders. Skipped without Flask."""
from __future__ import annotations

import io
import os
import unittest
from unittest import mock

from PIL import Image

from tests import test_shop
from tests.test_shop import CUSTOMER, flask

PASSWORD = "ein gutes Passwort"


@unittest.skipIf(flask is None, "Flask nicht installiert (requirements-shop.txt)")
class AccountTests(unittest.TestCase):
    # the sandbox and helpers of the shop tests, without inheriting (and repeating) those tests
    setUp_shop = test_shop.ShopApiTests.setUp
    tearDown = test_shop.ShopApiTests.tearDown
    day = staticmethod(test_shop.ShopApiTests.day)
    upload = test_shop.ShopApiTests.upload
    line = test_shop.ShopApiTests.line
    first_pickup = test_shop.ShopApiTests.first_pickup

    def setUp(self):
        self.setUp_shop()
        import shop.app
        self.flask = shop.app.app
        patcher = mock.patch("shop.app.time.sleep")              # the pause after a wrong password
        patcher.start()
        self.addCleanup(patcher.stop)

    def register(self, name="Mia", client=None):
        client = client or self.flask.test_client()
        r = client.post("/api/account/register", json={"name": name, "email": f"{name}@Example.ch", "password": PASSWORD})
        self.assertEqual(r.status_code, 200, r.json)
        return client, r.json["user"]

    def make(self, user, **change):
        return self.app.post(f"/api/admin/users/{user['id']}", json=change)

    def checkout(self, client, lines):
        r = client.post("/api/checkout", json={"lines": lines, "customer": CUSTOMER, "shipping_id": "pickup",
                                                "terms": True, "pickup": self.first_pickup()})
        self.assertEqual(r.status_code, 200, r.json)
        return r.json

    def first_admin(self):
        """Create the first admin through the open admin page; returns (client, user)."""
        r = self.app.post("/api/admin/users", json={"name": "Chef", "email": "chef@example.ch", "role": "admin"})
        self.assertTrue(r.json["open"])                          # not closed before there is a password
        client = self.flask.test_client()
        token = r.json["link"].split("/passwort/")[1]
        r = client.post("/api/account/set-password", json={"token": token, "password": PASSWORD})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(client.post("/api/account/set-password", json={"token": token, "password": PASSWORD}).status_code,
                         400)                                    # works once
        return client, r.json["user"]

    def test_login(self):
        client, user = self.register()
        self.assertEqual((user["email"], user["role"]), ("mia@example.ch", "customer"))
        r = self.flask.test_client().post("/api/account/register",
                                          json={"name": "X", "email": "MIA@example.ch", "password": PASSWORD, "role": "admin"})
        self.assertEqual(r.status_code, 400)                     # address taken
        other = self.flask.test_client()
        self.assertEqual(other.post("/api/account/login", json={"email": user["email"], "password": "x"}).status_code, 401)
        self.assertEqual(other.post("/api/account/login", json={"email": user["email"], "password": PASSWORD}).status_code, 200)
        r = client.post("/api/account/password", json={"old": "falsch", "new": "neues Passwort"})
        self.assertEqual(r.status_code, 400)
        r = client.post("/api/account/password", json={"old": PASSWORD, "new": "neues Passwort"})
        self.assertEqual(r.status_code, 200)
        self.assertIsNotNone(client.get("/api/account").json["user"])
        self.assertIsNone(other.get("/api/account").json["user"])       # logged out elsewhere
        self.assertEqual(other.get("/api/account/orders").status_code, 401)
        for _ in range(5):
            other.post("/api/account/login", json={"email": user["email"], "password": "x"})
        self.assertEqual(other.post("/api/account/login", json={"email": user["email"], "password": "x"}).status_code, 429)

    def test_registering_gives_no_rights(self):
        chef, _ = self.first_admin()
        r = self.flask.test_client().post("/api/account/register",
                                          json={"name": "Eve", "email": "eve@example.ch", "password": PASSWORD, "role": "admin"})
        self.assertEqual(r.json["user"]["role"], "customer")
        client = self.flask.test_client()
        client.post("/api/account/login", json={"email": "eve@example.ch", "password": PASSWORD})
        for url in ("/api/admin/users", "/api/admin/orders", "/api/queue", "/api/admin/events"):
            self.assertEqual(client.get(url).status_code, 401, url)
            self.assertEqual(self.app.get(url).status_code, 401, url)
            self.assertEqual(chef.get(url).status_code, 200, url)
        self.assertEqual(client.post(f"/api/admin/users/{r.json['user']['id']}", json={"role": "admin"}).status_code, 401)
        self.assertEqual(client.post("/api/admin/benefits", json={}).status_code, 401)
        self.assertEqual(client.get("/admin/personen").status_code, 302)

    def test_admins_come_and_go(self):
        chef, me = self.first_admin()
        self.app = chef
        self.assertIn("letzte Admin", self.make(me, role="customer").json["error"])
        self.assertIn("letzte Admin", self.make(me, active=False).json["error"])
        self.assertEqual(chef.delete(f"/api/admin/users/{me['id']}").status_code, 400)
        second, user = self.register("Zoe")
        self.assertEqual(second.get("/api/admin/users").status_code, 401)
        self.assertEqual(self.make(user, role="admin").status_code, 200)
        self.assertEqual(second.get("/api/admin/users").status_code, 200)               # counts at once
        self.assertEqual(second.delete(f"/api/admin/users/{me['id']}").status_code, 200)
        self.assertEqual(chef.get("/api/admin/users").status_code, 401)

    def test_nobody_locks_themselves_out(self):
        # still open: an account of someone else with a password would close the admin at once
        mia, user = self.register()
        self.assertIn("ausgesperrt", self.make(user, role="admin").json["error"])
        self.assertTrue(self.app.get("/api/admin/me").json["open"])
        r = mia.post(f"/api/admin/users/{user['id']}", json={"role": "admin"})      # her own: she stays in
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(mia.get("/api/admin/users").status_code, 200)

        ben, other = self.register("Ben")
        url = f"/api/admin/users/{user['id']}"
        self.assertEqual(mia.post(f"/api/admin/users/{other['id']}", json={"role": "admin"}).status_code, 200)
        for r in (mia.post(url, json={"role": "customer"}), mia.post(url, json={"active": False}), mia.delete(url)):
            self.assertEqual(r.status_code, 400)
            self.assertIn("eigenes Konto", r.json["error"])
        self.assertEqual(mia.get("/api/admin/users").status_code, 200)
        self.assertEqual(ben.post(url, json={"role": "customer"}).status_code, 200)  # another admin may

    def test_dev_mode(self):
        self.first_admin()
        self.assertEqual(self.app.get("/api/admin/users").status_code, 401)
        with mock.patch.dict(self.flask.config, DEV_MODE=True):
            get = lambda **kw: self.app.get("/api/admin/users", **kw).status_code  # noqa: E731
            self.assertEqual(get(), 200)
            self.assertTrue(self.app.get("/api/admin/me").json["dev"])
            self.assertEqual(get(headers={"Origin": "http://localhost"}), 200)
            self.assertEqual(get(headers={"Origin": "https://example.com"}), 401)          # another website
            self.assertEqual(get(headers={"X-Forwarded-For": "203.0.113.5"}), 401)         # through a proxy
            self.assertEqual(get(base_url="https://shop.example.ch"), 401)                 # through a tunnel
            self.assertEqual(get(environ_base={"REMOTE_ADDR": "192.168.1.20"}), 401)       # another computer
        self.assertEqual(self.app.get("/api/admin/users").status_code, 401)

    def test_locked_account(self):
        client, user = self.register()
        self.assertEqual(self.make(user, active=False).status_code, 200)
        self.assertIsNone(client.get("/api/account").json["user"])
        r = client.post("/api/account/login", json={"email": user["email"], "password": PASSWORD})
        self.assertEqual(r.status_code, 401)

    def test_benefits(self):
        client, user = self.register()
        up = self.upload()
        lines = [self.line(up, width_mm=150, height_mm=100, border_mm=0, copies=2), self.line(up)]
        full = client.post("/api/quote", json={"lines": lines}).json
        self.assertEqual(full["discount_cents"], 0)
        small, big = full["lines"][0]["unit_cents"], full["lines"][1]["unit_cents"]
        self.assertGreater(big, small)
        r = self.app.post("/api/admin/benefits", json={"community": {"discount_percent": 50, "free_prints": 1}})
        self.assertEqual(r.status_code, 200, r.json)
        self.assertEqual(client.post("/api/quote", json={"lines": lines}).json["discount_cents"], 0)   # a customer
        self.make(user, role="community")
        q = client.post("/api/quote", json={"lines": lines}).json
        self.assertEqual((q["total_cents"], q["free_prints"]), (small, 1))   # the big one free, 2 small at 50 %
        self.assertEqual(self.app.post("/api/quote", json={"lines": lines}).json["discount_cents"], 0)  # not logged in

        order = self.checkout(client, lines)
        self.assertEqual((order["total_cents"], order["paid"]), (small, False))
        self.assertEqual(client.get("/api/account").json["benefit"]["free_left"], 0)
        again = self.checkout(client, lines)                     # payment abandoned: the new order replaces it
        self.assertEqual(again["total_cents"], small)
        states = {o["order_no"]: o["status"] for o in client.get("/api/account/orders").json["orders"]}
        self.assertEqual(states, {again["order_no"]: "pending_payment"})
        client.post(f"/api/orders/{again['order_no']}/pay", json={"token": again["token"], "success": True})
        third = self.checkout(client, lines)                     # the free print is used up now
        self.assertEqual(third["total_cents"], round((big + 2 * small) / 2))
        row = next(o for o in self.app.get("/api/admin/orders").json if o["order_no"] == again["order_no"])
        self.assertEqual((row["role"], row["discount_cents"]), ("community", big + small))
        person = next(u for u in self.app.get("/api/admin/users").json["users"] if u["id"] == user["id"])
        self.assertEqual((person["orders"], person["saved_cents"]), (1, big + small))

    def test_free_prints_with_a_price_limit(self):
        from shop import store
        benefit = {"discount_percent": 0, "free_prints": 5, "free_left": 2, "free_max_chf": 5, "name": "x"}
        self.assertEqual(store._discount(benefit, [100, 400, 500, 1200]), (900, 2))
        self.assertEqual(store._discount({**benefit, "free_left": 0, "discount_percent": 33}, [100]), (35, 0))
        self.assertEqual(store._discount({**benefit, "discount_percent": 100}, [1200, 100]), (1300, 1))

    def test_everything_free_goes_straight_to_the_printer(self):
        client, user = self.register()
        self.app.post("/api/admin/benefits", json={"community": {"discount_percent": 100}})
        self.make(user, role="community")
        order = self.checkout(client, [self.line(self.upload())])
        self.assertEqual((order["total_cents"], order["paid"]), (0, True))
        self.assertIn("#/bestellung/", order["pay_url"])
        self.assertTrue((self.dir / "data" / "inbox" / f"{order['order_no']}-1.json").is_file())
        view = client.get("/api/account/orders").json["orders"][0]
        self.assertEqual((view["status"], view["payment"]), ("paid", "free"))
        guest = self.checkout(self.flask.test_client(), [self.line(self.upload())])      # without login: paid as ever
        self.assertFalse(guest["paid"])
        r = self.app.post("/api/admin/benefits", json={"community": {"discount_percent": 101}})
        self.assertEqual(r.status_code, 400)

    def test_orders_belong_to_whoever_holds_the_link(self):
        order = self.checkout(self.app, [self.line(self.upload())])                      # CUSTOMER's address
        client = self.flask.test_client()
        client.post("/api/account/register", json={"name": "X", "email": CUSTOMER["email"], "password": PASSWORD})
        self.assertEqual(client.get("/api/account/orders").json["orders"], [])          # the address proves nothing
        claim = lambda c, token: c.post("/api/account/claim",  # noqa: E731
                                        json={"order_no": order["order_no"], "token": token}).status_code
        self.assertEqual(claim(client, "falsch"), 400)
        self.assertEqual(claim(client, ""), 400)
        self.assertEqual(claim(client, order["token"]), 200)
        self.assertEqual(len(client.get("/api/account/orders").json["orders"]), 1)
        other, _ = self.register("Leo")
        self.assertEqual(claim(other, order["token"]), 400)                             # already someone's

    def test_deleting_keeps_the_orders(self):
        client, user = self.register()
        order = self.checkout(client, [self.line(self.upload())])
        self.assertEqual(self.app.delete(f"/api/admin/users/{user['id']}").status_code, 200)
        self.assertIsNone(client.get("/api/account").json["user"])
        self.assertEqual(self.app.get(f"/api/orders/{order['order_no']}?token={order['token']}").status_code, 200)

    def test_login_survives_a_restart(self):
        import importlib

        import shop.app
        client, _ = self.register()
        cookie = client.get_cookie("session").value
        again = importlib.reload(shop.app).app.test_client()
        again.set_cookie("session", cookie)
        self.assertIsNotNone(again.get("/api/account").json["user"])
        if os.name != "nt":
            self.assertEqual((self.dir / "local" / "shop_secret.key").stat().st_mode & 0o077, 0)

    def test_guest_preview_of_heic(self):
        job = self.app.post("/api/admin/events", json={"name": "Fest"}).json["job"]["id"]
        code = self.app.post(f"/api/admin/events/{job}/submit", json={"open": True}).json["job"]["submit"]["code"]
        buf = io.BytesIO()
        Image.new("RGB", (600, 400)).save(buf, "HEIF")
        send = lambda c, name: self.flask.test_client().post(  # noqa: E731
            f"/api/einreichen/{c}/preview", data={"file": (io.BytesIO(buf.getvalue()), name)},
            content_type="multipart/form-data")
        r = send(code, "IMG_1.HEIC")
        self.assertEqual((r.status_code, r.json["width_px"]), (200, 600), r.json)
        self.assertTrue(r.json["preview_url"].startswith("data:image/jpeg"))
        self.assertEqual(send("FALSCH", "IMG_1.HEIC").status_code, 400)
        self.assertEqual(send(code, "x.exe").status_code, 400)


if __name__ == "__main__":
    unittest.main()
