from datetime import UTC, datetime, timedelta

import pytest

from scripts.check_locked_audit import check


LOCK = [{"name": "pillow", "version": "13.0.0"}, {"name": "pypdf", "version": "7.4.2"}]
CUTOFF = datetime(2027, 1, 11, 16, tzinfo=UTC)


@pytest.fixture
def report():
    rows = [dict(p, vulns=[]) for p in reversed(LOCK)]
    rows[1]["vulns"].append({"id": "CVE-2026-137940", "fix_versions": []})
    return {"dependencies": rows}


def test_only_unfixed_pillow_gets_a_visible_warning(report, capsys):
    check(LOCK, report, 1, CUTOFF - timedelta(seconds=1), lambda: "13.0.0")
    warning = capsys.readouterr().out
    assert "::warning::Pillow 13.0.0 CVE-2026-137940" in warning and "2027-01-12" in warning
    report["dependencies"][1]["vulns"].clear()
    check(LOCK, report, 0, CUTOFF, lambda: pytest.fail("clean audit should not query PyPI"))
    assert "::warning::" not in capsys.readouterr().out


@pytest.mark.parametrize("case", [
    "wrong-id", "package", "version", "known-fix", "new-release", "expired", "second",
    "omitted", "skipped", "malformed", "inconsistent", "scan-failed", "empty-failure",
])
def test_audit_fails_closed(report, case):
    packages = [p.copy() for p in LOCK]
    other, pillow = report["dependencies"]
    issue = pillow["vulns"][0]
    status = 1
    now = CUTOFF - timedelta(days=1)
    if case == "wrong-id":
        issue["id"] = "CVE-other"
    elif case in ("package", "version"):
        field = "name" if case == "package" else "version"
        pillow[field] = packages[0][field] = "different"
    elif case == "known-fix":
        issue["fix_versions"] = ["13.0.1"]
    elif case == "expired":
        now = CUTOFF
    elif case == "second":
        other["vulns"].append({"id": "CVE-other", "fix_versions": []})
    elif case == "omitted":
        report["dependencies"].remove(other)
    elif case == "skipped":
        other["skip_reason"] = "unavailable"
    elif case == "malformed":
        other["vulns"] = {}
    elif case == "inconsistent":
        status = 0
    elif case == "scan-failed":
        status = 2
    elif case == "empty-failure":
        pillow["vulns"].clear()
    with pytest.raises(ValueError):
        check(packages, report, status, now, lambda: "13.0.1" if case == "new-release" else "13.0.0")


def test_registry_failure_cannot_grant_exception(report):
    def unavailable():
        raise TimeoutError
    with pytest.raises(TimeoutError):
        check(LOCK, report, 1, CUTOFF - timedelta(days=1), unavailable)
