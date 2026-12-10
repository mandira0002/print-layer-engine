# print-layer-engine

Streaming layer-processing engine for a simulated 3D printer. Parses and validates per-layer print data, handles malformed input, and scales to 2,000,000 layers with constant memory on a Raspberry Pi CM4. Pure Python, standard library only, fully tested.

## Overview

The engine (the `fakeprinter` package) is a simulated 3D-printer pipeline in pure Python. It streams a per-layer slice dataset (CSV), validates every layer, downloads each layer's preview image, and writes a crash-safe print record to disk, then prints a summary of total layer height, timing and every defect it found.

It was built for an embedded-software design challenge with two hard constraints: it must scale to **2,000,000 slices per print**, and it must be able to run on a **Raspberry Pi CM4**. Both are measured, not just claimed: a 2,000,000-layer print peaks at **24 MB of RAM**, the same as a 10,000-layer one, and it has been run on real hardware, a **Raspberry Pi 3B+**, where a 2,000,000-layer run peaked at **23.3 MB**.

**Highlights**

- Standard library only. Deploying to an ARM board is `scp -r fakeprinter/`.
- Constant memory at any print size: streaming reads, bounded prefetch, bounded statistics.
- Exact height totals using integer micrometres, so 2M layers of 0.2 mm sum to exactly 400000.000 mm.
- Crash-safe output: atomic file writes and an append-only JSONL manifest.
- Supervised and automatic modes, with defects classified as declared, semantic or runtime.
- Found and fixed a memory leak in CPython's `pathlib` interning that only appears at scale.
- Verified on a Raspberry Pi 3B+ (an older, slower board than the CM4 target): 2M layers in 23.3 MB of RAM, and the whole test suite passes in about a second.
- 44 offline unit and end-to-end tests.

### Sample output

`python3 -m fakeprinter -n bracket -o ./prints -m automatic` on the bundled synthetic sample (`data/sample.csv`, 295 layers with seeded defects):

```
+========================================================================+
| FakePrint Summary : bracket                                            |
+------------------------------------------------------------------------+
| Status                COMPLETE                                         |
| TOTAL LAYER HEIGHT    59.000 mm                                        |
|                       (59000 um, summed as integers - exact)           |
|   excluding flagged   58.000 mm                                        |
| Layers printed        295 of 295 rows processed                        |
| Images                293 stored (289 cached) / 2 failed / 0 skipped   |
| Layers with errors    5  (1.7%)                                        |
|   CODE                      SRC            N  LAYERS                   |
|  !IMAGE_FETCH_FAILED        RUNTIME        2  42, 271                  |
|  !LAYER_TIME_IMPLAUSIBLE    VALIDATION     2  58, 265                  |
|  !TIMED_OUT                 DATA           2  58, 265                  |
|  !TEMP_OUT_OF_RANGE         DATA           1  30                       |
| Error map             # = error, . = clean   1 col = 8 layers          |
|   ...#.#.#.........................#...                                |
+========================================================================+
```

## How I solved it

**The problem, in short:** build a "fake printer" that reads a CSV of per-layer print data, outputs every layer (data plus image) to disk, supports a supervised mode and an automatic mode, and reports a summary with the total layer height. It had to be designed to handle up to 2,000,000 layers per print and to run on a small board like a Raspberry Pi CM4.

1. **Studied the data before writing code.** I checked all 295 rows: layer numbers 1-295 with no gaps, no empty cells, every layer 0.2 mm PLA, so the expected total is 59.000 mm. That gave me a known answer to test against.
2. **Classified the defects.** Some bad layers were flagged in the error column, one had a physically impossible one-year layer time, and one looked perfect but its image link returned 404. I designed findings around those three sources (data, validation, runtime) so none would be missed.
3. **Chose the standard library over pandas and requests.** I estimated memory for a 2M-row file and found pandas would need 2-4 GB, more than a CM4 may have. `csv`, `urllib` and `argparse` covered everything with zero install steps on the board.
4. **Designed the pipeline as streaming stages.** read, validate, fetch, write, each a generator handling one layer at a time, with every stage able to flag a layer without stopping the print.
5. **Made the numbers exact.** I stored heights as integer micrometres instead of float millimetres, so the total never drifts no matter how many layers are summed.
6. **Made the output survive a power cut.** Atomic temp-file-then-rename writes, an append-only JSONL manifest, and output sharded into folders of 1,000 layers.
7. **Built the two modes.** Supervised mode prompts on errors with ignore, end, or always-ignore (needed because 2M layers could mean tens of thousands of prompts). Automatic mode runs to the end but still logs every finding.
8. **Tested it.** I wrote 39 offline tests (now 44) with a fake image fetcher, including end-to-end prints driven through a pipe.
9. **Measured at 2,000,000 layers.** The real dataset has only 295 rows, so I wrote a synthetic data generator and benchmarked 2M-layer prints.
10. **Found and fixed a hidden memory leak.** The first 2M run used 189.7 MB and grew with every layer. Using `tracemalloc`, I traced it to `pathlib` interning path strings, switched to `os.path.join`, and memory dropped to a flat 24 MB.
11. **Fixed a real-world failure.** On my Mac every image download failed with a certificate error even though `curl` worked. I added trust-store discovery that finds the system's CA bundle and gives one clear message if none exists, rather than turning off TLS checks.
12. **Wrote up assumptions and next steps.** All thresholds are in one place, and the priorities for a real product are listed under Possible extensions.
13. **Fixed a duplicate-layer bug found in review.** Output files are named by layer number, so two rows with the same number made the second overwrite the first: the summary said 3 layers but only 2 were on disk. The validator already flagged the repeat, but automatic mode still prints it. Now a repeated layer is stored as `000002_dup1.json` instead, the manifest records which file each row went to, and a regression test checks that files on disk always match the summary.

## Design decisions

Every layer flows through four streaming stages, and each stage can flag a layer without failing the print.

```
CSV (file or URL) -> read -> validate -> fetch image -> write -> summary
                     one row   range      bounded,      atomic,
                     at a time checks     ordered       sharded
```

### Three kinds of defect

A defect can be visible in three different ways, so every finding records where it came from.

| Source | How it is caught | Example in the original challenge dataset |
| --- | --- | --- |
| DATA | The row's own error column | Layers 10-12 report a temperature fault |
| VALIDATION | Range-checking a well-formed value | Layer 70 claims a one-year layer time |
| RUNTIME | Trying it | Layer 195 looks clean, but its image returns HTTP 404 |

Reading only the error column would miss two of the five bad layers.

### Scaling to 2,000,000 slices

- **Streaming everywhere.** The reader yields one layer at a time; nothing holds two layers in memory.
- **Integer micrometres.** Heights are summed as integers, so the total is exact. Adding 0.2 two million times in floating point is not.
- **Sharded output.** Layers go into `layers/<n // 1000>/`, so no directory holds more than 1,000 layers.
- **Append-only manifest.** `manifest.jsonl` is valid after every line, so a power cut still leaves a readable record.
- **Bounded prefetch.** At most 32 image downloads are in flight, and layers are always written in order.
- **Bounded statistics.** Each error code keeps a count and five examples; the error map is a fixed 60-bucket histogram.
- **Throttled console.** Progress updates about 5 times a second instead of once per layer.

### The pathlib leak

The first 2M-layer run peaked at **189.7 MB**, growing about 84 bytes per layer. `tracemalloc` traced it to CPython's `pathlib`, which interns every path component it parses, and interned strings are never freed. Switching the per-layer paths to `os.path.join` cut a 500,000-layer run's Python heap from **42 MB to 0.5 MB**. The bug is invisible at 295 layers and would have shipped without the scale test.

### Built for a Raspberry Pi CM4

- **No third-party dependencies.** pandas would need 2-4 GB to load a 2M-row file; `csv.reader` needs one row. `urllib` replaces requests, and plain ASCII output works over a serial console.
- **Atomic writes.** Every file is written to a temp path and renamed into place, so a reader never sees half a file.
- **Trust-store discovery.** The image fetcher looks for a CA bundle in several standard places and explains the fix once if none is found. TLS verification is never disabled.
- **Shared image cache.** `--cache-dir` lets several prints share one content-addressed store.

### Safe handling of untrusted input

- Output files are named by layer number, not by the CSV's file name, which prevents collisions and path traversal.
- A repeated layer number never overwrites an earlier layer: the repeat is flagged as `LAYER_SEQUENCE_BROKEN` and stored as `<n>_dup1`, `<n>_dup2`, and so on, so every printed row is on disk.
- Downloaded bytes are checked by their PNG magic number, because some hosts answer a missing file with HTTP 200 and an HTML page.
- A missing image records why: `unavailable` (fetch failed) versus `not_fetched` (`--no-images`).

## Getting started

Requires **Python 3.10 or newer**. There is nothing to install and no build step.

```bash
git clone https://github.com/mandira0002/print-layer-engine.git
cd print-layer-engine

# Automatic mode: print every layer without stopping
python3 -m fakeprinter -n bracket -o ./prints -m automatic --csv ./data/sample.csv

# Supervised mode: press Enter for each layer, decide on each error
python3 -m fakeprinter -n bracket -o ./prints -m supervised --csv ./data/sample.csv

# Check a long job for defects without writing anything
python3 -m fakeprinter -n bracket -o ./prints -m automatic --csv ./data/sample.csv --dry-run

# Run offline (skip image downloads)
python3 -m fakeprinter -n bracket -o ./prints -m automatic --csv ./data/sample.csv --no-images
```

### Supervised controls

| Key | Action |
| --- | --- |
| Enter | Print the next layer |
| `s` | Skip one layer |
| `a` | Hand the rest of the print to automatic mode |
| `q` | End the print |
| `i` / `e` / `a` at an error | Ignore it, end the print, or always ignore |

Ctrl-C in either mode still finalises the record and prints the summary.

### Useful options

| Option | Purpose |
| --- | --- |
| `--csv PATH_OR_URL` | Local file or http(s) URL of the slice dataset |
| `--limit N` | Stop after N layers |
| `--workers N` / `--prefetch N` | Concurrent downloads (default 4) and look-ahead window (default 32) |
| `--cache-dir DIR` | Shared image cache across prints |
| `--ca-bundle PEM` | CA bundle if the host has no discoverable trust store |
| `--shard-size N` | Layers per output folder (default 1000) |
| `-q` | Quiet: summary only |

Exit codes: `0` completed, `1` ended early, `2` usage error, `3` dataset or output folder unusable.

### Output layout

```
prints/<print name>/
  print.json       run config, written before layer 1
  manifest.jsonl   one line per layer, flushed as it goes
  errors.log       human-readable findings
  summary.json     final statistics
  layers/000000/000001.json + 000001.png
  layers/000000/000002_dup1.json            (only if a layer number repeats)
  .cache/          content-addressed image cache
```

Each layer's JSON holds the parsed values, its findings, image status, and every original CSV column verbatim, so unknown or new columns are never lost.

### Project layout

| File | Role |
| --- | --- |
| `__main__.py` | CLI, argument checks, exit codes |
| `printer.py` | Engine that wires the stages together |
| `reader.py` | Streaming CSV ingest from a path or URL |
| `validate.py` | Thresholds (`LIMITS`) and semantic rules |
| `assets.py` | Image fetcher, cache, bounded ordered prefetch |
| `writer.py` | Sharded tree, atomic writes, JSONL manifest |
| `summary.py` | Running statistics and the ASCII report |
| `console.py` | Supervised prompts and throttled progress |
| `net.py` | TLS context and CA-bundle discovery |
| `models.py` | Layer and finding types, exact unit formatting |
| `synth.py` | Synthetic dataset generator for scale tests |
| `data/sample.csv` | 295-row synthetic dataset, the default input |
| `NOTES.md` | Long-form design notes and measurements |

## Testing

The suite has 44 tests, runs fully offline in under a second, and needs no test framework beyond `unittest`.

```bash
python3 -m unittest discover tests
```

It covers messy CSV input (ragged rows, BOMs, bad layer numbers), validation rules, exact height arithmetic, path sanitising, sharding, image checks and caching, prefetch ordering, bounded statistics, duplicate layer numbers, and end-to-end prints in both modes (supervised mode is driven through a pipe). Image downloads are replaced by an injected fake fetcher, so no test touches the network.

Also checked by hand: a print with no network at all, a header-only dataset, supervised mode over a real terminal, and a dataset streamed from a URL.

### Scale benchmark

The sample dataset has only 295 rows, so a generator builds synthetic datasets of any size in the same schema.

```bash
python3 -m fakeprinter --generate-synthetic 2000000 --csv-out ./bench2m.csv   # about 337 MB
/usr/bin/time -l python3 -m fakeprinter -n bench -o ./out -m automatic \
    --csv ./bench2m.csv --no-images -q
```

Measured on an Apple silicon MacBook (APFS, `--no-images`):

| Run | Layers | Peak RSS | Wall time | Throughput |
| --- | --- | --- | --- | --- |
| Dry run | 10,000 | 24.25 MB | 0.2 s | 77,279 layers/s |
| Dry run | 2,000,000 | 24.30 MB | 22.5 s | 88,881 layers/s |
| Full write | 100,000 | 23.92 MB | 17.7 s | 5,636 layers/s |
| Full write | 2,000,000 | 24.23 MB | 364.5 s | 5,486 layers/s |

A 200x larger print costs well under 1 MB more memory, and throughput stays flat. Before the `pathlib` fix, the same 2M write peaked at 189.7 MB and took 442.4 s.

#### On a Raspberry Pi 3B+

The same benchmark on a Raspberry Pi 3B+ running Debian 13 and Python 3.13, an older and slower board than the CM4 the design targets. All tests pass in about 1 second, and the sample print matches the output above (59.000 mm) with a 27 MB peak.

| Run on Pi 3B+ | Peak RAM | Time | Speed |
| --- | --- | --- | --- |
| 2M layers, dry run | 23.3 MB | 5.6 min | 5,956 layers/s |
| 100k layers, full disk write | 23.6 MB | 2.0 min | 831 layers/s |

A 10,000-layer run peaked at 23.2 MB, so memory stays flat from 10k to 2M layers on the Pi too, and the 2M height total was exact at `400000.000 mm`.

A full 2M-layer disk write was not run: the SD card has only about 1.75 million free inodes, fewer than the 2 million layer files a 2M print creates (4 million with images). That is a real-hardware case for the packed output container under Possible extensions. The CPU warmed to 64.5 °C and throttled slightly during the runs, so these speeds are conservative.

## Possible extensions

In priority order:

1. **Resume an interrupted print.** The manifest already records every finished layer, so `--resume` only needs to read its last line and continue. A 2M-slice print is a multi-hour job.
2. **Packed output container.** Small files waste 4 KB blocks: 100,000 layers hold 111 MB of JSON but use 399 MB of disk. On the Pi 3B+ a 2M print would also run out of inodes before it ran out of space. An append-only blob plus an offset index would remove that and turn 4 million file creates into sequential writes, which matters on eMMC.
3. **Real printer backpressure.** Replace keypress or as-fast-as-possible pacing with a "layer complete" signal from hardware, reusing the existing prefetch window.
4. **Structured logging.** JSONL logs with levels, so a fleet of printers can be searched.
5. **Local asset staging.** Fetching 2M images over a WAN takes about 27 hours. The `ImageFetcher` interface is already the seam for a local, NFS or USB provider.

## Assumptions

All validation thresholds live in one dict, `validate.LIMITS`. Only `Layer Number` and `Layer Height` are required columns; anything else is optional and passed through. A suspicious image URL only warns, because the network, not a heuristic, decides whether an image exists. HTTP 404s are not retried.

## Background

I built this as my solution to an embedded-software design challenge, then extended it with the scale benchmark and the write-up above. The challenge's brief and dataset are not included in this repository; `data/sample.csv` is synthetic data generated by `synth.py`.
