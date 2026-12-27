"""A fresh Windows AppContainer profile, its read-only grants and token verification."""

from contextlib import contextmanager
import ctypes as c
from ctypes import wintypes as w
from pathlib import Path
import shutil
import tempfile
import time
import uuid

from .filesystem import Directory
from .windows import (PTR, SecurityAttributes, api, checked, close_handle, kernel, local_free,
                      private_directory, security, user_sid)

userenv = c.WinDLL("userenv", use_last_error=True)
create_profile = api(userenv, "CreateAppContainerProfile", c.c_long, w.LPCWSTR, w.LPCWSTR, w.LPCWSTR, PTR,
                     w.DWORD, c.POINTER(PTR))
delete_profile = api(userenv, "DeleteAppContainerProfile", c.c_long, w.LPCWSTR)
free_sid = api(security, "FreeSid", PTR, PTR)
drive_type = api(kernel, "GetDriveTypeW", w.UINT, w.LPCWSTR)


def require_local(path):
    # A mapped network drive can look like an ordinary drive-letter path.
    if not path.is_absolute() or path.drive.startswith("\\") or drive_type(path.anchor) not in (3, 6):
        raise ValueError("AppContainer requires a fixed local drive or RAM disk")


class _Capabilities(c.Structure):
    _fields_ = [("sid", PTR), ("capabilities", PTR), ("count", w.DWORD), ("reserved", w.DWORD)]


class Container:
    def __init__(self, sid):
        self.capabilities = _Capabilities(sid, None, 0, 0)
        convert = api(security, "ConvertSidToStringSidW", w.BOOL, PTR, c.POINTER(w.LPWSTR))
        text = w.LPWSTR()
        checked(convert(sid, c.byref(text)))
        try:
            self.sid_text = text.value
        finally:
            local_free(c.cast(text, PTR))

    def directory(self, path):
        """Create a new directory. Never grant access to an existing object."""
        convert = api(security, "ConvertStringSecurityDescriptorToSecurityDescriptorW", w.BOOL,
                      w.LPCWSTR, w.DWORD, c.POINTER(PTR), c.POINTER(w.DWORD))
        create = api(kernel, "CreateDirectoryW", w.BOOL, w.LPCWSTR, PTR)
        owner, descriptor = user_sid(), PTR()
        acl = f"O:{owner}D:P(A;OICI;FA;;;{owner})(A;OICI;FRFX;;;{self.sid_text})"
        checked(convert(acl, 1, c.byref(descriptor), None))
        try:
            attributes = SecurityAttributes(c.sizeof(SecurityAttributes), descriptor, False)
            checked(create(str(path), c.byref(attributes)))
        finally:
            local_free(descriptor)

    def attributes(self, update, attributes):
        if not self.capabilities.sid:
            raise ValueError("AppContainer profile is closed")
        # PROC_THREAD_ATTRIBUTE_SECURITY_CAPABILITIES, with no capability SIDs.
        checked(update(attributes, 0, 0x20009, c.byref(self.capabilities), c.sizeof(self.capabilities), None, None))


@contextmanager
def profile():
    name = "Sprig.Check." + uuid.uuid4().hex
    sid = PTR()
    status = create_profile(name, name, "Temporary Sprig command", None, 0, c.byref(sid))
    if status:
        raise OSError(f"AppContainer profile creation failed (HRESULT {status:#x})")
    box = None
    try:
        box = Container(sid)
        yield box
    finally:
        if box is not None:
            box.capabilities.sid = None
        free_sid(sid)
        # A recently closed process can briefly hold profile files open.
        for delay in (0, 0.05, 0.2, 0.5):
            if delay:
                time.sleep(delay)
            status = delete_profile(name)
            if not status:
                break
        else:
            raise OSError(f"AppContainer profile cleanup failed for {name} (HRESULT {status:#x})")


def verify(process, box):
    """Check the suspended child's primary token before allowing its initial thread to run."""
    token = w.HANDLE()
    acquire = api(security, "OpenProcessToken", w.BOOL, w.HANDLE, w.DWORD, c.POINTER(w.HANDLE))
    query = api(security, "GetTokenInformation", w.BOOL, w.HANDLE, c.c_int, PTR, w.DWORD, c.POINTER(w.DWORD))
    equal = api(security, "EqualSid", w.BOOL, PTR, PTR)
    checked(acquire(process, 8, c.byref(token)))  # TOKEN_QUERY
    try:
        def info(kind, field):
            # Only the first field of each structure is needed. The returned
            # SID points into the buffer and must outlive the comparison.
            data, length = c.create_string_buffer(4096), w.DWORD()
            checked(query(token, kind, data, len(data), c.byref(length)))
            if not c.sizeof(field) <= length.value <= len(data):
                raise ValueError("invalid AppContainer token data")
            return data

        confined = w.DWORD.from_buffer(info(29, w.DWORD)).value  # TokenIsAppContainer
        count = w.DWORD.from_buffer(info(30, w.DWORD)).value  # TokenCapabilities
        package = info(31, PTR)  # TokenAppContainerSid
        sid = PTR.from_buffer(package).value
        if not confined or count or not sid or not equal(sid, box.capabilities.sid):
            raise ValueError("Windows did not create the required AppContainer token")
    finally:
        close_handle(token)


def folder_path(kind):
    folder = api(c.WinDLL("shell32", use_last_error=True), "SHGetFolderPathW", c.c_long,
                 w.HWND, c.c_int, w.HANDLE, w.DWORD, w.LPWSTR)
    value = c.create_unicode_buffer(260)
    if folder(None, kind, None, 0, value) != 0 or not Path(value.value).is_absolute():
        raise OSError("cannot locate AppContainer system folder")
    return Path(value.value)


def environment():
    """Windows needs LocalAppData to construct the per-profile environment."""
    directory = api(kernel, "GetSystemWindowsDirectoryW", w.UINT, w.LPWSTR, w.UINT)
    windows = c.create_unicode_buffer(32768)
    if not 0 < directory(windows, len(windows)) < len(windows):
        raise OSError("cannot locate Windows AppContainer system paths")
    system = Path(windows.value) / "System32"
    return {"SystemRoot": windows.value, "WINDIR": windows.value, "PATH": str(system),
            "COMSPEC": str(system / "cmd.exe"), "LOCALAPPDATA": str(folder_path(0x1c))}


@contextmanager
def staging(workspace):
    """A new owner-only parent. Grants are limited to its read-only children."""
    temporary = Path(tempfile.gettempdir())
    require_local(temporary)
    parent = temporary.resolve(strict=True)
    require_local(parent)
    if parent.is_relative_to(workspace):
        raise ValueError("AppContainer needs a local temporary directory outside the workspace")
    with Directory(parent):
        name = "sprig-check-" + uuid.uuid4().hex
        target = parent / name
        private_directory(target)
        with Directory(target) as opened:
            identity = opened.identity()
            try:
                yield target
            finally:
                with Directory(target) as current:
                    if current.identity() != identity or target.resolve(strict=True) != target:
                        raise OSError("AppContainer staging directory changed. Cleanup refused.")
                opened.close()
                shutil.rmtree(target)
