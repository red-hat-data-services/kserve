"""Join storage pins to AIPCC wheels. Never import or install wheel code."""

from __future__ import annotations

import hashlib
import io
import json
import re
import time
import zipfile
from dataclasses import dataclass
from email.parser import BytesParser
from functools import cache
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from packaging.requirements import Requirement
from packaging.specifiers import SpecifierSet
from packaging.tags import compatible_tags, cpython_tags
from packaging.utils import (
    canonicalize_name,
    parse_sdist_filename,
    parse_wheel_filename,
)
from packaging.version import Version

from generate_storage import AIPCC_INDEX

STREAM = "3.6/cpu-ubi9"
ARTIFACTS = f"https://packages.redhat.com/api/pulp-content/public-rhai/rhoai/{STREAM}/"
ARCHES = ("x86_64", "aarch64", "s390x", "ppc64le")


class Violation(ValueError):
    """A validation failure suitable for the PR log."""


@cache
def target_tags(arch):
    # OCI arm64 is aarch64 in the target interpreter's Linux wheel tags.
    arch = {"arm64": "aarch64", "amd64": "x86_64"}.get(arch, arch)
    # UBI9: glibc 2.34. PEP 600 floors and legacy manylinux aliases.
    floor = 5 if arch == "x86_64" else 17
    platforms = [f"manylinux_2_{n}_{arch}" for n in range(34, floor - 1, -1)]
    platforms += [f"manylinux2014_{arch}", f"linux_{arch}"]
    if arch == "x86_64":
        platforms += ["manylinux1_x86_64", "manylinux2010_x86_64"]
    return set(cpython_tags((3, 12), ["cp312"], platforms)) | set(
        compatible_tags((3, 12), "cp312", platforms)
    )


def registry_requirement(text):
    req = Requirement(text)
    if req.url:
        raise Violation(f"direct dependency not allowed: {req}")
    return req


@dataclass(frozen=True)
class Metadata:
    name: str
    version: Version
    python: SpecifierSet
    dependencies: tuple[Requirement, ...]
    extras: frozenset[str]

    @classmethod
    def parse(cls, fields):
        return cls(
            canonicalize_name(fields["name"], validate=True),
            Version(fields["version"]),
            SpecifierSet(fields["python"]),
            tuple(map(registry_requirement, fields["dependencies"])),
            frozenset(map(canonicalize_name, fields["extras"])),
        )


def wheel_metadata(body, digest):
    if hashlib.sha256(body).hexdigest() != digest:
        raise Violation(f"wheel bytes do not match locked SHA-256 {digest}")
    with zipfile.ZipFile(io.BytesIO(body)) as wheel:
        (path,) = (
            p for p in wheel.namelist() if re.fullmatch(r"[^/]+\.dist-info/METADATA", p)
        )
        message = BytesParser().parsebytes(wheel.read(path), headersonly=True)
    return Metadata.parse(
        {
            "name": message["Name"],
            "version": message["Version"],
            "python": message.get("Requires-Python", ""),
            "dependencies": message.get_all("Requires-Dist", []),
            "extras": message.get_all("Provides-Extra", []),
        }
    )


class NoRedirect(HTTPRedirectHandler):
    # The approved Simple API returns canonical, same-stream URLs. Never
    # follow a redirect to a different origin, stream or artifact.
    def redirect_request(self, *args):
        return None


def fetch(url, accept):
    for attempt in range(3):
        try:
            request = Request(url, headers={"Accept": accept})
            with build_opener(NoRedirect()).open(request, timeout=25) as response:
                return response.read()
        except HTTPError as exc:
            if exc.code == 404:
                raise Violation(f"not found: {url}") from exc
            if exc.code < 500 and exc.code != 429:
                raise Violation(f"index access error: {exc} ({url})") from exc
            error = exc
        except (URLError, OSError, HTTPException) as exc:
            error = exc
        if attempt < 2:
            time.sleep(2**attempt)
    raise Violation(f"network error: {error} ({url})")


class Catalog:
    def __init__(self, offline: Path | None = None, wheelhouse: Path | None = None):
        self.recording = None
        if offline is not None:
            self.recording = json.loads((offline / "catalog.json").read_text())
        self.wheelhouse = wheelhouse
        self.files = cache(self.files)
        self.metadata = cache(self.metadata)

    def files(self, name):
        if self.recording is not None:
            page = self.recording["projects"].get(name, {"name": name, "files": []})
        else:
            page = json.loads(
                fetch(AIPCC_INDEX + name + "/", "application/vnd.pypi.simple.v1+json")
            )
        if canonicalize_name(page["name"]) != name:
            raise Violation(f"wrong project in Simple API response for {name}")
        return page["files"]

    def metadata(self, digest, url):
        if self.recording is not None:
            # Explicit fixture replay, never used as live availability evidence.
            return Metadata.parse(self.recording["metadata"][digest])
        body = (
            (self.wheelhouse / digest).read_bytes()
            if self.wheelhouse
            else fetch(url, "application/octet-stream")
        )
        return wheel_metadata(body, digest)

    def candidates(self, pin, targets, errors):
        """Exactly one dependency contract per pin/target, or fail closed."""
        matches = []
        seen_hashes = set()
        version_found = False
        platform_wheels = False
        for entry in self.files(pin.name):
            filename = entry["filename"]
            if filename.endswith(".whl"):
                name, version, _, tags = parse_wheel_filename(filename)
            elif filename.endswith((".tar.gz", ".zip")):
                name, version = parse_sdist_filename(filename)
                tags = None
            else:
                continue
            if (name, version) != (pin.name, pin.version):
                continue
            version_found = True
            if tags and any(tag.platform != "any" for tag in tags):
                platform_wheels = True
            digest = entry["hashes"].get("sha256")
            if digest not in pin.hashes:
                continue
            seen_hashes.add(digest)
            if tags is None:
                errors.append(f"{pin}: source archive {filename}")
                continue
            url = entry["url"]
            if (
                not re.fullmatch(r"[\w.+-]+\.whl", filename, re.ASCII)
                or url != ARTIFACTS + filename
            ):
                raise Violation(f"unapproved artifact URL: {url}")
            # PEP 691: false (or absent) means not yanked; even an empty
            # string is a yanked reason. Do not use it as coverage evidence.
            if entry.get("yanked", False) is not False:
                continue
            metadata = self.metadata(digest, url)
            if (metadata.name, metadata.version) != (pin.name, pin.version):
                raise Violation(f"{filename}: METADATA name/version mismatch")
            matches.append(
                (tags, SpecifierSet(entry.get("requires-python") or ""), metadata)
            )
        if not version_found:
            errors.append(f"{pin}: missing version in catalog")
            return {}
        elif pin.hashes - seen_hashes:
            errors.append(
                f"{pin}: unmatched locked hashes: {', '.join(sorted(pin.hashes - seen_hashes))}"
            )
        candidates = {}
        for arch, python in targets.items():
            compatible = {
                m
                for tags, py, m in matches
                if tags & target_tags(arch) and python in py and python in m.python
            }
            if not compatible:
                # Pure wheels need no separate architecture coverage warning.
                suffix = f" for {arch}" if platform_wheels else f" for Python {python}"
                errors.append(f"{pin}: missing compatible locked wheel{suffix}")
            elif len(compatible) > 1:
                errors.append(f"{pin}: ambiguous wheel metadata for {arch}")
            else:
                (candidates[arch],) = compatible
        return candidates
