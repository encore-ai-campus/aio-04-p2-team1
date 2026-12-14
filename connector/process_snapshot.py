"""프로세스 스냅샷 — 도구 공통의 읽기 전용 Windows/Linux 프로세스 목록.

도구별 실행 판별기(``classify_*_processes``)가 같은 목록을 쓰도록 한 곳에 둔다.
프로세스 이름·PID·실행 경로만 읽고 인자는 읽지 않는다. 실패는 OSError다.
(``codex_collector``에 있던 코드를 옮겼다. 이전 이름은 그쪽에서 다시 내보낸다.)
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class ProcessInfo:
    pid: int
    parent_pid: int
    name: str
    executable: str | None


def read_linux_processes(proc_root: Path = Path("/proc")) -> tuple[list[ProcessInfo], bool]:
    """status·exe만 읽는다. cmdline·environ은 읽지 않으며 불완전 조사를 구분한다."""
    rows: list[ProcessInfo] = []
    complete = True
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            fields = dict(
                line.split(":", 1) for line in entry.joinpath("status").read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines() if ":" in line
            )
            name = fields["Name"].strip()
            parent_pid = int(fields["PPid"].strip())
        except PermissionError:
            complete = False
            continue
        except OSError:
            continue  # 조회 중 종료된 프로세스는 다음 스냅샷에서 다시 확인한다.
        except (KeyError, ValueError):
            complete = False
            continue
        try:
            executable = os.readlink(entry / "exe").removesuffix(" (deleted)")
        except OSError:
            executable = None
        rows.append(ProcessInfo(int(entry.name), parent_pid, name, executable))
    return rows, complete


def classify_linux_cli(
    processes: Iterable[ProcessInfo], *, client: str, names: set[str],
    executable_match: Callable[[str], bool], helper_match: Callable[[str], bool],
    complete: bool = True,
) -> dict[str, str]:
    """확인된 실행 경로만 CLI 근거로 쓴다. 이름만 같거나 조사 실패면 unknown."""
    state = "stopped" if complete else "unknown"
    for process in processes:
        path = process.executable or ""
        if helper_match(path):
            continue
        if executable_match(path):
            return {client: "running"}
        if process.name in names:
            state = "unknown"
    return {client: state}


def read_windows_processes() -> list[ProcessInfo]:
    """Windows 프로세스 목록·실행 경로만 읽는다. 인자는 읽지 않으며 실패는 예외다."""
    import ctypes
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [
            ("size", w.DWORD), ("usage", w.DWORD), ("pid", w.DWORD),
            ("heap", ctypes.c_size_t), ("module", w.DWORD), ("threads", w.DWORD),
            ("ppid", w.DWORD), ("priority", w.LONG), ("flags", w.DWORD),
            ("name", w.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = [w.DWORD, w.DWORD]
    kernel.CreateToolhelp32Snapshot.restype = w.HANDLE
    kernel.Process32FirstW.argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
    kernel.Process32NextW.argtypes = [w.HANDLE, ctypes.POINTER(Entry)]
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR,
                                                ctypes.POINTER(w.DWORD)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    handle = kernel.CreateToolhelp32Snapshot(2, 0)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    rows = []
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(Entry)
        if not kernel.Process32FirstW(handle, ctypes.byref(entry)):
            raise ctypes.WinError(ctypes.get_last_error())
        while True:
            path = None
            process = kernel.OpenProcess(0x1000, False, entry.pid)
            if process:
                try:
                    buffer = ctypes.create_unicode_buffer(32768)
                    size = w.DWORD(len(buffer))
                    if kernel.QueryFullProcessImageNameW(process, 0, buffer, ctypes.byref(size)):
                        path = buffer.value
                finally:
                    kernel.CloseHandle(process)
            rows.append(ProcessInfo(entry.pid, entry.ppid, entry.name, path))
            if not kernel.Process32NextW(handle, ctypes.byref(entry)):
                if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise ctypes.WinError(ctypes.get_last_error())
                break
    finally:
        kernel.CloseHandle(handle)
    return rows
