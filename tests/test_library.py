import io
import os
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import unittest
import zipfile
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
import desktop
import jobs
import library as lib
from app import create_app

START = date(2026, 1, 1)


class Base(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.app = create_app(folder.name)
        self.db = lib.connect(self.app.config["DATABASE"])
        self.addCleanup(self.db.close)
        patcher = mock.patch.object(lib, "today", lambda: self.now)
        self.now = START
        patcher.start()
        self.addCleanup(patcher.stop)
        self.ann, self.ben, self.cat = (self.member(n) for n in ("Ann", "Ben", "Cat"))
        self.book = self.add_book("Solo", 1)

    def wait(self, days):
        self.now += timedelta(days=days)

    def member(self, name):
        return lib.save_user(self.db, "member", {"name": name, "email": f"{name}@example.com"})

    def add_book(self, title, copies, book_id=None):
        values = dict.fromkeys(lib.BOOK_FIELDS, "")
        values.update(title=title, author="A", isbn=None, year=None, copies=copies)
        return lib.save_book(self.db, values, book_id)

    def loan_of(self, member, book=None):
        return self.db.execute(
            "SELECT * FROM loans WHERE member_id = ? AND book_id = ? ORDER BY id DESC",
            (member, book or self.book)).fetchone()

    def statuses(self):
        return [r[0] for r in self.db.execute("SELECT status FROM reservations ORDER BY id")]

    def refused(self, text, call, *args):
        with self.assertRaisesRegex(lib.RuleError, text):
            call(self.db, *args)


class Rules(Base):
    def test_issue_and_return(self):
        self.assertEqual(lib.issue(self.db, self.book, self.ann), START + timedelta(days=14))
        self.assertEqual(lib.get_book(self.db, self.book)["available"], 0)
        self.refused("already has", lib.issue, self.book, self.ann)
        self.refused("No copy", lib.issue, self.book, self.ben)
        self.wait(14)
        loan = self.loan_of(self.ann)["id"]
        self.assertEqual(lib.return_loan(self.db, loan), 0)
        self.assertEqual(lib.get_book(self.db, self.book)["available"], 1)
        self.refused("already closed", lib.return_loan, loan)

    def test_late_return_fines_and_blocks_until_paid(self):
        other = self.add_book("Other", 1)
        lib.issue(self.db, self.book, self.ann)
        self.wait(17)
        self.refused("overdue", lib.issue, other, self.ann)
        loan = self.loan_of(self.ann)["id"]
        self.refused("overdue", lib.renew, loan)
        self.assertEqual(lib.return_loan(self.db, loan), 75)
        self.refused("unpaid fine", lib.issue, other, self.ann)
        lib.pay_fine(self.db, loan)
        self.refused("no unpaid fine", lib.pay_fine, loan)
        lib.issue(self.db, other, self.ann)

    def test_loan_limit(self):
        for n in range(5):
            lib.issue(self.db, self.add_book(f"Book {n}", 1), self.ann)
        self.refused("limit of 5", lib.issue, self.book, self.ann)

    def test_renewals(self):
        lib.issue(self.db, self.book, self.ann)
        loan = self.loan_of(self.ann)["id"]
        self.assertEqual(lib.renew(self.db, loan), START + timedelta(days=28))
        lib.renew(self.db, loan)
        self.refused("no renewals", lib.renew, loan)

    def test_waiting_member_blocks_renewal(self):
        lib.issue(self.db, self.book, self.ann)
        lib.reserve(self.db, self.book, self.ben)
        self.refused("waiting", lib.renew, self.loan_of(self.ann)["id"])

    def test_reservation_queue(self):
        self.refused("on the shelf", lib.reserve, self.book, self.ben)
        lib.issue(self.db, self.book, self.ann)
        self.refused("already on loan", lib.reserve, self.book, self.ann)
        lib.reserve(self.db, self.book, self.ben)
        self.refused("already reserved", lib.reserve, self.book, self.ben)
        lib.reserve(self.db, self.book, self.cat)
        lib.return_loan(self.db, self.loan_of(self.ann)["id"])
        self.assertEqual(self.statuses(), ["ready", "waiting"])
        self.refused("No copy", lib.issue, self.book, self.cat)
        lib.issue(self.db, self.book, self.ben)
        self.assertEqual(self.statuses(), ["collected", "waiting"])

    def test_uncollected_hold_passes_on(self):
        lib.issue(self.db, self.book, self.ann)
        lib.reserve(self.db, self.book, self.ben)
        lib.reserve(self.db, self.book, self.cat)
        lib.return_loan(self.db, self.loan_of(self.ann)["id"])
        self.wait(3)
        lib.refresh_holds(self.db)
        self.assertEqual(self.statuses(), ["ready", "waiting"])
        self.wait(1)
        lib.refresh_holds(self.db)
        self.assertEqual(self.statuses(), ["expired", "ready"])

    def test_more_copies_serve_the_queue_and_copies_in_use_are_kept(self):
        lib.issue(self.db, self.book, self.ann)
        lib.reserve(self.db, self.book, self.ben)
        self.add_book("Solo", 2, self.book)
        self.assertEqual(self.statuses(), ["ready"])
        with self.assertRaisesRegex(lib.RuleError, "can't be lower"):
            self.add_book("Solo", 1, self.book)

    def test_deactivating_releases_the_hold(self):
        lib.issue(self.db, self.book, self.ann)
        self.refused("on loan", lib.set_active, self.ann, False)
        lib.reserve(self.db, self.book, self.ben)
        lib.reserve(self.db, self.book, self.cat)
        lib.return_loan(self.db, self.loan_of(self.ann)["id"])
        lib.set_active(self.db, self.ben, False)
        self.assertEqual(self.statuses(), ["cancelled", "ready"])
        self.refused("not active", lib.issue, self.book, self.ben)

    def test_book_on_loan_cannot_be_removed(self):
        lib.issue(self.db, self.book, self.ann)
        self.refused("still on loan", lib.archive_book, self.book)

    def test_two_desks_cannot_lend_the_last_copy(self):
        results, gate = [], threading.Barrier(2)

        def lend(member):
            db = lib.connect(self.app.config["DATABASE"])
            gate.wait()
            try:
                lib.issue(db, self.book, member)
                results.append("ok")
            except lib.RuleError:
                results.append("refused")
            finally:
                db.close()
        threads = [threading.Thread(target=lend, args=(m,)) for m in (self.ann, self.ben)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(sorted(results), ["ok", "refused"])

    def test_sample_data(self):
        lib.add_sample_data(self.db)
        self.assertEqual(self.db.execute(
            "SELECT COUNT(*) FROM loans WHERE returned IS NULL").fetchone()[0], 4)


class Web(Base):
    def setUp(self):
        super().setUp()
        self.web = self.app.test_client()

    def post(self, path, client=None, **form):
        client = client or self.web
        client.get("/login")
        with client.session_transaction() as s:
            form["csrf"] = s.get("csrf") or s.setdefault("csrf", "t")
        return client.post(path, data=form, follow_redirects=True)

    def set_up_library(self):
        return self.post("/setup", library_name="Town", name="Lee", email="lee@example.com",
                         password="long-enough")

    def member_client(self):
        self.post(f"/members/{self.ann}/edit", name="Ann", email="ann@example.com",
                  password="ann-password")
        client = self.app.test_client()
        self.assertIn("My loans", self.post("/login", client, email="ANN@example.com",
                                            password="ann-password").text)
        return client

    def test_first_run_then_setup_is_closed(self):
        self.assertEqual(self.web.get("/books").location, "/setup")
        self.assertIn("Your library is ready", self.set_up_library().text)
        self.assertEqual(self.app.test_client().get("/setup").status_code, 302)
        self.assertEqual(self.app.test_client().get("/books").location, "/login")

    def test_every_page_opens(self):
        self.set_up_library()
        lib.add_sample_data(self.db)
        for path in ("/", "/issue", "/loans", "/loans?show=overdue", "/loans?show=returned",
                     "/loans?show=fines&q=x", "/reservations", "/books", "/books?q=the&free=1",
                     "/books/1", "/books/1/edit", "/books/new", "/members", "/members/1",
                     "/members/1/edit", "/members/new", "/reports", "/settings", "/password",
                     "/export/books.csv", "/export/members.csv", "/export/loans.csv",
                     "/export/orders.csv", "/stock", "/orders/new", "/orders/new?book_id=1",
                     "/import", "/activity", "/reports?span=month", "/reports?span=all",
                     "/books?q=nelson+history&from=1990&to=2000&sort=popular"):
            with self.subTest(path):
                self.assertEqual(self.web.get(path).status_code, 200)
        for path in ("/books/999", "/members/999", "/loans?show=nope", "/export/users.csv"):
            with self.subTest(path):
                self.assertEqual(self.web.get(path).status_code, 404)

    def test_librarian_flow(self):
        self.set_up_library()
        page = self.post("/books/new", title="<b>Bold</b>", author="Z", copies="2",
                         isbn="978-0 00")
        self.assertIn("&lt;b&gt;Bold", page.text)
        self.assertIn("already uses this ISBN", self.post(
            "/books/new", title="Two", author="Z", copies="1", isbn="978000").text)
        self.assertIn("Issued", self.post("/issue", member="ann", book="978-000").text)
        self.assertIn("No member matches", self.post("/issue", member="nobody", book="B1").text)
        loan = self.db.execute("SELECT id FROM loans").fetchone()[0]
        self.wait(15)
        self.assertIn("$0.25", self.post(f"/loans/{loan}/return").text)
        self.assertIn("marked as paid", self.post(f"/loans/{loan}/pay").text)

    def test_member_sees_and_changes_only_their_own(self):
        self.set_up_library()
        ann = self.member_client()
        for path in ("/members", "/issue", "/loans", "/reports", "/settings", "/export/loans.csv",
                     "/stock", "/orders/new", "/import", "/activity",
                     f"/members/{self.ann}", "/books/new"):
            with self.subTest(path):
                self.assertEqual(ann.get(path).status_code, 403)
        lib.issue(self.db, self.book, self.ben)
        loan = self.loan_of(self.ben)["id"]
        self.assertEqual(self.post(f"/loans/{loan}/renew", ann).status_code, 404)
        self.assertEqual(self.post(f"/loans/{loan}/return", ann).status_code, 403)
        self.assertNotIn("Ben", ann.get(f"/books/{self.book}").text)
        # A member can't reserve in someone else's name.
        self.post(f"/books/{self.book}/reserve", ann, member="Cat")
        self.assertEqual(self.db.execute("SELECT member_id FROM reservations").fetchone()[0],
                         self.ann)

    def test_password_change_and_deactivation_sign_out(self):
        self.set_up_library()
        ann = self.member_client()
        self.post(f"/members/{self.ann}/edit", name="Ann", email="ann@example.com",
                  password="another-one")
        self.assertEqual(ann.get("/").location, "/login")
        ann = self.member_client()
        self.post(f"/members/{self.ann}/active", active="0")
        self.assertEqual(ann.get("/").location, "/login")

    def test_forms_need_a_token(self):
        self.set_up_library()
        self.assertEqual(self.web.post("/books/1/remove").status_code, 400)
        self.assertEqual(self.web.post("/books/1/remove", data={"csrf": "é"}).status_code, 400)

    def test_settings(self):
        self.set_up_library()
        good = dict(library_name="Town", currency="€", loan_days="7", max_loans="1",
                    max_renewals="0", hold_days="2", fine="1.10", min_copies="2",
                    remind_days="3")
        for bad in ("nan", "inf", "-1", "x"):
            self.assertIn("must be an amount", self.post("/settings", **{**good, "fine": bad}).text)
        self.assertIn("Settings saved", self.post("/settings", **good).text)
        self.assertEqual(lib.get_settings(self.db)["fine_per_day"], 110)

    def test_csv_is_safe_to_open(self):
        self.set_up_library()
        self.add_book("=1+1", 1)
        self.assertIn("'=1+1", self.web.get("/export/books.csv").text)

    def test_paging_keeps_the_search(self):
        self.set_up_library()
        for n in range(30):
            self.add_book(f"Vol {n}", 1)
        page = self.web.get("/books?q=Vol").text
        link = re.search(r'href="([^"]*page=2[^"]*)"', page)[1].replace("&amp;", "&")
        self.assertIn("q=Vol", link)
        self.assertEqual(self.web.get(link).text.count("main-cell"), 5)

    def test_join_needs_approval(self):
        self.set_up_library()
        eve = self.app.test_client()
        details = dict(name="Eve", email="eve@example.com", password="eve-password")
        self.assertIn("once a librarian approves", self.post("/join", eve, **details).text)
        self.assertIn("already has an account", self.post("/join", eve, **details).text)
        self.assertIn("not approved", self.post("/login", eve, **details).text)
        user = self.db.execute("SELECT id FROM users WHERE name = 'Eve'").fetchone()[0]
        self.assertIn("1 account request", self.web.get("/").text)
        self.refused("not active", lib.issue, self.book, user)
        self.assertIn("approved", self.post(f"/members/{user}/active", active="1").text)
        self.assertIn("My loans", self.post("/login", eve, **details).text)
        # Approved accounts can't be deleted as if they were requests.
        self.assertIn("already closed", self.post(f"/members/{user}/decline").text)

    def test_join_can_be_turned_off(self):
        self.set_up_library()
        self.db.execute("UPDATE settings SET allow_signup = 0")
        self.assertEqual(self.app.test_client().get("/join").status_code, 302)

    def test_wrong_passwords_are_slowed_down(self):
        self.set_up_library()
        other = self.app.test_client()
        for _ in range(5):
            self.assertEqual(self.post("/login", other, email="lee@example.com",
                                       password="no").status_code, 401)
        self.assertEqual(self.post("/login", other, email="LEE@example.com",
                                   password="long-enough").status_code, 429)

    def test_profile_and_suggestions(self):
        self.set_up_library()
        lib.add_sample_data(self.db)
        ann = self.member_client()
        page = self.post("/profile", ann, email="ann@example.com", phone="1",
                         favourites="Computing", name="Hacked")
        self.assertIn("details are saved", page.text)
        row = self.db.execute("SELECT * FROM users WHERE id = ?", (self.ann,)).fetchone()
        self.assertEqual((row["name"], row["favourites"], row["email_notices"]),
                         ("Ann", "Computing", 0))
        self.assertIn("Mythical Man-Month", ann.get("/").text)

    def test_librarian_who_is_not_an_administrator(self):
        self.set_up_library()
        self.post("/staff", name="Sam", email="sam@example.com", password="sam-password")
        sam = self.app.test_client()
        self.post("/login", sam, email="sam@example.com", password="sam-password")
        self.assertEqual(sam.get("/members").status_code, 200)
        for path in ("/settings", "/activity"):
            self.assertEqual(sam.get(path).status_code, 403)
        for path in ("/settings", "/staff", "/keys", "/backup", "/settings/email"):
            self.assertEqual(self.post(path, sam).status_code, 403)

    def test_orders_through_the_screens(self):
        self.set_up_library()
        self.post("/orders/new", title="Fresh", author="N", quantity="2", cost="9.50")
        order = self.db.execute("SELECT * FROM orders").fetchone()
        self.assertEqual(order["cost"], 950)
        self.assertIn("is in the catalogue", self.post(f"/orders/{order['id']}/receive").text)
        self.assertIn("already closed", self.post(f"/orders/{order['id']}/receive").text)
        self.assertIn("Received the order for “Fresh”", self.web.get("/activity").text)

    def upload(self, kind, text):
        with self.web.session_transaction() as s:
            token = s["csrf"]
        return self.web.post("/import", follow_redirects=True, data={
            "csrf": token, "kind": kind, "file": (io.BytesIO(text.encode()), "x.csv")})

    def test_import(self):
        self.set_up_library()
        self.web.get("/import")
        page = self.upload("books", "\ufeffTitle;Author;ISBN;Copies\nOne;A;111;2\nTwo;B;;\n")
        self.assertIn("Added 2 books", page.text)
        page = self.upload("books", "title,author,isbn\nOne,A,1-1-1\nThree,C,\n")
        self.assertIn("Skipped 1", page.text)
        before = self.db.execute("SELECT COUNT(*) FROM books").fetchone()[0]
        page = self.upload("books", "title,author,copies\nFour,D,1\nFive,,1\nSix,E,lots\n")
        self.assertIn("Line 3: author is missing", page.text)
        self.assertIn("Line 4: copies must be", page.text)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM books").fetchone()[0], before)
        self.assertIn("Added 1 members", self.upload(
            "members", "name,email\nZed,zed@example.com\nAnn,ANN@example.com\n").text)
        self.assertIn("Choose a CSV", self.upload("books", "").text)

    def test_export_can_be_imported_again(self):
        self.set_up_library()
        self.add_book("=1+1", 1)
        text = self.web.get("/export/books.csv").text
        self.db.execute("DELETE FROM books")
        self.web.get("/import")
        self.assertIn("Added 2 books", self.upload("books", text).text)
        self.assertTrue(self.db.execute("SELECT 1 FROM books WHERE title = '=1+1'").fetchone())

    def test_api(self):
        self.set_up_library()
        page = self.post("/keys", name="School").text
        books = {"Authorization": "Bearer " + re.search(r'value="(lib_[^"]+)"', page)[1]}
        page = self.post("/keys", name="Office", people="on").text
        people = {"Authorization": "Bearer " + re.search(r'value="(lib_[^"]+)"', page)[1]}
        other = self.app.test_client()
        self.assertEqual(other.get("/api/books").status_code, 401)
        self.assertEqual(self.web.get("/api/members").status_code, 401)
        self.assertEqual(other.get("/api/books", headers=books).json["items"][0]["title"], "Solo")
        self.assertEqual(other.get(f"/api/books/{self.book}", headers=books).json["available"], 1)
        self.assertEqual(other.get("/api/books/99", headers=books).status_code, 404)
        self.assertEqual(other.get("/api/members", headers=books).status_code, 403)
        self.assertEqual(len(other.get("/api/members", headers=people).json["items"]), 3)
        self.assertNotIn("password", other.get("/api/members", headers=people).text)
        self.assertEqual(other.get("/api/loans", headers=people).status_code, 200)
        self.assertEqual(other.post("/api/books", headers=people).status_code, 405)
        self.post("/keys/1/remove")
        self.assertEqual(other.get("/api/books", headers=books).status_code, 401)

    def test_backup_opens(self):
        self.set_up_library()
        with zipfile.ZipFile(io.BytesIO(self.post("/backup").data)) as archive:
            data = archive.read("library.db")
        copy = sqlite3.connect(":memory:")
        self.addCleanup(copy.close)
        copy.deserialize(data)
        self.assertEqual(copy.execute("SELECT COUNT(*) FROM books").fetchone()[0], 1)


class Stock(Base):
    def order(self, **values):
        lib.place_order(self.db, {"book_id": None, "title": "T", "author": "A", "isbn": None,
                                  "category": "", "supplier": "", "quantity": 2, "cost": 0,
                                  **values})
        return self.db.execute("SELECT MAX(id) FROM orders").fetchone()[0]

    def test_received_copies_go_to_people_waiting(self):
        lib.issue(self.db, self.book, self.ann)
        lib.reserve(self.db, self.book, self.ben)
        self.assertEqual([r["id"] for r in lib.reorder_list(self.db)], [self.book])
        order = self.order(book_id=self.book)
        self.assertEqual(lib.reorder_list(self.db)[0]["on_order"], 2)
        self.assertEqual(lib.receive_order(self.db, order), self.book)
        self.assertEqual(self.statuses(), ["ready"])
        self.assertEqual(lib.get_book(self.db, self.book)["available"], 1)

    def test_order_for_a_removed_book_makes_a_new_one(self):
        order = self.order(book_id=self.book)
        lib.archive_book(self.db, self.book)
        new = lib.receive_order(self.db, order)
        self.assertNotEqual(new, self.book)
        self.assertEqual(lib.get_book(self.db, new)["copies"], 2)

    def test_cancelled_order_adds_nothing(self):
        order = self.order()
        lib.cancel_order(self.db, order)
        self.refused("already closed", lib.receive_order, order)


class FakeMail:
    def __init__(self, refuse=()):
        self.sent, self.refuse = [], refuse

    def send_message(self, message):
        if message["To"] in self.refuse:
            raise jobs.smtplib.SMTPRecipientsRefused({})
        self.sent.append((message["To"], message["Subject"]))

    def close(self):
        pass


class Notices(Base):
    def keys(self):
        return [r[0].split(":")[0] for r in self.db.execute("SELECT key FROM notices ORDER BY id")]

    def test_notices_go_out_once_each(self):
        lib.issue(self.db, self.book, self.ann)
        for days, expected in ((11, []), (1, ["soon"]), (1, ["soon"]), (1, ["soon"]),
                               (1, ["soon", "late"]), (6, ["soon", "late"]),
                               (1, ["soon", "late", "late"])):
            self.wait(days)
            lib.make_notices(self.db)
            lib.make_notices(self.db)
            self.assertEqual(self.keys(), expected)

    def test_hold_notice(self):
        lib.issue(self.db, self.book, self.ann)
        lib.reserve(self.db, self.book, self.ben)
        lib.return_loan(self.db, self.loan_of(self.ann)["id"])
        row = self.db.execute("SELECT * FROM notices").fetchone()
        self.assertEqual((row["member_id"], row["email"]), (self.ben, "none"))

    def test_email(self):
        self.db.execute("UPDATE settings SET smtp_host = 'mail.test', smtp_from = 'a@b.test'")
        self.db.execute("UPDATE users SET email_notices = 0 WHERE id = ?", (self.cat,))
        for member in (self.ann, self.ben, self.cat):
            lib.issue(self.db, self.add_book(f"For {member}", 1), member)
        self.wait(13)
        path = self.app.config["DATABASE"]

        def states():
            return [r[0] for r in self.db.execute("SELECT email FROM notices ORDER BY member_id")]
        with mock.patch.object(jobs, "open_mail", side_effect=OSError("no server")):
            jobs.run_once(path)
        self.assertEqual(states(), ["waiting", "waiting", "none"])
        self.assertEqual(lib.get_settings(self.db)["email_problem"], "no server")
        mail = FakeMail(refuse=("Ben@example.com",))
        with mock.patch.object(jobs, "open_mail", return_value=mail):
            jobs.run_once(path)
            jobs.run_once(path)
        self.assertEqual(states(), ["sent", "failed", "none"])
        self.assertEqual(mail.sent, [("Ann@example.com", "My Library: A book is due soon")])
        self.assertEqual(lib.get_settings(self.db)["email_problem"], "")


class Desktop(Base):
    def test_network_sharing_is_a_choice_and_a_busy_port_is_avoided(self):
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            port = busy.getsockname()[1]
            with mock.patch.dict(os.environ, LIBRARY_PORT=str(port)):
                busy.listen()
                server = desktop.open_server(self.app)
                self.assertNotEqual(server.effective_port, str(port))
                server.close()
                busy.close()
                server = desktop.open_server(self.app)
                self.assertEqual((server.effective_host, server.effective_port),
                                 ("127.0.0.1", str(port)))
                self.assertNotIn("NETWORK_URL", self.app.config)
                server.close()
                self.db.execute("UPDATE settings SET share_network = 1")
                server = desktop.open_server(self.app)
                self.assertEqual(server.effective_host, "0.0.0.0")
                self.assertIn("NETWORK_URL", self.app.config)
                server.close()


class Upgrade(unittest.TestCase):
    def test_version_1_0_file_keeps_its_data(self):
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
            old = lib.connect(Path(folder) / "library.db")
            old.executescript(lib.SCHEMA)
            old.execute("INSERT INTO users (role, name, email, joined)"
                        " VALUES ('librarian', 'Old', 'old@example.com', '2026-01-01')")
            old.execute("INSERT INTO books (title, author, copies) VALUES ('Kept', 'A', 1)")
            old.close()
            create_app(folder)
            create_app(folder)
            db = lib.connect(Path(folder) / "library.db")
            self.assertEqual(db.execute("SELECT admin FROM users").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT title FROM books").fetchone()[0], "Kept")
            db.close()


if __name__ == "__main__":
    unittest.main()
