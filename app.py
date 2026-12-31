"""Library Management System: the web app. Run with: python app.py"""
import csv
import hashlib
import hmac
import io
import os
import re
import secrets
import smtplib
import tempfile
import threading
import time
from datetime import date, timedelta
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from flask import (Flask, Response, abort, current_app, flash, g, jsonify, redirect,
                   render_template, request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import jobs
import library as lib
from library import RuleError

PAGE_SIZE = 25
MIN_PASSWORD = 8
ROUTES = []


def create_app(data_dir=None):
    data = Path(data_dir or Path(__file__).parent / "data")
    data.mkdir(parents=True, exist_ok=True)
    key_file = data / "secret.key"
    if not key_file.exists():
        key_file.write_text(secrets.token_hex(32))

    app = Flask(__name__)
    app.config.update(SECRET_KEY=key_file.read_text(), DATABASE=str(data / "library.db"),
                      SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=10 * 1024 * 1024)
    db = lib.connect(app.config["DATABASE"])
    lib.prepare(db)
    db.close()

    app.extensions["throttle"] = Throttle()
    app.before_request(before_request)
    app.teardown_appcontext(close_db)
    app.register_error_handler(RuleError, on_rule_error)
    for code in (400, 403, 404, 413):
        app.register_error_handler(code, on_http_error)
    app.context_processor(lambda: {
        "me": g.get("user"), "settings": g.get("settings"), "csrf": csrf_token,
        "today": lib.today().isoformat(), "days_late": lib.days_late,
        "fine_of": lambda loan: lib.current_fine(loan, g.settings)})
    app.jinja_env.filters.update(
        money=lambda cents: f"{g.settings['currency']}{cents / 100:,.2f}",
        day=lambda text: f"{date.fromisoformat(text):%d %b %Y}" if text else "",
        mcode=lambda n: f"M{n:04d}", bcode=lambda n: f"B{n:04d}")
    for rule, view, options in ROUTES:
        app.add_url_rule(rule, view.__name__, view, **options)
    return app


# --- Request plumbing ---

def get_db():
    if "db" not in g:
        g.db = lib.connect(current_app.config["DATABASE"])
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def rows(sql, *params):
    return get_db().execute(sql, params).fetchall()


def value(sql, *params):
    return get_db().execute(sql, params).fetchone()[0]


def csrf_token():
    if "csrf" not in session:
        session["csrf"] = secrets.token_urlsafe(24)
    return session["csrf"]


def password_stamp(user):
    """Changes with the password, so a new password signs out old sessions."""
    return hashlib.sha256((user["password_hash"] or "").encode()).hexdigest()[:16]


def sign_in(user):
    session.clear()
    session["user"] = user["id"]
    session["stamp"] = password_stamp(user)


def has_librarian():
    return get_db().execute("SELECT 1 FROM users WHERE role = 'librarian'").fetchone()


def done(message, record=None):
    """Tell the person it worked, and record what staff did in the activity log."""
    flash(message, "ok")
    if g.user and g.user["role"] == "librarian":
        lib.log(get_db(), g.user["name"], record or message)


class Throttle:
    """After five wrong passwords, an email has to wait five minutes."""
    LIMIT, WAIT = 5, 300

    def __init__(self):
        self.failures, self.lock = {}, threading.Lock()

    def _recent(self, email):
        return [t for t in self.failures.get(email, []) if t > time.monotonic() - self.WAIT]

    def blocked(self, email):
        with self.lock:
            return len(self._recent(email)) >= self.LIMIT

    def failed(self, email):
        with self.lock:
            if len(self.failures) > 5000:
                self.failures = {e: self._recent(e) for e in self.failures if self._recent(e)}
            self.failures[email] = self._recent(email) + [time.monotonic()]

    def clear(self, email):
        with self.lock:
            self.failures.pop(email, None)


def before_request():
    if request.endpoint == "static":
        return None
    db = get_db()
    g.settings = lib.get_settings(db)
    g.user = None
    if request.path.startswith("/api/"):
        # Other programs send a key instead of signing in, and can only read.
        kind, _, key = request.headers.get("Authorization", "").partition(" ")
        g.api_key = lib.check_api_key(db, key.strip()) if kind.lower() == "bearer" else None
        if not g.api_key:
            return jsonify(error="Send a valid key as: Authorization: Bearer <key>"), 401
        return None
    if "user" in session:
        user = db.execute("SELECT * FROM users WHERE id = ? AND active = 1",
                          (session["user"],)).fetchone()
        if user and session.get("stamp") == password_stamp(user):
            g.user = user
        else:
            session.clear()
    if request.method == "POST" and not hmac.compare_digest(
            request.form.get("csrf", "").encode(), csrf_token().encode()):
        abort(400, "This form has expired. Go back, reload the page and try again.")
    if not has_librarian() and request.endpoint != "setup":
        return redirect(url_for("setup"))
    lib.refresh_holds(db)
    return None


def on_rule_error(error):
    flash(str(error), "error")
    return go_back()


def go_back():
    """Return to the page the form was on, if it was one of ours."""
    parts = urlsplit(request.referrer or "")
    if parts.netloc == request.host and parts.path.startswith("/"):
        path = "/" + parts.path.lstrip("/")
        return redirect(path + (f"?{parts.query}" if parts.query else ""))
    return redirect(url_for("home"))


def on_http_error(error):
    if request.path.startswith("/api/"):
        return jsonify(error=error.description), error.code
    return render_template("error.html", error=error), error.code


def route(rule, *, role=None, methods=("GET",)):
    """Register a page. role: None = everyone, 'any' = signed in, 'librarian' = staff,
    'admin' = librarians who can also change settings and accounts of other staff."""
    def decorate(view):
        @wraps(view)
        def guarded(**kwargs):
            if role and not g.user:
                return redirect(url_for("login"))
            if role in ("librarian", "admin") and g.user["role"] != "librarian":
                abort(403)
            if role == "admin" and not g.user["admin"]:
                abort(403)
            return view(**kwargs)
        ROUTES.append((rule, guarded, {"methods": list(methods)}))
        return view
    return decorate


def paginate(select, where, params, order):
    """Fetch one page of rows. One extra row tells us if there is a next page."""
    page = max(1, min(request.args.get("page", 1, type=int), 1_000_000))
    found = rows(f"{select} WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
                 *params, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE)
    return found[:PAGE_SIZE], page, len(found) > PAGE_SIZE


def like(text):
    text = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{text}%"


# --- Reading forms ---

def field(name, label, required=False, limit=200):
    text = " ".join(request.form.get(name, "").split())
    if required and not text:
        raise RuleError(f"{label} is required.")
    if len(text) > limit:
        raise RuleError(f"{label} is too long.")
    return text


def number(name, label, low, high, required=True):
    text = field(name, label, required)
    if not text:
        return None
    if not (text.isascii() and text.isdigit() and len(text) < 10 and low <= int(text) <= high):
        raise RuleError(f"{label} must be a whole number from {low} to {high}.")
    return int(text)


def money_field(name, label, required=True):
    text = field(name, label, required) or "0"
    try:
        cents = round(float(text) * 100)
        if not 0 <= cents <= 10_000_000:
            raise ValueError
    except (ValueError, OverflowError):
        raise RuleError(f"{label} must be an amount such as 0.25.") from None
    return cents


def new_password(name="password", required=True):
    text = request.form.get(name, "")
    if not text and not required:
        return None
    if not MIN_PASSWORD <= len(text) <= 200:
        raise RuleError(f"The password must have at least {MIN_PASSWORD} characters.")
    return generate_password_hash(text)


def check_email(email):
    if not re.fullmatch(r"[^@\s<>,;]+@[^@\s<>,;]+", email):
        raise RuleError("Enter a valid email address.")


def person_fields():
    email = field("email", "Email", True)
    check_email(email)
    return {"name": field("name", "Name", True), "email": email,
            "phone": field("phone", "Phone"), "address": field("address", "Address")}


# --- Signing in ---

@route("/setup", methods=("GET", "POST"))
def setup():
    if has_librarian():
        return redirect(url_for("home"))
    if request.method == "POST":
        db = get_db()
        try:
            name = field("library_name", "Library name", True)
            user_id = lib.save_user(db, "librarian", person_fields(), new_password())
        except RuleError as error:
            flash(str(error), "error")
            return render_template("setup.html"), 422
        db.execute("UPDATE users SET admin = 1 WHERE id = ?", (user_id,))
        db.execute("UPDATE settings SET library_name = ?", (name,))
        if request.form.get("samples"):
            lib.add_sample_data(db)
            lib.make_notices(db)
        sign_in(db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())
        flash("Your library is ready.", "ok")
        return redirect(url_for("home"))
    return render_template("setup.html")


@route("/login", methods=("GET", "POST"))
def login():
    if g.user:
        return redirect(url_for("home"))
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        throttle = current_app.extensions["throttle"]
        if throttle.blocked(email):
            flash("Too many wrong passwords. Wait five minutes and try again.", "error")
            return render_template("login.html"), 429
        user = get_db().execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        right = user and user["password_hash"] and check_password_hash(
            user["password_hash"], request.form.get("password", ""))
        if right and user["active"]:
            throttle.clear(email)
            sign_in(user)
            return redirect(url_for("home"))
        if right and user["pending"]:
            flash("A librarian has not approved your account yet.", "error")
        else:
            throttle.failed(email)
            flash("The email or password is wrong.", "error")
        return render_template("login.html"), 401
    return render_template("login.html")


@route("/join", methods=("GET", "POST"))
def join():
    """Members ask for their own account. A librarian approves it."""
    if g.user or not g.settings["allow_signup"]:
        return redirect(url_for("home"))
    if request.method == "POST":
        try:
            lib.sign_up(get_db(), person_fields(), new_password())
        except RuleError as error:
            flash(str(error), "error")
            return render_template("join.html"), 422
        flash("Thank you. You can sign in once a librarian approves your account.", "ok")
        return redirect(url_for("login"))
    return render_template("join.html")


@route("/logout", methods=("POST",))
def logout():
    session.clear()
    return redirect(url_for("login"))


@route("/password", role="any", methods=("GET", "POST"))
def password():
    if request.method == "POST":
        if not check_password_hash(g.user["password_hash"], request.form.get("current", "")):
            raise RuleError("Your current password is wrong.")
        get_db().execute("UPDATE users SET password_hash = ? WHERE id = ?",
                         (new_password(), g.user["id"]))
        sign_in(rows("SELECT * FROM users WHERE id = ?", g.user["id"])[0])
        done("Password changed.")
        return redirect(url_for("home"))
    return render_template("password.html")


# --- Dashboard and lending desk ---

LOANS = """SELECT l.*, b.title, b.author, u.name AS member FROM loans l
    JOIN books b ON b.id = l.book_id JOIN users u ON u.id = l.member_id"""
RESERVATIONS = """SELECT r.*, b.title, u.name AS member FROM reservations r
    JOIN books b ON b.id = r.book_id JOIN users u ON u.id = r.member_id"""


@route("/", role="any")
def home():
    if g.user["role"] == "member":
        return member_page(g.user)
    now = lib.today().isoformat()
    stats = {
        "titles": value("SELECT COUNT(*) FROM books WHERE archived = 0"),
        "members": value("SELECT COUNT(*) FROM users WHERE role = 'member' AND active = 1"),
        "on_loan": value("SELECT COUNT(*) FROM loans WHERE returned IS NULL"),
        "overdue": value("SELECT COUNT(*) FROM loans WHERE returned IS NULL AND due < ?", now),
    }
    return render_template(
        "dashboard.html", stats=stats,
        pending=value("SELECT COUNT(*) FROM users WHERE pending = 1"),
        reorder=len(lib.reorder_list(get_db())),
        due=rows(f"{LOANS} WHERE l.returned IS NULL ORDER BY l.due, l.id LIMIT 8"),
        ready=rows(f"{RESERVATIONS} WHERE r.status = 'ready' ORDER BY r.expires LIMIT 8"))


@route("/desk", role="librarian", methods=("GET", "POST"))
def desk():
    if request.method == "POST":
        db = get_db()
        try:
            member_id = lib.find_member(db, field("member", "Member", True))
            book_id = lib.find_book(db, field("book", "Book", True))
            due = lib.issue(db, book_id, member_id)
        except RuleError as error:
            flash(str(error), "error")
            return desk_page(422)
        done(f"Issued “{lib.get_book(db, book_id)['title']}” to "
             f"{lib.get_member(db, member_id)['name']}. Due {due:%d %b %Y}.")
        # Keep the member filled in, because people often borrow several books.
        return redirect(url_for("desk", member=f"M{member_id:04d}"))
    return desk_page()


def desk_page(status=200):
    return render_template(
        "desk.html",
        members=rows("SELECT id, name FROM users WHERE role = 'member' AND active = 1"
                     " ORDER BY name LIMIT 2000"),
        books=rows("SELECT id, title, author FROM books WHERE archived = 0"
                   " ORDER BY title LIMIT 5000")), status


@route("/loans", role="librarian")
def loans():
    show = request.args.get("show", "open")
    q = request.args.get("q", "").strip()
    where, params, order = {
        "open": ("l.returned IS NULL", [], "l.due, l.id"),
        "overdue": ("l.returned IS NULL AND l.due < ?", [lib.today().isoformat()], "l.due, l.id"),
        "returned": ("l.returned IS NOT NULL", [], "l.returned DESC, l.id DESC"),
        "fines": ("l.returned IS NOT NULL AND l.fine > 0 AND l.fine_paid IS NULL", [],
                  "l.returned, l.id"),
    }.get(show) or abort(404)
    if q:
        where += " AND (b.title LIKE ? ESCAPE '\\' OR u.name LIKE ? ESCAPE '\\')"
        params += [like(q)] * 2
    found, page, more = paginate(LOANS, where, params, order)
    return render_template("loans.html", loans=found, page=page, more=more, show=show, q=q)


@route("/loans/<int:loan_id>/return", role="librarian", methods=("POST",))
def return_loan(loan_id):
    fine = lib.return_loan(get_db(), loan_id)
    loan = rows(f"{LOANS} WHERE l.id = ?", loan_id)[0]
    lib.log(get_db(), g.user["name"], f"Took back “{loan['title']}” from {loan['member']}.")
    if fine:
        flash(f"Book returned late. The fine is {g.settings['currency']}{fine / 100:,.2f}.",
              "error")
    else:
        flash("Book returned.", "ok")
    held = rows(f"{RESERVATIONS} WHERE r.status = 'ready' AND r.book_id ="
                " (SELECT book_id FROM loans WHERE id = ?) ORDER BY r.id DESC LIMIT 1", loan_id)
    if held:
        flash(f"Keep a copy at the desk: it is on hold for {held[0]['member']}.", "ok")
    return go_back()


@route("/loans/<int:loan_id>/renew", role="any", methods=("POST",))
def renew_loan(loan_id):
    own_or_staff("loans", loan_id)
    due = lib.renew(get_db(), loan_id)
    loan = rows(f"{LOANS} WHERE l.id = ?", loan_id)[0]
    done(f"Renewed. The new due date is {due:%d %b %Y}.",
         f"Renewed “{loan['title']}” for {loan['member']} until {due:%d %b %Y}.")
    return go_back()


@route("/loans/<int:loan_id>/pay", role="librarian", methods=("POST",))
def pay_fine(loan_id):
    lib.pay_fine(get_db(), loan_id)
    loan = rows(f"{LOANS} WHERE l.id = ?", loan_id)[0]
    done("Fine marked as paid.", f"Marked the fine of {loan['fine'] / 100:,.2f} for"
         f" “{loan['title']}” as paid by {loan['member']}.")
    return go_back()


def own_or_staff(table, row_id):
    """Members may only touch their own loans and reservations."""
    row = get_db().execute(f"SELECT member_id FROM {table} WHERE id = ?", (row_id,)).fetchone()
    if not row or (g.user["role"] != "librarian" and row["member_id"] != g.user["id"]):
        abort(404)


# --- Reservations ---

@route("/reservations", role="librarian")
def reservations():
    return render_template("reservations.html", reservations=rows(
        f"{RESERVATIONS} WHERE r.status IN ('waiting', 'ready') ORDER BY r.status, r.id"))


@route("/books/<int:book_id>/reserve", role="any", methods=("POST",))
def reserve(book_id):
    db = get_db()
    if g.user["role"] == "librarian":
        member_id = lib.find_member(db, field("member", "Member", True))
    else:
        member_id = g.user["id"]
    lib.reserve(db, book_id, member_id)
    done("Reserved. The next copy that comes back will be held.",
         f"Reserved “{lib.get_book(db, book_id)['title']}” for"
         f" {lib.get_member(db, member_id)['name']}.")
    return go_back()


@route("/reservations/<int:reservation_id>/cancel", role="any", methods=("POST",))
def cancel_reservation(reservation_id):
    own_or_staff("reservations", reservation_id)
    lib.cancel_reservation(get_db(), reservation_id)
    held = rows(f"{RESERVATIONS} WHERE r.id = ?", reservation_id)[0]
    done("Reservation cancelled.",
         f"Cancelled {held['member']}'s reservation of “{held['title']}”.")
    return go_back()


# --- Books ---

SORTS = {
    "title": ("Title", "b.title COLLATE NOCASE, b.id"),
    "author": ("Author", "b.author COLLATE NOCASE, b.title COLLATE NOCASE, b.id"),
    "popular": ("Most borrowed",
                "(SELECT COUNT(*) FROM loans WHERE book_id = b.id) DESC, b.title, b.id"),
    "newest": ("Newest in the library", "b.id DESC"),
    "year": ("Year published", "b.year DESC, b.title, b.id"),
}


def book_filter(args):
    """Turn search boxes into SQL. Every word must appear somewhere in the book's details."""
    where, params = "b.archived = 0", []
    q = args.get("q", "").strip()[:200]
    isbn = lib.clean_isbn(q)
    if isbn and re.fullmatch(r"\d{9}[\dX]|\d{13}", isbn):
        where += " AND b.isbn = ?"
        params.append(isbn)
    else:
        for word in q.split():
            where += (" AND (b.title || ' ' || b.author || ' ' || b.category || ' ' ||"
                      " b.publisher || ' ' || COALESCE(b.isbn, '')) LIKE ? ESCAPE '\\'")
            params.append(like(word))
    if args.get("category"):
        where += " AND b.category = ?"
        params.append(args["category"])
    for name, sign in (("from", ">="), ("to", "<=")):
        if (args.get(name) or "").isdecimal() and len(args[name]) < 5:
            where += f" AND b.year {sign} ?"
            params.append(int(args[name]))
    if args.get("free"):
        where += f" AND {lib.AVAILABLE} > 0"
    return where, params


@route("/books", role="any")
def books():
    sort = request.args.get("sort", "title")
    found, page, more = paginate(f"SELECT b.*, {lib.AVAILABLE} AS available FROM books b",
                                 *book_filter(request.args), SORTS.get(sort, SORTS["title"])[1])
    return render_template("books.html", books=found, page=page, more=more, sort=sort,
                           sorts=SORTS, categories=categories())


def categories():
    return [r[0] for r in rows("SELECT DISTINCT category FROM books"
                               " WHERE archived = 0 AND category <> '' ORDER BY category")]


def book_or_404(book_id):
    found = lib.get_book(get_db(), book_id)
    if not found or found["archived"]:
        abort(404)
    return found


@route("/books/<int:book_id>", role="any")
def book(book_id):
    found = book_or_404(book_id)
    staff = g.user["role"] == "librarian"
    return render_template(
        "book.html", book=found,
        waiting=value("SELECT COUNT(*) FROM reservations WHERE book_id = ?"
                      " AND status = 'waiting'", book_id),
        loans=rows(f"{LOANS} WHERE l.book_id = ? ORDER BY l.returned IS NOT NULL,"
                   " l.id DESC LIMIT 20", book_id) if staff else [])


@route("/books/new", role="librarian", methods=("GET", "POST"))
def new_book():
    return book_form(None)


@route("/books/<int:book_id>/edit", role="librarian", methods=("GET", "POST"))
def edit_book(book_id):
    return book_form(book_or_404(book_id))


def book_form(existing):
    status, values = 200, existing or {"copies": 1}
    if request.method == "POST":
        values, status = request.form, 422
        try:
            isbn = lib.clean_isbn(field("isbn", "ISBN"))
            book_id = lib.save_book(get_db(), {
                "title": field("title", "Title", True), "author": field("author", "Author", True),
                "isbn": isbn, "category": field("category", "Category"),
                "publisher": field("publisher", "Publisher"),
                "year": number("year", "Year", 1, 2100, required=False),
                "shelf": field("shelf", "Shelf"),
                "copies": number("copies", "Copies", 1, 10_000),
            }, existing["id"] if existing else None)
        except RuleError as error:
            flash(str(error), "error")
        else:
            done("Book saved.", f"Saved the book “{field('title', 'Title')}”.")
            return redirect(url_for("book", book_id=book_id))
    return render_template("book_form.html", existing=existing, values=values,
                           categories=categories()), status


@route("/books/<int:book_id>/remove", role="librarian", methods=("POST",))
def remove_book(book_id):
    found = book_or_404(book_id)
    lib.archive_book(get_db(), book_id)
    done("Book removed from the catalogue.", f"Removed the book “{found['title']}”.")
    return redirect(url_for("books"))


# --- Members ---

@route("/members", role="librarian")
def members():
    q = request.args.get("q", "").strip()
    where, params = "u.role = 'member'", []
    if q:
        where += (" AND (u.name LIKE ? ESCAPE '\\' OR u.email LIKE ? ESCAPE '\\'"
                  " OR u.phone LIKE ? ESCAPE '\\')")
        params = [like(q)] * 3
    found, page, more = paginate(
        "SELECT u.*, (SELECT COUNT(*) FROM loans WHERE member_id = u.id"
        " AND returned IS NULL) AS on_loan FROM users u",
        where, params, "u.pending DESC, u.active DESC, u.name COLLATE NOCASE, u.id")
    return render_template("members.html", members=found, page=page, more=more, q=q)


def member_or_404(member_id):
    return lib.get_member(get_db(), member_id) or abort(404)


@route("/members/<int:member_id>", role="librarian")
def member(member_id):
    return member_page(member_or_404(member_id))


def member_page(person):
    history = rows(f"{LOANS} WHERE l.member_id = ? AND l.returned IS NOT NULL"
                   " ORDER BY l.fine > 0 AND l.fine_paid IS NULL DESC, l.id DESC LIMIT 50",
                   person["id"])
    return render_template(
        "member.html", person=person, history=history,
        loans=rows(f"{LOANS} WHERE l.member_id = ? AND l.returned IS NULL ORDER BY l.due",
                   person["id"]),
        reservations=rows(f"{RESERVATIONS} WHERE r.member_id = ?"
                          " AND r.status IN ('waiting', 'ready') ORDER BY r.id", person["id"]),
        owed=lib.unpaid_fines(get_db(), person["id"]),
        suggestions=suggestions(person) if g.user["role"] == "member" else [],
        notices=rows("SELECT * FROM notices WHERE member_id = ? AND (seen = 0 OR ?)"
                     " ORDER BY id DESC LIMIT 20", person["id"], g.user["role"] == "librarian"))


@route("/members/new", role="librarian", methods=("GET", "POST"))
def new_member():
    return member_form(None)


@route("/members/<int:member_id>/edit", role="librarian", methods=("GET", "POST"))
def edit_member(member_id):
    return member_form(member_or_404(member_id))


def member_form(existing):
    status, values = 200, existing or {}
    if request.method == "POST":
        values, status = request.form, 422
        try:
            member_id = lib.save_user(get_db(), "member", person_fields(),
                                      new_password(required=False),
                                      existing["id"] if existing else None)
        except RuleError as error:
            flash(str(error), "error")
        else:
            done("Member saved.", f"Saved the member {field('name', 'Name')}.")
            return redirect(url_for("member", member_id=member_id))
    return render_template("member_form.html", existing=existing, values=values), status


@route("/members/<int:member_id>/active", role="librarian", methods=("POST",))
def member_active(member_id):
    person = member_or_404(member_id)
    active = request.form.get("active") == "1"
    lib.set_active(get_db(), member_id, active)
    word = "approved" if person["pending"] and active else (
        "reactivated" if active else "deactivated")
    done(f"Account {word}.", f"{person['name']}'s account was {word}.")
    return go_back()


@route("/members/<int:member_id>/decline", role="librarian", methods=("POST",))
def decline(member_id):
    person = member_or_404(member_id)
    lib.decline_sign_up(get_db(), member_id)
    done("Request declined.", f"Declined the account request from {person['name']}.")
    return redirect(url_for("members"))


@route("/profile", role="any", methods=("GET", "POST"))
def profile():
    if g.user["role"] != "member":
        return redirect(url_for("password"))
    if request.method == "POST":
        email = field("email", "Email", True)
        check_email(email)
        known = categories()
        favourites = [c for c in request.form.getlist("favourites") if c in known]
        db = get_db()
        lib.save_user(db, "member", {
            "name": g.user["name"], "email": email, "phone": field("phone", "Phone"),
            "address": field("address", "Address")}, user_id=g.user["id"])
        db.execute("UPDATE users SET email_notices = ?, favourites = ? WHERE id = ?",
                   (int("email_notices" in request.form), "\n".join(favourites), g.user["id"]))
        done("Your details are saved.")
        return redirect(url_for("profile"))
    return render_template("profile.html", categories=categories(),
                           favourites=g.user["favourites"].split("\n"))


@route("/notices/seen", role="any", methods=("POST",))
def notices_seen():
    get_db().execute("UPDATE notices SET seen = 1 WHERE member_id = ?", (g.user["id"],))
    return redirect(url_for("home"))


def suggestions(person):
    """Books on the shelf in the member's favourite categories, most borrowed first."""
    liked = [c for c in person["favourites"].split("\n") if c] or [r[0] for r in rows(
        "SELECT b.category FROM loans l JOIN books b ON b.id = l.book_id"
        " WHERE l.member_id = ? AND b.category <> '' GROUP BY b.category"
        " ORDER BY COUNT(*) DESC LIMIT 2", person["id"])]
    if not liked:
        return []
    return rows(f"SELECT b.*, (SELECT COUNT(*) FROM loans WHERE book_id = b.id) AS n FROM books b"
                f" WHERE b.archived = 0 AND b.category IN ({', '.join('?' * len(liked))})"
                f" AND {lib.AVAILABLE} > 0 AND NOT EXISTS"
                " (SELECT 1 FROM loans WHERE book_id = b.id AND member_id = ?)"
                " ORDER BY n DESC, b.title LIMIT 6", *liked, person["id"])


# --- Reports ---

@route("/reports", role="librarian")
def reports():
    span = request.args.get("span", "year")
    days = {"month": 30, "year": 365, "all": None}.get(span, 0)
    if days == 0:
        abort(404)
    since = (lib.today() - timedelta(days=days)).isoformat() if days else ""
    returned = "SELECT COUNT(*) FROM loans WHERE returned >= ?"
    total = value(returned, since)
    return render_template(
        "reports.html", span=span,
        stats={
            "issued": value("SELECT COUNT(*) FROM loans WHERE issued >= ?", since),
            "returned": total,
            "on_time": round(100 * value(f"{returned} AND returned <= due", since) / total)
            if total else None,
            "collected": value("SELECT COALESCE(SUM(fine), 0) FROM loans"
                               " WHERE fine_paid >= ?", since),
            "owed": value("SELECT COALESCE(SUM(fine), 0) FROM loans"
                          " WHERE returned IS NOT NULL AND fine_paid IS NULL"),
            "spent": value("SELECT COALESCE(SUM(cost * quantity), 0) FROM orders"
                           " WHERE status = 'received' AND closed >= ?", since)},
        popular=rows("SELECT b.id, b.title, COUNT(*) AS n FROM loans l"
                     " JOIN books b ON b.id = l.book_id WHERE l.issued >= ? GROUP BY b.id"
                     " ORDER BY n DESC, b.title LIMIT 10", since),
        genres=rows("SELECT CASE b.category WHEN '' THEN 'No category' ELSE b.category END AS name,"
                    " COUNT(*) AS n FROM loans l JOIN books b ON b.id = l.book_id"
                    " WHERE l.issued >= ? GROUP BY b.category ORDER BY n DESC, name LIMIT 10",
                    since),
        readers=rows("SELECT u.id, u.name, COUNT(*) AS n FROM loans l"
                     " JOIN users u ON u.id = l.member_id WHERE l.issued >= ? GROUP BY u.id"
                     " ORDER BY n DESC, u.name LIMIT 10", since),
        months=rows("SELECT substr(issued, 1, 7) AS month, COUNT(*) AS n FROM loans"
                    " WHERE issued >= ? GROUP BY month ORDER BY month DESC LIMIT 12", since))


EXPORTS = {
    "books": "SELECT id, title, author, isbn, category, publisher, year, shelf, copies"
             " FROM books WHERE archived = 0 ORDER BY id",
    "members": "SELECT id, name, email, phone, address, joined, active FROM users"
               " WHERE role = 'member' ORDER BY id",
    "loans": "SELECT l.id, b.title, u.name AS member, l.issued, l.due, l.returned, l.renewals,"
             " l.fine / 100.0 AS fine, l.fine_paid FROM loans l JOIN books b ON b.id = l.book_id"
             " JOIN users u ON u.id = l.member_id ORDER BY l.id",
    "orders": "SELECT id, title, author, isbn, category, supplier, quantity, cost / 100.0 AS cost,"
              " ordered, status, closed FROM orders ORDER BY id",
}


@route("/export/<name>.csv", role="librarian")
def export(name):
    cursor = get_db().execute(EXPORTS.get(name) or abort(404))
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(column[0] for column in cursor.description)
    for row in cursor:
        writer.writerow(csv_cell(cell) for cell in row)
    # The byte order mark makes Excel read accents correctly.
    return Response("\ufeff" + out.getvalue(), mimetype="text/csv", headers={
        "Content-Disposition": f"attachment; filename={name}.csv"})


def csv_cell(cell):
    """Stop a spreadsheet from running typed text as a formula."""
    if isinstance(cell, str) and cell.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + cell
    return cell


# --- Settings and staff ---

@route("/settings", role="admin", methods=("GET", "POST"))
def settings():
    if request.method == "POST":
        get_db().execute(
            "UPDATE settings SET library_name = ?, currency = ?, loan_days = ?, max_loans = ?,"
            " max_renewals = ?, hold_days = ?, fine_per_day = ?, min_copies = ?, remind_days = ?,"
            " allow_signup = ?, share_network = ?",
            (field("library_name", "Library name", True), field("currency", "Currency", limit=5),
             number("loan_days", "Loan length", 1, 365), number("max_loans", "Loan limit", 1, 100),
             number("max_renewals", "Renewals", 0, 50), number("hold_days", "Hold length", 1, 60),
             money_field("fine", "Fine per day"),
             number("min_copies", "Fewest copies", 0, 1000),
             number("remind_days", "Reminder days", 0, 30),
             int("allow_signup" in request.form), int("share_network" in request.form)))
        done("Settings saved.")
        return redirect(url_for("settings"))
    return render_template(
        "settings.html", network_url=current_app.config.get("NETWORK_URL"),
        desktop=current_app.config.get("DESKTOP"),
        keys=rows("SELECT * FROM api_keys ORDER BY id"),
        staff=rows("SELECT * FROM users WHERE role = 'librarian' ORDER BY active DESC, name"))


@route("/settings/email", role="admin", methods=("POST",))
def email_settings():
    host, sender = field("smtp_host", "Mail server"), field("smtp_from", "From address")
    if host:
        check_email(sender)
    # The saved password is never shown, so an empty box keeps it.
    password_text = request.form.get("smtp_password", "")[:200]
    get_db().execute(
        "UPDATE settings SET smtp_host = ?, smtp_port = ?, smtp_user = ?, smtp_from = ?,"
        " smtp_password = CASE WHEN ? = '' THEN '' WHEN ? <> '' THEN ? ELSE smtp_password END,"
        " email_problem = ''",
        (host, number("smtp_port", "Port", 1, 65535), field("smtp_user", "User name"), sender,
         host, password_text, password_text))
    if not host:
        get_db().execute("UPDATE notices SET email = 'none' WHERE email = 'waiting'")
        done("Email is turned off.")
        return redirect(url_for("settings"))
    try:
        fresh = lib.get_settings(get_db())
        mail = jobs.open_mail(fresh)
        try:
            jobs.send(mail, fresh, g.user["email"], "Test email",
                      "Email from your library is working.")
        finally:
            mail.close()
    except (OSError, smtplib.SMTPException, ValueError) as error:
        flash(f"Saved, but the test email failed: {str(error)[:300]}", "error")
        lib.log(get_db(), g.user["name"], "Changed the email settings.")
    else:
        done(f"Email works. A test was sent to {g.user['email']}.", "Changed the email settings.")
    return redirect(url_for("settings"))


@route("/staff", role="admin", methods=("POST",))
def add_staff():
    db = get_db()
    user_id = lib.save_user(db, "librarian", person_fields(), new_password())
    db.execute("UPDATE users SET admin = ? WHERE id = ?",
               (int("admin" in request.form), user_id))
    done("Librarian added.", f"Added the librarian {field('name', 'Name')}.")
    return redirect(url_for("settings"))


@route("/staff/<int:user_id>/active", role="admin", methods=("POST",))
def staff_active(user_id):
    if user_id == g.user["id"]:
        raise RuleError("You can't deactivate your own account.")
    person = rows("SELECT * FROM users WHERE id = ? AND role = 'librarian'", user_id)
    if not person:
        abort(404)
    active = request.form.get("active") == "1"
    lib.set_active(get_db(), user_id, active)
    done("Librarian updated.", f"The librarian {person[0]['name']} was"
         f" {'reactivated' if active else 'deactivated'}.")
    return redirect(url_for("settings"))


@route("/activity", role="admin")
def activity():
    q = request.args.get("q", "").strip()
    found, page, more = paginate(
        "SELECT * FROM activity", "who LIKE ? ESCAPE '\\' OR what LIKE ? ESCAPE '\\'",
        [like(q)] * 2, "id DESC")
    return render_template("activity.html", entries=found, page=page, more=more, q=q)


@route("/backup", role="admin", methods=("POST",))
def backup():
    """A complete copy of the library file, safe to take while people are working."""
    handle, name = tempfile.mkstemp(suffix=".db")
    os.close(handle)
    try:
        copy = lib.connect(name)
        try:
            get_db().backup(copy)
        finally:
            copy.close()
        data = Path(name).read_bytes()
    finally:
        os.unlink(name)
    lib.log(get_db(), g.user["name"], "Downloaded a backup.")
    return Response(data, mimetype="application/octet-stream", headers={
        "Content-Disposition": f"attachment; filename=library-backup-{lib.today()}.db"})


# --- Stock and orders ---

@route("/stock", role="librarian")
def stock():
    found, page, more = paginate("SELECT * FROM orders", "1", [],
                                 "status = 'ordered' DESC, id DESC")
    return render_template("stock.html", reorder=lib.reorder_list(get_db()), orders=found,
                           page=page, more=more)


@route("/orders/new", role="librarian", methods=("GET", "POST"))
def new_order():
    book_id = request.values.get("book_id", type=int)
    linked = book_or_404(book_id) if book_id else None
    values, status = request.args, 200
    if linked:
        values = {**linked, "quantity": request.args.get("quantity", 1)}
    if request.method == "POST":
        values, status = request.form, 422
        try:
            order = {
                "book_id": book_id, "title": field("title", "Title", True),
                "author": field("author", "Author", True),
                "isbn": lib.clean_isbn(field("isbn", "ISBN")),
                "category": field("category", "Category"),
                "supplier": field("supplier", "Supplier"),
                "quantity": number("quantity", "Copies", 1, 1000),
                "cost": money_field("cost", "Cost of one copy", required=False)}
            lib.place_order(get_db(), order)
        except RuleError as error:
            flash(str(error), "error")
        else:
            done("Order recorded.", f"Ordered {order['quantity']} of “{order['title']}”.")
            return redirect(url_for("stock"))
    return render_template("order_form.html", linked=linked, values=values,
                           categories=categories()), status


@route("/orders/<int:order_id>/receive", role="librarian", methods=("POST",))
def receive_order(order_id):
    book_id = lib.receive_order(get_db(), order_id)
    title = lib.get_book(get_db(), book_id)["title"]
    done(f"“{title}” is in the catalogue.", f"Received the order for “{title}”.")
    return go_back()


@route("/orders/<int:order_id>/cancel", role="librarian", methods=("POST",))
def cancel_order(order_id):
    order = lib.cancel_order(get_db(), order_id)
    done("Order cancelled.", f"Cancelled the order for “{order['title']}”.")
    return go_back()


# --- Importing lists ---

@route("/import", role="librarian", methods=("GET", "POST"))
def import_list():
    if request.method == "POST":
        kind = request.form.get("kind")
        readers = {"books": (read_book, lib.import_books),
                   "members": (read_member, lib.import_members)}
        read, save = readers.get(kind) or abort(400)
        items, problems = read_csv(read)
        if problems:
            return render_template("import.html", problems=problems), 422
        added = save(get_db(), items)
        skipped = len(items) - added
        done(f"Added {added} {kind}." + (
            f" Skipped {skipped} that were already here." if skipped else ""),
            f"Imported {added} {kind} from a file.")
        return redirect(url_for(kind))
    return render_template("import.html", problems=[])


def read_csv(read):
    """Check every line before anything is saved, so a bad file changes nothing."""
    upload = request.files.get("file")
    raw = upload.read() if upload else b""
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", "replace")
    if not text.strip() or "\0" in text:
        raise RuleError("Choose a CSV file with a line of column names at the top.")
    first = text.split("\n", 1)[0]
    lines = csv.DictReader(io.StringIO(text, newline=""),
                           delimiter=";" if first.count(";") > first.count(",") else ",")
    items, problems = [], []
    try:
        for number_, line in enumerate(lines, 2):
            row = {(k or "").strip().lower(): " ".join((v or "").split())
                   for k, v in line.items() if not isinstance(v, list)}
            if not any(row.values()):
                continue
            try:
                items.append(read(row))
            except RuleError as error:
                problems.append(f"Line {number_}: {error}")
                if len(problems) == 10:
                    break
    except csv.Error as error:
        problems.append(f"The file could not be read: {error}")
    if not items and not problems:
        problems = ["The file has no rows to add."]
    return items, problems


def cell(row, name, required=False):
    text = row.get(name, "")
    if required and not text:
        raise RuleError(f"{name} is missing.")
    if len(text) > 200:
        raise RuleError(f"{name} is too long.")
    # Undo the guard that our own CSV export adds.
    return text[1:] if text[:1] == "'" and text[1:2] in ("=", "+", "-", "@") else text


def whole(row, name, low, high, default):
    text = cell(row, name)
    if not text:
        return default
    if not (text.isascii() and text.isdigit() and len(text) < 10 and low <= int(text) <= high):
        raise RuleError(f"{name} must be a whole number from {low} to {high}.")
    return int(text)


def read_book(row):
    return {"title": cell(row, "title", True), "author": cell(row, "author", True),
            "isbn": lib.clean_isbn(cell(row, "isbn")), "category": cell(row, "category"),
            "publisher": cell(row, "publisher"), "year": whole(row, "year", 1, 2100, None),
            "shelf": cell(row, "shelf"), "copies": whole(row, "copies", 1, 10_000, 1)}


def read_member(row):
    email = cell(row, "email", True)
    check_email(email)
    return {"name": cell(row, "name", True), "email": email, "phone": cell(row, "phone"),
            "address": cell(row, "address")}


# --- Connecting other systems ---

@route("/keys", role="admin", methods=("POST",))
def new_key():
    name = field("name", "Name", True)
    key = lib.new_api_key(get_db(), name, "people" in request.form)
    lib.log(get_db(), g.user["name"], f"Made a connection key for {name}.")
    return render_template("key.html", name=name, key=key)


@route("/keys/<int:key_id>/remove", role="admin", methods=("POST",))
def remove_key(key_id):
    get_db().execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
    done("Key removed. Programs that use it can no longer connect.", "Removed a connection key.")
    return redirect(url_for("settings"))


def api_page(select, where, params, order):
    found, page, more = paginate(select, where, params, order)
    return jsonify(items=[dict(row) for row in found], page=page, more=more)


def need_people():
    if not g.api_key["people"]:
        abort(403, "This key can't read members or loans.")


API_BOOK = ("SELECT b.id, b.title, b.author, b.isbn, b.category, b.publisher, b.year, b.shelf,"
            f" b.copies, {lib.AVAILABLE} AS available FROM books b")


@route("/api/books")
def api_books():
    return api_page(API_BOOK, *book_filter(request.args), "b.id")


@route("/api/books/<int:book_id>")
def api_book(book_id):
    found = rows(f"{API_BOOK} WHERE b.id = ? AND b.archived = 0", book_id)
    return jsonify(dict(found[0])) if found else abort(404)


@route("/api/members")
def api_members():
    need_people()
    return api_page("SELECT id, name, email, phone, address, joined, active FROM users",
                    "role = 'member' AND pending = 0", [], "id")


@route("/api/loans")
def api_loans():
    need_people()
    return api_page("SELECT id, book_id, member_id, issued, due, returned, renewals,"
                    " fine AS fine_cents, fine_paid FROM loans",
                    "returned IS NULL" if request.args.get("open") else "1", [], "id")


if __name__ == "__main__":
    from waitress import serve
    host = os.environ.get("LIBRARY_HOST", "127.0.0.1")
    port = int(os.environ.get("LIBRARY_PORT", "8000"))
    library = create_app()
    jobs.start(library)
    print(f"Library is running at http://localhost:{port}  (press Ctrl+C to stop)")
    serve(library, host=host, port=port, threads=8)
