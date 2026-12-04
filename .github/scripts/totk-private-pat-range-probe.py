"""Check one approved draft attachment using a fine-grained PAT."""

import os
from pathlib import Path
import re
import sys
from urllib.parse import urlsplit

WORKFLOW_REF = (
    "ajellia81-cmd/MacNativeGames/.github/workflows/"
    "totk-ios-private-pat-range-probe.yml@refs/heads/main"
)
LENGTH = 32


def approved_id(name):
    value = os.environ.pop(name, "")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
        raise ValueError("Invalid approved ID")
    return int(value)


def main():
    expected = {
        "GITHUB_ACTIONS": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_REPOSITORY": "ajellia81-cmd/MacNativeGames",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REF_PROTECTED": "true",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_WORKFLOW_REF": WORKFLOW_REF,
        "TOTK_PAT_PROBE_MODE": "fine-grained-pat",
    }
    if sys.platform != "linux" or any(os.environ.get(key) != value for key, value in expected.items()):
        return 1
    if os.environ.get("RUNNER_DEBUG") == "1":
        return 1

    token = os.environ.pop("TOTK_PAT_PROBE_READ_TOKEN", "")
    repository = os.environ.pop("TOTK_PAT_PROBE_REPOSITORY", "")
    repository_id = approved_id("TOTK_PAT_PROBE_REPOSITORY_ID")
    release_id = approved_id("TOTK_PAT_PROBE_RELEASE_ID")
    asset_id = approved_id("TOTK_PAT_PROBE_ASSET_ID")
    if (
        not re.fullmatch(r"github_pat_[A-Za-z0-9_]+", token)
        or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repository)
        or repository.split("/")[1] in (".", "..")
    ):
        return 1

    source = Path(__file__).resolve().parents[2] / "probe-source"
    sys.path.insert(0, str(source / "games/totk/scripts"))
    from release_volume_reader import API, CDN, get, get_json, read_validated_range

    metadata_headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "totk-private-pat-range-probe",
    }

    # The owner verifies the PAT grant. This request verifies the target.
    repo_path = f"/repos/{repository}"
    repo = get_json(repo_path, metadata_headers)
    if (
        not isinstance(repo, dict)
        or repo.get("id") != repository_id
        or repo.get("full_name") != repository
        or repo.get("private") is not True
    ):
        return 1

    draft = get_json(f"{repo_path}/releases/{release_id}", metadata_headers)
    if not isinstance(draft, dict) or draft.get("id") != release_id or draft.get("draft") is not True:
        return 1
    assets = draft.get("assets")
    if not isinstance(assets, list):
        return 1
    matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("id") == asset_id]
    if len(matches) != 1:
        return 1
    asset = matches[0]
    name, size = asset.get("name"), asset.get("size")
    if (
        asset.get("state") != "uploaded"
        or not isinstance(name, str)
        or not re.fullmatch(r"[^/\\\r\n]+\.7z\.001", name, re.IGNORECASE)
        or type(size) is not int
        or not LENGTH < size < 2**31
    ):
        return 1

    range_headers = {
        "Range": f"bytes=0-{LENGTH - 1}",
        "Accept-Encoding": "identity",
        "User-Agent": metadata_headers["User-Agent"],
    }
    asset_headers = {**metadata_headers, **range_headers, "Accept": "application/octet-stream"}
    with get(API, f"{repo_path}/releases/assets/{asset_id}", asset_headers) as reply:
        if reply.status != 302:
            read_validated_range(reply, 0, LENGTH, size)
            return 0
        target = urlsplit(reply.getheader("Location") or "")
        if (
            target.scheme != "https"
            or target.netloc not in CDN
            or not target.path.startswith("/")
            or target.fragment
        ):
            return 1

    # Follow one GitHub-approved CDN redirect without forwarding the PAT.
    path = target.path + ("?" + target.query if target.query else "")
    with get(target.netloc, path, range_headers) as reply:
        read_validated_range(reply, 0, LENGTH, size)
    return 0


if __name__ == "__main__":
    try:
        status = main()
    except Exception:
        status = 1
    sys.exit(status)
