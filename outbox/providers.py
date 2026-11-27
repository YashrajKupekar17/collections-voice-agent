"""Stand-ins for the payment gateway and the SMS provider. No real money or messages.

They behave like the real APIs in the ways that matter for retries:
- The gateway refuses a second link with the same reference (Razorpay's reference_id must be unique),
  and a link can be looked up by its reference.
- The SMS provider delivers every request it gets. It doesn't de-duplicate, so a retry is a second SMS.
"""

import itertools


class DuplicateReference(Exception):
    pass


class FakeGateway:
    def __init__(self):
        self.links = {}  # reference -> link
        self._ids = itertools.count(1)

    def create_link(self, reference, amount, currency):
        if reference in self.links:
            raise DuplicateReference(reference)
        link = {"url": f"https://pay.example/l/{next(self._ids)}", "amount": amount, "currency": currency}
        self.links[reference] = link
        return link

    def get_link(self, reference):
        return self.links[reference]


class FakeSMS:
    def __init__(self, fail_times=0):
        self.sent = []  # (phone, text)
        self.fail_times = fail_times  # fail this many requests first, like a provider outage

    def send(self, phone, text):
        if self.fail_times:
            self.fail_times -= 1
            raise ConnectionError("SMS provider unavailable")
        self.sent.append((phone, text))
