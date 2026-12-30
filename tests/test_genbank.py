"""Reading sequences by accession. The transport is a stand-in for NCBI."""

import unittest
from unittest import mock

import httpx

from observation_workbench.api import genbank

RECORDS = {"OK123456": "ACGT" * 150, "MK000001": "TTGA" * 100, "CP003078": "ACGT" * 2_000_000}


class GenBankTests(unittest.TestCase):
    def setUp(self):
        self.requests = []
        self.status = 200
        for name in ("time.sleep",):
            patch = mock.patch(f"observation_workbench.api.genbank.{name}")
            patch.start()
            self.addCleanup(patch.stop)

    def client(self):
        def ncbi(request):
            params = dict(request.url.params)
            ids = params["id"].split(",")
            self.requests.append(ids)
            if self.status != 200:
                return httpx.Response(self.status)
            if any(i not in RECORDS for i in ids):
                return httpx.Response(400, text="Failed to understand id")
            stop = int(params.get("seq_stop", 10**9))
            text = "".join(
                f">{i}.1{':1-5001' if 'seq_stop' in params else ''} Amanita\n{RECORDS[i][:stop]}\n\n" for i in ids
            )
            return httpx.Response(200, text=text)

        return genbank.GenBankClient(httpx.MockTransport(ncbi))

    def test_one_request_for_many(self):
        found = self.client().sequences(["ok123456.1", "MK000001", "OK123456"])
        self.assertEqual(found, {k: RECORDS[k] for k in ("OK123456", "MK000001")})
        self.assertEqual(len(self.requests), 1)

    def test_an_unknown_accession_does_not_spoil_the_rest(self):
        found = self.client().sequences(["OK123456", "ZZ999999", "MK000001"])
        self.assertEqual(set(found), {"OK123456", "MK000001"})

    def test_a_genome_is_cut_short(self):
        found = self.client().sequences(["OK123456", "CP003078"])
        self.assertEqual(len(found["CP003078"]), genbank.MAX_BASES)
        self.assertEqual(found["OK123456"], RECORDS["OK123456"])

    def test_an_outage_is_not_an_absence(self):
        self.status = 503
        with self.assertRaises(genbank.GenBankError):
            self.client().sequences(["OK123456"])


if __name__ == "__main__":
    unittest.main()
