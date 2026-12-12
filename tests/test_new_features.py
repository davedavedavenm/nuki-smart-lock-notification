"""Tests for webhook wake path, quiet hours, door-state tracking, alerts and audit log."""
import os
import json
import time
import hmac
import hashlib
import smtplib
import ssl
import pytest
from datetime import datetime

from scripts.nuki.utils import WakeSignal, DoorStateStore
from scripts.nuki.notification import Notifier
from web.audit import AuditLog


class FakeConfig:
    """Minimal config stand-in for Notifier tests"""
    def __init__(self, **kw):
        self.notification_type = 'none'
        self.digest_mode = False
        self.digest_interval = 3600
        self.notify_auto_lock = True
        self.notify_system_events = True
        self.quiet_hours_enabled = False
        self.quiet_start = '22:00'
        self.quiet_end = '07:00'
        self.excluded_users = []
        self.excluded_actions = []
        self.excluded_triggers = []
        self.telegram_bot_token = ''
        self.telegram_chat_id = ''
        self.telegram_use_emoji = False
        self.telegram_format = 'compact'
        self.smtp_server = ''
        self.email_recipient = ''
        self.email_subject_prefix = 'Nuki'
        self.use_html_email = False
        self.__dict__.update(kw)


def make_event(**kw):
    event = {
        'lock_name': 'Front Door',
        'lock_id': 1,
        'event_type': 'Unlock',
        'action': 1,
        'trigger': 4,
        'user_name': 'Dave',
        'date': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'event_id': 999,
    }
    event.update(kw)
    return event


# ---------------------------------------------------------------------------
# WakeSignal
# ---------------------------------------------------------------------------

def test_wake_signal_roundtrip(tmp_path):
    wake = WakeSignal(str(tmp_path))
    assert not wake.consume()
    assert wake.trigger()
    assert wake.consume()
    assert not wake.consume()


# ---------------------------------------------------------------------------
# DoorStateStore
# ---------------------------------------------------------------------------

def test_door_state_store_transitions(tmp_path):
    store = DoorStateStore(str(tmp_path))
    assert store.get(123) is None
    prev, cur = store.update(123, 3)
    assert prev is None and cur == 3
    prev, cur = store.update(123, 4)
    assert prev == 3 and cur == 4
    # persists across instances
    store2 = DoorStateStore(str(tmp_path))
    assert store2.get(123) == 4
    assert DoorStateStore.describe(4) == "Opened"
    assert DoorStateStore.describe(3) == "Closed"


# ---------------------------------------------------------------------------
# Quiet hours
# ---------------------------------------------------------------------------

def test_quiet_hours_disabled():
    n = Notifier(FakeConfig())
    assert not n.in_quiet_hours(datetime(2026, 9, 5, 23, 0))


def test_quiet_hours_overnight_window():
    n = Notifier(FakeConfig(quiet_hours_enabled=True, quiet_start='22:00', quiet_end='07:00'))
    assert n.in_quiet_hours(datetime(2026, 9, 5, 23, 30))
    assert n.in_quiet_hours(datetime(2026, 9, 5, 22, 0))
    assert n.in_quiet_hours(datetime(2026, 9, 5, 6, 59))
    assert not n.in_quiet_hours(datetime(2026, 9, 5, 7, 0))
    assert not n.in_quiet_hours(datetime(2026, 9, 5, 12, 0))


def test_quiet_hours_same_day_window():
    n = Notifier(FakeConfig(quiet_hours_enabled=True, quiet_start='01:00', quiet_end='05:00'))
    assert n.in_quiet_hours(datetime(2026, 9, 5, 3, 0))
    assert not n.in_quiet_hours(datetime(2026, 9, 5, 5, 0))
    assert not n.in_quiet_hours(datetime(2026, 9, 5, 0, 59))


def test_quiet_hours_defers_notification(monkeypatch):
    cfg = FakeConfig(quiet_hours_enabled=True, quiet_start='00:00', quiet_end='23:59')
    n = Notifier(cfg)
    sent = []
    monkeypatch.setattr(n, 'send_telegram', lambda m: sent.append(m) or True)
    result = n.send_notification(make_event())
    assert result is False
    assert len(n.digest_events) == 1
    assert n.quiet_flush_pending
    assert not sent


# ---------------------------------------------------------------------------
# System alerts
# ---------------------------------------------------------------------------

def test_send_alert_uses_telegram_when_configured(monkeypatch):
    cfg = FakeConfig(notification_type='none', telegram_bot_token='t', telegram_chat_id='c')
    n = Notifier(cfg)
    sent = []
    monkeypatch.setattr(n, 'send_telegram', lambda m: sent.append(m) or True)
    monkeypatch.setattr(n, 'send_email', lambda s, b: sent.append(('email', s)) or True)
    assert n.send_alert("test failure alert")
    assert len(sent) == 1 and 'test failure alert' in sent[0]


def test_send_alert_falls_back_to_email(monkeypatch):
    cfg = FakeConfig(smtp_server='smtp.example.com', email_recipient='a@b.c')
    n = Notifier(cfg)
    sent = []
    monkeypatch.setattr(n, 'send_email', lambda s, b: sent.append((s, b)) or True)
    assert n.send_alert("email only alert")
    assert len(sent) == 1


def test_send_alert_no_channel_returns_false():
    n = Notifier(FakeConfig())
    assert not n.send_alert("nowhere to go")


# ---------------------------------------------------------------------------
# AuditLog
# ---------------------------------------------------------------------------

def test_audit_log_record_and_recent(tmp_path):
    audit = AuditLog(str(tmp_path))
    audit.record('login.success', actor='dave', ip='10.0.0.1')
    audit.record('login.failure', actor='eve', status='failure', ip='10.0.0.2')
    entries = audit.recent()
    assert len(entries) == 2
    assert entries[0]['action'] == 'login.failure'  # newest first
    assert entries[1]['actor'] == 'dave'
    failures = audit.recent(status_filter='failure')
    assert len(failures) == 1
    logins = audit.recent(action_filter='login')
    assert len(logins) == 2


def test_audit_log_rotation(tmp_path, monkeypatch):
    import web.audit as audit_mod
    monkeypatch.setattr(audit_mod, 'MAX_BYTES', 500)
    audit = AuditLog(str(tmp_path))
    for i in range(100):
        audit.record(f'action.{i}', detail='x' * 20)
    entries = audit.recent(limit=1000)
    assert 0 < len(entries) < 100
    assert entries[0]['action'] == 'action.99'


# ---------------------------------------------------------------------------
# Webhook endpoint (Flask)
# ---------------------------------------------------------------------------

def _login_admin(client):
    return client.post('/login', data={'username': 'admin', 'password': 'nukiadmin'},
                       follow_redirects=True)


def _enroll_and_elevate(app):
    """Enroll TOTP for the fixture admin and open an elevated session"""
    import time as _time
    import web.app as app_module
    from web import totp as totp_lib
    begun = app.post('/api/totp/enroll/begin', json={}).get_json()
    code = totp_lib._code_at(begun['secret'], int(_time.time() // 30))
    assert app.post('/api/totp/enroll/finish', json={'code': code}).status_code == 200
    app_module.config.user_management_enabled = True


def test_webhook_rejects_bad_secret(app):
    import web.app as app_module
    app_module.config.webhook_secret = 'correct-secret'
    resp = app.post('/webhook/nuki/wrong-secret', json={})
    assert resp.status_code == 403
    assert not os.path.exists(app_module.wake_signal.path)
    entries = app_module.audit.recent(action_filter='webhook.rejected')
    assert len(entries) == 1


def test_webhook_accepts_good_secret_and_wakes(app):
    import web.app as app_module
    app_module.config.webhook_secret = 'correct-secret'
    app_module.config.webhook_enabled = True
    resp = app.post('/webhook/nuki/correct-secret', json={})
    assert resp.status_code == 200
    assert resp.get_json()['status'] == 'ok'
    assert os.path.exists(app_module.wake_signal.path)
    assert app_module.wake_signal.consume()


def test_webhook_valid_secret_but_disabled(app):
    import web.app as app_module
    app_module.config.webhook_secret = 'correct-secret'
    app_module.config.webhook_enabled = False
    resp = app.post('/webhook/nuki/correct-secret', json={})
    assert resp.status_code == 200
    assert resp.get_json()['status'] == 'ignored'
    assert not os.path.exists(app_module.wake_signal.path)


def test_webhook_signature_verified_and_mismatch_audited(app):
    import hashlib
    import web.app as app_module
    app_module.config.webhook_secret = 'correct-secret'
    app_module.config.webhook_signature_secret = 'a' * 40
    app_module.config.webhook_enabled = True
    body = json.dumps([{"smartlockId": 1}])

    good = hmac.new(b'a' * 40, body.encode(), hashlib.sha256).hexdigest()
    resp = app.post('/webhook/nuki/correct-secret', data=body,
                    content_type='application/json',
                    headers={'X-Nuki-Signature-Sha256': good})
    assert resp.status_code == 200
    entries = app_module.audit.recent(action_filter='webhook.hit')
    assert 'signature=verified' in entries[0]['detail']

    resp = app.post('/webhook/nuki/correct-secret', data=body,
                    content_type='application/json',
                    headers={'X-Nuki-Signature-Sha256': 'deadbeef'})
    assert resp.status_code == 200  # URL secret still admits it
    entries = app_module.audit.recent(action_filter='webhook.hit')
    assert 'signature=MISMATCH' in entries[0]['detail']


def test_telegram_delivery_uses_bounded_https_transport(monkeypatch):
    from scripts.nuki import notification as notification_module

    cfg = FakeConfig(telegram_bot_token='test-token', telegram_chat_id='123')
    n = Notifier(cfg)
    calls = []

    class Response:
        status_code = 200

    def fake_post(url, data, timeout, allow_redirects):
        calls.append((url, data, timeout, allow_redirects))
        return Response()

    monkeypatch.setattr(notification_module.requests, 'post', fake_post)
    assert n.send_telegram('offline test') is True
    assert calls[0][0] == 'https://api.telegram.org/bottest-token/sendMessage'
    assert calls[0][1]['chat_id'] == '123'
    assert calls[0][2] == notification_module.NOTIFICATION_TRANSPORT_TIMEOUT
    assert calls[0][3] is False


def test_telegram_delivery_timeout_fails_closed(monkeypatch):
    from requests.exceptions import Timeout
    from scripts.nuki import notification as notification_module

    n = Notifier(FakeConfig(telegram_bot_token='test-token', telegram_chat_id='123'))
    calls = []

    def fake_post(url, data, timeout, allow_redirects):
        calls.append((timeout, allow_redirects))
        raise Timeout('simulated timeout')

    monkeypatch.setattr(notification_module.requests, 'post', fake_post)
    assert n.send_telegram('offline test') is False
    assert calls == [(notification_module.NOTIFICATION_TRANSPORT_TIMEOUT, False)]


def test_telegram_redirect_is_not_followed(monkeypatch):
    from scripts.nuki import notification as notification_module

    n = Notifier(FakeConfig(telegram_bot_token='test-token', telegram_chat_id='123'))
    calls = []

    class Redirect:
        status_code = 302
        text = 'redirect rejected'

    def fake_post(url, data, timeout, allow_redirects):
        calls.append((url, data, allow_redirects))
        return Redirect()

    monkeypatch.setattr(notification_module.requests, 'post', fake_post)
    assert n.send_telegram('offline test') is False
    assert len(calls) == 1
    assert calls[0][0].startswith('https://api.telegram.org/')
    assert calls[0][2] is False


def test_email_delivery_uses_bounded_starttls_transport(monkeypatch):
    from scripts.nuki import notification as notification_module

    cfg = FakeConfig(
        smtp_server='smtp.example.invalid', smtp_port=587,
        email_sender='sender@example.invalid',
        email_recipient='recipient@example.invalid',
        email_username='user', email_password='password',
    )
    n = Notifier(cfg)
    calls = []

    class FakeSMTP:
        def __init__(self, host, port, timeout):
            calls.append(('connect', host, port, timeout))

        def starttls(self, context):
            calls.append(('starttls', context))

        def login(self, username, password):
            calls.append(('login', username))

        def sendmail(self, sender, recipient, body):
            calls.append(('sendmail', sender, recipient))

        def quit(self):
            calls.append(('quit',))

    monkeypatch.setattr(notification_module.smtplib, 'SMTP', FakeSMTP)
    assert n.send_email('offline test', 'body') is True
    assert calls[0] == (
        'connect', 'smtp.example.invalid', 587,
        notification_module.NOTIFICATION_TRANSPORT_TIMEOUT,
    )
    starttls_call = next(call for call in calls if call[0] == 'starttls')
    context = starttls_call[1]
    assert context.verify_mode == notification_module.ssl.CERT_REQUIRED
    assert context.check_hostname is True


@pytest.mark.parametrize('failure_kind', [
    'starttls_unavailable',
    'invalid_certificate_chain',
    'wrong_hostname',
])
def test_email_starttls_failures_stop_before_auth_or_send(monkeypatch, failure_kind):
    from scripts.nuki import notification as notification_module

    calls = []

    class FailingSMTP:
        def __init__(self, host, port, timeout):
            calls.append('connect')

        def starttls(self, context):
            calls.append(('starttls', context.verify_mode, context.check_hostname))
            if failure_kind == 'starttls_unavailable':
                raise smtplib.SMTPNotSupportedError('STARTTLS unavailable')
            verify_code = 62 if failure_kind == 'wrong_hostname' else 20
            raise ssl.SSLCertVerificationError(verify_code, 'simulated verification failure')

        def login(self, username, password):
            calls.append('login')

        def sendmail(self, sender, recipient, body):
            calls.append('sendmail')

    monkeypatch.setattr(notification_module.smtplib, 'SMTP', FailingSMTP)
    n = Notifier(FakeConfig(
        smtp_server='smtp.example.invalid', smtp_port=587,
        email_sender='sender@example.invalid',
        email_recipient='recipient@example.invalid',
        email_username='user', email_password='password',
    ))
    assert n.send_email('offline test', 'body') is False
    assert calls[0] == 'connect'
    assert calls[1] == ('starttls', notification_module.ssl.CERT_REQUIRED, True)
    assert 'login' not in calls
    assert 'sendmail' not in calls


def test_email_delivery_connection_timeout_fails_closed(monkeypatch):
    from scripts.nuki import notification as notification_module

    calls = []

    def fail_connect(host, port, timeout):
        calls.append(timeout)
        raise TimeoutError('simulated timeout')

    monkeypatch.setattr(notification_module.smtplib, 'SMTP', fail_connect)
    n = Notifier(FakeConfig(
        smtp_server='smtp.example.invalid', smtp_port=587,
        email_sender='sender@example.invalid',
        email_recipient='recipient@example.invalid',
        email_username='user', email_password='password',
    ))
    assert n.send_email('offline test', 'body') is False
    assert calls == [notification_module.NOTIFICATION_TRANSPORT_TIMEOUT]


def test_webhook_requires_post(app):
    import web.app as app_module
    app_module.config.webhook_secret = 'correct-secret'
    resp = app.get('/webhook/nuki/correct-secret')
    assert resp.status_code == 405


def test_audit_page_requires_admin(app):
    resp = app.get('/admin/audit', follow_redirects=True)
    assert b'Login' in resp.data
    _login_admin(app)
    resp = app.get('/admin/audit')
    assert resp.status_code == 200


def test_audit_api_returns_entries(app):
    import web.app as app_module
    _login_admin(app)
    app_module.audit.record('test.entry', actor='admin')
    resp = app.get('/api/audit')
    assert resp.status_code == 200
    data = resp.get_json()
    assert any(e['action'] == 'test.entry' for e in data)


def test_failed_login_is_audited_and_alerts(app, monkeypatch):
    import web.app as app_module
    alerts = []
    monkeypatch.setattr(app_module, '_send_alert_async', lambda msg, subject=None: alerts.append(msg))
    with app_module._RATE_LOCK:
        app_module._login_alert_times.clear()
    resp = app.post('/login', data={'username': 'admin', 'password': 'wrongpass'})
    assert resp.status_code == 200
    entries = app_module.audit.recent(action_filter='login.failure')
    assert len(entries) == 1
    assert alerts  # rate limiter allows the first one


# ---------------------------------------------------------------------------
# Filter modes (all / include / exclude)
# ---------------------------------------------------------------------------

def test_filter_mode_all_notifies_everything():
    n = Notifier(FakeConfig(filter_mode='all', excluded_actions=['1']))
    assert not n._should_filter_event(make_event(action=1))


def test_filter_mode_include_allowlist():
    n = Notifier(FakeConfig(filter_mode='include', excluded_actions=['2']))
    assert not n._should_filter_event(make_event(action=2))     # selected -> notify
    assert n._should_filter_event(make_event(action=1))         # not selected -> muted


def test_filter_mode_include_empty_list_means_no_restriction():
    n = Notifier(FakeConfig(filter_mode='include', excluded_actions=[]))
    assert not n._should_filter_event(make_event(action=1))
    assert not n._should_filter_event(make_event(action=2))


def test_filter_mode_include_users_dimension():
    n = Notifier(FakeConfig(filter_mode='include', excluded_users=['Dave']))
    assert not n._should_filter_event(make_event(user_name='Dave'))
    assert n._should_filter_event(make_event(user_name='Jennifer'))


def test_filter_mode_exclude_legacy():
    n = Notifier(FakeConfig(filter_mode='exclude', excluded_actions=['1']))
    assert n._should_filter_event(make_event(action=1))         # selected -> muted
    assert not n._should_filter_event(make_event(action=2))     # rest notify


def test_filter_mode_exclude_by_action_name():
    n = Notifier(FakeConfig(filter_mode='exclude', excluded_actions=['Unlock']))
    assert n._should_filter_event(make_event(action=1))         # Unlock (1) is muted
    assert not n._should_filter_event(make_event(action=2))     # Lock (2) notifies


def test_filter_mode_exclude_by_trigger_name():
    n = Notifier(FakeConfig(filter_mode='exclude', excluded_triggers=['Auto Lock']))
    assert n._should_filter_event(make_event(trigger=6))        # Auto Lock (6) is muted
    assert not n._should_filter_event(make_event(trigger=2))    # Button (2) notifies


def test_auto_lock_filtering_by_trigger_six():
    n = Notifier(FakeConfig(notify_auto_lock=False))
    assert n._should_filter_event(make_event(trigger=6, user_name='System'))
    n_allowed = Notifier(FakeConfig(notify_auto_lock=True))
    assert not n_allowed._should_filter_event(make_event(trigger=6, user_name='System'))


def test_system_events_toggle_applies_in_all_modes():
    ev = make_event(event_type='Nuki Bridge', trigger=0, action=None)
    n = Notifier(FakeConfig(filter_mode='all', notify_system_events=True))
    assert not n._should_filter_event(ev)
    n2 = Notifier(FakeConfig(filter_mode='all', notify_system_events=False))
    assert n2._should_filter_event(ev)


def test_config_filter_mode_fallback(mock_config_dir):
    os.environ['CONFIG_DIR'] = os.path.join(mock_config_dir, 'config')
    from scripts.nuki.config import ConfigManager
    cfg = ConfigManager(mock_config_dir)
    assert cfg.filter_mode == 'all'  # no lists configured anywhere
    cfg.config.set('Filter', 'excluded_actions', '1')
    cfg._save_config(cfg.config, cfg.config_path)
    cfg.reload()
    assert cfg.filter_mode == 'exclude'  # legacy config keeps its semantics


# ---------------------------------------------------------------------------
# Event actor naming (button presses / system events are not "Unknown User")
# ---------------------------------------------------------------------------

def test_event_actor_naming(mock_config_dir):
    os.environ['CONFIG_DIR'] = os.path.join(mock_config_dir, 'config')
    from scripts.nuki.config import ConfigManager
    from scripts.nuki.api import NukiAPI
    api = NukiAPI(ConfigManager(mock_config_dir))
    assert api.get_event_user_name(6, None) == "Auto Lock"
    assert api.get_event_user_name(2, None) == "Button Press"
    assert api.get_event_user_name(0, None) == "System"
    assert api.get_event_user_name(None, None) == "Unknown User"
    assert api.get_trigger_description(255) == "Unknown"


# ---------------------------------------------------------------------------
# Nuki user management (rename / disable / delete)
# ---------------------------------------------------------------------------

def test_nuki_user_edit_requires_admin(app):
    import web.app as app_module
    calls = []
    monkey_updates = lambda aid, name=None, enabled=None: calls.append((aid, name, enabled)) or {"success": True}
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(app_module.api, 'update_auth', monkey_updates)
    try:
        resp = app.put('/api/nuki-users/abc', json={'name': 'X'})
        assert resp.status_code in (200, 302) or b'Login' in resp.data  # redirected when anon
        assert not calls
        _login_admin(app)
        _enroll_and_elevate(app)
        resp = app.put('/api/nuki-users/abc', json={'name': 'Renamed', 'active': False})
        assert resp.status_code == 200
        assert calls == [('abc', 'Renamed', False)]
        entries = app_module.audit.recent(action_filter='nuki_user.edit')
        assert entries and entries[0]['status'] == 'success'
    finally:
        monkeypatch.undo()


def test_nuki_user_delete_purges_local_temp_codes(app):
    import web.app as app_module
    _login_admin(app)
    _enroll_and_elevate(app)
    app_module.temp_code_db.codes['55'] = {'code': 1234, 'name': 'Guest', 'auth_id': 'hex-id-9', 'created_by': 'admin'}
    app_module.temp_code_db._save_codes()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(app_module.api, '_resolve_auth_entry',
                        lambda aid: {'id': 'hex-id-9', 'authId': 42, 'type': 13, 'name': 'Guest', 'smartlockId': 1})
    monkeypatch.setattr(app_module.api, 'delete_auth', lambda aid: {"success": True})
    try:
        resp = app.delete('/api/nuki-users/hex-id-9')
        assert resp.status_code == 200
        assert resp.get_json()['local_codes_purged'] == 1
        assert '55' not in app_module.temp_code_db.codes
        entries = app_module.audit.recent(action_filter='nuki_user.delete')
        assert entries and 'name=' in entries[0]['detail']
    finally:
        monkeypatch.undo()


def test_nuki_user_edit_reports_api_failure(app):
    import web.app as app_module
    _login_admin(app)
    _enroll_and_elevate(app)
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(app_module.api, 'update_auth',
                        lambda aid, name=None, enabled=None: {"success": False, "message": "Nuki API rejected the update"})
    try:
        resp = app.put('/api/nuki-users/abc123', json={'name': 'X'})
        assert resp.status_code == 502
        entries = app_module.audit.recent(action_filter='nuki_user.edit')
        assert entries[0]['status'] == 'failure'
    finally:
        monkeypatch.undo()


# ---------------------------------------------------------------------------
# Passkey re-registration (descriptors must carry type; fido2 2.x regression)
# ---------------------------------------------------------------------------

def test_begin_registration_with_existing_passkeys(mock_config_dir):
    """Re-registering while already holding passkeys must not raise
    (PublicKeyCredentialDescriptor requires `type` in fido2 2.x)."""
    from fido2.utils import websafe_encode
    os.environ['CONFIG_DIR'] = os.path.join(mock_config_dir, 'config')
    from web import passkeys as pk
    user = {
        'user_handle': None,
        'passkeys': [
            {'id': websafe_encode(b'\x01' * 32), 'id_key': websafe_encode(b'\x02' * 64),
             'name': 'Phone', 'sign_count': 0}
        ],
    }
    options, state = pk.begin_registration(user, 'dave', 'example.com')
    assert options['publicKey']['rp']['id'] == 'example.com'
    excluded = options['publicKey']['excludeCredentials']
    assert excluded and excluded[0]['id']  # existing credential still excluded
    assert state  # ceremony state stored server-side


# ---------------------------------------------------------------------------
# Multi-worker consistency (stale-worker saves must not erase data)
# ---------------------------------------------------------------------------

def test_userdb_stale_worker_does_not_erase_passkeys(tmp_path):
    from web.models import UserDatabase
    db1 = UserDatabase(str(tmp_path))   # "worker A"
    assert db1.add_user('admin', 'pw', 'admin')

    db2 = UserDatabase(str(tmp_path))   # "worker B" — must see worker A's write
    assert db2.user_exists('admin')

    # worker A registers a passkey (like the mobile registration)
    u = db1.get_user('admin')
    u['passkeys'] = [{'id': 'cred-1', 'id_key': 'k1', 'name': 'Phone'}]
    assert db1._save_users()

    # worker B logs in (stamps last_login and saves its copy)
    assert db2.authenticate('admin', 'pw')

    # the passkey must survive worker B's save
    assert db1.get_user('admin')['passkeys'], \
        'stale worker erased the passkey registered through its sibling'
    assert db2.get_user('admin')['passkeys'], \
        'stale worker does not see sibling writes'


def test_tempcode_stale_worker_consistency(tmp_path):
    from web.temp_codes import TemporaryCodeDatabase
    db1 = TemporaryCodeDatabase(str(tmp_path))
    assert db1.add_code('1', '1234', 'Guest', 'admin', '2026-12-01T00:00:00')

    db2 = TemporaryCodeDatabase(str(tmp_path))
    assert db2.get_code('1'), 'stale worker does not see sibling writes'

    assert db2.add_code('2', '5678', 'Cleaner', 'admin', '2026-12-01T00:00:00')
    assert db1.get_code('2'), 'stale worker does not see sibling writes'

    # delete through db2; db1 must not resurrect or erase wrongly
    assert db2.delete_code('1')
    assert db1.get_code('1') is None


# ---------------------------------------------------------------------------
# Security regressions: backup masking, open redirect
# ---------------------------------------------------------------------------

def test_masked_backup_export_never_contains_totp_secret(app):
    import web.app as app_module
    # give the admin a TOTP enrollment, then ensure a masked export cannot
    # possibly leak it
    users = app_module.user_db.users
    users['admin']['totp_secret'] = 'E2ESECRETMASKCHECK'
    users['admin']['passkeys'] = [{'id': 'abc', 'id_key': 'def'}]
    app_module.user_db._save_users()
    _login_admin(app)
    resp = app.get('/api/admin/backup/export?include_secrets=false')
    assert resp.status_code == 200
    assert 'E2ESECRETMASKCHECK' not in resp.data.decode(errors='replace')
    bundle = json.loads(resp.data)
    for username, u in bundle['users'].items():
        assert 'totp_secret' not in u
        assert 'password_hash' not in u


def test_login_next_open_redirect_blocked(app):
    # off-site and protocol-relative targets are ignored
    resp = app.post('/login?next=https://evil.example.com',
                    data={'username': 'admin', 'password': 'nukiadmin'})
    assert 'evil.example.com' not in (resp.headers.get('Location') or '')
    resp = app.post('/login?next=//evil.example.com',
                    data={'username': 'admin', 'password': 'nukiadmin'})
    assert 'evil.example.com' not in (resp.headers.get('Location') or '')
    # same-site relative targets still work
    resp = app.post('/login?next=/activity',
                    data={'username': 'admin', 'password': 'nukiadmin'})
    assert (resp.headers.get('Location') or '').endswith('/activity')


def test_device_label_from_ua():
    from web import passkeys as pk
    cases = {
        'Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1': 'Safari on iPhone',
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36': 'Chrome on Windows',
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Mobile Safari/537.36': 'Chrome on Android',
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15': 'Safari on macOS',
        'Mozilla/5.0 (X11; Ubuntu; Linux x86_64; rv:127.0) Gecko/20100101 Firefox/127.0': 'Firefox on Linux',
        'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36 Edg/126.0': 'Edge on Windows',
        '': 'Unknown device',
    }
    for ua, expected in cases.items():
        assert pk.device_label_from_ua(ua) == expected, f"{ua!r} -> {pk.device_label_from_ua(ua)}"


def test_passkey_rename_endpoint(app):
    import web.app as app_module
    from fido2.utils import websafe_encode
    users = app_module.user_db.users
    users['admin']['passkeys'] = [
        {'id': websafe_encode(b'\x01' * 32), 'id_key': 'dGVzdA==', 'name': 'Home Laptop',
         'device': 'Chrome on Windows', 'created_at': '2026-09-01T10:00:00', 'last_used_at': None, 'sign_count': 0}
    ]
    app_module.user_db._save_users()
    _login_admin(app)
    cid = users['admin']['passkeys'][0]['id']
    resp = app.put('/api/passkeys/' + cid, json={'name': 'My Work Phone'})
    assert resp.status_code == 200
    keys = app.get('/api/passkeys').get_json()['passkeys']
    assert keys[0]['name'] == 'My Work Phone'
    assert keys[0]['device'] == 'Chrome on Windows'
    # empty / too-long rejected
    assert app.put('/api/passkeys/' + cid, json={'name': '   '}).status_code == 400
    assert app.put('/api/passkeys/' + cid, json={'name': 'x' * 41}).status_code == 400
    # unknown id
    assert app.put('/api/passkeys/deadbeef', json={'name': 'X'}).status_code == 404
    # audit written
    entries = app_module.audit.recent(action_filter='passkey.rename')
    assert entries and entries[0]['status'] == 'success'


# ---------------------------------------------------------------------------
# TOTP + lock-user management gating
# ---------------------------------------------------------------------------

def test_totp_roundtrip(app):
    import web.app as app_module
    from web import totp as totp_lib
    _login_admin(app)
    # enroll
    begun = app.post('/api/totp/enroll/begin', json={}).get_json()
    secret = begun['secret']
    code = totp_lib._code_at(secret, int(time.time() // 30))
    done = app.post('/api/totp/enroll/finish', json={'code': code})
    assert done.status_code == 200
    assert app_module.user_db.get_user('admin').get('totp_secret') == secret
    # wrong code rejected, right code elevates
    bad = app.post('/api/totp/verify', json={'code': '000000'})
    assert bad.status_code == 400
    good = app.post('/api/totp/verify', json={'code': totp_lib._code_at(secret, int(time.time() // 30))})
    assert good.status_code == 200
    assert app_module.session.get('totp_until', 0) > time.time()


def test_totp_verify_tolerance_and_garbage():
    from web import totp as totp_lib
    secret = totp_lib.generate_secret()
    code = totp_lib._code_at(secret, int(time.time() // 30) - 1)  # previous step
    assert totp_lib.verify_code(secret, code, window=1)
    assert totp_lib.verify_code(secret, code[:3] + ' ' + code[3:])  # spaced
    assert not totp_lib.verify_code(secret, 'abcdef')
    assert not totp_lib.verify_code(secret, '')


def test_totp_gate_blocks_nuki_user_edit_until_elevated(app):
    import time as _time
    import web.app as app_module
    from web import totp as totp_lib
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(app_module, 'USER_MANAGEMENT_TEST', True, raising=False)
    monkeypatch.setattr(app_module.api, 'update_auth',
                        lambda aid, name=None, enabled=None: {"success": True})
    try:
        _login_admin(app)
        app_module.config.user_management_enabled = True
        # admin has no TOTP enrolled yet -> hard-ish gate with needs_enrollment
        resp = app.put('/api/nuki-users/abc', json={'name': 'X'})
        assert resp.status_code == 403
        assert resp.get_json()['totp_required'] is True
        assert resp.get_json()['enrolled'] is False
        # enroll, then verify, then the write passes
        begun = app.post('/api/totp/enroll/begin', json={}).get_json()
        code = totp_lib._code_at(begun['secret'], int(_time.time() // 30))
        assert app.post('/api/totp/enroll/finish', json={'code': code}).status_code == 200
        resp = app.put('/api/nuki-users/abc', json={'name': 'X'})
        assert resp.status_code == 200
    finally:
        monkeypatch.undo()


def test_user_management_toggle_disabled_blocks_writes(app):
    import web.app as app_module
    from web import totp as totp_lib
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(app_module.api, 'delete_auth', lambda aid: {"success": True})
    monkeypatch.setattr(app_module.api, '_resolve_auth_entry',
                        lambda aid: {'id': aid, 'authId': 1, 'type': 0, 'name': 'X', 'smartlockId': 1})
    try:
        _login_admin(app)
        begun = app.post('/api/totp/enroll/begin', json={}).get_json()
        code = totp_lib._code_at(begun['secret'], int(time.time() // 30))
        app.post('/api/totp/enroll/finish', json={'code': code})
        app_module.config.user_management_enabled = False
        resp = app.delete('/api/nuki-users/abc')
        assert resp.status_code == 403
        assert 'disabled' in resp.get_json()['error']
        app_module.config.user_management_enabled = True
        resp = app.delete('/api/nuki-users/abc')
        assert resp.status_code == 200
    finally:
        monkeypatch.undo()


def test_toggle_endpoint_roundtrip(app, mock_config_dir):
    os.environ['CONFIG_DIR'] = os.path.join(mock_config_dir, 'config')
    _login_admin(app)
    resp = app.post('/api/nuki-user-management/enabled', json={'enabled': True})
    assert resp.status_code == 200
    ini = open(os.path.join(mock_config_dir, 'config', 'config.ini')).read()
    assert 'user_management_enabled = true' in ini
    resp = app.get('/api/nuki-user-management/enabled')
    assert resp.get_json()['enabled'] is True


def test_nuki_user_create_gated_and_audited(app):
    import web.app as app_module
    _login_admin(app)
    _enroll_and_elevate(app)
    calls = []
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(app_module.api, 'create_auth',
                        lambda name, code, remote_allowed=True: calls.append((name, code)) or {"success": True})
    try:
        # toggle off -> 403
        app_module.config.user_management_enabled = False
        resp = app.post('/api/nuki-users', json={'name': 'Cleaner', 'code': '556677'})
        assert resp.status_code == 403
        assert not calls
        # toggle on -> creates
        app_module.config.user_management_enabled = True
        resp = app.post('/api/nuki-users', json={'name': 'Cleaner', 'code': '556677'})
        assert resp.status_code == 200
        assert calls == [('Cleaner', '556677')]
        entries = app_module.audit.recent(action_filter='nuki_user.create')
        assert entries and entries[0]['status'] == 'success'
    finally:
        monkeypatch.undo()


def test_totp_reset_by_admin(app):
    import web.app as app_module
    from web import totp as totp_lib
    # seed a second admin-like user with an enrollment
    users = app_module.user_db.users
    users['jenny'] = {'password_hash': 'x', 'role': 'admin', 'active': True,
                      'created_at': '2026-09-05T00:00:00', 'totp_secret': 'JBSWY3DPEHPK3PXP'}
    app_module.user_db._save_users()
    _login_admin(app)
    # own-account reset refused (self-service only)
    resp = app.post('/api/users/manage/admin/totp/reset', json={})
    assert resp.status_code == 400
    # resetting another admin requires the acting admin's own elevation
    resp = app.post('/api/users/manage/jenny/totp/reset', json={})
    assert resp.status_code == 403
    _enroll_and_elevate(app)
    resp = app.post('/api/users/manage/jenny/totp/reset', json={})
    assert resp.status_code == 200
    assert not app_module.user_db.get_user('jenny').get('totp_secret')
    entries = app_module.audit.recent(action_filter='totp.reset')
    assert entries and 'target=jenny' in entries[0]['detail']


# ---------------------------------------------------------------------------
# PWA routes
# ---------------------------------------------------------------------------

def test_manifest_route(app):
    resp = app.get('/manifest.webmanifest')
    assert resp.status_code == 200
    assert resp.content_type.startswith('application/manifest+json')
    data = resp.get_json()
    assert data['display'] == 'standalone'
    assert data['start_url'] == '/'


def test_service_worker_route(app):
    resp = app.get('/sw.js')
    assert resp.status_code == 200
    assert 'text/javascript' in resp.content_type
    assert resp.headers.get('Service-Worker-Allowed') == '/'
    assert b"addEventListener('fetch'" in resp.data


# ---------------------------------------------------------------------------
# Config additions
# ---------------------------------------------------------------------------

def test_config_webhook_full_url(mock_config_dir):
    os.environ['CONFIG_DIR'] = os.path.join(mock_config_dir, 'config')
    from scripts.nuki.config import ConfigManager
    cfg = ConfigManager(mock_config_dir)
    cfg.webhook_public_url = 'https://hook.nuki.example.com'
    cfg.webhook_secret = 'abc123'
    assert cfg.webhook_full_url == 'https://hook.nuki.example.com/webhook/nuki/abc123'
    cfg.webhook_secret = ''
    assert cfg.webhook_full_url == ''


def test_config_quiet_hours_defaults(mock_config_dir):
    os.environ['CONFIG_DIR'] = os.path.join(mock_config_dir, 'config')
    from scripts.nuki.config import ConfigManager
    cfg = ConfigManager(mock_config_dir)
    assert cfg.quiet_hours_enabled is False
    assert cfg.quiet_start == '22:00'
    assert cfg.quiet_end == '07:00'
    assert cfg.notify_door_open is False
    assert cfg.alert_failure_threshold == 3


# ---------------------------------------------------------------------------
# Passkey login with username targeting (Firefox Android compatibility)
# ---------------------------------------------------------------------------

def test_passkey_begin_targets_user_credentials(app):
    """Typing a username makes begin() return that user's credential ids --
    required for browsers (Firefox Android) without usernameless discovery."""
    import web.app as app_module
    from fido2.utils import websafe_encode
    users = app_module.user_db.users
    users['admin']['passkeys'] = [
        {'id': websafe_encode(b'\x01' * 32), 'id_key': 'dGVzdA==', 'name': 'Phone', 'sign_count': 0}
    ]
    app_module.user_db._save_users()

    # targeted: known username -> typed allowCredentials
    resp = app.post('/api/passkeys/auth/begin', json={'username': 'admin'})
    assert resp.status_code == 200
    allow = resp.get_json()['publicKey'].get('allowCredentials', [])
    assert allow and allow[0]['type'] == 'public-key'
    assert allow[0]['id'] == websafe_encode(b'\x01' * 32)

    # unknown username -> no enumeration, plain usernameless options
    resp = app.post('/api/passkeys/auth/begin', json={'username': 'ghost'})
    assert resp.status_code == 200
    assert not resp.get_json()['publicKey'].get('allowCredentials')

    # no username at all -> usernameless flow
    resp = app.post('/api/passkeys/auth/begin', json={})
    assert resp.status_code == 200
    assert not resp.get_json()['publicKey'].get('allowCredentials')
