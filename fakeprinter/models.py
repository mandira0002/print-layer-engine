"""Core data types shared across the pipeline.

slots=True throughout: one of these is allocated per layer, two million times, so the
per-object allocation cost matters even though only one is alive at a time.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Where a finding came from. Reading "provide feedback on any errors in the data set" as
# "print the Layer Error column" would catch only the first of these three; the supplied
# dataset contains one of each:
#
#   DATA        the file says so           layers 10-12 TEMP_OUT_OF_RANGE, layer 70 TIMED_OUT
#   VALIDATION  well-formed but impossible layer 70's Layer Time of 525600min_0sec (one year)
#   RUNTIME     only found by trying       layer 195's image url 404s
SOURCE_DATA = "DATA"
SOURCE_VALIDATION = "VALIDATION"
SOURCE_RUNTIME = "RUNTIME"

# Only ERROR triggers the supervised ignore/end prompt; WARN is logged and counted.
SEVERITY_ERROR = "ERROR"
SEVERITY_WARN = "WARN"


@dataclass(slots=True)
class Finding:
    """One thing wrong with one layer."""

    code: str
    severity: str
    source: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "severity": self.severity,
            "source": self.source,
            "message": self.message,
        }

    def __str__(self) -> str:
        return f"[{self.severity}] {self.code} ({self.source}): {self.message}"


@dataclass(slots=True)
class LayerRecord:
    """A single slice, as read from the CSV and enriched by the pipeline.

    `fields` holds every column verbatim. That copy is what keeps every value from the dataset
    on disk even if the schema gains columns; the typed attributes below are
    conveniences derived from it, not a replacement.
    """

    row_number: int  # file position, so messages can locate a row whose Layer Number is broken
    fields: dict[str, str]
    layer_number: int | None = None
    height_um: int | None = None  # integer micrometres, never float mm - see um_to_mm_str
    layer_time_sec: int | None = None
    declared_error: str = ""
    file_name: str = ""
    image_url: str = ""
    findings: list[Finding] = field(default_factory=list)

    @property
    def has_errors(self) -> bool:
        return any(f.severity == SEVERITY_ERROR for f in self.findings)

    @property
    def label(self) -> str:
        """How this layer is named in operator-facing messages."""
        if self.layer_number is not None:
            return f"layer {self.layer_number}"
        return f"row {self.row_number}"

    def add(self, finding: Finding) -> None:
        self.findings.append(finding)

    def as_dict(self, image: dict[str, Any] | None = None) -> dict[str, Any]:
        """The on-disk representation of this layer (written as <layer>.json)."""
        return {
            "layer_number": self.layer_number,
            "row_number": self.row_number,
            "height_um": self.height_um,
            "height_mm": None if self.height_um is None else um_to_mm_str(self.height_um),
            "layer_time_sec": self.layer_time_sec,
            "declared_error": self.declared_error,
            "image": image,
            "findings": [f.as_dict() for f in self.findings],
            # Every column verbatim. Last, so a reader sees the interpreted values first.
            "source_fields": self.fields,
        }


def um_to_mm_str(um: int) -> str:
    """Format integer micrometres as millimetres: 59000 -> "59.000".

    Integer division rather than f"{um/1000:.3f}" so that no stage of the program, including
    display, introduces binary-fraction error.
    """
    sign = "-" if um < 0 else ""
    um = abs(um)
    return f"{sign}{um // 1000}.{um % 1000:03d}"
