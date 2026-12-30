"""Read nucleotide sequences by accession from NCBI (GenBank, and ENA through INSDC)."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Iterable

import httpx

EFETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
BATCH = 100
MIN_INTERVAL_S = 0.4  # NCBI allows three requests a second without a key
MAX_BYTES = 3_000_000  # an accession can be a whole genome
# One more base than a barcode may have, so an overlong record is recognised as one.
MAX_BASES = 5001


class GenBankError(RuntimeError):
    """NCBI couldn't be asked. Says nothing about whether the accession exists."""


class _TooLong(RuntimeError):
    pass


class GenBankClient:
    def __init__(self, transport: httpx.BaseTransport | None = None) -> None:
        self._client = httpx.Client(
            timeout=httpx.Timeout(60.0, connect=15.0),
            headers={"User-Agent": "Observation-Workbench/1.0"},
            follow_redirects=True,
            transport=transport,
        )
        self._lock = threading.Lock()
        self._last = 0.0

    def sequences(
        self, accessions: Iterable[str], cancelled: Callable[[], bool] = lambda: False
    ) -> dict[str, str]:
        """Bases by accession (without version). Accessions NCBI doesn't have, or
        hasn't released yet, are left out."""
        wanted = list(dict.fromkeys(base_accession(a) for a in accessions))
        found: dict[str, str] = {}
        for start in range(0, len(wanted), BATCH):
            batch = wanted[start : start + BATCH]
            try:
                records = self._fetch(batch)
            except _TooLong:
                records = None
            if records is None:
                # NCBI refuses a whole batch over one unknown accession, and one
                # genome drowns the rest, so ask for them one at a time.
                records = {}
                for accession in batch:
                    if cancelled():
                        raise GenBankError("Stopped")
                    try:
                        records.update(self._fetch([accession], cut=True) or {})
                    except _TooLong:
                        continue
            found.update({a: s for a, s in records.items() if a in batch})
            if cancelled():
                raise GenBankError("Stopped")
        return found

    def _fetch(self, accessions: list[str], *, cut: bool = False) -> dict[str, str] | None:
        """None when NCBI rejects the request itself."""
        params = {
            "db": "nuccore",
            "id": ",".join(accessions),
            "rettype": "fasta",
            "retmode": "text",
            "tool": "Observation-Workbench",
        }
        if cut:
            params |= {"seq_start": "1", "seq_stop": str(MAX_BASES)}
        for attempt in range(3):
            with self._lock:
                time.sleep(max(0.0, self._last + MIN_INTERVAL_S - time.monotonic()))
                try:
                    status, text = self._read(params)
                except httpx.HTTPError as exc:
                    status, text = 0, type(exc).__name__
                finally:
                    self._last = time.monotonic()
            if status == 200:
                return parse_fasta(text)
            if status in {400, 404}:
                return None
            if status not in {0, 429, 500, 502, 503, 504}:
                break
            time.sleep(2**attempt)
        raise GenBankError(f"GenBank couldn't be read ({status or text})")

    def _read(self, params: dict[str, str]) -> tuple[int, str]:
        with self._client.stream("GET", EFETCH_URL, params=params) as response:
            data = bytearray()
            for chunk in response.iter_bytes():
                data += chunk
                if len(data) > MAX_BYTES:
                    raise _TooLong
            return response.status_code, data.decode("utf-8", "replace")


def base_accession(accession: str) -> str:
    return str(accession).strip().upper().split(".")[0]


def parse_fasta(text: str) -> dict[str, str]:
    records: dict[str, list[str]] = {}
    current: list[str] | None = None
    for line in text.splitlines():
        if line.startswith(">"):
            words = line[1:].split()
            # ">OK123456.1 Amanita…", or ">OK123456.1:1-5001 Amanita…" when cut
            name = base_accession(words[0].split(":")[0]) if words else ""
            current = records.setdefault(name, []) if name else None
        elif current is not None:
            current.append(line.strip().upper())
    return {name: "".join(parts) for name, parts in records.items() if parts}
