"""The MycoMap barcode comparison, ported with its tests from facebook-vision."""

import gzip
import json
import os
import random
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from dna_vision_fakes import R58S, its, lsu

from observation_workbench.services import mycomap_barcodes as b


def m(name, identity, specimen=None, coverage=100.0, mm="MM1"):
    return {"name": name, "identity": identity, "specimen": specimen or f"inat:{random.random()}",
            "coverage": coverage, "mm": mm}


class DecideTests(unittest.TestCase):
    def test_adjusted_identity(self):
        self.assertEqual(b.adjusted_identity("ACGTAAAAACGT", "ACGTAAA--CGT"), 100)
        self.assertAlmostEqual(b.adjusted_identity("ACGTGCATTCGA", "ACGT---TTCGA"), 90.0)
        self.assertAlmostEqual(b.adjusted_identity("ACGTACGTAC", "ACGTTCGTAC"), 90.0)
        self.assertEqual(b.adjusted_identity("GGACGTACGT--", "--ACGTACGTCC"), 100)

    def test_rules(self):
        r = b.decide([m("Russula a", 100), m("Russula a", 100)] + [m("Russula b", 99.6)] * 9)
        self.assertEqual((r["status"], r["name"], r["votes"], r["total"]), ("named", "Russula a", 2, 2))
        r = b.decide([m("Russula a", 100, "inat:1")] * 5 + [m("Russula b", x) for x in (99.6, 99.7, 99.8)])
        self.assertEqual((r["name"], r["votes"], r["total"]), ("Russula b", 3, 4))
        r = b.decide([m("Amanita x", 99.8), m("Amanita x", 99.8), m("Amanita y", 99.8), m("Amanita y", 99.8)])
        self.assertEqual(r["status"], "mixed")
        r = b.decide([m("Russula a", 97.2), m("Russula c", 100, coverage=40)])
        self.assertEqual((r["status"], [n["name"] for n in r["others"]]), ("none", ["Russula a"]))


class ITSTests(unittest.TestCase):
    def test_58s_on_either_strand(self):
        whole = its(1)
        reverse = whole.translate(b._COMPLEMENT)[::-1]
        for bases in (whole, reverse, whole[:300], whole[290:]):
            self.assertTrue(b.its_evidence(bases))

    def test_other_loci(self):
        for seed in range(20):
            self.assertFalse(b.its_evidence(lsu(seed)))
        self.assertFalse(b.its_evidence("N" * 600))

    def test_clean_sequence(self):
        self.assertEqual(b.clean_sequence(">name\n" + "acgu " * 30), "ACGT" * 30)
        for bad in ("", "see GenBank", "ACGT"):
            with self.assertRaises(ValueError):
                b.clean_sequence(bad)


@unittest.skipIf(sys.platform == "win32", "BLAST+ is a script here")
class DatabaseTests(unittest.TestCase):
    """A real build and lookup. Uses BLAST+ if it's installed, or simple stand-ins."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in (
            mock.patch.object(b, "DATA_DIR", Path(tmp.name) / "data dir"),
            mock.patch.object(b, "SHARED_BLAST_DIR", Path(tmp.name) / "none"),
            mock.patch("shutil.disk_usage", return_value=mock.Mock(free=b.MIN_FREE_BYTES)),
        ):
            patch.start()
            self.addCleanup(patch.stop)
        if not shutil.which("blastn"):
            folder = b.DATA_DIR / "blast" / b.BLAST_VERSION
            folder.mkdir(parents=True)
            (folder / "makeblastdb").write_text(
                f"#!{sys.executable}\nimport shutil; shutil.copy('barcodes.fasta', 'barcodes.nsq')\n")
            (folder / "blastn").write_text(f"""#!{sys.executable}
import sys
q = sys.stdin.read().split()[1]
for line in open(sys.argv[sys.argv.index("-db") + 1] + ".nsq"):
    if line[0] == ">": name = line[1:].strip()
    elif len(line.strip()) == len(q): print(name, 1, len(q), q, line.strip(), sep="\\t")
""")
            for f in folder.iterdir():
                os.chmod(f, 0o755)
        self.seq = its(1)
        self.version = "2026-12-28"

    def publish(self, *records):
        """records: (mm, name, specimen, bases)"""
        def fake(url, target):
            with gzip.open(target, "wt", encoding="utf-8") as f:
                if url.endswith(b.SEQUENCES):
                    f.writelines(f">{mm}\n{bases}\n" for mm, _n, _s, bases in records)
                else:
                    f.write("mm_id\tname\tobservation\tin_reference_set\tvalidation\n")
                    f.writelines(f"{mm}\t{n}\t{s}\tyes\tvalidated\n" for mm, n, s, _b in records)
            return f"{url}?{self.version}"

        with mock.patch.object(b, "download", fake):
            return b.update()

    def test_build_lookup_and_own_specimens(self):
        self.assertFalse(b.status()["ready"])
        with self.assertRaises(b.NotSetUp):
            b.lookup(self.seq)
        self.publish(
            ("MM1", "Amanita muscaria (L.) Lam.", "inat:1", self.seq),
            ("MM2", "Amanita muscaria", "inat:2", self.seq),
            ("MM3", "Amanita pantherina", "mo:3", self.seq),
        )
        found = b.lookup(self.seq)
        self.assertEqual((found["status"], found["version"]), ("mixed", self.version))
        found = b.lookup(self.seq, ["inat:99", "mo:3"])
        self.assertEqual((found["status"], found["name"], found["votes"]), ("named", "Amanita muscaria", 2))
        self.assertEqual(found["own"], ["Amanita pantherina"])
        # On its own a specimen confirms nothing.
        self.assertEqual(b.lookup(self.seq, ["inat:1", "inat:2", "mo:3"])["status"], "none")

    def test_weekly_refresh(self):
        self.publish(("MM1", "Amanita muscaria", "inat:1", self.seq))
        self.assertEqual((b.status()["ready"], b.status()["stale"]), (True, False))
        folder, info = b.current_build()
        info["built_at"] = time.time() - 8 * 86400
        (folder / "info.json").write_text(json.dumps(info))
        self.assertTrue(b.status()["stale"])
        self.version = "2027-01-04"
        self.publish(("MM1", "Amanita muscaria", "inat:1", self.seq), ("MM2", "Amanita muscaria", "inat:2", self.seq))
        self.assertEqual((b.status()["version"], b.status()["stale"]), ("2027-01-04", False))
        self.assertEqual(len(list(b.DATA_DIR.glob("build-*"))), 1)

    def test_a_truncated_release_keeps_the_old_one(self):
        self.publish(*((f"MM{i}", "Amanita muscaria", f"inat:{i}", its(i)) for i in range(4)))
        with self.assertRaises(RuntimeError):
            self.publish(("MM1", "Amanita muscaria", "inat:1", self.seq))
        self.assertEqual(b.current_build()[1]["sequences"], 4)

    def test_fixture_is_its(self):
        self.assertIn(R58S, self.seq)


if __name__ == "__main__":
    unittest.main()
