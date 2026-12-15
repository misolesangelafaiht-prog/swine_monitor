"""
Branded e-mails (verification, temporary password, password reset, password changed) sent over SMTP.

If SMTP_HOST is not set (development), the message is written to the outbox/ folder as an .eml file
instead, so the flows can be tried without a mail server. Real deployments must set the SMTP_* variables.
"""
import os
import re
import smtplib
import ssl
import time
from email.message import EmailMessage
from email.utils import formataddr, parseaddr
from html import escape

import config

LOGO_PATH = os.path.join(config.BASE_DIR, "static", "brand", "logo.png")
BRAND = "#4f46e5"
BRAND_DARK = "#4338ca"


def _layout(heading, paragraphs, button_text=None, button_url=None, note=None):
    """Return (html, plain_text). Table layout + inline CSS so it renders in Gmail, Outlook and phones."""
    body_html = "".join(
        '<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:#374151">%s</p>' % p for p in paragraphs)
    button = ""
    if button_text and button_url:
        button = ('<table role="presentation" cellspacing="0" cellpadding="0" border="0" style="margin:22px 0">'
                  '<tr><td style="border-radius:8px;background:%s"><a href="%s" style="display:inline-block;'
                  'padding:13px 26px;font-size:15px;font-weight:700;color:#ffffff;text-decoration:none;'
                  'border-radius:8px">%s</a></td></tr></table>'
                  '<p style="margin:0 0 14px;font-size:12px;line-height:1.5;color:#6b7280">If the button does not work, '
                  'copy this address into your browser:<br><a href="%s" style="color:%s;word-break:break-all">%s</a></p>'
                  % (BRAND, escape(button_url, quote=True), escape(button_text), escape(button_url, quote=True),
                     BRAND, escape(button_url)))
    note_html = ('<p style="margin:18px 0 0;font-size:12px;line-height:1.5;color:#6b7280">%s</p>' % note) if note else ""
    html = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{name}</title></head>
<body style="margin:0;padding:0;background:#f1f5f9;font-family:'Segoe UI',Arial,sans-serif">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="background:#f1f5f9"><tr><td align="center" style="padding:24px 12px">
<table role="presentation" width="100%" cellspacing="0" cellpadding="0" border="0" style="max-width:560px;background:#ffffff;border-radius:14px;overflow:hidden;border:1px solid #e5e7eb">
<tr><td style="background:{brand};padding:20px 28px">
<table role="presentation" cellspacing="0" cellpadding="0" border="0"><tr>
<td style="padding-right:12px"><img src="cid:logo" width="40" height="40" alt="" style="display:block;border-radius:10px"></td>
<td style="font-size:19px;font-weight:700;color:#ffffff;letter-spacing:.2px">{name}<br>
<span style="font-size:11px;font-weight:400;color:#c7d2fe">Thermal + Ammonia Monitoring System</span></td>
</tr></table></td></tr>
<tr><td style="padding:30px 28px 26px">
<h1 style="margin:0 0 16px;font-size:21px;line-height:1.3;color:#111827">{heading}</h1>
{body}{button}{note}
</td></tr>
<tr><td style="padding:16px 28px;background:#f8fafc;border-top:1px solid #e5e7eb;font-size:11px;line-height:1.5;color:#6b7280">
This message was sent by {name}. If you did not expect it, you can ignore it.</td></tr>
</table></td></tr></table></body></html>""".format(
        name=escape(config.APP_NAME), brand=BRAND, heading=escape(heading), body=body_html, button=button, note=note_html)

    def strip(s):
        return re.sub(r"<[^>]+>", "", s.replace("<br>", "\n")).replace("&amp;", "&")

    text = config.APP_NAME + "\n\n" + heading + "\n\n" + "\n\n".join(strip(p) for p in paragraphs)
    if button_url:
        text += "\n\n" + (button_text or "Open") + ": " + button_url
    if note:
        text += "\n\n" + strip(note)
    return html, text


def send(to_email, subject, html, text):
    """Returns (ok, error_message_or_None)."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = config.MAIL_FROM
    msg["To"] = to_email
    msg["Date"] = time.strftime("%a, %d %b %Y %H:%M:%S %z")
    msg.set_content(text)
    msg.add_alternative(html, subtype="html")
    try:
        with open(LOGO_PATH, "rb") as f:
            msg.get_payload()[1].add_related(f.read(), "image", "png", cid="<logo>", filename="logo.png")
    except OSError:
        pass

    if not config.SMTP_HOST:
        os.makedirs(config.OUTBOX_DIR, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9]+", "_", subject)[:40]
        path = os.path.join(config.OUTBOX_DIR, "%d_%s.eml" % (int(time.time() * 1000), safe))
        with open(path, "wb") as f:
            f.write(bytes(msg))
        print("[mail] SMTP_HOST not set - saved the e-mail to " + path)
        return True, None

    try:
        sender = parseaddr(config.MAIL_FROM)[1] or config.SMTP_USERNAME
        if config.SMTP_SECURITY == "ssl":
            server = smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=20,
                                      context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=20)
        with server:
            if config.SMTP_SECURITY == "starttls":
                server.starttls(context=ssl.create_default_context())
            if config.SMTP_USERNAME:
                server.login(config.SMTP_USERNAME, config.SMTP_PASSWORD)
            server.send_message(msg, from_addr=sender, to_addrs=[to_email])
        return True, None
    except Exception as e:
        print("[mail] could not send to %s: %s" % (to_email, e))
        return False, str(e)


# ── The five messages ────────────────────────────────────────────────────────────
def send_verification(user, url):
    hours = config.VERIFY_TOKEN_HOURS
    html, text = _layout(
        "Verify your e-mail address",
        ["Hello %s," % escape(user["full_name"]),
         "Thank you for registering with %s. Please confirm that this is your e-mail address to activate your account." % escape(config.APP_NAME)],
        "Verify my e-mail", url,
        "This link works once and expires in %d hours. After that you can request a new one from the sign-in page." % hours)
    return send(user["email"], config.APP_NAME + " - verify your e-mail", html, text)


def send_temp_password(user, temp_password, login_url, hours):
    html, text = _layout(
        "Your account is ready",
        ["Hello %s," % escape(user["full_name"]),
         "An administrator created a %s account for you with the role <b>%s</b>." % (escape(config.APP_NAME), escape(user["role"].capitalize())),
         "Username: <b>%s</b><br>Temporary password: <b style=\"font-family:Consolas,monospace;font-size:16px;letter-spacing:1px\">%s</b>"
         % (escape(user["username"]), escape(temp_password)),
         "You will be asked to choose your own password the first time you sign in. The temporary password stops working after that."],
        "Sign in", login_url,
        "The temporary password expires in %d hours. Never share it with anyone." % hours)
    return send(user["email"], config.APP_NAME + " - your temporary password", html, text)


def send_reset(user, url):
    minutes = config.RESET_TOKEN_MINUTES
    html, text = _layout(
        "Reset your password",
        ["Hello %s," % escape(user["full_name"]),
         "We received a request to reset the password of your %s account. Choose a new password with the button below." % escape(config.APP_NAME)],
        "Choose a new password", url,
        "This link works once and expires in %d minutes. If you did not ask for this, ignore this e-mail - your password stays the same." % minutes)
    return send(user["email"], config.APP_NAME + " - reset your password", html, text)


def send_password_changed(user, how):
    html, text = _layout(
        "Your password was changed",
        ["Hello %s," % escape(user["full_name"]),
         "The password of your %s account was %s just now." % (escape(config.APP_NAME), escape(how)),
         "If this was you, no action is needed. If it was not, contact your administrator immediately."])
    return send(user["email"], config.APP_NAME + " - password changed", html, text)
