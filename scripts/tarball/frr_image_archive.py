#!/usr/bin/env python3
"""Check the FRR Docker image archive of the server package.

Used by .github/workflows/build-server-tarball.yml only; not shipped.

  frr_image_archive.py write <image-dir> <ostg_docker-dir>
      Check <image-dir>/netgen-frr-image.tar.gz (`docker save | gzip`) and
      describe it in netgen-frr-image.json next to it.
  frr_image_archive.py check <image-dir> <ostg_docker-dir>
      Check the archive again and that the JSON still describes it.

<ostg_docker-dir> is the build context the image was made from.
bin/netgen-install and utils/frr_docker.py read `archive_sha256` and
`context_sha` from the JSON. Exits 1 with one ERROR line on any problem.
"""
from __future__ import annotations

import hashlib
import json
import sys
import tarfile
from pathlib import Path

ARCHIVE = "netgen-frr-image.tar.gz"
META = "netgen-frr-image.json"
# Everything that goes into the image; the same list and hash are in
# bin/netgen-install and utils/frr_docker.py.
CONTEXT_FILES = ("Dockerfile.frr", "frr.conf.template", "start-frr.sh")
TAGS = ["netgen-frr:latest", "ostg-frr:latest"]
ARCHITECTURE = "amd64"


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _context_sha(context: Path) -> str:
    """`sha256sum Dockerfile.frr frr.conf.template start-frr.sh | sha256sum`"""
    listing = "".join(f"{_sha256(context / name)}  {name}\n" for name in CONTEXT_FILES)
    return hashlib.sha256(listing.encode()).hexdigest()


def describe(archive: Path, context: Path) -> dict:
    """The JSON content for `archive`. Raises ValueError if it isn't the
    image of `context` in a form every supported Docker can load."""
    labels = {
        "netgen.dockerfile_sha": _sha256(context / "Dockerfile.frr"),
        "netgen.context_sha": _context_sha(context),
    }
    with tarfile.open(archive, "r:gz") as tar:
        names = set(tar.getnames())
        # Docker before 25 only reads manifest.json, not the OCI index.json.
        if "manifest.json" not in names:
            raise ValueError("no manifest.json; Docker versions before 25 can't load it")
        images = json.load(tar.extractfile("manifest.json"))
        tags = sorted(tag for image in images for tag in image.get("RepoTags") or [])
        if tags != TAGS:
            raise ValueError(f"image tags are {tags}, expected {TAGS}")
        for image in images:
            lost = [n for n in [image["Config"], *image["Layers"]] if n not in names]
            if lost:
                raise ValueError(f"files listed in manifest.json are missing: {lost}")
            config = json.load(tar.extractfile(image["Config"]))
            if config.get("architecture") != ARCHITECTURE:
                raise ValueError(f"architecture is {config.get('architecture')}, "
                                 f"expected {ARCHITECTURE}")
            found = (config.get("config") or {}).get("Labels") or {}
            for label, value in labels.items():
                if found.get(label) != value:
                    raise ValueError(f"label {label} is {found.get(label)}, expected {value}")
    return {
        "dockerfile_sha": labels["netgen.dockerfile_sha"],
        "context_sha": labels["netgen.context_sha"],
        "archive_sha256": _sha256(archive),
        "image_tags": TAGS,
        "architecture": ARCHITECTURE,
    }


def main(argv: list[str]) -> int:
    if len(argv) != 3 or argv[0] not in ("write", "check"):
        print(__doc__)
        return 2
    image_dir, context = Path(argv[1]), Path(argv[2])
    try:
        found = describe(image_dir / ARCHIVE, context)
        meta = image_dir / META
        if argv[0] == "write":
            meta.write_text(json.dumps(found, indent=2) + "\n", encoding="utf-8")
        elif json.loads(meta.read_text(encoding="utf-8")) != found:
            raise ValueError(f"{META} doesn't match the archive")
    except Exception as exc:
        print(f"ERROR: {image_dir / ARCHIVE}: {exc!r}")
        return 1
    print(json.dumps(found, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
