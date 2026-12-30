"""Writes to Mushroom Observer go ahead of reads that are waiting their turn."""

import contextlib
import threading
import time
import unittest

import httpx

from observation_workbench.reconciliation.mo_client import MOClient, ReconciliationCancelled


class PriorityTests(unittest.TestCase):
    def test_a_write_overtakes_waiting_reads(self):
        order = []

        def answer(request):
            order.append(request.method)
            return httpx.Response(200, json={"results": [1]})

        client = MOClient()
        client._client = httpx.Client(base_url="https://mo.example", transport=httpx.MockTransport(answer))
        client._last_finished = time.monotonic() - 4.6  # the next request may go in 0.4 s

        def read():
            with contextlib.suppress(ReconciliationCancelled):
                client.observation(1, stop.is_set)

        stop = threading.Event()
        readers = [threading.Thread(target=read, daemon=True) for _ in range(2)]
        for reader in readers:
            reader.start()
        time.sleep(0.1)
        try:
            client.vote_on_naming("key", 1, 3.0, lambda: False)
        finally:
            stop.set()
        self.assertEqual(order[0], "PATCH")
        for reader in readers:
            reader.join(5)


if __name__ == "__main__":
    unittest.main()
