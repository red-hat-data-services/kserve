# /// script
# requires-python = ">=3.12"
# dependencies = ["packaging==25.0", "resolvelib==1.2.1"]
# ///

"""Offline contract tests for the committed storage lock gate.

testdata/storage-ga freezes the ff826a0eb inputs plus the scoped Hub policy.
catalog.json retains the relevant PEP 691 file entries from 2026-12-01 and
the resolver fields extracted from each SHA-256-verified wheel. Keep this
historical control independent of ordinary changes to the production locks.
"""

from __future__ import annotations

import contextlib
import datetime
import io
import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import URLError

from packaging.utils import parse_wheel_filename

import storage_catalog as catalog
from storage_policy import parse_lock
import validate_storage_lock as gate

FIXTURE = Path(__file__).parent / "testdata/storage-ga"
TODAY = datetime.date(2026, 12, 1)
TARGETS = dict(
    zip(catalog.ARCHES, ["3.12.15", "3.12.15", "3.12.16", "3.12.16"], strict=True)
)


class LockTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.storage = Path(temp.name)
        for file in (FIXTURE / "inputs").glob("*.fixture"):
            shutil.copyfile(file, self.storage / file.stem)
        self.catalog = catalog.Catalog(offline=FIXTURE)
        self.runtime = self.storage / "requirements.txt"
        self.policy = self.storage / "konflux.rhoai.overrides"
        self.project = self.storage / "pyproject.toml"

    def check(self, today=TODAY):
        with contextlib.redirect_stdout(io.StringIO()):
            return "\n".join(gate.validate(self.storage, TARGETS, self.catalog, today))

    def test_ga_lock_and_irrelevant_newer_release(self):
        before = {p: p.read_bytes() for p in self.storage.iterdir()}
        self.assertEqual(self.check(), "")
        self.catalog.files("dulwich").append(
            {"filename": "dulwich-9.9.9-py3-none-any.whl"}
        )
        self.assertEqual(self.check(), "")
        self.assertEqual({p: p.read_bytes() for p in self.storage.iterdir()}, before)

    def test_old_ea1_pins_fail_floor_and_coverage(self):
        # Reuse the two entries from the EA1 lock at 75a76ae8e. Rebase only
        # the fixture URLs to the approved stream so a structural error does
        # not mask either regression. Other GA pins remain valid controls.
        old = {
            "dulwich": (
                "1.2.14",
                {
                    "cp312-cp312-linux_s390x": "df837f4a211e5826e1ee6040bd1f414332e73e9b2e002ff0296f487948516e41",
                    "cp312-cp312-linux_x86_64": "3e56ca9b78912ffbd42d3c1f928d002b6e313ccc2dd4b90f01d8f8e958de4600",
                },
            ),
            "pyjwt": (
                "2.13.0",
                {
                    "py3-none-any": "4ba4015b552fa65aefa6eebdf85d9a60971f7f0e12b3c7df706d25c5ad89afef"
                },
            ),
        }
        text = self.runtime.read_text()
        for name, (version, wheels) in old.items():
            line = f"{name}=={version}" + "".join(
                f" --hash=sha256:{digest}" for digest in wheels.values()
            )
            text = re.sub(
                rf"^{name}==[^\n]+\n(?:    --hash=[^\n]+\n)+",
                line + "\n",
                text,
                flags=re.M,
            )
            for tag, digest in wheels.items():
                filename = f"{name}-{version}-1-{tag}.whl"
                self.catalog.files(name).append(
                    {
                        "filename": filename,
                        "url": catalog.ARTIFACTS + filename,
                        "hashes": {"sha256": digest},
                    }
                )
                # Floor/coverage attribution does not require historical
                # transitive metadata. Other tests exercise the GA graph.
                self.catalog.recording["metadata"][digest] = {
                    "name": name,
                    "version": version,
                    "python": ">=3.9",
                    "extras": ["crypto"] if name == "pyjwt" else [],
                    "dependencies": [],
                }
        self.runtime.write_text(text)
        with self.policy.open("a") as f:
            f.write("pyjwt==2.13.0\n")
        # Run the actual CLI in a temporary checkout. Keep the unrelated
        # Hub extra exception current independently of the wall clock.
        root = self.storage / "checkout"
        sources = root / "python/storage"
        scripts = root / "hack/rhoai"
        sources.mkdir(parents=True)
        scripts.mkdir(parents=True)
        for file in self.storage.iterdir():
            if file.is_file():
                shutil.copyfile(file, sources / file.name)
        (sources / self.policy.name).write_text(
            self.policy.read_text().replace("2027-03-01", "9999-12-31")
        )
        for name in (
            "generate_storage.py",
            "storage_catalog.py",
            "storage_policy.py",
            "validate_storage_lock.py",
        ):
            shutil.copyfile(Path(__file__).with_name(name), scripts / name)
        for name in ("kserve-deps.env", "rpms.lock.yaml"):
            shutil.copyfile(gate.REPOSITORY_ROOT / name, root / name)
        (self.storage / "catalog.json").write_text(json.dumps(self.catalog.recording))
        run = subprocess.run(
            [
                sys.executable,
                str(scripts / "validate_storage_lock.py"),
                "--offline-catalog",
                str(self.storage),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("storage lock validation: FAIL", run.stdout)
        result = run.stderr
        self.assertIn("pyjwt==2.13.0: violates original bounds", result)
        # A failure must teach the fix, not only name the broken pin.
        self.assertIn("uv run hack/rhoai/generate_storage.py", result)
        for missing in ("aarch64", "ppc64le"):
            self.assertIn(
                f"dulwich==1.2.14: missing compatible locked wheel for {missing}",
                result,
            )
        for present in ("s390x", "x86_64"):
            self.assertNotIn(
                f"dulwich==1.2.14: missing compatible locked wheel for {present}",
                result,
            )

    def test_missing_new_root(self):
        self.runtime.write_text(
            self.runtime.read_text().partition("\nzstandard==")[0] + "\n"
        )
        self.assertIn(
            "locked resolution failed: zstandard>=0.21.0 (from roots)", self.check()
        )

    def test_orphan_in_wrong_phase(self):
        build = (self.storage / "requirements-build-deps.txt").read_text()
        with self.runtime.open("a") as f:
            f.write("\nwheel==" + build.split("\nwheel==")[1])
        self.assertIn("requirements.txt: s390x: orphaned pin: wheel", self.check())

    def test_foreign_target_and_wheel_specific_dependency(self):
        entry = next(
            e for e in self.catalog.files("dulwich") if "linux_s390x" in e["filename"]
        )
        metadata = self.catalog.recording["metadata"][entry["hashes"]["sha256"]]
        metadata["dependencies"].append('missing; platform_machine == "s390x"')
        result = self.check()
        self.assertIn("s390x: locked resolution failed: missing", result)
        self.assertNotIn("x86_64", result)

    def test_scoped_version_exception(self):
        # Tighten the source floor after a solve. An override cannot silently
        # bypass it; an exception permits only this exact version and edge.
        self.project.write_text(
            self.project.read_text().replace("pyjwt>=2.14.0", "pyjwt>=2.14.1")
        )
        with self.policy.open("a") as f:
            f.write("""
pyjwt==2.14.0
#| [[exception]]
#| original = "PyJWT>=2.14.1,<2.15.0"
#| allow = "pyjwt==2.14.0"
#| stream = "3.6/cpu-ubi9"
#| reason = "Temporary fixture deviation"
#| issue = "TEST-123"
#| owner = "packaging team"
#| expires = 2027-01-01
#| remove_when = "A fixed release is available"
""")
        self.assertEqual(self.check(), "")
        with self.assertRaisesRegex(catalog.Violation, "expired"):
            self.check(datetime.date(2027, 1, 1))
        self.project.write_text(
            self.project.read_text().replace("pyjwt>=2.14.1", "pyjwt>=2.14.0")
        )
        self.assertIn("unused exception", self.check())
        self.policy.write_text(
            self.policy.read_text().replace('owner = "packaging team"', 'owner = " "')
        )
        with self.assertRaisesRegex(catalog.Violation, "unscoped"):
            self.check()

    def test_network_error_is_distinct_from_absence(self):
        self.catalog.files("zstandard").clear()
        result = self.check()
        self.assertIn("zstandard==0.25.0: missing version in catalog", result)
        self.assertNotIn("network error", result)
        self.catalog = catalog.Catalog()
        with (
            patch.object(catalog, "build_opener") as opener,
            patch.object(catalog.time, "sleep"),
        ):
            opener.return_value.open.side_effect = URLError("timeout")
            result = self.check()
        self.assertIn("network error", result)
        self.assertNotIn("missing version", result)

    def test_unknown_hash_and_yanked_wheels(self):
        entry = self.catalog.files("pyjwt")[0]
        digest = entry["hashes"]["sha256"]
        self.runtime.write_text(
            self.runtime.read_text().replace(
                digest, digest + " --hash=sha256:" + "0" * 64
            )
        )
        entry["yanked"] = ""
        result = self.check()
        self.assertIn("pyjwt==2.14.0: unmatched locked hashes: " + "0" * 64, result)
        self.assertIn("pyjwt==2.14.0: missing compatible locked wheel", result)
        self.assertNotIn("missing version", result)

    def test_rejects_untrusted_or_non_wheel_inputs(self):
        base = f"--index-url {catalog.AIPCC_INDEX}\n"
        for line in (
            "--extra-index-url https://example.org",
            "--find-links /tmp",
            "-r more.txt",
            "x>=1.0",
            "x==1.0 --hash=md5:a",
            "x @ file:a.whl",
            "git+ssh://host/pkg",
            "# comment\\\n--no-index",
            "x.tar.gz",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError):
                parse_lock(
                    base + line + " --hash=sha256:" + "0" * 64
                    if line != "x.tar.gz"
                    else base + line
                )
        entry = self.catalog.files("pyjwt")[0]
        entry["url"] = "https://example.org/" + entry["filename"]
        self.assertIn("unapproved artifact URL", self.check())
        entry["filename"] = "pyjwt-2.14.0.tar.gz"
        self.assertIn("source archive", self.check())
        with self.assertRaisesRegex(catalog.Violation, "wheel bytes"):
            catalog.wheel_metadata(b"not the locked bytes", "0" * 64)

    def test_cpython_ubi9_tags(self):
        for tag, allowed in (
            ("cp39-abi3-manylinux_2_17_aarch64", True),
            ("cp312-cp312-manylinux_2_34_aarch64", True),
            ("py2.py3-none-any", True),
            ("cp313-abi3-linux_aarch64", False),
            ("cp311-cp311-linux_aarch64", False),
            ("cp312-cp312-manylinux_2_35_aarch64", False),
            ("cp312-cp312-musllinux_1_2_aarch64", False),
        ):
            with self.subTest(tag=tag):
                wheel_tags = parse_wheel_filename(f"demo-1-{tag}.whl")[3]
                self.assertEqual(
                    bool(wheel_tags & catalog.target_tags("arm64")), allowed
                )


if __name__ == "__main__":
    unittest.main()
