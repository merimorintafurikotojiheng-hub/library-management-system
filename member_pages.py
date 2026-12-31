"""Pages for members: their library, shelves, plans and the reader."""
import re

from flask import (Response, abort, flash, g, jsonify, redirect, render_template, request,
                   send_file, url_for)

import digital
import library as lib
import membership
import payments
from library import RuleError
from web import (book_file, book_or_404, categories, check_email, done, field, get_db, go_back,
                 may_read, route, rows, value)

SHELF_BOOKS = f"""SELECT b.*, {lib.AVAILABLE} AS available, s.shelf AS on_shelf, p.percent
    FROM shelves s JOIN books b ON b.id = s.book_id
    LEFT JOIN progress p ON p.book_id = s.book_id AND p.member_id = s.member_id
    WHERE s.member_id = ? AND b.archived = 0"""


# --- Library, shelves and details ---

def library():
    member = g.user["id"]
    return render_template(
        "library.html", plan=membership.status(get_db(), member),
        reading=rows(f"{SHELF_BOOKS} AND s.shelf = 'reading' ORDER BY s.updated DESC LIMIT 6",
                     member),
        saved=rows(f"{SHELF_BOOKS} AND s.shelf = 'saved' ORDER BY s.updated DESC LIMIT 6",
                   member),
        online=rows(f"SELECT b.*, {lib.AVAILABLE} AS available FROM books b WHERE b.archived = 0"
                    " AND b.digital <> '' AND NOT EXISTS (SELECT 1 FROM shelves"
                    " WHERE book_id = b.id AND member_id = ?) ORDER BY b.id DESC LIMIT 6", member),
        suggestions=suggestions(g.user),
        on_loan=value("SELECT COUNT(*) FROM loans WHERE member_id = ? AND returned IS NULL",
                      member),
        notices=rows("SELECT * FROM notices WHERE member_id = ? AND seen = 0"
                     " ORDER BY id DESC LIMIT 20", member))


@route("/shelves", role="member")
def shelves():
    found = rows(f"{SHELF_BOOKS} ORDER BY s.updated DESC", g.user["id"])
    return render_template("shelves.html", shelves={
        key: [b for b in found if b["on_shelf"] == key] for key in membership.SHELVES})


@route("/books/<int:book_id>/shelf", role="member", methods=("POST",))
def set_shelf(book_id):
    book_or_404(book_id)
    shelf = request.form.get("shelf", "")
    membership.put_on_shelf(get_db(), g.user["id"], book_id, shelf)
    done(f"Moved to {membership.SHELVES[shelf]}." if shelf else "Removed from your shelves.")
    return go_back()


def reading_state(book_id):
    """What this person has done with one book."""
    found = rows("SELECT * FROM progress WHERE member_id = ? AND book_id = ?",
                 g.user["id"], book_id)
    shelf = rows("SELECT shelf FROM shelves WHERE member_id = ? AND book_id = ?",
                 g.user["id"], book_id)
    return {"progress": found[0] if found else None, "shelf": shelf[0]["shelf"] if shelf else ""}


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
    return rows(f"SELECT b.*, {lib.AVAILABLE} AS available, (SELECT COUNT(*) FROM loans WHERE book_id = b.id) AS n FROM books b"
                f" WHERE b.archived = 0 AND b.category IN ({', '.join('?' * len(liked))})"
                f" AND {lib.AVAILABLE} > 0 AND NOT EXISTS"
                " (SELECT 1 FROM loans WHERE book_id = b.id AND member_id = ?)"
                " ORDER BY n DESC, b.title LIMIT 6", *liked, person["id"])


# --- Plans and paying ---

@route("/membership", role="member")
def plans():
    db = get_db()
    return render_template("membership.html", plan=membership.status(db, g.user["id"]),
                           payments=membership.history(db, g.user["id"]))


@route("/membership/checkout", role="member", methods=("POST",))
def checkout():
    db, mode = get_db(), g.settings["payments"]
    if mode == "off":
        raise RuleError("Online payment is not set up. Please pay at the library desk.")
    row = membership.begin(db, g.user["id"], request.form.get("plan"), mode)
    if mode == "test":
        return redirect(url_for("test_checkout", ref=row["ref"]))
    try:
        address = payments.start(db, g.settings, row, g.user["email"],
                                 url_for("payment_done", _external=True),
                                 url_for("plans", _external=True))
    except payments.PaymentError as error:
        raise RuleError(str(error)) from None
    return redirect(address, 303)


@route("/membership/test/<ref>", role="member", methods=("GET", "POST"))
def test_checkout(ref):
    """Stands in for the payment page, so the whole path can be tried without money."""
    found = rows("SELECT * FROM memberships WHERE ref = ? AND member_id = ? AND method = 'test'"
                 " AND status = 'pending'", ref, g.user["id"])
    if not found or g.settings["payments"] != "test":
        abort(404)
    if request.method == "GET":
        return render_template("test_checkout.html", row=found[0])
    if request.form.get("result") == "paid":
        membership.confirm(get_db(), found[0]["id"], "Test payment")
        flash("Test payment complete. Your membership is active.", "ok")
    else:
        get_db().execute("UPDATE memberships SET status = 'cancelled' WHERE id = ?",
                         (found[0]["id"],))
        flash("The test payment was declined. Nothing changed.", "error")
    return redirect(url_for("plans"))


@route("/membership/done", role="member")
def payment_done():
    """Stripe sends people back here. Ask Stripe whether they really paid."""
    found = rows("SELECT * FROM memberships WHERE provider_id = ? AND member_id = ?",
                 request.args.get("session_id", ""), g.user["id"])
    if not found:
        return redirect(url_for("plans"))
    row = found[0]
    if row["status"] == "pending":
        try:
            row = payments.check(get_db(), g.settings, row["provider_id"]) or row
        except payments.PaymentError:
            pass  # The background check tries again.
    if row["status"] == "paid":
        flash("Thank you. Your membership is active.", "ok")
    else:
        flash("Your payment is still being confirmed. This page will show it in a few minutes.",
              "ok")
    return redirect(url_for("plans"))


@route("/webhooks/stripe", methods=("POST",))
def stripe_webhook():
    secret = g.settings["stripe_webhook"]
    if g.settings["payments"] != "stripe" or not secret:
        abort(404)
    try:
        event = payments.verified_event(request.get_data(), request.headers.get(
            "Stripe-Signature", ""), secret)
    except RuleError as error:
        return jsonify(error=str(error)), 400
    if str(event.get("type", "")).startswith("checkout.session."):
        payments.settle(get_db(), event["data"]["object"])
    return jsonify(received=True)


# --- The reader ---

PLACE = re.compile(r"\d{1,6}(:[01](\.\d{1,6})?)?")


def digital_book(book_id):
    """The book, if it has a file and this person may read it now. Otherwise stop with 402."""
    book = book_or_404(book_id)
    if not book["digital"]:
        abort(404)
    if not may_read():
        response = jsonify(error="An active membership is needed to read this book.")
        response.status_code = 402
        abort(response)
    return book


def private(response):
    """Don't keep pages of books in the browser, so that access really ends."""
    response.headers["Cache-Control"] = "private, no-store"
    return response


def opened(book):
    path = book_file(book)
    if not path.exists():
        abort(404)
    return digital.open_book(path, book["digital_kind"])


@route("/read/<int:book_id>", role="any")
def read(book_id):
    book = book_or_404(book_id)
    if not book["digital"]:
        flash("This book has no digital copy.", "error")
        return redirect(url_for("book", book_id=book_id))
    state = reading_state(book_id)
    if not may_read():
        return private(Response(render_template(
            "paywall.html", book=book, plan=membership.status(get_db(), g.user["id"]),
            **state), 402))
    return private(Response(render_template("reader.html", book=book, **state)))


@route("/read/<int:book_id>/contents", role="any")
def read_contents(book_id):
    book = digital_book(book_id)
    marks = [dict(m) for m in rows(
        "SELECT id, place, percent, label FROM bookmarks WHERE member_id = ? AND book_id = ?"
        " ORDER BY percent, id", g.user["id"], book_id)]
    if book["digital_kind"] == "pdf":
        return private(jsonify(bookmarks=marks))
    with opened(book) as pages:
        return private(jsonify(bookmarks=marks, **pages.contents()))


@route("/read/<int:book_id>/chapter/<int:number>", role="any")
def read_chapter(book_id, number):
    with opened(digital_book(book_id)) as pages:
        try:
            text = pages.chapter(number, lambda n: url_for(
                "read_image", book_id=book_id, number=n))
        except IndexError:
            abort(404)
    return private(jsonify(html=text))


@route("/read/<int:book_id>/image/<int:number>", role="any")
def read_image(book_id, number):
    book = digital_book(book_id)
    if book["digital_kind"] != "epub":
        abort(404)
    with opened(book) as pages:
        try:
            data, kind = pages.image(number)
        except IndexError:
            abort(404)
    return private(Response(data, mimetype=kind))


@route("/read/<int:book_id>/file", role="any")
def read_file(book_id):
    book = digital_book(book_id)
    if book["digital_kind"] != "pdf" or not book_file(book).exists():
        abort(404)
    return private(send_file(book_file(book).resolve(), "application/pdf"))


def place_and_percent():
    place = request.form.get("place", "")
    try:
        percent = float(request.form.get("percent", ""))
    except ValueError:
        abort(400)
    if not PLACE.fullmatch(place) or not 0 <= percent <= 100:
        abort(400)
    return place, round(percent, 2)


@route("/read/<int:book_id>/progress", role="any", methods=("POST",))
def save_place(book_id):
    digital_book(book_id)
    membership.save_progress(get_db(), g.user["id"], book_id, *place_and_percent())
    return "", 204


@route("/read/<int:book_id>/bookmarks", role="any", methods=("POST",))
def add_bookmark(book_id):
    digital_book(book_id)
    place, percent = place_and_percent()
    label = field("label", "Label", True, limit=300)[:120]
    member = g.user["id"]
    if value("SELECT COUNT(*) FROM bookmarks WHERE member_id = ? AND book_id = ?",
             member, book_id) >= 500:
        abort(400, "This book has too many bookmarks.")
    get_db().execute("INSERT OR IGNORE INTO bookmarks (member_id, book_id, place, percent, label)"
                     " VALUES (?, ?, ?, ?, ?)", (member, book_id, place, percent, label))
    return jsonify(dict(rows("SELECT id, place, percent, label FROM bookmarks"
                             " WHERE member_id = ? AND book_id = ? AND place = ?",
                             member, book_id, place)[0]))


@route("/read/bookmarks/<int:mark_id>/remove", role="any", methods=("POST",))
def remove_bookmark(mark_id):
    get_db().execute("DELETE FROM bookmarks WHERE id = ? AND member_id = ?",
                     (mark_id, g.user["id"]))
    return "", 204


@route("/read/look", role="any", methods=("POST",))
def reader_look():
    size, theme = request.form.get("size", type=int), request.form.get("theme")
    if size is None or not 14 <= size <= 34 or theme not in ("light", "sepia", "dark"):
        abort(400)
    get_db().execute("UPDATE users SET reader_size = ?, reader_theme = ? WHERE id = ?",
                     (size, theme, g.user["id"]))
    return "", 204
