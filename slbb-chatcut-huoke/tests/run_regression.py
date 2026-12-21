#!/usr/bin/env python3
"""Run offline checks and save a new evidence report outside the Skill directory."""

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
from pathlib import Path
import sys
import unittest

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]


class EvidenceResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.checks = []

    def addSuccess(self, test):
        super().addSuccess(test)
        self.checks.append({"test": test.id(), "status": "passed"})

    def addFailure(self, test, err):
        super().addFailure(test, err)
        self.checks.append({"test": test.id(), "status": "failed"})

    def addError(self, test, err):
        super().addError(test, err)
        self.checks.append({"test": test.id(), "status": "error"})

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        self.checks.append({"test": test.id(), "status": "skipped", "reason": reason})


def source_hashes():
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(ROOT.rglob("*")) if p.is_file() and p.suffix in {".py", ".md"}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    report = args.report.expanduser().resolve()
    if report.is_relative_to(ROOT) or report.exists():
        parser.error("Use a new report path outside the Skill directory; existing files are preserved")
    hashes = source_hashes()
    log = io.StringIO()
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), pattern="test_*.py")
    result = unittest.TextTestRunner(stream=log, verbosity=2, resultclass=EvidenceResult).run(suite)
    after = source_hashes()
    changed = sorted(path for path in hashes.keys() | after.keys() if hashes.get(path) != after.get(path))
    complete = (result.wasSuccessful() and result.testsRun > 0
                and len(result.checks) == result.testsRun
                and all(check["status"] == "passed" for check in result.checks) and not changed)
    evidence = {
        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
        "skill": ROOT.name, "source_sha256": hashes,
        "source_changed_during_run": changed,
        "automated_validation": "passed" if complete else "failed_or_incomplete",
        "tests_run": result.testsRun, "checks": result.checks, "log": log.getvalue(),
        "scope": "Synthetic media and isolated workflow state; no ChatCut or real media editing",
        "ai_assessment": "not_performed_by_this_runner",
        "human_confirmation": "not_performed_by_this_runner",
        "unverified": ["real ChatCut editing", "caption and audio review", "WorkBuddy execution"],
    }
    report.parent.mkdir(parents=True, exist_ok=True)
    with report.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n")
    if json.loads(report.read_text(encoding="utf-8")) != evidence:
        raise OSError("Regression report readback mismatch")
    sys.stderr.write(log.getvalue())
    print(json.dumps({"report": str(report), "automated_validation": evidence["automated_validation"],
                      "tests_run": result.testsRun}, ensure_ascii=False))
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
