"""Stand-ins for iNaturalist, Mushroom Observer and MycoMap Vision. No network."""

from __future__ import annotations

import copy
import random
from datetime import datetime, timezone
from uuid import UUID, uuid4

from observation_workbench.api.client import INatAPIError, V2Response, V2ResponseMetadata
from observation_workbench.api.genbank import GenBankError
from observation_workbench.reconciliation.mo_client import MOAPIError

FUNGI = 47170
LOGIN = "me"
R58S = "AACTTTCAACAACGGATCTCTTGGCTCTCGCATCGATGAAGAACGCAGCGAAATGCGATAAGTAATGTGAATTGCAGAATTCAGTGAATCATCGAATCTTTGAACGCA"


def its(seed: int) -> str:
    rng = random.Random(seed)
    return "".join(rng.choices("ACGT", k=230)) + R58S + "".join(rng.choices("ACGT", k=260))


def lsu(seed: int) -> str:
    return "".join(random.Random(seed).choices("ACGT", k=600))


def taxon(taxon_id: int, name: str, rank: str = "species", parents=(1000,)) -> dict:
    return {
        "id": taxon_id,
        "name": name,
        "rank": rank,
        "is_active": True,
        "iconic_taxon_name": "Fungi",
        "ancestry": "/".join(str(p) for p in (48460, FUNGI, *parents)),
    }


AMANITA = taxon(1000, "Amanita", "genus", ())
MUSCARIA = taxon(1001, "Amanita muscaria")
PANTHERINA = taxon(1002, "Amanita pantherina")
CODED = taxon(1003, "Amanita sp. 'IN57'")
RUSSULA = taxon(2001, "Russula emetica", parents=(2000,))
# iNaturalist writes varieties without "var.", and has both of these names twice over.
GUESSOWII = taxon(1004, "Amanita muscaria guessowii", "variety", (1000, 1001))
TUBARIA_COMPLEX = taxon(3001, "Tubaria furfuracea", "complex", (3000,))
TUBARIA = taxon(3002, "Tubaria furfuracea", "species", (3000, 3001))
TAXA = [AMANITA, MUSCARIA, PANTHERINA, CODED, RUSSULA, GUESSOWII, TUBARIA_COMPLEX, TUBARIA]


def now(offset: float = 0.0) -> str:
    return datetime.fromtimestamp(datetime.now().timestamp() + offset, timezone.utc).isoformat()


def ident(login: str, tax: dict, when: str = "2026-01-02T00:00:00+00:00", **extra) -> dict:
    return {
        "id": random.randrange(1, 10**8),
        "uuid": str(uuid4()),
        "user": {"id": 7 if login == LOGIN else 99, "login": login},
        "taxon_id": tax["id"],
        "taxon": tax,
        "body": "",
        "current": True,
        "disagreement": False,
        "created_at": when,
        **extra,
    }


def comment(login: str, body: str, when: str = "2026-03-01T00:00:00+00:00") -> dict:
    return {"id": random.randrange(1, 10**8), "user": {"login": login}, "body": body, "created_at": when}


def observation(obs_id: int, sequence: str, tax: dict = AMANITA, **extra) -> dict:
    return {
        "id": obs_id,
        "uuid": str(UUID(int=obs_id, version=4)),
        "user": {"id": 5, "login": "finder"},
        "observed_on": "2026-10-01",
        "place_guess": "Oakland, CA, USA",
        "taxon": tax,
        "photos": [
            {"id": obs_id * 10 + i, "url": f"https://static.example/photos/{obs_id * 10 + i}/square.jpg"}
            for i in range(3)
        ],
        "identifications": [ident("finder", tax)],
        "comments": [],
        "ofvs": [{"name": "DNA Barcode ITS", "value": sequence}],
        **extra,
    }


def vision(*species: tuple[str, float], verdict: str = "fungus") -> dict:
    genera = {}
    for name, confidence in species:
        genus = name.split()[0]
        genera[genus] = min(1.0, genera.get(genus, 0) + confidence)
    return {
        "gate": {"verdict": verdict, "message": None if verdict == "fungus" else "This looks like a plant."},
        "ranks": {
            "species": [{"name": n, "confidence": c} for n, c in species],
            "genus": [{"name": n, "confidence": c} for n, c in genera.items()],
        },
        "usage": {"used": 3, "limit": 300},
    }


def dna(name: str = "Amanita muscaria", identity: float = 100.0, votes: int = 9, total: int = 9, **extra) -> dict:
    return {
        "status": "named",
        "name": name,
        "identity": identity,
        "votes": votes,
        "total": total,
        "others": [],
        "length": 598,
        "its": True,
        "ambiguous": 0.0,
        "conflicts": [],
        **extra,
    }


class FakeINat:
    """Holds observations and applies writes the way iNaturalist does."""

    def __init__(self, *observations: dict) -> None:
        self.observations = {o["id"]: o for o in observations}
        self.writes: list[tuple] = []
        self.fail_delete = False
        self.refuse_posts = False
        self.lose_answers = False  # posts go through, but nobody hears about it
        self.gate = None  # a threading.Event that posts wait for
        self.reads = 0

    def _by_uuid(self, uuid: str) -> dict:
        return next(o for o in self.observations.values() if o["uuid"] == uuid)

    @staticmethod
    def _v2(*results: dict) -> V2Response:
        return V2Response(
            {"results": copy.deepcopy(list(results))},
            V2ResponseMetadata(endpoint="/fake", method="GET", status_code=200),
        )

    def get_observations(self, params, page=1, per_page=200, api_token=""):
        query = dict(params)
        below = int(query.get("id_below") or 10**12)
        ids = sorted((i for i in self.observations if i < below), reverse=True)[:per_page]
        return {"results": [{"id": i} for i in ids]}

    def get_observations_by_ids(self, ids, api_token=""):
        self.reads += 1
        return {"results": copy.deepcopy([self.observations[i] for i in ids if i in self.observations])}

    def get_observation_by_id(self, obs_id, api_token=""):
        return {"results": [copy.deepcopy(self.observations[obs_id])]}

    def get_taxa_autocomplete(self, name, per_page=10):
        genus = name.split()[0]
        if {"var.", "f.", "subsp."} & set(name.split()):
            return {"results": []}  # as the real one answers
        return {"results": [t for t in TAXA if t["name"].startswith(genus)]}

    def get_current_user_v2(self, token):
        return self._v2({"id": 7, "login": LOGIN})

    def get_observation_v2(self, uuid, token):
        return self._v2(self._by_uuid(uuid))

    def create_identification_v2(self, token, uuid, taxon_id, body="", disagreement=None):
        obs = self._by_uuid(uuid)
        if self.gate is not None:
            self.gate.wait(10)
        if self.refuse_posts:
            raise INatAPIError("no", status_code=422, request_phase="unsafe_write", response_received=True)
        self.writes.append(("identify", obs["id"], taxon_id, disagreement))
        for other in obs["identifications"]:
            if other["user"]["login"] == LOGIN:
                other["current"] = False
        made = ident(LOGIN, next(t for t in TAXA if t["id"] == taxon_id), now(), body=body)
        obs["identifications"].append(made)
        if self.lose_answers:
            raise INatAPIError("lost", request_phase="unsafe_write", outcome_unknown=True)
        return self._v2({"id": made["id"], "uuid": made["uuid"]})

    def delete_identification_v2(self, token, identification_uuid):
        if self.fail_delete:
            raise INatAPIError("no", status_code=422, request_phase="unsafe_write", response_received=True)
        for obs in self.observations.values():
            for made in obs["identifications"]:
                if made["uuid"] == identification_uuid:
                    obs["identifications"].remove(made)
                    self.writes.append(("delete", obs["id"], made["taxon_id"]))
                    return self._v2()
        raise INatAPIError("gone", status_code=404, request_phase="unsafe_write", response_received=True)

    def withdraw_identification_v2(self, token, identification_uuid):
        for obs in self.observations.values():
            for made in obs["identifications"]:
                if made["uuid"] == identification_uuid:
                    made["current"] = False
                    self.writes.append(("withdraw", obs["id"], made["taxon_id"]))
        return self._v2()

    def mine(self, obs_id: int) -> list[tuple[str, bool]]:
        return [
            (i["taxon"]["name"], i["current"])
            for i in self.observations[obs_id]["identifications"]
            if i["user"]["login"] == LOGIN
        ]

    def download_image(self, url):
        raise FileNotFoundError(url)


class FakeVision:
    def __init__(self, answers: dict[int, dict], kept: dict[int, dict] | None = None) -> None:
        self.answers, self.kept = answers, kept or {}
        self.asked: list[int] = []

    def kept_answer(self, source, obs_id, token):
        return self.kept.get(obs_id)

    def identify(self, source, obs_id, token):
        self.asked.append(obs_id)
        answer = self.answers[obs_id]
        if isinstance(answer, Exception):
            raise answer
        return answer


class FakeGenBank:
    def __init__(self, **records: str) -> None:
        self.records, self.asked = records, []
        self.down = False

    def sequences(self, accessions, cancelled=lambda: False):
        if self.down:
            raise GenBankError("GenBank couldn't be read (503)")
        self.asked.append(list(accessions))
        return {a: self.records[a] for a in accessions if a in self.records}


def link_to_mo(obs: dict, mo_id: int) -> dict:
    obs["ofvs"].append({"name": "Mushroom Observer URL", "value": f"https://mushroomobserver.org/{mo_id}"})
    return obs


def link_to_inat(inat_id: int) -> list[dict]:
    return [{"id": 1, "url": f"https://www.inaturalist.org/observations/{inat_id}"}]


def mo_name(name_id: int, name: str, **extra) -> dict:
    return {"id": name_id, "name": name, "deprecated": False, **extra}


class FakeMO:
    def __init__(self, *observations: dict, names: list[dict] = ()) -> None:
        self.observations_by_id = {o["id"]: o for o in observations}
        self.name_records = list(names)
        self.writes: list[tuple] = []
        self.next_id = 900
        self.locked: set[int] = set()  # namings that MO won't delete
        self.drop_answer = False
        self.refuse: Exception | None = None
        self.down = False  # reads fail
        self.lost = False  # votes never arrive
        self.anonymous = False  # this account hides its votes
        self.reads = 0

    def sequences_page(self, page, cancelled, *, observer=""):
        rows = [
            {**s, "observation_id": o["id"], "created_at": "2026-02-01T00:00:00.000Z"}
            for o in self.observations_by_id.values()
            for s in o.get("sequences", [])
        ]
        return {"number_of_pages": 2, "results": rows[:1] if page == 1 else rows[1:]}

    def observations(self, ids, cancelled):
        if self.down:
            raise MOAPIError("observations", 503, "down")
        self.reads += 1
        return {"results": [copy.deepcopy(self.observations_by_id[i]) for i in ids if i in self.observations_by_id]}

    def observation(self, obs_id, cancelled, *, detail="high"):
        return self.observations([obs_id], cancelled)

    def namings_for(self, ids, cancelled):
        self.reads += 1
        return [
            {"id": n["id"], "created_at": n.get("_created", "2026-01-01T00:00:00.000Z")}
            for obs_id in ids
            for n in self.observations_by_id[obs_id].get("namings", [])
        ]

    def names_matching(self, name, cancelled):
        return [n for n in self.name_records if n["name"] == name]

    def _answer(self, *ids):
        if self.drop_answer:
            raise MOAPIError("namings", None, "lost", outcome_unknown=True)
        return {"results": list(ids)}

    def create_naming(self, key, obs_id, name_id, cancelled, *, vote, references):
        if self.refuse:
            raise self.refuse
        obs = self.observations_by_id[obs_id]
        self.next_id += 1
        self.writes.append(("propose", obs_id, name_id, vote, references))
        obs.setdefault("namings", []).append(
            {"id": self.next_id, "name": next(n for n in self.name_records if n["id"] == name_id),
             "owner": {"id": 7, "login_name": LOGIN}, "confidence": vote}
        )
        self._set_vote(obs, self.next_id, vote)
        return self._answer(self.next_id)

    def _set_vote(self, obs, naming_id, vote):
        def mine(v):
            return v["naming_id"] == naming_id and (v.get("mine") or (v["owner"] or {}).get("id") == 7)

        votes = [v for v in obs.get("votes", []) if not mine(v)]
        if vote:
            owner = None if self.anonymous else {"id": 7}
            votes.append({"naming_id": naming_id, "confidence": vote, "owner": owner, "mine": True})
        obs["votes"] = votes

    def vote_on_naming(self, key, naming_id, vote, cancelled):
        if self.lost:
            raise MOAPIError("namings", None, "lost", outcome_unknown=True)
        for obs in self.observations_by_id.values():
            if any(n["id"] == naming_id for n in obs.get("namings", [])):
                self.writes.append(("vote", obs["id"], naming_id, vote))
                self._set_vote(obs, naming_id, vote)
        return self._answer(naming_id)

    def delete_naming(self, key, naming_id, cancelled):
        if naming_id in self.locked:  # a refusal is only a notice at HTTP 200
            return {"results": [], "errors": [{"code": "API2::NamingLocked", "fatal": "false"}]}
        for obs in self.observations_by_id.values():
            obs["namings"] = [n for n in obs.get("namings", []) if n["id"] != naming_id]
            obs["votes"] = [v for v in obs.get("votes", []) if v["naming_id"] != naming_id]
        self.writes.append(("delete", naming_id))
        return self._answer()

    def download_image(self, url, cancelled=None):
        raise FileNotFoundError(url)


def mo_observation(obs_id: int, sequences: list[dict], **extra) -> dict:
    return {
        "id": obs_id,
        "date": "2026-10-01",
        "owner": {"id": 5, "login_name": "finder"},
        "consensus": {"id": 10, "name": "Amanita"},
        "namings": [],
        "votes": [],
        "primary_image": {"id": obs_id * 10, "original_url": f"https://mushroomobserver.org/images/orig/{obs_id * 10}.jpg"},
        "sequences": sequences,
        **extra,
    }
