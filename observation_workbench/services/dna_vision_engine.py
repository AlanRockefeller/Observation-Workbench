"""Find barcoded observations and prepare them, one at a time, for DNA + Vision ID.

:class:`DNAVisionEngine` walks one site's barcoded observations, skips what is on the
permanent reviewed list, names the barcode, asks Vision, scores the pair, and hands back
the next observation worth showing. It never writes to either site: the window posts.

Everything here blocks, so it runs in workers. Several ``next()`` calls may run at once;
they share the walk and take turns starting Vision requests.
"""

from __future__ import annotations

import html
import json
import logging
import math
import re
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from observation_workbench.api.client import INatAPIError, INatClient
from observation_workbench.api.genbank import GenBankClient, GenBankError, base_accession
from observation_workbench.api.mycomap_vision import (
    MycomapVisionClient,
    MycomapVisionError,
)
from observation_workbench.api.parsers import parse_observation, parse_taxon
from observation_workbench.dna_linking.types import DNA_FIELD_NAME
from observation_workbench.models import StudyObservation, StudyTaxon
from observation_workbench.reconciliation.inat_reader import MO_FIELD_NAME
from observation_workbench.reconciliation.mo_client import (
    MOAPIError,
    MOClient,
    ReconciliationCancelled,
    mo_login_of,
    results_from_payload,
)
from observation_workbench.reconciliation.mo_parsing import (
    MO_LARGEST_FETCHABLE_SIZE,
    mo_image_url,
)
from observation_workbench.reconciliation.normalization import (
    MO_ENA_ARCHIVE,
    MO_GENBANK_ARCHIVE,
    is_genbank_accession,
    normalize_archive,
    parse_inat_observation_url,
    parse_mo_observation_url,
)
from observation_workbench.services import dna_vision_store as store_module
from observation_workbench.services import mycomap_barcodes as barcodes
from observation_workbench.services.autovalidated_ids import normalize_taxon_name
from observation_workbench.services.dna_vision import (
    SOURCE_INAT,
    SOURCE_LABELS,
    SOURCE_MO,
    Assessment,
    Photo,
    Remark,
    Subject,
    Target,
    assess,
    clean_name,
    dna_best,
    genus_of,
    name_key,
    same_fungus,
    vision_names,
    with_ranks,
    without_rank,
)
from observation_workbench.services.dna_vision_store import DNAVisionStore, ReviewedRow
from observation_workbench.services.identify_session import resolve_viewer_scoped_params
from observation_workbench.services.vision_taxonomy import FUNGI_TAXON_ID

log = logging.getLogger(__name__)

Cancelled = Callable[[], bool]

DEFAULT_INAT_PARAMS: tuple[tuple[str, str], ...] = (("taxon_id", str(FUNGI_TAXON_ID)),)
# Parameters the newest-first walk through observation IDs owns.
_OWNED_PARAMS = frozenset({"order", "order_by", "page", "per_page", "only_id", "id_below"})
_ID_PAGE = 200
_DETAIL_BATCH = 20
_MAX_SEQUENCES = 6
_MAX_FAILURES_IN_A_ROW = 3
_VISION_RETRIES = 4
_OUTAGE_PAUSE = 10  # seconds, doubled each time: about two and a half minutes in all

_ITS_LOCUS = re.compile(r"\bITS[12]?\b|internal transcribed", re.IGNORECASE)
_MO_URL = re.compile(
    r"mushroomobserver\.org/(?:observations/|obs/|observer/show_observation/)?(\d+)", re.I
)
_INAT_URL = re.compile(r"inaturalist\.[a-z.]+/observations/(\d+)", re.I)
_TAG = re.compile(r"<[^>]+>")


class EngineStopped(RuntimeError):
    """The window closed or the run was cancelled."""


class EngineBlocked(RuntimeError):
    """Nothing more can be done until the user acts (sign-in, allowance, network)."""


@dataclass(frozen=True)
class Linked:
    """The same find on the other site, as it was when the observation was judged."""

    subject: Subject
    target: Target | None = None
    problem: str = ""  # why it can't get the name there
    vision: dict[str, Any] = field(default_factory=dict)
    # Vision sees the same fungus in both records' photos.
    same: bool = False


@dataclass(frozen=True)
class Prepared:
    subject: Subject
    dna: dict[str, Any]
    vision: dict[str, Any]
    assessment: Assessment
    target: Target | None = None
    linked: Linked | None = None
    made_at: float = field(default_factory=time.monotonic)

    @property
    def obs_id(self) -> int:
        return self.subject.obs_id

    @property
    def linked_id(self) -> int:
        """0 also when there are several links: nobody can tell which is right."""
        return self.subject.linked[0] if len(self.subject.linked) == 1 else 0

    def evidence(self) -> dict[str, Any]:
        return {
            "dna": self.dna,
            "assessment": self.assessment.as_json(),
            "linked": self.linked_id,
            "linked_same": bool(self.linked and self.linked.same),
        }


class Site(Protocol):
    source: str
    account: str

    def candidate_ids(self, cancelled: Cancelled) -> Iterator[list[int]]: ...

    def load(self, ids: Sequence[int], cancelled: Cancelled) -> dict[int, Subject]: ...

    def load_linked(self, ids: Sequence[int], cancelled: Cancelled) -> dict[int, Subject]: ...

    def resolve(
        self, name: str, subject: Subject, cancelled: Cancelled
    ) -> tuple[Target | None, str]: ...

    def fetch_photo(self, url: str, cancelled: Cancelled) -> bytes: ...


def _check(cancelled: Cancelled) -> None:
    if cancelled():
        raise EngineStopped("Stopped")


def _ids(ancestry: str) -> tuple[int, ...]:
    return tuple(int(p) for p in str(ancestry or "").split("/") if p.strip().isdigit())


# ---------------------------------------------------------------------------
# iNaturalist
# ---------------------------------------------------------------------------


class INatSite:
    source = SOURCE_INAT

    def __init__(
        self,
        client: INatClient,
        account: str,
        read_token: Callable[[], str],
        params: Iterable[tuple[str, str]] = (),
    ) -> None:
        self.client = client
        self.account = account
        self._token = read_token
        self._params = tuple(params) or DEFAULT_INAT_PARAMS
        self._taxa: dict[str, tuple[StudyTaxon, ...]] = {}

    def candidate_ids(self, cancelled: Cancelled) -> Iterator[list[int]]:
        """Newest observations first, 200 bare IDs a page.

        The whole list is walked every run rather than resuming at a saved position,
        because a barcode can be added to an old observation at any time.
        """
        field_key = f"field:{DNA_FIELD_NAME}"
        params = [
            (key, value)
            for key, value in resolve_viewer_scoped_params(
                self.client, self._params, self._token()
            )
            if key.strip().casefold() not in _OWNED_PARAMS
            and key.strip().casefold() != field_key.casefold()
        ]
        params += [(field_key, ""), ("order_by", "id"), ("order", "desc"), ("only_id", "true")]
        below = 0
        while True:
            _check(cancelled)
            query = [*params, ("id_below", str(below))] if below else params
            raw = self.client.get_observations(
                query, page=1, per_page=_ID_PAGE, api_token=self._token()
            )
            ids = [int(r["id"]) for r in raw.get("results") or [] if r.get("id")]
            if not ids:
                return
            yield ids
            lowest = min(ids)
            if len(ids) < _ID_PAGE or (below and lowest >= below):
                return
            below = lowest

    def load(self, ids: Sequence[int], cancelled: Cancelled) -> dict[int, Subject]:
        _check(cancelled)
        raw = self.client.get_observations_by_ids(ids, self._token())
        subjects = {}
        for record in raw.get("results") or []:
            observation = parse_observation(record)
            if observation is not None:
                subjects[observation.obs_id] = subject_from_inat(
                    observation, self.account, record
                )
        return subjects

    def load_linked(self, ids: Sequence[int], cancelled: Cancelled) -> dict[int, Subject]:
        return self.load(ids, cancelled)

    def resolve(
        self, name: str, subject: Subject, cancelled: Cancelled
    ) -> tuple[Target | None, str]:
        """The one active fungal taxon with exactly this name; never a near miss.

        A complex often has the same name as a species in it. The species is meant."""
        spelling = without_rank(name)
        wanted = normalize_taxon_name(spelling)
        if not wanted:
            return None, "There is no name to apply"
        if wanted not in self._taxa:
            _check(cancelled)
            raw = self.client.get_taxa_autocomplete(spelling, per_page=30)
            found: dict[int, StudyTaxon] = {}
            for record in raw.get("results") or []:
                if not isinstance(record, dict) or record.get("is_active") is False:
                    continue
                taxon = parse_taxon(record)
                if taxon is None or not taxon.taxon_id:
                    continue
                if normalize_taxon_name(taxon.name) != wanted:
                    continue
                if (
                    taxon.iconic_taxon_name.casefold() != "fungi"
                    and FUNGI_TAXON_ID not in _ids(taxon.ancestry)
                ):
                    continue
                found[taxon.taxon_id] = taxon
            taxa = tuple(found.values())
            self._taxa[wanted] = tuple(t for t in taxa if t.rank != "complex") or taxa
        taxa = self._taxa[wanted]
        if not taxa:
            return None, f"{spelling} isn't an active iNaturalist name"
        if len(taxa) > 1:
            return None, f"iNaturalist has {len(taxa)} fungi called {spelling}"
        taxon = taxa[0]
        coarser = (
            taxon.taxon_id != subject.current_taxon_id
            and taxon.taxon_id in subject.current_ancestry
        )
        return (
            Target(
                taxon.taxon_id,
                taxon.name,
                taxon.rank,
                _ids(taxon.ancestry),
                True if coarser else None,
            ),
            "",
        )

    def fetch_photo(self, url: str, cancelled: Cancelled) -> bytes:
        return self.client.download_image(url)


def subject_from_inat(
    obs: StudyObservation, login: str, raw: Mapping[str, Any] | None = None
) -> Subject:
    mine = login.strip().casefold()
    remarks = [
        Remark(
            login=ident.user_login,
            when=ident.created_at,
            body=ident.body,
            # Compared with other names, so never the common name.
            name=(ident.taxon.full_name or ident.taxon.name) if ident.taxon else "Unknown",
            taxon_id=ident.taxon.taxon_id if ident.taxon else 0,
            ancestry=_ids(ident.taxon.ancestry) if ident.taxon else (),
            current=ident.current,
            disagreement=ident.is_disagreement,
            is_mine=bool(mine) and ident.user_login.casefold() == mine,
            rank=ident.taxon.rank if ident.taxon else "",
        )
        for ident in obs.all_identifications
    ]
    remarks += [
        Remark(
            login=c.user_login,
            when=c.created_at,
            body=c.body,
            is_mine=bool(mine) and c.user_login.casefold() == mine,
        )
        for c in obs.comments
        if not c.hidden
    ]
    remarks.sort(key=lambda r: r.when)
    taxon = obs.taxon or obs.community_taxon
    # Names set by a person win over the pipeline's, which can be out of date.
    field_name = obs.species_name_override.strip() or obs.provisional_species_name.strip()
    links = {
        f"mo:{n}"
        for value in _field_texts(raw or {})
        for n in _MO_URL.findall(value)
    }
    return Subject(
        source=SOURCE_INAT,
        obs_id=obs.obs_id,
        url=obs.url,
        uuid=obs.uuid,
        observer=obs.observer_login,
        observed_on=obs.observed_on[:10],
        place=obs.place_guess,
        current_name=taxon.display_name if taxon else "Unknown",
        current_taxon_id=taxon.taxon_id if taxon else 0,
        current_ancestry=_ids(taxon.ancestry) if taxon else (),
        description=obs.description,
        photos=tuple(
            Photo(p.photo_id, tuple(p.candidate_size_urls()), p.attribution)
            for p in obs.photos
        ),
        remarks=tuple(remarks),
        sequences=(obs.dna_barcode_its,) if obs.dna_barcode_its.strip() else (),
        linked=_linked_mo_ids(raw or {}),
        specimens=(f"inat:{obs.obs_id}", *sorted(links)),
        field_names=(field_name,) if field_name else (),
        contested=obs.id_update_needed.strip().casefold() == "yes",
    )


def _linked_mo_ids(raw: Mapping[str, Any]) -> tuple[int, ...]:
    """Only the field made for it: a URL in the notes can point to any find."""
    wanted = MO_FIELD_NAME.casefold()
    ids: dict[int, None] = {}
    for row in _dicts(raw.get("ofvs")):
        name = str(row.get("name") or _dict(row.get("observation_field")).get("name") or "")
        if name.strip().casefold() == wanted and (
            obs_id := parse_mo_observation_url(row.get("value"))
        ):
            ids[obs_id] = None
    return tuple(ids)


def _field_texts(raw: Mapping[str, Any]) -> list[str]:
    texts = [str(raw.get("description") or "")]
    texts += [
        str(row.get("value") or "")
        for row in raw.get("ofvs") or []
        if isinstance(row, Mapping)
    ]
    return texts


# ---------------------------------------------------------------------------
# Mushroom Observer
# ---------------------------------------------------------------------------


class MOSite:
    source = SOURCE_MO

    def __init__(
        self,
        client: MOClient,
        account: str,
        user_id: int,
        *,
        store: DNAVisionStore,
        observer: str = "",
        genbank: Any = None,
        warn: Callable[[str], None] = lambda _text: None,
    ) -> None:
        self.client = client
        self.store = store
        self.genbank = genbank or GenBankClient()
        self.warn = warn
        self.account = account
        self.user_id = int(user_id)
        self._observer = observer.strip()
        self._sequenced_at: dict[int, str] = {}
        self._names: dict[str, list[dict[str, Any]]] = {}

    def candidate_ids(self, cancelled: Cancelled) -> Iterator[list[int]]:
        """Observations with an ITS sequence, the latest sequences first.

        A sequence's locus is free text on MO, so the bases decide. A sequence that
        only cites a GenBank or ENA accession is read from NCBI.
        """
        first = self.client.sequences_page(1, cancelled, observer=self._observer)
        try:
            pages = max(1, int(first.get("number_of_pages") or 1))
        except (TypeError, ValueError):
            pages = 1
        for page in range(pages, 0, -1):
            _check(cancelled)
            payload = (
                first
                if page == 1
                else self.client.sequences_page(page, cancelled, observer=self._observer)
            )
            rows = results_from_payload(payload)
            try:
                rows = self._with_bases(rows, cancelled)
            except GenBankError as exc:
                _check(cancelled)
                # The others can go on; these are found again on a later run.
                self.warn(f"{exc}. Sequences with only an accession wait for another run.")
            ids: dict[int, None] = {}
            for row in reversed(rows):
                obs_id = _int(row.get("observation_id"))
                if obs_id and _is_its_row(row):
                    ids[obs_id] = None
                    self._sequenced_at.setdefault(obs_id, str(row.get("created_at") or ""))
            if ids:
                yield list(ids)

    def _with_bases(
        self, rows: list[dict[str, Any]], cancelled: Cancelled
    ) -> list[dict[str, Any]]:
        """Fill in the bases of rows that only have an accession."""
        accessions = {_accession(row) for row in rows} - {""}
        if not accessions:
            return rows
        known = self.store.genbank_sequences(accessions)
        missing = sorted(accessions - set(known))
        if missing:
            found = self.genbank.sequences(missing, cancelled)
            fresh = {a: found.get(a, "") for a in missing}
            self.store.save_genbank_sequences(fresh)
            known |= fresh
        return [
            {**row, "bases": known.get(_accession(row), "")} if _accession(row) else row
            for row in rows
        ]

    def load_linked(self, ids: Sequence[int], cancelled: Cancelled) -> dict[int, Subject]:
        """For the names and comments only; the sequences aren't compared."""
        return self._load(ids, cancelled, sequences=False)

    def load(self, ids: Sequence[int], cancelled: Cancelled) -> dict[int, Subject]:
        return self._load(ids, cancelled, sequences=True)

    def _load(
        self, ids: Sequence[int], cancelled: Cancelled, *, sequences: bool
    ) -> dict[int, Subject]:
        payload = self.client.observations(ids, cancelled)
        records = [r for r in results_from_payload(payload) if _int(r.get("id"))]
        # Only the namings endpoint says when each name was proposed.
        disputed = [_int(r["id"]) for r in records if len(r.get("namings") or []) > 1]
        dates = (
            {
                _int(n.get("id")): str(n.get("created_at") or "")
                for n in self.client.namings_for(disputed, cancelled)
            }
            if disputed
            else {}
        )
        subjects = {}
        for raw in records:
            obs_id = _int(raw["id"])
            if sequences:
                rows = self._with_bases(_dicts(raw.get("sequences")), cancelled)
                raw = {**raw, "sequences": rows}
            subjects[obs_id] = subject_from_mo(
                raw, self.user_id, dates, self._sequenced_at.get(obs_id, "")
            )
        return subjects

    def resolve(
        self, name: str, subject: Subject, cancelled: Cancelled
    ) -> tuple[Target | None, str]:
        wanted = name_key(name)
        if not wanted:
            return None, "There is no name to apply"
        for remark in subject.remarks:
            if remark.is_identification and remark.taxon_id and name_key(remark.name) == wanted:
                return Target(remark.taxon_id, remark.name), ""
        if wanted not in self._names:
            cleaned = clean_name(name)
            spellings = with_ranks(name)
            code = re.fullmatch(r"(\S+) sp\. '(.+)'", cleaned)
            if code:
                spellings.append(f'{code[1]} "sp-{code[2]}"')
            found: list[dict[str, Any]] = []
            for spelling in spellings:
                try:
                    found = [*found, *self.client.names_matching(spelling, cancelled)]
                except MOAPIError as exc:
                    if exc.error_code == "ambiguousname":
                        return None, f"Mushroom Observer has several names spelled {cleaned}"
                    raise
                if found and code:
                    break
            self._names[wanted] = found
        records = [
            r
            for r in self._names[wanted]
            if _int(r.get("id"))
            and name_key(str(r.get("name") or "")) == wanted
            and not _true(r.get("misspelled"))
        ]
        approved = [r for r in records if not _true(r.get("deprecated"))]
        if len(approved) == 1:
            record = approved[0]
            return Target(_int(record["id"]), str(record["name"]), str(record.get("rank") or "")), ""
        if approved:
            return None, f"Mushroom Observer has several names spelled {clean_name(name)}"
        if records:
            return None, f"{clean_name(name)} is deprecated on Mushroom Observer"
        return None, f"{clean_name(name)} isn't on Mushroom Observer"

    def fetch_photo(self, url: str, cancelled: Cancelled) -> bytes:
        return self.client.download_image(url, cancelled)


def _accession(row: Mapping[str, Any]) -> str:
    """The GenBank or ENA accession of a row that has no bases of its own."""
    accession = row.get("accession")
    if str(row.get("bases") or "").strip() or not is_genbank_accession(accession):
        return ""
    archive = normalize_archive(row.get("archive"), accession)
    if archive not in {MO_GENBANK_ARCHIVE, MO_ENA_ARCHIVE}:
        return ""
    return base_accession(str(accession))


def _is_its_row(row: Mapping[str, Any]) -> bool:
    try:
        bases = barcodes.clean_sequence(row.get("bases"))
    except ValueError:
        return False
    return barcodes.its_evidence(bases) or bool(_ITS_LOCUS.search(str(row.get("locus") or "")))


def subject_from_mo(
    raw: Mapping[str, Any],
    my_user_id: int,
    naming_dates: Mapping[int, str] | None = None,
    sequenced_at: str = "",
) -> Subject:
    obs_id = _int(raw.get("id"))
    owner = _dict(raw.get("owner"))
    consensus = _dict(raw.get("consensus"))
    my_votes = {
        _int(vote.get("naming_id"))
        for vote in _dicts(raw.get("votes"))
        if _int(_dict(vote.get("owner")).get("id")) == my_user_id
        and _float(vote.get("confidence")) > 0
    }
    remarks = []
    for naming in _dicts(raw.get("namings")):
        name = _dict(naming.get("name"))
        proposer = _dict(naming.get("owner"))
        reasons = "\n".join(
            f"{r.get('reason')}: {_plain(r.get('notes'))}"
            for r in _dicts(naming.get("reasons"))
            if r.get("notes")
        )
        confidence = _float(naming.get("confidence"))
        remarks.append(
            Remark(
                login=mo_login_of(proposer),
                when=(naming_dates or {}).get(_int(naming.get("id")), ""),
                body=reasons,
                name=str(name.get("name") or "Unknown"),
                taxon_id=_int(name.get("id")),
                # A name the community voted down is no longer in the running.
                current=confidence > 0,
                is_mine=_int(proposer.get("id")) == my_user_id
                or _int(naming.get("id")) in my_votes,
            )
        )
    for comment in _dicts(raw.get("comments")):
        author = _dict(comment.get("owner"))
        remarks.append(
            Remark(
                login=mo_login_of(author),
                when=str(comment.get("created_at") or ""),
                body="\n".join(
                    text
                    for text in (_plain(comment.get("summary")), _plain(comment.get("content")))
                    if text
                ),
                is_mine=_int(author.get("id")) == my_user_id,
            )
        )
    images = [_dict(raw.get("primary_image")), *_dicts(raw.get("images"))]
    photos = tuple(
        Photo(
            _int(image.get("id")),
            (
                (
                    f"mo-{MO_LARGEST_FETCHABLE_SIZE}",
                    mo_image_url(str(image["original_url"]), MO_LARGEST_FETCHABLE_SIZE),
                ),
                ("mo-640", mo_image_url(str(image["original_url"]), "640")),
            ),
            str(image.get("copyright_holder") or ""),
            SOURCE_MO,
        )
        for image in images
        if _int(image.get("id")) and image.get("original_url")
    )
    text = json.dumps(
        [raw.get("notes"), raw.get("notes_fields"), raw.get("external_links")], default=str
    )
    location = _dict(raw.get("location"))
    return Subject(
        source=SOURCE_MO,
        obs_id=obs_id,
        url=f"https://mushroomobserver.org/{obs_id}",
        observer=mo_login_of(owner),
        observed_on=str(raw.get("date") or "")[:10],
        place=str(location.get("name") or raw.get("location_name") or ""),
        current_name=str(consensus.get("name") or "Unknown"),
        current_taxon_id=_int(consensus.get("id")),
        description=_plain(raw.get("notes")),
        photos=photos,
        remarks=tuple(remarks),
        sequences=tuple(
            str(row["bases"]) for row in _dicts(raw.get("sequences")) if _is_its_row(row)
        ),
        sequenced_at=sequenced_at,
        snapshot=raw,
        read_at=time.monotonic(),
        linked=tuple(
            dict.fromkeys(
                obs_id
                for link in _dicts(raw.get("external_links"))
                if (obs_id := parse_inat_observation_url(link.get("url")))
            )
        ),
        specimens=(f"mo:{obs_id}", *sorted({f"inat:{n}" for n in _INAT_URL.findall(text)})),
    )


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _dicts(value: object) -> list[dict[str, Any]]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def _int(value: object) -> int:
    try:
        return int(value or 0)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return 0


def _float(value: object) -> float:
    try:
        return float(value or 0)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def _true(value: object) -> bool:
    return str(value).casefold() == "true"


def _plain(value: object) -> str:
    return html.unescape(_TAG.sub("", str(value or ""))).strip()


# ---------------------------------------------------------------------------
# The engine
# ---------------------------------------------------------------------------


@dataclass
class EngineEvents:
    """Called from the worker thread."""

    progress: Callable[[str], None] = lambda _text: None
    # (observation, status or "failed", explanation)
    passed_over: Callable[[int, str, str], None] = lambda _id, _status, _text: None
    usage: Callable[[Mapping[str, Any]], None] = lambda _result: None


@dataclass
class DNAVisionEngine:
    site: Site
    store: DNAVisionStore
    vision_token: Callable[[], str]
    # The other site, to judge and later identify linked records there. None without
    # an account on it.
    other: Site | None = None
    # Always vision.mycomap.org, never a local copy: these finds are barcoded, and
    # those must be asked there (services/local_vision.py).
    vision: Any = field(default_factory=MycomapVisionClient)
    # Seconds to wait before the next Vision request, and a note that one started.
    vision_delay: Callable[[], float] = lambda: 0.0
    vision_started: Callable[[], None] = lambda: None
    is_known_name: Callable[[str], bool] | None = None
    lookup: Callable[..., dict] = barcodes.lookup
    events: EngineEvents = field(default_factory=EngineEvents)

    def __post_init__(self) -> None:
        self._queue: list[int] = []
        self._pages: Iterator[list[int]] | None = None
        self._loaded: dict[int, Subject] = {}
        self._tried: set[int] = set()
        self._again: set[int] = set()  # already waiting for review, being judged again
        self._finished = False
        self._failures = 0
        self._walk_lock = threading.RLock()
        self._linked_records: dict[int, Subject] = {}
        self._linked_lock = threading.Lock()
        self._vision_lock = threading.Lock()
        self._asking: dict[tuple[str, int], threading.Lock] = {}

    def restart(self) -> None:
        """Walk the list again from the start, for what was added meanwhile."""
        with self._walk_lock:
            self._finished = False

    def requeue(self, obs_id: int) -> None:
        """Prepare one again, with whatever has been said since."""
        with self._walk_lock:
            self._loaded.pop(obs_id, None)
            self._put_back(obs_id)
            self._finished = False

    def recheck(self, ids: Iterable[int]) -> None:
        """Prepare these before anything else, though they are on the reviewed list."""
        with self._walk_lock:
            wanted = [i for i in ids if i not in self._queue]
            for obs_id in wanted:
                self._loaded.pop(obs_id, None)
            self._again.update(wanted)
            self._queue[:0] = wanted

    # -- the walk ---------------------------------------------------------

    def next(self, cancelled: Cancelled) -> Prepared | None:
        """The next observation to post or show, or None when none are left."""
        while True:
            _check(cancelled)
            obs_id = 0
            try:
                obs_id = self._next_id(cancelled)
                if not obs_id:
                    return None
                prepared = self._prepare(obs_id, cancelled)
            except (EngineStopped, EngineBlocked):
                # Give the observation another chance after the user fixes it.
                self._put_back(obs_id)
                raise
            except ReconciliationCancelled as exc:
                self._put_back(obs_id)
                raise EngineStopped("Stopped") from exc
            except barcodes.NotSetUp as exc:
                self._put_back(obs_id)
                raise EngineBlocked(str(exc)) from exc
            except Exception as exc:
                message = _explain(exc)
                if not obs_id or _needs_sign_in(exc):
                    self._put_back(obs_id)
                log.warning("DNA + Vision ID: observation %s failed: %s", obs_id or "list", type(exc).__name__)
                log.debug("DNA + Vision ID failure", exc_info=True)
                self._failures += 1
                if (
                    not obs_id
                    or self._failures >= _MAX_FAILURES_IN_A_ROW
                    or _needs_sign_in(exc)
                ):
                    self._failures = 0
                    raise EngineBlocked(message) from exc
                self.events.passed_over(obs_id, "failed", message)
                continue
            self._failures = 0
            if prepared is not None:
                return prepared

    def _put_back(self, obs_id: int) -> None:
        with self._walk_lock:
            if obs_id:
                self._tried.discard(obs_id)
                self._queue.insert(0, obs_id)
            else:
                # The search itself broke off, and a generator that raised is finished.
                self._pages = None

    def _next_id(self, cancelled: Cancelled) -> int:
        with self._walk_lock:
            while not self._queue:
                if self._finished:
                    return 0
                if self._pages is None:
                    self.events.progress("Looking for barcoded observations…")
                    self._pages = self.site.candidate_ids(cancelled)
                page = next(self._pages, None)
                if page is None:
                    self._pages = None
                    self._finished = True
                    return 0
                known = self.store.known_ids(self.site.source, self.site.account, page)
                self._queue = [i for i in page if i not in known and i not in self._tried]
            obs_id = self._queue.pop(0)
            self._tried.add(obs_id)
            return obs_id

    def _subject(self, obs_id: int, cancelled: Cancelled) -> Subject | None:
        with self._walk_lock:
            if obs_id not in self._loaded:
                self.events.progress(f"Loading #{obs_id}…")
                # Both sites give many in one request, and MO allows only one every
                # five seconds.
                batch = [obs_id, *self._queue[: _DETAIL_BATCH - 1]]
                self._loaded |= self.site.load(batch, cancelled)
            return self._loaded.pop(obs_id, None)

    def _prepare(self, obs_id: int, cancelled: Cancelled) -> Prepared | None:
        subject = self._subject(obs_id, cancelled)
        if subject is None:
            self.events.passed_over(obs_id, "failed", "The observation couldn't be read")
            return None
        if not subject.photos:
            return self._pass_over(subject, store_module.NO_PHOTOS, "It has no photos")
        self.events.progress(f"Comparing the barcode of #{obs_id}…")
        dna = self.read_barcode(subject)
        if dna is None:
            return self._pass_over(
                subject, store_module.NOT_ITS, "Its sequence isn't a readable ITS barcode"
            )
        name = str(dna.get("name") or "") if dna["status"] == "named" else ""
        if name and subject.already_mine(
            name, lambda: self.site.resolve(name, subject, cancelled)[0]
        ):
            # Vision could only agree or be outvoted; either way there's nothing to post.
            return self._pass_over(
                subject, store_module.ALREADY, f"You already identified it as {clean_name(name)}"
            )
        self.events.progress(f"Asking MycoMap Vision about #{obs_id}…")
        try:
            vision = self.ask_vision(obs_id, cancelled)
        except MycomapVisionError as exc:
            if exc.status_code == 422:
                return self._pass_over(subject, store_module.NO_PHOTOS, str(exc))
            raise
        return self._judge(subject, dna, vision, cancelled)

    def _pass_over(self, subject: Subject, status: str, why: str) -> None:
        # One that was waiting for review may be in the user's hands by now, so what
        # becomes of it is the window's decision.
        if subject.obs_id not in self._again:
            self.store.save(self.site.source, self.site.account, subject.obs_id, status=status)
        self.events.passed_over(subject.obs_id, status, why)

    def _judge(
        self,
        subject: Subject,
        dna: dict[str, Any],
        vision: dict[str, Any],
        cancelled: Cancelled,
    ) -> Prepared:
        name = str(dna_best(dna).get("name") or "")
        target, problem = (
            self.site.resolve(name, subject, cancelled) if name else (None, "")
        )
        linked = self._linked(subject, name, vision, cancelled)
        assessment = assess(
            subject,
            dna,
            vision,
            target,
            target_problem=problem,
            linked=linked.subject if linked else None,
            linked_target=linked.target if linked else None,
            linked_vision=linked.vision if linked else None,
            is_known_name=self.is_known_name or _guess_known_names(subject, dna, vision),
        )
        return Prepared(subject, dna, vision, assessment, target, linked)

    def _linked(
        self, subject: Subject, name: str, vision: dict[str, Any], cancelled: Cancelled
    ) -> Linked | None:
        if self.other is None or len(subject.linked) != 1:
            return None
        there = SOURCE_LABELS[self.other.source]
        self.events.progress(f"Reading the linked {there} record…")
        linked = self._linked_subject(subject.linked[0], cancelled)
        if linked is None:
            return None  # deleted, most likely
        target, problem = (
            self.other.resolve(name, linked, cancelled) if name else (None, "")
        )
        seen: dict[str, Any] = {}
        if linked.photos:
            # A link can be wrong, so its own photos have to show the same fungus.
            self.events.progress(f"Asking MycoMap Vision about the linked {there} record…")
            try:
                seen = self.ask_vision(linked.obs_id, cancelled, source=linked.source)
            except MycomapVisionError as exc:
                if exc.status_code != 422:  # no usable photos
                    raise
        return Linked(linked, target, problem, seen, same_fungus(name, vision, seen))

    def _linked_subject(self, obs_id: int, cancelled: Cancelled) -> Subject | None:
        """Read it along with the linked records of what comes next."""
        with self._linked_lock:
            if obs_id not in self._linked_records:
                with self._walk_lock:
                    coming = [
                        s.linked[0] for s in self._loaded.values() if len(s.linked) == 1
                    ]
                wanted = [i for i in dict.fromkeys(coming) if i not in self._linked_records]
                self._linked_records |= self.other.load_linked(
                    [obs_id, *(i for i in wanted if i != obs_id)], cancelled
                )
            # Taken, so that judging it again reads it again.
            return self._linked_records.pop(obs_id, None)

    def reopen(self, row: ReviewedRow, cancelled: Cancelled) -> Prepared:
        """Load a remembered observation as it is now, with the Vision answers kept."""
        try:
            subject = self.site.load([row.observation_id], cancelled).get(row.observation_id)
        except ReconciliationCancelled as exc:
            raise EngineStopped("Stopped") from exc
        except Exception as exc:
            raise EngineBlocked(_explain(exc)) from exc
        if subject is None:
            raise EngineBlocked(f"#{row.observation_id} couldn't be loaded. It may have been deleted.")
        dna = row.evidence.get("dna") or {}
        vision = self.store.vision_answer(row.source, row.observation_id) or {}
        if row.status == store_module.NEEDS_REVIEW:
            try:
                return self._judge(subject, dna, vision, cancelled)
            except ReconciliationCancelled as exc:
                raise EngineStopped("Stopped") from exc
            except (INatAPIError, MOAPIError, MycomapVisionError, GenBankError) as exc:
                raise EngineBlocked(_explain(exc)) from exc
        # Show a finished one with the score it was posted with, not today's.
        assessment = Assessment.from_json(row.evidence.get("assessment") or {})
        target = Target(row.taxon_id, row.name) if row.taxon_id else None
        return Prepared(subject, dna, vision, assessment, target)

    # -- the two witnesses --------------------------------------------------

    def read_barcode(self, subject: Subject) -> dict[str, Any] | None:
        """Name the observation's ITS sequence, or None when it has none."""
        readings = []
        for text in subject.sequences[:_MAX_SEQUENCES]:
            try:
                bases = barcodes.clean_sequence(text)
            except ValueError:
                continue
            readings.append((bases, barcodes.its_evidence(bases)))
        if any(is_its for _bases, is_its in readings):
            # LSU, TEF1 and the like sit beside ITS on some observations.
            readings = [r for r in readings if r[1]]
        results = []
        for bases, is_its in dict.fromkeys(readings):
            result = dict(self.lookup(bases, subject.specimens))
            if not is_its and result.get("status") == "none":
                continue  # neither 5.8S nor anything similar in an ITS database
            result["its"] = is_its
            result["ambiguous"] = sum(b not in "ACGT" for b in bases) / len(bases)
            results.append(result)
        if not results:
            return None
        results.sort(
            key=lambda r: (
                r["status"] == "named",
                float(dna_best(r).get("identity") or 0),
                r.get("length") or 0,
            ),
            reverse=True,
        )
        first = results[0]
        first["conflicts"] = [r["name"] for r in results[1:] if r["status"] == "named"]
        return first

    def ask_vision(
        self, obs_id: int, cancelled: Cancelled, *, source: str = ""
    ) -> dict[str, Any]:
        """Vision's answer: ours from before, one it kept, or a new one.

        Waits out a restart of the server. If it stays away longer, :class:`EngineBlocked`
        stops the run, and the observation keeps its place in the queue.
        """
        source = source or self.site.source
        with self._vision_lock:
            asking = self._asking.setdefault((source, obs_id), threading.Lock())
        # Two observations can be linked to the same record. Ask about it only once.
        with asking:
            return self._ask_vision(source, obs_id, cancelled)

    def _ask_vision(self, source: str, obs_id: int, cancelled: Cancelled) -> dict[str, Any]:
        stored = self.store.vision_answer(source, obs_id)
        if stored is not None:
            return stored
        result = None
        check_kept = True
        for attempt in range(_VISION_RETRIES + 1):
            token = self.vision_token()
            if not token:
                raise EngineBlocked("Add your MycoMap Vision token under Settings → MycoMap Vision.")
            try:
                if check_kept:
                    result = self.vision.kept_answer(source, obs_id, token)
                    check_kept = False
                if result is None:
                    self._take_turn(cancelled)
                    result = self.vision.identify(source, obs_id, token)
                break
            except MycomapVisionError as exc:
                if exc.code == "quota_exceeded" or exc.status_code in {401, 402, 403}:
                    raise EngineBlocked(str(exc)) from exc
                outage = exc.code == "unreachable" or exc.status_code in {502, 504}
                if outage and attempt == _VISION_RETRIES:
                    raise EngineBlocked(str(exc)) from exc
                if not outage and (
                    exc.status_code not in {429, 503} or attempt == _VISION_RETRIES
                ):
                    raise
                if outage:
                    # It may have answered before the connection broke. Its kept answer is
                    # free; asking anew would use the allowance twice.
                    check_kept = True
                    pause, trouble = _OUTAGE_PAUSE * 2**attempt, "can't be reached"
                else:
                    pause, trouble = max(5, min(exc.retry_after_seconds or 30, 120)), "is busy"
                self.events.progress(f"MycoMap Vision {trouble}; trying again in {pause} s…")
                self._wait(pause, cancelled)
        assert result is not None
        self.events.usage(result)
        answer = _trim(result)
        self.store.save_vision_answer(source, obs_id, answer)
        return answer

    def _take_turn(self, cancelled: Cancelled) -> None:
        """Wait until another Vision request may start, and count it."""
        while True:
            with self._vision_lock:
                delay = self.vision_delay()
                if delay <= 0:
                    self.vision_started()
                    return
            self._wait(min(delay, 1.0), cancelled)

    @staticmethod
    def _wait(seconds: float, cancelled: Cancelled) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while (left := end - time.monotonic()) > 0:
            _check(cancelled)
            time.sleep(min(0.2, left))


def _trim(result: Mapping[str, Any]) -> dict[str, Any]:
    """What the score and the window need; answers run to hundreds of KB otherwise."""
    ranks = result.get("ranks") if isinstance(result.get("ranks"), Mapping) else {}
    kept: dict[str, Any] = {
        "answer": result.get("answer"),
        "ranks": {
            rank: [
                {"name": n, "confidence": c}
                for n, c in vision_names(result, rank)[:10]
            ]
            for rank in ("species", "genus")
            if ranks.get(rank)
        },
        "model": (result.get("model") or {}).get("label") if isinstance(result.get("model"), Mapping) else "",
        "photos": result.get("photos"),
    }
    gate = result.get("gate")
    if isinstance(gate, Mapping):
        kept["gate"] = {"verdict": gate.get("verdict"), "message": gate.get("message")}
    return kept


def _guess_known_names(
    subject: Subject, dna: Mapping[str, Any], vision: Mapping[str, Any]
) -> Callable[[str], bool]:
    """Until the local taxonomy has loaded: a genus already in play is a name."""
    genera = {genus_of(r.name) for r in subject.remarks if r.is_identification}
    genera |= {genus_of(str(n.get("name") or "")) for n in dna.get("others") or ()}
    genera |= {genus_of(str(dna_best(dna).get("name") or ""))}
    genera |= {genus_of(n) for n, _c in vision_names(vision, "species")}
    return lambda name: genus_of(name) in genera


def _needs_sign_in(exc: BaseException) -> bool:
    return isinstance(exc, INatAPIError) and exc.status_code in {401, 403}


def _explain(exc: BaseException) -> str:
    if _needs_sign_in(exc):
        return "iNaturalist needs you to sign in again."
    if isinstance(exc, (INatAPIError, MOAPIError, MycomapVisionError, GenBankError)):
        return str(exc)
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


# ---------------------------------------------------------------------------
# Writing to Mushroom Observer
# ---------------------------------------------------------------------------

MO_VOTE = 3.0  # "I'd Call It That"
DELETE_WITHIN_SECONDS = 24 * 60 * 60  # an older ID is withdrawn, not deleted
AUTO_REASON = (
    "ITS barcode compared with MycoMap's validated sequences, and photos with MycoMap Vision"
)
MANUAL_REASON = "ITS barcode and photos, reviewed by hand"


class MOAlreadyNamed(RuntimeError):
    """The account gave the observation another name meanwhile. Not an error."""


class MOWriteUncertain(RuntimeError):
    """The request may have reached Mushroom Observer. Never repeat it blindly.

    ``pending`` says what was tried and what was there before it, for
    :meth:`MONamer.apply` to pick up from.
    """

    def __init__(self, message: str, pending: Mapping[str, Any] | None = None) -> None:
        super().__init__(message)
        self.pending = dict(pending or {})


def _accepted(payload: Mapping[str, Any]) -> bool:
    """MO reports some refusals as mere notices at HTTP 200; any notice is a doubt."""
    return not payload.get("errors")


def _only_id(payload: Mapping[str, Any]) -> int:
    results = payload.get("results")
    if not isinstance(results, list) or len(results) != 1:
        return 0
    return _int(results[0].get("id") if isinstance(results[0], dict) else results[0])


class MONamer:
    """Proposes names and votes on Mushroom Observer.

    Requests there are five seconds apart, so the observation is only read again when
    MO's answer to a write leaves any doubt.
    """

    def __init__(self, client: MOClient, user_id: int, api_key: str) -> None:
        self._client = client
        self._user_id = int(user_id)
        self._key = api_key

    def _state(self, obs_id: int, cancelled: Cancelled) -> dict[str, Any]:
        rows = results_from_payload(self._client.observation(obs_id, cancelled))
        if len(rows) != 1 or _int(rows[0].get("id")) != obs_id:
            raise RuntimeError(f"Mushroom Observer didn't return observation {obs_id}")
        return rows[0]

    @staticmethod
    def _naming(state: Mapping[str, Any], *, name_id: int = 0, naming_id: int = 0) -> dict[str, Any]:
        for naming in _dicts(state.get("namings")):
            if naming_id and _int(naming.get("id")) == naming_id:
                return naming
            if name_id and _int(_dict(naming.get("name")).get("id")) == name_id:
                return naming
        return {}

    def _my_vote(self, state: Mapping[str, Any], naming_id: int) -> float:
        for vote in _dicts(state.get("votes")):
            if _int(vote.get("naming_id")) == naming_id and (
                _int(_dict(vote.get("owner")).get("id")) == self._user_id
            ):
                return _float(vote.get("confidence"))
        return 0.0

    @staticmethod
    def _anonymous_vote(state: Mapping[str, Any], naming_id: int) -> float:
        """The highest vote whose owner MO hides. It may or may not be ours."""
        return max(
            (
                _float(vote.get("confidence"))
                for vote in _dicts(state.get("votes"))
                if _int(vote.get("naming_id")) == naming_id
                and not _int(_dict(vote.get("owner")).get("id"))
            ),
            default=-math.inf,  # below any vote, as those can be negative
        )

    def _is_mine(self, naming: Mapping[str, Any]) -> bool:
        return _int(_dict(naming.get("owner")).get("id")) == self._user_id

    def _landed(self, state: Mapping[str, Any], naming: Mapping[str, Any], *, proposed: bool) -> bool:
        """Only a vote that is certainly ours counts: one with our name on it, or an
        anonymous one on the name that we have just proposed ourselves."""
        naming_id = _int(naming.get("id"))
        if not naming_id:
            return False
        if self._my_vote(state, naming_id) >= MO_VOTE:
            return True
        return (
            proposed
            and self._is_mine(naming)
            and self._anonymous_vote(state, naming_id) >= MO_VOTE
        )

    def _settle_earlier(
        self, obs_id: int, state: Mapping[str, Any], earlier: Mapping[str, Any], cancelled: Cancelled
    ) -> str:
        """Take back an unconfirmed name before another one is given. Returns what
        :meth:`remove` has to say about it."""
        naming = self._naming(state, name_id=_int(earlier.get("name_id")))
        if not naming:
            return ""
        ref = {
            "naming_id": _int(naming.get("id")),
            "created": bool(earlier.get("created")) and self._is_mine(naming),
            "previous_vote": earlier.get("previous_vote"),
            "hidden_votes": earlier.get("hidden_votes"),
        }
        recent = time.time() - _float(earlier.get("at")) < DELETE_WITHIN_SECONDS
        return self.remove(obs_id, ref, recent=recent, cancelled=cancelled)

    def _my_other_names(self, state: Mapping[str, Any], name_id: int) -> list[str]:
        subject = subject_from_mo(state, self._user_id)
        return [r.name for r in subject.my_identifications if r.taxon_id != name_id]

    def apply(
        self,
        obs_id: int,
        name_id: int,
        cancelled: Cancelled,
        *,
        reason: str,
        only_if_new: bool = False,
        snapshot: Mapping[str, Any] | None = None,
        earlier: Mapping[str, Any] | None = None,
        sending: Callable[[dict[str, Any]], None] = lambda _pending: None,
    ) -> dict[str, Any]:
        """Vote for a name, proposing it first if nobody has.

        ``only_if_new`` refuses when this account named the observation already.
        ``snapshot`` is the observation as read a short while ago, before any write.
        ``earlier`` is the ``pending`` of an attempt that couldn't be confirmed.
        ``sending`` gets this attempt's ``pending`` just before it is sent, to be saved
        in case the program ends before the answer arrives.
        """
        state = snapshot or self._state(obs_id, cancelled)
        naming = self._naming(state, name_id=name_id)
        naming_id = _int(naming.get("id"))
        before = self._my_vote(state, naming_id) if naming_id else 0.0
        # What undoing it has to bring back.
        undo: dict[str, Any] = {"created": not naming_id, "previous_vote": before}
        if naming_id and not before and self._anonymous_vote(state, naming_id) > -math.inf:
            undo["hidden_votes"] = True  # one of them may be ours
        if earlier and _int(earlier.get("name_id")) != name_id:
            if left := self._settle_earlier(obs_id, state, earlier, cancelled):
                undo["left"] = left  # for the user to know
        elif earlier:
            # What is there now may be that attempt's own doing.
            undo = {
                "created": bool(earlier.get("created")) and (not naming_id or self._is_mine(naming)),
                "previous_vote": _float(earlier.get("previous_vote")),
                "hidden_votes": bool(earlier.get("hidden_votes")),
                # When it was made, which decides whether it may still be deleted.
                "at": _float(earlier.get("at")) if naming_id else time.time(),
            }
            if earlier.get("left"):
                undo["left"] = earlier["left"]
        if naming_id and before >= MO_VOTE:
            return {"naming_id": naming_id, **undo, "unchanged": True}
        if only_if_new and (others := self._my_other_names(state, name_id)):
            raise MOAlreadyNamed(f"You already named this {others[0]}")
        pending = {"name_id": name_id, "at": time.time(), **undo}  # an earlier "at" stands
        sending(pending)
        try:
            if naming_id:
                answer = self._client.vote_on_naming(self._key, naming_id, MO_VOTE, cancelled)
            else:
                answer = self._client.create_naming(
                    self._key, obs_id, name_id, cancelled, vote=MO_VOTE, references=reason
                )
            made = naming_id or _only_id(answer)
            if made and _accepted(answer):
                return {"naming_id": made, **undo}
        except MOAPIError as exc:
            if not exc.outcome_unknown:
                raise
        # This read finishes even if the window closed meanwhile.
        after = self._read_back(obs_id)
        landed = self._naming(after, name_id=name_id) if after else {}
        if not self._landed(after or {}, landed, proposed=not naming_id):
            raise MOWriteUncertain(
                f"Couldn't confirm the name on Mushroom Observer #{obs_id}. Check it there before trying again.",
                pending,
            )
        return {"naming_id": _int(landed.get("id")), **undo}

    def remove(self, obs_id: int, ref: Mapping[str, Any], *, recent: bool, cancelled: Cancelled) -> str:
        """Undo :meth:`apply`. Returns what was left behind, if anything."""
        naming_id = _int(ref.get("naming_id"))
        previous = _float(ref.get("previous_vote"))
        left = ""
        if ref.get("created") and recent:
            if self._send(lambda: self._client.delete_naming(self._key, naming_id, cancelled)):
                return ""
            after = self._read_back(obs_id)
            if after is not None and not self._naming(after, naming_id=naming_id):
                return ""
            # MO keeps a name that someone else likes best.
            left = (
                "Mushroom Observer kept the old name, probably because someone else "
                "supports it. Your vote for it was removed."
            )
        elif ref.get("created"):
            left = "The old name is over a day old, so only your vote was removed."
        elif ref.get("hidden_votes"):
            left = (
                "Your vote was removed. If you had voted for this name anonymously before, "
                "that vote is gone too, as Mushroom Observer doesn't say whose those are."
            )
        if self._send(
            lambda: self._client.vote_on_naming(self._key, naming_id, previous, cancelled)
        ):
            return left
        after = self._read_back(obs_id)
        # An anonymous vote above that may still be ours.
        if after is None or previous < max(
            self._my_vote(after, naming_id), self._anonymous_vote(after, naming_id)
        ):
            raise MOWriteUncertain(
                f"Couldn't confirm the old name is gone from Mushroom Observer #{obs_id}."
            )
        return left

    @staticmethod
    def _send(write: Callable[[], Mapping[str, Any]]) -> bool:
        """True when MO plainly accepted it. A refusal or a lost answer is settled by
        reading the observation again."""
        try:
            return _accepted(write())
        except MOAPIError as exc:
            if exc.status_code in {401, 403}:
                raise
            log.warning("Mushroom Observer write: %s", exc.error_code or exc.status_code)
            return False

    def _read_back(self, obs_id: int) -> dict[str, Any] | None:
        try:
            return self._state(obs_id, lambda: False)
        except (MOAPIError, RuntimeError):
            return None


def connect_mo(
    client: MOClient, login: str, api_key: str, cancelled: Cancelled
) -> tuple[int, str]:
    """Check that the key belongs to the account; returns its ID and exact login."""
    user = client.resolve_user(login, cancelled)
    user_id = _int((user or {}).get("id"))
    if not user_id:
        raise EngineBlocked(f"Mushroom Observer has no account called {login}.")
    try:
        owner = client.authenticated_user_id(api_key, user_id, cancelled)
    except MOAPIError as exc:
        raise EngineBlocked(f"Mushroom Observer didn't accept the API key: {exc}") from exc
    if owner != user_id:
        raise EngineBlocked(f"That Mushroom Observer API key doesn't belong to {login}.")
    return user_id, mo_login_of(user)
