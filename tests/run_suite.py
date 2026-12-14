"""Run one CI job. Database tests are test_integration*.py plus the live reset probe."""

import argparse
import unittest
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("suite", choices=("unit", "integration"))
    integration = parser.parse_args().suite == "integration"
    tests = Path(__file__).resolve().parent
    modules = [
        ".".join(path.relative_to(tests.parent).with_suffix("").parts)
        for path in sorted(tests.rglob("test_*.py"))
        if path.name.startswith("test_integration") == integration
    ]
    if not modules:
        parser.error("No matching test modules")
    if integration:
        modules.insert(0, "tests.check_reset_guard")
    unittest.main(module=None, argv=["run_suite", "-v", *modules])


if __name__ == "__main__":
    main()
