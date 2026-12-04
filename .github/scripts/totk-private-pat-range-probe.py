"""Check one approved draft attachment using a fine-grained PAT."""

from contextlib import contextmanager
from enum import IntEnum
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


class Stage(IntEnum):
    CONTEXT = 10
    CONFIGURATION = 11
    VALIDATOR_IMPORT = 12
    REPOSITORY = 13
    DRAFT = 14
    ATTACHMENT = 15
    ASSET_REQUEST = 16
    REDIRECT = 17
    CDN_REQUEST = 18
    RANGE_RESPONSE = 19


class ProbeFailure(Exception):
    pass


@contextmanager
def classify(stage):
    try:
        yield
    except ProbeFailure:
        raise
    except Exception:
        raise ProbeFailure(stage) from None


def approved_id(name):
    value = os.environ.pop(name, "")
    if not re.fullmatch(r"[1-9][0-9]{0,18}", value) or int(value) >= 2**63:
        raise ValueError("Invalid approved ID")
    return int(value)


def main():
    with classify(Stage.CONTEXT):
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
            raise ValueError
        if os.environ.get("RUNNER_DEBUG") == "1":
            raise ValueError

    with classify(Stage.CONFIGURATION):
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
            raise ValueError

    with classify(Stage.VALIDATOR_IMPORT):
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
    with classify(Stage.REPOSITORY):
        repo_path = f"/repos/{repository}"
        repo = get_json(repo_path, metadata_headers)
        full_name = repo.get("full_name") if isinstance(repo, dict) else None
        if (
            not isinstance(repo, dict)
            or repo.get("id") != repository_id
            or not isinstance(full_name, str)
            or full_name.lower() != repository.lower()
            or repo.get("private") is not True
        ):
            raise ValueError

    with classify(Stage.DRAFT):
        draft = get_json(f"{repo_path}/releases/{release_id}", metadata_headers)
        if not isinstance(draft, dict) or draft.get("id") != release_id or draft.get("draft") is not True:
            raise ValueError

    with classify(Stage.ATTACHMENT):
        assets = draft.get("assets")
        if not isinstance(assets, list):
            raise ValueError
        matches = [asset for asset in assets if isinstance(asset, dict) and asset.get("id") == asset_id]
        if len(matches) != 1:
            raise ValueError
        asset = matches[0]
        name, size = asset.get("name"), asset.get("size")
        if (
            asset.get("state") != "uploaded"
            or not isinstance(name, str)
            or not re.fullmatch(r"[^/\\\r\n]+\.7z\.001", name, re.IGNORECASE)
            or type(size) is not int
            or not LENGTH < size < 2**31
        ):
            raise ValueError

    range_headers = {
        "Range": f"bytes=0-{LENGTH - 1}",
        "Accept-Encoding": "identity",
        "User-Agent": metadata_headers["User-Agent"],
    }
    asset_headers = {**metadata_headers, **range_headers, "Accept": "application/octet-stream"}
    with classify(Stage.ASSET_REQUEST):
        with get(API, f"{repo_path}/releases/assets/{asset_id}", asset_headers) as reply:
            if reply.status == 206:
                with classify(Stage.RANGE_RESPONSE):
                    read_validated_range(reply, 0, LENGTH, size)
                return 0
            if reply.status != 302:
                raise ValueError
            with classify(Stage.REDIRECT):
                target = urlsplit(reply.getheader("Location") or "")
                if (
                    target.scheme != "https"
                    or target.netloc not in CDN
                    or not target.path.startswith("/")
                    or target.fragment
                ):
                    raise ValueError
                path = target.path + ("?" + target.query if target.query else "")

    # Follow one GitHub-approved CDN redirect without forwarding the PAT.
    with classify(Stage.CDN_REQUEST):
        with get(target.netloc, path, range_headers) as reply:
            if reply.status != 206:
                raise ValueError
            with classify(Stage.RANGE_RESPONSE):
                read_validated_range(reply, 0, LENGTH, size)
    return 0


if __name__ == "__main__":
    try:
        status = main()
    except ProbeFailure as failure:
        status = int(failure.args[0])
    except Exception:
        status = 1
    sys.exit(status)
