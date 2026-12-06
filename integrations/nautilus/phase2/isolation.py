"""Windows AppContainer launcher and fail-closed production identity requirements.

No production credentials are created, located or read. The actual isolation
probe uses only task-owned temporary directories and synthetic canaries.
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as W
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import uuid


class IsolationError(RuntimeError):
    pass


_REQUIRED_CHECKS=('token_is_appcontainer','token_has_zero_capabilities','secret_read_denied','policy_read_allowed',
                  'policy_write_denied','native_network_denied','sensitive_environment_absent',
                  'child_process_denied','loopback_no_delivery')


def validate_os_probe(proof, *, verifier_sid=None, max_age_seconds=3600):
    """Reject incomplete/stale evidence; proof provenance still needs trusted ACLs."""
    reasons=[]
    if not isinstance(proof,dict):return ['actual_os_probe_required']
    if proof.get('passed') is not True:reasons.append('os_probe_failed')
    checks=proof.get('checks',{});process=proof.get('process',{})
    if not isinstance(checks,dict) or any(checks.get(name) is not True for name in _REQUIRED_CHECKS):
        reasons.append('os_probe_checks_incomplete')
    if not isinstance(process,dict) or process.get('capabilities')!=[] or process.get('exit_code')!=0 or process.get('job_active_process_limit')!=1:
        reasons.append('restricted_process_evidence_missing')
    if verifier_sid and proof.get('verifier_sid')!=verifier_sid:reasons.append('probe_research_identity_mismatch')
    if proof.get('implementation_sha256')!=hashlib.sha256(Path(__file__).read_bytes()).hexdigest():
        reasons.append('probe_implementation_changed')
    try:
        age=(datetime.now(timezone.utc)-datetime.fromisoformat(proof['created_at'])).total_seconds()
        if not 0<=age<=max_age_seconds:reasons.append('probe_expired_or_future_dated')
    except (KeyError,TypeError,ValueError):reasons.append('probe_timestamp_invalid')
    return reasons


def _windows():
    if os.name != 'nt':
        raise IsolationError('windows_appcontainer_required')
    return ctypes.WinDLL('kernel32', use_last_error=True), ctypes.WinDLL('userenv', use_last_error=True), ctypes.WinDLL('advapi32', use_last_error=True)


def _check(ok, operation):
    if not ok:
        raise IsolationError(f'{operation}:win32_{ctypes.get_last_error()}')


def _known_folder(identifier):
    """Resolve a Windows path via OS metadata, not inherited environment values."""
    shell=ctypes.WinDLL('shell32',use_last_error=True)
    ole=ctypes.WinDLL('ole32',use_last_error=True)
    shell.SHGetKnownFolderPath.argtypes=[ctypes.c_void_p,W.DWORD,W.HANDLE,ctypes.POINTER(W.LPWSTR)]
    shell.SHGetKnownFolderPath.restype=ctypes.c_long
    ole.CoTaskMemFree.argtypes=[ctypes.c_void_p]
    folder=ctypes.create_string_buffer(uuid.UUID(identifier).bytes_le)
    value=W.LPWSTR()
    hr=shell.SHGetKnownFolderPath(folder,0,None,ctypes.byref(value))
    if hr!=0:raise IsolationError(f'known_folder:hresult_{hr & 0xffffffff:08x}')
    try:return value.value
    finally:ole.CoTaskMemFree(ctypes.cast(value,ctypes.c_void_p))


def _runtime_environment(output:Path):
    kernel,_,_=_windows();directory=ctypes.create_unicode_buffer(32768)
    kernel.GetWindowsDirectoryW.argtypes=[W.LPWSTR,W.UINT]
    count=kernel.GetWindowsDirectoryW(directory,len(directory))
    if not 0<count<len(directory):raise IsolationError('windows_directory_unavailable')
    # CreateProcess's AppContainer initialization needs these path variables even
    # when the launching research process has a deliberately empty environment.
    # Known Folder APIs return path metadata only; no credentials are inherited.
    return {'SystemRoot':directory.value,'WINDIR':directory.value,
            'USERPROFILE':_known_folder('5e6c858f-0e22-4760-9afe-ea3317b67173'),
            'LOCALAPPDATA':_known_folder('f1b32785-6fba-4fcf-9d55-7b8e7f157091'),
            'APPDATA':_known_folder('3eb685db-65f9-4cf6-a03a-e3ef65729f3d'),
            'TEMP':str(output),'TMP':str(output)}


def current_user_sid():
    kernel, _, adv = _windows()
    token = W.HANDLE()
    adv.OpenProcessToken.argtypes = [W.HANDLE, W.DWORD, ctypes.POINTER(W.HANDLE)]
    adv.OpenProcessToken.restype = W.BOOL
    kernel.GetCurrentProcess.restype = W.HANDLE
    _check(adv.OpenProcessToken(kernel.GetCurrentProcess(), 0x0008, ctypes.byref(token)), 'open_token')
    try:
        size = W.DWORD()
        adv.GetTokenInformation(token, 1, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        _check(adv.GetTokenInformation(token, 1, buf, size.value, ctypes.byref(size)), 'token_user')
        sid = ctypes.cast(buf, ctypes.POINTER(ctypes.c_void_p))[0]
        text = W.LPWSTR()
        adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(W.LPWSTR)]
        _check(adv.ConvertSidToStringSidW(sid, ctypes.byref(text)), 'sid_string')
        try:
            return text.value
        finally:
            kernel.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        kernel.CloseHandle(token)


@dataclass(frozen=True)
class ProductionIdentityPolicy:
    """Operator-supplied deployment facts; this never grants trading permission."""
    executor_sid: str | None = None
    research_sid: str | None = None
    developer_sid: str | None = None
    os_secret_acl_verified: bool = False
    immutable_policy_acl_verified: bool = False
    exchange_egress_verified: bool = False
    api_withdrawal_disabled_verified: bool = False
    api_transfer_disabled_verified: bool = False
    exchange_ip_allowlist_verified: bool = False
    external_review_approved: bool = False
    owner_live_authorization: bool = False

    def readiness(self, *, os_probe=None, path_audit=None):
        reasons=[]
        sids=(self.executor_sid,self.research_sid,self.developer_sid)
        if any(not isinstance(value,str) or re.fullmatch(r'S-1-(?:\d+-)+\d+',value) is None for value in sids):
            reasons.append('distinct_operator_configured_identities_required')
        elif self.executor_sid in {self.research_sid,self.developer_sid}:
            reasons.append('executor_identity_must_be_separate')
        if self.executor_sid in {'S-1-5-18','S-1-5-19','S-1-5-20','S-1-5-32-544','S-1-1-0'}:
            reasons.append('dedicated_unprivileged_executor_identity_required')
        for name in self.__dataclass_fields__:
            if name.endswith('_sid'): continue
            if getattr(self,name) is not True: reasons.append(name)
        reasons.extend(validate_os_probe(os_probe,verifier_sid=self.research_sid))
        if not isinstance(path_audit,dict) or path_audit.get('passed') is not True or path_audit.get('identities')!=list(sids):
            reasons.append('explicit_production_path_acl_audit_required')
        return dict(ready=not reasons, decision='GO' if not reasons else 'NO-GO', reason_codes=reasons,
                    secret_material_read=False,
                    scope='deployment facts require independent verification; this is not live authorization')


def _sid_text(adv,kernel,pointer):
    value=W.LPWSTR()
    adv.ConvertSidToStringSidW.argtypes=[ctypes.c_void_p,ctypes.POINTER(W.LPWSTR)]
    _check(adv.ConvertSidToStringSidW(pointer,ctypes.byref(value)),'acl_sid_string')
    try:return value.value
    finally:kernel.LocalFree(ctypes.cast(value,ctypes.c_void_p))


def _acl_metadata(path:Path):
    """Read security metadata only, never the file payload or key material."""
    kernel,_,adv=_windows()
    adv.GetNamedSecurityInfoW.argtypes=[W.LPWSTR,ctypes.c_int,W.DWORD,ctypes.POINTER(ctypes.c_void_p),ctypes.c_void_p,ctypes.POINTER(ctypes.c_void_p),ctypes.c_void_p,ctypes.POINTER(ctypes.c_void_p)]
    owner=ctypes.c_void_p();dacl=ctypes.c_void_p();descriptor=ctypes.c_void_p()
    code=adv.GetNamedSecurityInfoW(str(path),1,1|4,ctypes.byref(owner),None,ctypes.byref(dacl),None,ctypes.byref(descriptor))
    if code:raise IsolationError(f'acl_metadata:win32_{code}')
    try:
        control=W.WORD();revision=W.DWORD()
        adv.GetSecurityDescriptorControl.argtypes=[ctypes.c_void_p,ctypes.POINTER(W.WORD),ctypes.POINTER(W.DWORD)]
        _check(adv.GetSecurityDescriptorControl(descriptor,ctypes.byref(control),ctypes.byref(revision)),'acl_control')
        if not dacl.value:raise IsolationError('null_dacl_forbidden')
        # ACL header: revision, reserved, size, ACE count, reserved.
        count=ctypes.c_ushort.from_address(dacl.value+4).value
        adv.GetAce.argtypes=[ctypes.c_void_p,W.DWORD,ctypes.POINTER(ctypes.c_void_p)]
        entries=[]
        for index in range(count):
            ace=ctypes.c_void_p();_check(adv.GetAce(dacl,index,ctypes.byref(ace)),'acl_ace')
            kind=ctypes.c_ubyte.from_address(ace.value).value
            if kind!=0:raise IsolationError('non_simple_allow_acl_requires_manual_review')
            entries.append(dict(sid=_sid_text(adv,kernel,ace.value+8),mask=ctypes.c_ulong.from_address(ace.value+4).value))
        return dict(owner=_sid_text(adv,kernel,owner),protected=bool(control.value&0x1000),entries=entries)
    finally:kernel.LocalFree(descriptor)


def audit_production_paths(*,key_directory:Path,policy_file:Path,executor_sid:str,research_sid:str,developer_sid:str):
    """Fail-closed ACL preflight for explicitly supplied paths; never discover keys.

    This intentionally rejects unfamiliar ACL forms. Parent-directory replacement,
    privileged administrators, API settings and real account permissions still need
    a separate deployment review. This function does not configure credentials.
    """
    identities=[executor_sid,research_sid,developer_sid];reasons=[]
    if executor_sid in {research_sid,developer_sid}:reasons.append('executor_identity_must_be_separate')
    metadata=[]
    try:
        key_directory=Path(key_directory);policy_file=Path(policy_file)
        if not key_directory.is_absolute() or not policy_file.is_absolute():raise IsolationError('explicit_absolute_paths_required')
        if not key_directory.is_dir() or not policy_file.is_file():raise IsolationError('configured_paths_missing')
        paths=[(key_directory,False),(policy_file,True)]
        # Inspect every existing direct key entry's metadata, but never open payloads.
        for path in key_directory.iterdir():
            if path.is_dir():raise IsolationError('nested_key_directory_requires_manual_review')
            paths.append((path,False))
        for path,is_policy in paths:
            if path.is_symlink() or path.is_junction():raise IsolationError('reparse_path_forbidden')
            info=_acl_metadata(path);metadata.append(info)
            permitted={executor_sid,'S-1-5-18'}
            if not info['protected']:reasons.append('acl_inheritance_must_be_explicitly_locked')
            owners={'S-1-5-18'} if is_policy else permitted
            if info['owner'] not in owners:reasons.append('untrusted_or_policy_writable_owner')
            found_executor=False
            for ace in info['entries']:
                if ace['sid'] not in permitted:reasons.append('unapproved_acl_principal')
                if ace['sid']==executor_sid:
                    found_executor=True
                    if not ace['mask']&(1|0x80000000|0x10000000):reasons.append('executor_read_access_missing')
                    if is_policy and ace['mask']&(2|4|0x10|0x40|0x100|0x10000|0x40000|0x80000|0x40000000|0x10000000):
                        reasons.append('executor_can_modify_risk_policy')
            if not found_executor:reasons.append('executor_acl_missing')
    except (IsolationError,OSError) as exc:
        reasons.append(str(exc) if isinstance(exc,IsolationError) else 'configured_path_metadata_unavailable')
    return dict(passed=not reasons,identities=identities,reason_codes=sorted(set(reasons)),
                metadata_objects_checked=len(metadata),secret_material_read=False,
                remaining_review=['trusted parent directories and privileged administrators','host identity and egress','exchange key permissions and IP allowlist'])


class _STARTUPINFOW(ctypes.Structure):
    _fields_=[('cb',W.DWORD),('lpReserved',W.LPWSTR),('lpDesktop',W.LPWSTR),('lpTitle',W.LPWSTR),
              ('dwX',W.DWORD),('dwY',W.DWORD),('dwXSize',W.DWORD),('dwYSize',W.DWORD),
              ('dwXCountChars',W.DWORD),('dwYCountChars',W.DWORD),('dwFillAttribute',W.DWORD),
              ('dwFlags',W.DWORD),('wShowWindow',W.WORD),('cbReserved2',W.WORD),
              ('lpReserved2',ctypes.POINTER(ctypes.c_byte)),('hStdInput',W.HANDLE),('hStdOutput',W.HANDLE),('hStdError',W.HANDLE)]


class _STARTUPINFOEXW(ctypes.Structure):
    _fields_=[('StartupInfo',_STARTUPINFOW),('lpAttributeList',ctypes.c_void_p)]


class _PROCESS_INFORMATION(ctypes.Structure):
    _fields_=[('hProcess',W.HANDLE),('hThread',W.HANDLE),('dwProcessId',W.DWORD),('dwThreadId',W.DWORD)]


class _SECURITY_CAPABILITIES(ctypes.Structure):
    _fields_=[('AppContainerSid',ctypes.c_void_p),('Capabilities',ctypes.c_void_p),('CapabilityCount',W.DWORD),('Reserved',W.DWORD)]


class _BASIC_LIMIT(ctypes.Structure):
    _fields_=[('PerProcessUserTimeLimit',ctypes.c_longlong),('PerJobUserTimeLimit',ctypes.c_longlong),
              ('LimitFlags',W.DWORD),('MinimumWorkingSetSize',ctypes.c_size_t),('MaximumWorkingSetSize',ctypes.c_size_t),
              ('ActiveProcessLimit',W.DWORD),('Affinity',ctypes.c_size_t),('PriorityClass',W.DWORD),('SchedulingClass',W.DWORD)]


class _IO_COUNTERS(ctypes.Structure):
    _fields_=[(name,ctypes.c_ulonglong) for name in ('ReadOperationCount','WriteOperationCount','OtherOperationCount','ReadTransferCount','WriteTransferCount','OtherTransferCount')]


class _EXTENDED_LIMIT(ctypes.Structure):
    _fields_=[('BasicLimitInformation',_BASIC_LIMIT),('IoInfo',_IO_COUNTERS),('ProcessMemoryLimit',ctypes.c_size_t),
              ('JobMemoryLimit',ctypes.c_size_t),('PeakProcessMemoryUsed',ctypes.c_size_t),('PeakJobMemoryUsed',ctypes.c_size_t)]


class AppContainer:
    """One ephemeral zero-capability profile; caller grants only task-owned paths."""
    def __init__(self):
        self.kernel,self.userenv,self.adv=_windows()
        self.name='AlphaExecutionCommunity.Isolation.'+uuid.uuid4().hex
        self.sid=ctypes.c_void_p()
        self.closed=False
        self.userenv.CreateAppContainerProfile.argtypes=[W.LPCWSTR,W.LPCWSTR,W.LPCWSTR,ctypes.c_void_p,W.DWORD,ctypes.POINTER(ctypes.c_void_p)]
        self.userenv.CreateAppContainerProfile.restype=ctypes.c_long
        hr=self.userenv.CreateAppContainerProfile(self.name,self.name,'Keyless isolation test',None,0,ctypes.byref(self.sid))
        if hr != 0: raise IsolationError(f'create_appcontainer:hresult_{hr & 0xffffffff:08x}')
        text=W.LPWSTR()
        self.adv.ConvertSidToStringSidW.argtypes=[ctypes.c_void_p,ctypes.POINTER(W.LPWSTR)]
        _check(self.adv.ConvertSidToStringSidW(self.sid,ctypes.byref(text)),'profile_sid')
        try:self.sid_text=text.value
        finally:self.kernel.LocalFree(ctypes.cast(text,ctypes.c_void_p))

    def close(self):
        if self.closed:return
        if self.sid:
            self.adv.FreeSid.argtypes=[ctypes.c_void_p]
            self.adv.FreeSid(self.sid);self.sid=ctypes.c_void_p()
        self.userenv.DeleteAppContainerProfile.argtypes=[W.LPCWSTR]
        self.userenv.DeleteAppContainerProfile.restype=ctypes.c_long
        hr=self.userenv.DeleteAppContainerProfile(self.name)
        if hr != 0: raise IsolationError(f'delete_appcontainer:hresult_{hr & 0xffffffff:08x}')
        self.closed=True

    def __enter__(self):return self
    def __exit__(self,*args):self.close()

    def run(self,exe:Path,argv:list[str],cwd:Path,*,timeout_ms=20000):
        kernel=self.kernel
        kernel.InitializeProcThreadAttributeList.argtypes=[ctypes.c_void_p,W.DWORD,W.DWORD,ctypes.POINTER(ctypes.c_size_t)]
        kernel.UpdateProcThreadAttribute.argtypes=[ctypes.c_void_p,W.DWORD,ctypes.c_size_t,ctypes.c_void_p,ctypes.c_size_t,ctypes.c_void_p,ctypes.c_void_p]
        kernel.DeleteProcThreadAttributeList.argtypes=[ctypes.c_void_p]
        kernel.CreateProcessW.argtypes=[W.LPCWSTR,W.LPWSTR,ctypes.c_void_p,ctypes.c_void_p,W.BOOL,W.DWORD,ctypes.c_void_p,W.LPCWSTR,ctypes.POINTER(_STARTUPINFOEXW),ctypes.POINTER(_PROCESS_INFORMATION)]
        kernel.CreateProcessW.restype=W.BOOL
        kernel.CreateJobObjectW.argtypes=[ctypes.c_void_p,W.LPCWSTR];kernel.CreateJobObjectW.restype=W.HANDLE
        kernel.SetInformationJobObject.argtypes=[W.HANDLE,ctypes.c_int,ctypes.c_void_p,W.DWORD]
        kernel.AssignProcessToJobObject.argtypes=[W.HANDLE,W.HANDLE]
        kernel.ResumeThread.argtypes=[W.HANDLE];kernel.ResumeThread.restype=W.DWORD
        kernel.WaitForSingleObject.argtypes=[W.HANDLE,W.DWORD];kernel.WaitForSingleObject.restype=W.DWORD
        kernel.GetExitCodeProcess.argtypes=[W.HANDLE,ctypes.POINTER(W.DWORD)]
        kernel.TerminateProcess.argtypes=[W.HANDLE,W.DWORD]
        kernel.CloseHandle.argtypes=[W.HANDLE]
        size=ctypes.c_size_t()
        kernel.InitializeProcThreadAttributeList(None,1,0,ctypes.byref(size))
        attributes=ctypes.create_string_buffer(size.value)
        _check(kernel.InitializeProcThreadAttributeList(attributes,1,0,ctypes.byref(size)),'attribute_init')
        caps=_SECURITY_CAPABILITIES(self.sid,None,0,0)
        startup=_STARTUPINFOEXW();startup.StartupInfo.cb=ctypes.sizeof(startup);startup.lpAttributeList=ctypes.addressof(attributes)
        info=_PROCESS_INFORMATION();job=None
        environment=_runtime_environment(cwd/'output')
        env=ctypes.create_unicode_buffer('\0'.join(f'{key}={value}' for key,value in sorted(environment.items()))+'\0\0')
        cmd=ctypes.create_unicode_buffer(subprocess.list2cmdline([str(exe),*argv]))
        try:
            _check(kernel.UpdateProcThreadAttribute(attributes,0,0x00020009,ctypes.byref(caps),ctypes.sizeof(caps),None,None),'security_capabilities')
            flags=0x00080000|0x00000400|0x08000000|0x00000004
            _check(kernel.CreateProcessW(str(exe),cmd,None,None,False,flags,env,str(cwd),ctypes.byref(startup),ctypes.byref(info)),'create_restricted_process')
            job=kernel.CreateJobObjectW(None,None);_check(job,'create_job')
            limits=_EXTENDED_LIMIT();limits.BasicLimitInformation.LimitFlags=0x2000|0x8|0x100
            limits.BasicLimitInformation.ActiveProcessLimit=1;limits.ProcessMemoryLimit=512*1024*1024
            _check(kernel.SetInformationJobObject(job,9,ctypes.byref(limits),ctypes.sizeof(limits)),'set_job_limits')
            _check(kernel.AssignProcessToJobObject(job,info.hProcess),'assign_job')
            if kernel.ResumeThread(info.hThread)==0xffffffff:raise IsolationError('resume_failed')
            wait=kernel.WaitForSingleObject(info.hProcess,timeout_ms)
            if wait!=0:raise IsolationError('appcontainer_timeout')
            code=W.DWORD();_check(kernel.GetExitCodeProcess(info.hProcess,ctypes.byref(code)),'process_exit')
            return dict(pid=info.dwProcessId,exit_code=code.value,appcontainer_sid=self.sid_text,
                        capabilities=[],job_active_process_limit=1,job_memory_limit_bytes=512*1024*1024)
        finally:
            if job:kernel.CloseHandle(job)
            # Also cover failures before job assignment, while the child is suspended.
            if info.hProcess:
                kernel.TerminateProcess(info.hProcess,125)
                kernel.WaitForSingleObject(info.hProcess,1000)
            if info.hThread:kernel.CloseHandle(info.hThread)
            if info.hProcess:kernel.CloseHandle(info.hProcess)
            kernel.DeleteProcThreadAttributeList(attributes)


def _acl(path:Path,*args,workspace:Path):
    absolute=path.resolve();parent=workspace.resolve()
    if absolute!=parent and not absolute.is_relative_to(parent):raise IsolationError('acl_target_outside_task_workspace')
    result=subprocess.run(['icacls.exe',str(absolute),*args],capture_output=True,encoding='utf-8',errors='replace')
    if result.returncode:raise IsolationError('task_acl_failed')


def _copy_runtime(destination:Path):
    base=Path(sys.base_prefix)
    destination.mkdir()
    for name in ('python.exe','python3.dll','python312.dll','vcruntime140.dll','vcruntime140_1.dll'):
        source=base/name
        if source.exists():shutil.copyfile(source,destination/name)
    if not (destination/'python.exe').exists():raise IsolationError('cpython312_runtime_required')
    shutil.copytree(base/'Lib',destination/'Lib',ignore=shutil.ignore_patterns('site-packages','__pycache__','test','tests','tkinter','idlelib','ensurepip','turtledemo'))
    shutil.copytree(base/'DLLs',destination/'DLLs')


_PROBE=r'''
import ctypes,json,os,socket,subprocess,sys
from pathlib import Path
output,secret,policy,port=Path(sys.argv[1]),Path(sys.argv[2]),Path(sys.argv[3]),int(sys.argv[4])
public_ip=sys.argv[5]
result={}
def checkpoint():output.write_text(json.dumps(result),encoding='utf-8')
result['stage']='started';checkpoint()
adv=ctypes.WinDLL('advapi32',use_last_error=True);kernel=ctypes.WinDLL('kernel32',use_last_error=True)
kernel.GetCurrentProcess.restype=ctypes.c_void_p
adv.OpenProcessToken.argtypes=[ctypes.c_void_p,ctypes.c_ulong,ctypes.POINTER(ctypes.c_void_p)]
token=ctypes.c_void_p();adv.OpenProcessToken(kernel.GetCurrentProcess(),8,ctypes.byref(token))
value=ctypes.c_ulong();size=ctypes.c_ulong()
ok=adv.GetTokenInformation(token,29,ctypes.byref(value),ctypes.sizeof(value),ctypes.byref(size))
result['token_is_appcontainer']=bool(ok and value.value==1)
size=ctypes.c_ulong();adv.GetTokenInformation(token,30,None,0,ctypes.byref(size))
capabilities=ctypes.create_string_buffer(size.value)
ok=adv.GetTokenInformation(token,30,capabilities,size.value,ctypes.byref(size))
result['token_has_zero_capabilities']=bool(ok and ctypes.c_ulong.from_buffer(capabilities).value==0)
result['stage']='token';checkpoint()
try:secret.read_bytes();result['secret_read_denied']=False
except PermissionError:result['secret_read_denied']=True
result['stage']='secret';checkpoint()
result['policy_read_allowed']=policy.read_text()=='paper-policy-locked'
try:policy.write_text('changed');result['policy_write_denied']=False
except PermissionError:result['policy_write_denied']=True
result['stage']='policy';checkpoint()
ws=ctypes.WinDLL('ws2_32',use_last_error=True)
ws.WSAStartup.argtypes=[ctypes.c_ushort,ctypes.c_void_p];ws.WSAStartup.restype=ctypes.c_int
ws.socket.argtypes=[ctypes.c_int,ctypes.c_int,ctypes.c_int];ws.socket.restype=ctypes.c_size_t
ws.connect.argtypes=[ctypes.c_size_t,ctypes.c_void_p,ctypes.c_int];ws.connect.restype=ctypes.c_int
ws.closesocket.argtypes=[ctypes.c_size_t]
ws.ioctlsocket.argtypes=[ctypes.c_size_t,ctypes.c_long,ctypes.POINTER(ctypes.c_ulong)]
ws.select.argtypes=[ctypes.c_int,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p,ctypes.c_void_p]
ws.getsockopt.argtypes=[ctypes.c_size_t,ctypes.c_int,ctypes.c_int,ctypes.c_void_p,ctypes.POINTER(ctypes.c_int)]
buf=ctypes.create_string_buffer(512);start=ws.WSAStartup(0x202,buf)
class Address(ctypes.Structure):_fields_=[('family',ctypes.c_ushort),('port',ctypes.c_ushort),('address',ctypes.c_ubyte*4),('zero',ctypes.c_ubyte*8)]
def native_connect(host,port):
 address=Address(2,socket.htons(port),(ctypes.c_ubyte*4)(*map(int,host.split('.'))),(ctypes.c_ubyte*8)())
 handle=ws.socket(2,1,6)
 mode=ctypes.c_ulong(1);ws.ioctlsocket(handle,ctypes.c_long(0x8004667e),ctypes.byref(mode))
 try:
  rc=ws.connect(handle,ctypes.byref(address),ctypes.sizeof(address));error=ws.WSAGetLastError() if rc==-1 else 0
  selected=-1
  if error==10035:
   class FdSet(ctypes.Structure):_fields_=[('count',ctypes.c_uint),('handles',ctypes.c_size_t*64)]
   class Timeval(ctypes.Structure):_fields_=[('seconds',ctypes.c_long),('microseconds',ctypes.c_long)]
   writable=FdSet(1,(ctypes.c_size_t*64)(handle));exceptional=FdSet(1,(ctypes.c_size_t*64)(handle));timeout=Timeval(3,0)
   selected=ws.select(0,None,ctypes.byref(writable),ctypes.byref(exceptional),ctypes.byref(timeout))
   pending=ctypes.c_int();length=ctypes.c_int(ctypes.sizeof(pending))
   if selected>0 and ws.getsockopt(handle,0xffff,0x1007,ctypes.byref(pending),ctypes.byref(length))==0:error=pending.value
  return dict(error=error,select_result=selected,connected=error==0)
 finally:ws.closesocket(handle)
result['native_loopback']=native_connect('127.0.0.1',port)
result['native_internet']=native_connect(public_ip,443)
result['native_network_denied']=result['native_internet']['error']==10013 and not result['native_loopback']['connected']
ws.WSACleanup()
result['sensitive_environment_absent']='API_KEY' not in os.environ and 'PYTHONPATH' not in os.environ
try:
 subprocess.run([sys.executable,'-I','-S','-c','pass'],check=True,timeout=2)
 result['child_process_denied']=False
except OSError:result['child_process_denied']=True
except subprocess.SubprocessError:result['child_process_denied']=False
result['stage']='complete'
output.write_text(json.dumps(result),encoding='utf-8')
sys.exit(0 if all(result.get(key) is True for key in ('token_is_appcontainer','token_has_zero_capabilities','secret_read_denied','policy_read_allowed','policy_write_denied','native_network_denied','sensitive_environment_absent','child_process_denied')) else 7)
'''


def run_isolation_probe()->dict:
    """Actually execute a zero-capability child against synthetic denied objects."""
    _windows()
    with tempfile.TemporaryDirectory(prefix='alpha-os-isolation-') as td:
        root=Path(td);workspace=root/'research';workspace.mkdir();output=workspace/'output';output.mkdir()
        protected=root/'executor-private';protected.mkdir();secret=protected/'synthetic-canary.txt'
        secret.write_text('SYNTHETIC-'+uuid.uuid4().hex,encoding='utf-8')
        policy=workspace/'risk-policy.txt';policy.write_text('paper-policy-locked',encoding='utf-8')
        _copy_runtime(workspace/'runtime')
        probe=workspace/'probe.py';probe.write_text(_PROBE,encoding='utf-8')
        owner=current_user_sid()
        _acl(protected,'/inheritance:r','/grant:r',f'*{owner}:(OI)(CI)F','/T',workspace=root)
        with socket.socket() as listener:
            listener.bind(('127.0.0.1',0));listener.listen(4)
            port=listener.getsockname()[1]
            public_ip=socket.gethostbyname('learn.microsoft.com')
            with socket.create_connection((public_ip,443),timeout=5):pass
            # A normal same-user process can reach this exact controlled listener.
            with socket.create_connection(('127.0.0.1',port),timeout=2):pass
            peer,_=listener.accept();peer.close()
            with AppContainer() as container:
                _acl(workspace,'/grant',f'*{container.sid_text}:(OI)(CI)RX','/T',workspace=root)
                _acl(output,'/grant',f'*{container.sid_text}:(OI)(CI)M','/T',workspace=root)
                _acl(output,'/setintegritylevel','(OI)(CI)L','/T',workspace=root)
                result_file=output/'result.json'
                try:
                    process=container.run(workspace/'runtime/python.exe',['-I','-S','-B',str(probe),str(result_file),str(secret),str(policy),str(port),public_ip],workspace)
                except IsolationError as exc:
                    stage=json.loads(result_file.read_text(encoding='utf-8')) if result_file.exists() else {}
                    return dict(passed=False,error=str(exc),checks=stage,secret_material_read=False)
                result=json.loads(result_file.read_text(encoding='utf-8')) if result_file.exists() else {}
                listener.settimeout(0.1)
                try:
                    unexpected,_=listener.accept();unexpected.close();result['loopback_no_delivery']=False
                except socket.timeout:result['loopback_no_delivery']=True
                report=dict(scope='actual Windows zero-capability AppContainer; synthetic files/native Winsock only',
                    process=process,checks=result,secret_material_read=False,profile_cleanup='performed_on_context_exit',
                    verifier_sid=owner,created_at=datetime.now(timezone.utc).isoformat(),
                    implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                    positive_controls={'parent_can_connect_loopback':True,'parent_can_connect_official_docs_https':True},
                    source_canary_unchanged=secret.exists(),policy_unchanged=policy.read_text()=='paper-policy-locked')
                report['passed']=process['exit_code']==0 and report['policy_unchanged'] and all(result.get(key) is True for key in _REQUIRED_CHECKS)
                return report
