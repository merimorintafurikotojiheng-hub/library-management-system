"""Paid plans: who may read the digital books, until when, and what was paid."""
import calendar
import secrets
from collections import namedtuple
from datetime import date, timedelta

import library as lib
from library import RuleError, transaction

Plan = namedtuple("Plan", "name price months length")
PLANS = {  # prices in US cents
    "month": Plan("Monthly Plan", 500, 1, "1 month"),
    "half": Plan("6-Month Plan", 2500, 6, "6 months"),
    "year": Plan("Annual Plan", 5000, 12, "1 year"),
}
CURRENCY = "usd"
DESK_METHODS = {"cash": "Cash", "card": "Card at the desk", "bank": "Bank transfer"}
METHODS = {**DESK_METHODS, "stripe": "Online card payment", "test": "Test payment"}

# A test payment only counts while the library is in test mode, so turning that off
# also ends the free memberships it gave.
VALID = "(status = 'paid' AND (method <> 'test' OR (SELECT payments FROM settings) = 'test'))"
UNTIL = f"(SELECT MAX(ends) FROM memberships WHERE member_id = u.id AND {VALID})"


def add_months(day, months):
    """One month after 31 January is the last day of February."""
    years, month = divmod(day.month - 1 + months, 12)
    year, month = day.year + years, month + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def until(db, member_id):
    """The day access stops, or None if there was never a membership."""
    return db.execute(f"SELECT MAX(ends) FROM memberships WHERE member_id = ? AND {VALID}",
                      (member_id,)).fetchone()[0]


def is_active(db, member_id):
    """Checked on every request, so access stops by itself on the last day."""
    ends = until(db, member_id)
    return bool(ends and ends > lib.today().isoformat())


def status(db, member_id):
    ends = until(db, member_id)
    if not ends:
        return {"state": "none"}
    now = lib.today().isoformat()
    period = db.execute(
        f"SELECT * FROM memberships WHERE member_id = ? AND {VALID}"
        " ORDER BY starts <= ? DESC, starts DESC LIMIT 1", (member_id, now)).fetchone()
    return {"state": "active" if ends > now else "expired", "plan": PLANS[period["plan"]],
            "starts": period["starts"], "ends": ends,
            "days": (date.fromisoformat(ends) - lib.today()).days}


def history(db, member_id):
    return db.execute("SELECT * FROM memberships WHERE member_id = ?"
                      " AND status IN ('paid', 'void') ORDER BY id DESC", (member_id,)).fetchall()


def begin(db, member_id, plan, method):
    """Record that someone started an online payment. It gives no access yet."""
    if plan not in PLANS:
        raise RuleError("Choose one of the plans.")
    member = lib.get_member(db, member_id)
    if not member or not member["active"]:
        raise RuleError("This member's account is not active.")
    ref = secrets.token_urlsafe(18)
    db.execute("INSERT INTO memberships (member_id, plan, amount, method, status, created, ref)"
               " VALUES (?, ?, ?, ?, 'pending', ?, ?)",
               (member_id, plan, PLANS[plan].price, method, lib.today().isoformat(), ref))
    return db.execute("SELECT * FROM memberships WHERE ref = ?", (ref,)).fetchone()


def confirm(db, membership_id, recorded_by=""):
    """Mark as paid and give the time. Safe to call twice for the same payment."""
    with transaction(db):
        row = db.execute("SELECT * FROM memberships WHERE id = ?", (membership_id,)).fetchone()
        if row["status"] not in ("pending", "cancelled"):
            return row
        # Time left is kept: a renewal or a longer plan starts when the current one ends.
        ends, now = until(db, row["member_id"]), lib.today()
        starts = max(now, date.fromisoformat(ends)) if ends else now
        db.execute("UPDATE memberships SET status = 'paid', paid = ?, starts = ?, ends = ?,"
                   " recorded_by = ? WHERE id = ?",
                   (now.isoformat(), starts.isoformat(),
                    add_months(starts, PLANS[row["plan"]].months).isoformat(),
                    recorded_by, membership_id))
        return db.execute("SELECT * FROM memberships WHERE id = ?", (membership_id,)).fetchone()


def activate(db, member_id, plan, method, recorded_by):
    """A librarian took the payment at the desk."""
    if method not in DESK_METHODS:
        raise RuleError("Choose how the member paid.")
    return confirm(db, begin(db, member_id, plan, method)["id"], recorded_by)


def void(db, membership_id):
    """Undo a payment that was a mistake or was refunded. Only the newest one can go."""
    with transaction(db):
        row = db.execute("SELECT * FROM memberships WHERE id = ? AND status = 'paid'",
                         (membership_id,)).fetchone()
        if not row:
            raise RuleError("This payment is already cancelled.")
        if db.execute(f"SELECT 1 FROM memberships WHERE member_id = ? AND id <> ? AND {VALID}"
                      " AND starts >= ?", (row["member_id"], row["id"], row["ends"])).fetchone():
            raise RuleError("Cancel the member's later payment first.")
        db.execute("UPDATE memberships SET status = 'void' WHERE id = ?", (membership_id,))
        return row


def make_notices(db):
    """Tell members three days before their access ends, and once when it has ended."""
    now = lib.today()
    with transaction(db):
        for row in db.execute(
                "SELECT * FROM (SELECT u.id AS member_id,"
                f" {UNTIL} AS ends FROM users u WHERE u.active = 1 AND u.role = 'member')"
                " WHERE ends BETWEEN ? AND ?",
                ((now - timedelta(days=7)).isoformat(),
                 (now + timedelta(days=3)).isoformat())).fetchall():
            day = f"{date.fromisoformat(row['ends']):%d %b %Y}"
            key = f"{row['member_id']}:{row['ends']}"
            if row["ends"] > now.isoformat():
                lib.notify(db, row["member_id"], f"plan:{key}", "Your membership ends soon",
                           f"Your reading access ends on {day}. Renew to keep reading.")
            else:
                lib.notify(db, row["member_id"], f"ended:{key}", "Your membership has ended",
                           f"Your reading access ended on {day}. Your lists and your place in"
                           " each book are saved for when you renew.")


# --- Shelves, reading progress and bookmarks. None of these depend on a membership. ---

SHELVES = {"reading": "Currently Reading", "saved": "Saved", "finished": "Finished"}


def put_on_shelf(db, member_id, book_id, shelf):
    if not shelf:
        db.execute("DELETE FROM shelves WHERE member_id = ? AND book_id = ?",
                   (member_id, book_id))
    elif shelf in SHELVES:
        db.execute("INSERT INTO shelves (member_id, book_id, shelf, updated) VALUES (?, ?, ?, ?)"
                   " ON CONFLICT (member_id, book_id) DO UPDATE SET shelf = excluded.shelf,"
                   " updated = excluded.updated", (member_id, book_id, shelf, lib.now()))
    else:
        raise RuleError("Choose one of your shelves.")


def save_progress(db, member_id, book_id, place, percent):
    with transaction(db):
        db.execute("INSERT INTO progress (member_id, book_id, place, percent, updated)"
                   " VALUES (?, ?, ?, ?, ?) ON CONFLICT (member_id, book_id) DO UPDATE SET"
                   " place = excluded.place, percent = excluded.percent,"
                   " updated = excluded.updated", (member_id, book_id, place, percent, lib.now()))
        shelf = db.execute("SELECT shelf FROM shelves WHERE member_id = ? AND book_id = ?",
                           (member_id, book_id)).fetchone()
        if percent >= 99.5:
            put_on_shelf(db, member_id, book_id, "finished")
        elif not shelf or shelf["shelf"] != "finished":
            put_on_shelf(db, member_id, book_id, "reading")


# --- Samples for trying it out ---

def add_samples(db, books, password_hash):
    """Three members (active, expired and never paid) and some digital books.

    books is a list of (values, stored file name, kind).
    """
    now, ids = lib.today(), {}
    with transaction(db):
        for name, email in (("Nora Reader", "active@example.com"),
                            ("Omar Reader", "expired@example.com"),
                            ("Pia Reader", "noplan@example.com")):
            if db.execute("INSERT OR IGNORE INTO users (role, name, email, joined, password_hash)"
                          " VALUES ('member', ?, ?, ?, ?)",
                          (name, email, lib._ago(120), password_hash)).rowcount:
                ids[email] = db.execute("SELECT last_insert_rowid()").fetchone()[0]
        for email, plan, ago in (("active@example.com", "month", 75),
                                 ("active@example.com", "half", 20),
                                 ("expired@example.com", "month", 45)):
            if email in ids:
                starts = now - timedelta(days=ago)
                db.execute("INSERT INTO memberships (member_id, plan, amount, method, status,"
                           " created, paid, starts, ends, ref, recorded_by)"
                           " VALUES (?, ?, ?, 'cash', 'paid', ?, ?, ?, ?, ?, 'Sample data')",
                           (ids[email], plan, PLANS[plan].price, *[starts.isoformat()] * 3,
                            add_months(starts, PLANS[plan].months).isoformat(),
                            secrets.token_urlsafe(18)))
        fields = ("title", "author", "category", "year", "description", "copies")
        added = [db.execute(
            f"INSERT INTO books ({', '.join(fields)}, digital, digital_kind)"
            f" VALUES ({', '.join('?' * len(fields))}, ?, ?)",
            (*[values.get(f) for f in fields], stored, kind)).lastrowid
            for values, stored, kind in books]
        if added and "expired@example.com" in ids:
            member = ids["expired@example.com"]
            db.execute("INSERT INTO progress VALUES (?, ?, '1:0', 40, ?)",
                       (member, added[0], lib.now()))
            put_on_shelf(db, member, added[0], "reading")
            put_on_shelf(db, member, added[-1], "saved")
