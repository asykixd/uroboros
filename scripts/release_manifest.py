"""Record the source revision and hashes of the files produced for a release."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

import tomllib
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[1]


def create(tag: str, commit: str, dist: Path, release: Path) -> dict:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text("utf-8"))["project"]
    version = Version(project["version"])
    if re.fullmatch(r"v[0-9][0-9A-Za-z.+-]*", tag) is None or Version(tag[1:]) != version:
        raise ValueError("Release tag must match the package version")
    if re.fullmatch(r"[0-9a-f]{40}", commit) is None:
        raise ValueError("Release requires a full Git commit ID")
    artifacts = [*sorted(dist.glob("*.whl")), *sorted(dist.glob("*.tar.gz"))]
    files = [*artifacts, release / "install.sh", release / "sbom.cdx.json", release / "constraints.txt"]
    if not artifacts or not all(file.is_file() for file in files):
        raise ValueError("Release files are incomplete")
    return {
        "schema": 1,
        "repository": "asykixd/uroboros",
        "tag": tag,
        "version": str(version),
        "commit": commit,
        "sha256": {file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in files},
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("commit")
    parser.add_argument("dist", type=Path)
    parser.add_argument("release", type=Path)
    args = parser.parse_args()
    manifest = create(args.tag, args.commit, args.dist, args.release)
    (args.release / "release.json").write_text(json.dumps(manifest, sort_keys=True, indent=2) + "\n", "utf-8")


if __name__ == "__main__":
    main()
