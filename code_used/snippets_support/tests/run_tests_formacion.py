# run_tests_formacion.py
"""
Run test_formacion.py and write two files for Kestra:

    test_results.json   summary consumed by the notification e-mail and the
                        stop_if_tests_failed task:
                        {all_passed, total, passed, failed, skipped, run_at,
                         exit_code, tests: [{name, passed, skipped, detail}]}
    test_report.txt     full pytest console output (attached to the e-mail)

Always exits 0 so the e-mail is still sent when tests fail; the flow decides
whether to stop by reading all_passed from test_results.json.
"""

import json
import subprocess
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

JUNIT_XML = "junit.xml"


def main() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "test_formacion.py",
         "-v", "-rA", "--tb=short", f"--junitxml={JUNIT_XML}"],
        capture_output=True,
        text=True,
    )
    report = proc.stdout + ("\n" + proc.stderr if proc.stderr else "")

    with open("test_report.txt", "w", encoding="utf-8") as fh:
        fh.write(report)
    print(report)

    tests = []
    try:
        root = ET.parse(JUNIT_XML).getroot()
        for case in root.iter("testcase"):
            name = f"{case.get('classname', '')}::{case.get('name', '')}".strip(":")
            failure = case.find("failure")
            if failure is None:
                failure = case.find("error")
            skipped = case.find("skipped")
            if failure is not None:
                detail = (failure.get("message", "") + "\n" + (failure.text or "")).strip()
                tests.append({"name": name, "passed": False, "skipped": False, "detail": detail[:4000]})
            elif skipped is not None:
                tests.append({"name": name, "passed": True, "skipped": True,
                              "detail": skipped.get("message", "")})
            else:
                tests.append({"name": name, "passed": True, "skipped": False, "detail": ""})
    except (FileNotFoundError, ET.ParseError) as e:
        tests.append({"name": "pytest", "passed": False, "skipped": False,
                      "detail": f"Could not read pytest results: {e}"})

    failed = sum(not t["passed"] for t in tests)
    skipped = sum(t["skipped"] for t in tests)
    # Exit codes 2-5 mean interrupted/internal/usage error/no tests collected.
    collection_ok = proc.returncode in (0, 1)
    if not collection_ok and failed == 0:
        tests.append({"name": "pytest", "passed": False, "skipped": False,
                      "detail": f"pytest exited with code {proc.returncode}; see test_report.txt"})
        failed += 1

    results = {
        "all_passed": failed == 0 and len(tests) > 0,
        "total": len(tests),
        "passed": len(tests) - failed - skipped,
        "failed": failed,
        "skipped": skipped,
        "exit_code": proc.returncode,
        "run_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "tests": tests,
    }
    with open("test_results.json", "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=2)

    print(f"\n{results['passed']} passed, {failed} failed, {skipped} skipped "
          f"(of {results['total']})")
    sys.exit(0)


if __name__ == "__main__":
    main()