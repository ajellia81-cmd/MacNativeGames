"""Invoke only the reviewed 32-byte callable in the protected Actions job."""

import os
from pathlib import Path
import re
import sys

WORKFLOW_REF = (
    "ajellia81-cmd/MacNativeGames/.github/workflows/"
    "totk-ios-private-range-probe.yml@refs/heads/main"
)


def main():
    expected = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "ajellia81-cmd/MacNativeGames",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REF_PROTECTED": "true",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW_REF": WORKFLOW_REF,
    }
    if sys.platform != "linux" or any(os.environ.get(key) != value for key, value in expected.items()):
        return 1
    if os.environ.get("RUNNER_DEBUG") == "1":
        return 1

    token = os.environ.pop("TOTK_PROBE_READ_TOKEN", "")
    repository = os.environ.pop("TOTK_PROBE_REPOSITORY", "")
    raw_release = os.environ.pop("TOTK_PROBE_RELEASE_ID", "")
    if (
        not token
        or any(character in token for character in "\r\n")
        or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository)
        or repository.split("/")[1] in (".", "..")
        or not re.fullmatch(r"[1-9][0-9]{0,18}", raw_release)
    ):
        return 1

    source = Path(__file__).resolve().parents[2] / "probe-source"
    sys.path.insert(0, str(source / "tools"))
    import probe_totk_release_range as reviewed

    release = int(raw_release)
    if release >= 2**63 or reviewed.LENGTH != 32:
        return 1

    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "totk-private-range-preflight",
    }
    draft = reviewed.api_json(f"/repos/{repository}/releases/{release}", headers, "Draft release")
    if not isinstance(draft, dict) or draft.get("id") != release or draft.get("draft") is not True:
        return 1

    # The reviewed callable verifies exact installation scope before reading
    # attachment metadata and accepts only the first 32 bytes on the wire.
    return 0 if reviewed.probe(token, repository, release) == 32 else 1


if __name__ == "__main__":
    try:
        status = main()
    except Exception:
        status = 1
    sys.exit(status)
