"""Append-only edge revocations. Network I/O is always outside the storage write lock."""
import hashlib
import hmac
import json
import threading
import time
from datetime import datetime, timezone
from itertools import islice

import httpx
from .witness import HASH, read_json, write_json


def signed_request(settings, hashes, *, check=False):
    body = json.dumps({'ts': int(time.time()), 'hashes': hashes}, separators=(',', ':')).encode()
    signature = hmac.digest(settings.edge_revocation_secret.encode(), body, 'sha256').hex()
    url = settings.edge_revocation_url + ('/check' if check else '')
    response = httpx.post(url, headers={'Content-Type': 'application/json', 'X-MCM-Signature': signature},
                          content=body, follow_redirects=False, trust_env=False, timeout=5)
    response.raise_for_status()
    return response.json()


def push_batch(settings, batch):
    result = signed_request(settings, batch)
    if (type(result.get('accepted')) is not int or result['accepted'] != len(batch)
            or type(result.get('added')) is not int or not 0 <= result['added'] <= len(batch)
            or type(result.get('total')) is not int or result['total'] < len(batch)):
        raise ValueError('未确认整批撤销')


def read_queue(path):
    try:
        entries = read_json(path)
    except FileNotFoundError:
        return {}
    if not isinstance(entries, dict) or any(not HASH.fullmatch(key) or type(stamp) is not int or stamp < 0
                                            for key, stamp in entries.items()):
        raise ValueError('边缘撤销队列格式异常')
    return entries


class EdgeRevocations:
    def __init__(self, settings):
        self.settings = settings
        self.enabled = bool(settings.edge_revocation_url)
        self.path = settings.state_dir / 'edge-revocations.json'
        self.entries = read_queue(self.path) if self.enabled else {}
        self.condition = threading.Condition()
        self.stopping = False
        self.thread = None
        self.last_success = self.last_error = None

    def start(self):
        if self.enabled:
            self.thread = threading.Thread(target=self._run, name='edge-revocations', daemon=True)
            self.thread.start()

    def close(self):
        with self.condition:
            self.stopping = True
            self.condition.notify_all()
        if self.thread:
            self.thread.join()

    def enqueue(self, token):
        if not self.enabled:
            return
        key = hashlib.sha256(token.encode('ascii')).hexdigest()
        with self.condition:
            if key not in self.entries:
                entries = {**self.entries, key: int(time.time())}
                write_json(self.path, entries)
                self.entries = entries
            self.condition.notify()

    def status(self):
        with self.condition:
            return {'enabled': self.enabled, 'pending': len(self.entries), 'last_success_at': self.last_success,
                    'last_error': self.last_error, 'overdue': bool(self.entries) and min(self.entries.values()) <= time.time() - 120}

    def _run(self):
        delay = 5
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.entries or self.stopping)
                if self.stopping:
                    return
                batch = list(islice(self.entries, 500))
            try:
                push_batch(self.settings, batch)
                with self.condition:
                    remaining = self.entries.copy()
                    for key in batch:
                        remaining.pop(key)
                    write_json(self.path, remaining)
                    self.entries = remaining
                    self.last_success = datetime.now(timezone.utc).isoformat()
                    self.last_error = None
                delay = 5
            except Exception:
                with self.condition:
                    self.last_error = '边缘同步失败，将自动重试'
                    self.condition.wait_for(lambda: self.stopping, timeout=delay)
                delay = min(300, delay * 2)
