"""End-of-print statistics and the operator-facing report.

Everything here is a running accumulator. The obvious implementation keeps the layers in a list
and reduces at the end; at 2,000,000 layers that list is the largest object in the program and
exists to be summed once. Instead: heights accumulate into a single int, each error code keeps
a count plus a handful of examples, and the error map is 60 buckets that rebucket as the print
grows. Peak memory is independent of print length, and the summary is correct even when the
print is interrupted, because nothing was waiting on a final pass.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from .models import SEVERITY_ERROR, Finding, LayerRecord, um_to_mm_str

REPORT_WIDTH = 74
MAP_BUCKETS = 60  # must stay even; the rebucketing merges adjacent pairs
MAX_EXAMPLES = 5


@dataclass(slots=True)
class ErrorTally:
    """Bounded per-code summary: O(1) memory no matter how many layers hit this code."""

    code: str
    severity: str
    source: str
    count: int = 0
    first_layer: int | None = None
    last_layer: int | None = None
    examples: list[int] = field(default_factory=list)
    sample_message: str = ""

    def record(self, layer: int | None, finding: Finding) -> None:
        self.count += 1
        if not self.sample_message:
            self.sample_message = finding.message
        if layer is None:
            return
        if self.first_layer is None:
            self.first_layer = layer
        self.last_layer = layer
        if len(self.examples) < MAX_EXAMPLES:
            self.examples.append(layer)

    def describe_layers(self) -> str:
        """'10-12' for a contiguous run, '10, 12, 70' for scattered, '10, 12, ... 999' if many."""
        if self.first_layer is None:
            return "-"
        if self.count == 1:
            return str(self.first_layer)
        contiguous = (
            self.last_layer is not None
            and self.last_layer - self.first_layer + 1 == self.count
            and self.examples == list(range(self.first_layer, self.first_layer + len(self.examples)))
        )
        if contiguous:
            return f"{self.first_layer}-{self.last_layer}"
        shown = ", ".join(str(n) for n in self.examples)
        if self.count > len(self.examples):
            return f"{shown}, ... {self.last_layer}"
        return shown

    def as_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "source": self.source,
            "count": self.count,
            "first_layer": self.first_layer,
            "last_layer": self.last_layer,
            "example_layers": self.examples,
            "sample_message": self.sample_message,
        }


class LayerHistogram:
    """A fixed-width, two-channel histogram over an unknown-length layer range.

    Draws where the errors fell without knowing the print length in advance or storing an entry
    per layer: start with bucket width 1 and, when a layer falls off the right edge, merge
    adjacent pairs and double the width. 60 ints whether the print is 295 layers or 2,000,000.

    Both channels - all layers, and the flagged subset - share one object deliberately. Two
    independent histograms rebucket at different moments and drift into different origins and
    widths, so column 17 of one is not column 17 of the other and the map puts errors in the
    wrong place.
    """

    __slots__ = ("total", "hits", "width", "origin", "max_index")

    def __init__(self, buckets: int = MAP_BUCKETS) -> None:
        self.total = [0] * buckets
        self.hits = [0] * buckets
        self.width = 1
        self.origin: int | None = None
        self.max_index = -1

    def add(self, layer: int, *, error: bool = False) -> None:
        if self.origin is None:
            self.origin = layer  # first layer seen, not necessarily 1
        # Below the origin only happens in a corrupt, non-monotonic feed. The map is a visual
        # aid, so clamp into the first column rather than rebuild the axis backwards.
        offset = max(0, layer - self.origin)
        while offset // self.width >= len(self.total):
            self._widen()
        index = offset // self.width
        self.total[index] += 1
        if error:
            self.hits[index] += 1
        self.max_index = max(self.max_index, index)

    def _widen(self) -> None:
        size = len(self.total)
        pad = [0] * (size - size // 2)
        self.total = [self.total[2 * i] + self.total[2 * i + 1] for i in range(size // 2)] + pad
        self.hits = [self.hits[2 * i] + self.hits[2 * i + 1] for i in range(size // 2)] + pad[:]
        self.width *= 2
        self.max_index = (self.max_index // 2) if self.max_index >= 0 else -1

    def render(self) -> str:
        """'#' where a bucket contains a flagged layer, '.' where it is clean, '' beyond."""
        return "".join(
            "#" if self.hits[i] else "." for i in range(self.max_index + 1)
        )


@dataclass(slots=True)
class RunStats:
    """Everything the summary needs, updated one layer at a time."""

    print_name: str = ""
    mode: str = ""
    csv_source: str = ""
    output_dir: str = ""

    rows_read: int = 0
    layers_printed: int = 0
    layers_skipped: int = 0
    layers_with_errors: int = 0

    total_height_um: int = 0
    height_um_clean: int = 0  # excluding layers that carry an ERROR-severity finding

    data_time_sec: int = 0
    data_time_sec_clean: int = 0

    images_ok: int = 0
    images_failed: int = 0
    images_cached: int = 0
    images_absent: int = 0
    image_bytes: int = 0
    bytes_written: int = 0

    findings_total: int = 0
    errors: dict[str, ErrorTally] = field(default_factory=dict)

    started_at: float = 0.0
    ended_at: float = 0.0
    started_iso: str = ""
    ended_early: bool = False
    end_reason: str = "completed"

    layer_map: LayerHistogram = field(default_factory=LayerHistogram)

    # -- accumulation --------------------------------------------------------------------

    def record_layer(self, record: LayerRecord, *, printed: bool, image_bytes: int = 0) -> None:
        self.rows_read += 1

        for finding in record.findings:
            self.findings_total += 1
            tally = self.errors.get(finding.code)
            if tally is None:
                tally = ErrorTally(finding.code, finding.severity, finding.source)
                self.errors[finding.code] = tally
            tally.record(record.layer_number, finding)

        has_error = record.has_errors
        if has_error:
            self.layers_with_errors += 1
        if record.layer_number is not None:
            self.layer_map.add(record.layer_number, error=has_error)

        if not printed:
            self.layers_skipped += 1
            return

        self.layers_printed += 1

        if record.height_um is not None:
            # Integer addition: exact after 2,000,000 of them.
            self.total_height_um += record.height_um
            if not has_error:
                self.height_um_clean += record.height_um

        if record.layer_time_sec is not None:
            self.data_time_sec += record.layer_time_sec
            if not has_error:
                self.data_time_sec_clean += record.layer_time_sec

        self.image_bytes += image_bytes

    def note_image(self, *, ok: bool, cached: bool, attempted: bool) -> None:
        if not attempted:
            self.images_absent += 1
        elif ok:
            self.images_ok += 1
            if cached:
                self.images_cached += 1
        else:
            self.images_failed += 1

    # -- derived -------------------------------------------------------------------------

    @property
    def wall_seconds(self) -> float:
        return max(0.0, self.ended_at - self.started_at)

    @property
    def layers_per_second(self) -> float:
        return self.layers_printed / self.wall_seconds if self.wall_seconds > 0 else 0.0

    @property
    def error_rate(self) -> float:
        return (self.layers_with_errors / self.rows_read * 100) if self.rows_read else 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "print_name": self.print_name,
            "mode": self.mode,
            "csv_source": self.csv_source,
            "output_dir": self.output_dir,
            "started_at": self.started_iso,
            "ended_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "completed": not self.ended_early,
            "end_reason": self.end_reason,
            "rows_read": self.rows_read,
            "layers_printed": self.layers_printed,
            "layers_skipped": self.layers_skipped,
            "layers_with_errors": self.layers_with_errors,
            "total_height_um": self.total_height_um,
            "total_height_mm": um_to_mm_str(self.total_height_um),
            "total_height_mm_excluding_flagged": um_to_mm_str(self.height_um_clean),
            "reported_print_time_sec": self.data_time_sec,
            "reported_print_time_sec_excluding_flagged": self.data_time_sec_clean,
            "wall_clock_sec": round(self.wall_seconds, 3),
            "layers_per_second": round(self.layers_per_second, 1),
            "images": {
                "stored": self.images_ok,
                "from_cache": self.images_cached,
                "failed": self.images_failed,
                "not_attempted": self.images_absent,
                "bytes": self.image_bytes,
            },
            "bytes_written": self.bytes_written,
            "findings_total": self.findings_total,
            "findings_by_code": {
                code: tally.as_dict()
                for code, tally in sorted(
                    self.errors.items(), key=lambda kv: (-kv[1].count, kv[0])
                )
            },
        }

    def write_json(self, path: Any) -> None:
        path.write_text(json.dumps(self.as_dict(), indent=2), encoding="utf-8")


# Plain ASCII, no colour, no TUI library. The operator is as likely to be on a serial console
# or an ssh session from a phone as at a desk, where box-drawing and ANSI colour degrade badly.


def render_report(stats: RunStats) -> str:
    lines: list[str] = []
    add = lines.append

    add(_rule("="))
    add(_row(f"FakePrint Summary : {stats.print_name}"))
    add(_rule("-"))

    status = "COMPLETE" if not stats.ended_early else f"ENDED EARLY ({stats.end_reason})"
    add(_kv("Status", status))
    add(_kv("Mode", stats.mode))
    add(_kv("Source", _elide(stats.csv_source, 48)))
    add(_kv("Output", _elide(stats.output_dir, 48)))
    add(_rule("-"))

    # The number the brief asks for.
    add(_kv("TOTAL LAYER HEIGHT", f"{um_to_mm_str(stats.total_height_um)} mm"))
    add(_kv("", f"({stats.total_height_um} um, summed as integers - exact)"))
    if stats.height_um_clean != stats.total_height_um:
        add(_kv("  excluding flagged", f"{um_to_mm_str(stats.height_um_clean)} mm"))
    add(_rule("-"))

    add(_kv("Layers printed", f"{stats.layers_printed:,} of {stats.rows_read:,} rows processed"))
    if stats.layers_skipped:
        add(_kv("Layers skipped", f"{stats.layers_skipped:,}"))
    add(_kv("Reported print time", _duration(stats.data_time_sec)))
    if stats.data_time_sec_clean != stats.data_time_sec:
        add(_kv("  excluding flagged", _duration(stats.data_time_sec_clean)))
    add(_kv("Wall clock", f"{stats.wall_seconds:.1f}s  ({stats.layers_per_second:,.1f} layers/s)"))
    add(
        _kv(
            "Images",
            f"{stats.images_ok:,} stored ({stats.images_cached:,} cached) / "
            f"{stats.images_failed:,} failed / {stats.images_absent:,} skipped",
        )
    )
    add(_kv("Written to disk", _bytes(stats.bytes_written)))
    add(_rule("-"))

    add(_kv("Layers with errors", f"{stats.layers_with_errors:,}  ({stats.error_rate:.1f}%)"))
    add(_kv("Findings total", f"{stats.findings_total:,}"))

    if stats.errors:
        add(_row(""))
        add(_row(f"  {'CODE':<26}{'SRC':<11}{'N':>5}  LAYERS"))
        for tally in sorted(stats.errors.values(), key=lambda t: (-t.count, t.code)):
            marker = "!" if tally.severity == SEVERITY_ERROR else " "
            add(
                _row(
                    f" {marker}{tally.code:<26}{tally.source:<11}{tally.count:>5}  "
                    f"{_elide(tally.describe_layers(), 20)}"
                )
            )
    else:
        add(_row("  No errors detected."))

    if stats.layer_map.max_index >= 0:
        add(_rule("-"))
        scale = stats.layer_map.width
        legend = "# = error, . = clean" + (f"   1 col = {scale} layers" if scale > 1 else "")
        # The map is up to MAP_BUCKETS (60) columns, wider than the 48-char value column, so it
        # gets its own full-width row under the label rather than being cut off.
        add(_kv("Error map", legend))
        add(_row("  " + stats.layer_map.render()))

    add(_rule("="))
    return "\n".join(lines)


def _rule(char: str) -> str:
    return "+" + char * (REPORT_WIDTH - 2) + "+"


KEY_WIDTH = 22
VALUE_WIDTH = REPORT_WIDTH - 4 - KEY_WIDTH  # 48


def _row(text: str) -> str:
    return "| " + text[: REPORT_WIDTH - 4].ljust(REPORT_WIDTH - 4) + " |"


def _kv(key: str, value: str) -> str:
    """One labelled row, wrapped onto continuation rows when the value is too wide.

    Values grow with the print: at 2,000,000 layers the Images line alone is over 48 chars.
    Slicing them to fit would silently drop the end of a number, so wrap at spaces instead
    (and hard-split a single token that is itself too long).
    """
    chunks = _wrap(value, VALUE_WIDTH)
    rows = [_row(f"{key:<{KEY_WIDTH}}{chunks[0]}")]
    rows.extend(_row(f"{'':<{KEY_WIDTH}}  {chunk}") for chunk in chunks[1:])
    return "\n".join(rows)


def _wrap(text: str, width: int) -> list[str]:
    """Greedy word wrap; continuation lines are 2 chars narrower because they are indented."""
    lines: list[str] = []
    current = ""
    limit = width
    for word in text.split(" "):
        candidate = f"{current} {word}" if current else word
        if len(candidate) <= limit or not current and len(word) <= limit:
            current = candidate
            continue
        if current:
            lines.append(current)
            limit = width - 2
        while len(word) > limit:
            lines.append(word[:limit])
            word = word[limit:]
            limit = width - 2
        current = word
    lines.append(current)
    return lines


def _elide(text: str, width: int) -> str:
    return text if len(text) <= width else "..." + text[-(width - 3) :]


def _duration(total: int) -> str:
    if total <= 0:
        return "0s"
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if seconds or not parts:
        parts.append(f"{seconds}s")
    return " ".join(parts)


def _bytes(count: int) -> str:
    value = float(count)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:,.1f} {unit}" if unit != "B" else f"{int(value):,} B"
        value /= 1024
    return f"{value:,.1f} GB"
