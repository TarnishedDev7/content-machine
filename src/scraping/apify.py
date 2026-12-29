"""Running an Apify actor and reading its results, with the standard library only.

The token comes from the APIFY_TOKEN environment variable or the project's .env file, never from
config.yaml. Apify's free plan gives $5 of credit a month and stops there, so a run can't bill more.

API reference: https://docs.apify.com/api/v2 (start a run, get a run, get dataset items).
"""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

API = "https://api.apify.com/v2"
TOKEN_NAME = "APIFY_TOKEN"
TERMINAL = frozenset({"SUCCEEDED", "FAILED", "TIMED-OUT", "ABORTED"})
_PAGE = 1000  # dataset items per request
_WAIT_SECONDS = 60  # the most Apify holds a "get run" request open (waitForFinish)
_RETRIES = 3

Opener = Callable[[urllib.request.Request, float], bytes]


class ApifyError(RuntimeError):
    """Apify refused a request, couldn't be reached, or the run didn't succeed."""


def run_id_from(text: str) -> str | None:
    """A run id from a console link (.../runs/<id>, .../view/runs/<id>) or the bare id."""
    text = text.strip()
    match = re.search(r"/runs/([A-Za-z0-9]{10,})", text)
    if match:
        return match.group(1)
    return text if re.fullmatch(r"[A-Za-z0-9]{10,}", text) else None


def load_token(root: Path) -> str | None:
    """APIFY_TOKEN from the environment, else from `root`/.env: an `APIFY_TOKEN=...` line, or a
    line holding only the token (Apify's tokens start with apify_api_)."""
    token = os.environ.get(TOKEN_NAME, "").strip()
    if token:
        return token
    env = root / ".env"
    if not env.is_file():
        return None
    bare: str | None = None
    for line in env.read_text(encoding="utf-8-sig").splitlines():
        key, sep, value = line.strip().removeprefix("export ").partition("=")
        if sep and key.strip() == TOKEN_NAME:
            value = value.strip().strip('"').strip("'").strip()
            return value or None
        if not sep and key.strip().strip('"').strip("'").startswith("apify_api_"):
            bare = bare or key.strip().strip('"').strip("'")
    return bare


def _urlopen(request: urllib.request.Request, timeout: float) -> bytes:
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (https only)
        return response.read()


class ApifyClient:
    """The three calls a scrape needs: start a run, wait for it, read its dataset."""

    def __init__(
        self,
        token: str,
        opener: Opener | None = None,
        sleep: Callable[[float], None] = time.sleep,
        timeout: float = _WAIT_SECONDS + 30,
    ) -> None:
        self._token = token
        self._open = opener or _urlopen
        self._sleep = sleep
        self._timeout = timeout

    def _call(self, method: str, path: str, params: dict[str, Any] | None = None, body: Any = None) -> Any:
        url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
        data = None if body is None else json.dumps(body).encode("utf-8")
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        for attempt in range(_RETRIES):
            request = urllib.request.Request(url, data=data, method=method, headers=headers)
            try:
                raw = self._open(request, self._timeout)
            except urllib.error.HTTPError as exc:
                retry = exc.code == 429 or exc.code >= 500
                if retry and method == "GET" and attempt + 1 < _RETRIES:
                    self._sleep(2**attempt)
                    continue
                raise ApifyError(_http_message(exc)) from exc
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                if method == "GET" and attempt + 1 < _RETRIES:
                    self._sleep(2**attempt)
                    continue
                reason = getattr(exc, "reason", exc)
                raise ApifyError(f"couldn't reach Apify: {reason}") from exc
            try:
                return json.loads(raw.decode("utf-8")) if raw else None
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise ApifyError(f"Apify sent something that isn't JSON from {path}") from exc
        raise ApifyError(f"Apify kept failing on {path}")  # pragma: no cover (the loop returns or raises)

    def start(self, actor: str, run_input: dict[str, Any], max_charge_usd: float | None = None) -> dict[str, Any]:
        """Start a run of `actor` ("username/name") and return the run. A pay-per-result actor
        stops once it has charged `max_charge_usd`."""
        params = {"maxTotalChargeUsd": f"{max_charge_usd:.2f}"} if max_charge_usd else None
        return self._call("POST", f"/acts/{actor.replace('/', '~')}/runs", params=params, body=run_input)["data"]

    def wait(self, run_id: str, max_seconds: float = 1800, on_wait: Callable[[dict[str, Any]], None] | None = None) -> dict[str, Any]:
        """The run once it has finished (Apify holds each request open up to a minute)."""
        waited = 0.0
        while True:
            run = self._call("GET", f"/actor-runs/{run_id}", params={"waitForFinish": _WAIT_SECONDS})["data"]
            if run.get("status") in TERMINAL:
                return run
            if on_wait is not None:
                on_wait(run)
            waited += _WAIT_SECONDS
            if waited >= max_seconds:
                raise ApifyError(
                    f"run {run_id} is still {run.get('status')} after {max_seconds / 60:g} minutes; "
                    "see it in the Apify console (Runs)"
                )

    def get_run(self, run_id: str) -> dict[str, Any]:
        return self._call("GET", f"/actor-runs/{run_id}")["data"]

    def run_input(self, run: dict[str, Any]) -> dict[str, Any] | None:
        """The input a run was started with (its key-value store's INPUT record), if readable."""
        store = run.get("defaultKeyValueStoreId")
        if not store:
            return None
        try:
            data = self._call("GET", f"/key-value-stores/{store}/records/INPUT")
        except ApifyError:
            return None
        return data if isinstance(data, dict) else None

    def items(self, dataset_id: str) -> list[dict[str, Any]]:
        """Every item in a dataset, a page at a time."""
        items: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self._call(
                "GET",
                f"/datasets/{dataset_id}/items",
                params={"format": "json", "clean": "true", "offset": offset, "limit": _PAGE},
            )
            if not isinstance(page, list):
                raise ApifyError(f"dataset {dataset_id} didn't come back as a list of items")
            items.extend(item for item in page if isinstance(item, dict))
            if len(page) < _PAGE:
                return items
            offset += _PAGE

    def run(
        self,
        actor: str,
        run_input: dict[str, Any],
        on_wait: Callable[[dict[str, Any]], None] | None = None,
        max_charge_usd: float | None = None,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Start `actor`, wait for it and return the finished run and its items."""
        run = self.wait(self.start(actor, run_input, max_charge_usd)["id"], on_wait=on_wait)
        if run.get("status") != "SUCCEEDED":
            detail = run.get("statusMessage") or "no message"
            raise ApifyError(f"the run ended {run.get('status')}: {detail}")
        return run, self.items(run["defaultDatasetId"])


def _http_message(exc: urllib.error.HTTPError) -> str:
    """Apify's own error message when it sent one ({"error": {"type", "message"}})."""
    try:
        error = json.loads(exc.read().decode("utf-8")).get("error") or {}
    except Exception:  # noqa: BLE001 (any unreadable body falls back to the status)
        error = {}
    message = error.get("message") or exc.reason
    if exc.code == 401:
        return f"Apify refused the token (401: {message}). Check {TOKEN_NAME} in .env."
    if exc.code == 402:
        return f"Apify says the account is out of credit (402: {message}). The free plan resets monthly."
    return f"Apify said {exc.code}: {message}"
