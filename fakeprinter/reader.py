"""Streaming CSV ingest. Never holds more than one row in memory.

A 2,000,000-row version of this dataset is ~340 MB of text, which pandas would turn into 2-4 GB
of Python string objects (18 object-dtype columns, each cell a separate str with ~49 bytes of
overhead). A CM4 has 1-8 GB shared with the GPU, so a DataFrame here is not slower - it is
non-functional. Hence csv.reader and a generator.
"""

from __future__ import annotations

import contextlib
import csv
import io
import re
import ssl
from pathlib import Path
from typing import IO, Iterator

from .models import SEVERITY_ERROR, SEVERITY_WARN, SOURCE_VALIDATION, Finding, LayerRecord
from .net import open_url

# Canonical column names, exactly as they appear in the supplied dataset.
COL_ERROR = "Layer Error"
COL_NUMBER = "Layer Number"
COL_HEIGHT = "Layer Height"
COL_TIME = "Layer Time"
COL_FILE_NAME = "file_name"
COL_IMAGE_URL = "image url"

# Everything else is process metadata: preserved verbatim, never interpreted, so dropping or
# adding a column like "Cooling Fan Speed" must not break the printer.
REQUIRED_COLUMNS = (COL_NUMBER, COL_HEIGHT)

# "5min_12sec". Anchored - a partial match would silently accept the garbage this is meant
# to catch.
_LAYER_TIME_RE = re.compile(r"^\s*(\d+)\s*min[_\s]*(\d+)\s*sec\s*$", re.IGNORECASE)


class SchemaError(Exception):
    """The file cannot be interpreted as a slice dataset at all - abort before printing."""


@contextlib.contextmanager
def open_source(
    source: str, timeout: float = 30.0, ssl_context: ssl.SSLContext | None = None
) -> Iterator[IO[str]]:
    """Yield a text stream for a local path or an http(s) URL.

    The URL branch wraps the live socket rather than calling .read(), so a remote 340 MB
    dataset decodes incrementally. utf-8-sig strips the BOM that Excel-exported CSVs carry,
    which would otherwise corrupt the first header name and fail the column check with a
    baffling message.
    """
    if source.startswith(("http://", "https://")):
        with open_url(source, timeout=timeout, context=ssl_context) as response:
            yield io.TextIOWrapper(response, encoding="utf-8-sig", newline="")
    else:
        path = Path(source).expanduser()
        if not path.is_file():
            raise SchemaError(f"CSV source not found: {path}")
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            yield handle


def read_header(stream: IO[str]) -> list[str]:
    reader = csv.reader(stream)
    try:
        header = next(reader)
    except StopIteration:
        raise SchemaError("CSV is empty - no header row") from None
    header = [name.strip() for name in header]
    missing = [name for name in REQUIRED_COLUMNS if name not in header]
    if missing:
        raise SchemaError(
            f"CSV is missing required column(s): {', '.join(missing)}. Found: {', '.join(header)}"
        )
    return header


def iter_layers(stream: IO[str], header: list[str]) -> Iterator[LayerRecord]:
    """Yield one LayerRecord per data row, in file order.

    Parse problems become findings on the record rather than exceptions: aborting a whole job
    on one bad row is worse product behaviour, and automatic mode is explicitly required to
    keep going.
    """
    width = len(header)
    for row_number, values in enumerate(csv.reader(stream), start=1):
        if not values or (len(values) == 1 and not values[0].strip()):
            continue  # blank line; not worth a finding

        record = LayerRecord(row_number=row_number, fields=_zip_fields(header, values))

        if len(values) != width:
            record.add(
                Finding(
                    code="FIELD_COUNT_MISMATCH",
                    severity=SEVERITY_ERROR,
                    source=SOURCE_VALIDATION,
                    message=(
                        f"row {row_number} has {len(values)} fields, expected {width}; "
                        "missing values were left empty and extras were kept as extra_N"
                    ),
                )
            )

        _parse_typed_fields(record)
        yield record


def _zip_fields(header: list[str], values: list[str]) -> dict[str, str]:
    """Pair values with header names, tolerating ragged rows in both directions.

    Not csv.DictReader: it drops surplus fields into a single None key and pads short rows with
    None, making a corrupted row indistinguishable from a clean one. Here every value survives
    with a name and the caller is told about the shape.
    """
    fields = {name: "" for name in header}
    for index, value in enumerate(values):
        if index < len(header):
            fields[header[index]] = value.strip()
        else:
            fields[f"extra_{index - len(header) + 1}"] = value.strip()
    return fields


def _parse_typed_fields(record: LayerRecord) -> None:
    """Derive the handful of typed values the printer actually reasons about."""
    fields = record.fields
    record.declared_error = fields.get(COL_ERROR, "").strip()
    record.file_name = fields.get(COL_FILE_NAME, "").strip()
    record.image_url = fields.get(COL_IMAGE_URL, "").strip()

    raw_number = fields.get(COL_NUMBER, "").strip()
    try:
        record.layer_number = int(raw_number)
    except ValueError:
        record.add(
            Finding(
                code="LAYER_NUMBER_INVALID",
                severity=SEVERITY_ERROR,
                source=SOURCE_VALIDATION,
                message=f"row {record.row_number}: Layer Number {raw_number!r} is not an integer",
            )
        )

    record.height_um = _parse_height_um(record, fields.get(COL_HEIGHT, "").strip())
    record.layer_time_sec = _parse_layer_time(record, fields.get(COL_TIME, "").strip())


def _parse_height_um(record: LayerRecord, raw: str) -> int | None:
    """Convert a millimetre string to integer micrometres.

    float() is safe for a single short decimal - round() lands on the intended integer. The
    error that matters at 2M layers is accumulated, and the integer return type prevents it.
    """
    if not raw:
        record.add(
            Finding(
                code="HEIGHT_MISSING",
                severity=SEVERITY_ERROR,
                source=SOURCE_VALIDATION,
                message=f"{record.label}: Layer Height is empty",
            )
        )
        return None
    try:
        return round(float(raw) * 1000)
    except ValueError:
        record.add(
            Finding(
                code="HEIGHT_INVALID",
                severity=SEVERITY_ERROR,
                source=SOURCE_VALIDATION,
                message=f"{record.label}: Layer Height {raw!r} is not a number",
            )
        )
        return None


def _parse_layer_time(record: LayerRecord, raw: str) -> int | None:
    """Parse the "<n>min_<n>sec" duration format into seconds."""
    if not raw:
        return None
    match = _LAYER_TIME_RE.match(raw)
    if match is None:
        record.add(
            Finding(
                code="LAYER_TIME_UNPARSEABLE",
                severity=SEVERITY_WARN,
                source=SOURCE_VALIDATION,
                message=(
                    f"{record.label}: Layer Time {raw!r} does not match '<n>min_<n>sec'; "
                    "this layer is excluded from the print-time total"
                ),
            )
        )
        return None
    minutes, seconds = match.groups()
    return int(minutes) * 60 + int(seconds)
