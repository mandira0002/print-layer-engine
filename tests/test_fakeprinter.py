"""Unit and end-to-end tests.

    python3 -m unittest discover tests -v          (from the repository root)

Run entirely offline: the one component that touches the network is replaced by StubFetcher,
which is the reason PrintConfig carries a `fetcher` injection point. The tests are organised
around the defects that are actually present in the supplied dataset, because those are the
behaviours a reviewer will check by hand.
"""

from __future__ import annotations

import io
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from fakeprinter.assets import FetchResult, ImageFetcher, iter_with_images
from fakeprinter.models import SEVERITY_ERROR, SOURCE_RUNTIME, Finding, LayerRecord, um_to_mm_str
from fakeprinter.printer import PrintConfig, run_print
from fakeprinter.reader import SchemaError, iter_layers, open_source, read_header
from fakeprinter.summary import LayerHistogram, RunStats, render_report
from fakeprinter.synth import HEADER
from fakeprinter.validate import Validator
from fakeprinter.writer import PrintWriter, sanitize_name

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def csv_text(rows: list[list[str]]) -> str:
    lines = [",".join(HEADER)]
    lines.extend(",".join(row) for row in rows)
    return "\n".join(lines) + "\n"


def row(
    *,
    error: str = "SUCCESS",
    number: int = 1,
    height: str = "0.2",
    time: str = "5min_0sec",
    url: str = "https://drive.google.com/uc?export=download&id=" + "a" * 33,
) -> list[str]:
    """One dataset row, defaulting to a clean layer; override a field to seed a defect."""
    return [
        error, str(number), height, "PLA", "210", "50", "Good", "20", "Grid", "2",
        "45", "50", "5mm", "0.05", "60", time, f"layer_{200000 + number}.png", url,
    ]


def parse(rows: list[list[str]]) -> list[LayerRecord]:
    """Read + validate a small in-memory dataset, exactly as the printer would."""
    stream = io.StringIO(csv_text(rows))
    header = read_header(stream)
    validator = Validator()
    records = list(iter_layers(stream, header))
    for record in records:
        validator.validate(record)
    return records


def codes(record: LayerRecord) -> set[str]:
    return {finding.code for finding in record.findings}


class StubFetcher:
    """Stands in for ImageFetcher. Serves PNG bytes; fails for any url containing 'broken'."""

    enabled = True

    def __init__(self) -> None:
        self.calls = 0

    def fetch(self, record: LayerRecord) -> FetchResult:
        self.calls += 1
        if not record.image_url:
            return FetchResult(attempted=False)
        if "broken" in record.image_url:
            return FetchResult(
                attempted=True,
                finding=Finding(
                    code="IMAGE_FETCH_FAILED",
                    severity=SEVERITY_ERROR,
                    source=SOURCE_RUNTIME,
                    message=f"{record.label}: stub failure",
                ),
            )
        return FetchResult(data=PNG, attempted=True, media_type="PNG")


# =========================================================================================
# The defects that exist in the supplied dataset
# =========================================================================================
class TestSeededDefects(unittest.TestCase):
    def test_declared_error_column_is_surfaced_with_its_own_code(self) -> None:
        """Layers 10-12 of the real dataset: TEMP_OUT_OF_RANGE."""
        record = parse([row(error="TEMP_OUT_OF_RANGE")])[0]
        self.assertIn("TEMP_OUT_OF_RANGE", codes(record))
        finding = next(f for f in record.findings if f.code == "TEMP_OUT_OF_RANGE")
        self.assertEqual(finding.source, "DATA")
        self.assertEqual(finding.severity, SEVERITY_ERROR)

    def test_one_year_layer_time_is_caught_independently_of_the_error_column(self) -> None:
        """Layer 70: TIMED_OUT *and* a Layer Time of 525600min_0sec.

        The point of the assertion is that the implausible-duration finding does not depend on
        the error column - a dataset that lied about being SUCCESS would still be caught.
        """
        flagged = parse([row(error="SUCCESS", time="525600min_0sec")])[0]
        self.assertIn("LAYER_TIME_IMPLAUSIBLE", codes(flagged))
        self.assertEqual(flagged.layer_time_sec, 525600 * 60)

    def test_short_drive_id_warns_but_never_blocks_the_fetch(self) -> None:
        """Layer 195: id=777mph. Advisory only - the network stays the authority."""
        record = parse([row(url="https://drive.google.com/uc?export=download&id=777mph")])[0]
        self.assertIn("IMAGE_URL_SUSPICIOUS", codes(record))
        suspicious = next(f for f in record.findings if f.code == "IMAGE_URL_SUSPICIOUS")
        self.assertNotEqual(suspicious.severity, SEVERITY_ERROR)
        self.assertFalse(record.has_errors)

    def test_clean_row_produces_no_findings(self) -> None:
        self.assertEqual(parse([row()])[0].findings, [])


# =========================================================================================
# Reader: malformed input must degrade, not crash
# =========================================================================================
class TestReader(unittest.TestCase):
    def test_ragged_row_is_reported_and_still_yields_a_record(self) -> None:
        text = ",".join(HEADER) + "\nSUCCESS,1,0.2\n"
        stream = io.StringIO(text)
        header = read_header(stream)
        records = list(iter_layers(stream, header))
        self.assertEqual(len(records), 1)
        self.assertIn("FIELD_COUNT_MISMATCH", codes(records[0]))
        self.assertEqual(records[0].height_um, 200)  # the fields present are still usable

    def test_surplus_fields_are_preserved_rather_than_discarded(self) -> None:
        stream = io.StringIO(",".join(HEADER) + "\n" + ",".join(row() + ["extra value"]) + "\n")
        header = read_header(stream)
        record = next(iter_layers(stream, header))
        self.assertEqual(record.fields["extra_1"], "extra value")

    def test_utf8_bom_does_not_corrupt_the_first_column_name(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bom.csv"
            path.write_bytes(b"\xef\xbb\xbf" + csv_text([row()]).encode("utf-8"))
            with open_source(str(path)) as stream:
                self.assertEqual(read_header(stream)[0], "Layer Error")

    def test_blank_lines_are_skipped_silently(self) -> None:
        stream = io.StringIO(",".join(HEADER) + "\n\n" + ",".join(row()) + "\n\n")
        header = read_header(stream)
        self.assertEqual(len(list(iter_layers(stream, header))), 1)

    def test_missing_required_column_aborts_before_printing(self) -> None:
        with self.assertRaises(SchemaError):
            read_header(io.StringIO("Layer Error,Material Type\nSUCCESS,PLA\n"))

    def test_non_integer_layer_number_is_a_finding_not_an_exception(self) -> None:
        record = parse([row(number=1)])[0]
        record.fields["Layer Number"] = "twelve"
        broken = parse([["SUCCESS", "twelve"] + row()[2:]])[0]
        self.assertIn("LAYER_NUMBER_INVALID", codes(broken))
        self.assertIsNone(broken.layer_number)
        self.assertEqual(record.layer_number, 1)


# =========================================================================================
# Validator: sequence and range rules
# =========================================================================================
class TestValidator(unittest.TestCase):
    def test_duplicate_layer_number_is_an_error(self) -> None:
        records = parse([row(number=1), row(number=1)])
        self.assertIn("LAYER_SEQUENCE_BROKEN", codes(records[1]))

    def test_gap_in_the_sequence_is_a_warning_not_an_error(self) -> None:
        records = parse([row(number=1), row(number=5)])
        self.assertIn("LAYER_SEQUENCE_GAP", codes(records[1]))
        self.assertFalse(records[1].has_errors)

    def test_absurd_layer_height_is_rejected(self) -> None:
        self.assertIn("HEIGHT_OUT_OF_RANGE", codes(parse([row(height="42")])[0]))

    def test_process_parameter_outside_its_window_is_reported(self) -> None:
        bad = row()
        bad[4] = "900"  # Extrusion Temperature
        self.assertIn("PARAMETER_OUT_OF_RANGE", codes(parse([bad])[0]))

    def test_unknown_columns_do_not_break_validation(self) -> None:
        """A schema this printer has never seen must still print."""
        stream = io.StringIO("Layer Number,Layer Height,Sparkle Index\n1,0.2,high\n")
        header = read_header(stream)
        record = next(iter_layers(stream, header))
        Validator().validate(record)
        self.assertEqual(record.height_um, 200)
        self.assertEqual(record.fields["Sparkle Index"], "high")


# =========================================================================================
# Exact arithmetic
# =========================================================================================
class TestHeightArithmetic(unittest.TestCase):
    def test_integer_micrometres_stay_exact_where_floats_do_not(self) -> None:
        """The reason heights are ints. 2,000,000 layers of 0.2 mm is exactly 400,000 mm."""
        count = 2_000_000
        exact_um = 200 * count
        self.assertEqual(exact_um, 400_000_000)
        self.assertEqual(um_to_mm_str(exact_um), "400000.000")

        drifting = 0.0
        for _ in range(count):
            drifting += 0.2
        self.assertNotEqual(drifting, 400_000.0)  # float accumulation misses

    def test_formatting_never_rounds(self) -> None:
        self.assertEqual(um_to_mm_str(59000), "59.000")
        self.assertEqual(um_to_mm_str(1), "0.001")
        self.assertEqual(um_to_mm_str(0), "0.000")


# =========================================================================================
# Output layout
# =========================================================================================
class TestWriter(unittest.TestCase):
    def test_print_name_cannot_escape_the_output_root(self) -> None:
        self.assertEqual(sanitize_name("../../etc/passwd"), "etc_passwd")
        self.assertEqual(sanitize_name("   "), "unnamed_print")
        self.assertEqual(sanitize_name("bracket v2"), "bracket_v2")

    def test_layers_are_sharded_by_thousand(self) -> None:
        with TemporaryDirectory() as tmp:
            writer = PrintWriter(Path(tmp), "p")
            writer.open({})
            for number in (1, 999, 1000, 2500):
                record = LayerRecord(row_number=number, fields={}, layer_number=number, height_um=200)
                writer.write_layer(record, FetchResult(data=PNG, attempted=True, media_type="PNG"))
            writer.close({})
            root = Path(tmp) / "p" / "layers"
            self.assertTrue((root / "000000" / "000001.json").is_file())
            self.assertTrue((root / "000000" / "000999.png").is_file())
            self.assertTrue((root / "000001" / "001000.json").is_file())
            self.assertTrue((root / "000002" / "002500.json").is_file())

    def test_failed_and_skipped_images_are_distinguishable_on_disk(self) -> None:
        with TemporaryDirectory() as tmp:
            writer = PrintWriter(Path(tmp), "p")
            writer.open({})
            record = LayerRecord(
                row_number=1, fields={}, layer_number=1, height_um=200, image_url="https://x/y.png"
            )
            writer.write_layer(record, FetchResult(attempted=True))  # tried, failed
            writer.write_layer(
                LayerRecord(row_number=2, fields={}, layer_number=2, image_url="https://x/z.png"),
                FetchResult(attempted=False),  # never tried (--no-images)
            )
            writer.close({})
            layers = Path(tmp) / "p" / "layers" / "000000"
            failed = json.loads((layers / "000001.json").read_text())
            skipped = json.loads((layers / "000002.json").read_text())
            self.assertEqual(failed["image"]["status"], "unavailable")
            self.assertEqual(skipped["image"]["status"], "not_fetched")

    def test_duplicate_layer_number_is_kept_rather_than_overwritten(self) -> None:
        """Rows 2 and 3 share layer number 2; both must survive on disk."""
        with TemporaryDirectory() as tmp:
            writer = PrintWriter(Path(tmp), "p")
            writer.open({})
            records = parse([row(number=1), row(number=2), row(number=2), row(number=1)])
            for record in records:
                writer.write_layer(record, FetchResult(data=PNG, attempted=True, media_type="PNG"))
            writer.close({})
            layers = Path(tmp) / "p" / "layers" / "000000"
            self.assertEqual(
                sorted(f.name for f in layers.glob("*.json")),
                ["000001.json", "000001_dup1.json", "000002.json", "000002_dup1.json"],
            )
            self.assertEqual(len(list(layers.glob("*.png"))), 4)
            # Each file holds its own row, not the last row with that number.
            self.assertEqual(json.loads((layers / "000002.json").read_text())["row_number"], 2)
            self.assertEqual(json.loads((layers / "000002_dup1.json").read_text())["row_number"], 3)
            manifest = [
                json.loads(line)
                for line in (Path(tmp) / "p" / "manifest.jsonl").read_text().splitlines()
            ]
            self.assertEqual([m["file"] for m in manifest],
                             ["000001", "000002", "000002_dup1", "000001_dup1"])

    def test_rerunning_a_print_name_does_not_invent_duplicates(self) -> None:
        with TemporaryDirectory() as tmp:
            for _ in range(2):
                writer = PrintWriter(Path(tmp), "p")
                writer.open({})
                for record in parse([row(number=1), row(number=2)]):
                    writer.write_layer(record, FetchResult(attempted=False))
                writer.close({})
            layers = Path(tmp) / "p" / "layers" / "000000"
            self.assertEqual(sorted(f.name for f in layers.glob("*.json")),
                             ["000001.json", "000002.json"])

    def test_every_source_column_survives_into_the_layer_file(self) -> None:
        with TemporaryDirectory() as tmp:
            writer = PrintWriter(Path(tmp), "p")
            writer.open({})
            record = parse([row(number=7)])[0]
            writer.write_layer(record, FetchResult(data=PNG, attempted=True, media_type="PNG"))
            writer.close({})
            stored = json.loads(
                (Path(tmp) / "p" / "layers" / "000000" / "000007.json").read_text()
            )
            self.assertEqual(stored["source_fields"], record.fields)
            self.assertEqual(len(stored["source_fields"]), len(HEADER))


# =========================================================================================
# Image handling
# =========================================================================================
class TestImages(unittest.TestCase):
    def test_html_error_page_returned_with_status_200_is_not_accepted_as_an_image(self) -> None:
        """Google Drive answers a missing file with 200 + HTML. Trusting the code writes junk."""
        with TemporaryDirectory() as tmp:
            fetcher = ImageFetcher(Path(tmp), enabled=True)
            record = LayerRecord(row_number=1, fields={}, layer_number=1)
            result = fetcher._accept(record, b"<!DOCTYPE html><title>404</title>", cached=False)
            self.assertFalse(result.ok)
            self.assertIsNotNone(result.finding)
            self.assertEqual(result.finding.code, "IMAGE_NOT_AN_IMAGE")

    def test_png_payload_is_accepted(self) -> None:
        with TemporaryDirectory() as tmp:
            fetcher = ImageFetcher(Path(tmp), enabled=True)
            record = LayerRecord(row_number=1, fields={}, layer_number=1)
            result = fetcher._accept(record, PNG, cached=False)
            self.assertTrue(result.ok)
            self.assertEqual(result.media_type, "PNG")

    def test_cache_is_content_addressed_and_fanned_out(self) -> None:
        with TemporaryDirectory() as tmp:
            fetcher = ImageFetcher(Path(tmp), enabled=True)
            first = fetcher.cache_path("https://example.test/a.png")
            self.assertEqual(first, fetcher.cache_path("https://example.test/a.png"))
            self.assertNotEqual(first, fetcher.cache_path("https://example.test/b.png"))
            self.assertEqual(len(os.path.basename(os.path.dirname(first))), 2)  # fan-out
            self.assertIsInstance(first, str)  # never a Path - see cache_path's docstring

    def test_caching_can_be_switched_off_entirely(self) -> None:
        self.assertIsNone(ImageFetcher(None, enabled=True).cache_path("https://x/y.png"))

    def test_prefetch_preserves_strict_layer_order(self) -> None:
        """Out-of-order layers would stack material wrong; concurrency must not reorder."""
        records = [
            LayerRecord(row_number=n, fields={}, layer_number=n, image_url=f"https://x/{n}.png")
            for n in range(1, 51)
        ]
        pairs = list(iter_with_images(records, StubFetcher(), workers=8, window=16))
        self.assertEqual([r.layer_number for r, _ in pairs], list(range(1, 51)))
        self.assertTrue(all(image.ok for _, image in pairs))


# =========================================================================================
# Summary accumulators
# =========================================================================================
class TestSummary(unittest.TestCase):
    def test_error_map_columns_stay_aligned_after_rebucketing(self) -> None:
        histogram = LayerHistogram(buckets=8)
        for layer in range(1, 65):
            histogram.add(layer, error=(layer == 64))
        rendered = histogram.render()
        self.assertEqual(len(rendered), histogram.max_index + 1)
        # The single error is the last layer, so it must land in the last drawn column.
        self.assertTrue(rendered.endswith("#"))
        self.assertEqual(rendered.count("#"), 1)

    def test_histogram_memory_is_independent_of_print_length(self) -> None:
        small, large = LayerHistogram(), LayerHistogram()
        small.add(1)
        for layer in range(1, 200_001, 97):
            large.add(layer, error=(layer % 1000 == 1))
        self.assertEqual(len(small.total), len(large.total))

    def test_report_wraps_long_values_instead_of_cutting_them_off(self) -> None:
        """Regression: 7-digit counts made the Images row end at '2,000,000 skipp'."""
        stats = RunStats(print_name="big", mode="automatic")
        stats.images_ok = stats.images_cached = 1_999_999
        stats.images_failed = stats.images_absent = 2_000_000
        report = render_report(stats)
        flat = " ".join(line.strip("| ").strip() for line in report.splitlines())
        self.assertIn("2,000,000 failed / 2,000,000 skipped", " ".join(flat.split()))
        for line in report.splitlines():
            self.assertEqual(len(line), 74, line)

    def test_report_shows_every_column_of_the_error_map(self) -> None:
        """Regression: the 60-column map was cut to 48, hiding errors in the last 12 columns."""
        stats = RunStats(print_name="map", mode="automatic")
        for layer in range(1, 61):
            stats.layer_map.add(layer, error=(layer == 60))
        rendered = stats.layer_map.render()
        self.assertEqual(len(rendered), 60)
        self.assertTrue(rendered.endswith("#"))
        self.assertIn(rendered, render_report(stats))

    def test_per_code_examples_are_capped(self) -> None:
        stats = RunStats()
        for number in range(1, 501):
            record = parse([row(error="TEMP_OUT_OF_RANGE", number=number)])[0]
            stats.record_layer(record, printed=True)
        tally = stats.errors["TEMP_OUT_OF_RANGE"]
        self.assertEqual(tally.count, 500)
        self.assertLessEqual(len(tally.examples), 5)
        self.assertEqual(tally.first_layer, 1)
        self.assertEqual(tally.last_layer, 500)


# =========================================================================================
# End to end
# =========================================================================================
class TestEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.csv = self.tmp / "slices.csv"
        # A miniature of the real dataset: 10 layers carrying one of each defect class.
        rows = [row(number=n) for n in range(1, 11)]
        rows[3] = row(number=4, error="TEMP_OUT_OF_RANGE")  # DATA
        rows[6] = row(number=7, time="525600min_0sec")  # VALIDATION
        rows[8] = row(number=9, url="https://example.test/broken.png")  # RUNTIME (stub fails)
        self.csv.write_text(csv_text(rows), encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _config(self, mode: str) -> PrintConfig:
        return PrintConfig(
            print_name="unit test print",
            output_dir=self.tmp / "out",
            mode=mode,
            csv_source=str(self.csv),
            fetch_images=False,  # keeps TLS setup out of the test; the stub still serves bytes
            fetcher=StubFetcher(),
            quiet=True,
        )

    def test_automatic_run_prints_everything_despite_errors(self) -> None:
        stats = run_print(self._config("automatic"), stdout=io.StringIO())

        self.assertEqual(stats.layers_printed, 10)
        self.assertFalse(stats.ended_early)
        self.assertEqual(stats.total_height_um, 2000)
        self.assertEqual(um_to_mm_str(stats.total_height_um), "2.000")
        self.assertEqual(stats.layers_with_errors, 3)
        self.assertEqual({"TEMP_OUT_OF_RANGE", "LAYER_TIME_IMPLAUSIBLE", "IMAGE_FETCH_FAILED"}
                         & set(stats.errors),
                         {"TEMP_OUT_OF_RANGE", "LAYER_TIME_IMPLAUSIBLE", "IMAGE_FETCH_FAILED"})
        self.assertEqual(stats.images_ok, 9)
        self.assertEqual(stats.images_failed, 1)

        root = Path(stats.output_dir)
        self.assertEqual(len(list((root / "layers").rglob("*.json"))), 10)
        self.assertEqual(len(list((root / "layers").rglob("*.png"))), 9)  # layer 9 failed
        self.assertEqual(len((root / "manifest.jsonl").read_text().splitlines()), 10)

        summary = json.loads((root / "summary.json").read_text())
        self.assertEqual(summary["total_height_mm"], "2.000")
        self.assertTrue(summary["completed"])

    def test_layers_on_disk_match_the_summary_when_layer_numbers_repeat(self) -> None:
        """Regression: 3 rows with a repeated number reported 3 layers but wrote only 2."""
        self.csv.write_text(
            csv_text([row(number=1), row(number=2), row(number=2)]), encoding="utf-8"
        )
        stats = run_print(self._config("automatic"), stdout=io.StringIO())

        self.assertEqual(stats.layers_printed, 3)
        self.assertIn("LAYER_SEQUENCE_BROKEN", stats.errors)
        layers = Path(stats.output_dir) / "layers"
        self.assertEqual(len(list(layers.rglob("*.json"))), stats.layers_printed)
        self.assertEqual(len(list(layers.rglob("*.png"))), stats.layers_printed)

    def test_summary_json_is_written_even_when_the_operator_ends_early(self) -> None:
        stats = run_print(
            self._config("supervised"),
            stdin=io.StringIO("\n\n\n"),  # three layers, then EOF
            stdout=io.StringIO(),
        )
        self.assertEqual(stats.layers_printed, 3)
        self.assertTrue(stats.ended_early)
        summary = json.loads((Path(stats.output_dir) / "summary.json").read_text())
        self.assertFalse(summary["completed"])
        self.assertEqual(summary["layers_printed"], 3)

    def test_operator_can_end_the_print_at_an_error(self) -> None:
        # Advance through layers 1-3 cleanly, then layer 4 (TEMP_OUT_OF_RANGE) prompts -> "e".
        stats = run_print(
            self._config("supervised"),
            stdin=io.StringIO("\n\n\n\ne\n"),
            stdout=io.StringIO(),
        )
        self.assertEqual(stats.layers_printed, 3)
        self.assertTrue(stats.ended_early)
        self.assertIn("error", stats.end_reason)

    def test_operator_can_ignore_each_error_and_continue(self) -> None:
        # The fixture errors on layers 4, 7 and 9, so each needs its own "i" after the
        # return that advanced to it.
        keystrokes = (
            "\n\n\n"  # layers 1-3
            "\n" "i\n"  # layer 4  - TEMP_OUT_OF_RANGE
            "\n\n"  # layers 5-6
            "\n" "i\n"  # layer 7  - LAYER_TIME_IMPLAUSIBLE
            "\n"  # layer 8
            "\n" "i\n"  # layer 9  - IMAGE_FETCH_FAILED
            "\n"  # layer 10
        )
        stats = run_print(
            self._config("supervised"), stdin=io.StringIO(keystrokes), stdout=io.StringIO()
        )
        self.assertEqual(stats.layers_printed, 10)
        self.assertFalse(stats.ended_early)
        self.assertEqual(stats.layers_with_errors, 3)

    def test_always_ignore_suppresses_every_later_prompt(self) -> None:
        """The escape hatch that makes supervised mode usable on a 2,000,000-layer print."""
        stats = run_print(
            self._config("supervised"),
            stdin=io.StringIO("\n" * 4 + "a\n" + "\n" * 6),
            stdout=io.StringIO(),
        )
        self.assertEqual(stats.layers_printed, 10)
        self.assertFalse(stats.ended_early)

    def test_switching_to_automatic_finishes_the_print_unattended(self) -> None:
        stats = run_print(
            self._config("supervised"),
            stdin=io.StringIO("\na\n"),  # print layer 1, then hand over to the machine
            stdout=io.StringIO(),
        )
        self.assertEqual(stats.layers_printed, 10)
        self.assertFalse(stats.ended_early)

    def test_skipped_layer_is_counted_but_not_written(self) -> None:
        stats = run_print(
            self._config("supervised"),
            stdin=io.StringIO("\ns\n"),  # print layer 1, skip layer 2, then EOF
            stdout=io.StringIO(),
        )
        self.assertEqual(stats.layers_printed, 1)
        self.assertEqual(stats.layers_skipped, 1)
        layers = Path(stats.output_dir) / "layers" / "000000"
        self.assertTrue((layers / "000001.json").is_file())
        self.assertFalse((layers / "000002.json").exists())

    def test_dry_run_validates_everything_and_writes_nothing(self) -> None:
        config = self._config("automatic")
        config.dry_run = True
        stats = run_print(config, stdout=io.StringIO())

        # Full detection, including the runtime failure - a dry run that skipped the fetch
        # would not be able to tell the operator that an asset is unreachable.
        self.assertEqual(stats.layers_printed, 10)
        self.assertEqual(stats.layers_with_errors, 3)
        self.assertEqual(stats.total_height_um, 2000)
        self.assertEqual(stats.bytes_written, 0)
        self.assertFalse((self.tmp / "out").exists())

    def test_header_only_dataset_produces_an_empty_print_not_a_crash(self) -> None:
        self.csv.write_text(",".join(HEADER) + "\n", encoding="utf-8")
        stats = run_print(self._config("automatic"), stdout=io.StringIO())
        self.assertEqual(stats.layers_printed, 0)
        self.assertEqual(stats.total_height_um, 0)
        self.assertIn("0.000", render_report(stats))  # renders without dividing by zero

    def test_layer_limit_stops_the_print(self) -> None:
        config = self._config("automatic")
        config.limit = 4
        stats = run_print(config, stdout=io.StringIO())
        self.assertEqual(stats.layers_printed, 4)


if __name__ == "__main__":
    unittest.main()
