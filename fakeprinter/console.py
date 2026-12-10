"""Operator interaction: supervised pacing, error prompts, automatic-mode progress.

readline() rather than input(), because supervised mode has to work both interactively and
when driven by a pipe (a test harness, or `printf '\\n\\n' | fakeprinter`). readline() gives a
line from either, and "" at EOF, which is treated as a clean end-of-print rather than a crash.

Progress is throttled by wall time, not layer count: at 2,000,000 layers one println per layer
is 2,000,000 write syscalls to a possibly-serial console.
"""

from __future__ import annotations

import sys
import time
from enum import Enum
from typing import IO

from .models import SEVERITY_ERROR, LayerRecord


class Action(Enum):
    NEXT = "next"  # print this layer
    SKIP = "skip"  # discard this layer, advance
    AUTO = "auto"  # stop asking; finish the print unattended
    END = "end"  # stop the print here


class SupervisedConsole:
    """Drives the layer-by-layer loop and the ignore/end decision on errors."""

    HELP = (
        "  [return] print the next layer    s  skip this layer\n"
        "  a        switch to automatic     q  end FakePrint\n"
        "  h        show this help"
    )

    def __init__(self, stdin: IO[str] | None = None, stdout: IO[str] | None = None) -> None:
        self.stdin = stdin if stdin is not None else sys.stdin
        self.stdout = stdout if stdout is not None else sys.stdout
        # "Always ignore" is not in the brief, but the brief also specifies 2,000,000 slices:
        # at this dataset's 1.7% defect rate that is 34,000 prompts without an escape hatch.
        self.ignore_all = False
        self.interactive = getattr(self.stdin, "isatty", lambda: False)()

    # -- pacing --------------------------------------------------------------------------

    def banner(self, print_name: str, total_hint: str) -> None:
        self._say(f"\nFakePrint '{print_name}' - supervised mode ({total_hint})")
        self._say(self.HELP)
        if not self.interactive:
            self._say("  (stdin is not a terminal: reading advance keystrokes from the pipe)")
        self._say("")

    def wait_for_layer(self, record: LayerRecord) -> Action:
        """Block until the operator asks for the next layer."""
        while True:
            line = self._ask(f"  next: {record.label} > ")
            if line is None:  # EOF - the pipe ran dry or the operator sent ctrl-D
                return Action.END
            command = line.strip().lower()
            if command == "":
                return Action.NEXT
            if command in ("s", "skip"):
                return Action.SKIP
            if command in ("a", "auto", "automatic"):
                self._say("  switching to automatic mode for the remainder of the print.")
                return Action.AUTO
            if command in ("q", "e", "end", "quit"):
                return Action.END
            if command in ("h", "?", "help"):
                self._say(self.HELP)
                continue
            self._say(f"  unrecognised command {command!r}; press h for help.")

    def layer_printed(self, record: LayerRecord, image_note: str) -> None:
        height = "?" if record.height_um is None else f"{record.height_um} um"
        self._say(f"  printed {record.label:<12} {height:<9} {image_note}")

    # -- errors --------------------------------------------------------------------------

    def report_findings(self, record: LayerRecord) -> Action:
        """Show every finding on this layer, then ask the operator what to do.

        Returns NEXT to print anyway (the brief's "ignore") or END to stop. Only ERROR severity
        prompts; a cosmetic advisory should not halt the machine.
        """
        for finding in record.findings:
            marker = "ERROR" if finding.severity == SEVERITY_ERROR else "warn "
            self._say(f"  {marker} {finding.code}: {finding.message}")

        if not record.has_errors or self.ignore_all:
            return Action.NEXT

        while True:
            line = self._ask("  error on this layer - [i]gnore / [e]nd FakePrint / [a]lways ignore: ")
            if line is None:
                return Action.END
            choice = line.strip().lower()
            if choice in ("i", "ignore", ""):
                return Action.NEXT
            if choice in ("e", "end", "q", "quit"):
                return Action.END
            if choice in ("a", "always"):
                self.ignore_all = True
                self._say("  ignoring all further errors for this print.")
                return Action.NEXT
            self._say("  please answer i, e or a.")

    def _ask(self, prompt: str) -> str | None:
        """Write a prompt and read one line. None means EOF, i.e. end the print."""
        self.stdout.write(prompt)
        self.stdout.flush()
        line = self.stdin.readline()
        if line == "":
            self._say("\n  input closed; ending FakePrint.")
            return None
        if not self.interactive:
            # A pipe does not echo the operator's newline the way a terminal does, so supply
            # it or the prompt and the next line run together.
            self.stdout.write("\n")
        return line

    def _say(self, text: str) -> None:
        self.stdout.write(text + "\n")
        self.stdout.flush()


class ProgressReporter:
    """Time-throttled progress for automatic mode."""

    def __init__(self, stdout: IO[str] | None = None, *, interval: float = 0.2, quiet: bool = False) -> None:
        self.stdout = stdout if stdout is not None else sys.stdout
        self.interval = interval
        self.quiet = quiet
        self.interactive = getattr(self.stdout, "isatty", lambda: False)()
        self._last = 0.0
        self._dirty = False

    def update(self, layers: int, height_um: int, errors: int, force: bool = False) -> None:
        if self.quiet:
            return
        now = time.monotonic()
        if not force and now - self._last < self.interval:
            return
        self._last = now
        text = f"  printing... {layers:,} layers  {height_um / 1000:,.1f} mm  {errors:,} errors"
        if self.interactive:
            self.stdout.write("\r" + text.ljust(72))
        else:
            # \r in a log file produces one unreadable mega-line. Still throttled, so a
            # 2M-layer run emits tens of lines rather than 2M.
            self.stdout.write(text + "\n")
        self.stdout.flush()
        self._dirty = True

    def finish(self) -> None:
        if self._dirty and self.interactive:
            self.stdout.write("\n")
            self.stdout.flush()
        self._dirty = False
