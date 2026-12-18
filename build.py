#!/usr/bin/env python3
"""Build Name Finder.

    python3 build.py            -> dist/name_finder.py (one file, runs anywhere with Python 3.8+)
    python3 build.py --app      -> also dist/Name Finder.app (macOS)
    python3 build.py --install  -> also copies the app into ~/Applications (macOS)
"""
import os
import shutil
import stat
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
DIST = os.path.join(ROOT, "dist")


def build_script():
    with open(os.path.join(ROOT, "src", "app.py"), encoding="utf-8") as f:
        app = f.read()
    with open(os.path.join(ROOT, "src", "ui.html"), encoding="utf-8") as f:
        page = f.read()
    if '"""' in page:
        sys.exit('ui.html must not contain triple double quotes (""")')
    out = app.replace('PAGE = r"""__PAGE__"""', 'PAGE = r"""' + page + '"""', 1)
    if out == app:
        sys.exit("PAGE placeholder not found in src/app.py")
    os.makedirs(DIST, exist_ok=True)
    path = os.path.join(DIST, "name_finder.py")
    with open(path, "w", encoding="utf-8") as f:
        f.write(out)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print("built", os.path.relpath(path, ROOT))
    return path


def build_app(script):
    app = os.path.join(DIST, "Name Finder.app")
    shutil.rmtree(app, ignore_errors=True)
    macos = os.path.join(app, "Contents", "MacOS")
    res = os.path.join(app, "Contents", "Resources")
    os.makedirs(macos)
    os.makedirs(res)
    shutil.copy(os.path.join(ROOT, "macos", "Info.plist"), os.path.join(app, "Contents", "Info.plist"))
    launcher = os.path.join(macos, "NameFinder")
    shutil.copy(os.path.join(ROOT, "macos", "NameFinder"), launcher)
    os.chmod(launcher, 0o755)
    shutil.copy(os.path.join(ROOT, "macos", "AppIcon.icns"), os.path.join(res, "AppIcon.icns"))
    shutil.copy(script, os.path.join(res, "app.py"))
    print("built", os.path.relpath(app, ROOT))
    return app


if __name__ == "__main__":
    script = build_script()
    if "--app" in sys.argv or "--install" in sys.argv:
        app = build_app(script)
        if "--install" in sys.argv:
            target = os.path.expanduser("~/Applications/Name Finder.app")
            os.makedirs(os.path.dirname(target), exist_ok=True)
            shutil.rmtree(target, ignore_errors=True)
            shutil.copytree(app, target, symlinks=True)
            print("installed", target)
