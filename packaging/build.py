"""Build the Windows program and its installer. Run on Windows: python packaging/build.py"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

NAME = "Library Management System"
PUBLISHER = "KhomLyheng"
ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"

VERSION_INFO = """VSVersionInfo(
  ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}),
  kids=[StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', {publisher!r}),
      StringStruct('FileDescription', {name!r}),
      StringStruct('ProductName', {name!r}),
      StringStruct('LegalCopyright', 'Copyright (c) ' + {publisher!r}),
      StringStruct('FileVersion', {version!r}),
      StringStruct('ProductVersion', {version!r})])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])])
"""


def inno_compiler():
    places = [shutil.which("iscc")] + [
        Path(os.environ[var]) / sub / "ISCC.exe"
        for var in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA") if var in os.environ
        for sub in ("Inno Setup 6", r"Programs\Inno Setup 6")]
    for place in places:
        if place and Path(place).exists():
            return str(place)
    sys.exit("Inno Setup 6 is missing. Get it from https://jrsoftware.org/isdl.php")


def main():
    version = (ROOT / "VERSION").read_text().strip()
    numbers = tuple(int(part) for part in version.split(".")) + (0,)
    BUILD.mkdir(exist_ok=True)
    info = BUILD / "version_info.txt"
    info.write_text(VERSION_INFO.format(
        numbers=numbers, name=NAME, publisher=PUBLISHER, version=version))
    subprocess.run([
        sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--windowed",
        "--name", NAME, "--icon", ROOT / "packaging" / "icon.ico", "--version-file", info,
        "--add-data", f"{ROOT / 'templates'}{os.pathsep}templates",
        "--add-data", f"{ROOT / 'static'}{os.pathsep}static",
        "--add-data", f"{ROOT / 'samples'}{os.pathsep}samples",
        "--distpath", ROOT / "dist", "--workpath", BUILD, "--specpath", BUILD,
        ROOT / "desktop.py"], check=True, cwd=ROOT)
    subprocess.run([
        inno_compiler(), f"/DAppName={NAME}", f"/DAppVersion={version}",
        f"/DPublisher={PUBLISHER}", ROOT / "packaging" / "installer.iss"], check=True, cwd=ROOT)


if __name__ == "__main__":
    main()
