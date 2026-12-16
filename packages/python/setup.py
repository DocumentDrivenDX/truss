"""Bulk-load slice P1 build hook: ship the Rust loader with the wheel.

Copies the loader crate (repo ``loader/``) into ``truss/_bulk_loader`` so the
built sdist and wheel carry the loader source that consumers compile against
the pinned UMF dependency; the CI ``bulk-loader`` job
(``.github/workflows/ci.yml``) proves that build works from the payload. Set
``TRUSS_BULK_LOADER=skip`` to build without the payload. When the loader tree
is absent (e.g. a checkout that excludes it) the build warns and proceeds.
"""

import os
import shutil
import sys
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py
from setuptools.command.sdist import sdist

PYTHON_ROOT = Path(__file__).resolve().parent
LOADER_ROOT = PYTHON_ROOT.parent.parent / "loader"
DEST = PYTHON_ROOT / "src" / "truss" / "_bulk_loader"
# The crate manifest, its build script and its Rust sources; no Cargo.lock, so the
# payload does not carry one machine's transitive resolution. build.rs matters at
# runtime, not just build time: lib.rs reads the pinned UMF revision it embeds
# (TRUSS_LOADER_UMF_PINNED_REV) through env!(), so a payload without it does not compile.
PAYLOAD = ("Cargo.toml", "build.rs", "src", "tests")


def copy_bulk_loader() -> None:
    if os.environ.get("TRUSS_BULK_LOADER", "").strip().lower() == "skip":
        return
    if not (LOADER_ROOT / "Cargo.toml").is_file():
        print(
            "warning: bulk-load slice P1 found no loader/Cargo.toml next to "
            f"{PYTHON_ROOT}; building the wheel without the loader payload",
            file=sys.stderr,
        )
        return
    if DEST.exists():
        shutil.rmtree(DEST)
    DEST.mkdir(parents=True)
    for name in PAYLOAD:
        src = LOADER_ROOT / name
        if src.is_dir():
            shutil.copytree(src, DEST / name)
        elif src.is_file():
            shutil.copy2(src, DEST / name)


class build_py_with_bulk_loader(build_py):
    def run(self):
        copy_bulk_loader()
        super().run()


class sdist_with_bulk_loader(sdist):
    def run(self):
        copy_bulk_loader()
        super().run()


setup(cmdclass={"build_py": build_py_with_bulk_loader, "sdist": sdist_with_bulk_loader})