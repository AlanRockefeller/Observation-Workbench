"""Synchronous MycoMap Vision API client for background workers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

BASE_URL = "https://vision.mycomap.org/api/v1"
DEFAULT_TIMEOUT = httpx.Timeout(120.0, connect=15.0)
MO_TIMEOUT = httpx.Timeout(240.0, connect=15.0)


@dataclass(frozen=True)
class MycomapVisionError(RuntimeError):
    """A credential-free, UI-safe Vision request failure."""

    message: str
    status_code: int | None = None
    code: str = ""
    retry_after_seconds: int | None = None

    def __str__(self) -> str:
        return self.message


class MycomapVisionClient:
    """Small API boundary; methods are intended to run in ``QRunnable``s."""

    def __init__(
        self, base_url: str = BASE_URL, *, timeout: httpx.Timeout = DEFAULT_TIMEOUT
    ) -> None:
        self._base_url = base_url
        self._timeout = timeout

    def identify_inat(
        self,
        observation_id: int,
        token: str,
        *,
        top_k: int = 5,
        rerun: bool = False,
    ) -> dict[str, Any]:
        return self.identify("inat", observation_id, token, top_k=top_k, rerun=rerun)

    def identify(
        self,
        source: str,
        observation_id: int,
        token: str,
        *,
        top_k: int = 5,
        rerun: bool = False,
    ) -> dict[str, Any]:
        """Identify an iNaturalist (``inat``) or Mushroom Observer (``mo``) observation."""
        payload: dict[str, Any] = {"top_k": max(1, min(10, int(top_k)))}
        if rerun:
            payload["rerun"] = True
        path = f"identify/{_source(source)}/{_positive_id(observation_id)}"
        return self._request(
            "POST",
            path,
            token,
            json=payload,
            # Vision reads MO photos 5 seconds apart, and up to 10 of them.
            timeout=MO_TIMEOUT if source == "mo" else self._timeout,
        )

    def kept_answer(
        self, source: str, observation_id: int, token: str
    ) -> dict[str, Any] | None:
        """The answer Vision already holds, which costs no allowance, or None."""
        path = f"answers/{_source(source)}/{_positive_id(observation_id)}"
        try:
            return self._request("GET", path, token, timeout=self._timeout)
        except MycomapVisionError as exc:
            if exc.status_code == 404:
                return None
            raise

    def _request(
        self, method: str, path: str, token: str, *, json=None, timeout
    ) -> dict[str, Any]:
        credential = str(token or "").strip()
        if not credential:
            raise MycomapVisionError("No MycoMap Vision token is configured.")
        try:
            response = httpx.request(
                method,
                f"{self._base_url}/{path}",
                headers={
                    "Authorization": f"Bearer {credential}",
                    "Accept": "application/json",
                },
                json=json,
                timeout=timeout,
            )
        except (httpx.ReadTimeout, httpx.WriteTimeout, httpx.PoolTimeout) as exc:
            raise MycomapVisionError(
                "MycoMap Vision did not answer before the request timed out."
            ) from exc
        except httpx.HTTPError as exc:
            raise MycomapVisionError(
                "MycoMap Vision could not be reached. Check the network and try again.",
                code="unreachable",
            ) from exc

        if not response.is_success:
            raise _response_error(response)
        try:
            result = response.json()
        except ValueError as exc:
            raise MycomapVisionError(
                "MycoMap Vision returned an unreadable response.",
                status_code=response.status_code,
            ) from exc
        if not isinstance(result, dict):
            raise MycomapVisionError(
                "MycoMap Vision returned an unexpected response.",
                status_code=response.status_code,
            )
        return result


def _source(source: str) -> str:
    if source not in {"inat", "mo"}:
        raise ValueError(f"Unknown observation source: {source}")
    return source


def _positive_id(observation_id: int) -> int:
    value = int(observation_id)
    if value <= 0:
        raise ValueError("A positive observation ID is required")
    return value


def _response_error(response: httpx.Response) -> MycomapVisionError:
    code = ""
    detail = ""
    retry_after: int | None = None
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        code = str(body.get("code") or "").strip()
        detail = str(body.get("detail") or "").strip()
        try:
            retry_after = int(body.get("retry_after_seconds"))
        except (TypeError, ValueError):
            retry_after = None
    if retry_after is None:
        try:
            retry_after = int(response.headers.get("Retry-After", ""))
        except (TypeError, ValueError):
            retry_after = None

    if response.status_code == 403 and code == "key_inactive":
        message = (
            "This MycoMap Vision token is pending approval, disabled, or revoked."
        )
    elif response.status_code == 401:
        message = "MycoMap Vision rejected the saved token."
    elif response.status_code == 429 and code == "quota_exceeded":
        message = "The MycoMap Vision monthly identification allowance is used up."
    elif response.status_code in {429, 503}:
        message = detail or "MycoMap Vision is busy. Try again later."
    elif response.status_code == 404 and code == "observation_not_found":
        message = "MycoMap Vision could not find this observation."
    elif response.status_code == 422 and code == "no_usable_photos":
        message = "This observation has no photos MycoMap Vision can use."
    else:
        message = detail or (
            f"MycoMap Vision refused the request (HTTP {response.status_code})."
        )
    if retry_after is not None and retry_after > 0:
        message = f"{message} Try again in about {retry_after} seconds."
    return MycomapVisionError(
        message,
        status_code=response.status_code,
        code=code,
        retry_after_seconds=retry_after,
    )
