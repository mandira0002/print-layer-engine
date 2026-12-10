"""Synthetic dataset generator - the evidence behind the 2,000,000-slice claim.

Test instrument, not part of printing the supplied data. The brief requires 2,000,000 slices
and supplies 295 rows, so the requirement can only be asserted unless there is a dataset large
enough to measure against. Generate one, print it, read peak RSS off `/usr/bin/time -l`.

Streaming, for the same reason the printer is: building a 2,000,000-row CSV in a list would
need more memory than printing it does.
"""

from __future__ import annotations

import csv
import random
import sys
from pathlib import Path
from typing import IO

HEADER = [
    "Layer Error",
    "Layer Number",
    "Layer Height",
    "Material Type",
    "Extrusion Temperature",
    "Print Speed",
    "Layer Adhesion Quality",
    "Infill Density",
    "Infill Pattern",
    "Shell Thickness",
    "Overhang Angle",
    "Cooling Fan Speed",
    "Retraction Settings",
    "Z-Offset Adjustment",
    "Print Bed Temperature",
    "Layer Time",
    "file_name",
    "image url",
]

# A small PNG committed to this repository, so a synthetic run can exercise the fetch path.
# Every row shares it deliberately: with the content-addressed cache that is one download and
# the rest cache hits, which is the dedup behaviour worth measuring.
_ASSET_BASE = "https://raw.githubusercontent.com/mandira0002/print-layer-engine/main/data"
SAMPLE_URL = f"{_ASSET_BASE}/sample_layer.png"
# Seeded "bad url" defect: well-formed, but nothing is there, so it fails only at fetch time.
MISSING_URL = f"{_ASSET_BASE}/missing_layer.png"

# Roughly the defect rate of the original challenge dataset (5 bad layers in 295).
DEFAULT_ERROR_RATE = 0.017


def generate(
    destination: Path,
    count: int,
    *,
    error_rate: float = DEFAULT_ERROR_RATE,
    seed: int = 20220914,
    progress: IO[str] | None = None,
) -> Path:
    """Write `count` rows in the challenge schema to `destination`."""
    rng = random.Random(seed)
    destination = Path(destination).expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)

    with destination.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(HEADER)
        for layer in range(1, count + 1):
            writer.writerow(_row(rng, layer, error_rate))
            if progress is not None and layer % 250_000 == 0:
                progress.write(f"  generated {layer:,} / {count:,} rows\n")
                progress.flush()
    return destination


def _row(rng: random.Random, layer: int, error_rate: float) -> list[str]:
    error = "SUCCESS"
    layer_time = f"5min_{rng.randint(0, 18)}sec"
    url = SAMPLE_URL

    if rng.random() < error_rate:
        kind = rng.choice(("temp", "timeout", "url"))
        if kind == "temp":
            error = "TEMP_OUT_OF_RANGE"
        elif kind == "timeout":
            error = "TIMED_OUT"
            layer_time = "525600min_0sec"
        else:
            url = MISSING_URL

    return [
        error,
        str(layer),
        "0.2",
        "PLA",
        "210",
        "50",
        "Good",
        "20",
        "Grid",
        "2",
        "45",
        "50",
        "5mm",
        "0.05",
        "60",
        layer_time,
        f"layer_{200000 + layer - 1}.png",
        url,
    ]


if __name__ == "__main__":  # pragma: no cover - convenience for ad-hoc generation
    generate(Path(sys.argv[1]), int(sys.argv[2]), progress=sys.stderr)
