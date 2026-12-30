"""打聞（うちぎき）を使えるようにする。

  py install.py             入れる、または新しい版に替える
  py install.py --remove    消す
  py install.py --to 場所   ほかの場所に入れる

Everything goes into one folder, "Uchigiki" in the folder of the user: a Python of its own from python.org,
the libraries from PyPI and pytorch.org, and the recogniser from Hugging Face. The large zip brings these files
along in the folder "parts". What is not there is fetched by its fixed address, all but the part that tells voices
apart: nobody offers that one as a file of its own. Without it 打聞 works, only it does not listen to one voice
first. Each file is used only if its SHA-256 is the one written down here. The only things outside of the folder are the shortcuts. No administrator rights, no change of PATH or of an installed Python.
A folder is changed or removed only if this program has made it: MARK is in it.
"""
from functools import lru_cache
import hashlib
import http.client
import json
import os
from pathlib import Path
import platform
import re
import shutil
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

NAME = "打聞"
HERE = Path(__file__).resolve().parent
MB = 1000*1000

# (name, size, SHA-256, address)
PYTHON = ("python-3.13.17-amd64.zip", 31162518, "b26ca4b4ee51e157836049934d2b8eabd55939be296f3130254251b6df96ec2f",
          "https://www.python.org/ftp/python/3.13.17/python-3.13.17-amd64.zip")
MODEL = ("haas-ja-q4.safetensors", 338528822, "559901173f1b651fea2d6c776d3eef2b1b69a857b7a31cb7043a38c05c62443f",
         "https://huggingface.co/StudioYebisu-ship-it/Haas-ja-v1.5-Ternary-4bit/resolve/"
         "fcf26b08e09086a101995644c6d29cfc28cf9563/output/haas-ja-q4.safetensors")
VOICE = ("haas-ja-speaker.safetensors", 50963968, "7053a2048a1c630a5ddfa32164c295c63772d90142dc599b9908c81c4ac7eab0", "")
PACKAGES = [
    ("typing_extensions-4.16.0-py3-none-any.whl", 45571, "481caa481374e813c1b176ada14e97f1f67a4539ce9cfeb3f350d78d6370c2e8",
     "https://files.pythonhosted.org/packages/49/d3/b8441a820a491ddfc024b0b0cf0393375b75ea13866d9c66727e54c2fc80/typing_extensions-4.16.0-py3-none-any.whl"),
    ("cffi-2.1.1-cp313-cp313-win_amd64.whl", 185688, "1aa5645c30469b09530c4ebca77ebf8f17618293c58f8549cb1a543a50236e7d",
     "https://files.pythonhosted.org/packages/60/a6/8b149b2c3f2e11aaa1618ef64500b45f50f22c57a977a4dff1aff1f91042/cffi-2.1.1-cp313-cp313-win_amd64.whl"),
    ("sounddevice-0.5.0-py3-none-win_amd64.whl", 189785, "f28b7ef16f293d7b048a614dd087dfe39c3e313d94a50539bb52022b7ef27ece",
     "https://files.pythonhosted.org/packages/bf/2a/58fa1704b5cf8041564337674790426d39d630e7407e54e17a1212332959/sounddevice-0.5.0-py3-none-win_amd64.whl"),
    ("uiautomation-2.0.29-py3-none-any.whl", 198985, "5dd51c9e77e70470142a13d903be67f256c445e7cf20b47ada0ece2bdaff9f32",
     "https://files.pythonhosted.org/packages/b0/27/b9c4b33b4129805fa2c437fa13da06c71e74213ae46da098d194d89834fe/uiautomation-2.0.29-py3-none-any.whl"),
    ("comtypes-1.5.0-py3-none-any.whl", 325563, "c648ed3b243b1eb3b7cb893a873d1b35104ca1c8922061f4b1efafeb255bacb5",
     "https://files.pythonhosted.org/packages/89/dc/818b43a6766800973e1611aeaff55e20cb38e36f3c499db1795838675f44/comtypes-1.5.0-py3-none-any.whl"),
    ("safetensors-0.8.0-cp310-abi3-win_amd64.whl", 355540, "096ec1a98435df7beb08853bb5aa9081a84f23d0adc67ed1a0a10550f608373f",
     "https://files.pythonhosted.org/packages/1b/6d/3fba214c1e5e0f69991677ec3bc17023f0421776975e1de0c682dca475e2/safetensors-0.8.0-cp310-abi3-win_amd64.whl"),
    ("numpy-2.5.5-cp313-cp313-win_amd64.whl", 12573354, "e0608d1585557b68dcb6a70a41654f7536567960afad79d91752d2863b242b68",
     "https://files.pythonhosted.org/packages/45/74/bb9161943fb65caf24e4bb04c788f5c7815e6cb78ac595e7f46781033c82/numpy-2.5.5-cp313-cp313-win_amd64.whl"),
    ("torch-2.11.0+cpu-cp313-cp313-win_amd64.whl", 114468993, "ed70d4a4fc9f8b826c02fa1a9800a83820fb2fa6ae607680b53390f9ef394d85",
     "https://download.pytorch.org/whl/cpu/torch-2.11.0%2Bcpu-cp313-cp313-win_amd64.whl"),
]
INSTALLED_SIZE = 1000*MB
# Files for writing programs in C++, and the tests of the libraries. Nothing here reads them.
UNUSED = ("torch/include/", "torch/share/", "torch/bin/", "torch/test/")
TESTED = ("numpy",)
ERROR_LINES = 6
MARK, STAMP = "uchigiki-folder.txt", "uchigiki.txt"
MARK_TEXT = "打聞（うちぎき）のフォルダーです。install.py は、このファイルがあるフォルダーの中だけを、入れ替えたり消したりします。\n"
# These are exchanged as a whole. The note is there until they have been seen working, and names the ones that are the first of their kind.
PARTS = ("python", "program", "model", "voice")
NOTE = "unchecked.tmp"
MANUALS = ("README.md", "README.en.md", "LICENSE", "NOTICE")
FOLDERS = ("docs", "licenses")


class Stop(Exception):
    """It cannot go on. The text tells the user what to do."""


def say(text=""):
    print(text, flush=True)


def on_screen():
    return sys.stdout is not None and sys.stdout.isatty()


def over(text=""):
    """A line that the next one takes the place of"""
    if on_screen():
        print("\r"+" "*64+"\r"+text, end="", flush=True)


def ask(text, yes):
    """yes: do not ask"""
    if yes:
        return ""
    try:
        return input(text).strip().lower()
    except EOFError:
        return "n"


# ---- what the computer has to have ----

def version():
    for line in (HERE/"program"/"uchigiki.py").read_text(encoding="utf-8").splitlines():
        if line.startswith("VERSION = "):
            return line.split('"')[1]
    raise Stop("program フォルダーの中身が違います。zip を取り直してください。")


def system_folder():
    """A Python of 32 bits sees another folder under the name System32."""
    windows = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    return next((windows/name for name in ("Sysnative", "System32") if (windows/name).is_dir()), windows)


def version_of(path):
    """The first two numbers of a file of Windows, (0, 0) when it is not there"""
    import ctypes
    dll, found, length = ctypes.WinDLL("version"), ctypes.c_void_p(), ctypes.c_uint()
    dll.GetFileVersionInfoSizeW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
    dll.GetFileVersionInfoW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p]
    dll.VerQueryValueW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.c_void_p]
    size = dll.GetFileVersionInfoSizeW(str(path), None)
    data = ctypes.create_string_buffer(size or 1)
    if not size or not dll.GetFileVersionInfoW(str(path), 0, size, data) or not dll.VerQueryValueW(data, "\\", ctypes.byref(found), ctypes.byref(length)):
        return 0, 0
    number = ctypes.cast(found, ctypes.POINTER(ctypes.c_uint32))[2]
    return number >> 16, number & 0xffff


def runtime_missing():
    """The C++ runtime of Microsoft, which torch needs and Python does not bring along. torch was made with 14.42: with 14.34 it does not start."""
    folder = system_folder()
    return version_of(folder/"msvcp140.dll") < (14, 42) or not all((folder/name).is_file() for name in ("vcruntime140.dll", "vcruntime140_1.dll"))


def memory():
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("size", ctypes.c_uint32), ("load", ctypes.c_uint32)]+[(n, ctypes.c_uint64) for n in "abcdefg"]
    status = Status(size=ctypes.sizeof(Status))
    return status.a if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)) else 0


def check_system():
    if os.name != "nt" or sys.getwindowsversion().build < 17763:
        raise Stop("Windows 11 か、Windows 10（バージョン1809以降）で使ってください。")
    if platform.machine().upper() != "AMD64":
        raise Stop("このパソコンの CPU には対応していません。Intel か AMD の64ビット版が必要です。")
    if runtime_missing():
        raise Stop("Microsoft の「Visual C++ 再頒布可能パッケージ（x64）」の新しい版が必要です。このパソコンには、入っていないか、古い版が入っています。\n"
                   "下のアドレスをブラウザーで開いて入れてから、もう一度実行してください。\n"
                   "https://aka.ms/vs/17/release/vc_redist.x64.exe")


def check_computer(base, needed):
    check_system()
    if len(str(base)) > 110:
        raise Stop("入れる場所の名前が長すぎます。--to で、もっと短い場所を選んでください。")
    parent = next((p for p in (base, *base.parents) if p.exists()), None)
    if parent is None:
        raise Stop(f"{base.anchor} が見つかりません。--to で、ほかの場所を選んでください。")
    free = shutil.disk_usage(parent).free
    if free < needed:
        raise Stop(f"空き容量が足りません。{parent.anchor} に、あと {(needed-free)/MB/1000:.1f}GB ほど空けてください。")
    have = memory()
    if have and have < 7000*MB:
        say(f"  メモリが {have/MB/1000:.0f}GB です。打聞は約1.5GB を使うので、ほかのソフトが重くなることがあります。")


def lock_name(base, more=""):
    """The first is made as in program/uchigiki_system.py: 打聞 holds it while it is open."""
    return "Local\\Uchigiki-"+more+hashlib.sha256(str((base/"data").resolve()).casefold().encode()).hexdigest()[:16]


def running(base):
    import ctypes
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenMutexW.restype, kernel.OpenMutexW.argtypes = ctypes.c_void_p, [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.OpenMutexW(0x100000, False, lock_name(base))
    if handle:
        kernel.CloseHandle(handle)
    return bool(handle)


def only_one(base):
    """Two of these would write into the same files. -> what lets go of the lock"""
    import ctypes
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype, kernel.CreateMutexW.argtypes = ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
    kernel.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel.CreateMutexW(None, False, lock_name(base, "setup-"))
    if handle and ctypes.get_last_error() == 183:
        kernel.CloseHandle(handle)
        raise Stop("準備の画面が、もう1つ開いています。そちらを使ってください。")
    return lambda: handle and kernel.CloseHandle(handle)


def closed(base, yes):
    while running(base):
        if yes:
            raise Stop("打聞が開いています。閉じてから、もう一度実行してください。")
        if ask("打聞が開いています。閉じてから Enter を押してください（やめるときは n）: ", yes) == "n":
            raise KeyboardInterrupt


# ---- fetching ----

def digest(path):
    found = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1 << 20), b""):
            found.update(block)
    return found.hexdigest()


def right(path, item):
    try:
        return path.is_file() and path.stat().st_size == item[1] and digest(path) == item[2]
    except OSError:             # a bad place on the disk, or a file that OneDrive has not brought down
        return False


def by_python(item, part, label):
    name, size, _, address = item
    begun = part.stat().st_size if part.is_file() else 0
    if begun >= size:
        part.unlink()
        begun = 0
    shown = 0.0
    request = urllib.request.Request(address, headers={"User-Agent": "Uchigiki-setup", **({"Range": f"bytes={begun}-"} if begun else {})})
    with urllib.request.urlopen(request, timeout=60) as answer:
        if begun and answer.status != 206:
            begun = 0           # the whole file comes again
        length = answer.headers.get("Content-Length")
        if length and length != str(size-begun):
            raise OSError("別のページが返ってきました。ネットワークへのログインが要るのかもしれません")
        with part.open("ab" if begun else "wb") as out:
            for block in iter(lambda: answer.read(1 << 18), b""):
                out.write(block)
                begun += len(block)
                if begun > size:
                    break
                if time.monotonic() > shown+0.3:
                    shown = time.monotonic()
                    over(f"  {label}  {begun/MB:.0f} / {size/MB:.0f} MB")


def by_windows(item, part, label):
    """The curl of Windows. It knows every certificate that Windows would fetch when it is needed, Python only the ones that are there."""
    curl = system_folder()/"curl.exe"
    if not curl.is_file():
        raise OSError("no curl")
    if part.is_file() and part.stat().st_size >= item[1]:
        part.unlink()
    proxy = urllib.request.getproxies().get("https")
    with subprocess.Popen([str(curl), "--location", "--fail", "--silent", "--show-error", "--proto", "=https", "--proto-redir", "=https",
                           "--connect-timeout", "60", "--speed-limit", "1000", "--speed-time", "60", *(["--proxy", proxy] if proxy else []),
                           "--continue-at", "-", "--output", str(part), item[3]], stderr=subprocess.PIPE, text=True, errors="replace") as curl:
        try:
            while True:
                try:
                    why = curl.communicate(timeout=0.3)[1]
                    break
                except subprocess.TimeoutExpired:
                    over(f"  {label}  {(part.stat().st_size if part.is_file() else 0)/MB:.0f} / {item[1]/MB:.0f} MB")
        except BaseException:
            curl.kill()
            raise
    if curl.returncode:
        raise OSError((why or "").strip()[-200:])


@lru_cache(maxsize=None)
def at_hand(item):
    """It came with the zip, and it is whole."""
    return right(HERE/"parts"/item[0], item)


def get(item, folder, label):
    return HERE/"parts"/item[0] if at_hand(item) else fetch(item, folder, label)


def fetch(item, folder, label):
    path = folder/item[0]
    if right(path, item):
        return path
    part, why, windows = path.with_name(path.name+".part"), "", False
    fails, had, wrong = 0, 0, 0
    while fails < 6:
        if fails:
            time.sleep(min(2**fails, 15))
        fails += 1
        try:
            if windows:
                by_windows(item, part, label)
            else:
                by_python(item, part, label)
        except urllib.error.HTTPError as exc:
            why = str(exc.code)
            if exc.code == 416:
                part.unlink(missing_ok=True)
            elif exc.code in (401, 403, 404, 410):
                break
            continue
        except (OSError, http.client.HTTPException) as exc:
            reason = getattr(exc, "reason", exc)
            why = str(reason) or type(exc).__name__
            windows = windows or isinstance(reason, ssl.SSLCertVerificationError)
        have = part.stat().st_size if part.is_file() else 0
        if have < item[1]:
            why = why or "途中で切れました"
            if have > had+MB:           # It goes on, only slowly.
                fails = 0
            had = have
            continue
        if right(part, item):
            move(part, path)
            over()
            say(f"  {label}  {item[1]/MB:.0f} MB" if item[1] >= MB else f"  {label}")
            return path
        why, had, wrong = "中身が、決めておいた物と違います", 0, wrong+1
        part.unlink()
        if wrong == 2:
            break
    over()
    raise Stop(f"{item[0]} を取り寄せられませんでした（{why}）。\n"
               "ネットワークを確かめて、もう一度実行してください。取れた分は残っているので、続きから始まります。\n"
               f"ブラウザーで取ることもできます。下のファイルを {folder} に置いて、もう一度実行してください。\n{item[3]}")


# ---- putting it together ----

def long(path):
    """Longer names than Windows usually allows"""
    path = str(path)
    return path if path.startswith("\\\\?\\") else "\\\\?\\UNC\\"+path[2:] if path.startswith("\\\\") else "\\\\?\\"+path


def patiently(what, failed):
    """As often as it takes: a virus scanner may be looking at the file."""
    for wait in (0.3, 1, 2, 4, None):
        try:
            return what()
        except OSError:
            if wait is None:
                raise Stop(f"{failed}ませんでした。打聞を閉じて、少し待ってから、もう一度実行してください。") from None
            time.sleep(wait)


def remove(path):
    """A folder or a file of the program"""
    def once():
        # Folders in OneDrive are marked as read-only. A copy has that mark too, and Windows deletes nothing that has it.
        if path.is_dir():
            for folder, _, files in os.walk(long(path)):
                for name in ("", *files):
                    os.chmod(os.path.join(folder, name), 0o700)
            shutil.rmtree(long(path))
        elif path.exists():
            os.chmod(path, 0o700)
            path.unlink()
    patiently(once, f"{path} を消せ")


def move(path, to):
    patiently(lambda: path.replace(to), f"{to} を置け")


def aside(path):
    return path.with_name(path.name+".old")


def fresh(path):
    return path.with_name(path.name+".new")


def exchange(path):
    """The new one takes the place of path. What was there waits beside it until the new one has been seen working."""
    if path.exists():
        move(path, aside(path))
    move(fresh(path), path)


def give_up(base):
    """What nobody has seen working gives way to what was there before. A first Python will be put together once more."""
    note = base/NOTE
    first = note.read_text(encoding="ascii").split()
    for name in PARTS:
        path = base/name
        if aside(path).exists():
            remove(path)
            move(aside(path), path)
        elif name == "python" and name in first:
            remove(path/STAMP)
    remove(note)


def standing(base, name):
    """Where the folder is now that tidy() will leave under this name, or None"""
    path = base/name
    if (base/NOTE).is_file():
        if aside(path).exists():
            return aside(path)
        if name == "python" and name in (base/NOTE).read_text(encoding="ascii").split():
            return None
    return path


def tidy(base):
    """The run before this one may have ended anywhere."""
    if (base/NOTE).is_file():
        give_up(base)
    for name in PARTS:
        remove(fresh(base/name))
        remove(aside(base/name))


def unpack(archive, folder, place):
    """place: the name in the archive -> the name below folder, or None for a file that is left out"""
    made = set()
    with zipfile.ZipFile(archive) as source:
        for item in source.infolist():
            name = None if item.is_dir() else place(item.filename)
            if name is None:
                continue
            parts = name.split("/")
            if any(p in ("", ".", "..") or ":" in p or "\\" in p for p in parts):
                raise Stop(f"{archive.name} の中身が違います。")
            target = folder.joinpath(*parts)
            if target.parent not in made:
                os.makedirs(long(target.parent), exist_ok=True)
                made.add(target.parent)
            with source.open(item) as data, open(long(target), "wb") as out:
                shutil.copyfileobj(data, out, 1 << 20)


def place_of_wheel(name):
    parts = name.split("/")
    if parts[0].endswith(".data"):          # {name}.data/purelib/...: beside the others. Scripts and manuals are not needed.
        if parts[1] not in ("purelib", "platlib"):
            return None
        parts = parts[2:]
    name = "/".join(parts)
    if name.startswith(UNUSED) or name.startswith("torch/lib/") and name.endswith(".lib") or parts[0] in TESTED and "tests" in parts[:-1]:
        return None
    return name


def made_of():
    """Changes whenever the Python folder has to be another one."""
    return hashlib.sha256(json.dumps([PYTHON[2], [p[2] for p in PACKAGES], UNUSED, TESTED]).encode()).hexdigest()


def sizes(folder):
    found, left = {}, [("", long(folder))]
    while left:
        name, path = left.pop()
        with os.scandir(path) as items:
            for item in items:
                if item.is_dir():
                    left.append((name+item.name+"/", item.path))
                else:
                    found[name+item.name] = item.stat().st_size
    return found


def python_is_there(base, folder=None):
    """Of these archives, and nothing is missing: a virus scanner may have taken a file away since."""
    folder = folder or base/"python"
    try:
        made = json.loads((folder/STAMP).read_text(encoding="utf-8"))
        return made["of"] == made_of() and made["files"].items() <= sizes(folder).items()
    except (OSError, ValueError, LookupError, TypeError, AttributeError):
        return False


def make_python(new, files):
    with zipfile.ZipFile(files[PYTHON[0]]) as source:
        # The place of python.exe is the top, wherever the archive has it.
        top = min((n for n in source.namelist() if n.split("/")[-1] == "python.exe"), key=len)[:-len("python.exe")]
    unpack(files[PYTHON[0]], new, lambda name: name[len(top):] if name.startswith(top) else None)
    for i, item in enumerate(PACKAGES, 1):
        over(f"  部品  {i} / {len(PACKAGES)}")
        unpack(files[item[0]], new/"Lib"/"site-packages", place_of_wheel)
    over()
    (new/STAMP).write_text(json.dumps({"of": made_of(), "files": sizes(new)}), encoding="utf-8")


def make_single(new, item, files):
    new.mkdir()
    shutil.copyfile(files[item[0]], new/item[0])


def private(base, *args, **more):
    return subprocess.run([str(base/"python"/"python.exe"), "-E", "-s", "-X", "utf8", *map(str, args)], cwd=base, capture_output=True,
                          text=True, encoding="utf-8", errors="replace", creationflags=0x08000000, **more)


def try_out(base):
    try:
        done = private(base, base/"program"/"uchigiki.py", "--check", timeout=400)
    except subprocess.TimeoutExpired:
        raise Stop("動くかどうかを確かめられませんでした。ほかのソフトを閉じて、もう一度実行してください。") from None
    except OSError as exc:
        raise Stop(("Windows の「スマート アプリ コントロール」が Python を止めました。" if getattr(exc, "winerror", 0) == 4551 else "置いた Python を起動できませんでした。")
                   + f"\n（{exc}）") from None
    if done.returncode:
        said = "打聞を動かせませんでした。\n"+"\n".join((done.stderr or done.stdout).strip().splitlines()[-ERROR_LINES:])
        if "スマート アプリ コントロール" in said:
            raise Stop(said)            # The same files would be stopped again.
        raise Stop(said
                   + f"\n何度も出るときは、大きい方の zip（Uchigiki-{version()}.zip）を取り直して、その中の install.py を実行してください。セキュリティソフトが部品を消していることもあります。")


# ---- the shortcuts ----

START, DESKTOP = "{A77F5D77-2E2B-44C3-A6A2-ABA601054A51}", "{B4BFCC3A-DB2C-424C-B029-7FE99A87C641}"


def known_folder(ident):
    """The start menu or the desktop of the user, wherever Windows has them"""
    import ctypes
    import uuid
    path = ctypes.c_wchar_p()
    call = ctypes.windll.shell32.SHGetKnownFolderPath
    call.argtypes = [ctypes.c_char_p, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p]
    if call(uuid.UUID(ident).bytes_le, 0, None, ctypes.byref(path)):
        raise OSError("SHGetKnownFolderPath")
    found = Path(path.value)
    ctypes.windll.ole32.CoTaskMemFree(path)
    return found


def opened_by(path):
    """The folder of the copy that a shortcut of ours opens, or None"""
    try:
        data = path.read_bytes()
    except OSError:
        return None
    found = [re.search(r'-E -s "([^"\0]+)\\program\\uchigiki\.py"', data[i:].decode("utf-16-le", "ignore")) for i in (0, 1)]
    return next((Path(f[1]) for f in found if f), None)


def links():
    return [known_folder(ident)/(NAME+".lnk") for ident in (START, DESKTOP)]


def shortcuts(base):
    """Those of this copy, and no other file of that name"""
    return [path for path, folder in ((path, opened_by(path)) for path in links()) if folder and folder.resolve() == base.resolve()]


def hidden(path):
    """Windows gives a program from its store a private copy of AppData. What is written there, nobody else sees."""
    real = os.path.realpath(path).casefold()
    return "\\packages\\" in real and "\\packages\\" not in str(path).casefold()


def write_link(base, path):
    """Runs in the Python of 打聞, which has comtypes."""
    import comtypes.client
    from comtypes.persist import IPersistFile
    from comtypes.shelllink import IShellLinkW, ShellLink
    link = comtypes.client.CreateObject(ShellLink, interface=IShellLinkW)
    link.SetPath(str(base/"python"/"pythonw.exe"))
    link.SetArguments(f'-E -s "{base/"program"/"uchigiki.py"}"')
    link.SetWorkingDirectory(str(base))
    link.SetIconLocation(str(base/"program"/"uchigiki.ico"), 0)
    link.SetDescription("話した言葉を、入力欄に書きつけます")
    link.QueryInterface(IPersistFile).Save(str(path), True)


def make_link(base, folder):
    """-> whether Windows will show it"""
    path = folder/(NAME+".lnk")
    done = private(base, base/"install.py", "--link", path, "--to", base, timeout=120)
    if done.returncode:
        raise Stop("ショートカットを作れませんでした。\n"+"\n".join((done.stderr or done.stdout).strip().splitlines()[-ERROR_LINES:]))
    if hidden(path):
        path.unlink()
        return False
    return True


# ---- the two things that a user can ask for ----

def place(wanted=None):
    """The folder: the one that the user has written, else the one of this file, of the shortcut, or a new one. Never a folder with other things in it"""
    if wanted is None:
        if (HERE/MARK).is_file():
            return HERE
        found = next((f for f in map(opened_by, links()) if f and (f/MARK).is_file()), None)
    base = (found or Path.home()/"Uchigiki" if wanted is None else Path(wanted).expanduser()).resolve()
    # Whoever has set it up deletes the extracted folder. So it never goes into that one.
    if not any((f/MARK).is_file() for f in (base, base/"Uchigiki")) and (HERE in base.parents or HERE in (base, base/"Uchigiki") and not (HERE/MARK).is_file()):
        raise Stop(f"zip を展開したフォルダー（{HERE}）が、打聞を入れる場所と重なっています。\nこのフォルダーを「ダウンロード」などに移してから、もう一度実行してください。")
    for folder in (base, base/"Uchigiki"):
        if folder.exists() and not folder.is_dir():
            raise Stop(f"{folder} は、フォルダーではありません。--to で、ほかの場所を選んでください。")
        if (folder/MARK).is_file() or folder.parent != folder and not (folder.exists() and any(folder.iterdir())):
            return folder
    raise Stop(f"{folder} には、ほかの物が入っています。--to で、ほかの場所を選んでください。")


def install(base, yes=False, folders=None):
    """folders: where the shortcuts go. None: the start menu, and the desktop if the user wants that"""
    if not (HERE/"program"/"uchigiki.py").is_file():
        if HERE == base and not yes:            # A removal that has stopped halfway can go on.
            say("プログラムのファイルがありません。入れ直すときは、zip を取り直して、その中の install.py を実行してください。\n")
            return uninstall(base)
        raise Stop("zip を右クリックして「すべて展開」を選び、展開したフォルダーの install.py を実行してください。")
    new, downloads, known = version(), base/"downloads", (base/MARK).is_file()

    def missing():
        python = standing(base, "python")
        # Only names and sizes tell whether Python is whole. So the large zip, which has everything, always puts it together again.
        return ([] if python and python_is_there(base, python) and not all(map(at_hand, (PYTHON, *PACKAGES))) else [PYTHON, *PACKAGES]) \
            + ([] if right(standing(base, "model")/MODEL[0], MODEL) else [MODEL]) \
            + ([VOICE] if at_hand(VOICE) and not has_voice() else [])

    def has_voice():
        return right(standing(base, "voice")/VOICE[0], VOICE)

    def to_fetch():
        return sum(item[1] for item in wanted if not at_hand(item) and not (downloads/item[0]).is_file())
    say(f"{NAME}（うちぎき） {new} の準備\n")
    if not known:
        check_system()
    if (HERE/"parts").is_dir():
        say("zip の中の物を確かめています…\n")
    wanted = missing()
    voice = VOICE in wanted or has_voice()
    if (HERE/"parts").is_dir() and not all(map(at_hand, wanted)):
        say("zip の中に、足りないか、壊れている物があります。その分だけ取り寄せます。\n")
    say(f"  入れる場所    {base}")
    size = f"入れたあとは約{INSTALLED_SIZE/MB/1000:.1f}GB"
    lacking = [item for item in wanted if not at_hand(item)]
    if lacking:
        say("  取り寄せる物  "+"、".join((["Python（python.org）"] if PYTHON in lacking else [])
                                         + ([f"部品{n}個（pypi.org、pytorch.org）"] if (n := len([p for p in PACKAGES if p in lacking])) else [])
                                         + (["音声認識の Haas（huggingface.co）"] if MODEL in lacking else [])))
        say(f"  大きさ        ダウンロード 約{to_fetch()/MB:.0f}MB。{size}")
    elif wanted:
        say("  必要な物      Python、部品、音声認識の Haas は、この zip に入っています。ダウンロードはしません")
        say(f"  大きさ        {size}")
    if not voice:
        # Nobody can fetch it, so the zip has to come again.
        how = "この zip の中の物が、足りないか、壊れています。zip を取り直して" if (HERE/"parts").is_dir() else f"大きい方の zip（Uchigiki-{new}.zip）から"
        say(f"  入らない物    声を聞き分ける部品。{how}入れると、「自分の声を優先する」も使えます")
    if wanted:
        say("  ライセンス    部品ごとに条件があります。NOTICE と licenses フォルダーにあり、入れると同意したことになります")
    say("\n  管理者の権限は使いません。"+("途中で止めても、次は続きから始まります。" if lacking else "")+"\n")
    answer = ask("始めるときは Enter、"+("消すときは d、" if known else "")+"やめるときは n を押して Enter: ", yes)
    if answer == "d" and known:
        return uninstall(base)
    if answer:
        raise KeyboardInterrupt
    if folders is None:
        folders = [known_folder(START)]
        if known_folder(DESKTOP)/(NAME+".lnk") not in shortcuts(base) and \
                ask("デスクトップにもショートカットを置くときは y、置かないときは Enter: ", yes) == "y":
            folders.append(known_folder(DESKTOP))
    closed(base, yes)
    if known and not (lacking and (base/NOTE).is_file()):
        tidy(base)              # Something that may work stays until everything has been fetched.
    check_computer(base, to_fetch()+(INSTALLED_SIZE if wanted else 0))
    try:
        base.mkdir(parents=True, exist_ok=True)
        (base/MARK).write_text(MARK_TEXT, encoding="utf-8")
    except PermissionError:
        raise Stop(f"{base} には書き込めません。--to で、ほかの場所を選んでください。") from None
    if hidden(base/MARK):
        remove(base/MARK)
        raise Stop(f"この Python からは、{base} に入れられません。--to で、ほかの場所を選んでください。")
    downloads.mkdir(exist_ok=True)
    files = {}
    if lacking:
        say("\n1. 取り寄せています")
    for item in wanted:
        label = "Python" if item is PYTHON else "音声認識の Haas" if item is MODEL else item[0].split("-")[0]
        files[item[0]] = get(item, downloads, label)
    closed(base, yes)
    tidy(base)
    if version() != new:        # Only when HERE is base: tidy() has taken back a version that nobody has seen working.
        raise Stop(f"新しい版が動くかを確かめる前に止まっていたので、前の版（{version()}）に戻しました。\n"
                   "新しい版にするときは、zip を別の場所に展開して、その中の install.py を実行してください。")
    say(f"\n{2 if lacking else 1}. 置いています")
    if PYTHON in wanted:
        make_python(fresh(base/"python"), files)
    for name, item in (("model", MODEL), ("voice", VOICE)):
        if item in wanted:
            make_single(fresh(base/name), item, files)
    if HERE != base:
        shutil.copytree(HERE/"program", fresh(base/"program"), ignore=shutil.ignore_patterns("__pycache__"), copy_function=shutil.copyfile)
    closed(base, yes)
    news = [name for name in PARTS if fresh(base/name).exists()]
    (base/NOTE).write_text(" ".join(name for name in news if not (base/name).exists()), encoding="ascii")
    try:
        for name in news:
            exchange(base/name)
        # A damaged one would only be in the way. The version before gets it back when this one does not run.
        if "voice" not in news and (base/"voice").exists() and not has_voice():
            move(base/"voice", aside(base/"voice"))
        (base/"data").mkdir(exist_ok=True)
        say(f"\n{3 if lacking else 2}. 動くか確かめています（1分ほどかかることがあります）")
        try_out(base)
    except BaseException:
        give_up(base)
        raise
    remove(base/NOTE)           # From here on it is the new version, whatever happens.
    if HERE != base:
        for name in ("install.py", *MANUALS):
            if (HERE/name).is_file():
                shutil.copyfile(HERE/name, base/name)
        for name in FOLDERS:
            if (HERE/name).is_dir():
                remove(base/name)
                shutil.copytree(HERE/name, base/name, copy_function=shutil.copyfile)
    shown = [folder for folder in folders if make_link(base, folder)]
    if shown != folders:
        say("  この Python からは、スタートメニューに置けません。代わりに、デスクトップに置きます。")
        if not shown:
            make_link(base, known_folder(DESKTOP))
    say("  片づけています")
    tidy(base)
    remove(downloads)
    say(f"\n準備ができました。{'スタートメニュー' if shown == folders else 'デスクトップ'}の「{NAME}」から開けます。")
    if HERE in base.parents:                # The new zip was extracted around the copy that was there.
        say(f"zip は、もう消してかまいません。\n{HERE} は、打聞がこの中にあるので、消さないでください。")
    elif HERE != base:
        say("zip と、それを展開したフォルダーは、もう消してかまいません。")
    elif (HERE/"parts").is_dir():           # The zip was extracted over the copy that was there.
        say("zip と、parts フォルダーは、もう消してかまいません。")


def uninstall(base, yes=False):
    if not (base/MARK).is_file():
        raise Stop(f"{base} に、{NAME}は入っていません。")
    data = base/"data"
    kept = data.is_dir() and any(data.iterdir())
    say(f"{base} の{NAME}を消します。\n")
    answer = "1" if yes else ask(("辞書と設定を残すときは 1、" if kept else "")+"全部消すときは 2、やめるときは Enter だけを押してください: ", False)
    if answer not in ("1", "2"):
        raise KeyboardInterrupt
    closed(base, yes)
    say("消しています")
    # The words of the user first, the mark last: when this stops halfway, the next run can go on.
    kept = kept and answer == "1"
    if not kept:
        remove(data)
    for path in shortcuts(base):
        remove(path)
    # Only what this program has made. Anything else in the folder stays. Without the program install.py would ask for the zip.
    for name in ("python", "model", "voice", "program"):
        for path in (base/name, fresh(base/name), aside(base/name)):
            remove(path)
    for item in (PYTHON, *PACKAGES, MODEL, VOICE):
        remove(base/"parts"/item[0])
    if (base/"parts").is_dir() and not any((base/"parts").iterdir()):
        remove(base/"parts")
    for name in ("downloads", *FOLDERS, NOTE, *MANUALS, "CHANGELOG.md", "install.py"):          # install.py is in the memory by now
        remove(base/name)
    if kept:
        return say(f"消しました。辞書と設定は {data} に残っています。")
    remove(base/MARK)
    os.chdir(base.parent)
    try:
        os.chmod(base, 0o700)
        base.rmdir()
        say("消しました。")
    except OSError:
        say(f"消しました。{base} は、この画面を閉じてから消せます。" if not any(base.iterdir()) else f"消しました。{base} には、ほかの物が残っています。")


def main(args):
    wanted = None
    if "--to" in args:
        at = args.index("--to")
        if at+1 >= len(args):
            raise Stop("--to の後に、入れる場所を書いてください。")
        wanted = args[at+1]
        del args[at:at+2]
    if args[:1] == ["--link"]:
        return write_link(Path(wanted), Path(args[1]))
    unknown = [a for a in args if a not in ("--yes", "--remove")]
    if unknown:
        raise Stop(f"{unknown[0]} は使えません。\n\n{__doc__.split('Everything')[0].strip()}")
    base, yes = place(wanted), "--yes" in args
    let_go = only_one(base)
    try:
        return uninstall(base, yes) if "--remove" in args else install(base, yes)
    finally:
        let_go()            # The window may stay open for a while.


def trouble(exc):
    """Whatever nobody has thought of"""
    # copytree only passes on the text of what went wrong.
    if getattr(exc, "errno", None) == 28 or getattr(exc, "winerror", None) in (39, 112) or re.search(r"\[(Errno 28|WinError (39|112))\]", str(exc)):
        return "空き容量が足りなくなりました。空けてから、もう一度実行してください。"
    return f"途中で止まりました。少し待ってから、もう一度実行してください。\n（{type(exc).__name__}: {exc}）"


if __name__ == "__main__":
    code = 0
    if sys.stdout is not None:
        sys.stdout.reconfigure(errors="replace")
    try:
        main(sys.argv[1:])
    except Stop as exc:
        say(f"\n{exc}")
        code = 1
    except KeyboardInterrupt:
        say("\nやめました。")
        code = 1
    except Exception as exc:
        say(f"\n{trouble(exc)}")
        code = 1
    # Whoever has started it with a double click wants to read the last lines.
    if "--link" not in sys.argv and "--yes" not in sys.argv and sys.stdin is not None and sys.stdin.isatty():
        ask("\nEnter を押すと閉じます。", False)
    sys.exit(code)
