"""The print engine: wires reader -> validator -> fetcher -> writer and drives the mode loop.

Separate from __main__.py so a test can exercise a whole print with a stub fetcher and a
StringIO console, without touching argv or the network.
"""

from __future__ import annotations

import platform
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import IO, Iterator

from . import __version__
from .assets import FetchResult, ImageFetcher, iter_with_images
from .console import Action, ProgressReporter, SupervisedConsole
from .models import LayerRecord
from .net import build_ssl_context
from .reader import iter_layers, open_source, read_header
from .summary import RunStats, render_report
from .validate import Validator
from .writer import PrintWriter

MODE_SUPERVISED = "supervised"
MODE_AUTOMATIC = "automatic"

# Enough look-ahead to make the return key feel instant, not enough to waste many downloads
# if the operator ends the print.
SUPERVISED_WINDOW = 4


@dataclass(slots=True)
class PrintConfig:
    print_name: str
    output_dir: Path
    mode: str
    csv_source: str
    fetch_images: bool = True
    workers: int = 4
    prefetch: int = 32
    timeout: float = 15.0
    retries: int = 2
    limit: int | None = None
    cache_dir: Path | None = None
    quiet: bool = False
    shard_size: int = 1000
    ca_bundle: str | None = None
    dry_run: bool = False
    fetcher: ImageFetcher | None = field(default=None, repr=False)  # test injection point


def run_print(
    config: PrintConfig,
    *,
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
) -> RunStats:
    """Execute one FakePrint end to end and return its statistics.

    Never raises for data problems - a bad row is a finding. Only an unusable source (missing
    file, unreadable header) propagates, since there is no print to run in that case.
    """
    out = stdout if stdout is not None else sys.stdout

    stats = RunStats(
        print_name=config.print_name,
        mode=config.mode,
        csv_source=config.csv_source,
        output_dir=str(Path(config.output_dir).expanduser().resolve()),
        started_at=time.monotonic(),
        started_iso=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )

    writer = PrintWriter(
        config.output_dir,
        config.print_name,
        shard_size=config.shard_size,
        dry_run=config.dry_run,
    )
    stats.output_dir = str(writer.root) + (" (dry run - nothing written)" if config.dry_run else "")

    # Built once and shared by the dataset read and every fetch thread; per-request would
    # re-parse the CA bundle thousands of times.
    needs_tls = config.csv_source.startswith("https://") or config.fetch_images
    ssl_context = build_ssl_context(config.ca_bundle) if needs_tls else None

    # A dry run writes nothing, so no cache - unless the operator named one explicitly, in
    # which case warming it before the real print is a fair reason.
    default_cache = None if config.dry_run else writer.root / ".cache"

    fetcher = config.fetcher or ImageFetcher(
        config.cache_dir or default_cache,
        enabled=config.fetch_images,
        timeout=config.timeout,
        retries=config.retries,
        ssl_context=ssl_context,
    )

    supervised = config.mode == MODE_SUPERVISED
    console = SupervisedConsole(stdin=stdin, stdout=out) if supervised else None
    progress = ProgressReporter(out, quiet=config.quiet or supervised)

    with open_source(config.csv_source, ssl_context=ssl_context) as stream:
        header = read_header(stream)
        records = _validated(iter_layers(stream, header), config.limit)

        window = SUPERVISED_WINDOW if supervised else config.prefetch
        pairs = iter_with_images(records, fetcher, workers=config.workers, window=window)

        writer.open(_run_metadata(config, header, stats))
        try:
            _print_loop(config, stats, writer, pairs, console, progress, supervised)
        except KeyboardInterrupt:
            # Everything printed so far is already durable; all that is left is to record why
            # the run stopped.
            stats.ended_early = True
            stats.end_reason = "interrupted (ctrl-c)"
            out.write("\n  interrupted - finalising the print record...\n")
        finally:
            # Explicit close rather than leaving it to garbage collection: runs the pipeline's
            # finally now, cancelling queued fetches before the source stream closes under it.
            pairs.close()
            progress.finish()
            stats.ended_at = time.monotonic()
            stats.bytes_written = writer.bytes_written
            writer.close(stats.as_dict())

    return stats


def _print_loop(
    config: PrintConfig,
    stats: RunStats,
    writer: PrintWriter,
    pairs: Iterator[tuple[LayerRecord, FetchResult]],
    console: SupervisedConsole | None,
    progress: ProgressReporter,
    supervised: bool,
) -> None:
    if console is not None:
        hint = f"up to {config.limit} layers" if config.limit else "press return per layer"
        console.banner(config.print_name, hint)

    for record, image in pairs:
        if image.finding is not None:
            record.add(image.finding)
        stats.note_image(ok=image.ok, cached=image.cached, attempted=image.attempted)

        if supervised and console is not None:
            action = console.wait_for_layer(record)
            if action is Action.END:
                stats.ended_early = True
                stats.end_reason = "ended by operator"
                return
            if action is Action.SKIP:
                stats.record_layer(record, printed=False)
                continue
            if action is Action.AUTO:
                # From here the loop behaves exactly like automatic mode, including running
                # regardless of data errors.
                supervised = False
                console = None
                progress.quiet = config.quiet

            if console is not None and record.findings:
                if console.report_findings(record) is Action.END:
                    stats.ended_early = True
                    stats.end_reason = "ended by operator on error"
                    stats.record_layer(record, printed=False)
                    return

        # Automatic mode reaches here unconditionally, as required. Findings are still recorded
        # and counted either way: the modes differ in who gets asked, not what gets noticed.
        written = writer.write_layer(record, image)
        stats.record_layer(
            record,
            printed=True,
            image_bytes=len(image.data) if image.data else 0,
        )

        if console is not None:
            console.layer_printed(record, _image_note(image, written))
        else:
            progress.update(stats.layers_printed, stats.total_height_um, stats.layers_with_errors)

    progress.update(stats.layers_printed, stats.total_height_um, stats.layers_with_errors, force=True)


def _validated(records: Iterator[LayerRecord], limit: int | None) -> Iterator[LayerRecord]:
    """A generator stage, not a pass over a list - nothing accumulates."""
    validator = Validator()
    for index, record in enumerate(records):
        if limit is not None and index >= limit:
            return
        validator.validate(record)
        yield record


def _image_note(image: FetchResult, written: int) -> str:
    if image.ok and image.data is not None:
        source = "cached" if image.cached else "fetched"
        return f"image {source} {len(image.data):,} B  (layer total {written:,} B)"
    if not image.attempted:
        return "no image"
    return "IMAGE UNAVAILABLE"


def _run_metadata(config: PrintConfig, header: list[str], stats: RunStats) -> dict[str, object]:
    """Written before the first layer, so an interrupted print is still traceable."""
    return {
        "print_name": config.print_name,
        "mode": config.mode,
        "csv_source": config.csv_source,
        "started_at": stats.started_iso,
        "fakeprinter_version": __version__,
        "columns": header,
        "settings": {
            "fetch_images": config.fetch_images,
            "workers": config.workers,
            "prefetch_window": config.prefetch,
            "timeout_sec": config.timeout,
            "retries": config.retries,
            "layer_limit": config.limit,
            "shard_size": config.shard_size,
        },
        "host": {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "machine": platform.machine(),
        },
    }


__all__ = ["PrintConfig", "run_print", "render_report", "MODE_SUPERVISED", "MODE_AUTOMATIC"]
