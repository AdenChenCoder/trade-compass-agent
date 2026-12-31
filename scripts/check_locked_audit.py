"""Validate complete pip-audit coverage, including the temporary Pillow exception."""
from collections import Counter
from datetime import datetime
import json
from pathlib import Path
import sys
import tomllib
from urllib.request import urlopen
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")
EXPIRES = datetime(2027, 1, 12, tzinfo=SHANGHAI)
PILLOW = ("pillow", "13.0.0", "CVE-2026-137940")


def latest_pillow():
    with urlopen("https://pypi.org/pypi/pillow/json", timeout=15) as response:
        return json.load(response)["info"]["version"]


def check(packages, report, status, now, latest=latest_pillow):
    """Never waive a scanner failure, an incomplete scan, or a second finding."""
    dependencies = report["dependencies"]
    expected = Counter((p["name"], p["version"]) for p in packages)
    actual = Counter((p["name"], p["version"]) for p in dependencies)
    if not expected or expected != actual or any("skip_reason" in p for p in dependencies):
        raise ValueError("pip-audit did not cover every locked package")
    findings = []
    for p in dependencies:
        if not isinstance(p["vulns"], list):
            raise ValueError("Invalid pip-audit result")
        for issue in p["vulns"]:
            key = (p["name"], p["version"], issue["id"])
            print(*key, "fix versions:", issue["fix_versions"])
            findings.append((key, issue["fix_versions"]))
    if status == 0 and not findings:
        print(f"Checked {len(dependencies)} dependencies, no known vulnerabilities")
        return
    if status != 1 or findings != [(PILLOW, [])]:
        raise ValueError("Unapproved vulnerability or failed audit")
    # ImageMath is not used by the application. Remove the exception on upgrade.
    if now >= EXPIRES or latest() != PILLOW[1]:
        raise ValueError("Pillow exception expired or a new release is available")
    print("::warning::Pillow 13.0.0 CVE-2026-137940 remains unresolved. "
          "Temporary ImageMath exception expires 2027-01-12 00:00 Asia/Shanghai.")


if __name__ == "__main__":
    lock, result, code = sys.argv[1:]
    check(tomllib.loads(Path(lock).read_text())["packages"],
          json.loads(Path(result).read_text()), int(code), datetime.now(SHANGHAI))
