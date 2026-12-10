"""The output filesystem.

The brief leaves the layout up to us but sets two hard constraints: it must contain all data
from the dataset including image contents, and it must cope with 2,000,000 slices. Those pull
in opposite directions, and the layout below is where they are reconciled.

    out/<print name>/
      print.json        run configuration, written before the first layer
      manifest.jsonl    one line per printed layer, appended, flushed
      errors.log        human-readable findings, in print order
      summary.json      final statistics, written at the end
      layers/
        000000/000001.json + 000001.png     <- shard = layer_number // 1000
        000000/000002.json + 000002.png
        000001/001000.json + 001000.png

Sharding: 2,000,000 entries in one directory degrades ext4 lookups and makes readdir a
minutes-long operation. 1000 per shard caps any directory at 2000 files.

JSONL manifest rather than a JSON array: an array cannot be appended without holding the whole
document. One line per layer keeps writer memory flat, stays valid at every instant so a print
killed by a power cut leaves a readable record, and is the natural basis for a future --resume.

Layers are named by number rather than the dataset's file_name: `layer_200000.png` is
untrusted CSV input, so using it as a path invites collisions and traversal. The number is
unique, sorts correctly, and maps to its shard arithmetically. The original name is preserved
inside the layer JSON.

Duplicate layer numbers: the validator flags a repeated number as LAYER_SEQUENCE_BROKEN, but in
automatic mode (or after "ignore") the layer is still printed, and naming it by number alone
would silently overwrite the earlier layer - the summary would count N layers while N-1 exist
on disk. The writer therefore never replaces a layer it wrote in this print: a repeat is stored
as `000002_dup1.json`, `000002_dup2.json`, ... The check is a stat() on the target, so it costs
no memory and also catches non-adjacent repeats (1, 2, 1) that the 8-byte sequence check sees
only as "did not increase". Leftover layers from an earlier print under the same name are
cleared in open(), so they cannot be mistaken for duplicates.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from .assets import FetchResult
from .models import LayerRecord

SHARD_SIZE = 1000

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_name(name: str) -> str:
    """Turn an arbitrary print name into one safe path component.

    It is user input that becomes a directory: "../../etc" must not escape the output root,
    and a name of pure punctuation must still produce something openable.
    """
    cleaned = _UNSAFE.sub("_", name.strip()).strip("._")
    return cleaned or "unnamed_print"


class PrintWriter:
    """Materializes layers to disk. One instance per print: open() -> write_layer()* -> close().

    close() takes the finished summary, so the caller owns the lifecycle in its own try/finally
    rather than a context manager - the summary does not exist until the last layer is done.
    """

    def __init__(
        self,
        out_root: Path,
        print_name: str,
        *,
        shard_size: int = SHARD_SIZE,
        dry_run: bool = False,
    ) -> None:
        self.print_name = print_name
        self.root = Path(out_root).expanduser() / sanitize_name(print_name)
        self.layers_dir = self.root / "layers"
        self.shard_size = shard_size
        # Dry run: read, validate and summarise the whole dataset, write nothing. An operator
        # can check a 2,000,000-slice job for defects before committing the machine to it,
        # and it is also how the streaming claim in NOTES.md is measured - the read path runs
        # at full length with the filesystem taken out of the picture.
        self.dry_run = dry_run
        self.bytes_written = 0
        self._manifest: TextIO | None = None
        self._errors: TextIO | None = None
        # Per-layer paths are plain strings from here down, never pathlib.Path. pathlib interns
        # every component it parses (CPython 3.12 pathlib.py:404) and interned strings are
        # never freed, so one Path per layer leaks ~84 bytes permanently: measured at 300,310
        # retained blocks after 300,000 layers, and 189.7 MB peak on a 2,000,000-layer print
        # against 24 MB after this change. os.path.join on str does no interning.
        self._layers_dir = str(self.layers_dir)
        # Layers arrive in order, so caching the last shard turns 2,000,000 mkdir calls
        # into 2,000.
        self._last_shard: str | None = None

    # -- lifecycle -----------------------------------------------------------------------

    def open(self, run_metadata: dict[str, Any]) -> None:
        if self.dry_run:
            return
        # Re-running a print name replaces its manifest, so stale layer files from the previous
        # run must go too; otherwise the tree no longer matches the manifest and every layer
        # would look like a duplicate of itself.
        if self.layers_dir.exists():
            shutil.rmtree(self.layers_dir)
        self.layers_dir.mkdir(parents=True, exist_ok=True)
        self._write_json(self.root / "print.json", run_metadata)
        # Line-buffered, so an interrupted print leaves an accurate manifest rather than a
        # truncated buffer.
        self._manifest = (self.root / "manifest.jsonl").open("w", encoding="utf-8", buffering=1)
        self._errors = (self.root / "errors.log").open("w", encoding="utf-8", buffering=1)

    def close(self, summary: dict[str, Any]) -> None:
        if self.dry_run:
            return
        self._write_json(self.root / "summary.json", summary)
        for handle in (self._manifest, self._errors):
            if handle is not None:
                handle.close()
        self._manifest = self._errors = None

    # -- per-layer work ------------------------------------------------------------------

    def write_layer(self, record: LayerRecord, image: FetchResult) -> int:
        """Write one layer's metadata and image. Returns bytes written."""
        if self.dry_run:
            return 0
        shard = self._shard_for(record)
        stem = self._unique_stem(shard, self._stem_for(record))

        image_meta: dict[str, Any] | None = None
        written = 0

        if image.ok and image.data is not None:
            image_name = f"{stem}.png"
            written += self._write_atomic(os.path.join(shard, image_name), image.data)
            image_meta = {
                "status": "stored",
                "stored_as": image_name,
                "original_file_name": record.file_name,
                "source_url": record.image_url,
                "bytes": len(image.data),
                "media_type": image.media_type,
                "from_cache": image.cached,
            }
        elif record.image_url:
            # Record why there are no bytes rather than omitting the key: "the fetch failed"
            # (print incomplete) must be distinguishable from "we never tried" (--no-images).
            image_meta = {
                "status": "unavailable" if image.attempted else "not_fetched",
                "stored_as": None,
                "original_file_name": record.file_name,
                "source_url": record.image_url,
                "bytes": 0,
                "media_type": "",
                "from_cache": False,
            }

        payload = json.dumps(record.as_dict(image_meta), ensure_ascii=False, indent=2)
        written += self._write_atomic(os.path.join(shard, f"{stem}.json"), payload.encode("utf-8"))

        self._append_manifest(record, image_meta, stem)
        self._append_errors(record)

        self.bytes_written += written
        return written

    def _append_manifest(
        self, record: LayerRecord, image_meta: dict[str, Any] | None, stem: str
    ) -> None:
        if self._manifest is None:
            return
        # Compact: machine-read, and at 2M lines every byte of indentation is 2 MB of disk.
        entry = {
            "n": record.layer_number,
            "row": record.row_number,
            "file": stem,
            "h_um": record.height_um,
            "t_s": record.layer_time_sec,
            "err": record.declared_error,
            "img": (image_meta or {}).get("stored_as"),
            "find": [f.code for f in record.findings],
        }
        self._manifest.write(json.dumps(entry, separators=(",", ":")) + "\n")

    def _append_errors(self, record: LayerRecord) -> None:
        if self._errors is None or not record.findings:
            return
        stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
        for finding in record.findings:
            self._errors.write(f"{stamp} {record.label:>14} {finding}\n")

    # -- path helpers --------------------------------------------------------------------

    def _shard_for(self, record: LayerRecord) -> str:
        index = (record.layer_number if record.layer_number is not None else record.row_number)
        shard = os.path.join(self._layers_dir, f"{index // self.shard_size:06d}")
        if shard != self._last_shard:
            os.makedirs(shard, exist_ok=True)
            self._last_shard = shard
        return shard

    def _stem_for(self, record: LayerRecord) -> str:
        if record.layer_number is not None:
            return f"{record.layer_number:06d}"
        # Layer Number was unusable; fall back to file position so the layer is still written
        # rather than dropped, and prefix it so it cannot collide with a real layer number.
        return f"row_{record.row_number:06d}"

    @staticmethod
    def _unique_stem(shard: str, stem: str) -> str:
        """Return `stem`, or `stem_dupN` if a layer with that name was already written.

        The .json is the marker because every printed layer gets one, image or not.
        """
        if not os.path.exists(os.path.join(shard, f"{stem}.json")):
            return stem
        n = 1
        while os.path.exists(os.path.join(shard, f"{stem}_dup{n}.json")):
            n += 1
        return f"{stem}_dup{n}"

    def _write_atomic(self, path: str, data: bytes) -> int:
        """Write to a temp file and rename.

        POSIX rename is atomic, so a power loss mid-write leaves the previous state rather
        than a corrupt file. Worth the extra syscall on a machine that can be switched off
        at any moment.
        """
        directory, name = os.path.split(path)
        temp = os.path.join(directory, f".{name}.{os.getpid()}.tmp")
        with open(temp, "wb") as handle:
            handle.write(data)
        os.replace(temp, path)
        return len(data)

    @staticmethod
    def _write_json(path: Path, payload: dict[str, Any]) -> None:
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
