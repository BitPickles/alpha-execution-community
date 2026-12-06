"""Windows-owned listener identity for opening an already running workbench."""
import ctypes
from ctypes import wintypes as wt
import os
import socket
import struct


def ordinary_user():
    return os.name == 'nt' and not ctypes.windll.shell32.IsUserAnAdmin()


def _user_sid(handle):
    token = wt.HANDLE()
    advapi = ctypes.windll.advapi32
    if not advapi.OpenProcessToken(handle, 8, ctypes.byref(token)):  # TOKEN_QUERY
        raise OSError('无法核对工作台进程所属用户。')
    length = wt.DWORD()
    try:
        advapi.GetTokenInformation(token, 1, None, 0, ctypes.byref(length))
        info = ctypes.create_string_buffer(length.value)
        if not advapi.GetTokenInformation(token, 1, info, len(info), ctypes.byref(length)):
            raise OSError('无法读取工作台进程所属用户。')
        sid = ctypes.c_void_p.from_buffer(info)
        return ctypes.string_at(sid, advapi.GetLengthSid(sid))
    finally:
        ctypes.windll.kernel32.CloseHandle(token)


def process_creation(pid):
    kernel = ctypes.windll.kernel32
    kernel.OpenProcess.restype = wt.HANDLE
    handle = wt.HANDLE(kernel.OpenProcess(0x1000, False, pid))  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        raise OSError('无法核对工作台进程。')
    try:
        if _user_sid(handle) != _user_sid(wt.HANDLE(-1)):
            raise OSError('该端口的工作台属于其他 Windows 用户。')
        stamps = [ctypes.c_uint64() for _ in range(4)]
        if not kernel.GetProcessTimes(handle, *(ctypes.byref(x) for x in stamps)):
            raise OSError('无法核对工作台进程启动时间。')
        return stamps[0].value
    finally:
        kernel.CloseHandle(handle)


def _listeners(family,row):
    size = wt.DWORD()
    table = ctypes.windll.iphlpapi.GetExtendedTcpTable
    for _ in range(3):
        buf = ctypes.create_string_buffer(size.value) if size.value else None
        status = table(buf, ctypes.byref(size), False, family, 3, 0)  # TCP_TABLE_OWNER_PID_LISTENER
        if status == 122:  # ERROR_INSUFFICIENT_BUFFER
            continue
        if status:
            break
        count, = struct.unpack_from('<I', buf)
        return row.iter_unpack(buf.raw[4:4+row.size*count])
    raise OSError('无法核对本地监听端口。')


def listener_pid(port):
    local = struct.unpack('<I',socket.inet_aton('127.0.0.1'))[0]
    entries = [(host,pid) for _,host,p,_,_,pid in _listeners(socket.AF_INET,struct.Struct('<6I'))
               if socket.ntohs(p & 0xffff) == port]
    if (any(host != local for host,_ in entries) or len(entries) > 1 or
            any(socket.ntohs(p & 0xffff) == port for _,_,p,_,_,_,_,_ in _listeners(socket.AF_INET6,struct.Struct('<16sII16sIIII')))):
        raise ValueError('该端口被其他监听地址占用。')
    return entries[0][1] if entries else None
