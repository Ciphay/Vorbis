"""Microsoft XAudio2 for games using Sony's controller module (blueprint E77).

Sony's Unreal module "WinDualShock" (Silent Hill Townfall, Silent Hill f, Jedi Survivor, Bodycam) sets up
sound and haptics through XAudio2 for a DualSense connected by cable or USB dongle. Under Wine it does not find
the controller's sound card and passes an empty device ID; Wine's XAudio2 ignores the
ID ("TODO" in dlls/xaudio2_7/xaudio_dll.c), does not check FAudio's result and reports success
even though the 4-channel output is missing. The next call (CreateSourceVoice) crashes. Microsoft's XAudio2
reports the error, the module skips sound and haptics, and the game runs.

Origin: NuGet package Microsoft.XAudio2.Redist (VERSION, SHA-512 as in the NuGet catalog), from it the
64-bit DLL. Downloaded once to <data>/tools/xaudio2/<VERSION>/, and before every start (pre-launch command,
bin/couch-native-xaudio2 <folder>) placed as xaudio2_9.dll next to the executable. A foreign
xaudio2_9.dll in the game folder is never overwritten. If anything fails, the game starts anyway.
"""
from __future__ import annotations

import base64
import hashlib
import io
import os
import sys
import urllib.request
import zipfile

VERSION = "1.2.13"
URL = ("https://api.nuget.org/v3-flatcontainer/microsoft.xaudio2.redist/%s/microsoft.xaudio2.redist.%s.nupkg"
       % (VERSION, VERSION))
SHA512 = "LSpgXNoi0sbnkY1Sy2c8sLT058K0tu4+H5iEMfXLb5RaF5iFdOD6ypRl/ENwsiLp6OIyFVJfPWtcJ2sePcRHbg=="
MEMBER = "build/native/release/bin/x64/xaudio2_9redist.dll"
DLL_NAME = "xaudio2_9.dll"
TIMEOUT_S = 12.0               # the pre-launch command may take 15 s at most (proc/reaper)


def _download(url: str, timeout: float = TIMEOUT_S) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "VorbisOS"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:   # noqa: S310 (fixed https address)
        return resp.read(64 * 1024 * 1024)


def cached_dll(data_dir: str) -> str:
    return os.path.join(data_dir, "tools", "xaudio2", VERSION, "xaudio2_9redist.dll")


def ensure_cached(data_dir: str, fetch=_download) -> str | None:
    """Path of the verified DLL; downloads it the first time (package checksum). None on errors."""
    path = cached_dll(data_dir)
    if os.path.isfile(path):
        return path
    try:
        blob = fetch(URL)
        if base64.b64encode(hashlib.sha512(blob).digest()).decode() != SHA512:
            print("xaudio2: package has a wrong checksum, not used", file=sys.stderr)
            return None
        dll = zipfile.ZipFile(io.BytesIO(blob)).read(MEMBER)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".part"
        with open(tmp, "wb") as fh:
            fh.write(dll)
        os.replace(tmp, path)
        return path
    except (OSError, ValueError, KeyError, zipfile.BadZipFile) as e:
        print("xaudio2: download failed: %s" % e, file=sys.stderr)
        return None


def _digest(path: str) -> str:
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read()).hexdigest()


def place(game_dir: str, data_dir: str, fetch=_download) -> str:
    """xaudio2_9.dll in game_dir: "placed" | "present" | "foreign" (foreign DLL, left alone) | "missing"."""
    target = os.path.join(game_dir, DLL_NAME)
    source = ensure_cached(data_dir, fetch)
    if source is None:
        return "missing"
    if os.path.lexists(target):
        return "present" if os.path.isfile(target) and _digest(target) == _digest(source) else "foreign"
    tmp = target + ".vorbis-neu"
    with open(source, "rb") as src, open(tmp, "wb") as dst:
        dst.write(src.read())
    os.replace(tmp, target)
    return "placed"


def main(argv: list[str]) -> int:
    from .. import paths
    if len(argv) != 2 or not os.path.isdir(argv[1]):
        print("Usage: couch-native-xaudio2 <folder of the executable>", file=sys.stderr)
        return 0
    try:
        state = place(argv[1], paths.data_dir())
    except OSError as e:
        state = "Error: %s" % e
    print("xaudio2 (Microsoft %s) in %s: %s" % (VERSION, argv[1], state), file=sys.stderr)
    return 0                     # never hold up the start


if __name__ == "__main__":
    sys.exit(main(sys.argv))
