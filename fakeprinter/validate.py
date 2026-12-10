"""Semantic validation of a parsed layer.

reader.py catches malformed rows. This catches rows that are well-formed and still wrong -
layer 70 reports a Layer Time of "525600min_0sec", which parses cleanly and is 365 days.

Every threshold below is an assumption about the product, not something the brief states.
They are collected in one dict so a process engineer can retune the printer without reading
any other file, and so a reviewer can see what was assumed and disagree with it.
"""

from __future__ import annotations

from typing import Iterator
from urllib.parse import parse_qs, urlparse

from .models import (
    SEVERITY_ERROR,
    SEVERITY_WARN,
    SOURCE_DATA,
    SOURCE_VALIDATION,
    Finding,
    LayerRecord,
)

# ---------------------------------------------------------------------------------------
# Product assumptions. Inclusive (min, max) bounds.
# ---------------------------------------------------------------------------------------
LIMITS: dict[str, tuple[float, float]] = {
    # Finer than any FDM nozzle lays down, or thicker than any sane layer: a slicer bug.
    "height_um": (10, 1000),
    # Over an hour means the machine is stalled, not printing. Catches layer 70.
    "layer_time_sec": (1, 3600),
    # Below ~150 C nothing flows; above ~300 C PLA degrades.
    "Extrusion Temperature": (150, 300),
    # 0 is legitimate - an unheated bed.
    "Print Bed Temperature": (0, 120),
    "Print Speed": (1, 500),  # mm/s
    "Infill Density": (0, 100),  # percent
    "Cooling Fan Speed": (0, 100),  # percent
    "Overhang Angle": (0, 90),  # degrees from vertical
    "Shell Thickness": (0.1, 20),  # mm
    "Z-Offset Adjustment": (-1.0, 1.0),  # mm
}

# Drive file ids are 28-44 chars; layer 195's "777mph" is 6. A heuristic, so it only ever
# warns and never suppresses the fetch - see check_image_url().
MIN_DRIVE_ID_LEN = 20

# The value in the "Layer Error" column that means "nothing wrong".
OK_SENTINEL = "SUCCESS"


class Validator:
    """A class only because the sequence check needs one integer of state.

    Detecting duplicate or out-of-order layers invites "collect every layer number and look
    for repeats" - a set of 2,000,000 entries, ~100 MB, on a machine with 1 GB. Comparing
    against the previous value catches the same defects in a sorted feed for 8 bytes.
    """

    __slots__ = ("_previous_layer_number",)

    def __init__(self) -> None:
        self._previous_layer_number: int | None = None

    def validate(self, record: LayerRecord) -> None:
        """Append findings to `record` in place."""
        record.findings.extend(self._check_declared_error(record))
        record.findings.extend(self._check_sequence(record))
        record.findings.extend(self._check_height(record))
        record.findings.extend(self._check_layer_time(record))
        record.findings.extend(self._check_numeric_ranges(record))
        record.findings.extend(check_image_url(record))

    # -- individual rules ----------------------------------------------------------------

    def _check_declared_error(self, record: LayerRecord) -> Iterator[Finding]:
        """Trust the dataset when it says something went wrong.

        The code is the raw column value, so a new error string invented upstream reaches the
        operator and the summary without a change here.
        """
        declared = record.declared_error.strip()
        if not declared:
            yield Finding(
                code="LAYER_ERROR_MISSING",
                severity=SEVERITY_WARN,
                source=SOURCE_VALIDATION,
                message=f"{record.label}: Layer Error column is empty; treating as unverified",
            )
            return
        if declared.upper() != OK_SENTINEL:
            yield Finding(
                code=declared.upper(),
                severity=SEVERITY_ERROR,
                source=SOURCE_DATA,
                message=f"{record.label}: dataset reports {declared}",
            )

    def _check_sequence(self, record: LayerRecord) -> Iterator[Finding]:
        current = record.layer_number
        if current is None:
            return
        previous = self._previous_layer_number
        self._previous_layer_number = current
        if previous is None:
            return
        if current <= previous:
            # Duplicate or backwards: printing these in order would stack material wrong.
            yield Finding(
                code="LAYER_SEQUENCE_BROKEN",
                severity=SEVERITY_ERROR,
                source=SOURCE_VALIDATION,
                message=f"{record.label}: layer number did not increase (previous was {previous})",
            )
        elif current > previous + 1:
            # A gap means the part will have a void. Warn rather than error: the layers that
            # are present remain printable.
            yield Finding(
                code="LAYER_SEQUENCE_GAP",
                severity=SEVERITY_WARN,
                source=SOURCE_VALIDATION,
                message=f"{record.label}: {current - previous - 1} layer(s) missing after {previous}",
            )

    def _check_height(self, record: LayerRecord) -> Iterator[Finding]:
        if record.height_um is None:
            return  # already reported by the parser
        low, high = LIMITS["height_um"]
        if not low <= record.height_um <= high:
            yield Finding(
                code="HEIGHT_OUT_OF_RANGE",
                severity=SEVERITY_ERROR,
                source=SOURCE_VALIDATION,
                message=(
                    f"{record.label}: layer height {record.height_um} um is outside the "
                    f"printable range {int(low)}-{int(high)} um"
                ),
            )

    def _check_layer_time(self, record: LayerRecord) -> Iterator[Finding]:
        if record.layer_time_sec is None:
            return
        low, high = LIMITS["layer_time_sec"]
        if record.layer_time_sec > high:
            yield Finding(
                code="LAYER_TIME_IMPLAUSIBLE",
                severity=SEVERITY_ERROR,
                source=SOURCE_VALIDATION,
                message=(
                    f"{record.label}: reported layer time of "
                    f"{_humanize_seconds(record.layer_time_sec)} exceeds the "
                    f"{_humanize_seconds(int(high))} stall threshold"
                ),
            )
        elif record.layer_time_sec < low:
            yield Finding(
                code="LAYER_TIME_SUSPICIOUS",
                severity=SEVERITY_WARN,
                source=SOURCE_VALIDATION,
                message=f"{record.label}: layer time of {record.layer_time_sec}s is implausibly short",
            )

    def _check_numeric_ranges(self, record: LayerRecord) -> Iterator[Finding]:
        """Range-check the process parameters, skipping columns this dataset does not carry.

        Missing is skipped so the printer survives a trimmed schema; present-but-unparseable is
        reported, since that is a defect rather than a schema difference.
        """
        for column, (low, high) in LIMITS.items():
            if column not in record.fields:
                continue
            raw = record.fields[column].strip()
            if not raw:
                continue
            try:
                value = float(raw)
            except ValueError:
                yield Finding(
                    code="PARAMETER_UNPARSEABLE",
                    severity=SEVERITY_WARN,
                    source=SOURCE_VALIDATION,
                    message=f"{record.label}: {column} value {raw!r} is not numeric",
                )
                continue
            if not low <= value <= high:
                yield Finding(
                    code="PARAMETER_OUT_OF_RANGE",
                    severity=SEVERITY_ERROR,
                    source=SOURCE_VALIDATION,
                    message=(
                        f"{record.label}: {column} is {raw}, outside the accepted range "
                        f"{_trim(low)}-{_trim(high)}"
                    ),
                )


def check_image_url(record: LayerRecord) -> Iterator[Finding]:
    """Shape-check the asset URL before the network is involved.

    The severity asymmetry is deliberate. "Not a URL at all" is an ERROR - a fact, no fetch can
    succeed. "The Drive id looks short" is only a WARN and does not stop the fetch: it is a
    guess about a third party's id format, and a guess with the power to veto downloads would
    silently stop fetching good images the day that format changes. The network stays the
    authority on reachability.
    """
    url = record.image_url
    if not url:
        yield Finding(
            code="IMAGE_URL_MISSING",
            severity=SEVERITY_WARN,
            source=SOURCE_VALIDATION,
            message=f"{record.label}: no image url; layer will be written without an image",
        )
        return

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        yield Finding(
            code="IMAGE_URL_MALFORMED",
            severity=SEVERITY_ERROR,
            source=SOURCE_VALIDATION,
            message=f"{record.label}: image url {url!r} is not an http(s) URL",
        )
        return

    if "drive.google.com" in parsed.netloc:
        drive_id = (parse_qs(parsed.query).get("id") or [""])[0]
        if len(drive_id) < MIN_DRIVE_ID_LEN:
            yield Finding(
                code="IMAGE_URL_SUSPICIOUS",
                severity=SEVERITY_WARN,
                source=SOURCE_VALIDATION,
                message=(
                    f"{record.label}: Drive id {drive_id!r} is only {len(drive_id)} chars "
                    f"(expected >= {MIN_DRIVE_ID_LEN}); the fetch will still be attempted"
                ),
            )


def _humanize_seconds(total: int) -> str:
    days, rest = divmod(total, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, seconds = divmod(rest, 60)
    parts = []
    if days:
        parts.append(f"{days}d")
    if hours or days:
        parts.append(f"{hours}h")
    if minutes or hours or days:
        parts.append(f"{minutes}m")
    parts.append(f"{seconds}s")
    return " ".join(parts)


def _trim(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)
