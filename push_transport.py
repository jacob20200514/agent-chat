"""Web Push transport, run by the opt-in venv; never put subscription data in argv or logs."""
import base64
import json
import sys
import time
from urllib.parse import urlsplit

import requests
from cryptography.fernet import Fernet
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from keyring.backends.macOS import Keyring
from py_vapid import Vapid
from pywebpush import WebPusher

from push_badge import subscription_info


def vapid_key(account, *, initialize):
    store, service = Keyring(), 'Agent Chat Web Push'
    saved = store.get_password(service, account)
    if saved:
        return Vapid.from_pem(saved.encode('ascii'))
    if not initialize:
        raise RuntimeError('Web Push key unavailable')
    key = Vapid()
    key.generate_keys()
    store.set_password(service, account, key.private_pem().decode('ascii'))
    return key


def subscription_cipher(vapid):
    secret = vapid.private_key.private_numbers().private_value.to_bytes(32, 'big')
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=b'Agent Chat subscription storage').derive(secret)
    return Fernet(base64.urlsafe_b64encode(key))


def send(vapid, raw, badge):
    subscription = subscription_info(raw)
    endpoint = subscription['endpoint']
    vapid.conf['no-strict'] = True  # py-vapid's URL check rejects valid HTTPS contact URLs with a path.
    headers = vapid.sign({'aud': 'https://' + urlsplit(endpoint).netloc, 'exp': int(time.time()) + 3600,
                          'sub': 'https://github.com/jacob20200514/agent-chat'})
    headers.update({'Content-Encoding': 'aes128gcm', 'Content-Type': 'application/octet-stream',
                    'TTL': '300', 'Topic': 'agent-chat-replies'})
    data = WebPusher(subscription).encode(json.dumps(badge).encode())['body']
    with requests.Session() as session:
        session.trust_env = False
        return session.post(endpoint, data=data, headers=headers, timeout=6, allow_redirects=False).status_code


if __name__ == '__main__':
    request = json.load(sys.stdin)
    key = vapid_key(sys.argv[1], initialize=not request)
    if 'seal' in request:
        raw = json.dumps(subscription_info(request['seal'])).encode()
        print(subscription_cipher(key).encrypt(raw).decode('ascii'))
    elif request:
        subscription = json.loads(subscription_cipher(key).decrypt(request['subscription'].encode('ascii')))
        print(send(key, subscription, request['badge']))
    else:
        raw = key.public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        print(base64.urlsafe_b64encode(raw).decode().rstrip('='))
