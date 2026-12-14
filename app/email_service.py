"""
Email service that supports both SendGrid API (for Render) and SMTP (for local dev).

SendGrid is preferred on Render because:
- Render free tier blocks outbound SMTP (ports 587, 465, 25)
- SendGrid uses HTTPS API which is not blocked
- SendGrid has a generous free tier (100 emails/day)

To use SendGrid:
1. Sign up at https://sendgrid.com (free tier: 100 emails/day)
2. Create an API key
3. Set SENDGRID_API_KEY in environment variables
4. Set MAIL_DEFAULT_SENDER to your verified sender email
"""

import base64
import logging
import threading
import time
from flask import current_app
import requests

def _provider_chain():
    """Ordered provider names to try: MAIL_PROVIDER if forced, else by config.

    ``MAIL_PROVIDER=outbox`` returns an empty chain, meaning "do not attempt to
    send from here at all" - the app queues everything and the relay on the
    database host delivers it. That avoids burning a 10s SMTP timeout per email
    on a port Render blocks anyway.
    """
    provider = (current_app.config.get('MAIL_PROVIDER') or '').lower()
    if provider:
        return [] if provider in ('outbox', 'queue') else [provider]
    attempts = []
    if current_app.config.get('GMAIL_REFRESH_TOKEN'):
        attempts.append('gmail_api')
    if current_app.config.get('BREVO_API_KEY'):
        attempts.append('brevo')
    if current_app.config.get('RESEND_API_KEY'):
        attempts.append('resend')
    if current_app.config.get('SENDGRID_API_KEY'):
        attempts.append('sendgrid')
    # SMTP last: local development only, Render blocks the ports.
    attempts.append('smtp')
    return attempts


def _dispatch(name, to, subject, body, html):
    """Send through one named provider. Raises if that provider fails."""
    if name == 'gmail_api':
        return _send_gmail_api(to, subject, body, html)
    if name == 'brevo':
        return _send_brevo(to, subject, body, html)
    if name == 'resend':
        return _send_resend(to, subject, body, html)
    if name == 'sendgrid':
        return _send_sendgrid(to, subject, body, html)
    if name == 'smtp':
        return _send_smtp(to, subject, body, html)
    raise ValueError(f'unknown mail provider {name!r}')


def send_email(to, subject, body, html=None):
    """
    Send an email, trying every configured provider in order.

    Args:
        to: Recipient email address
        subject: Email subject
        body: Plain text body
        html: HTML body (optional)

    Returns:
        bool: True if email was sent successfully, False otherwise (the message
        is then parked in the outbox rather than lost).
    """
    names = _provider_chain()

    # Relay mode: nothing is attempted here on purpose, the database host drains
    # the outbox. Queue without pretending to try (and without a 10s timeout).
    if not names:
        if _enqueue(to, subject, body, html, None):
            current_app.logger.info(f'Queued "{subject}" for {to} (outbox relay mode)')
        else:
            current_app.logger.error(f'Outbox unavailable - email to {to} was lost')
        return False

    last_error = None
    for name in names:
        try:
            return _dispatch(name, to, subject, body, html)
        except Exception as e:
            last_error = f'{name}: {e}'
            current_app.logger.error(f'{name} failed: {e}')

    # Nothing worked. Park the message instead of dropping it: Render blocks
    # SMTP and API providers run out of credit, so a dropped send meant a
    # password-reset link that silently never arrived. drain_outbox() retries
    # these in-process, and `flask send-outbox` does it on demand.
    if _enqueue(to, subject, body, html, last_error):
        current_app.logger.warning(
            f'No email provider succeeded; queued "{subject}" for {to} in the outbox '
            f'(last error: {last_error})'
        )
    else:
        current_app.logger.error(
            f'No email provider succeeded and the outbox is unavailable - email to {to} was lost'
        )
    return False


def drain_outbox(limit=20):
    """Retry emails parked in the outbox. Returns (sent, failed).

    Deliberately does NOT re-enqueue on failure - it updates the row in place,
    so a permanently broken provider cannot grow the table without bound.
    """
    from datetime import datetime
    from .extensions import db
    from .models import EmailOutbox

    # Relay mode: nothing here can send (Render blocks SMTP by design), the
    # database host delivers. Touching the rows would burn their attempts and
    # eventually mark deliverable mail as failed - i.e. throw away a valid
    # password-reset link. Leave them alone.
    if not _provider_chain():
        return 0, 0

    rows = (EmailOutbox.query
            .filter_by(status='pending')
            .filter(EmailOutbox.attempts < EmailOutbox.MAX_ATTEMPTS)
            .order_by(EmailOutbox.created_at)
            .limit(limit)
            .all())

    sent = failed = 0
    for row in rows:
        row.attempts += 1
        last_error = None
        delivered = False
        for name in _provider_chain():
            try:
                _dispatch(name, row.recipient, row.subject, row.text_body, row.html_body)
                delivered = True
                break
            except Exception as e:
                last_error = f'{name}: {e}'
        if delivered:
            row.status = 'sent'
            row.sent_at = datetime.utcnow()
            row.last_error = None
            sent += 1
        else:
            row.last_error = (str(last_error) or 'no provider configured')[:500]
            if row.attempts >= EmailOutbox.MAX_ATTEMPTS:
                row.status = 'failed'
            failed += 1
        db.session.commit()

    return sent, failed


_gmail_token = {'value': None, 'expires_at': 0.0}


def _gmail_access_token():
    """Mint (and cache) a Gmail API access token from the stored refresh token."""
    now = time.time()
    if _gmail_token['value'] and _gmail_token['expires_at'] > now + 60:
        return _gmail_token['value']

    client_id = current_app.config.get('GMAIL_CLIENT_ID')
    client_secret = current_app.config.get('GMAIL_CLIENT_SECRET')
    refresh_token = current_app.config.get('GMAIL_REFRESH_TOKEN')
    if not (client_id and client_secret and refresh_token):
        raise RuntimeError('GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET / GMAIL_REFRESH_TOKEN '
                           'are not all configured')

    resp = requests.post(
        'https://oauth2.googleapis.com/token',
        data={
            'client_id': client_id,
            'client_secret': client_secret,
            'refresh_token': refresh_token,
            'grant_type': 'refresh_token',
        },
        timeout=10,
    )
    if resp.status_code != 200:
        body = resp.text[:300]
        hint = ''
        if 'invalid_grant' in body:
            hint = (
                ' - the refresh token was rejected. Most common cause: the OAuth client is '
                'External and still in "Testing", and Google revokes those refresh tokens '
                'after 7 days. Create/keep the client as Internal (project owned by the '
                'Workspace account) and re-run scripts/gmail_oauth_setup.py.'
            )
        raise RuntimeError(f'token endpoint returned {resp.status_code}: {body}{hint}')
    payload = resp.json()
    if 'access_token' not in payload:
        raise RuntimeError(f'token endpoint returned no access_token: {str(payload)[:200]}')

    _gmail_token['value'] = payload['access_token']
    _gmail_token['expires_at'] = now + int(payload.get('expires_in', 3600))
    return _gmail_token['value']


def check_gmail_api():
    """Prove the Gmail API credentials work. Returns (ok, detail)."""
    try:
        token = _gmail_access_token()
        return True, f'access token obtained ({token[:10]}...)'
    except Exception as e:
        return False, str(e)[:300]


def _send_gmail_api(to, subject, body, html=None):
    """Send through the Gmail API over HTTPS.

    Render blocks outbound SMTP ([Errno 101] Network is unreachable), so HTTPS to
    googleapis.com is the only way to use the club's Gmail account directly. Auth
    is a one-time OAuth consent (scripts/gmail_oauth_setup.py); because
    klubinvestoru.com is a Workspace domain the client is "Internal", which needs
    no Google verification and issues a refresh token that does not expire.
    """
    from email.message import EmailMessage

    sender = current_app.config.get('GMAIL_SENDER') or _sender()
    if not sender:
        raise RuntimeError('GMAIL_SENDER/MAIL_DEFAULT_SENDER must be set')

    msg = EmailMessage()
    msg['To'] = to
    msg['From'] = sender
    msg['Subject'] = subject
    msg.set_content(body or '')
    if html:
        msg.add_alternative(html, subtype='html')

    resp = requests.post(
        'https://gmail.googleapis.com/gmail/v1/users/me/messages/send',
        headers={'Authorization': f'Bearer {_gmail_access_token()}'},
        json={'raw': base64.urlsafe_b64encode(msg.as_bytes()).decode('ascii')},
        timeout=15,
    )
    if resp.status_code >= 300:
        raise RuntimeError(f'gmail api returned {resp.status_code}: {resp.text[:200]}')

    current_app.logger.info(f'Email sent to {to} via Gmail API')
    return True


def _enqueue(to, subject, body, html=None, error=None):
    """Park an undeliverable email in the outbox. Never raises."""
    from .extensions import db
    from .models import EmailOutbox
    try:
        db.session.add(EmailOutbox(
            recipient=to,
            subject=subject,
            text_body=body,
            html_body=html,
            last_error=(str(error)[:500] if error else None),
        ))
        db.session.commit()
        return True
    except Exception as e:
        try:
            db.session.rollback()
        except Exception:
            pass
        current_app.logger.error(f'Could not queue email to {to}: {e}')
        return False


def outbox_pending_count():
    """Number of emails waiting for the relay (diagnostics / admin display)."""
    try:
        from .models import EmailOutbox
        return EmailOutbox.query.filter_by(status='pending').count()
    except Exception:
        return None


def send_email_async(to, subject, body, html=None):
    """Fire-and-forget send, so a slow or dead provider never blocks a request.

    Used by the auth flows: the pages show a generic "we sent you a link"
    message anyway, so there is nothing useful to wait for.
    """
    app = current_app._get_current_object()

    def _run():
        with app.app_context():
            try:
                send_email(to, subject, body, html)
            except Exception as e:
                app.logger.error(f'Background email to {to} failed: {e}')

    threading.Thread(target=_run, daemon=True, name='send-email').start()
    return True


def _sender():
    return (current_app.config.get('MAIL_DEFAULT_SENDER')
            or current_app.config.get('MAIL_USERNAME'))


def _send_brevo(to, subject, body, html=None):
    """Send via Brevo (Sendinblue) HTTPS API. Its free tier verifies a single
    sender *email* (no domain needed) - easiest drop-in for this app."""
    import requests
    key = current_app.config.get('BREVO_API_KEY')
    sender = _sender()
    if not (key and sender):
        raise ValueError('BREVO_API_KEY and MAIL_DEFAULT_SENDER must be set')
    payload = {
        'sender': {'email': sender},
        'to': [{'email': to}],
        'subject': subject,
        'textContent': body,
    }
    if html:
        payload['htmlContent'] = html
    r = requests.post('https://api.brevo.com/v3/smtp/email',
                      headers={'api-key': key, 'Content-Type': 'application/json',
                               'accept': 'application/json'},
                      json=payload, timeout=15)
    if r.status_code in (200, 201, 202):
        current_app.logger.info(f'Email sent to {to} via Brevo')
        return True
    raise Exception(f'Brevo {r.status_code}: {r.text[:200]}')


def _send_resend(to, subject, body, html=None):
    """Send via Resend HTTPS API (requires a verified sending domain)."""
    import requests
    key = current_app.config.get('RESEND_API_KEY')
    sender = _sender()
    if not (key and sender):
        raise ValueError('RESEND_API_KEY and MAIL_DEFAULT_SENDER must be set')
    r = requests.post('https://api.resend.com/emails',
                      headers={'Authorization': f'Bearer {key}',
                               'Content-Type': 'application/json'},
                      json={'from': sender, 'to': [to], 'subject': subject,
                            'text': body, 'html': html or body},
                      timeout=15)
    if r.status_code in (200, 201, 202):
        current_app.logger.info(f'Email sent to {to} via Resend')
        return True
    raise Exception(f'Resend {r.status_code}: {r.text[:200]}')


def _send_sendgrid(to, subject, body, html=None):
    """Send email using SendGrid API."""
    from sendgrid import SendGridAPIClient
    from sendgrid.helpers.mail import Mail
    
    sendgrid_api_key = current_app.config['SENDGRID_API_KEY']
    sender = _sender()
    
    if not sender:
        raise ValueError("MAIL_DEFAULT_SENDER or MAIL_USERNAME must be set")
    
    message = Mail(
        from_email=sender,
        to_emails=to,
        subject=subject,
        plain_text_content=body,
        html_content=html
    )
    
    sg = SendGridAPIClient(sendgrid_api_key)
    response = sg.send(message)
    
    if response.status_code in (200, 201, 202):
        current_app.logger.info(f'Email sent to {to} via SendGrid')
        return True
    else:
        raise Exception(f'SendGrid returned status {response.status_code}')


def _send_smtp(to, subject, body, html=None):
    """Send over SMTP with a hard socket timeout.

    Flask-Mail 0.9.1 has no timeout setting, so a blocked SMTP port (Render's
    free tier blocks 25/465/587) used to hang the request for minutes. Talk to
    smtplib directly with an explicit timeout instead.
    """
    import smtplib
    from email.message import EmailMessage

    cfg = current_app.config
    host = cfg.get('MAIL_SERVER')
    port = int(cfg.get('MAIL_PORT') or 587)
    user = cfg.get('MAIL_USERNAME')
    password = cfg.get('MAIL_PASSWORD')
    sender = _sender() or user
    timeout = int(cfg.get('MAIL_TIMEOUT') or 10)

    if not (host and sender):
        raise ValueError('MAIL_SERVER and MAIL_DEFAULT_SENDER must be set')

    msg = EmailMessage()
    msg['Subject'] = subject
    msg['From'] = sender
    msg['To'] = to
    msg.set_content(body or '')
    if html:
        msg.add_alternative(html, subtype='html')

    if cfg.get('MAIL_USE_TLS', True):
        server = smtplib.SMTP(host, port, timeout=timeout)
        server.ehlo()
        server.starttls()
    else:
        server = smtplib.SMTP_SSL(host, port, timeout=timeout)
    try:
        if user and password:
            server.login(user, password)
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass

    current_app.logger.info(f'Email sent to {to} via SMTP')
    return True


_MAIL_FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif"
_MAIL_MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, 'Liberation Mono', monospace"


def _terminal_email(kicker, title, intro, url, cta, note, unsubscribe_url=None):
    """Compact terminal-styled transactional email (dark ink + green accent).

    Table layout and inline styles only, so it renders in Gmail / Apple Mail /
    Outlook. Callers always pass a plain-text body too, so nothing depends on
    the HTML surviving.
    """
    unsub = (f' <a href="{unsubscribe_url}" style="color:#9aa5b1;">Odhlásit / Unsubscribe</a>'
             if unsubscribe_url else '')
    return f'''<!DOCTYPE html>
<html>
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0"></head>
<body style="margin:0;padding:0;background:#f5f7f9;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="background:#f5f7f9;padding:28px 12px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:560px;background:#0f1419;border:1px solid #1a2028;border-radius:16px;overflow:hidden;">
        <tr><td style="padding:12px 16px;background:#141a21;border-bottom:1px solid #1a2028;">
          <span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:#ff5f57;"></span>
          <span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:#febc2e;margin-left:5px;"></span>
          <span style="display:inline-block;width:9px;height:9px;border-radius:50%;background:#28c840;margin-left:5px;"></span>
          <span style="font-family:{_MAIL_MONO};font-size:11px;letter-spacing:.14em;color:#c5cdd4;font-weight:700;margin-left:12px;vertical-align:middle;">KI ASSET MANAGEMENT</span>
        </td></tr>
        <tr><td style="height:3px;background:#2cce7e;"></td></tr>
        <tr><td style="padding:28px 26px 8px 26px;">
          <div style="font-family:{_MAIL_MONO};font-size:11px;letter-spacing:.16em;color:#6b7682;font-weight:700;text-transform:uppercase;">{kicker}</div>
          <h1 style="margin:10px 0 12px 0;font-family:{_MAIL_FONT};font-size:21px;line-height:1.3;color:#e6ebef;font-weight:700;">{title}</h1>
          <p style="margin:0 0 22px 0;font-family:{_MAIL_FONT};font-size:15px;line-height:1.65;color:#9aa5b1;">{intro}</p>
          <table role="presentation" cellspacing="0" cellpadding="0"><tr><td style="border-radius:10px;background:#2cce7e;">
            <a href="{url}" style="display:inline-block;padding:13px 26px;font-family:{_MAIL_MONO};font-size:13px;font-weight:700;letter-spacing:.06em;text-transform:uppercase;color:#0f1419;text-decoration:none;">{cta}</a>
          </td></tr></table>
          <p style="margin:22px 0 6px 0;font-family:{_MAIL_MONO};font-size:10px;letter-spacing:.12em;text-transform:uppercase;color:#6b7682;">or paste this link</p>
          <div style="font-family:{_MAIL_MONO};font-size:12px;line-height:1.5;color:#9aa5b1;background:#141a21;border:1px solid #1a2028;border-radius:8px;padding:10px 12px;word-break:break-all;">{url}</div>
          <p style="margin:18px 0 0 0;font-family:{_MAIL_MONO};font-size:11px;line-height:1.6;color:#6b7682;">{note}</p>
        </td></tr>
        <tr><td style="padding:18px 26px 24px 26px;border-top:1px solid #1a2028;">
          <p style="margin:0;font-family:{_MAIL_FONT};font-size:12px;color:#6b7682;">Analyst Performance Tracker &middot; Klub Investorů</p>
        </td></tr>
      </table>
      <div style="max-width:560px;margin:14px auto 0;font-family:{_MAIL_FONT};font-size:11px;color:#9aa5b1;text-align:center;">This is an automated message.{unsub}</div>
    </td></tr>
  </table>
</body>
</html>'''


def send_password_setup_email(user, token, background=False):
    """Send the account-setup (activation) email."""
    from flask import url_for

    subject = 'Set up your password for Analyst Performance Tracker'
    setup_url = url_for('auth.set_password', token=token, _external=True)

    body = f'''Hello,

You have been invited to set up your account at Analyst Performance Tracker.

Please click the following link to create your password (valid for 24 hours):

{setup_url}

If you did not expect this invitation, please ignore this email.

Best regards,
The Analyst Performance Tracker Team
'''

    html = _terminal_email(
        kicker='Account setup',
        title='Create your password',
        intro='You have been invited to set up your account at Analyst Performance '
              'Tracker. Choose a password to get started.',
        url=setup_url,
        cta='Set password',
        note='This link expires in 24 hours. If you did not expect this invitation, '
             'you can safely ignore this email.',
    )
    sender = send_email_async if background else send_email
    return sender(user.email, subject, body, html)


def send_password_reset_email(user, token, background=False):
    """Send the password-reset email."""
    from flask import url_for

    subject = 'Reset your password for Analyst Performance Tracker'
    reset_url = url_for('auth.reset_password', token=token, _external=True)

    body = f'''Hello,

You have requested to reset your password for Analyst Performance Tracker.

Please click the following link to choose a new password (valid for 24 hours):

{reset_url}

If you did not request this, please ignore this email.

Best regards,
The Analyst Performance Tracker Team
'''

    html = _terminal_email(
        kicker='Password reset',
        title='Reset your password',
        intro='You requested a password reset for Analyst Performance Tracker. '
              'Choose a new password below.',
        url=reset_url,
        cta='Reset password',
        note='This link expires in 24 hours. If you did not request this, you can '
             'safely ignore this email.',
    )
    sender = send_email_async if background else send_email
    return sender(user.email, subject, body, html)


def unsubscribe_token(user):
    from itsdangerous import URLSafeSerializer
    return URLSafeSerializer(current_app.config['SECRET_KEY'], salt='hot-stock-unsubscribe').dumps(user.id)


def user_from_unsubscribe_token(token):
    from itsdangerous import URLSafeSerializer, BadSignature
    from .models import User
    try:
        user_id = URLSafeSerializer(current_app.config['SECRET_KEY'], salt='hot-stock-unsubscribe').loads(token)
    except BadSignature:
        return None
    return User.query.get(user_id) if isinstance(user_id, int) else None


def send_hot_stock_emails(proposal, sender, recipients):
    """Alert members about a hot purchase proposal, in the background.

    Each message carries its own unsubscribe link. Returns the number queued.
    """
    from flask import url_for
    from html import escape
    company = proposal.company_name
    ticker = proposal.ticker if proposal.ticker != '—' else ''
    who = sender.full_name or sender.email.split('@')[0]
    url = url_for('voting.detail', proposal_id=proposal.id, _external=True)
    label = f'{company} ({ticker})' if ticker else company
    subject = f'🔥 HOT: {label} – hlasování o nákupu'
    reason = (proposal.rationale or '').strip()
    short = reason if len(reason) <= 400 else reason[:400].rstrip() + '…'
    messages = []
    for user in recipients:
        unsubscribe_url = url_for('voting.unsubscribe', token=unsubscribe_token(user), _external=True)
        body = (f'{who} navrhuje nákup {label} a prosí o rychlé hlasování.\n\n'
                + (f'{short}\n\n' if short else '')
                + f'Hlasovat: {url}\n\n'
                f'Nechcete tato upozornění dostávat? Odhlásit: {unsubscribe_url}\n')
        html = _terminal_email(
            kicker='Hot stock · hlasování',
            title=escape(f'{label}: hlasujte o nákupu'),
            intro=escape(f'{who} navrhuje nákup a prosí o rychlé hlasování.')
                  + (f'<br><br><em>{escape(short)}</em>' if short else ''),
            url=url,
            cta='Hlasovat',
            note='Upozornění dostávají všichni aktivní členové klubu.',
            unsubscribe_url=unsubscribe_url,
        )
        messages.append((user.email, subject, body, html))

    app = current_app._get_current_object()

    def _run():
        with app.app_context():
            for to, subj, text, markup in messages:
                try:
                    send_email(to, subj, text, markup)
                except Exception as e:
                    app.logger.error(f'Hot stock email failed: {e}')

    threading.Thread(target=_run, daemon=True, name='hot-stock-emails').start()
    return len(messages)
