"""Plans, payments, shelves and the reader."""
import hashlib
import hmac
import io
import json
import threading
import time
import unittest
import zipfile
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from test_library import START, Base

import app as web_app
import digital
import jobs
import library as lib
import membership
import payments


class Reading(Base):
    def setUp(self):
        super().setUp()
        self.web = self.app.test_client()
        self.post("/setup", library_name="Town", name="Lee", email="lee@example.com",
                  password="long-enough", samples="1")
        self.ids = {r["title"]: r["id"] for r in self.db.execute("SELECT * FROM books")}
        self.guide = self.ids["A Reader's Guide to This Library"]
        self.sonnets, self.care = self.ids["Six Sonnets"], self.ids["Looking After Books"]

    def post(self, path, client=None, **form):
        client = client or self.web
        client.get("/login")
        with client.session_transaction() as s:
            form["csrf"] = s.get("csrf") or s.setdefault("csrf", "t")
        return client.post(path, data=form, follow_redirects=True)

    def sign_in(self, who):
        client = self.app.test_client()
        page = self.post("/login", client, email=f"{who}@example.com",
                         password=web_app.SAMPLE_PASSWORD)
        self.assertIn("Welcome", page.text)
        return client

    def user(self, who):
        return self.db.execute("SELECT id FROM users WHERE email = ?",
                               (f"{who}@example.com",)).fetchone()[0]


class Plans(Base):
    def test_month_lengths(self):
        self.assertEqual(membership.add_months(date(2026, 1, 31), 1), date(2026, 2, 28))
        self.assertEqual(membership.add_months(date(2026, 8, 31), 6), date(2027, 2, 28))
        self.assertEqual(membership.add_months(date(2024, 2, 29), 12), date(2025, 2, 28))

    def test_prices(self):
        self.assertEqual([(p.price, p.months) for p in membership.PLANS.values()],
                         [(500, 1), (2500, 6), (5000, 12)])

    def test_access_stops_on_the_last_day_and_renewal_keeps_time(self):
        membership.activate(self.db, self.ann, "month", "cash", "Lee")
        self.assertEqual(membership.until(self.db, self.ann), "2026-02-01")
        row = membership.activate(self.db, self.ann, "half", "cash", "Lee")
        self.assertEqual((row["starts"], row["ends"]), ("2026-02-01", "2026-08-01"))
        self.now = date(2026, 7, 31)
        self.assertTrue(membership.is_active(self.db, self.ann))
        self.now = date(2026, 8, 1)
        self.assertFalse(membership.is_active(self.db, self.ann))
        self.assertEqual(membership.status(self.db, self.ann)["state"], "expired")
        self.now = date(2026, 9, 10)
        row = membership.activate(self.db, self.ann, "year", "card", "Lee")
        self.assertEqual((row["starts"], row["ends"]), ("2026-09-10", "2027-09-10"))
        self.assertFalse(membership.is_active(self.db, self.ben))

    def test_only_the_newest_payment_can_be_cancelled(self):
        first = membership.activate(self.db, self.ann, "month", "cash", "Lee")
        second = membership.activate(self.db, self.ann, "month", "cash", "Lee")
        self.refused("later payment", membership.void, first["id"])
        membership.void(self.db, second["id"])
        self.assertEqual(membership.until(self.db, self.ann), "2026-02-01")
        membership.void(self.db, first["id"])
        self.refused("already cancelled", membership.void, first["id"])
        self.assertEqual(membership.status(self.db, self.ann)["state"], "none")

    def test_bad_input(self):
        self.refused("Choose one", membership.activate, self.ann, "free", "cash", "Lee")
        self.refused("how the member paid", membership.activate, self.ann, "month", "test", "Lee")
        lib.set_active(self.db, self.ben, False)
        self.refused("not active", membership.activate, self.ben, "month", "cash", "Lee")

    def test_notices(self):
        membership.activate(self.db, self.ann, "month", "cash", "Lee")
        for day, count in ((date(2026, 1, 28), 0), (date(2026, 1, 29), 1), (date(2026, 1, 31), 1),
                           (date(2026, 2, 1), 2), (date(2026, 2, 3), 2)):
            self.now = day
            jobs.run_once(self.app.config["DATABASE"])
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM notices").fetchone()[0], count)


class Access(Reading):
    PARTS = ("", "/contents", "/chapter/0", "/image/0")

    def test_who_can_read(self):
        active, expired, none = (self.sign_in(w) for w in ("active", "expired", "noplan"))
        for part in self.PARTS:
            with self.subTest(part):
                path = f"/read/{self.guide}{part}"
                self.assertEqual(active.get(path).status_code, 200)
                self.assertEqual(self.web.get(path).status_code, 200)
                self.assertEqual(expired.get(path).status_code, 402)
                self.assertEqual(none.get(path).status_code, 402)
                self.assertEqual(self.app.test_client().get(path).location, "/login")
        self.assertEqual(none.get(f"/read/{self.care}/file").status_code, 402)
        self.assertEqual(active.get(f"/read/{self.care}/file").data[:5], b"%PDF-")
        page = none.get(f"/read/{self.guide}").text
        for price in ("$5<", "$25<", "$50<"):
            self.assertIn(price, page)
        self.assertIn("at 40%, is saved", expired.get(f"/read/{self.guide}").text)

    def test_expiry_revokes_and_renewal_restores(self):
        nora, book = self.sign_in("active"), self.guide
        saved = self.post(f"/read/{book}/progress", nora, place="2:0.5", percent="55")
        self.assertEqual(saved.status_code, 204)
        self.post(f"/read/{book}/bookmarks", nora, place="2:0.5", percent="55", label="Here")
        self.now = START + timedelta(days=400)
        self.assertEqual(nora.get(f"/read/{book}/chapter/2").status_code, 402)
        self.assertEqual(self.post(f"/read/{book}/progress", nora, place="0:0",
                                   percent="1").status_code, 402)
        self.assertIn("55% read", nora.get("/shelves").text)
        self.post(f"/members/{self.user('active')}/membership", plan="month", method="cash")
        self.assertIn('data-place="2:0.5"', nora.get(f"/read/{book}").text)
        self.assertEqual(nora.get(f"/read/{book}/contents").json["bookmarks"][0]["label"], "Here")

    def test_member_navigation_and_staff_pages(self):
        nora = self.sign_in("active")
        for path in ("/", "/books", "/books?author=shakes&show=digital&category=Poetry",
                     f"/books/{self.guide}", "/shelves", "/my-loans", "/membership", "/profile"):
            with self.subTest(path):
                self.assertEqual(nora.get(path).status_code, 200)
        self.assertNotIn("Dashboard", nora.get("/").text)
        self.assertIn("Dashboard", self.web.get("/").text)
        for path in ("/issue", "/loans", "/members", "/reports", "/settings", "/stock"):
            self.assertEqual(nora.get(path).status_code, 403)
        for path in (f"/members/{self.user('noplan')}/membership", "/memberships/1/void",
                     f"/books/{self.guide}/digital", "/settings/payments", "/settings/samples"):
            self.assertEqual(self.post(path, nora).status_code, 403)
        self.assertEqual(self.web.get("/membership").status_code, 403)

    def test_filters(self):
        nora = self.sign_in("active")
        page = nora.get("/books?show=digital").text
        self.assertIn("Six Sonnets", page)
        self.assertNotIn("The Hobbit", page)
        page = nora.get("/books?show=shelf&author=tolkien").text
        self.assertIn("The Hobbit", page)
        self.assertNotIn("Six Sonnets", page)

    def test_shelves(self):
        nora, me = self.sign_in("active"), self.user("active")

        def shelf():
            return [r[0] for r in self.db.execute(
                "SELECT shelf FROM shelves WHERE member_id = ?", (me,))]
        self.post(f"/books/{self.sonnets}/shelf", nora, shelf="saved")
        self.assertEqual(shelf(), ["saved"])
        self.post(f"/read/{self.sonnets}/progress", nora, place="0:0", percent="5")
        self.assertEqual(shelf(), ["reading"])
        self.post(f"/read/{self.sonnets}/progress", nora, place="5:0", percent="100")
        self.assertEqual(shelf(), ["finished"])
        self.post(f"/read/{self.sonnets}/progress", nora, place="0:0", percent="5")
        self.assertEqual(shelf(), ["finished"])
        self.post(f"/books/{self.sonnets}/shelf", nora, shelf="nonsense")
        self.assertEqual(shelf(), ["finished"])
        self.post(f"/books/{self.sonnets}/shelf", nora, shelf="")
        self.assertEqual(shelf(), [])

    def test_bad_places_are_refused_and_bookmarks_are_private(self):
        nora, omar = self.sign_in("active"), self.sign_in("expired")
        base = f"/read/{self.guide}"
        for place, percent in (("x", "5"), ("1:2", "5"), ("0:0", "101"), ("0:0", "nan"), ("", "")):
            self.assertEqual(self.post(f"{base}/progress", nora, place=place,
                                       percent=percent).status_code, 400)
        mark = self.post(f"{base}/bookmarks", nora, place="1:0", percent="9", label="<b>").json
        self.post(f"/read/bookmarks/{mark['id']}/remove", omar)
        self.assertEqual(len(nora.get(f"{base}/contents").json["bookmarks"]), 1)
        self.post(f"/read/bookmarks/{mark['id']}/remove", nora)
        self.assertEqual(nora.get(f"{base}/contents").json["bookmarks"], [])
        self.assertEqual(nora.get(f"{base}/chapter/99").status_code, 404)
        self.assertEqual(self.post("/read/look", nora, size="99", theme="dark").status_code, 400)
        self.assertEqual(self.post("/read/look", nora, size="21", theme="dark").status_code, 204)
        self.assertIn('data-theme="dark" data-size="21"', nora.get(base).text)

    def test_reports_members_and_samples(self):
        self.assertEqual(self.web.get("/members?plan=active").text.count("main-cell"), 1)
        self.assertEqual(self.web.get("/members?plan=expired").text.count("main-cell"), 1)
        page = self.web.get("/reports").text
        self.assertIn("<strong>$35</strong>", page)  # 5 + 25 + 5 in the sample data
        self.assertIn("Sample data", self.web.get("/export/payments.csv").text)
        books = self.db.execute("SELECT COUNT(*) FROM books").fetchone()[0]
        self.post("/settings/samples")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM books").fetchone()[0], books)

    def test_backup_has_the_books(self):
        with zipfile.ZipFile(io.BytesIO(self.post("/backup").data)) as archive:
            self.assertEqual(len([n for n in archive.namelist() if n.startswith("books/")]), 3)


class TestCheckout(Reading):
    def test_practice_payment(self):
        pia, me = self.sign_in("noplan"), self.user("noplan")
        page = self.post("/membership/checkout", pia, plan="half")
        self.assertIn("No money is taken", page.text)
        path = page.request.path
        self.assertFalse(membership.is_active(self.db, me))
        self.assertEqual(self.sign_in("active").get(path).status_code, 404)
        self.assertIn("declined", self.post(path, pia, result="declined").text)
        self.assertFalse(membership.is_active(self.db, me))
        self.assertEqual(self.post(path, pia, result="paid").status_code, 404)
        path = self.post("/membership/checkout", pia, plan="half").request.path
        self.assertIn("is active", self.post(path, pia, result="paid").text)
        self.assertEqual(pia.get(f"/read/{self.guide}").status_code, 200)
        # Practice payments are not revenue, and stop counting outside test mode.
        self.assertIn("1 test payment is not counted", self.web.get("/reports").text)
        self.post("/settings/payments", payments="off")
        self.assertEqual(pia.get(f"/read/{self.guide}").status_code, 402)
        self.assertIn("pay at the library desk", self.post("/membership/checkout", pia,
                                                          plan="half").text)


class FakeStripe(BaseHTTPRequestHandler):
    sessions, requests = {}, []

    def reply(self, body, code=200):
        self.send_response(code)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def do_POST(self):
        form = {k: v[0] for k, v in parse_qs(
            self.rfile.read(int(self.headers["Content-Length"])).decode()).items()}
        self.requests.append((self.headers["Authorization"], form))
        if form["customer_email"].startswith("active"):
            return self.reply({"error": {"message": "No such thing"}}, 400)
        name = f"cs_test_{len(self.sessions) + 1}"
        self.sessions[name] = {
            "id": name, "url": f"https://checkout.stripe.com/{name}", "status": "open",
            "payment_status": "unpaid", "currency": form["line_items[0][price_data][currency]"],
            "amount_total": int(form["line_items[0][price_data][unit_amount]"]),
            "client_reference_id": form["client_reference_id"]}
        return self.reply(self.sessions[name])

    def do_GET(self):
        self.reply(self.sessions[self.path.rpartition("/")[2]])

    def log_message(self, *_args):
        pass


class Stripe(Reading):
    SECRET = "whsec_test"

    def setUp(self):
        super().setUp()
        FakeStripe.sessions, FakeStripe.requests = {}, []
        server = HTTPServer(("127.0.0.1", 0), FakeStripe)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        patcher = mock.patch.object(payments, "API", f"http://127.0.0.1:{server.server_port}")
        patcher.start()
        self.addCleanup(patcher.stop)
        page = self.post("/settings/payments", payments="stripe", stripe_key="sk_test_abc",
                         stripe_webhook=self.SECRET)
        self.assertIn("saved", page.text)
        self.assertNotIn("sk_test_abc", page.text)
        self.pia, self.me = self.sign_in("noplan"), self.user("noplan")

    def buy(self, plan="year"):
        with self.pia.session_transaction() as s:
            token = s["csrf"]
        answer = self.pia.post("/membership/checkout", data={"csrf": token, "plan": plan})
        self.assertEqual(answer.status_code, 303)
        name = answer.location.rpartition("/")[2]
        return FakeStripe.sessions[name]

    def hook(self, session, secret=SECRET, age=0, kind="checkout.session.completed"):
        body = json.dumps({"type": kind, "data": {"object": session}}).encode()
        stamp = str(int(time.time()) - age)
        sign = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        return self.app.test_client().post("/webhooks/stripe", data=body, headers={
            "Stripe-Signature": f"t={stamp},v1={sign}"}).status_code

    def active(self):
        return membership.is_active(self.db, self.me)

    def test_return_from_stripe(self):
        session = self.buy()
        key, form = FakeStripe.requests[0]
        self.assertEqual((key, form["mode"], form["line_items[0][price_data][unit_amount]"]),
                         ("Bearer sk_test_abc", "payment", "5000"))
        self.assertTrue(form["success_url"].endswith("?session_id={CHECKOUT_SESSION_ID}"))
        back = urlsplit(form["success_url"]).path + "?session_id=" + session["id"]
        self.assertIn("still being confirmed", self.pia.get(back, follow_redirects=True).text)
        self.assertFalse(self.active())
        session["payment_status"] = "paid"
        self.assertIn("is active", self.pia.get(back, follow_redirects=True).text)
        ends = membership.until(self.db, self.me)
        self.pia.get(back)
        self.assertEqual(self.hook(session), 200)
        self.assertEqual(membership.until(self.db, self.me), ends)

    def test_webhook(self):
        session = {**self.buy(), "payment_status": "paid"}
        self.assertEqual(self.hook(session, secret="whsec_wrong"), 400)
        self.assertEqual(self.hook(session, age=900), 400)
        self.assertEqual(self.app.test_client().post("/webhooks/stripe", data=b"{}").status_code,
                         400)
        self.assertEqual(self.hook({**session, "amount_total": 1}), 200)
        self.assertEqual(self.hook({**session, "payment_status": "unpaid"}), 200)
        self.assertEqual(self.hook(session, kind="charge.refunded"), 200)
        self.assertFalse(self.active())
        self.assertEqual(self.hook(session), 200)
        self.assertTrue(self.active())

    def test_background_check_finds_a_closed_window(self):
        paid, left = self.buy("month"), self.buy("month")
        paid["payment_status"], left["status"] = "paid", "expired"
        jobs.run_once(self.app.config["DATABASE"])
        self.assertTrue(self.active())
        self.assertEqual(self.db.execute("SELECT status FROM memberships WHERE provider_id = ?",
                                         (left["id"],)).fetchone()[0], "cancelled")

    def test_errors_are_shown(self):
        nora = self.sign_in("active")
        self.assertIn("No such thing", self.post("/membership/checkout", nora, plan="year").text)
        self.assertIn("starts with sk_test_", self.post(
            "/settings/payments", payments="stripe", stripe_key="pk_test_x").text)


def epub(chapters, nav="", extra=(), encryption=None):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        z.writestr("META-INF/container.xml", '<container><rootfiles><rootfile full-path="a/b.opf"/>'
                   "</rootfiles></container>")
        if encryption:
            z.writestr("META-INF/encryption.xml", encryption)
        items = "".join(f'<item id="c{n}" href="c%20{n}.html" media-type="application/xhtml+xml"/>'
                        for n in range(len(chapters)))
        refs = "".join(f'<itemref idref="c{n}"/>' for n in range(len(chapters)))
        z.writestr("a/b.opf", '<package><manifest><item id="ncx" href="toc.ncx"/>'
                   '<item id="p" href="p.png" media-type="image/png"/>'
                   f'{items}</manifest><spine toc="ncx">{refs}</spine></package>')
        z.writestr("a/toc.ncx", f"<ncx><navMap>{nav}</navMap></ncx>")
        z.writestr("a/p.png", b"PNG")
        for n, text in enumerate(chapters):
            z.writestr(f"a/c {n}.html", text)
        for name, data in extra:
            z.writestr(name, data)
    return out.getvalue()


class Files(Reading):
    def upload(self, data, name="book"):
        self.web.get("/login")
        with self.web.session_transaction() as s:
            token = s["csrf"]
        return self.web.post(f"/books/{self.book}/digital", follow_redirects=True, data={
            "csrf": token, "file": (io.BytesIO(data), name)}).text

    def chapter(self, number=0):
        return self.web.get(f"/read/{self.book}/chapter/{number}").json["html"]

    def test_hostile_epub_is_cleaned(self):
        evil = ("<html><head><title/><script>bad()</script><style>x{}</style></head><body>"
                '<h1 onclick="bad()" id="x&quot;y">Hi</h1><script src="bad.js"/><p style="a">Text'
                '<a href="javascript:bad()">j</a><a href="c%201.html#s">in</a>'
                '<a href="https://example.com/?a=1&amp;b=2">out</a>'
                '<img src="p.png" onerror="bad()" alt="A"/><img src="../../secret.key"/>'
                '<iframe src="https://example.com">bad</iframe>'
                '<svg><image xlink:href="p.png"/></svg></div></p>after &lt;b&gt;</body></html>')
        nav = ('<navPoint><navLabel><text>One</text></navLabel><content src="c%200.html"/>'
               '<navPoint><navLabel><text>Two</text></navLabel><content src="c%201.html#s"/>'
               "</navPoint></navPoint>")
        self.assertIn("ready to read", self.upload(epub([evil, "<p id='s'>b</p>"], nav)))
        page = self.chapter()
        for word in ("bad", "script", "onclick", "onerror", "style", "javascript", "iframe",
                     "svg", "secret"):
            self.assertNotIn(word, page)
        self.assertIn('id="b-x&quot;y"', page)
        self.assertIn('data-chapter="1" data-anchor="s"', page)
        self.assertIn('href="https://example.com/?a=1&amp;b=2" target="_blank"', page)
        self.assertEqual(page.count("<img "), 2)
        self.assertIn("after &lt;b&gt;", page)
        toc = self.web.get(f"/read/{self.book}/contents").json["toc"]
        self.assertEqual([(t["title"], t["chapter"], t["level"]) for t in toc],
                         [("One", 0, 0), ("Two", 1, 1)])
        self.assertEqual(self.web.get(f"/read/{self.book}/image/0").data, b"PNG")
        self.assertEqual(self.web.get(f"/read/{self.book}/image/1").status_code, 404)

    def test_bad_files_are_refused(self):
        before = self.stored()
        zipped = io.BytesIO()
        with zipfile.ZipFile(zipped, "w") as z:
            z.writestr("a.txt", "x")
        for data, message in (
                (b"", "Choose"), (b"\x00\x01\x02", "EPUB, PDF or plain text"),
                (b"PK\x03\x04broken", "damaged"), (zipped.getvalue(), "not an EPUB"),
                (epub([]), "no chapters"), (b"   \n\n ", "no text"),
                (epub(["<p>x</p>"], extra=[("META-INF/rights.xml", "x")]), "copy-protected"),
                (epub(["<p>x</p>"], encryption="http://www.w3.org/2001/04/xmlenc#aes128-cbc"),
                 "copy-protected")):
            with self.subTest(message):
                self.assertIn(message, self.upload(data))
        self.assertEqual(self.stored(), before)

    def stored(self):
        from pathlib import Path
        return sorted(p.name for p in Path(self.app.config["BOOK_FILES"]).iterdir())

    def test_replacing_a_file_clears_places_and_the_old_file(self):
        count = len(self.stored())
        self.upload(b"CHAPTER 1\n\nOne <b>\n\nCHAPTER 2\n\nTwo")
        self.assertIn("One &lt;b&gt;", self.chapter())
        self.post(f"/read/{self.book}/progress", place="1:0", percent="50")
        self.upload(b"Just text")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM progress WHERE book_id = ?",
                                         (self.book,)).fetchone()[0], 0)
        self.assertEqual(len(self.stored()), count + 1)
        self.post(f"/books/{self.book}/digital/remove")
        self.assertEqual(len(self.stored()), count)
        self.assertEqual(self.web.get(f"/read/{self.book}/chapter/0").status_code, 404)

    def test_long_text_is_split(self):
        text = "\n\n".join(["word " * 200] * 60).encode()
        self.upload(text)
        self.assertGreater(len(self.web.get(f"/read/{self.book}/contents").json["sizes"]), 2)

    def test_windows_text(self):
        self.upload("Café “quoted”".encode("cp1252"))
        self.assertIn("Café “quoted”", self.chapter())

    def test_part_size_limit(self):
        with mock.patch.object(digital, "MAX_PART", 1000):
            self.assertIn("too large", self.upload(epub(["<p>" + "x" * 2000 + "</p>"])))


if __name__ == "__main__":
    unittest.main()
