#!/usr/bin/env python3
"""The packaging contract, proven without a desktop, a package manager or root.

Three things this suite refuses to let regress:

1. A .deb can be built from this checkout and its metadata points at the files
   the checkout has. The package is data plus a script; nothing is compiled.
2. The Arch PKGBUILD describes the same installed layout, and its package()
   function installs the same tree when run.
3. No maintainer script writes into a user's game folder, and no package ships an
   in-game component. Revision 2 of docs/ui-spec.md deleted the addon, so the
   layout table must contain no addon file at all; that is checked by running
   each maintainer script for real, as `sh`, against a fake HOME with a fake
   game folder seeded with a leftover copy from an older install, then
   comparing every byte.

The game-folder check is an external oracle: it does not read the script
source, so a script that "looks clean" but writes anyway still fails.
"""
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PACKAGING = ROOT / "packaging"
DEBIAN = PACKAGING / "debian"
ARCH = PACKAGING / "arch"

failures = []


def check(name, ok, detail=""):
    print(f"[{'PASS' if ok else 'FAIL'}] {name}{(': ' + detail) if detail else ''}")
    if not ok:
        failures.append(name)


def run(command, **kwargs):
    return subprocess.run(command, capture_output=True, text=True, **kwargs)


def ar_members(deb):
    """Every member name in a .deb, read without shelling out to dpkg."""
    data = Path(deb).read_bytes()
    if not data.startswith(b"!<arch>\n"):
        raise ValueError("not an ar archive")
    offset = 8
    tar_data = b""
    while offset + 60 <= len(data):
        header = data[offset:offset + 60]
        name = header[:16].decode("ascii", "replace").strip().rstrip("/")
        size = int(header[48:58].decode("ascii").strip())
        body = data[offset + 60:offset + 60 + size]
        if name.startswith("data.tar"):
            tar_data = body
        offset += 60 + size + (size % 2)
    if not tar_data:
        raise ValueError("no data.tar member")
    with tarfile.open(fileobj=io.BytesIO(tar_data), mode="r:*") as archive:
        return archive.getnames()


def has(command):
    return shutil.which(command) is not None


# ---------------------------------------------------------------------------
# 1. The files exist, and they are the ones a package manager reads.
# ---------------------------------------------------------------------------

for name in ("control", "changelog", "copyright", "postinst", "prerm", "postrm",
             "rules", "README.Debian"):
    check(f"debian/{name} exists", (DEBIAN / name).is_file())

for name in ("PKGBUILD", "build_arch.sh"):
    check(f"arch/{name} exists", (ARCH / name).is_file())

for name in ("gamepadspeak", "build_deb.py"):
    path = PACKAGING / name
    check(f"packaging/{name} exists and is executable",
          path.is_file() and os.access(path, os.X_OK))

check("there is no Arch .install hook",
      not any(ARCH.glob("*.install")),
      "an .install script would run post_install as root; the UI owns that copy")

# ---------------------------------------------------------------------------
# 2. A headless test proves postinst does not touch a game folder.
# ---------------------------------------------------------------------------

def tree_digest(root):
    """Path -> (mode, size, sha256) for every entry under root."""
    out = {}
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root).as_posix()
        if path.is_dir():
            out[relative] = ("dir", None, None)
        elif path.is_file():
            out[relative] = ("file", path.stat().st_mode & 0o777,
                             hashlib.sha256(path.read_bytes()).hexdigest())
        else:
            out[relative] = ("other", None, None)
    return out


def make_fake_home(base):
    """A HOME with a plausible game folder and per-user config, all populated."""
    home = base / "home"
    game = home / "Games" / "_forever_"
    addon = game / "Interface" / "AddOns" / "GamepadSpeak"
    addon.mkdir(parents=True)
    for name in ("GamepadSpeak.lua", "GamepadSpeak.toc", "Bindings.xml"):
        (addon / name).write_text(f"-- stale copy shipped by an old install: {name}\n")
    (addon / "SavedVariables").mkdir()
    (addon / "SavedVariables" / "GamepadSpeakDB.lua").write_text(
        'GamepadSpeakDB = { trigger = "PADSOCIAL" }\n')
    (game / "WTF").mkdir()
    (game / "WTF" / "Config.wtf").write_text('SET gxWindow "1"\n')
    config = home / ".config" / "gamepadspeak"
    config.mkdir(parents=True)
    (config / "config.json").write_text('{"schema": 1, "game_dir": "%s"}\n' % game)
    share = home / ".local" / "share" / "applications"
    share.mkdir(parents=True)
    (share / "gamepadspeak.desktop").write_text("[Desktop Entry]\nName=GamepadSpeak\n")
    return home, game


def run_script(script, argument, base, extra_env=None):
    home, game = make_fake_home(base)
    before = tree_digest(home)
    game_before = tree_digest(game)
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("GAMEPADSPEAK_")}
    env.update({"HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"),
                "XDG_DATA_HOME": str(home / ".local" / "share"),
                "XDG_STATE_HOME": str(home / ".local" / "state"),
                "XDG_CACHE_HOME": str(home / ".cache"),
                "WOW_DIR": str(game), "PATH": env_path()})
    if extra_env:
        env.update(extra_env)
    result = run(["sh", str(script), argument], cwd=str(base), env=env)
    after = tree_digest(home)
    return result, before, after, game, game_before


def env_path():
    return os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")


check("sh is available to run the maintainer scripts", has("sh"))

for script in ("postinst", "prerm", "postrm"):
    arguments = {"postinst": ("configure", "abort-upgrade"),
                 "prerm": ("install", "upgrade", "remove", "deconfigure"),
                 "postrm": ("remove", "purge", "upgrade", "abort-install")}[script]
    for argument in arguments:
        with tempfile.TemporaryDirectory(prefix="gps-postinst-") as scratch:
            base = Path(scratch)
            result, before, after, game, game_before = run_script(
                DEBIAN / script, argument, base)
            check(f"{script} {argument} exits 0", result.returncode == 0,
                  result.stderr.strip()[:120])
            check(f"{script} {argument} writes nothing under HOME",
                  before == after,
                  "" if before == after else f"changed: {sorted(set(after) ^ set(before))[:3]}")
            check(f"{script} {argument} leaves the game folder byte-identical",
                  tree_digest(game) == game_before,
                  str(sorted(set(tree_digest(game)) ^ set(game_before))[:3]))

# The check above would also pass if the scripts silently failed before doing
# anything, so prove the assertion can fail: a postinst that writes into the
# game folder must be caught. This is the positive control.
with tempfile.TemporaryDirectory(prefix="gps-postinst-control-") as scratch:
    base = Path(scratch)
    rogue = base / "postinst"
    rogue.write_text(
        "#!/bin/sh\n"
        "# a control: the kind of line docs/ui-spec.md forbids\n"
        'cp -r /nonexistent "$HOME/Games/_forever_/Interface/AddOns/GamepadSpeak/"'
        " 2>/dev/null\n"
        'echo touched > "$HOME/Games/_forever_/Interface/AddOns/GamepadSpeak/STAMP"\n'
        "exit 0\n")
    result, before, after, game, game_before = run_script(rogue, "configure", base)
    check("the game-folder assertion catches a postinst that writes there",
          tree_digest(game) != game_before,
          "positive control for the checks above")

# A maintainer script that installs packages or needs the network is out of
# scope for postinst: docs/ui-spec.md requires dependencies in metadata.
for script in ("postinst", "prerm", "postrm"):
    text = (DEBIAN / script).read_text(encoding="utf-8")
    # Only executable lines count: a comment that says "apt installs these" is
    # the opposite of a fault, and prose must not trip the check.
    code = "\n".join(line for line in text.splitlines()
                     if line.strip() and not line.lstrip().startswith("#"))
    forbidden = [word for word in ("apt-get", "apt ", "curl ", "wget ", "pip ",
                                   "mkdir -p /usr", "adduser", "useradd",
                                   "GamepadSpeak", "AddOns", "WOW_DIR")
                 if word in code]
    check(f"debian/{script} installs nothing and fetches nothing",
          not forbidden, ", ".join(forbidden))

# ---------------------------------------------------------------------------
# 3. The .deb builds, and its metadata agrees with the checkout.
# ---------------------------------------------------------------------------

if has("dpkg-deb"):
    with tempfile.TemporaryDirectory(prefix="gps-deb-") as scratch:
        out = Path(scratch)
        result = run([sys.executable, str(PACKAGING / "build_deb.py"),
                      "--out", str(out), "--quiet"])
        check("build_deb.py builds a .deb", result.returncode == 0,
              result.stderr.strip()[-300:])
        debs = sorted(out.glob("*.deb"))
        check("exactly one .deb is written", len(debs) == 1, str(debs))
        deb = debs[0] if debs else None
        if deb is not None:
            check(".deb name carries the changelog version", deb.name == "gamepadspeak_0.1.0-1_all.deb",
                  deb.name)
            fields = run(["dpkg-deb", "-f", str(deb)])
            values = {}
            for line in fields.stdout.splitlines():
                if ":" in line and not line.startswith(" "):
                    key, _, value = line.partition(":")
                    values[key] = value.strip()
            check("control has Package, Version, Architecture, Maintainer, Description",
                  all(key in values for key in
                      ("Package", "Version", "Architecture", "Maintainer", "Description")),
                  ", ".join(sorted(values)))
            check("Depends names xdotool and libportaudio2",
                  "xdotool" in values.get("Depends", "")
                  and "libportaudio2" in values.get("Depends", ""),
                  values.get("Depends", ""))
            check("there is no ${shlibs:Depends}, nothing here is compiled",
                  "shlibs" not in values.get("Depends", ""))
            check("the Maintainer is a real address or says TODO",
                  "TODO" in values.get("Maintainer", "")
                  or "@" in values.get("Maintainer", ""))

            info = run(["dpkg-deb", "-I", str(deb)])
            for script in ("postinst", "prerm", "postrm"):
                check(f"{script} is in the .deb's control archive",
                      re.search(rf"control archive|\s*{script}\s", info.stdout) is not None
                      and script in info.stdout)

            # Read the file list from the archive with Python's tarfile, not
            # from `dpkg-deb -c` text: the path is data, not something to parse
            # out of a listing. Members are named "./usr/bin/gamepadspeak".
            members = ar_members(deb)
            paths = ["/" + name[2:] for name in members]
            expected = [
                "/usr/bin/gamepadspeak",
                "/usr/bin/gamepadspeak-cli",
                "/usr/lib/gamepadspeak/helper/gamepadspeak_engine.py",
                # The one module that knows the desktop. A port replaces this file and
                # nothing else, so it has to be in the package on its own.
                "/usr/lib/gamepadspeak/helper/desktop_x11.py",
                "/usr/lib/gamepadspeak/helper/gpu_stt.py",
                "/usr/share/gamepadspeak/gamepadspeak/cli.py",
                "/usr/share/gamepadspeak/gamepadspeak/core/readiness.py",
                # The engine imports these at start-up: the protocol it speaks and the
                # mapping from config.json to its argv. A package without them installs
                # an engine that dies on import.
                "/usr/share/gamepadspeak/gamepadspeak/core/protocol.py",
                "/usr/share/gamepadspeak/gamepadspeak/core/launch.py",
                "/usr/share/doc/gamepadspeak/ui-spec.md",
                # The UI is the product: a package that installs `check` and no way
                # to open the served page is not installable for a stranger.
                "/usr/share/gamepadspeak/webui/__main__.py",
                "/usr/share/gamepadspeak/webui/server.py",
                "/usr/share/gamepadspeak/webui/state.py",
                "/usr/share/gamepadspeak/webui/page.html",
                "/usr/share/applications/gamepadspeak.desktop",
            ]
            for path in expected:
                check(f"the .deb contains {path}", path in paths)
            for name in ("__pycache__", ".pyc"):
                check(f"the .deb contains no {name}",
                      not any(name in path for path in paths))
            # Revision 2 deleted the in-game component. Nothing may land in anything
            # shaped like a game tree, and no addon file may ship at all.
            check("nothing in the .deb is shaped like a game folder",
                  not any(part in path for path in paths
                          for part in ("Interface/AddOns", "GamepadSpeak")),
                  str([path for path in paths if "AddOns" in path or "GamepadSpeak" in path]))

            # The installed launcher has to work from the unpacked tree, with no
            # checkout and no site-packages, which is what GPS_LIBDIR is for.
            unpacked = out / "unpacked"
            unpack = run(["dpkg-deb", "-x", str(deb), str(unpacked)])
            check(".deb extracts", unpack.returncode == 0, unpack.stderr.strip()[:200])
            launcher_path = unpacked / "usr/bin/gamepadspeak"
            check("the launcher in the .deb is executable",
                  launcher_path.is_file() and os.access(launcher_path, os.X_OK))
            libdir = unpacked / "usr/share/gamepadspeak"
            env = {key: value for key, value in os.environ.items()
                   if key not in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_SESSION_TYPE")}
            env["GPS_LIBDIR"] = str(libdir)
            env["PATH"] = env_path()
            env["GAMEPADSPEAK_CONFIG_DIR"] = str(out / "config")
            env["GAMEPADSPEAK_STATE_DIR"] = str(out / "state")
            launcher = unpacked / "usr/bin/gamepadspeak"
            report = run([str(launcher), "check", "--json"], env=env)
            payload = None
            try:
                payload = json.loads(report.stdout)
            except json.JSONDecodeError as exc:
                check("the installed launcher prints JSON from `check --json`", False,
                      f"{exc}: {report.stderr.strip()[:300]}")
            if payload is not None:
                check("the installed launcher prints JSON from `check --json`", True)
                check("the report has all eight legs", len(payload.get("legs", [])) == 8,
                      str(len(payload.get("legs", []))))
                check("the exit code is a documented one", report.returncode in (0, 1, 2),
                      str(report.returncode))
                check("the report is a real verdict, not empty",
                      payload.get("overall") in ("pass", "fail", "unknown"),
                      str(payload.get("overall")))
            # With no libdir the launcher must say so rather than run something else.
            broken = run([str(launcher), "check", "--json"],
                         env={**env, "GPS_LIBDIR": str(out / "nowhere")})
            check("the launcher fails loudly when its tree is missing",
                  broken.returncode != 0 and "no Python tree" in broken.stderr,
                  broken.stderr.strip()[:120])

            # The installed UI must start from the package alone, with no checkout
            # on sys.path, no display, and nobody typing python3 -m webui.
            desktop = unpacked / "usr/share/applications/gamepadspeak.desktop"
            check("the .deb installs a desktop entry",
                  desktop.is_file(), str(desktop))
            if desktop.is_file():
                entry = desktop.read_text(encoding="utf-8")
                check("the desktop entry starts `gamepadspeak ui`",
                      "Exec=gamepadspeak ui" in entry,
                      entry.splitlines()[0] if entry.splitlines() else "")
                check("the desktop entry needs no terminal",
                      "Terminal=false" in entry)
            ui_proc = subprocess.Popen(
                [str(launcher), "ui", "--no-open", "--no-helper", "--port", "0"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
            try:
                # The launcher prints the tokenized URL as its first line and only
                # then starts serving, so reading one line is the readiness signal.
                stream = ui_proc.stdout
                line = (stream.readline() if stream is not None else "").strip()
                check("the installed launcher serves the UI",
                      line.startswith("http://127.0.0.1:") and "?t=" in line, line[:120])
                # Only the address matters: a launcher that bound to a wildcard address
                # would expose the token-bearing URL beyond this machine.
                check("the served URL is loopback only",
                      line.startswith("http://127.0.0.1:") and "0.0.0.0" not in line,
                      line[:120])
                if line.startswith("http://127.0.0.1:"):
                    base, token = line.split("/?", 1)
                    token = token.split("=", 1)[1]
                    try:
                        request = urllib.request.Request(base + "/api/status",
                                                         headers={"X-GPS-Token": token})
                        with urllib.request.urlopen(request, timeout=10) as response:
                            status = json.loads(response.read())
                        check("the installed UI answers its API",
                              status.get("schema") == 1, str(status)[:120])
                    except (urllib.error.URLError, OSError, ValueError) as exc:
                        check("the installed UI answers its API", False, str(exc)[:160])
                    try:
                        urllib.request.urlopen(base + "/api/status", timeout=10)
                    except urllib.error.HTTPError as exc:
                        check("the installed UI rejects a request with no token",
                              exc.code == 401, str(exc.code))
                    except (urllib.error.URLError, OSError) as exc:
                        check("the installed UI rejects a request with no token",
                              False, str(exc)[:160])
            finally:
                ui_proc.terminate()
                try:
                    ui_proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    ui_proc.kill()
                    ui_proc.wait(timeout=5)
else:
    print("[SKIP] dpkg-deb is not installed; the .deb build is not exercised here")

# ---------------------------------------------------------------------------
# 4. The PKGBUILD describes the same layout, and package() installs it.
# ---------------------------------------------------------------------------

pkgbuild = (ARCH / "PKGBUILD").read_text(encoding="utf-8")
for field in ("pkgname=", "pkgver=", "pkgrel=", "pkgdesc=", "arch=", "url=",
              "license=", "depends=", "package()"):
    check(f"PKGBUILD declares {field.rstrip('=')}", field in pkgbuild)
check("the PKGBUILD has no .install hook",
      ".install" not in pkgbuild.replace("# an .install script", "")
      .replace("There is no .install script on purpose", "")
      .replace("no such hook exists", ""))
check("PKGBUILD depends names portaudio and xdotool",
      "'portaudio'" in pkgbuild and "'xdotool'" in pkgbuild)
check("PKGBUILD installs the engine and the desktop module",
      "gamepadspeak_engine.py" in pkgbuild and "desktop_x11.py" in pkgbuild)
check("PKGBUILD ships no addon",
      "addon" not in pkgbuild.lower().replace("no addon", ""),
      str([line for line in pkgbuild.splitlines() if "addon" in line.lower()]))

if has("bash") and has("tar") and has("zstd"):
    with tempfile.TemporaryDirectory(prefix="gps-arch-") as scratch:
        out = Path(scratch)
        result = run(["bash", str(ARCH / "build_arch.sh"), "--out", str(out)])
        check("build_arch.sh builds a package", result.returncode == 0,
              result.stderr.strip()[-300:])
        packages = sorted(out.glob("*.pkg.tar.zst"))
        check("exactly one Arch package is written", len(packages) == 1,
              str([p.name for p in packages]))
        if packages:
            package = packages[0]
            check("the Arch package name is the pkgver-pkgrel",
                  package.name == "gamepadspeak-0.1.0-1-any.pkg.tar.zst", package.name)
            # Python 3.13's tarfile cannot read zstd, so decompress with zstd
            # itself and hand tarfile the plain stream.
            raw = subprocess.run(["zstd", "-d", "-c", str(package)],
                                 capture_output=True, check=True).stdout
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as archive:
                names = archive.getnames()
                pkg_info = archive.extractfile("./.PKGINFO").read().decode()
                # Directory entries are typed as directories in the archive;
                # this tar stores them as "./usr", without a trailing slash.
                # The root entry "." is not counted.
                dirs = [m.name for m in archive.getmembers()
                        if m.isdir() and m.name not in (".", "./")]
                files = [m.name for m in archive.getmembers() if m.isfile()]
                repeated = sorted({name for name in names if names.count(name) > 1})
            for key in ("pkgname = gamepadspeak", "pkgver = 0.1.0-1", "arch = any",
                        "depend = portaudio", "depend = xdotool"):
                check(f".PKGINFO has {key}", key in pkg_info)
            for path in ("./usr/bin/gamepadspeak", "./usr/lib/gamepadspeak/helper/gpu_stt.py",
                         "./usr/share/gamepadspeak/gamepadspeak/core/readiness.py",
                         "./usr/share/gamepadspeak/webui/server.py",
                         "./usr/share/gamepadspeak/webui/page.html",
                         "./usr/share/applications/gamepadspeak.desktop"):
                check(f"the Arch package contains {path}", path in names)
            check("the Arch package contains no __pycache__",
                  not any("__pycache__" in name for name in names))
            check("the Arch package ships no addon file",
                  not any("/addon/" in name or "GamepadSpeak" in name for name in names),
                  str([name for name in names
                       if "/addon/" in name or "GamepadSpeak" in name]))
            check(".PKGINFO is the first member", names[0] == "./.PKGINFO", names[0])
            check(".PKGINFO is stored exactly once", names.count("./.PKGINFO") == 1,
                  str(names.count("./.PKGINFO")))
            check("the Arch package records no member twice", not repeated,
                  ", ".join(repeated[:3]))
            check("the Arch package records its directories",
                  all(name in dirs for name in ("./usr", "./usr/bin", "./usr/share")),
                  str([n for n in ("./usr", "./usr/bin", "./usr/share") if n not in dirs]))
            check("the Arch package has file members, not only directories",
                  len(files) >= 20 and len(dirs) >= 5,
                  f"{len(files)} files, {len(dirs)} dirs")
else:
    print("[SKIP] bash, tar or zstd is missing; the Arch build is not exercised here")

# ---------------------------------------------------------------------------
# 5. The two packages install the same files.
# ---------------------------------------------------------------------------

def deb_targets():
    text = (PACKAGING / "build_deb.py").read_text(encoding="utf-8")
    block = text[text.index("LAYOUT = {"):text.index("}", text.index("LAYOUT = {"))]
    return {m.group(1) for m in re.finditer(r'"([^"]+)":\s*"', block)}


def arch_targets():
    text = pkgbuild
    found = set()
    for m in re.finditer(r'\$pkgdir(/usr/[^"\s]+)', text):
        found.add(m.group(1))
    return found


# Compare the file-level trees, not the directories around them.
deb_layout = {"/" + path for path in deb_targets()}
arch_layout = arch_targets()
check("both packages install the CLI at /usr/bin/gamepadspeak",
      "/usr/bin/gamepadspeak" in deb_layout and "/usr/bin/gamepadspeak" in arch_layout)
# The PKGBUILD writes the directory once and the files into it, so compare the
# directory rather than a file path the PKGBUILD never names.
check("both packages install the helper under /usr/lib/gamepadspeak/helper",
      "/usr/lib/gamepadspeak/helper/gamepadspeak_engine.py" in deb_layout
      and "/usr/lib/gamepadspeak/helper" in arch_layout)
check("both packages install the Python tree under a share directory",
      "/usr/share/gamepadspeak/gamepadspeak/cli.py" in deb_layout
      and "/usr/share/gamepadspeak/gamepadspeak" in {t for t in arch_layout})
check("both packages install the served UI",
      "/usr/share/gamepadspeak/webui/server.py" in deb_layout
      and "/usr/share/gamepadspeak/webui" in arch_layout)
check("both packages install the desktop entry",
      "/usr/share/applications/gamepadspeak.desktop" in deb_layout
      and "/usr/share/applications/gamepadspeak.desktop" in arch_layout)

# Every Python module on disk must be in the .deb, or `check` breaks at runtime.
modules = sorted(p.relative_to(ROOT).as_posix()
                 for p in (ROOT / "gamepadspeak").rglob("*.py"))
missing = [m for m in modules if "/" + m.replace("gamepadspeak/", "usr/share/gamepadspeak/gamepadspeak/", 1)
           not in deb_layout and "usr/share/gamepadspeak/" + m not in deb_layout]
check("every module in gamepadspeak/ is in the .deb layout", not missing, str(missing[:4]))

# The same for the UI tree: a page without its modules is a broken install. The
# README is documentation and ships under share/doc instead, so it is not listed.
ui_files = sorted(p.relative_to(ROOT).as_posix() for p in (ROOT / "webui").rglob("*")
                  if p.is_file() and "__pycache__" not in p.parts
                  and p.suffix in (".py", ".html"))
ui_missing = [f for f in ui_files
              if "/usr/share/gamepadspeak/" + f not in deb_layout]
check("every file in webui/ is in the .deb layout", not ui_missing, str(ui_missing[:4]))
check("the UI README ships as documentation",
      "/usr/share/doc/gamepadspeak/webui-readme.md" in deb_layout)

# The UI side stays stdlib only: the CLI and core must import nothing outside
# the standard library, plus this project's own webui package, which ships with it.
stdlib_ok = True
import ast
for path in sorted((ROOT / "gamepadspeak").rglob("*.py")):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [alias.name.split(".")[0] for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [(node.module or "").split(".")[0]]
        for name in names:
            if name and name not in sys.stdlib_module_names and name not in ("gamepadspeak", "webui"):
                print(f"[FAIL] {path.relative_to(ROOT)} imports {name}")
                stdlib_ok = False
check("the CLI and core import only the standard library", stdlib_ok)

# ---------------------------------------------------------------------------
# 6. Documentation of the packaging decision, and no em or en dashes.
# ---------------------------------------------------------------------------

targets = [p for p in PACKAGING.rglob("*") if p.is_file()]
bad = []
for path in targets:
    text = path.read_text(encoding="utf-8", errors="replace")
    if "\u2014" in text or "\u2013" in text:
        bad.append(path.relative_to(ROOT).as_posix())
check("no em or en dashes anywhere in packaging/", not bad, ", ".join(bad))

# ---------------------------------------------------------------------------
# 7. The AppImage desktop entry: a bad Exec shipped once, so it is pinned.
# ---------------------------------------------------------------------------

appimage_entry = PACKAGING / "gamepadspeak-appimage.desktop"
check("the AppImage ships a desktop entry", appimage_entry.is_file(), str(appimage_entry))
if appimage_entry.is_file():
    entry = appimage_entry.read_text(encoding="utf-8")
    # The Exec must reach `ui` before `--tray`: AppRun forwards its argv to the CLI, whose
    # `--tray` lives on the `ui` subcommand. `AppRun --tray` exits 2 with
    # "the following arguments are required: command", which is exactly what shipped once.
    check("the AppImage entry runs `ui --tray` through AppRun",
          "Exec=AppRun ui --tray" in entry,
          next((ln for ln in entry.splitlines() if ln.startswith("Exec=")), "no Exec line"))
    for field in ("Name=GamepadSpeak", "Comment=", "Icon=gamepadspeak",
                  "Categories=Game;Utility;", "StartupWMClass=GamepadSpeak"):
        check(f"the AppImage entry carries {field}", field in entry)
    icon_svg = PACKAGING / "icon.svg"
    check("the icon source of truth exists", icon_svg.is_file(), str(icon_svg))

print()
if failures:
    print(f"{len(failures)} packaging assertion(s) failed")
    sys.exit(1)
print("all packaging assertions passed")
