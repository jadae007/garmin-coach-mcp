"""Thin wrapper over Garmin's official Personal API client, tuned for serverless.

* The Personal API key comes only from the GARMIN_PERSONAL_API_KEY env var.
* Bearer tokens (24 h, no refresh token) are cached in memory and in /tmp so a
  warm or recently-used instance does not exchange the key on every call.
* Activity files are cached in memory (small LRU) and /tmp by activity id.
"""

from __future__ import annotations

import os
import tempfile
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from garmin_personal_api.auth import PersonalApiAuthenticator
from garmin_personal_api.client import GarminPersonalApiClient
from garmin_personal_api.errors import GarminPersonalApiError, HttpError

from .fit_parse import ParsedActivity, parse_activity

KEY_ENV = "GARMIN_PERSONAL_API_KEY"
_TMP = Path(os.environ.get("GARMIN_CACHE_DIR", tempfile.gettempdir())) / "garmin-coach-mcp"


class GarminConfigError(Exception):
    """Server is missing configuration (e.g. the API key)."""


class GarminService:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._client: GarminPersonalApiClient | None = None
        self._token_expires_at = 0.0
        self._parsed: OrderedDict[int, ParsedActivity] = OrderedDict()

    # -- auth -----------------------------------------------------------------
    def _api_key(self) -> str:
        key = os.environ.get(KEY_ENV, "").strip()
        if not key:
            raise GarminConfigError(
                f"{KEY_ENV} is not set on the server. Create a Personal API key in "
                "Garmin Connect (Settings → Personal API Key) and add it as an "
                "environment variable in Vercel."
            )
        return key

    def _get_client(self, force_refresh: bool = False) -> GarminPersonalApiClient:
        import time

        with self._lock:
            if (
                self._client is not None
                and not force_refresh
                and self._token_expires_at - time.time() > 3600
            ):
                return self._client
            _TMP.mkdir(parents=True, exist_ok=True, mode=0o700)
            auth = PersonalApiAuthenticator(bearer_token_cache_file=_TMP / "bearer.json")
            try:
                token = auth.obtain_token(self._api_key(), force_refresh=force_refresh)
            finally:
                auth.close()
            if self._client is None:
                self._client = GarminPersonalApiClient(token.access_token)
            else:
                self._client.update_bearer_token(token.access_token)
            self._token_expires_at = token.expires_at
            return self._client

    def call(self, fn_name: str, *args: Any, **kwargs: Any) -> Any:
        """Call a client method, retrying once with a fresh token on 401."""
        client = self._get_client()
        try:
            return getattr(client, fn_name)(*args, **kwargs)
        except HttpError as exc:
            if exc.status_code != 401:
                raise
            client = self._get_client(force_refresh=True)
            return getattr(client, fn_name)(*args, **kwargs)

    # -- activities -------------------------------------------------------------
    def activity_file(self, activity_id: int) -> bytes:
        path = _TMP / "files" / f"{int(activity_id)}.zip"
        if path.exists() and path.stat().st_size > 0:
            return path.read_bytes()
        content: bytes = self.call("download_activity", activity_id)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(content)
        tmp.replace(path)
        return content

    def parsed_activity(self, activity_id: int) -> ParsedActivity:
        activity_id = int(activity_id)
        with self._lock:
            if activity_id in self._parsed:
                self._parsed.move_to_end(activity_id)
                return self._parsed[activity_id]
        parsed = parse_activity(self.activity_file(activity_id))
        with self._lock:
            self._parsed[activity_id] = parsed
            while len(self._parsed) > 8:
                self._parsed.popitem(last=False)
        return parsed



__all__ = [
    "GarminService",
    "GarminConfigError",
    "GarminPersonalApiError",
    "HttpError",
]
