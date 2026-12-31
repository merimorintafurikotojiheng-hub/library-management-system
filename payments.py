"""Online payments through Stripe Checkout. Card details never reach this program.

Each plan is a single payment for a fixed time. Nothing is charged again by itself.
"""
import hashlib
import hmac
import json
import logging
import time
import urllib.error
import urllib.parse
import urllib.request

import library as lib
import membership
from library import RuleError

API = "https://api.stripe.com"
TOLERANCE = 300  # seconds a signed webhook stays valid


class PaymentError(Exception):
    """Stripe could not be reached or refused the request."""


def call(key, method, path, params=None, once=None):
    headers = {"Authorization": f"Bearer {key}"}
    if once:
        headers["Idempotency-Key"] = once
    data = urllib.parse.urlencode(params).encode() if params else None
    request = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        try:
            text = json.load(error)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            text = f"error {error.code}"
        raise PaymentError(f"Stripe refused the request: {text}") from None
    except (OSError, ValueError):
        raise PaymentError("Stripe could not be reached. Check the internet connection.") from None


def start(db, settings, row, email, return_url, cancel_url):
    """Open a Stripe payment page for this membership and return its address."""
    plan = membership.PLANS[row["plan"]]
    session = call(settings["stripe_key"], "POST", "/v1/checkout/sessions", {
        "mode": "payment",
        "client_reference_id": row["ref"],
        "customer_email": email,
        "line_items[0][quantity]": 1,
        "line_items[0][price_data][currency]": membership.CURRENCY,
        "line_items[0][price_data][unit_amount]": row["amount"],
        "line_items[0][price_data][product_data][name]":
            f"{settings['library_name']}: {plan.name} ({plan.length})",
        # Stripe fills in the session id, so the braces must stay as they are.
        "success_url": return_url + "?session_id={CHECKOUT_SESSION_ID}",
        "cancel_url": cancel_url,
    }, once=row["ref"])
    db.execute("UPDATE memberships SET provider_id = ? WHERE id = ?", (session["id"], row["id"]))
    return session["url"]


def settle(db, session):
    """Act on what Stripe says about a payment. Returns the membership, or None."""
    row = db.execute("SELECT * FROM memberships WHERE provider_id = ? AND method = 'stripe'",
                     (session.get("id"),)).fetchone()
    if not row:
        return None
    if session.get("payment_status") == "paid":
        right = (session.get("amount_total") == row["amount"]
                 and session.get("currency") == membership.CURRENCY
                 and session.get("client_reference_id") == row["ref"])
        if not right:
            logging.error("A Stripe payment does not match membership %s", row["id"])
            return row
        return membership.confirm(db, row["id"], "Stripe")
    if session.get("status") == "expired" and row["status"] == "pending":
        db.execute("UPDATE memberships SET status = 'cancelled' WHERE id = ?", (row["id"],))
    return row


def check(db, settings, provider_id):
    """Ask Stripe directly. This works even where Stripe can't reach this computer."""
    path = "/v1/checkout/sessions/" + urllib.parse.quote(provider_id, safe="")
    return settle(db, call(settings["stripe_key"], "GET", path))


def check_waiting(db):
    """Catch people who paid but closed the window before coming back."""
    settings = lib.get_settings(db)
    if settings["payments"] != "stripe" or not settings["stripe_key"]:
        return
    for row in db.execute("SELECT provider_id FROM memberships WHERE status = 'pending'"
                          " AND method = 'stripe' AND provider_id IS NOT NULL AND created >= ?"
                          " ORDER BY id DESC LIMIT 50", (lib._ago(7),)).fetchall():
        try:
            check(db, settings, row["provider_id"])
        except PaymentError as error:
            logging.warning("%s", error)
            return


def verified_event(payload, header, secret):
    """Check that a webhook really came from Stripe, and recently."""
    parts = [p.strip().partition("=") for p in header.split(",")]
    stamp = next((v for k, _, v in parts if k == "t"), "")
    if not (stamp.isascii() and stamp.isdigit()) or abs(time.time() - int(stamp)) > TOLERANCE:
        raise RuleError("The signature is too old or missing.")
    wanted = hmac.new(secret.encode(), stamp.encode() + b"." + payload, hashlib.sha256).hexdigest()
    if not any(k == "v1" and hmac.compare_digest(v.encode(), wanted.encode())
               for k, _, v in parts):
        raise RuleError("The signature is wrong.")
    try:
        return json.loads(payload)
    except ValueError:
        raise RuleError("The message is not valid JSON.") from None
