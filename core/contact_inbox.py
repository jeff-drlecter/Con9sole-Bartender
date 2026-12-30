"""One private inbox per official Helper cog. No case content in receipts or logs."""
import asyncio
import time

MAX_AGE = 7 * 86400
MAX_OPEN = 256


class Inbox:
    def __init__(self):
        self.closed = False
        self.lock = asyncio.Lock()
        self.readers = {}
        self.cases = {}
        self.timers = {}
        self.senders = {}

    def throttled(self, uid):
        return self.closed or uid in self.senders

    def reserve_sender(self, uid):
        if self.throttled(uid):
            return False
        self.senders[uid] = asyncio.get_running_loop().call_later(60, self.senders.pop, uid, None)
        return True

    def put(self, key, uid, kind, body):
        if self.closed or key in self.cases or len(self.cases) >= MAX_OPEN:
            raise RuntimeError("Inbox unavailable")
        self.cases[key] = (time.time() + MAX_AGE, uid, kind, body)
        self.timers[key] = asyncio.get_running_loop().call_later(MAX_AGE, self.expire, key)

    def expire(self, key):
        self.cases.pop(key, None)
        handle = self.timers.pop(key, None)
        if handle:
            handle.cancel()
        for view in self.readers.pop(key, set()):
            asyncio.create_task(view.erase())

    def read(self, key):
        row = self.cases.get(key)
        if row and row[0] > time.time():
            return row[1:]
        self.expire(key)
        return None

    def clear(self, key):
        row = self.cases.pop(key, None)
        handle = self.timers.pop(key, None)
        if handle:
            handle.cancel()
        return bool(row and row[0] > time.time())

    def shutdown(self):
        self.closed = True
        for handle in self.senders.values():
            handle.cancel()
        for key in list(self.cases):
            self.expire(key)
        self.senders.clear()
