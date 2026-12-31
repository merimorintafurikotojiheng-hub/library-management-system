"""Library Management System: the web app. Run with: python app.py"""
import csv
import hashlib
import hmac
import io
import os
import secrets
from datetime import date
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from flask import (Flask, Response, abort, current_app, flash, g, redirect, render_template,
                   request, session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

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
                      SESSION_COOKIE_SAMESITE="Lax", MAX_CONTENT_LENGTH=1024 * 1024)
    db = lib.connect(app.config["DATABASE"])
    db.executescript(lib.SCHEMA)
    db.close()

    app.before_request(before_request)
    app.teardown_appcontext(close_db)
    app.register_error_handler(RuleError, on_rule_error)
    for code in (400, 403, 404):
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


def before_request():
    if request.endpoint == "static":
        return None
    db = get_db()
    g.settings = lib.get_settings(db)
    g.user = None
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
    return render_template("error.html", error=error), error.code


def route(rule, *, role=None, methods=("GET",)):
    """Register a page. role: None = everyone, 'any' = signed in, 'librarian' = staff."""
    def decorate(view):
        @wraps(view)
        def guarded(**kwargs):
            if role and not g.user:
                return redirect(url_for("login"))
            if role == "librarian" and g.user["role"] != "librarian":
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
    text = request.form.get(name, "").strip()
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


def new_password(name="password", required=True):
    text = request.form.get(name, "")
    if not text and not required:
        return None
    if not MIN_PASSWORD <= len(text) <= 200:
        raise RuleError(f"The password must have at least {MIN_PASSWORD} characters.")
    return generate_password_hash(text)


def person_fields():
    email = field("email", "Email", True)
    if "@" not in email or " " in email:
        raise RuleError("Enter a valid email address.")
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
        db.execute("UPDATE settings SET library_name = ?", (name,))
        if request.form.get("samples"):
            lib.add_sample_data(db)
        sign_in(db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone())
        flash("Your library is ready.", "ok")
        return redirect(url_for("home"))
    return render_template("setup.html")


@route("/login", methods=("GET", "POST"))
def login():
    if g.user:
        return redirect(url_for("home"))
    if request.method == "POST":
        user = get_db().execute("SELECT * FROM users WHERE email = ? AND active = 1",
                                (request.form.get("email", "").strip(),)).fetchone()
        if user and user["password_hash"] and check_password_hash(
                user["password_hash"], request.form.get("password", "")):
            sign_in(user)
            return redirect(url_for("home"))
        flash("The email or password is wrong.", "error")
        return render_template("login.html"), 401
    return render_template("login.html")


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
        flash("Password changed.", "ok")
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
        flash(f"Issued “{lib.get_book(db, book_id)['title']}” to "
              f"{lib.get_member(db, member_id)['name']}. Due {due:%d %b %Y}.", "ok")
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
    flash(f"Renewed. The new due date is {due:%d %b %Y}.", "ok")
    return go_back()


@route("/loans/<int:loan_id>/pay", role="librarian", methods=("POST",))
def pay_fine(loan_id):
    lib.pay_fine(get_db(), loan_id)
    flash("Fine marked as paid.", "ok")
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
    flash("Reserved. The next copy that comes back will be held.", "ok")
    return go_back()


@route("/reservations/<int:reservation_id>/cancel", role="any", methods=("POST",))
def cancel_reservation(reservation_id):
    own_or_staff("reservations", reservation_id)
    lib.cancel_reservation(get_db(), reservation_id)
    flash("Reservation cancelled.", "ok")
    return go_back()


# --- Books ---

@route("/books", role="any")
def books():
    q = request.args.get("q", "").strip()
    category = request.args.get("category", "")
    where, params = "b.archived = 0", []
    if q:
        where += (" AND (b.title LIKE ? ESCAPE '\\' OR b.author LIKE ? ESCAPE '\\'"
                  " OR b.isbn = ?)")
        params += [like(q), like(q), lib.clean_isbn(q)]
    if category:
        where += " AND b.category = ?"
        params.append(category)
    if request.args.get("free"):
        where += f" AND {lib.AVAILABLE} > 0"
    found, page, more = paginate(f"SELECT b.*, {lib.AVAILABLE} AS available FROM books b",
                                 where, params, "b.title COLLATE NOCASE, b.id")
    return render_template("books.html", books=found, page=page, more=more, q=q,
                           category=category, categories=categories())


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
            flash("Book saved.", "ok")
            return redirect(url_for("book", book_id=book_id))
    return render_template("book_form.html", existing=existing, values=values,
                           categories=categories()), status


@route("/books/<int:book_id>/remove", role="librarian", methods=("POST",))
def remove_book(book_id):
    book_or_404(book_id)
    lib.archive_book(get_db(), book_id)
    flash("Book removed from the catalogue.", "ok")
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
        where, params, "u.active DESC, u.name COLLATE NOCASE, u.id")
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
        owed=lib.unpaid_fines(get_db(), person["id"]))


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
            flash("Member saved.", "ok")
            return redirect(url_for("member", member_id=member_id))
    return render_template("member_form.html", existing=existing, values=values), status


@route("/members/<int:member_id>/active", role="librarian", methods=("POST",))
def member_active(member_id):
    member_or_404(member_id)
    active = request.form.get("active") == "1"
    lib.set_active(get_db(), member_id, active)
    flash("Account reactivated." if active else "Account deactivated.", "ok")
    return go_back()


# --- Reports ---

@route("/reports", role="librarian")
def reports():
    return render_template(
        "reports.html",
        popular=rows("SELECT b.id, b.title, COUNT(*) AS n FROM loans l"
                     " JOIN books b ON b.id = l.book_id GROUP BY b.id"
                     " ORDER BY n DESC, b.title LIMIT 10"),
        readers=rows("SELECT u.id, u.name, COUNT(*) AS n FROM loans l"
                     " JOIN users u ON u.id = l.member_id GROUP BY u.id"
                     " ORDER BY n DESC, u.name LIMIT 10"),
        months=rows("SELECT substr(issued, 1, 7) AS month, COUNT(*) AS n FROM loans"
                    " GROUP BY month ORDER BY month DESC LIMIT 12"),
        collected=value("SELECT COALESCE(SUM(fine), 0) FROM loans WHERE fine_paid IS NOT NULL"),
        owed=value("SELECT COALESCE(SUM(fine), 0) FROM loans"
                   " WHERE returned IS NOT NULL AND fine_paid IS NULL"))


EXPORTS = {
    "books": "SELECT id, title, author, isbn, category, publisher, year, shelf, copies"
             " FROM books WHERE archived = 0 ORDER BY id",
    "members": "SELECT id, name, email, phone, address, joined, active FROM users"
               " WHERE role = 'member' ORDER BY id",
    "loans": "SELECT l.id, b.title, u.name AS member, l.issued, l.due, l.returned, l.renewals,"
             " l.fine / 100.0 AS fine, l.fine_paid FROM loans l JOIN books b ON b.id = l.book_id"
             " JOIN users u ON u.id = l.member_id ORDER BY l.id",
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

@route("/settings", role="librarian", methods=("GET", "POST"))
def settings():
    if request.method == "POST":
        try:
            fine = round(float(field("fine", "Fine per day", True)) * 100)
            if not 0 <= fine <= 10_000_000:
                raise ValueError
        except (ValueError, OverflowError):
            raise RuleError("Fine per day must be an amount such as 0.25.") from None
        get_db().execute(
            "UPDATE settings SET library_name = ?, currency = ?, loan_days = ?, max_loans = ?,"
            " max_renewals = ?, hold_days = ?, fine_per_day = ?",
            (field("library_name", "Library name", True), field("currency", "Currency", limit=5),
             number("loan_days", "Loan length", 1, 365), number("max_loans", "Loan limit", 1, 100),
             number("max_renewals", "Renewals", 0, 50), number("hold_days", "Hold length", 1, 60),
             fine))
        flash("Settings saved.", "ok")
        return redirect(url_for("settings"))
    return render_template("settings.html", staff=rows(
        "SELECT * FROM users WHERE role = 'librarian' ORDER BY active DESC, name"))


@route("/staff", role="librarian", methods=("POST",))
def add_staff():
    lib.save_user(get_db(), "librarian", person_fields(), new_password())
    flash("Librarian added.", "ok")
    return redirect(url_for("settings"))


@route("/staff/<int:user_id>/active", role="librarian", methods=("POST",))
def staff_active(user_id):
    if user_id == g.user["id"]:
        raise RuleError("You can't deactivate your own account.")
    if not rows("SELECT 1 FROM users WHERE id = ? AND role = 'librarian'", user_id):
        abort(404)
    lib.set_active(get_db(), user_id, request.form.get("active") == "1")
    flash("Librarian updated.", "ok")
    return redirect(url_for("settings"))


if __name__ == "__main__":
    from waitress import serve
    host = os.environ.get("LIBRARY_HOST", "127.0.0.1")
    port = int(os.environ.get("LIBRARY_PORT", "8000"))
    print(f"Library is running at http://localhost:{port}  (press Ctrl+C to stop)")
    serve(create_app(), host=host, port=port)
