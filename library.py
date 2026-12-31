"""Database and lending rules for the library. No web code lives here."""
import hashlib
import re
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    role TEXT NOT NULL CHECK (role IN ('librarian', 'member')),
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    phone TEXT NOT NULL DEFAULT '',
    address TEXT NOT NULL DEFAULT '',
    password_hash TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    joined TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL,
    author TEXT NOT NULL,
    isbn TEXT UNIQUE,
    category TEXT NOT NULL DEFAULT '',
    publisher TEXT NOT NULL DEFAULT '',
    year INTEGER,
    shelf TEXT NOT NULL DEFAULT '',
    copies INTEGER NOT NULL CHECK (copies >= 0),
    archived INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS loans (
    id INTEGER PRIMARY KEY,
    book_id INTEGER NOT NULL REFERENCES books(id),
    member_id INTEGER NOT NULL REFERENCES users(id),
    issued TEXT NOT NULL,
    due TEXT NOT NULL,
    returned TEXT,
    renewals INTEGER NOT NULL DEFAULT 0,
    fine INTEGER NOT NULL DEFAULT 0,       -- in cents, fixed when returned
    fine_paid TEXT                         -- date paid
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_loan
    ON loans(book_id, member_id) WHERE returned IS NULL;
CREATE INDEX IF NOT EXISTS loans_by_member ON loans(member_id);
CREATE TABLE IF NOT EXISTS reservations (
    id INTEGER PRIMARY KEY,
    book_id INTEGER NOT NULL REFERENCES books(id),
    member_id INTEGER NOT NULL REFERENCES users(id),
    created TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'waiting'
        CHECK (status IN ('waiting', 'ready', 'collected', 'cancelled', 'expired')),
    expires TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_reservation
    ON reservations(book_id, member_id) WHERE status IN ('waiting', 'ready');
CREATE TABLE IF NOT EXISTS settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    library_name TEXT NOT NULL DEFAULT 'My Library',
    currency TEXT NOT NULL DEFAULT '$',
    loan_days INTEGER NOT NULL DEFAULT 14,
    max_loans INTEGER NOT NULL DEFAULT 5,
    max_renewals INTEGER NOT NULL DEFAULT 2,
    fine_per_day INTEGER NOT NULL DEFAULT 25,
    hold_days INTEGER NOT NULL DEFAULT 3
);
INSERT OR IGNORE INTO settings (id) VALUES (1);
"""

# Changes made after version 1.0. Each list runs once, so an older library file is
# brought up to date and keeps its data.
MIGRATIONS = [[
    "ALTER TABLE users ADD COLUMN admin INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN pending INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN email_notices INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE users ADD COLUMN favourites TEXT NOT NULL DEFAULT ''",  # one category a line
    "UPDATE users SET admin = 1 WHERE role = 'librarian'",
    "ALTER TABLE settings ADD COLUMN min_copies INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE settings ADD COLUMN remind_days INTEGER NOT NULL DEFAULT 2",
    "ALTER TABLE settings ADD COLUMN allow_signup INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE settings ADD COLUMN share_network INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE settings ADD COLUMN smtp_host TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE settings ADD COLUMN smtp_port INTEGER NOT NULL DEFAULT 587",
    "ALTER TABLE settings ADD COLUMN smtp_user TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE settings ADD COLUMN smtp_password TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE settings ADD COLUMN smtp_from TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE settings ADD COLUMN email_problem TEXT NOT NULL DEFAULT ''",
    """CREATE TABLE orders (
        id INTEGER PRIMARY KEY,
        book_id INTEGER REFERENCES books(id),
        title TEXT NOT NULL,
        author TEXT NOT NULL,
        isbn TEXT,
        category TEXT NOT NULL DEFAULT '',
        supplier TEXT NOT NULL DEFAULT '',
        quantity INTEGER NOT NULL CHECK (quantity > 0),
        cost INTEGER NOT NULL DEFAULT 0,       -- in cents, for one copy
        ordered TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ordered'
            CHECK (status IN ('ordered', 'received', 'cancelled')),
        closed TEXT
    )""",
    """CREATE TABLE notices (
        id INTEGER PRIMARY KEY,
        member_id INTEGER NOT NULL REFERENCES users(id),
        key TEXT NOT NULL UNIQUE,              -- stops the same notice going out twice
        created TEXT NOT NULL,
        subject TEXT NOT NULL,
        body TEXT NOT NULL,
        seen INTEGER NOT NULL DEFAULT 0,
        email TEXT NOT NULL DEFAULT 'none'
            CHECK (email IN ('none', 'waiting', 'sending', 'sent', 'failed'))
    )""",
    """CREATE TABLE activity (
        id INTEGER PRIMARY KEY, at TEXT NOT NULL, who TEXT NOT NULL, what TEXT NOT NULL
    )""",
    """CREATE TABLE api_keys (
        id INTEGER PRIMARY KEY, name TEXT NOT NULL, hash TEXT NOT NULL UNIQUE,
        people INTEGER NOT NULL DEFAULT 0, created TEXT NOT NULL, last_used TEXT
    )""",
    "CREATE INDEX loans_by_book ON loans(book_id, issued)",
    "CREATE INDEX open_loans_by_due ON loans(due) WHERE returned IS NULL",
    "CREATE INDEX loans_by_issued ON loans(issued)",
    "CREATE INDEX reservations_by_book ON reservations(book_id, status)",
    "CREATE INDEX books_by_title ON books(title COLLATE NOCASE, id)",
    "CREATE INDEX books_by_category ON books(category)",
    "CREATE INDEX notices_by_member ON notices(member_id)",
], [
    "ALTER TABLE books ADD COLUMN description TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE books ADD COLUMN digital TEXT NOT NULL DEFAULT ''",  # file name in data/books
    "ALTER TABLE books ADD COLUMN digital_kind TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE users ADD COLUMN reader_size INTEGER NOT NULL DEFAULT 19",
    "ALTER TABLE users ADD COLUMN reader_theme TEXT NOT NULL DEFAULT 'light'",
    "ALTER TABLE settings ADD COLUMN payments TEXT NOT NULL DEFAULT 'off'",  # off, test, stripe
    "ALTER TABLE settings ADD COLUMN stripe_key TEXT NOT NULL DEFAULT ''",
    "ALTER TABLE settings ADD COLUMN stripe_webhook TEXT NOT NULL DEFAULT ''",
    """CREATE TABLE memberships (
        id INTEGER PRIMARY KEY,
        member_id INTEGER NOT NULL REFERENCES users(id),
        plan TEXT NOT NULL,
        amount INTEGER NOT NULL,               -- in US cents
        method TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'paid', 'cancelled', 'void')),
        created TEXT NOT NULL,
        paid TEXT,
        starts TEXT,
        ends TEXT,                             -- the first day without access
        ref TEXT NOT NULL UNIQUE,
        provider_id TEXT UNIQUE,               -- the payment's id at Stripe
        recorded_by TEXT NOT NULL DEFAULT ''
    )""",
    """CREATE TABLE shelves (
        member_id INTEGER NOT NULL REFERENCES users(id),
        book_id INTEGER NOT NULL REFERENCES books(id),
        shelf TEXT NOT NULL CHECK (shelf IN ('reading', 'saved', 'finished')),
        updated TEXT NOT NULL,
        PRIMARY KEY (member_id, book_id)
    )""",
    """CREATE TABLE progress (
        member_id INTEGER NOT NULL REFERENCES users(id),
        book_id INTEGER NOT NULL REFERENCES books(id),
        place TEXT NOT NULL,                   -- chapter:part of chapter, or a PDF page
        percent REAL NOT NULL,
        updated TEXT NOT NULL,
        PRIMARY KEY (member_id, book_id)
    )""",
    """CREATE TABLE bookmarks (
        id INTEGER PRIMARY KEY,
        member_id INTEGER NOT NULL REFERENCES users(id),
        book_id INTEGER NOT NULL REFERENCES books(id),
        place TEXT NOT NULL,
        percent REAL NOT NULL,
        label TEXT NOT NULL,
        UNIQUE (member_id, book_id, place)
    )""",
    "CREATE INDEX memberships_by_member ON memberships(member_id, status)",
    "CREATE INDEX memberships_by_paid ON memberships(paid)",
]]

# Copies on the shelf: total, minus copies on loan, minus copies held for collection.
AVAILABLE = """(b.copies
    - (SELECT COUNT(*) FROM loans WHERE book_id = b.id AND returned IS NULL)
    - (SELECT COUNT(*) FROM reservations WHERE book_id = b.id AND status = 'ready'))"""


class RuleError(Exception):
    """A lending rule said no. The message is shown to the person."""


def today():
    return date.today()


def now():
    return datetime.now().isoformat(" ", "seconds")


def connect(path):
    db = sqlite3.connect(path, isolation_level=None, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


def prepare(db):
    """Create the tables, or bring an older library file up to date."""
    db.executescript(SCHEMA)
    with transaction(db):
        done = db.execute("PRAGMA user_version").fetchone()[0]
        for number, steps in enumerate(MIGRATIONS[done:], done + 1):
            for step in steps:
                db.execute(step)
            db.execute(f"PRAGMA user_version = {number}")


@contextmanager
def transaction(db):
    """Take the write lock first, so two desks can't both lend the last copy."""
    db.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        db.execute("ROLLBACK")
        raise
    db.execute("COMMIT")


def get_settings(db):
    return db.execute("SELECT * FROM settings").fetchone()


def get_book(db, book_id):
    return db.execute(
        f"SELECT b.*, {AVAILABLE} AS available FROM books b WHERE b.id = ?", (book_id,)
    ).fetchone()


def get_member(db, member_id):
    return db.execute(
        "SELECT * FROM users WHERE id = ? AND role = 'member'", (member_id,)
    ).fetchone()


def days_late(due, on=None):
    return max(0, ((on or today()) - date.fromisoformat(due)).days)


def current_fine(loan, settings):
    """Fixed amount for a returned loan, amount so far for an open one."""
    if loan["returned"]:
        return loan["fine"]
    return days_late(loan["due"]) * settings["fine_per_day"]


def unpaid_fines(db, member_id):
    return db.execute(
        "SELECT COALESCE(SUM(fine), 0) FROM loans"
        " WHERE member_id = ? AND returned IS NOT NULL AND fine_paid IS NULL",
        (member_id,),
    ).fetchone()[0]


# --- Finding a member or a book from what was typed at the desk ---

def _one(rows, what, typed):
    if not rows:
        raise RuleError(f"No {what} matches “{typed}”.")
    if len(rows) > 1:
        raise RuleError(f"More than one {what} matches “{typed}”. Use the code instead.")
    return rows[0]["id"]


def find_member(db, typed):
    typed = typed.strip()
    code = re.fullmatch(r"[Mm]0*(\d{1,12})", typed)
    if code:
        rows = db.execute(
            "SELECT id FROM users WHERE role = 'member' AND id = ?", (int(code[1]),))
    else:
        rows = db.execute(
            "SELECT id FROM users WHERE role = 'member'"
            " AND (email = ? OR name = ? COLLATE NOCASE)", (typed, typed))
    return _one(rows.fetchall(), "member", typed)


def find_book(db, typed):
    typed = typed.strip()
    code = re.fullmatch(r"[Bb]0*(\d{1,12})", typed)
    if code:
        rows = db.execute(
            "SELECT id FROM books WHERE archived = 0 AND id = ?", (int(code[1]),))
    else:
        rows = db.execute(
            "SELECT id FROM books WHERE archived = 0"
            " AND (isbn = ? OR title = ? COLLATE NOCASE)", (clean_isbn(typed), typed))
    return _one(rows.fetchall(), "book", typed)


def clean_isbn(text):
    return re.sub(r"[\s-]", "", text).upper() or None


# --- Lending ---

def issue(db, book_id, member_id):
    with transaction(db):
        settings = get_settings(db)
        member, book = get_member(db, member_id), get_book(db, book_id)
        if not member or not member["active"]:
            raise RuleError("This member's account is not active.")
        if not book or book["archived"]:
            raise RuleError("This book is no longer in the catalogue.")
        open_loans = db.execute(
            "SELECT * FROM loans WHERE member_id = ? AND returned IS NULL", (member_id,)
        ).fetchall()
        if any(loan["book_id"] == book_id for loan in open_loans):
            raise RuleError(f"{member['name']} already has this book on loan.")
        if any(days_late(loan["due"]) for loan in open_loans):
            raise RuleError(f"{member['name']} has an overdue book. It must come back first.")
        if unpaid_fines(db, member_id):
            raise RuleError(f"{member['name']} has an unpaid fine. It must be paid first.")
        if len(open_loans) >= settings["max_loans"]:
            raise RuleError(
                f"{member['name']} is at the limit of {settings['max_loans']} books.")
        held = db.execute(
            "SELECT id FROM reservations"
            " WHERE book_id = ? AND member_id = ? AND status = 'ready'", (book_id, member_id)
        ).fetchone()
        if not held and book["available"] < 1:
            raise RuleError("No copy is free. All are on loan or held for someone else.")
        db.execute(
            "UPDATE reservations SET status = 'collected'"
            " WHERE book_id = ? AND member_id = ? AND status IN ('waiting', 'ready')",
            (book_id, member_id))
        due = today() + timedelta(days=settings["loan_days"])
        db.execute(
            "INSERT INTO loans (book_id, member_id, issued, due) VALUES (?, ?, ?, ?)",
            (book_id, member_id, today().isoformat(), due.isoformat()))
        return due


def return_loan(db, loan_id):
    """Close a loan and return the fine in cents."""
    with transaction(db):
        loan = _open_loan(db, loan_id)
        fine = current_fine(loan, get_settings(db))
        db.execute("UPDATE loans SET returned = ?, fine = ? WHERE id = ?",
                   (today().isoformat(), fine, loan_id))
        _hand_out_holds(db)
        return fine


def renew(db, loan_id):
    with transaction(db):
        loan, settings = _open_loan(db, loan_id), get_settings(db)
        member = get_member(db, loan["member_id"])
        if not member["active"]:
            raise RuleError("This member's account is not active.")
        if days_late(loan["due"]):
            raise RuleError("This loan is overdue, so it can't be renewed.")
        if loan["renewals"] >= settings["max_renewals"]:
            raise RuleError("This loan has no renewals left.")
        if db.execute("SELECT 1 FROM reservations WHERE book_id = ? AND status = 'waiting'",
                      (loan["book_id"],)).fetchone():
            raise RuleError("Someone is waiting for this book, so it can't be renewed.")
        due = date.fromisoformat(loan["due"]) + timedelta(days=settings["loan_days"])
        db.execute("UPDATE loans SET due = ?, renewals = renewals + 1 WHERE id = ?",
                   (due.isoformat(), loan_id))
        return due


def _open_loan(db, loan_id):
    loan = db.execute("SELECT * FROM loans WHERE id = ?", (loan_id,)).fetchone()
    if not loan or loan["returned"]:
        raise RuleError("This loan is already closed.")
    return loan


def pay_fine(db, loan_id):
    with transaction(db):
        changed = db.execute(
            "UPDATE loans SET fine_paid = ? WHERE id = ? AND returned IS NOT NULL"
            " AND fine > 0 AND fine_paid IS NULL", (today().isoformat(), loan_id)).rowcount
    if not changed:
        raise RuleError("There is no unpaid fine on this loan.")


# --- Reservations ---

def reserve(db, book_id, member_id):
    with transaction(db):
        member, book = get_member(db, member_id), get_book(db, book_id)
        if not member or not member["active"]:
            raise RuleError("This member's account is not active.")
        if not book or book["archived"]:
            raise RuleError("This book is no longer in the catalogue.")
        if db.execute("SELECT 1 FROM loans WHERE book_id = ? AND member_id = ?"
                      " AND returned IS NULL", (book_id, member_id)).fetchone():
            raise RuleError("This book is already on loan to this member.")
        if db.execute("SELECT 1 FROM reservations WHERE book_id = ? AND member_id = ?"
                      " AND status IN ('waiting', 'ready')", (book_id, member_id)).fetchone():
            raise RuleError("This member has already reserved this book.")
        if book["copies"] < 1:
            raise RuleError("The library has no printed copies of this book.")
        if book["available"] > 0:
            raise RuleError("A copy is on the shelf, so there is no need to reserve it.")
        db.execute("INSERT INTO reservations (book_id, member_id, created) VALUES (?, ?, ?)",
                   (book_id, member_id, today().isoformat()))


def cancel_reservation(db, reservation_id):
    with transaction(db):
        changed = db.execute(
            "UPDATE reservations SET status = 'cancelled'"
            " WHERE id = ? AND status IN ('waiting', 'ready')", (reservation_id,)).rowcount
        if not changed:
            raise RuleError("This reservation is already closed.")
        _hand_out_holds(db)


def refresh_holds(db):
    """Expire holds nobody collected. Writes only when there is something to do."""
    if db.execute("SELECT 1 FROM reservations WHERE status = 'ready' AND expires < ?",
                  (today().isoformat(),)).fetchone():
        with transaction(db):
            _hand_out_holds(db)


def _hand_out_holds(db):
    """Give free copies to the people waiting, longest wait first."""
    db.execute("UPDATE reservations SET status = 'expired'"
               " WHERE status = 'ready' AND expires < ?", (today().isoformat(),))
    expires = today() + timedelta(days=get_settings(db)["hold_days"])
    for row in db.execute(
            "SELECT id, book_id FROM reservations WHERE status = 'waiting' ORDER BY id").fetchall():
        if get_book(db, row["book_id"])["available"] > 0:
            db.execute("UPDATE reservations SET status = 'ready', expires = ? WHERE id = ?",
                       (expires.isoformat(), row["id"]))
            held = db.execute("SELECT r.member_id, b.title FROM reservations r"
                              " JOIN books b ON b.id = r.book_id WHERE r.id = ?",
                              (row["id"],)).fetchone()
            notify(db, held["member_id"], f"hold:{row['id']}", "Your reserved book is ready",
                    f"“{held['title']}” is held for you until {expires:%d %b %Y}.")


# --- Catalogue and accounts ---

BOOK_FIELDS = ("title", "author", "isbn", "category", "publisher", "year", "shelf", "copies",
               "description")


def save_book(db, values, book_id=None):
    row = [values[f] for f in BOOK_FIELDS]
    try:
        with transaction(db):
            if book_id is None:
                marks = ", ".join("?" * len(BOOK_FIELDS))
                return db.execute(
                    f"INSERT INTO books ({', '.join(BOOK_FIELDS)}) VALUES ({marks})", row
                ).lastrowid
            book = get_book(db, book_id)
            in_use = book["copies"] - book["available"]
            if values["copies"] < in_use:
                raise RuleError(
                    f"{in_use} copies are on loan or on hold, so the total can't be lower.")
            sets = ", ".join(f"{f} = ?" for f in BOOK_FIELDS)
            db.execute(f"UPDATE books SET {sets} WHERE id = ?", (*row, book_id))
            _hand_out_holds(db)
            return book_id
    except sqlite3.IntegrityError:
        raise RuleError("Another book already uses this ISBN.") from None


def archive_book(db, book_id):
    """Remove from the catalogue but keep the loan history."""
    with transaction(db):
        if db.execute("SELECT 1 FROM loans WHERE book_id = ? AND returned IS NULL",
                      (book_id,)).fetchone():
            raise RuleError("A copy is still on loan. Take it back first.")
        db.execute("UPDATE reservations SET status = 'cancelled'"
                   " WHERE book_id = ? AND status IN ('waiting', 'ready')", (book_id,))
        # The ISBN is freed so that the book can be added again later.
        db.execute("UPDATE books SET archived = 1, isbn = NULL WHERE id = ?", (book_id,))


def save_user(db, role, values, password_hash=None, user_id=None):
    row = [values["name"], values["email"], values.get("phone", ""), values.get("address", "")]
    try:
        with transaction(db):
            if user_id is None:
                return db.execute(
                    "INSERT INTO users (name, email, phone, address, role, password_hash, joined)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (*row, role, password_hash, today().isoformat())).lastrowid
            db.execute("UPDATE users SET name = ?, email = ?, phone = ?, address = ?,"
                       " password_hash = COALESCE(?, password_hash) WHERE id = ? AND role = ?",
                       (*row, password_hash, user_id, role))
            return user_id
    except sqlite3.IntegrityError:
        raise RuleError("Another account already uses this email.") from None


def set_active(db, user_id, active):
    with transaction(db):
        if not active:
            if db.execute("SELECT 1 FROM loans WHERE member_id = ? AND returned IS NULL",
                          (user_id,)).fetchone():
                raise RuleError("This member still has books on loan. Take them back first.")
            db.execute("UPDATE reservations SET status = 'cancelled'"
                       " WHERE member_id = ? AND status IN ('waiting', 'ready')", (user_id,))
        db.execute("UPDATE users SET active = ?, pending = 0 WHERE id = ?",
                   (int(active), user_id))
        _hand_out_holds(db)


def sign_up(db, values, password_hash):
    """A person asks for a member account. It works once a librarian approves it."""
    if db.execute("SELECT COUNT(*) FROM users WHERE pending = 1").fetchone()[0] >= 100:
        raise RuleError("Too many requests are waiting. Please ask a librarian.")
    try:
        db.execute("INSERT INTO users (name, email, phone, address, role, password_hash,"
                   " joined, active, pending) VALUES (?, ?, ?, ?, 'member', ?, ?, 0, 1)",
                   (values["name"], values["email"], values["phone"], values["address"],
                    password_hash, today().isoformat()))
    except sqlite3.IntegrityError:
        raise RuleError("This email already has an account. Ask a librarian for help.") from None


def decline_sign_up(db, user_id):
    if not db.execute("DELETE FROM users WHERE id = ? AND pending = 1", (user_id,)).rowcount:
        raise RuleError("This request is already closed.")


# --- Ordering books ---

def place_order(db, values):
    fields = ("book_id", "title", "author", "isbn", "category", "supplier", "quantity", "cost")
    db.execute(f"INSERT INTO orders ({', '.join(fields)}, ordered)"
               f" VALUES ({', '.join('?' * len(fields))}, ?)",
               (*[values[f] for f in fields], today().isoformat()))


def _close_order(db, order_id, status):
    order = db.execute("SELECT * FROM orders WHERE id = ? AND status = 'ordered'",
                       (order_id,)).fetchone()
    if not order:
        raise RuleError("This order is already closed.")
    db.execute("UPDATE orders SET status = ?, closed = ? WHERE id = ?",
               (status, today().isoformat(), order_id))
    return order


def cancel_order(db, order_id):
    with transaction(db):
        return _close_order(db, order_id, "cancelled")


def receive_order(db, order_id):
    """Put the ordered copies in the catalogue and return the book's id."""
    with transaction(db):
        order = _close_order(db, order_id, "received")
        book = db.execute("SELECT id FROM books WHERE archived = 0 AND (id = ? OR isbn = ?)"
                          " ORDER BY id = ? DESC",
                          (order["book_id"], order["isbn"], order["book_id"])).fetchone()
        if book:
            book_id = book["id"]
            db.execute("UPDATE books SET copies = copies + ? WHERE id = ?",
                       (order["quantity"], book_id))
        else:
            book_id = db.execute(
                "INSERT INTO books (title, author, isbn, category, copies) VALUES (?, ?, ?, ?, ?)",
                (order["title"], order["author"], order["isbn"], order["category"],
                 order["quantity"])).lastrowid
        db.execute("UPDATE orders SET book_id = ? WHERE id = ?", (book_id, order_id))
        _hand_out_holds(db)
        return book_id


def reorder_list(db):
    """Books that need more copies: people waiting, too few copies, or popular and all out."""
    since = (today() - timedelta(days=90)).isoformat()
    return db.execute(f"""
        SELECT * FROM (
            SELECT b.id, b.title, b.author, b.copies, {AVAILABLE} AS available,
                (SELECT COUNT(*) FROM reservations WHERE book_id = b.id
                    AND status = 'waiting') AS waiting,
                (SELECT COUNT(*) FROM loans WHERE book_id = b.id AND issued >= ?) AS recent,
                (SELECT COALESCE(SUM(quantity), 0) FROM orders WHERE book_id = b.id
                    AND status = 'ordered') AS on_order
            FROM books b WHERE b.archived = 0 AND NOT (b.copies = 0 AND b.digital <> ''))
        WHERE waiting > 0 OR copies < ? OR (available < 1 AND recent >= 3)
        ORDER BY waiting DESC, recent DESC, title LIMIT 100""",
        (since, get_settings(db)["min_copies"])).fetchall()


# --- Bringing in lists from other systems ---

def import_books(db, books):
    """Add checked books in one go. Books whose ISBN is already here are skipped."""
    added = 0
    with transaction(db):
        for book in books:
            added += db.execute(
                f"INSERT OR IGNORE INTO books ({', '.join(BOOK_FIELDS)})"
                f" VALUES ({', '.join('?' * len(BOOK_FIELDS))})",
                [book[f] for f in BOOK_FIELDS]).rowcount
    return added


def import_members(db, members):
    added = 0
    with transaction(db):
        for m in members:
            added += db.execute(
                "INSERT OR IGNORE INTO users (role, name, email, phone, address, joined)"
                " VALUES ('member', ?, ?, ?, ?, ?)",
                (m["name"], m["email"], m["phone"], m["address"], today().isoformat())).rowcount
    return added


# --- Keys for other programs ---

def new_api_key(db, name, people):
    """Only a hash is stored, so the key can be shown just once."""
    key = "lib_" + secrets.token_urlsafe(32)
    db.execute("INSERT INTO api_keys (name, hash, people, created) VALUES (?, ?, ?, ?)",
               (name, _key_hash(key), int(people), today().isoformat()))
    return key


def check_api_key(db, key):
    row = db.execute("SELECT * FROM api_keys WHERE hash = ?", (_key_hash(key),)).fetchone()
    if row and row["last_used"] != today().isoformat():
        db.execute("UPDATE api_keys SET last_used = ? WHERE id = ?",
                   (today().isoformat(), row["id"]))
    return row


def _key_hash(key):
    return hashlib.sha256(key.encode()).hexdigest()


# --- Activity log ---

def log(db, who, what):
    db.execute("INSERT INTO activity (at, who, what) VALUES (?, ?, ?)",
               (now(), who, what))


# --- Notices ---

def notify(db, member_id, key, subject, body):
    settings = get_settings(db)
    member = get_member(db, member_id)
    email = "waiting" if settings["smtp_host"] and member["email_notices"] else "none"
    db.execute("INSERT OR IGNORE INTO notices (member_id, key, created, subject, body, email)"
               " VALUES (?, ?, ?, ?, ?, ?)",
               (member_id, key, today().isoformat(), subject, body, email))


def make_notices(db):
    """Remind before the due date, then on the first day late and every week after."""
    settings, day = get_settings(db), today()
    soon = (day + timedelta(days=settings["remind_days"])).isoformat()
    with transaction(db):
        for loan in db.execute("SELECT l.*, b.title FROM loans l JOIN books b ON b.id = l.book_id"
                               " WHERE l.returned IS NULL AND l.due <= ?", (soon,)).fetchall():
            due, late = f"{date.fromisoformat(loan['due']):%d %b %Y}", days_late(loan["due"])
            if late:
                fine = f"{settings['currency']}{current_fine(loan, settings) / 100:,.2f}"
                notify(db, loan["member_id"], f"late:{loan['id']}:{loan['due']}:{(late - 1) // 7}",
                        "A book is overdue",
                        f"“{loan['title']}” was due on {due}. Please bring it back."
                        f" The fine was {fine} on {day:%d %b %Y}.")
            elif settings["remind_days"]:
                notify(db, loan["member_id"], f"soon:{loan['id']}:{loan['due']}",
                        "A book is due soon", f"“{loan['title']}” is due on {due}.")


def add_sample_data(db):
    """Example books, members and loans for trying the system out."""
    books = [
        ("Things Fall Apart", "Chinua Achebe", "Fiction", 1958, "F-01", 3),
        ("Pride and Prejudice", "Jane Austen", "Fiction", 1813, "F-01", 2),
        ("One Hundred Years of Solitude", "Gabriel García Márquez", "Fiction", 1967, "F-02", 1),
        ("The Hobbit", "J. R. R. Tolkien", "Fantasy", 1937, "F-04", 2),
        ("A Wizard of Earthsea", "Ursula K. Le Guin", "Fantasy", 1968, "F-04", 1),
        ("A Brief History of Time", "Stephen Hawking", "Science", 1988, "S-01", 2),
        ("Silent Spring", "Rachel Carson", "Science", 1962, "S-02", 1),
        ("The Selfish Gene", "Richard Dawkins", "Science", 1976, "S-02", 2),
        ("The C Programming Language", "Brian Kernighan, Dennis Ritchie", "Computing", 1978, "C-01", 2),
        ("The Mythical Man-Month", "Frederick Brooks", "Computing", 1975, "C-01", 1),
        ("The Diary of a Young Girl", "Anne Frank", "History", 1947, "H-01", 2),
        ("Long Walk to Freedom", "Nelson Mandela", "History", 1994, "H-02", 1),
    ]
    members = ["Amara Example", "Bo Example", "Chloe Example", "Dev Example"]
    with transaction(db):
        b = [db.execute("INSERT INTO books (title, author, category, year, shelf, copies)"
                        " VALUES (?, ?, ?, ?, ?, ?)", row).lastrowid for row in books]
        m = [db.execute("INSERT INTO users (role, name, email, joined) VALUES ('member', ?, ?, ?)",
                        (name, f"{name.split()[0].lower()}@example.com", _ago(60))).lastrowid
             for name in members]
        # book, member, issued days ago, due days ago, returned days ago
        for book, member, issued, due, back in [
                (3, 0, 40, 26, 30), (0, 1, 38, 24, 26), (5, 2, 35, 21, 22), (3, 2, 30, 16, 18),
                (8, 3, 28, 14, 15), (3, 1, 5, -9, None), (2, 0, 19, 5, None),
                (8, 3, 3, -11, None), (10, 2, 12, -2, None)]:
            db.execute("INSERT INTO loans (book_id, member_id, issued, due, returned)"
                       " VALUES (?, ?, ?, ?, ?)",
                       (b[book], m[member], _ago(issued), _ago(due),
                        None if back is None else _ago(back)))
        db.execute("INSERT INTO reservations (book_id, member_id, created) VALUES (?, ?, ?)",
                   (b[2], m[3], _ago(2)))


def _ago(days):
    return (today() - timedelta(days=days)).isoformat()
