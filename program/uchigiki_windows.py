"""Enter a text where the text cursor is: one Ctrl+V into the field the user was just in.

Never Enter, never single characters, never a second paste by itself. A password field, a
read-only field, a terminal and the address bar of a browser are not destinations. A field is
judged by what Windows reports about it, not by the name of its application.

Reader, at the end, is another part of Windows: it tells how Japanese is read.
"""
import ctypes as C
from ctypes import wintypes as W
from dataclasses import dataclass, field
import os
from pathlib import Path
import queue
import re
import threading
import time
import unicodedata
from urllib.parse import urlsplit
import uuid

from uchigiki_paste import RecoveryPending, WindowsClipboard, paste_keys

BROWSERS = {"chrome.exe","msedge.exe"}
# Listening may start by itself only in the message field of these apps or of a chat page.
# It says nothing about where a text may be entered.
CHAT_APPS = {"chatgpt.exe","chatgpt classic.exe","claude.exe","codex.exe","antigravity.exe","gemini.exe"}
ADDRESS_IDS = {"address edit box","addresseditbox","omnibox","urlbar-input"}
TERMINALS = {"windowsterminal.exe","openconsole.exe","conhost.exe","powershell.exe","pwsh.exe",
             "cmd.exe","mintty.exe","putty.exe","wezterm-gui.exe","alacritty.exe","wt.exe","wsl.exe","bash.exe","nu.exe",
             "ttermpro.exe","rlogin.exe","mobaxterm.exe","kitty.exe","kitty_portable.exe","tabby.exe","hyper.exe","warp.exe",
             "ghostty.exe","rio.exe","contour.exe","conemu.exe","conemu64.exe","securecrt.exe","xshell.exe","xshellcore.exe",
             "termius.exe","fluentterminal.app.exe","extraterm.exe","waveterm.exe","poderosa.exe"}
SHELL = {"searchhost.exe","searchapp.exe","startmenuexperiencehost.exe","shellexperiencehost.exe",
         "textinputhost.exe","lockapp.exe","logonui.exe","consent.exe","credentialuibroker.exe"}
# Input proxies of code editors. Pasting works, reading back does not show the document.
PROXY_CLASSES = ("inputarea","monaco","native-edit-context","ace_text-input","cm-content")
NAMES = {"chatgpt.exe":"ChatGPT","chatgpt classic.exe":"ChatGPT Classic","claude.exe":"Claude",
         "codex.exe":"Codex","antigravity.exe":"Antigravity","gemini.exe":"Gemini","chrome.exe":"Chrome",
         "msedge.exe":"Edge","code.exe":"VS Code","cursor.exe":"Cursor","notepad.exe":"メモ帳",
         "winword.exe":"Word","excel.exe":"Excel","discord.exe":"Discord","slack.exe":"Slack",
         "obsidian.exe":"Obsidian","firefox.exe":"Firefox"}
EDIT, COMBO, GROUP, CUSTOM, DOCUMENT, PANE = 50004, 50003, 50026, 50025, 50030, 50033
KINDS = {EDIT:"編集欄",COMBO:"編集欄",GROUP:"グループ",CUSTOM:"独自の部品",DOCUMENT:"文書",PANE:"画面の枠",
         50000:"ボタン",50005:"リンク",50007:"一覧の項目",50008:"一覧",50011:"メニュー項目",50019:"タブ",
         50020:"文字",50024:"ツリーの項目",50032:"ウィンドウ"}
VALUE, TEXT, TEXTEDIT = 10002, 10014, 10032
# The window tells nothing about the part that has the focus. Not a field, and not the opposite.
UNSEEN = "欄の情報がない画面"


def public_chat_surface(address):
    """The public chat site of an address, or None. The address is neither kept nor shown."""
    if not isinstance(address,str) or not address or len(address)>4000:
        return None
    raw=address.strip()
    try:
        u=urlsplit(raw if "://" in raw else "https://"+raw)
        if u.scheme!="https" or u.username is not None or u.password is not None or u.port not in (None,443):
            return None
    except ValueError:
        return None
    return {"chatgpt.com":"ChatGPT","claude.ai":"Claude","gemini.google.com":"Gemini"}.get(u.hostname)


@dataclass(frozen=True)
class Spot:
    """The field that holds the text cursor. Equal while it is the same field of the same window."""
    top: int
    pid: int
    runtime: tuple
    process: str = field(default="",compare=False)
    kind: str = field(default="",compare=False)
    chat: bool = field(default=False,compare=False)    # listening may start here by itself
    proxy: bool = field(default=False,compare=False)   # the text around the cursor cannot be read
    element: object = field(default=None,compare=False,repr=False)
    blind: bool = field(default=False,compare=False)   # only the window is known. Never used unasked

    @property
    def label(self):
        return NAMES.get(self.process) or Path(self.process).stem or "入力欄"


class GUI(C.Structure):
    _fields_ = [("cbSize", W.DWORD), ("flags", W.DWORD)] + [
        (name, W.HWND) for name in ("active", "focus", "capture", "menu", "move", "caret")
    ] + [("rect", W.RECT)]


def configure(dll, specs):
    for name, (result, args) in specs.items():
        fn = getattr(dll, name)
        fn.restype, fn.argtypes = result, args
    return dll


def units(text):
    return len(text.encode("utf-16-le"))//2


def plain(text):
    """Text for a comparison only. Editors show line ends, blanks and objects in several ways."""
    return "".join(ch for ch in text or "" if not ch.isspace() and ch not in "\ufffc\u200b\u200c\ufeff\u2060")


def letters(text):
    """Letters and digits only. An editor may turn "- " into a list and an emoji into a picture."""
    return "".join(ch for ch in text or "" if ch.isalnum())


class Windows:
    shortcuts = ()       # their keys

    def __init__(self):
        from uiautomation.uiautomation import _AutomationClient
        client = _AutomationClient.instance()
        self.client, self.core = client.IUIAutomation, client.UIAutomationCore
        self.api = configure(C.WinDLL("user32", use_last_error=True), {
            "GetForegroundWindow": (W.HWND, []),
            "GetAncestor": (W.HWND, [W.HWND, W.UINT]),
            "SetForegroundWindow": (W.BOOL, [W.HWND]),
            "IsWindow": (W.BOOL, [W.HWND]),
            "IsIconic": (W.BOOL, [W.HWND]),
            "ShowWindow": (W.BOOL, [W.HWND, C.c_int]),
            "GetClassNameW": (C.c_int, [W.HWND, W.LPWSTR, C.c_int]),
            "GetWindowThreadProcessId": (W.DWORD, [W.HWND, C.POINTER(W.DWORD)]),
            "RegisterHotKey": (W.BOOL, [W.HWND, C.c_int, W.UINT, W.UINT]),
            "UnregisterHotKey": (W.BOOL, [W.HWND, C.c_int]),
            "MonitorFromWindow": (W.HANDLE, [W.HWND, W.DWORD]),
            "MonitorFromPoint": (W.HANDLE, [W.POINT, W.DWORD]),
            "GetWindowRect": (W.BOOL, [W.HWND, C.POINTER(W.RECT)]),
            "SetWindowRgn": (C.c_int, [W.HWND, W.HANDLE, W.BOOL]),
            "GetCursorPos": (W.BOOL, [C.POINTER(W.POINT)]),
            "ClientToScreen": (W.BOOL, [W.HWND, C.POINTER(W.POINT)]),
            "ReleaseCapture": (W.BOOL, []),
            "PostMessageW": (W.BOOL, [W.HWND, W.UINT, W.WPARAM, W.LPARAM]),
            "GetMonitorInfoW": (W.BOOL, [W.HANDLE, C.c_void_p]),
            "GetGUIThreadInfo": (W.BOOL, [W.DWORD, C.c_void_p]),
            "PeekMessageW": (W.BOOL, [C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT]),
            "GetAsyncKeyState": (C.c_short, [C.c_int]),
            "SendMessageTimeoutW": (W.LPARAM, [W.HWND, W.UINT, W.WPARAM, W.LPARAM,
                                                W.UINT, W.UINT, C.POINTER(C.c_size_t)]),
        })
        self.gdi = configure(C.WinDLL("gdi32"), {
            "CreateRoundRectRgn": (W.HANDLE, [C.c_int]*6),
            "DeleteObject": (W.BOOL, [W.HANDLE]),
        })
        self.dwm = configure(C.WinDLL("dwmapi"), {"DwmGetWindowAttribute": (C.c_long, [W.HWND, W.DWORD, C.c_void_p, W.DWORD])})
        self.kernel = configure(C.WinDLL("kernel32", use_last_error=True), {
            "OpenProcess": (W.HANDLE, [W.DWORD, W.BOOL, W.DWORD]),
            "QueryFullProcessImageNameW": (W.BOOL, [W.HANDLE, W.DWORD, W.LPWSTR, C.POINTER(W.DWORD)]),
            "CloseHandle": (W.BOOL, [W.HANDLE]),
            "GetCurrentThreadId": (W.DWORD, []),
        })

    # Windows and processes

    def front(self):
        return self.api.GetForegroundWindow() or 0

    def work_area(self, window=None, at=None):
        """Left, top, right and bottom of the free part of the monitor a window is on. at: of the one nearest to this point"""
        info = (W.DWORD*10)(40)
        monitor = self.api.MonitorFromPoint(W.POINT(*at), 2) if at else self.api.MonitorFromWindow(window, 2 if window else 1)
        if not self.api.GetMonitorInfoW(monitor, info):
            return None
        *_, end, left, top, right, bottom = C.cast(info, C.POINTER(C.c_long))[1:9]
        # A taskbar that hides itself comes when the mouse is at the edge of the monitor: no window may lie on that.
        return left, top, right, bottom-16 if bottom == end else bottom

    def sides(self, at):
        """The left and the right side of the whole monitor nearest to this point"""
        info = (W.DWORD*10)(40)
        if not self.api.GetMonitorInfoW(self.api.MonitorFromPoint(W.POINT(*at), 2), info):
            return -100000, -100000
        return tuple(C.cast(info, C.POINTER(C.c_long))[1:4:2])

    def edges(self, window):
        """What Windows puts around one of our windows: at every side and below, and above with the title"""
        whole, inside = W.RECT(), W.POINT()
        if not self.api.GetWindowRect(window, C.byref(whole)) or not self.api.ClientToScreen(window, C.byref(inside)) or inside.x <= whole.left:
            return None
        return inside.x-whole.left, inside.y-whole.top

    def crop(self, window, box=None, corner=0):
        """Only this part of one of our windows is there, for the eye and for the mouse: left, top, width, height. None: all of it, with its title"""
        region = None
        if box:
            left, top, width, height = box
            region = self.gdi.CreateRoundRectRgn(left, top, left+width+1, top+height+1, 2*corner, 2*corner)
        # From here on it belongs to Windows, unless that refuses.
        if not self.api.SetWindowRgn(window, region, True) and region:
            self.gdi.DeleteObject(region)

    def grab(self, window):
        """The mouse was pressed on one of our windows that shows no title. Windows moves it along, as if it had been taken by one."""
        at = W.POINT()
        self.api.GetCursorPos(C.byref(at))
        self.api.ReleaseCapture()
        self.api.PostMessageW(window, 0xA1, 2, (at.y & 0xFFFF) << 16 | at.x & 0xFFFF)

    def hidden_rim(self, window):
        """How far the frame of a window goes beyond what is seen of it: at the left, at the right and below."""
        whole, shown = W.RECT(), W.RECT()
        try:
            if self.dwm.DwmGetWindowAttribute(window, 9, C.byref(shown), C.sizeof(shown)) or not self.api.GetWindowRect(window, C.byref(whole)):
                return 0, 0, 0
        except OSError:
            return 0, 0, 0
        more = shown.left-whole.left, whole.right-shown.right, whole.bottom-shown.bottom
        return more if all(0 <= x <= 40 for x in more) else (0, 0, 0)

    def title_held(self):
        """The user holds the title or an edge of a window of this thread."""
        info = GUI(cbSize=C.sizeof(GUI))
        return bool(self.api.GetGUIThreadInfo(self.kernel.GetCurrentThreadId(), C.byref(info)) and info.flags & 2)

    def owner_of(self, top):
        pid = W.DWORD()
        return pid.value if top and self.api.GetWindowThreadProcessId(top, C.byref(pid)) else 0

    def mine(self, top):
        return bool(top) and self.owner_of(top) == os.getpid()

    def console(self, top):
        """A classic console window. It belongs to the program that runs in it, whatever its name."""
        name = C.create_unicode_buffer(64)
        self.api.GetClassNameW(top, name, len(name))
        return name.value == "ConsoleWindowClass"

    def process_name(self, pid):
        handle = self.kernel.OpenProcess(0x1000, False, pid) if pid else None
        if not handle:
            return ""
        try:
            path = C.create_unicode_buffer(1024)
            size = W.DWORD(len(path))
            if not self.kernel.QueryFullProcessImageNameW(handle, 0, path, C.byref(size)):
                return ""
            return Path(path.value).name.casefold()
        finally:
            self.kernel.CloseHandle(handle)

    def alive(self, spot):
        return spot is not None and self.owner_of(spot.top) == spot.pid

    def released(self):
        return not any(self.api.GetAsyncKeyState(k) & 0x8000 for k in
                       (1,2,4,8,9,0x0d,0x10,0x11,0x12,0x1b,0x20,0x2e,0x5b,0x5c,*self.shortcuts))

    def bring(self, spot):
        """Return to the window of the field. Asked only while the program itself is in front."""
        if self.api.IsIconic(spot.top):
            self.api.ShowWindow(spot.top, 9)
        return bool(self.api.SetForegroundWindow(spot.top))

    # The focused field

    def focused(self):
        return self.client.GetFocusedElement()

    def pattern(self, element, ident, interface):
        try:
            found = element.GetCurrentPattern(ident)
            return found.QueryInterface(getattr(self.core, interface)) if found else None
        except Exception:
            return None

    def text(self, element):
        return self.pattern(element, TEXT, "IUIAutomationTextPattern")

    def root(self, element):
        """The top-level window an element belongs to."""
        walker = self.client.ControlViewWalker
        for _ in range(80):
            if not element:
                return 0
            handle = element.CurrentNativeWindowHandle
            if handle:
                return self.api.GetAncestor(handle, 2) or 0
            element = walker.GetParentElement(element)
        return 0

    def refusal(self, element):
        """Why no text may be entered in an element, or "" when it takes text. Never reads its text."""
        kind = element.CurrentControlType
        if element.CurrentIsPassword:
            return "パスワード欄"
        name = KINDS.get(kind, "その他の部品")
        if not element.CurrentIsEnabled:
            return "使えない欄"
        if str(element.CurrentAutomationId or "").casefold() in ADDRESS_IDS:
            return "アドレス欄"
        words = str(element.CurrentClassName or "").casefold()
        if "omnibox" in words:
            return "アドレス欄"
        if "xterm" in words or "terminal" in words or "consolewindowclass" in words:
            return "端末"
        value = self.pattern(element, VALUE, "IUIAutomationValuePattern")
        if value and value.CurrentIsReadOnly:
            return "読み取り専用・" + name
        text = self.text(element)
        state = None
        if text:
            state = text.DocumentRange.GetAttributeValue(40015)
            if state is True:
                return "読み取り専用・" + name
        editor = bool(self.pattern(element, TEXTEDIT, "IUIAutomationTextEditPattern"))
        if kind == EDIT:
            # A date or color control of a page is an Edit without any text.
            web = str(element.CurrentFrameworkId or "").casefold() == "chrome"
            return "" if text or editor or (value and not web) else "文字の欄ではない部品"
        return "" if editor or (text and state is False) else name

    def address(self, element):
        """The address of the page an element belongs to. Used at once and not kept."""
        walker = self.client.ControlViewWalker
        for _ in range(80):
            if not element:
                return None
            if (element.CurrentControlType == DOCUMENT and
                    str(element.CurrentAutomationId or "").casefold() == "rootwebarea"):
                value = self.pattern(element, VALUE, "IUIAutomationValuePattern")
                return value.CurrentValue if value else None
            element = walker.GetParentElement(element)
        return None

    def chat_field(self, element, process):
        """The message field of a chat, where listening may start by itself."""
        words = str(element.CurrentClassName or "").casefold()
        if (any(word in words for word in PROXY_CLASSES) or
                "multiline=true" not in str(element.CurrentAriaProperties or "").casefold()):
            return False
        return process in CHAT_APPS or (process in BROWSERS and bool(public_chat_surface(self.address(element))))

    def look(self):
        """(spot, "") for the field with the text cursor in the front window, else (None, why)."""
        try:
            top = self.front()
            if not top:
                return None, "前面のウィンドウなし"
            pid = self.owner_of(top)
            if pid == os.getpid():
                return None, "打聞の画面"
            process = self.process_name(pid)
            if process in TERMINALS or self.console(top):
                return None, "端末"
            if process in SHELL:
                return None, "Windowsの画面"
            element = self.focused()
            why = self.refusal(element) if element else ""
            if why or not element:
                # The task bar and the desktop are passed on the way to this program. They hold no field.
                unknown = not element or self.silent(element, why)
                return None, why if not unknown else "Windowsの画面" if process == "explorer.exe" else UNSEEN
            runtime = tuple(element.GetRuntimeId() or ())
            if not runtime or self.root(element) != top:
                return None, "前面と別のウィンドウ"
            words = str(element.CurrentClassName or "").casefold()
            spot = Spot(top, pid, runtime, process, KINDS.get(element.CurrentControlType, "その他の部品"),
                        self.chat_field(element, process), any(word in words for word in PROXY_CLASSES), element)
            return (spot, "") if self.front() == top else (None, "切り替え中")
        except Exception:
            # A page can replace its elements between two questions.
            return None, "読み取り不可"

    def silent(self, element, why):
        """Only the frame of the window answers. Some programs never say more, some only later."""
        kind = element.CurrentControlType
        return (why == KINDS.get(kind, "その他の部品") and kind in (PANE, CUSTOM, 50032)
                and "multiline=" not in str(element.CurrentAriaProperties or "").casefold())

    def unseen(self):
        """A spot for the front window itself, for a user who says that the cursor is there."""
        top = self.front()
        pid = self.owner_of(top)
        return Spot(top, pid, (), self.process_name(pid), UNSEEN, proxy=True, blind=True)

    def usable(self, spot):
        """The remembered field is still there and still takes text."""
        try:
            return (self.alive(spot) and tuple(spot.element.GetRuntimeId() or ()) == spot.runtime
                    and not self.refusal(spot.element) and not spot.element.CurrentIsOffscreen
                    and self.root(spot.element) == spot.top)
        except Exception:
            return False

    def refocus(self, spot):
        try:
            if self.front() != spot.top or not self.usable(spot):
                return False
            spot.element.SetFocus()
            return True
        except Exception:
            return False

    # The text cursor

    def classic(self, element):
        """The handle of a plain Windows text box. It has no text ranges, but answers messages."""
        words = str(element.CurrentClassName or "").casefold()
        return (element.CurrentNativeWindowHandle or 0) if words == "edit" or ".edit." in words else 0

    def ask(self, handle, message, first=0, second=0):
        out = C.c_size_t()
        if not self.api.SendMessageTimeoutW(handle, message, first, second, 2, 400, C.byref(out)):
            raise RuntimeError("no answer")
        return out.value

    def marks(self, handle):
        """(start, end of the selection, length) of a plain text box."""
        start, end = W.DWORD(), W.DWORD()
        self.ask(handle, 0x00B0, C.addressof(start), C.addressof(end))
        return start.value, end.value, self.ask(handle, 0x000E)

    def caret(self, spot):
        """空欄 先頭 途中 末尾 選択中 不明. No text is read except whether a selection holds any."""
        try:
            # CodeMirror tells its selection. The input parts of the other code editors do not.
            if spot.proxy and "cm-content" not in str(spot.element.CurrentClassName or "").casefold():
                return "不明"
            box = self.classic(spot.element)
            if box:
                start, end, length = self.marks(box)
                return ("選択中" if start != end else "空欄" if not length else "先頭" if not start
                        else "末尾" if end == length else "途中")
            text = self.text(spot.element)
            handle = spot.element.CurrentNativeWindowHandle
            if not text and handle and spot.element.CurrentControlType == EDIT:
                # An older text box. Its count of characters is its own, but it knows a selection.
                start, end, _ = self.marks(handle)
                return "選択中" if start != end else "不明"
            chosen = text.GetSelection() if text else None
            if not chosen or chosen.Length != 1:
                return "不明"
            here, whole = chosen.GetElement(0), text.DocumentRange
            if here.CompareEndpoints(0, here, 1) != 0:
                # Select all in an empty field holds a line end only. A picture is an object character.
                return "選択中" if re.search("[^\\s\u200b\u200c\ufeff\u2060]", here.GetText(-1) or "") else "不明"
            first = here.CompareEndpoints(0, whole, 0) <= 0
            last = here.CompareEndpoints(1, whole, 1) >= 0
            return "空欄" if first and last else "先頭" if first else "末尾" if last else "途中"
        except Exception:
            return "不明"

    def before(self, spot, count):
        """(text of at most count characters before the cursor, whether that is all), or None.

        Never beyond the start of this field: the next step back would be another field of the page.
        """
        if spot.proxy:
            return None
        try:
            box = self.classic(spot.element)
            if box:
                return self.classic_before(box, count)
            text = self.text(spot.element)
            chosen = text.GetSelection() if text else None
            if not chosen or chosen.Length != 1:
                return None
            here, whole = chosen.GetElement(0), text.DocumentRange
            part = here.Clone()
            part.MoveEndpointByRange(1, here, 0)
            moved = part.MoveEndpointByUnit(0, 0, -count)
            all_of_it = -moved < count or part.CompareEndpoints(0, whole, 0) <= 0
            if part.CompareEndpoints(0, whole, 0) < 0:
                part.MoveEndpointByRange(0, whole, 0)
            return part.GetText(-1) or "", all_of_it
        except Exception:
            return None


    def classic_before(self, box, count):
        start, _, _ = self.marks(box)
        if start > 200000:
            return None
        # Such a box only hands out its text from the start. Keep the end of it, clear the rest.
        buf = C.create_unicode_buffer(start+1)
        try:
            self.ask(box, 0x000D, start+1, C.addressof(buf))
            return C.wstring_at(C.addressof(buf)+2*max(0, start-count), min(start, count)), start <= count
        finally:
            C.memset(buf, 0, C.sizeof(buf))


class Clipboard(WindowsClipboard):
    """Save and put back what the user copied. What cannot be put back is not overwritten unasked."""
    # Bookkeeping of OLE and duplicates Windows makes itself from a format that is saved.
    COMPANIONS = {"DataObject","Ole Private Data"}
    MAX_BYTES = 128 * 1024 * 1024   # a screenshot of a 4K screen has to fit

    def __init__(self, api, k32):
        super().__init__(api, k32)
        self.discard = False

    def _open(self, owner):
        """Programs that keep a history open the clipboard for a moment after every copy."""
        for _ in range(60):
            if self.api.OpenClipboard(owner):
                return
            time.sleep(0.005)
        super()._open(owner)

    def _snapshot(self):
        if self.discard:
            return {}
        api, k32, formats, fmt = self.api, self.k32, [], 0
        while True:
            C.set_last_error(0)
            fmt = api.EnumClipboardFormats(fmt)
            if not fmt:
                if C.get_last_error():
                    raise RuntimeError("クリップボードを確認できません。")
                break
            formats.append(fmt)
        picture, files = {8,17} & set(formats), 15 in formats
        # Windows lists what was copied before the other form of the picture it makes from it.
        double = [fmt for fmt in formats if fmt in (8,17)][1:]
        saved, total = {}, 0
        for fmt in formats:
            if fmt in double:
                continue
            label = ""
            if fmt >= 0xC000:
                name = C.create_unicode_buffer(256)
                api.GetClipboardFormatNameW(fmt, name, len(name))
                label = name.value
            if (fmt in (2,9) and picture) or label in self.COMPANIONS or (files and label.startswith("FileContents")):
                continue
            if fmt not in (1,4,5,6,7,8,10,11,12,13,15,16,17) and not label:
                # A drawing handle or a private format of its owner. Not a block of memory.
                raise RuntimeError("復元できない形式")
            handle = api.GetClipboardData(fmt)
            size = k32.GlobalSize(handle) if handle else 0
            total += size
            if not size or total > self.MAX_BYTES:
                raise RuntimeError("復元できない形式")
            ptr = k32.GlobalLock(handle)
            if not ptr:
                raise RuntimeError("復元できない形式")
            try:
                saved[fmt] = C.string_at(ptr, size)
            finally:
                k32.GlobalUnlock(handle)
        return saved


class Paste:
    """The clipboard for one Ctrl+V. The copy of the user goes back afterwards."""
    WAIT = 4.5    # a field that cannot be read back gets this long to take the text
    LATE = 10.0   # a field that can be read and does not show the text yet gets this long

    def __init__(self, owner, clipboard, keys):
        self.owner, self.clipboard, self.keys = owner, clipboard, keys
        self.ticket, self.due = None, 0.0

    @classmethod
    def for_windows(cls, owner, win):
        return cls(owner, Clipboard(win.api, win.kernel), lambda: paste_keys(win.api))

    def stage(self, text, discard=False):
        """Put the text on the clipboard. Returns a reason when that was not possible."""
        if self.ticket is not None:
            return "前のコピーの復元待ち"
        self.clipboard.discard = discard
        try:
            self.ticket = self.clipboard.stage(self.owner, text)
        except RecoveryPending as exc:
            self.ticket, self.due = exc.ticket, 0.0
            return "クリップボードが変化"
        except Exception as exc:
            return "コピー中の内容を戻せない" if "復元できない形式" in str(exc) else "クリップボードを使用できない"
        finally:
            self.clipboard.discard = False
        self.due = 0.0
        return ""

    def current(self):
        return self.ticket is not None and self.clipboard.current(self.ticket)

    def fire(self):
        self.due = float("inf")   # until hold() starts the clock, after the key and not before it
        self.keys()

    def hold(self, until):
        self.due = until

    def settle(self):
        self.due = 0.0

    def restore(self, now):
        """True when the clipboard is the user's again."""
        if self.ticket is None:
            return True
        if now < self.due:
            return False
        try:
            self.clipboard.restore(self.ticket)
        except Exception:
            self.due = now + 0.25
            return False
        self.ticket = None
        return True


class Handoff:
    """One text on its way into one field: go there, look, one Ctrl+V, read back.

    result: None while it runs, then
      入力済  the text stands before the cursor
      未確認  the key was sent, and this field cannot be read
      不一致  the key was sent, and the text was not found before the cursor
      中止    no key was sent. reason says why
    """
    LIMIT, SETTLE, CHECK = 4.0, 1.4, 2.5

    def __init__(self, text, spot, now, *, stay=False, discard=False):
        if not text.strip() or "\x00" in text:
            raise ValueError("空または不正な本文です。")
        text.encode("utf-16-le")
        self.text, self.spot, self.stay, self.discard = text, spot, stay, discard
        self.began = now
        self.settle = self.asked = self.sent = None
        self.brought = self.attempted = False
        self.result, self.reason, self.waiting = None, "", "時間切れ"
        self.caret, self.goal, self.span, self.next = "不明", "", 0, 0.0
        self.readable, self.form = False, plain

    def stop(self, reason):
        self.result, self.reason = "中止", reason

    def step(self, win, paste, now):
        if self.result is None:
            if self.attempted and self.sent is None:
                self.sent = now
                paste.hold(now + (paste.LATE if self.readable else paste.WAIT))
            try:
                self.check(win, paste, now) if self.attempted else self.enter(win, paste, now)
            except Exception:
                if self.attempted:
                    paste.hold(now + paste.WAIT)
                    self.result, self.reason = "未確認", "読み取り不可"
                else:
                    paste.settle()
                    self.stop("読み取り不可")
        return self.result

    def look(self, win):
        here, why = win.look()
        return (self.spot, "") if here is None and why == UNSEEN and self.spot.blind else (here, why)

    def enter(self, win, paste, now):
        if now > self.began + self.LIMIT:
            return self.stop(self.waiting)
        front = win.front()
        if front != self.spot.top:
            if win.mine(front) and not self.stay:
                if not self.brought:
                    self.brought = True
                    self.settle = now + self.SETTLE
                    if not win.alive(self.spot):
                        return self.stop("ウィンドウが閉じた")
                    win.bring(self.spot)
                elif now > self.settle:
                    self.stop("前面に出せない")
            elif self.stay or (front and now > (self.settle or self.began + 0.4)):
                self.stop("別のウィンドウ")
            return
        if not win.released():
            self.waiting = "キーが押されたまま"
            return
        here, why = self.look(win)
        if here != self.spot:
            if self.stay:
                return self.stop("カーソルが移動")
            if self.settle is None:
                self.settle = now + self.SETTLE
            held = win.usable(self.spot)
            if held and self.asked is None:
                # The window came back without its cursor, or with it in another field.
                win.refocus(self.spot)
                self.asked = now
                return
            if here is not None and (not held or now > self.asked + 0.4):
                self.spot = here
            elif now < self.settle:
                self.waiting = why or "欄に戻れない"
                return
            else:
                return self.stop(why or "欄に戻れない")
        self.caret = "不明" if self.spot.blind else win.caret(self.spot)
        if self.caret == "選択中":
            return self.stop("文字を選択中")
        self.expect(win)
        why = paste.stage(re.sub(r"\r?\n", "\r\n", self.text), self.discard)
        if why:
            return self.stop(why)
        again, _ = self.look(win)
        if not (again == self.spot and win.released() and paste.current() and win.front() == self.spot.top):
            paste.settle()
            return self.stop("貼り付け直前に変化")
        self.attempted = True
        paste.fire()

    def expect(self, win):
        """What must stand before the cursor afterwards. The same words may stand there already."""
        self.form = letters if letters(self.text) else plain
        goal = self.form(self.text)
        size = units(self.text) + 3*self.text.count("\n") + 8
        for _ in range(7):
            seen = win.before(self.spot, size)
            if seen is None:
                return
            text, whole = self.form(seen[0]), seen[1]
            self.readable, self.goal, self.span = True, goal, size
            if not text.endswith(goal):
                return
            if whole:
                self.goal, self.span = text + goal, 2*size
                return
            tail = text[-(len(text)//2):] + goal
            if len(text) >= 4*len(goal) and not text.endswith(tail):
                self.goal, self.span = tail, 2*size
                return
            size *= 4
        self.readable = False

    def check(self, win, paste, now):
        if now < self.next:
            return
        self.next = now + 0.1
        if not self.readable:
            if now >= self.sent + 0.5:
                self.result, self.reason = "未確認", "読み戻せない欄"
            return
        if self.arrived(win):
            self.result, self.reason = "入力済", ""
            paste.settle()
        elif now > self.sent + self.CHECK:
            self.result, self.reason = "不一致", "入った文を確認できない"

    def arrived(self, win):
        """The text stands before the cursor. A busy application may take it after the check gave up."""
        seen = win.before(self.spot, self.span)
        if seen is None:
            # Editors may rebuild their field when a text arrives.
            here, _ = win.look()
            if here is not None and here.top == self.spot.top:
                self.spot = here
                seen = win.before(here, self.span)
        return seen is not None and self.form(seen[0]).endswith(self.goal)


# ---- how Japanese is read ----

_KANA_MARKS = {"\u3099":"\u3099","\uff9e":"\u3099","\u309b":"\u3099","\u309a":"\u309a","\uff9f":"\u309a","\u309c":"\u309a"}


class Reader:
    """The part of Windows that reads Japanese: where the words of a text are, and how they are said.

    Windows.Globalization.JapanesePhoneticAnalyzer. It works on this computer and sends nothing.
    It refuses a thread that shares its COM objects, so a thread of its own makes every call. It
    gives an empty list for 100 characters or more, so a long sentence goes in parts.
    """
    NAME = "Windows.Globalization.JapanesePhoneticAnalyzer"
    STATICS = uuid.UUID("88ab9e90-93de-41b2-b4d5-8edb227fd1c2").bytes_le
    MOST, KEEP = 99, 80     # characters of one call, and those of them whose words count if the sentence goes on
    WAIT = 3.0              # seconds, for the first call as well, which takes 0.05
    AGAIN = 20.0            # seconds until it is looked for once more, when Windows did not give it

    def __init__(self):
        self.jobs, self.guard = queue.SimpleQueue(), threading.Lock()
        self.thread = self.late = self.analyzer = None

    def words(self, text):
        """[(shown, said in hiragana, begins a phrase)], joined exactly the text. None: Windows does not tell."""
        if not text:
            return []
        answer = queue.SimpleQueue()
        with self.guard:
            if self.late is not None:
                if self.late.empty():
                    return None     # still busy with an old call
                self.late = None
            if self.thread is None:
                self.thread = threading.Thread(target=self.serve, name="reader", daemon=True)
                self.thread.start()
            self.jobs.put((text, answer))
        try:
            return answer.get(timeout=self.WAIT+len(text)*0.002)
        except queue.Empty:
            with self.guard:
                self.late = answer
            return None

    def serve(self):
        due = 0.0
        while True:
            text, answer = self.jobs.get()
            result = None
            if not self.analyzer and time.monotonic() >= due:
                try:
                    self.connect()
                except (OSError, AttributeError):
                    due = time.monotonic()+self.AGAIN
            if self.analyzer:
                try:
                    result = self.analyse(text)
                except Exception:  # without this answer the program would wait for good
                    pass
            answer.put(result)
            text = answer = result = None

    # The calls. Slots 0-2 of every object are IUnknown, 3-5 IInspectable, its own begin at 6.
    # What may take time lets the other threads go on. The short ones do not: each would have to wait
    # until a busy thread gives way again.

    def connect(self):
        slow, quick, P, HR = C.WinDLL("combase"), C.PyDLL("combase"), C.c_void_p, C.c_long
        def function(dll, name, result, *arguments):
            f = getattr(dll, name)
            f.restype, f.argtypes = result, arguments
            return f
        self.create = function(quick, "WindowsCreateString", HR, C.c_char_p, C.c_uint32, C.POINTER(P))
        self.buffer = function(quick, "WindowsGetStringRawBuffer", P, P, C.POINTER(C.c_uint32))
        self.delete = function(quick, "WindowsDeleteString", HR, P)
        self.release = C.PYFUNCTYPE(C.c_ulong)(2, "Release")
        self.get_words = C.WINFUNCTYPE(HR, P, C.c_ubyte, C.POINTER(P))(7, "GetWordsWithMonoRubyOption")
        self.get_at = C.PYFUNCTYPE(HR, C.c_uint32, C.POINTER(P))(6, "GetAt")
        self.get_size = C.PYFUNCTYPE(HR, C.POINTER(C.c_uint32))(7, "get_Size")
        self.get_shown = C.PYFUNCTYPE(HR, C.POINTER(P))(6, "get_DisplayText")
        self.get_said = C.PYFUNCTYPE(HR, C.POINTER(P))(7, "get_YomiText")
        self.get_start = C.PYFUNCTYPE(HR, C.POINTER(C.c_ubyte))(8, "get_IsPhraseStart")
        self.fine(function(slow, "RoInitialize", HR, C.c_int)(0))       # 0: single-threaded
        factory = function(slow, "RoGetActivationFactory", HR, P, C.c_char_p, C.POINTER(P))
        name, found = self.string(self.NAME), P()
        try:
            self.fine(factory(name, self.STATICS, C.byref(found)))
        finally:
            self.delete(name)
        self.analyzer = found

    @staticmethod
    def fine(result):
        if result < 0:
            raise OSError("0x%08X" % (result & 0xffffffff))

    def string(self, text):
        raw, handle = text.encode("utf-16-le", "surrogatepass"), C.c_void_p()
        self.fine(self.create(raw+b"\0\0", len(raw)//2, C.byref(handle)))
        return handle

    def value(self, getter, item):
        handle = C.c_void_p()
        self.fine(getter(item, C.byref(handle)))
        try:
            size = C.c_uint32()
            at = self.buffer(handle, C.byref(size))
            return C.string_at(at, size.value*2).decode("utf-16-le", "surrogatepass") if size.value else ""
        finally:
            self.delete(handle)

    def call(self, text):
        handle, view, out = self.string(text), C.c_void_p(), []
        try:
            self.fine(self.get_words(self.analyzer, handle, 0, C.byref(view)))
        finally:
            self.delete(handle)
        if not view:
            return out
        try:
            size = C.c_uint32()
            self.fine(self.get_size(view, C.byref(size)))
            for i in range(size.value):
                item, start = C.c_void_p(), C.c_ubyte()
                self.fine(self.get_at(view, i, C.byref(item)))
                try:
                    self.fine(self.get_start(item, C.byref(start)))
                    out.append((self.value(self.get_shown, item), self.value(self.get_said, item), bool(start.value)))
                finally:
                    self.release(item)
        finally:
            self.release(view)
        return out

    # The text for it, and its answer in the letters of the text.

    @staticmethod
    def prepare(text):
        """-> plain, where, ends. plain[k] stands for text[where[k]:where[k+1]]; a sentence is over at every end."""
        plain, where, ends, i = [], [], set(), 0
        while i < len(text):
            c, j, kind = text[i], i+1, unicodedata.category(text[i])
            if "\u3041" <= c <= "\u3096" or "\u30a1" <= c <= "\u30fa" or "\uff66" <= c <= "\uff9d":
                c = unicodedata.normalize("NFKC", c)
                if j < len(text) and text[j] in _KANA_MARKS:
                    # Two characters that are one kana have made the part of Windows fail.
                    both = unicodedata.normalize("NFC", c+_KANA_MARKS[text[j]])
                    if len(both) == 1:
                        c, j = both, j+1
            elif "\uff61" <= c <= "\uff65" or c == "\uff70":
                c = unicodedata.normalize("NFKC", c)
            elif c in _KANA_MARKS:
                c = "\u3000"
            elif kind[0] in "ZC" or c > "\uffff" and kind[0] != "L":
                if c in "\r\n\v\f\x85\u2028\u2029":
                    ends.add(len(plain)+1)
                c = "\u3000"
            elif kind[0] == "L" and j < len(text) and ("\ufe00" <= text[j] <= "\ufe0f" or "\U000e0100" <= text[j] <= "\U000e01ef"):
                j += 1      # says which form of the kanji is meant
            plain.append(c)
            where.append(i)
            if c in "。！？!?｡":
                ends.add(len(plain))
            i = j
        return "".join(plain), where+[len(text)], ends

    @staticmethod
    def said(shown, kana):
        plain = unicodedata.normalize("NFKC", shown)
        if not any(c.isalnum() and c not in _KANA_MARKS for c in shown):
            return shown
        if plain.isascii():
            return plain
        if len(shown) == 1 and shown in "々〻ゝゞヽヾ" and kana == "くりかえし":
            return shown
        return "".join(chr(ord(c)-96) if "ァ" <= c <= "ヶ" else c for c in unicodedata.normalize("NFKC", kana or plain))

    def analyse(self, text):
        plain, where, ends = self.prepare(text)
        out, at, size, most = [], 0, len(plain), self.MOST
        # Sentence by sentence, so that none changes the words of another.
        stops = [e for e in sorted(ends) if e >= size or plain[e] not in "。！？!?｡"]+[size]
        while at < size:
            stop = next(s for s in stops if s > at)
            end = min(stop, at+most)
            while units(plain[at:end]) > self.MOST:
                end -= 1
            part = plain[at:end]
            got = self.call(part)
            if sum(len(g[0]) for g in got) != len(part):
                if len(part) > 1:       # nothing for some texts that are not too long either
                    most = len(part)//2
                    continue
                got = [(part, part, True)]
            most, places, k = self.MOST, [], 0
            for shown, kana, start in got:
                places.append((k, k+len(shown), kana, start))
                k += len(shown)
            if end < stop:
                # The last words may be cut in two. Go on from a phrase that has text behind it.
                keep = len(part)*self.KEEP//self.MOST
                phrases = [p[0] for p in places if p[3] and 0 < p[0] <= keep]
                signs = [p for p in phrases if p >= keep//2 and not part[p-1].isalnum()]
                cut = (signs or phrases or [len(part)])[-1]
                places, end = [p for p in places if p[1] <= cut], at+cut
            for a, b, kana, start in places:
                shown = text[where[at+a]:where[at+b]]
                if shown:
                    out.append((shown, self.said(shown, kana), start))
            at = end
        if "".join(o[0] for o in out) != text:
            raise ValueError("other text")
        return out


reader = Reader()
