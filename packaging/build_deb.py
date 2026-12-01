#!/usr/bin/env python3
"""Build a .deb from this checkout, with no debhelper and no root.

The package has no build step: the CLI is stdlib Python and the engine is two
scripts. So a debhelper build would run `dh` a dozen
times to copy files into a staging tree. This script does that copy directly,
which is both faster and easier to read than packaging/debian/rules, and it
needs nothing installed beyond dpkg-deb.

    packaging/build_deb.py [--out DIR] [--version V] [--quiet]

It prints the path of the .deb it wrote. Everything it needs is already in
the checkout; it never touches $HOME or a game folder.

The debian/ directory in this folder is the source of the metadata: control,
changelog, copyright, postinst, prerm, postrm and rules. Packaging a real
source package (`dpkg-buildpackage`) is possible too, but needs debhelper
installed; this script is the path that works on a laptop with dpkg alone.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NoReturn

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DEBIAN = HERE / "debian"

# Installed layout. Keys are absolute install paths with the leading slash
# dropped, so the staging tree is a filesystem root: "usr/bin/gamepadspeak",
# never "bin/gamepadspeak". A path without "usr" installs the file at /bin,
# which dpkg-deb faithfully builds and nothing ever runs.
#
# The Python tree gets its own directory instead of the system site-packages
# because there is no build step and an unmodified copy of the checkout is the
# point; see packaging/gamepadspeak for the launcher that finds it.
LAYOUT = {
    "usr/bin/gamepadspeak": "packaging/gamepadspeak",
    "usr/bin/gamepadspeak-cli": "gamepadspeak-cli",
    # The engine and the one module that knows about the desktop. A port replaces
    # desktop_x11.py; the engine and the package layout stay as they are.
    "usr/lib/gamepadspeak/helper/gamepadspeak_engine.py": "helper/gamepadspeak_engine.py",
    "usr/lib/gamepadspeak/helper/desktop_x11.py": "helper/desktop_x11.py",
    "usr/lib/gamepadspeak/helper/gpu_stt.py": "helper/gpu_stt.py",
    "usr/share/gamepadspeak/gamepadspeak/__init__.py": "gamepadspeak/__init__.py",
    "usr/share/gamepadspeak/gamepadspeak/__main__.py": "gamepadspeak/__main__.py",
    "usr/share/gamepadspeak/gamepadspeak/check.py": "gamepadspeak/check.py",
    "usr/share/gamepadspeak/gamepadspeak/cli.py": "gamepadspeak/cli.py",
    "usr/share/gamepadspeak/gamepadspeak/core/__init__.py": "gamepadspeak/core/__init__.py",
    "usr/share/gamepadspeak/gamepadspeak/core/audio.py": "gamepadspeak/core/audio.py",
    "usr/share/gamepadspeak/gamepadspeak/core/config.py": "gamepadspeak/core/config.py",
    "usr/share/gamepadspeak/gamepadspeak/core/controller.py": "gamepadspeak/core/controller.py",
    "usr/share/gamepadspeak/gamepadspeak/core/gamefolder.py": "gamepadspeak/core/gamefolder.py",
    "usr/share/gamepadspeak/gamepadspeak/core/launch.py": "gamepadspeak/core/launch.py",
    "usr/share/gamepadspeak/gamepadspeak/core/protocol.py": "gamepadspeak/core/protocol.py",
    "usr/share/gamepadspeak/gamepadspeak/core/paths.py": "gamepadspeak/core/paths.py",
    "usr/share/gamepadspeak/gamepadspeak/core/readiness.py": "gamepadspeak/core/readiness.py",
    "usr/share/gamepadspeak/gamepadspeak/core/results.py": "gamepadspeak/core/results.py",
    "usr/share/gamepadspeak/gamepadspeak/core/silence.py": "gamepadspeak/core/silence.py",
    "usr/share/gamepadspeak/gamepadspeak/core/speech.py": "gamepadspeak/core/speech.py",
    "usr/share/gamepadspeak/gamepadspeak/core/applog.py": "gamepadspeak/core/applog.py",
    "usr/share/gamepadspeak/gamepadspeak/core/supervisor.py": "gamepadspeak/core/supervisor.py",
    "usr/share/doc/gamepadspeak/examples/install-forever.sh": "local/install-forever.sh",
    "usr/share/doc/gamepadspeak/examples/run-forever.sh": "local/run-forever.sh",
    "usr/share/doc/gamepadspeak/ui-spec.md": "docs/ui-spec.md",
    "usr/share/doc/gamepadspeak/check-json.md": "docs/check-json.md",
    "usr/share/doc/gamepadspeak/core-contract.md": "docs/core-contract.md",
    # The UI. Without these the package installs a check command and no way for a
    # stranger to use the tool, which is the whole point of the served page.
    "usr/share/gamepadspeak/webui/__init__.py": "webui/__init__.py",
    "usr/share/gamepadspeak/webui/__main__.py": "webui/__main__.py",
    "usr/share/gamepadspeak/webui/page.html": "webui/page.html",
    "usr/share/gamepadspeak/webui/server.py": "webui/server.py",
    "usr/share/gamepadspeak/webui/state.py": "webui/state.py",
    # The tray and its X11 icon. `gamepadspeak ui --tray` is what the desktop entry runs, so
    # a package without these installs a menu entry that falls back to a terminal-shaped UI.
    "usr/share/gamepadspeak/webui/tray.py": "webui/tray.py",
    "usr/share/gamepadspeak/webui/x11_tray.py": "webui/x11_tray.py",
    "usr/share/gamepadspeak/webui/window.py": "webui/window.py",
    "usr/share/doc/gamepadspeak/webui-readme.md": "webui/README.md",
    "usr/share/applications/gamepadspeak.desktop": "packaging/gamepadspeak.desktop",
}

MAINTAINER_SCRIPTS = ("postinst", "prerm", "postrm")
EXECUTABLE = {"usr/bin/gamepadspeak", "usr/bin/gamepadspeak-cli"}


def fail(message: str) -> NoReturn:
    print(f"build_deb: {message}", file=sys.stderr)
    raise SystemExit(1)


def changelog_version() -> str:
    text = (DEBIAN / "changelog").read_text(encoding="utf-8")
    match = re.match(r"^(\S+) \(([^)]+)\)", text)
    if match is None:
        fail("debian/changelog does not start with 'name (version)'")
    return match.group(2)


def control_stanza() -> dict:
    text = (DEBIAN / "control").read_text(encoding="utf-8")
    # Split on a blank line that is NOT followed by a space or tab. A blank
    # line inside a folded Description field (" .") is part of that stanza, and
    # naive `split("\\n\\n")` cuts the Maintainer field off the binary stanza.
    blocks = re.split(r"\n[ \t]*\n(?![ \t])", text.strip() + "\n")
    fields: dict[str, str] = {}
    for line in blocks[-1].splitlines():
        if line.startswith("#"):
            continue
        if line[:1] in (" ", "\t"):
            if not fields:
                fail("debian/control has a continuation line before any field")
            key = next(reversed(fields))
            fields[key] += "\n" + line
            continue
        if ":" in line:
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip()
    for required in ("Package", "Architecture", "Description", "Maintainer"):
        if required not in fields:
            fail(f"debian/control has no {required} in the binary stanza")
    return fields


def expand_substitutions(value: str) -> str:
    # ${misc:Depends} is filled by debhelper from the maintainer scripts. There
    # are no ${shlibs:Depends}: nothing here is compiled.
    return value.replace("${misc:Depends}", "").replace("  ", " ").strip().strip(",").strip()


def md5sums(staging: Path) -> str:
    lines = []
    for path in sorted(p for p in staging.rglob("*") if p.is_file()):
        relative = path.relative_to(staging).as_posix()
        digest = hashlib.md5(path.read_bytes()).hexdigest()
        lines.append(f"{digest}  {relative}\n")
    return "".join(lines)


def build(out_dir: Path, version: str, quiet: bool) -> Path:
    fields = control_stanza()
    package = fields["Package"]
    architecture = fields["Architecture"]
    out_dir.mkdir(parents=True, exist_ok=True)
    deb = out_dir / f"{package}_{version}_{architecture}.deb"

    with tempfile.TemporaryDirectory(prefix="gamepadspeak-deb-") as scratch:
        work = Path(scratch)
        staging = work / "root"
        for target, source in LAYOUT.items():
            src = ROOT / source
            if not src.is_file():
                fail(f"missing {source} for {target}")
            dest = staging / target
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
            mode = 0o755 if target in EXECUTABLE else 0o644
            os.chmod(dest, mode)

        control_dir = staging / "DEBIAN"
        control_dir.mkdir(parents=True, exist_ok=True)
        lines = [f"Package: {package}", f"Version: {version}",
                 f"Architecture: {architecture}"]
        for key in ("Maintainer", "Depends", "Recommends", "Section", "Priority",
                    "Homepage", "Description"):
            if key in fields:
                value = fields[key]
                if key in ("Depends", "Recommends"):
                    value = expand_substitutions(value)
                lines.append(f"{key}: {value}")
        (control_dir / "control").write_text("\n".join(lines) + "\n", encoding="utf-8")

        for name in MAINTAINER_SCRIPTS:
            script = DEBIAN / name
            if script.is_file():
                target = control_dir / name
                shutil.copyfile(script, target)
                os.chmod(target, 0o755)

        for name, source in (("changelog.Debian.gz", DEBIAN / "changelog"),
                             ("copyright", DEBIAN / "copyright")):
            doc = staging / "usr/share/doc" / package / name
            doc.parent.mkdir(parents=True, exist_ok=True)
            if name.endswith(".gz"):
                # Compressed in Python, so the build does not depend on a gzip
                # binary being on PATH.
                doc.write_bytes(gzip.compress(source.read_bytes(),
                                              compresslevel=9, mtime=0))
            else:
                shutil.copyfile(source, doc)
        readme = DEBIAN / "README.Debian"
        if readme.is_file():
            shutil.copyfile(readme, staging / "usr/share/doc" / package / "README.Debian")

        (control_dir / "md5sums").write_text(md5sums(staging), encoding="utf-8")

        # No conffiles file: this package installs no configuration, so an empty
        # list would be a file that exists only to be empty.
        command = ["dpkg-deb", "--root-owner-group", "--build", str(staging), str(deb)]
        if not quiet:
            print("$ dpkg-deb --root-owner-group --build <staged tree>", str(deb))
        subprocess.run(command, check=True, stdout=subprocess.DEVNULL if quiet else None)
    return deb


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build a .deb from this checkout")
    parser.add_argument("--out", default=str(HERE.parent), help="output directory")
    parser.add_argument("--version", default=None,
                        help="package version; defaults to debian/changelog")
    parser.add_argument("--quiet", action="store_true")
    args = parser.parse_args(argv)
    if shutil.which("dpkg-deb") is None:
        fail("dpkg-deb not found; it comes with dpkg")
    deb = build(Path(args.out), args.version or changelog_version(), args.quiet)
    print(deb)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
