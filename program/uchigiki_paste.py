"""The clipboard for one Ctrl+V: save what the user copied, put the text there, put the copy back."""
import ctypes as C
from ctypes import wintypes as W

class RestoreTicket(list):
    """Own only handles not yet transferred to Windows."""
    def __init__(self, owner, sequence, handles):
        super().__init__((owner, sequence, handles))
        self.cleared = False


class RecoveryPending(RuntimeError):
    """No keys sent. The event loop must keep the snapshot until restoration."""
    def __init__(self, ticket):
        super().__init__("貼り付けを中止し、クリップボードの復元を待っています。")
        self.ticket = ticket


class WindowsClipboard:
    """Only change the clipboard if all existing byte-backed formats can be saved."""
    MAX_BYTES = 32 * 1024 * 1024

    def __init__(self, api, k32):
        self.api, self.k32 = api, k32
        for dll, sigs in ((api, {
            "OpenClipboard": (W.BOOL, [W.HWND]),
            "CloseClipboard": (W.BOOL, []),
            "EmptyClipboard": (W.BOOL, []),
            "EnumClipboardFormats": (W.UINT, [W.UINT]),
            "GetClipboardData": (W.HANDLE, [W.UINT]),
            "SetClipboardData": (W.HANDLE, [W.UINT, W.HANDLE]),
            "GetClipboardSequenceNumber": (W.DWORD, []),
            "GetClipboardOwner": (W.HWND, []),
            "RegisterClipboardFormatW": (W.UINT, [W.LPCWSTR]),
            "GetClipboardFormatNameW": (C.c_int,[W.UINT,W.LPWSTR,C.c_int]),
        }), (k32, {
            "GlobalAlloc": (W.HANDLE, [W.UINT, C.c_size_t]),
            "GlobalFree": (W.HANDLE, [W.HANDLE]),
            "GlobalSize": (C.c_size_t, [W.HANDLE]),
            "GlobalLock": (C.c_void_p, [W.HANDLE]),
            "GlobalUnlock": (W.BOOL, [W.HANDLE]),
        })):
            for name,(result,args) in sigs.items():
                fn=getattr(dll,name)
                fn.restype,fn.argtypes=result,args

    def _open(self, owner):
        if not self.api.OpenClipboard(owner):
            raise RuntimeError("クリップボードが使用中です。元の内容と本文を残しました。")

    def _snapshot(self):
        api,k32=self.api,self.k32
        saved={}
        fmt=0
        while True:
            C.set_last_error(0)
            fmt=api.EnumClipboardFormats(fmt)
            if not fmt:
                if C.get_last_error():
                    raise RuntimeError("クリップボードを確認できませんでした。本文は残しています。")
                return saved
            # GDI handles, external owner-specific formats and OLE private data
            # cannot safely be restored as ordinary global memory blocks.
            if fmt not in (1,4,7,8,13,15,16,17):
                label=C.create_unicode_buffer(256)
                api.GetClipboardFormatNameW(fmt,label,len(label))
                if label.value not in ("HTML Format","Rich Text Format","text/html","text/plain",
                        "CanIncludeInClipboardHistory","CanUploadToCloudClipboard",
                        "ExcludeClipboardContentFromMonitorProcessing","Preferred DropEffect",
                        "Performed DropEffect","Paste Succeeded","PNG","JFIF"):
                    raise RuntimeError("元のクリップボードに復元できない形式があるため、貼り付けませんでした。本文は残しています。")
            h=api.GetClipboardData(fmt)
            size=k32.GlobalSize(h) if h else 0
            if not size or size + sum(map(len,saved.values())) > self.MAX_BYTES:
                raise RuntimeError("元のクリップボードを安全に保存できないため、本文を残しました。")
            ptr=k32.GlobalLock(h)
            if not ptr:
                raise RuntimeError("元のクリップボードを読み取れないため、本文を残しました。")
            try:
                saved[fmt]=C.string_at(ptr,size)
            finally:
                k32.GlobalUnlock(h)

    def _allocate(self, data):
        k32=self.k32
        h=k32.GlobalAlloc(0x0002,len(data))
        ptr=k32.GlobalLock(h) if h else None
        if not ptr:
            if h:k32.GlobalFree(h)
            raise RuntimeError("クリップボード用のメモリを確保できませんでした。")
        try:
            C.memmove(ptr,data,len(data))
        finally:
            k32.GlobalUnlock(h)
        return h

    def _handles(self, data):
        handles={}
        try:
            for fmt,payload in data.items():
                handles[fmt]=self._allocate(payload)
        except Exception:
            self._free(handles)
            raise
        return handles

    def _free(self, handles):
        for h in handles.values():
            self.k32.GlobalFree(h)
        handles.clear()

    def _write(self, handles):
        for fmt,h in list(handles.items()):
            if not self.api.SetClipboardData(fmt,h):
                raise RuntimeError("クリップボードへの書き込みに失敗しました。")
            del handles[fmt]  # OS took ownership.

    def stage(self, owner, text):
        api=self.api
        no_history=api.RegisterClipboardFormatW("CanIncludeInClipboardHistory")
        no_sync=api.RegisterClipboardFormatW("CanUploadToCloudClipboard")
        exclude=api.RegisterClipboardFormatW("ExcludeClipboardContentFromMonitorProcessing")
        if not (no_history and no_sync and exclude):
            raise RuntimeError("クリップボード履歴の除外を設定できないため、本文を残しました。")
        payload={no_history:b"\0"*4,no_sync:b"\0"*4,exclude:b"\0"*4,
                 13:text.encode("utf-16-le")+b"\0\0"}
        restore_handles,stage_handles={},{}
        published = failed = False
        if not owner:
            raise RuntimeError("クリップボードの所有者を確認できません。")
        self._open(owner)
        try:
            restore_handles=self._handles(self._snapshot())
            stage_handles=self._handles(payload)
            if not api.EmptyClipboard():
                raise RuntimeError("クリップボードを切り替えられませんでした。本文は残しています。")
            published=True
            try:
                self._write(stage_handles)
            except Exception:
                # Even a partial publication must use the same restoration
                # path. Never throw away the original handles on an open error.
                failed=True
        finally:
            if not published:
                self._free(restore_handles)
            self._free(stage_handles)
            api.CloseClipboard()
        # Windows may publish sequence changes only at CloseClipboard.
        ticket=RestoreTicket(owner,api.GetClipboardSequenceNumber(),restore_handles)
        if failed:
            raise RecoveryPending(ticket)
        try:
            self._open(owner)
            try:
                if not self.current(ticket):
                    raise RuntimeError("コピー操作を検出しました。")
                h=api.GetClipboardData(13)
                target=payload[13]
                ptr=self.k32.GlobalLock(h) if h and self.k32.GlobalSize(h)>=len(target) else None
                if not ptr:
                    raise RuntimeError("本文を照合できません。")
                try:
                    if C.string_at(ptr,len(target))!=target:
                        raise RuntimeError("本文が変わりました。")
                finally:
                    self.k32.GlobalUnlock(h)
            finally:
                api.CloseClipboard()
            if api.GetClipboardOwner()!=owner:
                raise RuntimeError("コピー操作を検出しました。")
            ticket[1]=api.GetClipboardSequenceNumber()
            return ticket
        except Exception as exc:
            raise RecoveryPending(ticket) from exc

    def current(self,ticket):
        owner,seq,_=ticket
        return self.api.GetClipboardOwner()==owner and self.api.GetClipboardSequenceNumber()==seq

    def restore(self,ticket):
        api=self.api
        owner,_,handles=ticket
        if not self.current(ticket):
            self._free(handles)
            return
        self._open(owner)
        changed=False
        try:
            if not self.current(ticket):
                self._free(handles)
                return
            if not ticket.cleared:
                if not api.EmptyClipboard():
                    raise RuntimeError("元のクリップボードに戻せませんでした。")
                ticket.cleared=True
            # _write consumes each handle only after SetClipboardData succeeds.
            # On a partial failure retain the rest, without clearing the already
            # restored formats or publishing the dictation a second time.
            changed=True
            self._write(handles)
        finally:
            api.CloseClipboard()
            if changed:
                ticket[1]=api.GetClipboardSequenceNumber()


def paste_keys(api):
    UINTPTR = C.c_size_t
    class KEY(C.Structure):
        _fields_ = [("wVk",W.WORD),("wScan",W.WORD),("dwFlags",W.DWORD),("time",W.DWORD),("extra",UINTPTR)]
    class MOUSE(C.Structure):
        _fields_ = [("dx",W.LONG),("dy",W.LONG),("data",W.DWORD),("flags",W.DWORD),("time",W.DWORD),("extra",UINTPTR)]
    class HARD(C.Structure):
        _fields_ = [("msg",W.DWORD),("low",W.WORD),("high",W.WORD)]
    class INFO(C.Union):
        _fields_ = [("key",KEY),("mouse",MOUSE),("hard",HARD)]
    class INPUT(C.Structure):
        _fields_ = [("type", W.DWORD),("info", INFO)]
    api.SendInput.argtypes=[W.UINT,C.POINTER(INPUT),C.c_int]
    api.SendInput.restype=W.UINT
    assert C.sizeof(INPUT)==(40 if C.sizeof(C.c_void_p)==8 else 28)
    def paste_keys():
        combo=((0x11,0),(0x56,0),(0x56,2),(0x11,2))
        events=(INPUT*len(combo))()
        for i,(key,flags) in enumerate(combo):
            events[i].type=1
            events[i].info.key=KEY(key,0,flags,0,0)
        sent=api.SendInput(len(events),events,C.sizeof(INPUT))
        if sent!=len(events):
            if 0<sent<len(events):
                # Release any modifier accepted by a partial SendInput.
                lift=(INPUT*2)()
                for i,key in enumerate((0x56,0x11)):
                    lift[i].type=1
                    lift[i].info.key=KEY(key,0,2,0,0)
                api.SendInput(len(lift),lift,C.sizeof(INPUT))
            raise RuntimeError("貼り付けキーを送り切れませんでした。再操作前に入力欄を確認してください。")
    paste_keys()
