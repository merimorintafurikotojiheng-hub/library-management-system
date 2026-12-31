import re
import sys
import tempfile
import threading
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))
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
        for path in ("/", "/desk", "/loans", "/loans?show=overdue", "/loans?show=returned",
                     "/loans?show=fines&q=x", "/reservations", "/books", "/books?q=the&free=1",
                     "/books/1", "/books/1/edit", "/books/new", "/members", "/members/1",
                     "/members/1/edit", "/members/new", "/reports", "/settings", "/password",
                     "/export/books.csv", "/export/members.csv", "/export/loans.csv"):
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
        self.assertIn("Issued", self.post("/desk", member="ann", book="978-000").text)
        self.assertIn("No member matches", self.post("/desk", member="nobody", book="B1").text)
        loan = self.db.execute("SELECT id FROM loans").fetchone()[0]
        self.wait(15)
        self.assertIn("$0.25", self.post(f"/loans/{loan}/return").text)
        self.assertIn("marked as paid", self.post(f"/loans/{loan}/pay").text)

    def test_member_sees_and_changes_only_their_own(self):
        self.set_up_library()
        ann = self.member_client()
        for path in ("/members", "/desk", "/loans", "/reports", "/settings", "/export/loans.csv",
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
                    max_renewals="0", hold_days="2", fine="1.10")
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


if __name__ == "__main__":
    unittest.main()
