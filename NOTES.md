# print-layer-engine - design notes

The long-form engineering write-up behind [README.md](README.md). Python 3, standard library
only. Originally written for an embedded-software design challenge; the challenge brief and its
dataset are not part of this repository.

```
python3 -m fakeprinter --name <print name> --out <folder> --mode <supervised|automatic>
```

With no `--csv`, the printer reads the synthetic sample in `data/sample.csv`. `--csv` takes any
local path or http(s) URL in the same schema.

```bash
# automatic, on the bundled sample
python3 -m fakeprinter -n bracket -o ./prints -m automatic

# supervised, on any dataset in the same schema
python3 -m fakeprinter -n bracket -o ./prints -m supervised --csv ./my_slices.csv

# validate a long job before committing the machine to it - writes nothing
python3 -m fakeprinter -n bracket -o ./prints -m automatic --dry-run

# tests
python3 -m unittest discover tests
```

Requires Python 3.10 or newer (PEP 604 `X | Y` annotations). No pip install, no build step.

---

## Result on the original challenge dataset

The headline run against the 295-row dataset supplied with the challenge (streamed from its URL;
the dataset itself is not redistributed here).

```
+========================================================================+
| FakePrint Summary : bracket                                            |
+------------------------------------------------------------------------+
| Status                COMPLETE                                         |
+------------------------------------------------------------------------+
| TOTAL LAYER HEIGHT    59.000 mm                                        |
|                       (59000 um, summed as integers - exact)           |
|   excluding flagged   58.000 mm                                        |
+------------------------------------------------------------------------+
| Layers printed        295 of 295 rows processed                        |
| Reported print time   366d 1h 14m 50s                                  |
|   excluding flagged   1d 54m 22s                                       |
| Images                294 stored / 1 failed / 0 skipped                |
| Written to disk       3.5 MB                                           |
+------------------------------------------------------------------------+
| Layers with errors    5  (1.7%)                                        |
| Findings total        7                                                |
|                                                                        |
|   CODE                      SRC            N  LAYERS                   |
|  !TEMP_OUT_OF_RANGE         DATA           3  10-12                    |
|  !IMAGE_FETCH_FAILED        RUNTIME        1  195                      |
|   IMAGE_URL_SUSPICIOUS      VALIDATION     1  195                      |
|  !LAYER_TIME_IMPLAUSIBLE    VALIDATION     1  70                       |
|  !TIMED_OUT                 DATA           1  70                       |
+------------------------------------------------------------------------+
| Error map             .#......#...............#............            |
|                       # = error, . = clean   1 col = 8 layers          |
+========================================================================+
```

**All 295 rows of the challenge dataset are printed**, producing 295 layer records and 294
stored images (layer 195's asset is genuinely a 404 - see section 1). Total layer height
**59.000 mm**. Every seeded defect is reported.

Everything in sections 1-7 below describes this run. Section 8 is a **separate** exercise
against fabricated data, run only to measure the 2,000,000-slice design requirement, which the
295-row dataset cannot exercise. It is not part of printing the supplied data and the printer
does not depend on it.

---

## 1. What I read out of the dataset first

Before designing anything I checked what the 295 rows actually contain, because the defects
turned out to be the most informative part of the spec. They are not all the same kind of
problem, and a design that treats them as one kind gets two of them wrong:

| Class | How it is detected | Where it is in the data |
|---|---|---|
| **Declared** | read the `Layer Error` column | layers 10-12 `TEMP_OUT_OF_RANGE`, layer 70 `TIMED_OUT` |
| **Semantic** | range-check a well-formed value | layer 70's `Layer Time` is `525600min_0sec` - exactly one year |
| **Runtime** | try it and see | layer 195's url ends `id=777mph`, which returns **HTTP 404** |

Reading the error column alone finds four of the five. It misses that layer 70's duration is
physically impossible, and it misses layer 195 entirely - that row is marked `SUCCESS` and
looks perfect until you try to fetch the image.

So every `Finding` in the code carries a `source` of `DATA`, `VALIDATION` or `RUNTIME`, and the
summary breaks the totals down that way. The pipeline is
`read -> validate -> fetch -> write`, with findings accumulating at each stage and every stage
able to fail a layer without failing the print.

Also verified up front: the file behind the dataset URL is byte-identical to the local copy
provided (51,071 bytes), layer numbers are 1-295 with no gaps or
duplicates, no ragged rows, no empty cells, and every layer is 0.2 mm PLA at 210 C. Expected
total height: **59.000 mm**.

---

## 2. Third-party libraries: none, deliberately

Any library choice needed a justification. Mine is that the two obvious
candidates are both actively wrong for the stated target.

**pandas.** `pd.read_csv` on a 2,000,000-row version of this dataset materialises 18
object-dtype columns of Python strings - roughly 2-4 GB of interpreter objects for a 337 MB
file, because every cell becomes a separate `str` with ~49 bytes of overhead before its
payload. A CM4 has 1-8 GB of RAM shared with the GPU. This is not "slower on a Pi", it is
non-functional on a Pi. `csv.reader` over a line iterator holds one row at a time.

**requests.** Pulls in urllib3, certifi, charset-normalizer and idna. `urllib.request` covers
what is needed here (GET, timeout, custom CA store, read cap) and is already installed
everywhere Python is, which matters when the deployment story is "copy the directory onto an
ARM board".

**rich / tqdm / click.** The report has to be legible on a serial console and an ssh session
from a phone. Plain ASCII with no colour is the format that survives that; a dependency to
produce output that then has to degrade to ASCII anyway is a bad trade. `argparse` is fine.

What the stdlib-only rule buys concretely: deployment to the CM4 is `scp -r fakeprinter/`,
there is nothing to cross-compile, nothing to pin, and no wheel that might not have an
`aarch64` build.

One deliberate near-exception: `net.py` tries `import certifi` inside a `try/except ImportError`
when hunting for a CA bundle. It is not a dependency - the program is fully functional without
it - it is checked only because if it is already installed it is almost certainly the bundle
the operator's other tools already trust.

---

## 3. Designing for 2,000,000 slices

Every one of these is a place where the natural implementation is O(n) and the shipped one is
O(1). None of them are hypothetical - each is a data structure I had to consciously not build.

**Streaming read.** `reader.py` yields one `LayerRecord` at a time. Validation
(`printer._validated`) is a generator stage, not a pass over a list. Nothing between the file
and the writer ever holds two layers.

**Exact heights.** Heights are stored as **integer micrometres**, not float millimetres.
Adding `0.2` two million times in IEEE-754 does not give 400000.0; adding `200` two million
times gives exactly 400000000 um. `um_to_mm_str` formats with integer division and modulo, so
floating point is never involved at any point in the chain. Verified in
`TestHeightArithmetic`, and in the 2M run below, which reports `400000.000 mm` exactly.

**Sharded output.** 2,000,000 files in one directory is pathological on every filesystem.
Layers go into `layers/<layer//1000>/`, capping any directory at 2000 entries and any print at
2000 shards. The writer caches the last shard path, so 2,000,000 layers cost ~2,000 `mkdir`
calls rather than 2,000,000.

**Append-only manifest.** `manifest.jsonl` gets one compact line per layer, line-buffered. A
JSON array would have to be held in memory to be closed; JSONL is valid at every instant, so a
print killed by a power cut still leaves a readable record of everything completed. It is also
the natural basis for a `--resume` (see section 9).

**Bounded prefetch.** Image fetches run in a `ThreadPoolExecutor`, but submission is windowed:
at most 32 futures exist at once (`assets.iter_with_images`). Handing 2,000,000 items to an
executor queues 2,000,000 work items in RAM. Order is preserved strictly - a printer that
emits layer 8 before layer 5 because layer 5's image was slow is not a printer.

**Bounded statistics.** `RunStats` is running accumulators. Each error code keeps a count, a
first, a last and at most five example layer numbers - never the full set. The error map is a
60-bucket histogram that merges adjacent pairs and doubles its bucket width whenever the print
outgrows it, so it costs 60 ints for a 295-layer print and 60 ints for a 2,000,000-layer print.

**Capped assets.** A single image is read with a 32 MB ceiling. One mistaken URL pointing at
something enormous should not exhaust a 1 GB board.

**Throttled console.** Automatic-mode progress updates ~5x/second on a timer, not once per
layer. 2,000,000 `write` syscalls to a serial console is a measurable fraction of the run.

**No `pathlib.Path` on the per-layer path.** This one only showed up because I measured, and
it is the most interesting thing I found in the whole exercise.

The first full 2,000,000-layer write peaked at **189.7 MB** RSS, against ~25 MB for the
read-only path. Sampling the write path at 100k / 500k / 2M showed it growing linearly at
~84 bytes per layer. `tracemalloc` put 300,310 retained blocks - one per layer - at a single
line: CPython 3.12 `pathlib.py:404`, which is

```python
parsed = [sys.intern(str(x)) for x in rel.split(sep) if x and x != '.']
```

`pathlib` **interns every path component it parses**, and interned strings are never freed.
Each layer contributes unique components (`000001.json`, `000001.png`, the temp name, a cache
digest), so every `Path` built per layer permanently grows the interpreter's intern table. It
is invisible at 295 layers and it is ~170 MB at 2,000,000 - a linear leak in the exact
dimension the product is specified to scale in, on a board that may have 1 GB.

The fix is to build per-layer paths with `os.path.join` on plain `str`, which does no
interning. `Path` is still used for the handful of setup-time paths, where it is ergonomic and
bounded. After the change, Python heap at the end of a 500,000-layer print went from
**42.01 MB to 0.52 MB**, and RSS from 92.24 MB to 26.66 MB.

I have left the reasoning in a comment in `writer.py` rather than just fixing it quietly,
because "use `os.path.join` here" looks like a style regression to the next reader.

The measurements behind all of the above are in section 8, which uses fabricated data.

---

## 4. Designing for the Raspberry Pi CM4

Beyond the memory work above:

- **No compiled dependency**, so no cross-compilation and no `aarch64` wheel availability risk.
- **Sequential, atomic writes.** Every file is written to a temp path and `os.replace`d into
  position. On a machine an operator can switch off mid-layer, a reader never sees a half-file.
- **Trust store discovery** (`net.py`). This one came out of actually running the thing: on
  this Mac, all 295 image fetches failed with `CERTIFICATE_VERIFY_FAILED` while `curl` on the
  same box worked, because a python.org build ships an empty OpenSSL trust store. Raspberry Pi
  OS has the same shape of problem with a different answer (`/etc/ssl/certs/ca-certificates.crt`
  from the `ca-certificates` package). So the fetcher looks for a bundle in `SSL_CERT_FILE`,
  then certifi if present, then six platform locations, and if it finds nothing it says so
  **once**, with the fix, instead of emitting the same opaque SSL error 2,000,000 times. A
  printer that reports "all images failed" because of a misconfigured trust store, when the
  assets are all reachable, looks like a data problem and wastes an afternoon.
  Disabling verification was considered and rejected - this writes bytes from the public
  internet onto a device that may sit on a factory network.
- **Shared content-addressed cache.** `--cache-dir` can point several prints at one store, so
  a re-print of the same job downloads nothing.

---

## 5. Output layout

```
out/<print name>/
  print.json        run config, columns, host, settings - written before layer 1
  manifest.jsonl    one compact line per layer, appended and flushed
  errors.log        human-readable findings in print order
  summary.json      final statistics
  layers/
    000000/000001.json + 000001.png
    000000/000999.json + 000999.png
    000001/001000.json + 001000.png
  .cache/ab/<sha256 of url>.bin
```

Each `<layer>.json` contains the interpreted values, the findings, an image block, and
`source_fields` - **all 18 columns verbatim**. That verbatim copy is what guarantees the record holds
every value from the dataset even if the schema changes; the typed fields are
conveniences derived from it, not a replacement.

Two decisions worth stating:

**Images are named by layer number, not by the dataset's `file_name`.** `layer_200000.png`
is untrusted input from a CSV; using it as a path invites collisions and traversal. The layer
number is unique, sorts correctly, and maps to its shard by arithmetic. The original name is
preserved inside the JSON, so nothing is lost. The print name gets the same treatment -
`sanitize_name("../../etc/passwd")` yields `etc_passwd`.

**A missing image records *why* it is missing.** `"status": "unavailable"` means the fetch was
attempted and failed (the print is incomplete); `"status": "not_fetched"` means `--no-images`
was set (the print is fine). Collapsing those two into one absent field is how an incomplete
print gets shipped as a good one.

---

## 6. Modes

**Supervised.** Return prints the next layer; `s` skips one, `a` hands the rest to the machine,
`q` ends, `h` helps. When a layer carries an ERROR-severity finding the operator gets
`[i]gnore / [e]nd FakePrint / [a]lways ignore`. Warnings are shown but never block - a cosmetic
advisory should not halt a machine.

The `[a]lways ignore` option is not in the brief. It is there because the brief also specifies
2,000,000 slices: at this dataset's 1.7% defect rate that is 34,000 prompts, and a supervised
mode without an escape hatch is unusable at the size the product is specified for.

Supervised mode also works when stdin is a pipe (`printf '\n\n\n' | ...`), which is how the
end-to-end tests drive it. EOF is treated as a deliberate, clean end-of-print, not a crash. The
only difference on a pipe is that the console supplies the newline a terminal would have echoed,
so the transcript stays readable. Both paths were exercised: the piped one in the test suite,
the interactive one by driving the program over a real pty.

**Automatic.** Runs to completion regardless of data errors, as required. The findings are
still detected, logged and counted - the difference between the modes is *who gets asked*, not
*what gets noticed*.

**Both.** `Ctrl-C` is caught, the print record is finalised and the summary is still printed. A
printer must never lose the record of what it already printed.

---

## 7. Summary

Printed to the terminal and written to `summary.json`. Includes the required sum of layer
heights (in exact micrometres and formatted mm), plus layer/row counts, reported vs. wall-clock
time, image stored/cached/failed counts, bytes written, a per-code error table showing
severity, source and affected layers, and an error map - a 60-column view of where in the print
the defects fell.

Both height and reported print time are given twice, total and excluding flagged layers,
because on this dataset the difference is the point: one bad row (layer 70) turns a 24-hour
print into a 366-day one. A total that silently includes it is not useful.

Actual output for the supplied dataset:

```
+========================================================================+
| FakePrint Summary : demo                                               |
+------------------------------------------------------------------------+
| Status                COMPLETE                                         |
| Mode                  automatic                                        |
+------------------------------------------------------------------------+
| TOTAL LAYER HEIGHT    59.000 mm                                        |
|                       (59000 um, summed as integers - exact)           |
|   excluding flagged   58.000 mm                                        |
+------------------------------------------------------------------------+
| Layers printed        295 of 295 rows processed                        |
| Reported print time   366d 1h 14m 50s                                  |
|   excluding flagged   1d 54m 22s                                       |
| Images                294 stored (0 cached) / 1 failed / 0 skipped     |
| Written to disk       3.5 MB                                           |
+------------------------------------------------------------------------+
| Layers with errors    5  (1.7%)                                        |
| Findings total        7                                                |
|                                                                        |
|   CODE                      SRC            N  LAYERS                   |
|  !TEMP_OUT_OF_RANGE         DATA           3  10-12                    |
|  !IMAGE_FETCH_FAILED        RUNTIME        1  195                      |
|   IMAGE_URL_SUSPICIOUS      VALIDATION     1  195                      |
|  !LAYER_TIME_IMPLAUSIBLE    VALIDATION     1  70                       |
|  !TIMED_OUT                 DATA           1  70                       |
+------------------------------------------------------------------------+
| Error map             .#......#...............#............            |
|                       # = error, . = clean   1 col = 8 layers          |
+========================================================================+
```

Seven findings across five layers: layer 195 is counted twice on purpose, once as the
validator's advisory guess about the short Drive id and once as the runtime 404 that confirmed
it. Prediction and confirmation are different facts and the report keeps them separate.

---

## 8. Scale testing - a separate exercise, against fabricated data

**Nothing in this section involves the supplied dataset.** The print in "Result" above is the
deliverable; this is a test rig for the one requirement that print cannot exercise.

The challenge combined two requirements that pull against each other: print the supplied
295-row dataset, and be designed to handle up to **2,000,000 slices** per print.

The supplied file has 295 rows. There is no way to demonstrate behaviour at 2,000,000 with it -
you can only assert the design scales and hope. So `synth.py` fabricates a dataset of any size
in the same 18-column schema, and the claims become measurements anyone can reproduce:

```bash
python3 -m fakeprinter --generate-synthetic 2000000 --csv-out ./bench2m.csv    # 337 MB
/usr/bin/time -l python3 -m fakeprinter -n bench -o ./out -m automatic \
    --csv ./bench2m.csv --no-images -q
```

The generator reads no input - it writes rows from a `for` loop over literals. It cannot
modify, replace or contaminate the supplied dataset, and a normal print never loads it (the
import in `__main__.py` is lazy, inside the `--generate-synthetic` branch).

MacBook (Apple silicon), APFS, `--no-images`, 2,000,000 rows with 1.1% seeded defects. Peak RSS
from `/usr/bin/time -l`:

| Run | Layers | Peak RSS | Wall | Throughput |
|---|---|---|---|---|
| `--dry-run` (read + validate + summarise) | 10,000 | 24.25 MB | 0.2 s | 77,279 layers/s |
| `--dry-run` | **2,000,000** | **24.30 MB** | 22.5 s | 88,881 layers/s |
| full write | 100,000 | 23.92 MB | 17.7 s | 5,636 layers/s |
| full write | **2,000,000** | **24.23 MB** | 364.5 s | 5,486 layers/s |

**A 200x increase in slice count costs well under 1 MB**, on both the read-only and the
full-write path. Throughput is flat too - there is no per-layer cost that grows with the print.
The 2M run reported its total height as `400000.000 mm` exactly (400 m of 0.2 mm layers), which
is the integer-micrometre arithmetic paying off: the float equivalent does not land on a round
number.

These are the figures *after* the `pathlib` fix in section 3. Before it, the same 2M write
peaked at 189.7 MB and took 442.4 s - **that bug was invisible at 295 layers and would have
shipped.** It is the concrete reason this section exists.

The write figures also confirm the filesystem argument empirically: 100,000 layers hold
111.4 MB of JSON but occupy **399 MB** on disk. That 3.6x amplification is 4 KB block slack on
small files - at 2M layers, 2.1 GB of data occupies about 8 GB. It is why section 9 proposes a
packed container for real 2M jobs.

Image dedup, on a 5,000-layer synthetic print where every row shares one URL: 4,972 images
stored, **1 file in the cache**. (Four downloads happened rather than one - eight workers all
missed the empty cache in the first instant. The atomic-rename store makes that race harmless,
and it is bounded by the worker count, not the print length.)

---

## 9. Assumptions, and what I would do next

**Assumptions** (all thresholds live in one dict, `validate.LIMITS`, so they can be retuned
without reading any other file):

- Layer height 10-1000 um; layer time 1 s - 1 h; extrusion 150-300 C; bed 0-120 C; speed
  1-500 mm/s; infill and fan 0-100%; overhang 0-90 deg; shell 0.1-20 mm; Z-offset +/-1 mm.
- Only `Layer Number` and `Layer Height` are required columns. Everything else is preserved
  verbatim but optional, so a schema change does not break the printer. Unknown columns are
  carried through untouched.
- "Ignore" means print the layer anyway; "end FakePrint" means do not print the offending layer
  and stop.
- A Google Drive id shorter than 20 chars is *suspicious*, not invalid. It is a heuristic about
  a third party's id format, so it warns and the fetch still happens - if that format ever
  changes, a heuristic with the power to veto downloads would silently stop fetching good
  images. The network stays the authority on reachability.
- Fetched bytes are validated by magic number, not status code. Drive answers a missing file
  with HTTP 200 and an HTML interstitial; trusting the code writes a web page to disk as a PNG.
- 404 is not retried. Retrying a definitively-absent asset three times turns one wasted request
  into three - at 2M layers and a 1% bad-URL rate, 40,000 pointless round trips.

**Next, in priority order:**

1. **`--resume`.** The manifest already makes this cheap: read the last line, skip to that
   layer, continue. A 2,000,000-slice print is a multi-hour job and restarting it from zero
   after an interruption is the worst property this program currently has.
2. **A packed output container.** The measured 3.6x block-slack amplification means a real 2M
   print occupies ~8 GB on disk for 2.1 GB of data. An append-only blob plus a fixed-width
   offset index would remove that
   and turn 4,000,000 file creates into sequential writes - a large win on eMMC. I chose the
   sharded tree for this submission because it is inspectable with `ls` and `cat`, which
   matters more for a reviewer than 8 GB does for a demo. In a real product I would ship the
   container and a small reader tool.
3. **Backpressure from a real print head.** The pacing here is `input()` or "as fast as
   possible". Real hardware would supply a "layer complete" signal, which is a natural fit for
   the same bounded-window prefetch already in `assets.py`.
4. **Structured logging** (JSONL to a file, level-filtered), so a fleet of printers is
   greppable. Currently `errors.log` is human-first.
5. **Asset pre-staging.** At 2M slices, fetching images over a WAN is ~27 hours and dominates
   everything. The `ImageFetcher` interface is already the seam for a local/NFS/USB provider;
   `PrintConfig.fetcher` is the injection point the tests use.

---

## 10. Layout

```
fakeprinter/
  __init__.py    design overview, version, default dataset path
  __main__.py    CLI, argument validation, exit codes
  models.py      LayerRecord, Finding, the three error sources, exact um -> mm formatting
  reader.py      streaming CSV ingest (local path or URL), ragged-row tolerance
  validate.py    LIMITS thresholds and the semantic rules
  assets.py      ImageFetcher, content-addressed cache, bounded ordered prefetch
  writer.py      sharded output tree, atomic writes, JSONL manifest
  summary.py     RunStats accumulators, rebucketing histogram, ASCII report
  console.py     supervised pacing, error prompts, throttled progress
  net.py         shared TLS context and CA-bundle discovery
  synth.py       synthetic dataset generator for the scale benchmark
  printer.py     the engine that wires it together
tests/
  test_fakeprinter.py    42 tests, fully offline
data/
  sample.csv             295-row synthetic dataset (synth.py)
  sample_layer.png       the image every sample row points at
```

Checked by hand as well as by the suite: a print with no network (every fetch fails, every
layer still written, print completes), a header-only dataset (no crash, no division by zero),
supervised mode over a real pty, and a dataset streamed over https.

Exit codes: `0` completed, `1` ended early (operator or Ctrl-C), `2` usage error, `3` the
dataset or output location could not be used.
