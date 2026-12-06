"""Opt-in unread reply badges for Agent Chat's iPhone home-screen app."""
import hashlib
import json
import re
import subprocess
import threading
import time
from pathlib import Path

# Only Apple's Web Push service, never an arbitrary URL supplied by a client.
APPLE_ENDPOINT = re.compile(r"https://(?:[a-z0-9-]+\.)+push\.apple\.com/[A-Za-z0-9._~!$&'()*+,;=:@%/?-]+")
REF_ID = re.compile(r'[a-f0-9]{24}')
POLL_SECONDS = 5


def subscription_info(raw):
    if not isinstance(raw, dict) or not isinstance(raw.get('keys'), dict):
        raise ValueError('invalid subscription')
    endpoint, keys = raw.get('endpoint'), raw['keys']
    if not isinstance(endpoint, str) or len(endpoint) > 2048 or not APPLE_ENDPOINT.fullmatch(endpoint):
        raise ValueError('invalid Apple push endpoint')
    for key, length in (('p256dh', 87), ('auth', 22)):
        if not isinstance(keys.get(key), str) or not re.fullmatch(r'[A-Za-z0-9_-]{%d}' % length, keys[key]):
            raise ValueError('invalid subscription keys')
    return {'endpoint': endpoint, 'keys': {key: keys[key] for key in ('p256dh', 'auth')}}


def session_key(session):
    return f"{session['name']}:{session['created']}"


def reply_ref(session):
    reply = session.get('reply')
    if not reply or (session['agent'] == 'pi' and session['state'] != 'idle'):
        return None
    return [reply['scope'], reply['id'], reply['at']]


class Transport:
    """The optional Web Push dependencies stay in their own local venv."""
    def __init__(self, data):
        self.python = data / 'web-push-venv/bin/python'
        self.account = hashlib.sha256(str(data.resolve()).encode()).hexdigest()

    def run(self, message):
        result = subprocess.run([str(self.python), str(Path(__file__).with_name('push_transport.py')), self.account],
                                input=json.dumps(message), capture_output=True, text=True, timeout=10, check=True)
        return result.stdout.strip()

    def public_key(self):
        return self.run({}) if self.python.is_file() else None

    def seal(self, subscription):
        return self.run({'seal': subscription})

    def send(self, subscription, badge):
        try:
            return int(self.run({'subscription': subscription, 'badge': badge}))
        except (subprocess.SubprocessError, OSError, ValueError):
            return 0  # Never log the endpoint or key material from a transport exception.


class Badges:
    """Each opted-in login owns its unread state and subscription. All state changes share one lock."""
    def __init__(self, load, save, logins, transport, now=None):
        self.save, self.logins, self.transport = save, logins, transport
        self.now = now or (lambda: int(time.time() * 1000))
        self.state = load('push-badges.json', {'revision': 0, 'devices': {}})
        self.lock = threading.Lock()
        self.retries = {}
        self.key = transport.public_key()

    @property
    def devices(self):
        return self.state['devices']

    def persist(self):
        self.state['revision'] = max(self.state['revision'] + 1, self.now())
        self.save('push-badges.json', self.state)

    def snapshot(self, device):
        unread = device['unread'] if device else {}
        return {'enabled': device is not None, 'revision': self.state['revision'], 'count': len(unread),
                'unread': list(unread)}

    def active(self, login):
        return self.logins().get(login, 0) * 1000 > self.now()

    def status(self, login):
        with self.lock:
            return self.snapshot(self.devices.get(login))

    def enable(self, login, raw):
        subscription = subscription_info(raw)
        endpoint = hashlib.sha256(subscription['endpoint'].encode()).hexdigest()
        fingerprint = hashlib.sha256(json.dumps(subscription).encode()).hexdigest()
        with self.lock:
            if not self.active(login):
                raise PermissionError
            device = self.devices.get(login)
            if not device or device['fingerprint'] != fingerprint:
                # A renewed login can reuse the browser's subscription; never deliver twice to it.
                obsolete = [previous for previous, entry in self.devices.items()
                            if not self.active(previous) or entry['endpoint'] == endpoint]
                if len(self.devices) - len(obsolete) >= 16 and login not in self.devices:
                    raise OverflowError
                sealed = self.transport.seal(subscription)
                for previous in obsolete:
                    del self.devices[previous]
                    self.retries.pop(previous, None)
                device = {'endpoint': endpoint, 'fingerprint': fingerprint, 'subscription': sealed,
                          'since': self.now(), 'read': {}, 'unread': {}}
                self.devices[login] = device
                self.retries.pop(login, None)
                self.persist()
            return self.snapshot(device)

    def disable(self, login):
        with self.lock:
            if self.devices.pop(login, None) is not None:
                self.retries.pop(login, None)
                self.persist()
            return self.snapshot(None)

    def read(self, login, body):
        key, ref = body.get('session'), body.get('ref')
        if (not isinstance(key, str) or not 0 < len(key) <= 256 or not isinstance(ref, list) or len(ref) != 3
                or not all(isinstance(x, str) and REF_ID.fullmatch(x) for x in ref[:2]) or type(ref[2]) is not int):
            raise ValueError('invalid read position')
        with self.lock:
            device = self.devices.get(login) if self.active(login) else None
            if device and self.mark_read(device, key, ref):
                self.persist()
            return self.snapshot(device)

    def read_everywhere(self, key, ref):
        """A reply the user was given elsewhere (Telegram) is read on every device. Read before a device's
        background scan, it is never counted; one already pushed stays in that badge until the next push."""
        with self.lock:
            if [device for device in self.devices.values() if self.mark_read(device, key, ref)]:
                self.persist()

    @staticmethod
    def mark_read(device, key, ref):
        old = device['read'].get(key)
        if ref[2] < device['since'] or ref == old or (old is not None and ref[2] < old[2]):
            return False
        device['read'][key] = ref
        unread = device['unread'].get(key, {}).get('ref')
        if unread == ref or (unread and unread[0] == ref[0] and unread[2] < ref[2]):
            del device['unread'][key]
        return True

    def scan(self, sessions):
        with self.lock:
            logins, now = self.logins(), self.now()
            changed = False
            for login, device in list(self.devices.items()):
                if logins.get(login, 0) * 1000 <= now:
                    del self.devices[login]
                    self.retries.pop(login, None)
                    changed = True
                    continue
                # A missing transcript is not evidence of a read, but a closed conversation or scope change is.
                for key in (device['read'].keys() | device['unread'].keys()) - sessions.keys():
                    device['read'].pop(key, None)
                    device['unread'].pop(key, None)
                    changed = True
                for key, ref in sessions.items():
                    if ref is None:
                        continue
                    scope, ident, at = ref
                    unread = device['unread'].get(key)
                    if unread and unread['ref'][0] != scope:
                        del device['unread'][key]
                        unread = None
                        changed = True
                    seen = device['read'].get(key)
                    if (ident and at and at >= device['since'] and seen != ref
                            and (not seen or seen[0] != scope or at >= seen[2])
                            and (not unread or unread['ref'] != ref)):
                        # Give a foreground reader time to acknowledge a reply before sending a push.
                        device['unread'][key] = {'ref': ref, 'due': now + 2500}
                        changed = True
            if changed:
                self.persist()

    def deliver(self):
        with self.lock:
            candidates = list(self.devices)
        for login in candidates:
            now = self.now()
            with self.lock:
                device = self.devices.get(login)
                retry_at, delay = self.retries.get(login, (0, 5))
                if not device or now < retry_at or not self.active(login):
                    continue
                pending = {key: item for key, item in device['unread'].items() if 'due' in item}
                if not any(item['due'] <= now for item in pending.values()):
                    continue
                # One notice for the batch; the count always includes all currently unread conversations.
                badge = {'revision': self.state['revision'], 'count': len(device['unread'])}
            status = self.transport.send(device['subscription'], badge)
            with self.lock:
                if self.devices.get(login) is not device:
                    continue
                if 200 <= status < 300:
                    self.retries.pop(login, None)
                    # The payload represented the complete count at send time. New replies/read changes can race it.
                    for key, item in pending.items():
                        if device['unread'].get(key) is item:
                            item.pop('due')
                    self.persist()
                elif status in (404, 410):
                    del self.devices[login]
                    self.retries.pop(login, None)
                    self.persist()
                else:
                    if not retry_at:
                        print('Agent Chat Web Push delivery failed (HTTP %s); will retry' % (status or 'unavailable'), flush=True)
                    self.retries[login] = (self.now() + delay * 1000, min(delay * 2, 300))

    def watch(self, get_sessions):
        while True:
            try:
                with self.lock:
                    logins = self.logins() if self.devices else {}
                    active = any(logins.get(login, 0) * 1000 > self.now() for login in self.devices)
                    has_devices = bool(self.devices)
                if has_devices:
                    self.scan(get_sessions() if active else {})
                    if active:
                        self.deliver()
            except Exception as exc:
                print('Agent Chat badge watcher: ' + type(exc).__name__, flush=True)
            time.sleep(POLL_SECONDS)
