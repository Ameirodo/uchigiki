"""What the program needs from the computer besides the fields and the sound.

One running copy, the text that a sudden end would lose, a list of errors without any dictated
word, and whether Windows lets desktop programs use the microphone. Nothing here uses the network.
"""
import ctypes as C
from ctypes import wintypes as W
import hashlib
import json
import os
from pathlib import Path
import time

TITLE = "打聞"
ERRORS_LIMIT = 40000


def tell(text):
    """A plain message box, for the time when there is no window yet."""
    C.WinDLL("user32").MessageBoxW(None, text, TITLE, 0x10040)


# ---- one running copy ----

def lock_name(data):
    """The same for every copy that uses these files of the user."""
    return "Local\\Uchigiki-" + hashlib.sha256(str(Path(data).resolve()).casefold().encode()).hexdigest()[:16]


def only_one(data, wait=6.0):
    """-> something to hold while the program runs. None: another copy is running, and has been brought to the front"""
    kernel = C.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype, kernel.CreateMutexW.argtypes = W.HANDLE, [C.c_void_p, W.BOOL, W.LPCWSTR]
    kernel.CloseHandle.argtypes = [W.HANDLE]
    user = C.WinDLL("user32")
    user.FindWindowW.restype, user.FindWindowW.argtypes = W.HWND, [W.LPCWSTR, W.LPCWSTR]
    for name in ("ShowWindowAsync", "SetForegroundWindow", "IsIconic", "IsHungAppWindow"):
        getattr(user, name).argtypes = [W.HWND, C.c_int] if name == "ShowWindowAsync" else [W.HWND]
    until = time.monotonic() + wait
    while True:
        handle = kernel.CreateMutexW(None, False, lock_name(data))
        if not handle:
            return True         # Without the lock the program still works.
        if C.get_last_error() != 183:
            return handle
        kernel.CloseHandle(handle)
        window = user.FindWindowW("TkTopLevel", TITLE)
        if window:
            if user.IsHungAppWindow(window):
                tell("開いている打聞が応答していません。タスク マネージャーで終了してから、もう一度開いてください。")
                return None
            if user.IsIconic(window):
                user.ShowWindowAsync(window, 9)
            user.SetForegroundWindow(window)
            return None
        # The other one is just closing, or has no window yet.
        if time.monotonic() > until:
            tell("打聞はもう開いています。画面が見つからないときは、パソコンを再起動してください。")
            return None
        time.sleep(0.2)


# ---- the text that is in no field yet ----

class Blob(C.Structure):
    _fields_ = [("size", W.DWORD), ("data", C.POINTER(C.c_char))]


def _protection(name, data):
    """Encryption by Windows for this user of this computer (DPAPI)."""
    source, out = Blob(len(data), C.cast(C.create_string_buffer(data, len(data)), C.POINTER(C.c_char))), Blob()
    call = getattr(C.WinDLL("crypt32", use_last_error=True), name)
    call.restype = W.BOOL
    call.argtypes = [C.POINTER(Blob), C.c_void_p, C.c_void_p, C.c_void_p, C.c_void_p, W.DWORD, C.POINTER(Blob)]
    if not call(C.byref(source), None, None, None, None, 1, C.byref(out)):
        raise OSError(C.get_last_error(), name)
    try:
        return C.string_at(out.data, out.size)
    finally:
        free = C.WinDLL("kernel32").LocalFree
        free.restype, free.argtypes = C.c_void_p, [C.c_void_p]
        free(C.cast(out.data, C.c_void_p))


class Seen(str):
    """A text that has been put away, pasted or looked at. It stays in the list, and the next start does not speak of it."""


class Again(Seen):
    """The start before has shown it already. After this one it is gone."""


class Rescue:
    """The texts of the user that would be lost if the program ended without being closed.

    The file is encrypted, is there only while such a text exists, and goes away when the program is closed.
    """
    def __init__(self, path):
        self.path, self.kept = Path(path), []       # None: what is in the file is not what it should be
        self.missed = False     # another program has held the file of the last run until now

    def read(self, waits=(0.05, 0.1, 0.3, 0.5, None)):
        """What the last run left behind. Empty: it was closed, or nothing can be read."""
        self.missed = False
        for wait in waits:
            try:
                texts = json.loads(_protection("CryptUnprotectData", self.path.read_bytes()))
                notes = texts.pop() if texts and isinstance(texts[-1], dict) else {}
                seen, again = notes.get("seen", ()), notes.get("again", ())
                found = [Seen(text) if i in seen else text for i, text in enumerate(texts) if isinstance(text, str) and text.strip() and i not in again]
                self.kept = None if again else found
                return list(found)
            except PermissionError:         # a virus scanner looks at the file
                self.missed = wait is None
                time.sleep(wait or 0)
            except (OSError, ValueError, TypeError):
                break
        return []

    def keep(self, texts):
        """Called often. It writes only when the texts have changed. Never without encryption. -> what the last run left, if it could not be read before"""
        if self.missed:
            # Written over, they would be lost for good.
            return self.read((None,))
        texts = [text for text in texts if text.strip()]
        if self.kept is not None and [(type(text), text) for text in texts] == [(type(text), text) for text in self.kept]:
            return
        if not texts:
            return self.clear((None,))
        notes = {name: [i for i, text in enumerate(texts) if type(text) is kind] for name, kind in (("seen", Seen), ("again", Again))}
        fresh = self.path.with_suffix(".editing")
        try:
            fresh.write_bytes(_protection("CryptProtectData", json.dumps([*texts, notes] if any(notes.values()) else texts).encode()))
            fresh.replace(self.path)
        except OSError:
            return              # Somebody looks at the file just now. The next call tries again.
        self.kept = texts

    def clear(self, waits=(0.05, 0.1, 0.3, None)):
        if self.missed and (self.read((None,)) or self.missed):
            return              # Nobody has seen these texts yet. The next start shows them.
        self.kept = []
        for path in (self.path, self.path.with_suffix(".editing")):
            for wait in waits:
                try:
                    path.unlink(missing_ok=True)
                    break
                except OSError:
                    if wait is None:
                        self.kept = None        # still there: the next look tries again
                    time.sleep(wait or 0)


# ---- errors ----

def note_error(data, version, exc, trace=None):
    """Where the program failed, for a report. Neither the message of the error nor any value: it could hold dictated words."""
    try:
        path, trace, lines = Path(data)/"error.txt", trace or exc.__traceback__, []
        while trace is not None:
            code = trace.tb_frame.f_code
            lines.append(f"  {os.path.basename(code.co_filename)}:{trace.tb_lineno} {code.co_name}")
            trace = trace.tb_next
        number = getattr(exc, "winerror", None) or getattr(exc, "errno", None)
        entry = "\n".join([f"{time.strftime('%Y-%m-%d %H:%M:%S')} {version} {type(exc).__name__}" + (f" {number}" if number else ""), *lines[-12:], ""])
        old = path.read_text(encoding="utf-8") if path.is_file() else ""
        path.write_text((old + entry)[-ERRORS_LIMIT:], encoding="utf-8")
    except Exception:
        pass


# ---- the microphone and Windows ----

def microphone_denied():
    """The privacy settings of Windows keep desktop programs from the microphone."""
    import winreg
    path = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
    for root, key in ((winreg.HKEY_LOCAL_MACHINE, path), (winreg.HKEY_CURRENT_USER, path), (winreg.HKEY_CURRENT_USER, path + r"\NonPackaged")):
        try:
            with winreg.OpenKey(root, key) as found:
                if winreg.QueryValueEx(found, "Value")[0] == "Deny":
                    return True
        except OSError:
            pass
    return False
