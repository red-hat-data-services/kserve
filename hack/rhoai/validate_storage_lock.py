# /// script
# requires-python = ">=3.12"
# dependencies = ["packaging==25.0", "resolvelib==1.2.1"]
# ///

"""Verify the checked-out storage locks against their inputs without regenerating them.

uv run hack/rhoai/validate_storage_lock.py [--baseline origin/main]

uv 0.7.8 does not target s390x/ppc64le. Use resolvelib with wheel METADATA
and explicit target marker environments for all four architectures. Success
checks Python dependency closure; native installation and imports belong to
the hermetic image builds.
"""

from __future__ import annotations

import argparse
import datetime
import re
import subprocess
import sys
import tomllib
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from packaging.specifiers import SpecifierSet
from packaging.utils import canonicalize_name
from resolvelib import AbstractProvider, BaseReporter, ResolutionImpossible, Resolver

# Also keep local module imports read-only when invoked directly from a checkout.
sys.dont_write_bytecode = True
from generate_storage import CONTENT_OUTPUTS, REPOSITORY_ROOT, STORAGE_DIR  # noqa: E402
from storage_catalog import ARCHES, Catalog, Violation, registry_requirement  # noqa: E402
from storage_policy import Policy, input_requirements, parse_lock  # noqa: E402


def target_pythons(rpm_lock):
    versions = {}
    for arch in ARCHES:
        matches = set(
            re.findall(
                rf"^  - url: \S+/python3\.12-(3\.12\.\d+)-[\w.]+\.{arch}\.rpm$",
                rpm_lock,
                re.M,
            )
        )
        if len(matches) != 1:
            raise Violation(f"expected one locked Python 3.12 RPM version for {arch}")
        (versions[arch],) = matches
    return versions


def applies(marker, arch, python, extras=()):
    if marker is None:
        return True
    if re.search(r"\bplatform_(?:version|release)\b", str(marker)):
        raise Violation(f"cannot infer kernel marker from the container: {marker}")
    env = {
        "implementation_name": "cpython",
        "implementation_version": python,
        "os_name": "posix",
        "platform_machine": arch,
        "platform_system": "Linux",
        "platform_python_implementation": "CPython",
        "python_version": "3.12",
        "python_full_version": python,
        "sys_platform": "linux",
    }
    return any(marker.evaluate({**env, "extra": extra}) for extra in ("", *extras))


class LockedProvider(AbstractProvider):
    """resolvelib provider with zero or one verified version of each project.

    Extras form separate nodes: base and extra-specific requirements all use
    the *same* wheel. Thus later requests for extras cannot lose dependencies.
    """

    def __init__(self, candidates, arch, python):
        self.candidates = candidates
        self.arch = arch
        self.python = python

    def identify(self, requirement_or_candidate):
        if isinstance(requirement_or_candidate, tuple):
            return requirement_or_candidate
        return canonicalize_name(requirement_or_candidate.name), frozenset(
            map(canonicalize_name, requirement_or_candidate.extras)
        )

    def get_preference(self, identifier, **kwargs):
        return identifier[0]

    def find_matches(self, identifier, requirements, incompatibilities):
        metadata = self.candidates.get(identifier[0])
        if (
            metadata
            and identifier[1] <= metadata.extras
            and identifier not in incompatibilities[identifier]
            and all(
                self.is_satisfied_by(r, identifier) for r in requirements[identifier]
            )
        ):
            return [identifier]
        return []

    def is_satisfied_by(self, requirement, candidate):
        return self.candidates[candidate[0]].version in requirement.specifier

    def get_dependencies(self, candidate):
        name, extras = candidate
        return [
            req
            for req in self.candidates[name].dependencies
            if applies(req.marker, self.arch, self.python, extras)
        ]


def baseline_diff(ref, filename, current):
    def git(*args):
        return subprocess.check_output(
            ["git", *args], cwd=REPOSITORY_ROOT, text=True
        ).strip()

    commit = git("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    path = f"python/storage/{filename}"
    old = (
        parse_lock(git("show", f"{commit}:{path}"), baseline=True)
        if git("ls-tree", "--name-only", commit, "--", path)
        else {}
    )
    for name in sorted(old.keys() | current.keys()):
        if name not in old:
            print(f"  + {current[name]}")
        elif name not in current:
            print(f"  - {old[name]}")
        elif old[name] != current[name]:
            before, after = old[name], current[name]
            changes = []
            if before.version != after.version:
                changes.append(f"{before.version} -> {after.version}")
            if before.marker != after.marker:
                changes.append(f"marker: {before.marker} -> {after.marker}")
            if before.hashes != after.hashes:
                changes.append(
                    f"hashes +{len(after.hashes - before.hashes)}/-{len(before.hashes - after.hashes)}"
                )
            print(f"  ~ {name}: {', '.join(changes)}")


def phase(filename, project_roots, input_roots, policy, pins, targets, catalog):
    errors = []
    candidates = {arch: {} for arch in targets}
    active = {arch: {} for arch in targets}

    def inspect(pin):
        issues = []
        applicable = {a: v for a, v in targets.items() if applies(pin.marker, a, v)}
        try:
            wheels = catalog.candidates(pin, applicable, issues)
        except (OSError, ValueError, KeyError, zipfile.BadZipFile) as exc:
            issues.append(f"{pin}: {exc}")
            wheels = {}
        if not applicable:
            issues.append(f"orphaned pin (inactive on all targets): {pin}")
        return pin, applicable, wheels, issues

    with ThreadPoolExecutor(max_workers=6) as pool:
        for pin, applicable, wheels, issues in pool.map(inspect, pins.values()):
            errors.extend(issues)
            for arch in applicable:
                active[arch][pin.name] = pin
            for arch, wheel in wheels.items():
                candidates[arch][pin.name] = wheel

    for arch, python in targets.items():
        roots = [req for req in input_roots if applies(req.marker, arch, python)]
        for req in project_roots:
            if applies(req.marker, arch, python, ["confidential"]):
                pin = active[arch].get(canonicalize_name(req.name))
                roots.append(policy.root(req, pin, errors) if pin else req)
        for name, override in policy.overrides.items():
            pin = active[arch].get(name)
            if pin and pin.version not in override.specifier:
                errors.append(f"{pin}: violates override {override}")
        provider = LockedProvider(candidates[arch], arch, python)
        try:
            result = Resolver(provider, BaseReporter()).resolve(roots, max_rounds=1000)
        except ResolutionImpossible as exc:
            reasons = ", ".join(
                f"{c.requirement} (from {c.parent[0] if c.parent else 'roots'})"
                for c in exc.causes
            )
            errors.append(f"{arch}: locked resolution failed: {reasons}")
            continue
        reached = {name for name, _extras in result.mapping}
        for name in sorted(active[arch].keys() - reached):
            errors.append(f"{arch}: orphaned pin: {active[arch][name]}")
    return [f"{filename}: {e}" for e in dict.fromkeys(errors)], active


def validate(storage, targets, catalog, today, baseline=None):
    project = tomllib.loads((storage / "pyproject.toml").read_text())["project"]
    requires_python = SpecifierSet(project["requires-python"])
    if any(python not in requires_python for python in targets.values()):
        raise Violation(f"project requires Python {requires_python}")
    roots = list(
        map(
            registry_requirement,
            project["dependencies"] + project["optional-dependencies"]["confidential"],
        )
    )
    policy = Policy((storage / "konflux.rhoai.overrides").read_text(), today)
    errors = []
    shared = {arch: {} for arch in targets}
    for filename, project_roots, source in zip(
        CONTENT_OUTPUTS,
        [roots, []],
        ["konflux-hdfs.in", "konflux-build-deps.in"],
        strict=True,
    ):
        pins = parse_lock((storage / filename).read_text())
        print(
            f"{filename}: {len(pins)} pins, {sum(len(pin.hashes) for pin in pins.values())} hashes"
        )
        if baseline:
            baseline_diff(baseline, filename, pins)
        issues, active = phase(
            filename,
            project_roots,
            input_requirements((storage / source).read_text()),
            policy,
            pins,
            targets,
            catalog,
        )
        errors.extend(issues)
        # Both pip invocations install into one venv. Require identical pins
        # on overlap, so the second phase cannot invalidate the first.
        for arch, applicable in active.items():
            for name in applicable.keys() & shared[arch].keys():
                if applicable[name] != shared[arch][name]:
                    errors.append(f"{arch}: incompatible build/runtime pins for {name}")
            shared[arch].update(applicable)
    errors.extend(
        f"unused exception: {req}" for req in policy.exceptions.keys() - policy.used
    )
    return errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--baseline", metavar="REV", help="show pin changes since this Git revision"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--offline-catalog",
        type=Path,
        help="replay catalog.json with recorded wheel metadata (tests only)",
    )
    group.add_argument(
        "--wheelhouse",
        type=Path,
        help="read prefetched wheel bytes by SHA-256; still query the live catalog",
    )
    args = parser.parse_args()
    print(
        f"CPython 3.12 / UBI9 / {', '.join(ARCHES)}; "
        + (
            "offline fixture replay"
            if args.offline_catalog
            else "live catalog and verified wheels"
        )
    )
    try:
        targets = target_pythons((REPOSITORY_ROOT / "rpms.lock.yaml").read_text())
        errors = validate(
            STORAGE_DIR,
            targets,
            Catalog(args.offline_catalog, args.wheelhouse),
            datetime.datetime.now(datetime.UTC).date(),
            args.baseline,
        )
    except (
        KeyError,
        ValueError,
        TypeError,
        OSError,
        subprocess.CalledProcessError,
    ) as exc:
        errors = [str(exc)]
    for error in errors:
        print(f"ERROR: {error}", file=sys.stderr)
    if errors:
        # Diagnose the stale or invalid lock, then teach the fix: the
        # generator's own stale hint never runs in CI, so name it here.
        print(
            "to refresh the committed artifacts run: "
            "uv run hack/rhoai/generate_storage.py",
            file=sys.stderr,
        )
    print(f"storage lock validation: {'FAIL' if errors else 'PASS'}")
    return int(bool(errors))


if __name__ == "__main__":
    raise SystemExit(main())
