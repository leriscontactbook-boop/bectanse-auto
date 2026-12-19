"""Read current native bytes through an identity-bound, shared read-only handle.

No content or timestamp is retained between reads. Replacement/deletion rebinds
or fails; callers retain native generation, identity and freshness validation.
"""
import atexit,csv,io,os
from pathlib import Path

def open_shared(path):
    if os.name!='nt':return open(path,'rb',buffering=0)
    import ctypes,msvcrt
    from ctypes import wintypes
    api=ctypes.WinDLL('kernel32',use_last_error=True)
    api.CreateFileW.argtypes=[wintypes.LPCWSTR,wintypes.DWORD,wintypes.DWORD,ctypes.c_void_p,wintypes.DWORD,wintypes.DWORD,wintypes.HANDLE]
    api.CreateFileW.restype=wintypes.HANDLE
    api.CloseHandle.argtypes=[wintypes.HANDLE]
    handle=api.CreateFileW(str(path),0x80000000,7,None,3,0x80,None)
    if handle==ctypes.c_void_p(-1).value:raise ctypes.WinError(ctypes.get_last_error())
    try:fd=msvcrt.open_osfhandle(handle,os.O_RDONLY|os.O_BINARY)
    except BaseException:
        api.CloseHandle(handle);raise
    return os.fdopen(fd,'rb',buffering=0)

class SharedNativeFile:
    def __init__(self,path,opener=open_shared):self.path,self.opener,self.file=Path(path),opener,None
    def close(self):
        if self.file is not None:self.file.close();self.file=None
    @staticmethod
    def identity(stat):
        if not stat.st_ino:raise OSError('FILE_ID_UNAVAILABLE')
        return stat.st_dev,stat.st_ino
    def read(self):
        try:
            current=self.identity(self.path.stat())
            if self.file is None or self.identity(os.fstat(self.file.fileno()))!=current:
                self.close();self.file=self.opener(self.path)
            if self.identity(os.fstat(self.file.fileno()))!=current:raise OSError('FILE_CHANGED_DURING_OPEN')
            self.file.seek(0);data=self.file.read(2_000_001)
            if len(data)>2_000_000:raise ValueError('NATIVE_FILE_TOO_LARGE')
            if self.identity(self.path.stat())!=current:raise OSError('FILE_CHANGED_DURING_READ')
            return data
        except (OSError,ValueError):self.close();raise

from collections import OrderedDict
from threading import RLock
_handles=OrderedDict()
_handles_lock=RLock()
def read_current_bytes(path):
    key=os.path.normcase(os.path.abspath(path))
    with _handles_lock:
        reader=_handles.pop(key,None)
        if reader is None:
            if len(_handles)>=8:
                _,retired=_handles.popitem(last=False)
                retired.close()
            reader=SharedNativeFile(path)
        _handles[key]=reader
        return reader.read()
def read_rows(path):
    return list(csv.reader(io.StringIO(read_current_bytes(path).decode('utf-8-sig'),newline='')))
def close_all():
    with _handles_lock:
        for reader in _handles.values():reader.close()
        _handles.clear()
atexit.register(close_all)
