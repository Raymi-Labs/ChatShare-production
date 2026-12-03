"""Durable acceptance checks for the ChatShare mirror.

The suite is split by what each layer can actually prove:

  * `checks_protocol` (L1) drives the real credential handshake and the real
    HTTP/SSE protocol without a browser.
  * `checks_render` (L3) uses headless Playwright for the facts only a browser
    can establish: iframe DOM, the MessagePort handshake, CSP enforcement and
    reload behaviour.
  * `run` is the CLI.  L2 shells out to the repository's existing pytest
    suites instead of re-implementing their contracts.

Nothing here asserts on page body text.  An earlier PASS in this project was a
false positive because the page's own chrome and the typed prompt both
contained the keyword being searched for.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class CheckResult:
    """One assertion, with the evidence that justifies its verdict."""

    layer: str
    name: str
    ok: bool
    evidence: str = ""
    skipped: bool = False
    reason: str = ""

    def line(self) -> str:
        if self.skipped:
            return f"SKIP {self.layer} {self.name} reason={self.reason}" + (
                f" evidence={self.evidence}" if self.evidence else "")
        verdict = "PASS" if self.ok else "FAIL"
        return f"{verdict} {self.layer} {self.name}" + (
            f" evidence={self.evidence}" if self.evidence else "")

    def as_dict(self) -> dict:
        return {
            "layer": self.layer,
            "name": self.name,
            "verdict": "SKIP" if self.skipped else ("PASS" if self.ok else "FAIL"),
            "reason": self.reason,
            "evidence": self.evidence,
        }


@dataclass
class LayerReport:
    """All results from one layer, including an explicit precondition skip."""

    layer: str
    results: list[CheckResult] = field(default_factory=list)
    skip_reason: str = ""
    skip_evidence: str = ""
    duration: float = 0.0

    @property
    def failed(self) -> int:
        return sum(1 for result in self.results if not result.ok and not result.skipped)

    @property
    def skipped(self) -> int:
        return sum(1 for result in self.results if result.skipped)

    @property
    def passed(self) -> int:
        return sum(1 for result in self.results if result.ok and not result.skipped)

    @property
    def verdict(self) -> str:
        if self.failed:
            return "FAIL"
        if self.skip_reason and not self.results:
            return "SKIP"
        # A layer whose only executed check was a documented precondition skip
        # is a SKIP, not a PASS.  "No failures" is not the same as "proved".
        if self.results and all(result.skipped for result in self.results):
            return "SKIP"
        return "PASS"

    def verdict_line(self) -> str:
        if self.skip_reason and not self.results:
            return (f"VERDICT {self.layer} SKIP reason={self.skip_reason}"
                    + (f" evidence={self.skip_evidence}" if self.skip_evidence else "")
                    + f" duration={self.duration:.2f}s")
        if self.verdict == "SKIP":
            reasons = ",".join(sorted({result.reason for result in self.results
                                       if result.skipped and result.reason}))
            return (f"VERDICT {self.layer} SKIP reason={reasons or 'all_checks_skipped'} "
                    f"checks={len(self.results)} skipped={self.skipped} "
                    f"duration={self.duration:.2f}s")
        return (f"VERDICT {self.layer} {self.verdict} checks={len(self.results)} "
                f"passed={self.passed} failed={self.failed} skipped={self.skipped} "
                f"duration={self.duration:.2f}s")

    def as_dict(self) -> dict:
        return {
            "layer": self.layer,
            "verdict": self.verdict,
            "skip_reason": self.skip_reason,
            "duration": round(self.duration, 3),
            "checks": [result.as_dict() for result in self.results],
        }

