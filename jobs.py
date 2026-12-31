"""Work that happens on its own: making notices and sending them by email."""
import logging
import smtplib
import ssl
import threading
import time
from email.message import EmailMessage

import library as lib
import membership
import payments


def open_mail(settings):
    """Connect to the mail server. The connection must be encrypted before signing in."""
    context = ssl.create_default_context()
    if settings["smtp_port"] == 465:
        mail = smtplib.SMTP_SSL(settings["smtp_host"], 465, timeout=20, context=context)
    else:
        mail = smtplib.SMTP(settings["smtp_host"], settings["smtp_port"], timeout=20)
    try:
        if settings["smtp_port"] != 465:
            mail.ehlo()
            if mail.has_extn("starttls"):
                mail.starttls(context=context)
                mail.ehlo()
            elif settings["smtp_user"]:
                raise smtplib.SMTPException("This mail server does not offer encryption.")
        if settings["smtp_user"]:
            mail.login(settings["smtp_user"], settings["smtp_password"])
    except BaseException:
        mail.close()
        raise
    return mail


def send(mail, settings, to, subject, body):
    message = EmailMessage()
    message["From"] = settings["smtp_from"]
    message["To"] = to
    message["Subject"] = f"{settings['library_name']}: {subject}"
    message.set_content(body)
    mail.send_message(message)


def send_waiting(db):
    settings = lib.get_settings(db)
    waiting = db.execute("SELECT n.*, u.name, u.email AS address FROM notices n"
                         " JOIN users u ON u.id = n.member_id WHERE n.email = 'waiting'"
                         " ORDER BY n.id LIMIT 200").fetchall()
    if not waiting or not settings["smtp_host"]:
        return
    problem, mail = "", None
    try:
        mail = open_mail(settings)
        for notice in waiting:
            # Claim it first, so that two running copies can't both send it.
            if not db.execute("UPDATE notices SET email = 'sending' WHERE id = ?"
                              " AND email = 'waiting'", (notice["id"],)).rowcount:
                continue
            result = "waiting"
            try:
                send(mail, settings, notice["address"], notice["subject"],
                     f"Hello {notice['name']},\n\n{notice['body']}\n\n{settings['library_name']}")
                result = "sent"
            except (smtplib.SMTPRecipientsRefused, smtplib.SMTPDataError, ValueError,
                    UnicodeError, smtplib.SMTPNotSupportedError):
                result = "failed"
            finally:
                db.execute("UPDATE notices SET email = ? WHERE id = ?", (result, notice["id"]))
    except (OSError, smtplib.SMTPException) as error:
        problem = str(error)[:300] or type(error).__name__
    finally:
        if mail:
            mail.close()
    db.execute("UPDATE settings SET email_problem = ?", (problem,))


def run_once(path):
    db = lib.connect(path)
    try:
        lib.refresh_holds(db)
        lib.make_notices(db)
        payments.check_waiting(db)
        membership.make_notices(db)
        send_waiting(db)
    finally:
        db.close()


def start(app, every=300):
    """Run in the background for as long as the program is open."""
    def loop():
        while True:
            try:
                run_once(app.config["DATABASE"])
            except Exception:
                logging.exception("The background work failed and will be tried again")
            time.sleep(every)
    threading.Thread(target=loop, daemon=True).start()
