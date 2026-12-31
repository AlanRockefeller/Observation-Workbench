"""What a fungal ITS barcode corresponds to in MycoMap: a species, a provisional name, or nothing.

Ported from facebook-vision's ``host/barcodes.py`` so both tools name a barcode the
same way. Searches a small local copy of MycoMap's validated reference sequences with
NCBI BLAST+ and names the barcode with the ITS rules of MycoMap's autovalidation
(github.com/BiodiverseLabs/mycomap-validation, MIT; its MycoMap step only: no GenBank,
type specimens or photos):

  - only sequences on validated records count, and never the observation's own;
  - matches are measured by adjusted identity (see adjusted_identity below);
  - a specimen votes once for each name its sequences carry;
  - 2 or more matches at 100% that all agree, else 2 or more at 99.5% with 70% on one
    name, else at 99% with 70% on one name (one match is enough there);
  - otherwise the barcode has no clear name.

Data: MycoMap's nightly downloads (mycomap.org/data-downloads, CC BY 4.0), refreshed
here once a week. Differences from facebook-vision: locking works on Windows, several
specimens can be left out of the vote (a find cross-posted to both sites would
otherwise confirm itself), and :func:`its_evidence` checks that a sequence is ITS.
"""

from __future__ import annotations

import contextlib
import csv
import gzip
import hashlib
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from collections.abc import Callable, Iterable
from pathlib import Path

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None
    import msvcrt


def _data_home() -> Path:
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return Path(os.environ["LOCALAPPDATA"])
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")


DATA_DIR = _data_home() / "observation-workbench-barcodes"
# facebook-vision keeps the same BLAST+ release; no need to download it twice.
SHARED_BLAST_DIR = _data_home() / "fbvision-barcodes" / "blast"
UPDATE_AFTER_DAYS = 7
DOWNLOADS = "https://mycomap.org/api/downloads/latest/"
SEQUENCES = "reference-qiime-fasta"  # validated, unflagged sequences, by MycoMap id
NAMES = "mycomap-sequences"  # their names and observations

BLAST_VERSION = "2.17.0"
BLAST_URL = f"https://ftp.ncbi.nlm.nih.gov/blast/executables/blast+/{BLAST_VERSION}/ncbi-blast-{BLAST_VERSION}+-{{}}.tar.gz"
BLAST_SHA256 = {
    "x64-linux": "3888112d8207831aa47371d93583c601f058f88b5db22dc782438b039a3a411b",
    "aarch64-linux": "cb9ac252a1ac8767d90b0bf0a38486f3cb94f71ef9b6b8d194ded19b30250daf",
    "x64-macosx": "0f4cc34dec108ac92a55df676365ce6751171f8377d195c13ee2f59f5e01770c",
    "aarch64-macosx": "8d6739fa133107bce91dbb6b143ec993c9983416244fe502f9c36d585850dc00",
}
PROGRAMS = ("blastn", "makeblastdb")

MIN_BASES, MAX_BASES = 100, 5000
MIN_FREE_BYTES = 500_000_000
MAX_TARGETS = 500
MAX_EXAMPLES = 3

# MycoMap's numbers for ITS (analysisRules.ts).
FULL, NAMING, SECONDARY = 100.0, 99.5, 99.0
AGREEMENT = 0.70
MIN_MATCHES = 2
MIN_COVERAGE = 70.0


class NotSetUp(RuntimeError):
    """The database or BLAST+ isn't on this computer yet."""


# ---------------------------------------------------------------- names

_QUOTES = "['\"`‘’“”]"
_ABOVE_GENUS = re.compile(r"(mycota|mycotina|mycetes|mycetidae|ales|ineae|aceae|oideae)$")
_NOT_NAMES = {"unknown", "unidentified", "none", "uncultured", "fungi", "fungal", "fungus", "environmental", "na", "no"}


def tidy_name(name: str) -> str:
    """The name without its authors ("Amanita ocreata Peck"), and provisional names
    in one form (Amanita "sp-IN57" is Amanita sp. 'IN57')."""
    name = " ".join((name or "").split())
    quoted = re.match(rf"^([A-Z][a-z]+)\s+(?:sp[.-]\s*)?{_QUOTES}+(?:sp-\s*)?([^'\"`‘’“”]+?){_QUOTES}+$", name)
    if quoted:
        code = re.sub(r"\s+", "-", quoted[2].strip())
        return f"{quoted[1]} sp. '{code}'"
    published = re.match(r"^([A-Z][a-z]+ [a-z][a-z-]+(?: (?:var|subsp|ssp|f)\. [a-z][a-z-]+)?)(?= [(A-Z]|$)", name)
    return published[1] if published else name


# Second or third words that make a name something other than a variety's.
_NOT_EPITHETS = r"(?:sp|cf|aff|nr|near|sect|section|group|complex|clade|aggregate|agg|lineage|sensu)"
# "Lentaria pinicola robusta": iNaturalist writes varieties and forms without the rank.
_BARE_VARIETY = re.compile(
    rf"[A-Z][a-z]+ (?!{_NOT_EPITHETS} )[a-z][a-z-]+ (?!{_NOT_EPITHETS}$)[a-z][a-z-]+"
)


def name_kind(name: str) -> str:
    """species, provisional, group (sp., cf., a section or a complex) or genus."""
    if re.search(_QUOTES, name):
        return "provisional"
    if re.fullmatch(r"[A-Z][a-z]+", name):
        return "genus"
    if re.fullmatch(r"[A-Z][a-z]+ [a-z][a-z-]+(?: (?:var|subsp|ssp|f)\. [a-z][a-z-]+)?", name):
        return "species"
    if _BARE_VARIETY.fullmatch(name):
        return "species"
    return "group"


def can_vote(name: str) -> bool:
    """A name at genus or below. "Fungi" or a family says nothing about the species."""
    first = name.split(" ")[0]
    if not re.fullmatch(r"[A-Z][a-z]+", first) or first.lower() in _NOT_NAMES:
        return False
    return not (" " not in name and _ABOVE_GENUS.search(name))


# ---------------------------------------------------------------- adjusted identity
#
# How alike two aligned sequences are once differences that sequencing makes on its
# own are set aside: a run of one base (or a repeated pair) that is longer in one
# costs nothing, a gap costs one however long it is, ambiguity codes that could be the
# same base match, and overhanging ends aren't scored. This is `score_alignment` of
# the Python package adjusted-identity 0.2.6 with its default settings
# (https://github.com/joshuaowalker/adjusted-identity), by way of MycoMap's port.
#
# BSD 2-Clause License
#
# Copyright (c) 2025, Josh Walker
#
# Redistribution and use in source and binary forms, with or without
# modification, are permitted provided that the following conditions are met:
#
# 1. Redistributions of source code must retain the above copyright notice, this
#    list of conditions and the following disclaimer.
#
# 2. Redistributions in binary form must reproduce the above copyright notice,
#    this list of conditions and the following disclaimer in the documentation
#    and/or other materials provided with the distribution.
#
# THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
# AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
# IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE
# DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE
# FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
# DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR
# SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER
# CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY,
# OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE
# OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.

_IUPAC = {
    "A": "A", "C": "C", "G": "G", "T": "T", "U": "T", "R": "AG", "Y": "CT", "S": "GC", "W": "AT", "K": "GT",
    "M": "AC", "B": "CGT", "D": "AGT", "H": "ACT", "V": "ACG", "N": "ACGT",
}
_SAME = {(a, b) for a, x in _IUPAC.items() for b, y in _IUPAC.items() if set(x) & set(y)}
_MOTIF = 2  # the longest repeat set aside


def _context(a: str, b: str, pos: int, step: int) -> str:
    """Up to _MOTIF matching bases next to a stretch of differences, in reading order."""
    got = []
    while 0 <= pos < len(a) and len(got) < _MOTIF:
        if a[pos] == "-" and b[pos] == "-":
            pos += step
            continue
        if a[pos] != b[pos]:
            break
        got.append(a[pos])
        pos += step
    return "".join(got if step > 0 else reversed(got))


def _extension(allele: str, context: str, left: bool) -> int:
    """How many bases at one end of the allele only repeat the bases beside it."""
    for size in range(len(context), 0, -1):
        motif = context[-size:] if left else context[:size]
        if len(set(motif)) == 1:
            motif = motif[0]
        n = len(motif)
        used = 0
        while used + n <= len(allele):
            chunk = allele[used:used + n] if left else allele[len(allele) - used - n:len(allele) - used]
            if any((x, y) not in _SAME for x, y in zip(chunk, motif)):
                break
            used += n
        if used:
            return used
    return 0


def _core(allele: str, left: str, right: str) -> str:
    rest = allele[_extension(allele, left, True):]
    used = _extension(rest, right, False)
    return rest[:len(rest) - used]


def adjusted_identity(a: str, b: str) -> float:
    """Percent, for two aligned sequences of one length with gaps as "-"."""
    a, b = a.upper(), b.upper()
    if a == b:
        return 100.0
    both = [i for i in range(len(a)) if a[i] != "-" and b[i] != "-"]
    if not both:
        return 0.0
    start, end = both[0], both[-1]
    edits = scored = 0
    i = start
    while i <= end:
        if (a[i], b[i]) in _SAME:
            scored += 1
            i += 1
            continue
        first = i
        while i <= end and (a[i], b[i]) not in _SAME:
            i += 1
        left = _context(a, b, first - 1, -1) if first > start else ""
        right = _context(a, b, i, 1) if i <= end else ""
        x = _core(a[first:i].replace("-", ""), left, right)
        y = _core(b[first:i].replace("-", ""), left, right)
        if x == y:
            scored += len(x)
        elif not x or not y:
            edits += 1
            scored += 1
        else:
            gap = int(len(x) != len(y))
            edits += sum((p, q) not in _SAME for p, q in zip(x, y)) + gap
            scored += min(len(x), len(y)) + gap
    return 100.0 * (1 - edits / scored) if scored else 100.0


# ---------------------------------------------------------------- naming

def votes_at(matches: list[dict], floor: float) -> list[dict]:
    """Names among the matches at floor or better: one vote per specimen for each name,
    with the best sequence of its closest few specimens as examples."""
    best: dict[tuple[str, str], dict] = {}
    for m in matches:
        if m["identity"] >= floor:
            key = (m["specimen"] or f"#{m['mm']}", m["name"])
            if key not in best or m["identity"] > best[key]["identity"]:
                best[key] = m
    names: dict[str, dict] = {}
    for m in sorted(best.values(), key=lambda m: -m["identity"]):
        n = names.setdefault(m["name"], {"name": m["name"], "kind": name_kind(m["name"]), "votes": 0,
                                         "identity": m["identity"], "examples": []})
        n["votes"] += 1
        if len(n["examples"]) < MAX_EXAMPLES:
            n["examples"].append({"specimen": m["specimen"], "mm": m["mm"]})
    return sorted(names.values(), key=lambda n: (-n["votes"], -n["identity"], n["name"]))


def decide(matches: list[dict]) -> dict:
    """matches: {name, specimen, identity, coverage, mm} for validated sequences other
    than the observation's own. See the rules at the top."""
    usable = [m for m in matches if m["coverage"] >= MIN_COVERAGE and can_vote(m["name"])]
    for floor, agreement, needed in ((FULL, 1.0, MIN_MATCHES), (NAMING, AGREEMENT, MIN_MATCHES), (SECONDARY, AGREEMENT, 1)):
        names = votes_at(usable, floor)
        total = sum(n["votes"] for n in names)
        if names and names[0]["votes"] >= needed and names[0]["votes"] / total >= agreement:
            return {"status": "named", **names[0], "total": total, "floor": floor, "others": names[1:6]}
    names = votes_at(usable, SECONDARY)
    if names:
        return {"status": "mixed", "total": sum(n["votes"] for n in names), "floor": SECONDARY, "others": names[:6]}
    closest = sorted(votes_at(usable, 0), key=lambda n: (-n["identity"], -n["votes"]))
    return {"status": "none", "others": closest[:3]}


# ---------------------------------------------------------------- the search

def clean_sequence(text) -> str:
    lines = [line for line in str(text or "").splitlines() if not line.lstrip().startswith(">")]
    bases = re.sub(r"[\s\d-]", "", "".join(lines)).upper().replace("U", "T")
    if not re.fullmatch(r"[ACGTRYSWKMBDHVN]*", bases) or not MIN_BASES <= len(bases) <= MAX_BASES:
        raise ValueError(f"That isn't a DNA sequence of {MIN_BASES} to {MAX_BASES} bases.")
    return bases


def find_program(name: str) -> str | None:
    exe = f"{name}.exe" if sys.platform == "win32" else name
    for folder in (DATA_DIR / "blast", SHARED_BLAST_DIR):
        own = folder / BLAST_VERSION / exe
        if own.is_file() and os.access(own, os.X_OK):
            return str(own)
    return shutil.which(name, path=os.pathsep.join([os.environ.get("PATH", ""), "/usr/local/bin", "/usr/bin"]))


# BLAST+ would flash a console window for every lookup of the packaged Windows app.
_NO_WINDOW = {"creationflags": 0x08000000} if sys.platform == "win32" else {}


def current_build() -> tuple[Path, dict]:
    try:
        folder = DATA_DIR / (DATA_DIR / "current").read_text(encoding="utf-8").strip()
        return folder, json.loads((folder / "info.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise NotSetUp("MycoMap's barcode database isn't on this computer yet.") from None


def run_blast(program: str, database: Path, bases: str) -> list[list[str]]:
    # BLAST splits a database path at spaces, so run inside the folder and name it alone.
    r = subprocess.run(
        [program, "-db", database.name, "-max_target_seqs", str(MAX_TARGETS),
         "-num_threads", str(min(8, os.cpu_count() or 1)), "-outfmt", "6 sseqid qstart qend qseq sseq"],
        input=f">barcode\n{bases}\n", capture_output=True, text=True, timeout=60, cwd=database.parent,
        env={**os.environ, "BLAST_USAGE_REPORT": "false"}, **_NO_WINDOW,
    )
    if r.returncode:
        raise RuntimeError(f"BLAST failed: {r.stderr.strip()[:300]}")
    rows, seen = [], set()
    for line in r.stdout.splitlines():
        row = line.split("\t")
        if row[0] not in seen:  # the best alignment of each sequence comes first
            seen.add(row[0])
            rows.append(row)
    return rows


def _lock_file(f, *, exclusive: bool, wait: bool = True) -> None:
    """Released when the file closes. Windows only has exclusive byte locks."""
    if fcntl is not None:
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(f, mode if wait else mode | fcntl.LOCK_NB)
        return
    f.seek(0)
    while True:
        try:
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if not wait:
                raise
            time.sleep(0.05)


@contextlib.contextmanager
def build_in_use(exclusive: bool = False):
    """Held (shared) by each lookup while it reads a build, and alone by an update while
    it deletes old ones, so a build never goes away under a lookup."""
    try:
        f = open(DATA_DIR / "in-use", "a")
    except FileNotFoundError:  # no data folder: nothing was ever set up
        raise NotSetUp("MycoMap's barcode database isn't on this computer yet.") from None
    with f:
        _lock_file(f, exclusive=exclusive)
        yield


def lookup(sequence, exclude: Iterable[str] = ()) -> dict:
    """exclude: specimens ("inat:123", "mo:45") that are reported but never vote: the
    observation itself and its records on the other site."""
    bases = clean_sequence(sequence)
    with build_in_use():
        return _lookup(bases, frozenset(exclude))


def _lookup(bases: str, exclude: frozenset[str]) -> dict:
    started = time.monotonic()
    folder, info = current_build()
    blastn = find_program("blastn")
    if not blastn:
        raise NotSetUp("BLAST+ isn't on this computer yet.")
    matches, own = [], set()
    with contextlib.closing(sqlite3.connect(f"{(folder / 'names.db').as_uri()}?mode=ro", uri=True)) as db:
        for group, first, last, query, subject in run_blast(blastn, folder / "barcodes", bases):
            identity = round(adjusted_identity(query, subject), 3)
            coverage = 100 * (int(last) - int(first) + 1) / len(bases)
            for mm, name, specimen in db.execute("SELECT mm, name, specimen FROM specimens WHERE bases = ?", (int(group),)):
                if specimen and specimen in exclude:
                    own.add(name)
                    continue
                matches.append({"mm": mm, "name": name, "specimen": specimen, "identity": identity, "coverage": coverage})
    return {**decide(matches), "own": sorted(own), "length": len(bases), "version": info["version"],
            "seconds": round(time.monotonic() - started, 2)}


# ---------------------------------------------------------------- setting up

def _open(url: str):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Observation-Workbench/1.0"}), timeout=60)


def download(url: str, target: Path) -> str:
    """Saves the file and returns the address it finally came from."""
    with _open(url) as r, open(target, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
        size = r.headers.get("Content-Length")
        if size and f.tell() != int(size):
            raise RuntimeError(f"The download of {url} broke off.")
        return r.geturl()


class _Hashing:
    def __init__(self, stream):
        self.stream, self.sha = stream, hashlib.sha256()

    def read(self, n=-1):
        data = self.stream.read(n)
        self.sha.update(data)
        return data


def install_blast() -> None:
    """Keeps blastn and makeblastdb from NCBI's archive (about 300 MB, read as it arrives,
    never stored), and only once its checksum matches."""
    if all(find_program(p) for p in PROGRAMS):
        return
    system = {"Linux": "linux", "Darwin": "macosx"}.get(platform.system())
    machine = {"x86_64": "x64", "amd64": "x64", "aarch64": "aarch64", "arm64": "aarch64"}.get(platform.machine().lower())
    kind = f"{machine}-{system}"
    if kind not in BLAST_SHA256:
        raise RuntimeError("Install NCBI BLAST+ (blastn and makeblastdb) first: there is no ready-made copy for this computer.")
    parent = DATA_DIR / "blast"
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as tmp, _open(BLAST_URL.format(kind)) as r:
        stream = _Hashing(r)
        with tarfile.open(fileobj=stream, mode="r|gz") as tar:
            for member in tar:
                name = member.name.rsplit("/", 1)[-1]
                if member.isfile() and name in PROGRAMS and member.name.endswith(f"/bin/{name}"):
                    with open(Path(tmp) / name, "wb") as f:
                        shutil.copyfileobj(tar.extractfile(member), f)
                    os.chmod(Path(tmp) / name, 0o755)
        while stream.read(1 << 20):
            pass
        if stream.sha.hexdigest() != BLAST_SHA256[kind]:
            raise RuntimeError("The BLAST+ download didn't match its checksum, so it wasn't installed.")
        target = parent / BLAST_VERSION
        target.mkdir(exist_ok=True)
        for name in PROGRAMS:
            os.replace(Path(tmp) / name, target / name)


def read_fasta(path: Path):
    name, parts = None, []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            if line.startswith(">"):
                if name:
                    yield name, "".join(parts)
                name, parts = line[1:].split()[0], []
            else:
                parts.append(line.strip().upper())
    if name:
        yield name, "".join(parts)


def build(folder: Path, sequences: Path, names: Path, version: str, makeblastdb: str) -> dict:
    """The BLAST database, each distinct sequence once, and names.db: who has it."""
    records = {}
    with gzip.open(names, "rt", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f, delimiter="\t", quoting=csv.QUOTE_NONE):
            if row["in_reference_set"] == "yes" and row["validation"] != "rejected":
                records[row["mm_id"]] = (tidy_name(row["name"]), row["observation"])
    groups: dict[str, int] = {}
    count = 0
    with contextlib.closing(sqlite3.connect(folder / "names.db")) as db, open(folder / "barcodes.fasta", "w", encoding="ascii") as fasta:
        db.execute("CREATE TABLE specimens (bases INTEGER, mm TEXT, name TEXT, specimen TEXT)")
        for mm, bases in read_fasta(sequences):
            if mm not in records:
                continue
            if bases not in groups:
                groups[bases] = len(groups) + 1
                fasta.write(f">{groups[bases]}\n{bases}\n")
            db.execute("INSERT INTO specimens VALUES (?, ?, ?, ?)", (groups[bases], mm, *records[mm]))
            count += 1
        db.execute("CREATE INDEX by_bases ON specimens (bases)")
        db.execute("CREATE INDEX by_specimen ON specimens (specimen)")
        db.commit()
    if not count:
        raise RuntimeError("MycoMap's files held no usable sequences.")
    r = subprocess.run([makeblastdb, "-in", "barcodes.fasta", "-dbtype", "nucl", "-out", "barcodes", "-title", "barcodes"],
                       cwd=folder, capture_output=True, text=True, env={**os.environ, "BLAST_USAGE_REPORT": "false"},
                       **_NO_WINDOW)
    if r.returncode:
        raise RuntimeError(f"makeblastdb failed: {r.stderr.strip()[:300]}")
    (folder / "barcodes.fasta").unlink()
    info = {"version": version, "sequences": count, "distinct": len(groups), "built_at": time.time()}
    (folder / "info.json").write_text(json.dumps(info), encoding="utf-8")
    return info


def update(progress: Callable[[str], None] = lambda _text: None) -> dict:
    """Downloads MycoMap's newest files, builds beside the live database and switches over
    once it's complete, so a failed update leaves the old one in use."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(DATA_DIR / "lock", "w") as lock:
        try:
            _lock_file(lock, exclusive=True, wait=False)
        except OSError:
            raise RuntimeError("The barcode database is already being updated.") from None
        if shutil.disk_usage(DATA_DIR).free < MIN_FREE_BYTES:
            raise RuntimeError(f"Free some disk space first: the update needs {MIN_FREE_BYTES // 1_000_000} MB.")
        try:
            before = current_build()[1]
        except NotSetUp:
            before = None
        for stray in DATA_DIR.glob("tmp-*"):  # left by an update that was killed
            shutil.rmtree(stray, ignore_errors=True)
        if not all(find_program(p) for p in PROGRAMS):
            progress("Downloading NCBI BLAST+ (about 300 MB, only once)…")
            install_blast()
        progress("Downloading MycoMap's reference sequences (about 45 MB)…")
        tmp = Path(tempfile.mkdtemp(prefix="tmp-", dir=DATA_DIR))
        try:
            came_from = download(DOWNLOADS + SEQUENCES, tmp / "sequences.gz")
            names_from = download(DOWNLOADS + NAMES, tmp / "names.gz")
            dates = [re.search(r"\d{4}-\d{2}-\d{2}", url) for url in (came_from, names_from)]
            if not all(dates):
                raise RuntimeError("MycoMap's downloads no longer say which release they are from, so nothing was changed.")
            version = dates[0][0]
            if dates[1][0] != version:
                raise RuntimeError("MycoMap is publishing a new release just now. Try again in a few minutes.")
            progress("Building the barcode database…")
            made = tmp / "build"
            made.mkdir()
            info = build(made, tmp / "sequences.gz", tmp / "names.gz", version, find_program("makeblastdb"))
            if before and info["sequences"] < before["sequences"] / 2:
                raise RuntimeError("MycoMap's new files hold less than half as many sequences, so the old database was kept.")
            folder = DATA_DIR / f"build-{version}-{time.time_ns()}"
            os.replace(made, folder)
            (tmp / "current").write_text(folder.name, encoding="utf-8")
            os.replace(tmp / "current", DATA_DIR / "current")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        with build_in_use(exclusive=True):
            for old in DATA_DIR.glob("build-*"):
                if old != folder:
                    shutil.rmtree(old, ignore_errors=True)
        return info


def status() -> dict:
    """{"ready", "version", "stale"} without touching the network."""
    try:
        folder, info = current_build()
    except NotSetUp:
        return {"ready": False, "version": "", "stale": True}
    if not find_program("blastn"):
        return {"ready": False, "version": info.get("version", ""), "stale": True}
    built = info.get("built_at") or (folder / "info.json").stat().st_mtime
    return {"ready": True, "version": info.get("version", ""),
            "stale": time.time() - float(built) > UPDATE_AFTER_DAYS * 86400}


# ---------------------------------------------------------------- is it ITS?
#
# MycoMap's references often run on into LSU, so a hit alone doesn't prove that a
# sequence is ITS: an LSU read can match the LSU end of a long reference perfectly, and
# LSU barely separates species. The 5.8S gene sits between ITS1 and ITS2 and hardly
# varies across fungi, so any barcode that includes either whole spacer shows a piece of it.

_58S = ("TTTCAACAACGGATCTCTTGG", "GCATCGATGAAGAACGCAGC", "GTGAATCATCGAATCTTTGAACGC")
_MAX_MISMATCHES = 3
_COMPLEMENT = str.maketrans("ACGTRYSWKMBDHVN", "TGCAYRSWMKVHDBN")


def _contains(bases: str, motif: str) -> bool:
    n = len(motif)
    for i in range(len(bases) - n + 1):
        misses = 0
        for a, b in zip(bases[i:i + n], motif):
            # N matches anything in an alignment, but it isn't evidence of 5.8S.
            if a == "N" or (a, b) not in _SAME:
                misses += 1
                if misses > _MAX_MISMATCHES:
                    break
        else:
            return True
    return False


def its_evidence(bases: str) -> bool:
    """True when the sequence contains part of the fungal 5.8S gene, on either strand."""
    reverse = bases.translate(_COMPLEMENT)[::-1]
    return any(_contains(s, motif) for s in (bases, reverse) for motif in _58S)
