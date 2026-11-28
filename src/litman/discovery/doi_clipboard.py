"""Read/write OS text clipboard without terminal paste events.
Windows uses CF_UNICODETEXT and global memory, supporting large Unicode strings.
On other OSs tkinter is best-effort and requires a graphical display.
"""
import os

def read_clipboard() -> str:
    if os.name == 'nt':
        return _windows_read()
    return _tk_read()

def write_clipboard(text: str) -> None:
    if not isinstance(text,str) or not text:
        raise ValueError('没有可复制的 DOI')
    if '\x00' in text:
        raise ValueError('文本包含无效 NUL 字符')
    if os.name == 'nt':
        _windows_write(text)
    else:
        _tk_write(text)

def _windows_read():
    import ctypes
    from ctypes import wintypes
    user32=ctypes.WinDLL('user32',use_last_error=True)
    kernel32=ctypes.WinDLL('kernel32',use_last_error=True)
    user32.OpenClipboard.argtypes=[wintypes.HWND]
    user32.OpenClipboard.restype=wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes=[wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype=wintypes.BOOL
    user32.GetClipboardData.argtypes=[wintypes.UINT]
    user32.GetClipboardData.restype=wintypes.HANDLE
    kernel32.GlobalLock.argtypes=[wintypes.HGLOBAL]
    kernel32.GlobalLock.restype=ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes=[wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype=wintypes.BOOL
    if not user32.OpenClipboard(None):
        raise OSError('系统剪贴板正在被其他程序占用')
    try:
        if not user32.IsClipboardFormatAvailable(13):
            raise ValueError('系统剪贴板没有 Unicode 文本')
        h=user32.GetClipboardData(13)
        if not h:raise OSError('无法读取系统剪贴板')
        ptr=kernel32.GlobalLock(h)
        if not ptr:raise OSError('剪贴板内存不可访问')
        try:return ctypes.wstring_at(ptr)
        finally:kernel32.GlobalUnlock(h)
    finally:user32.CloseClipboard()

def _windows_write(value):
    import ctypes
    from ctypes import wintypes
    kernel32=ctypes.WinDLL('kernel32',use_last_error=True)
    user32=ctypes.WinDLL('user32',use_last_error=True)
    kernel32.GlobalAlloc.argtypes=[wintypes.UINT,ctypes.c_size_t]
    kernel32.GlobalAlloc.restype=wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes=[wintypes.HGLOBAL]
    kernel32.GlobalLock.restype=ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes=[wintypes.HGLOBAL]
    kernel32.GlobalFree.argtypes=[wintypes.HGLOBAL]
    user32.OpenClipboard.argtypes=[wintypes.HWND]
    user32.OpenClipboard.restype=wintypes.BOOL
    user32.SetClipboardData.argtypes=[wintypes.UINT,wintypes.HANDLE]
    user32.SetClipboardData.restype=wintypes.HANDLE
    raw=(value+'\x00').encode('utf-16-le')
    h=kernel32.GlobalAlloc(0x0002,len(raw)) # GMEM_MOVEABLE
    if not h:raise OSError('剪贴板内存分配失败')
    ptr=kernel32.GlobalLock(h)
    if not ptr:
        kernel32.GlobalFree(h);raise OSError('剪贴板内存锁定失败')
    ctypes.memmove(ptr,raw,len(raw))
    kernel32.GlobalUnlock(h)
    if not user32.OpenClipboard(None):
        kernel32.GlobalFree(h);raise OSError('无法打开系统剪贴板')
    try:
        if not user32.EmptyClipboard():
            raise OSError('无法清空系统剪贴板')
        if not user32.SetClipboardData(13,h):
            raise OSError('无法写入 Unicode 剪贴板')
        h=None # OS now owns memory
    finally:
        user32.CloseClipboard()
        if h:kernel32.GlobalFree(h)

def _tk_read():
    import tkinter as tk
    root=tk.Tk();root.withdraw()
    try:return root.clipboard_get()
    finally:root.destroy()

def _tk_write(value):
    import tkinter as tk
    root=tk.Tk();root.withdraw()
    try:
        root.clipboard_clear();root.clipboard_append(value);root.update()
    finally:root.destroy()
