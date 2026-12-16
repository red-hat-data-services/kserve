"""Storage lock syntax, original source bounds and scoped downstream deviations."""

from __future__ import annotations

import datetime
import re
import tomllib
from dataclasses import dataclass

from packaging.markers import Marker
from packaging.utils import canonicalize_name
from packaging.version import Version

from storage_catalog import AIPCC_INDEX, STREAM, Violation, registry_requirement


@dataclass(frozen=True)
class Pin:
    name: str
    version: Version
    hashes: frozenset[str]
    marker: Marker | None

    def __str__(self):
        return f"{self.name}=={self.version}"


def parse_lock(text, baseline=False):
    """Accept the uv export grammar, not arbitrary pip commands/includes."""
    pins = {}
    indexes = []
    if not baseline and (
        re.search(r"pypi\.org|pythonhosted", text, re.I)
        or any(url != AIPCC_INDEX for url in re.findall(r"\b[\w+.-]+://\S+", text))
    ):
        raise Violation("unapproved URL in lock")
    # Only hash continuations are emitted. In particular, pip does not join
    # comment lines: a backslash in a comment must never hide a directive.
    if (
        any(
            line.startswith("#") and line.endswith("\\")
            for line in map(str.strip, text.splitlines())
        )
        or "\\" in re.sub(r"\\\n(?=[ \t]+--hash=)", "", text)
        or "${" in text
    ):
        raise Violation("unsupported continuation or environment variable")
    for line in text.replace("\\\n", "").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("--index-url "):
            indexes.append(line.removeprefix("--index-url "))
            continue
        parts = re.split(r"\s+--hash=sha256:", line)
        if not parts[1:] or not all(
            re.fullmatch("[a-fA-F0-9]{64}", h.strip()) for h in parts[1:]
        ):
            raise Violation(f"expected registry pin with SHA-256 hashes: {line}")
        req = registry_requirement(parts[0])
        specs = list(req.specifier)
        if (
            req.extras
            or len(specs) != 1
            or specs[0].operator != "=="
            or "*" in specs[0].version
        ):
            raise Violation(f"expected exact pin: {req}")
        name = canonicalize_name(req.name, validate=True)
        if name in pins:
            raise Violation(f"duplicate pin: {name}")
        pins[name] = Pin(
            name,
            Version(specs[0].version),
            frozenset(h.strip().lower() for h in parts[1:]),
            req.marker,
        )
    if len(indexes) != 1 or (not baseline and indexes != [AIPCC_INDEX]):
        raise Violation("expected one approved --index-url")
    return pins


def input_requirements(text):
    return [
        registry_requirement(line)
        for raw in text.splitlines()
        if (line := raw.partition("#")[0].strip())
    ]


class Policy:
    """Exceptions apply only to the specified pyproject edge on this stream."""

    def __init__(self, text, today):
        self.overrides = {}
        for req in input_requirements(text):
            name = canonicalize_name(req.name)
            if req.marker or req.extras or name in self.overrides:
                raise Violation(f"unsupported or duplicate override: {req}")
            self.overrides[name] = req
        block = "\n".join(
            line[2:] for line in text.splitlines() if line.startswith("#|")
        )
        policy = tomllib.loads(block)
        if policy.keys() - {"exception"}:
            raise Violation("unexpected exceptions block")
        self.exceptions = {}
        self.used = set()
        for entry in policy.get("exception", []):
            fields = {
                "original",
                "allow",
                "stream",
                "reason",
                "issue",
                "owner",
                "expires",
                "remove_when",
            }
            if set(entry) != fields or not all(
                isinstance(entry[k], str) and entry[k].strip()
                for k in fields - {"expires"}
            ):
                raise Violation("incomplete/unscoped exception")
            original = registry_requirement(entry["original"])
            allowed = registry_requirement(entry["allow"])
            if (
                entry["stream"] != STREAM
                or original in self.exceptions
                or canonicalize_name(original.name) != canonicalize_name(allowed.name)
                or allowed.marker
                or not re.fullmatch(r"[A-Z][A-Z0-9]+-[1-9][0-9]*", entry["issue"])
            ):
                raise Violation(f"unscoped or duplicate exception: {original}")
            if type(entry["expires"]) is not datetime.date or entry["expires"] <= today:
                raise Violation(f"expired/invalid exception: {original}")
            self.exceptions[original] = allowed

    def root(self, original, pin, errors):
        """Keep original bounds/extras unless this exact deviation is permitted."""
        override = self.overrides.get(pin.name, original)
        outside = pin.version not in original.specifier
        lost = original.extras - override.extras
        if not outside and not lost:
            return override
        allowed = self.exceptions.get(original)
        if (
            allowed
            and allowed.extras == override.extras
            and (
                (outside and str(allowed.specifier) == f"=={pin.version}")
                or (not outside and allowed.specifier == original.specifier)
            )
        ):
            self.used.add(original)
            # The provider separately enforces the active override's bounds.
            return allowed
        if outside:
            errors.append(f"{pin}: violates original bounds {original.specifier}")
        if lost:
            errors.append(f"{pin}: override drops required extras {sorted(lost)}")
        return original
