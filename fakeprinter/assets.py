"""Image acquisition: content-addressed cache, defensive validation, bounded prefetch.

"Must contain the contents of the nested images" means the URLs have to be fetched, not just
recorded, which makes the 2,000,000-slice requirement a network problem: ~7 GB of assets and,
at 20 req/s, ~27 hours. The assumption here is that assets are pre-staged locally at real
scale, and that this module's job is to make that cheap:

  * content-addressed cache - a URL is downloaded once, ever, across runs. This dataset has
    295 unique URLs so the dedup wins nothing today, but it costs nothing either.
  * bounded look-ahead - handing 2,000,000 futures to a ThreadPoolExecutor queues 2,000,000
    work items in RAM.
  * no retry on 404 - at 2M layers with a 1% bad-URL rate, retrying turns 20,000 wasted
    requests into 60,000.
"""

from __future__ import annotations

import hashlib
import os
import socket
import ssl
import threading
import time
import urllib.error
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Iterator

from .models import SEVERITY_ERROR, SEVERITY_WARN, SOURCE_RUNTIME, Finding, LayerRecord
from .net import open_url

# Validate what arrived, not what was promised: Google Drive answers an unshared or missing
# file with HTTP 200 and an HTML interstitial, so trusting the status code writes a 1.6 KB web
# page to disk as <layer>.png and calls it a success.
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_OTHER_IMAGE_MAGIC = (
    (b"\xff\xd8\xff", "JPEG"),
    (b"GIF87a", "GIF"),
    (b"GIF89a", "GIF"),
    (b"BM", "BMP"),
    (b"RIFF", "WEBP"),
)


@dataclass(slots=True)
class FetchResult:
    """Outcome of trying to obtain one image."""

    data: bytes | None = None
    cached: bool = False
    attempted: bool = False
    finding: Finding | None = None
    media_type: str = ""

    @property
    def ok(self) -> bool:
        return self.data is not None


class ImageFetcher:
    """Fetches layer images, caching by URL digest.

    Thread-safe without locking: workers write a unique temp path then os.replace, so two
    threads racing on the same URL produce identical bytes at one destination and the last
    rename wins harmlessly.
    """

    def __init__(
        self,
        cache_dir: Path | None,
        *,
        enabled: bool = True,
        timeout: float = 15.0,
        retries: int = 2,
        max_bytes: int = 32 * 1024 * 1024,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        self.cache_dir = cache_dir
        self.enabled = enabled
        self.timeout = timeout
        self.retries = retries
        self.ssl_context = ssl_context
        # Ceiling on any single asset: one mistaken URL pointing at a multi-gigabyte file
        # should not exhaust a 1 GB board.
        self.max_bytes = max_bytes
        self._cache_root = str(cache_dir) if cache_dir is not None else None
        # Only 256 two-char prefixes exist, so this turns one makedirs per fetch into 256
        # for the whole print.
        self._prepared_dirs: set[str] = set()
        if self.enabled and self.cache_dir is not None:
            self.cache_dir.mkdir(parents=True, exist_ok=True)

    def cache_path(self, url: str) -> str | None:
        """Two-level fan-out on the digest, for the same reason layers are sharded.

        Returns str rather than Path to avoid the intern leak described in writer.py. None
        means caching is off: a dry run fetches to memory so it can still discover unreachable
        assets without writing anything.
        """
        if self._cache_root is None:
            return None
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return os.path.join(self._cache_root, digest[:2], f"{digest[2:]}.bin")

    def fetch(self, record: LayerRecord) -> FetchResult:
        url = record.image_url
        if not self.enabled:
            return FetchResult(attempted=False)
        if not url:
            return FetchResult(attempted=False)  # already reported by the validator

        path = self.cache_path(url)
        if path is not None and os.path.isfile(path):
            try:
                with open(path, "rb") as handle:
                    return self._accept(record, handle.read(), cached=True)
            except OSError:
                pass  # unreadable cache entry: fall through and re-fetch

        last_error: str = ""
        for attempt in range(self.retries + 1):
            try:
                data = self._download(url)
            except urllib.error.HTTPError as exc:
                last_error = f"HTTP {exc.code} {exc.reason}"
                # 4xx describes the resource, not the network; only 429 is worth waiting out.
                if 400 <= exc.code < 500 and exc.code != 429:
                    break
            except (urllib.error.URLError, socket.timeout, TimeoutError) as exc:
                last_error = f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}"
            except OSError as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if path is not None:
                    self._store(path, data)
                return self._accept(record, data, cached=False)

            if attempt < self.retries:
                time.sleep(0.25 * (2**attempt))  # exponential backoff

        return FetchResult(
            attempted=True,
            finding=Finding(
                code="IMAGE_FETCH_FAILED",
                severity=SEVERITY_ERROR,
                source=SOURCE_RUNTIME,
                message=f"{record.label}: could not fetch {url} ({last_error})",
            ),
        )

    # -- internals -----------------------------------------------------------------------

    def _download(self, url: str) -> bytes:
        with open_url(url, timeout=self.timeout, context=self.ssl_context) as response:
            # One byte past the ceiling: detects an oversized asset without materialising it.
            data = response.read(self.max_bytes + 1)
        if len(data) > self.max_bytes:
            raise OSError(f"asset exceeds the {self.max_bytes} byte limit")
        return data

    def _store(self, path: str, data: bytes) -> None:
        directory, name = os.path.split(path)
        if directory not in self._prepared_dirs:
            os.makedirs(directory, exist_ok=True)
            self._prepared_dirs.add(directory)
        # Unique temp name per writer; the rename is atomic, so no reader sees a partial entry.
        temp = os.path.join(directory, f".{name}.{os.getpid()}.{threading.get_ident()}.tmp")
        with open(temp, "wb") as handle:
            handle.write(data)
        os.replace(temp, path)

    def _accept(self, record: LayerRecord, data: bytes, *, cached: bool) -> FetchResult:
        """Decide whether the bytes we got are actually an image."""
        if data.startswith(_PNG_MAGIC):
            return FetchResult(data=data, cached=cached, attempted=True, media_type="PNG")

        for magic, name in _OTHER_IMAGE_MAGIC:
            if data.startswith(magic):
                return FetchResult(
                    data=data,
                    cached=cached,
                    attempted=True,
                    media_type=name,
                    finding=Finding(
                        code="IMAGE_FORMAT_UNEXPECTED",
                        severity=SEVERITY_WARN,
                        source=SOURCE_RUNTIME,
                        message=f"{record.label}: expected PNG, received {name}; stored anyway",
                    ),
                )

        preview = data[:64].decode("utf-8", "replace").replace("\n", " ")
        return FetchResult(
            attempted=True,
            finding=Finding(
                code="IMAGE_NOT_AN_IMAGE",
                severity=SEVERITY_ERROR,
                source=SOURCE_RUNTIME,
                message=(
                    f"{record.label}: response was not image data "
                    f"({len(data)} bytes starting {preview!r})"
                ),
            ),
        )


def iter_with_images(
    records: Iterable[LayerRecord],
    fetcher: ImageFetcher,
    *,
    workers: int = 4,
    window: int = 32,
) -> Iterator[tuple[LayerRecord, FetchResult]]:
    """Yield (record, image) pairs in strict file order, fetching ahead within a fixed window.

    Order matters: a printer that emits layer 8 before layer 5 because layer 5's image was slow
    is not a printer. The window bounds memory - at most `window` records and payloads are
    alive whether the print is 295 layers or 2,000,000.
    """
    source = iter(records)

    if not fetcher.enabled or window <= 1 or workers <= 1:
        # Sequential path, also used by --no-images where fetch() is a no-op.
        for record in source:
            yield record, fetcher.fetch(record)
        return

    pending: deque[tuple[LayerRecord, Future[FetchResult]]] = deque()
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="fp-fetch")

    def top_up() -> None:
        while len(pending) < window:
            try:
                record = next(source)
            except StopIteration:
                return
            pending.append((record, pool.submit(fetcher.fetch, record)))

    try:
        top_up()
        while pending:
            record, future = pending.popleft()
            yield record, future.result()
            top_up()
    finally:
        # The consumer can abandon this mid-print when the operator ends the job. Cancel what
        # has not started and do not block on what has.
        for _, future in pending:
            future.cancel()
        pool.shutdown(wait=False, cancel_futures=True)
