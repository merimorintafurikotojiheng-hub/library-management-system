"""Shared parts of every page: sign-in state, permissions, forms and paging."""
import hashlib
import hmac
import re
import secrets
import threading
import time
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

from flask import (abort, current_app, flash, g, jsonify, redirect, render_template, request,
                   session, url_for)
from werkzeug.security import generate_password_hash

import digital
import library as lib
import membership
from library import RuleError

PAGE_SIZE = 25
MIN_PASSWORD = 8
ROUTES = []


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
    if request.endpoint == "stripe_webhook":
        return None  # Stripe signs its messages instead.
    if request.endpoint == "upload_digital" and g.user and g.user["role"] == "librarian":
        request.max_content_length = digital.MAX_UPLOAD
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
    """Register a page. role: None = everyone, 'any' = signed in, 'member', 'librarian' = staff,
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
            if role == "member" and g.user["role"] != "member":
                abort(403, "This page is for members.")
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


# --- Queries that several pages use ---

LOANS = """SELECT l.*, b.title, b.author, u.name AS member FROM loans l
    JOIN books b ON b.id = l.book_id JOIN users u ON u.id = l.member_id"""
RESERVATIONS = """SELECT r.*, b.title, u.name AS member FROM reservations r
    JOIN books b ON b.id = r.book_id JOIN users u ON u.id = r.member_id"""


def categories():
    return [r[0] for r in rows("SELECT DISTINCT category FROM books"
                               " WHERE archived = 0 AND category <> '' ORDER BY category")]


def book_or_404(book_id):
    found = lib.get_book(get_db(), book_id)
    if not found or found["archived"]:
        abort(404)
    return found


def may_read():
    """Digital books are open to staff, and to members with an active plan."""
    return g.user["role"] == "librarian" or membership.is_active(get_db(), g.user["id"])


def book_file(book):
    return Path(current_app.config["BOOK_FILES"]) / book["digital"]
