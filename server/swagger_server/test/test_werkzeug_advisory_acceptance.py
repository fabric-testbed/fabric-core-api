"""Pins the accepted Werkzeug advisory to the conditions that make it acceptable.

GHSA-g6x2-hccm-hh4m / CVE-2026-102598: `werkzeug.security.safe_join` lets
Windows device names with an empty ADS marker (`NUL:`) through, so
`send_from_directory` can hang on Windows/NTFS. The fix is Werkzeug 3.1.9.
`connexion==2.14.2` caps Werkzeug below 2.3, so the alert was dismissed on
2026-11-11, and Werkzeug must be fixed or gone once Connexion is retired at
step 18 (core-api-plan.md step 18, "Dependency exit").

The vulnerable function IS reachable from the network today. Connexion
serves swagger-ui at `/ui/` through `flask.send_from_directory` with a
request-supplied filename. So the one property that makes the acceptance
sound is that every image runs Linux. The tests pin that property, plus two
narrower facts:

- every image's final stage is a Linux python-slim base;
- first-party code adds no further callers of the vulnerable helpers. This is
  a tripwire for new exposure only; it says nothing about the `/ui/` path;
- every locked Werkzeug is either still held by the Connexion cap or is at
  least the fixed version. Werkzeug also arrives through Flask-Migrate,
  Flask-SQLAlchemy and dev-group `schemathesis`, so it may outlive Connexion,
  but only at a fixed version.
"""

import os
import re
import tomllib

from packaging.version import Version

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
_FIXED = Version("3.1.9")
_CONNEXION_CAP = Version("2.3")


def _locked_werkzeug():
    with open(os.path.join(_REPO_ROOT, "uv.lock"), "rb") as f:
        packages = tomllib.load(f)["package"]
    return [Version(p["version"]) for p in packages if p["name"].lower() == "werkzeug"]


def _runtime_deps():
    with open(os.path.join(_REPO_ROOT, "pyproject.toml"), "rb") as f:
        deps = tomllib.load(f)["project"]["dependencies"]
    return {re.split(r"[\s<>=!~\[;@]", d, maxsplit=1)[0].lower() for d in deps}


def _final_from(dockerfile):
    with open(dockerfile) as f:
        froms = [line.split()[1] for line in f if line.upper().startswith("FROM ")]
    return froms[-1] if froms else None


def test_image_is_linux():
    # The compose stack builds every app service from the root Dockerfile.
    base = _final_from(os.path.join(_REPO_ROOT, "Dockerfile"))
    assert base and re.fullmatch(r"python:3\.\d+-slim(-\w+)?", base), (
        f"final image stage is {base!r}; the Werkzeug advisory acceptance "
        "assumes a Linux base -- re-assess GHSA-g6x2-hccm-hh4m"
    )


def test_no_new_first_party_callers_of_vulnerable_helpers():
    pattern = re.compile(r"\b(safe_join|send_from_directory)\b")
    hits = []
    for root in ("server/swagger_server", "server/fabric_api"):
        for dirpath, dirnames, files in os.walk(os.path.join(_REPO_ROOT, root)):
            dirnames[:] = [d for d in dirnames if d not in ("test", "__pycache__")]
            for name in files:
                if name.endswith(".py"):
                    path = os.path.join(dirpath, name)
                    with open(path, encoding="utf-8") as f:
                        if pattern.search(f.read()):
                            hits.append(os.path.relpath(path, _REPO_ROOT))
    assert not hits, f"app code now calls safe_join/send_from_directory: {hits}"


def test_every_locked_werkzeug_is_capped_or_fixed():
    connexion_present = "connexion" in _runtime_deps()
    for v in _locked_werkzeug():
        if v >= _FIXED and not v.is_prerelease:
            continue
        assert connexion_present and v < _CONNEXION_CAP, (
            f"werkzeug {v} is locked below {_FIXED} and is not explained by "
            "the connexion 2 cap: upgrade to >=3.1.9 (or drop it, step 18 "
            "dependency exit) and reopen Dependabot GHSA-g6x2-hccm-hh4m"
        )
