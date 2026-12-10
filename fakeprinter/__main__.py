"""Command-line entry point.

    python3 -m fakeprinter --name <print name> --out <folder> --mode <supervised|automatic>

The three arguments the brief requires are the three without defaults; everything else is an
operational knob, because a printer that needs eight flags to print is not a product.

Exit codes, since this may be invoked by a job runner rather than a human:
    0  completed
    1  ended early (operator, or ctrl-c)
    2  usage error
    3  the dataset or the output location could not be used
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from . import DEFAULT_CSV_URL, __version__
from .printer import MODE_AUTOMATIC, MODE_SUPERVISED, PrintConfig, run_print
from .reader import SchemaError
from .summary import render_report

EXIT_OK = 0
EXIT_ENDED_EARLY = 1
EXIT_FATAL = 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python3 -m fakeprinter",
        description="FakePrinter - print a slice dataset to the filesystem.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  python3 -m fakeprinter -n bracket -o ./prints -m automatic\n"
            "  python3 -m fakeprinter -n bracket -o ./prints -m supervised --csv ./data.csv\n"
            "  python3 -m fakeprinter --generate-synthetic 2000000 --csv-out ./bench.csv\n"
        ),
    )

    # --- the three required product arguments ---
    parser.add_argument("-n", "--name", help="print name (becomes the output subfolder)")
    parser.add_argument("-o", "--out", help="destination output folder")
    parser.add_argument(
        "-m", "--mode", choices=(MODE_SUPERVISED, MODE_AUTOMATIC), help="print mode"
    )

    # --- data source ---
    parser.add_argument(
        "--csv",
        default=DEFAULT_CSV_URL,
        metavar="PATH_OR_URL",
        help=f"slice dataset; local path or http(s) URL (default: {DEFAULT_CSV_URL})",
    )
    parser.add_argument(
        "--limit", type=int, metavar="N", help="stop after N layers (useful for demos)"
    )

    # --- image acquisition ---
    parser.add_argument(
        "--no-images",
        action="store_true",
        help="skip image downloads entirely (offline runs and throughput benchmarks)",
    )
    parser.add_argument("--workers", type=int, default=4, help="concurrent image fetches (default 4)")
    parser.add_argument(
        "--prefetch",
        type=int,
        default=32,
        help="max images fetched ahead of the printer in automatic mode (default 32)",
    )
    parser.add_argument("--timeout", type=float, default=15.0, help="per-request timeout seconds")
    parser.add_argument("--retries", type=int, default=2, help="retries per transient failure")
    parser.add_argument(
        "--cache-dir",
        metavar="DIR",
        help="content-addressed image cache (default: <out>/<name>/.cache). "
        "Point several prints at one directory to share downloads between them.",
    )
    parser.add_argument(
        "--ca-bundle",
        metavar="PEM",
        help="CA bundle for https. Only needed if this host has no discoverable trust store; "
        "see fakeprinter/net.py for the search order.",
    )

    # --- output shaping ---
    parser.add_argument(
        "--shard-size",
        type=int,
        default=1000,
        help="layers per output subdirectory (default 1000)",
    )
    parser.add_argument("-q", "--quiet", action="store_true", help="suppress progress output")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="read, validate and summarise the dataset without writing anything - "
        "check a long print for defects before committing the machine to it",
    )

    # --- scale harness ---
    parser.add_argument(
        "--generate-synthetic",
        type=int,
        metavar="N",
        help="generate an N-row dataset in the challenge schema and exit",
    )
    parser.add_argument(
        "--csv-out", metavar="PATH", help="destination for --generate-synthetic"
    )

    parser.add_argument("--version", action="version", version=f"FakePrinter {__version__}")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.generate_synthetic is not None:
        return _generate(parser, args)

    missing = [
        flag for flag, value in (("--name", args.name), ("--out", args.out), ("--mode", args.mode))
        if not value
    ]
    if missing:
        parser.error(f"the following arguments are required: {', '.join(missing)}")

    if args.workers < 1 or args.prefetch < 1 or args.shard_size < 1:
        parser.error("--workers, --prefetch and --shard-size must be >= 1")

    config = PrintConfig(
        print_name=args.name,
        output_dir=Path(args.out),
        mode=args.mode,
        csv_source=args.csv,
        fetch_images=not args.no_images,
        workers=args.workers,
        prefetch=args.prefetch,
        timeout=args.timeout,
        retries=args.retries,
        limit=args.limit,
        cache_dir=Path(args.cache_dir) if args.cache_dir else None,
        quiet=args.quiet,
        shard_size=args.shard_size,
        ca_bundle=args.ca_bundle,
        dry_run=args.dry_run,
    )

    try:
        stats = run_print(config)
    except SchemaError as exc:
        print(f"fakeprinter: cannot read the dataset: {exc}", file=sys.stderr)
        return EXIT_FATAL
    except OSError as exc:
        print(f"fakeprinter: {exc}", file=sys.stderr)
        return EXIT_FATAL

    print()
    print(render_report(stats))
    if not args.dry_run:
        print(f"\n  Full record: {stats.output_dir}")
        print(f"  Machine-readable summary: {stats.output_dir}/summary.json")

    return EXIT_ENDED_EARLY if stats.ended_early else EXIT_OK


def _generate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from .synth import generate

    if not args.csv_out:
        parser.error("--generate-synthetic requires --csv-out PATH")
    if args.generate_synthetic < 1:
        parser.error("--generate-synthetic needs a positive row count")

    destination = generate(
        Path(args.csv_out), args.generate_synthetic, progress=None if args.quiet else sys.stderr
    )
    size_mb = destination.stat().st_size / (1024 * 1024)
    print(f"wrote {args.generate_synthetic:,} rows to {destination} ({size_mb:,.1f} MB)")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
