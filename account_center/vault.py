"""Current-user protection and the account center's versioned credential envelopes."""

from base64 import b64decode, b64encode
import ctypes
from ctypes import wintypes
from hashlib import sha256
from hmac import compare_digest
from secrets import token_bytes
import sys

from monitoring.contracts import dump, fields, load


class VaultError(RuntimeError):
    def __init__(self, message="当前用户无法打开受保护的凭据。请解锁本机凭据存储后重试。"):
        super().__init__(message)


def current_user_vault():
    if sys.platform == "darwin":
        from .mac_vault import MacKeychainVault
        return MacKeychainVault()
    return WindowsVault()


class _DataBlob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]


class WindowsVault:
    """DPAPI binds encryption to the Windows user and verifies record context.

    SQLite stores an opaque envelope. Credential material uses the same field
    schema as the existing workbench, independently of its OS storage provider.
    """

    _PREFIX = b"DPAPI1\0"
    _NO_PROMPTS = 1
    _MAX_CLEAR = 8192
    _MAX_ENVELOPE = 16384

    def __init__(self):
        if sys.platform != "win32":
            raise VaultError()
        crypt = ctypes.WinDLL("Crypt32")
        blob = ctypes.POINTER(_DataBlob)
        arguments = (blob, ctypes.c_void_p, blob, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, blob)
        self._protect = crypt.CryptProtectData
        self._unprotect = crypt.CryptUnprotectData
        for function in (self._protect, self._unprotect):
            function.argtypes = arguments
            function.restype = wintypes.BOOL
        self._free = ctypes.WinDLL("Kernel32").LocalFree
        self._free.argtypes = (ctypes.c_void_p,)
        self._free.restype = ctypes.c_void_p

    def _transform(self, function, data, context, maximum):
        buffer = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        entropy = (ctypes.c_ubyte * len(context)).from_buffer_copy(context)
        source = _DataBlob(len(data), buffer)
        binding = _DataBlob(len(context), entropy)
        result = _DataBlob()
        try:
            if not function(ctypes.byref(source), None, ctypes.byref(binding), None, None,
                            self._NO_PROMPTS, ctypes.byref(result)):
                raise VaultError()
            if not result.data or not 0 < result.size <= maximum:
                raise VaultError()
            return ctypes.string_at(result.data, result.size)
        finally:
            ctypes.memset(buffer, 0, len(data))
            if result.data:
                if 0 < result.size <= self._MAX_ENVELOPE:
                    ctypes.memset(result.data, 0, result.size)
                self._free(result.data)

    def seal(self, data, context):
        if not isinstance(data, bytes) or not 0 < len(data) <= self._MAX_CLEAR:
            raise VaultError()
        integrity = sha256(context + b"\0" + data).digest()
        sealed = self._transform(self._protect, integrity + data, context, self._MAX_ENVELOPE)
        return self._PREFIX + sealed

    def unseal(self, envelope, context):
        if (not isinstance(envelope, bytes) or not envelope.startswith(self._PREFIX)
                or not len(self._PREFIX) < len(envelope) <= self._MAX_ENVELOPE + len(self._PREFIX)):
            raise VaultError()
        clear = self._transform(self._unprotect, envelope[len(self._PREFIX):], context, self._MAX_CLEAR + 32)
        data = clear[32:]
        if not data or not compare_digest(clear[:32], sha256(context + b"\0" + data).digest()):
            raise VaultError()
        return data


class _AuthModeInfo(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.ULONG), ("version", wintypes.ULONG),
        ("nonce", ctypes.c_void_p), ("nonce_size", wintypes.ULONG),
        ("aad", ctypes.c_void_p), ("aad_size", wintypes.ULONG),
        ("tag", ctypes.c_void_p), ("tag_size", wintypes.ULONG),
        ("mac_context", ctypes.c_void_p), ("mac_context_size", wintypes.ULONG),
        ("aad_processed", wintypes.ULONG), ("data_processed", ctypes.c_ulonglong),
        ("flags", wintypes.ULONG),
    ]


class WorkbenchCredentialEnvelope:
    """The Workbench v1 AES-GCM envelope, using the installed OS provider."""

    _SCHEME = "local-aes-256-gcm"
    _MAX_MATERIAL = 8192

    def __init__(self, key):
        if len(key) != 32:
            raise VaultError()
        self._key = key
        if sys.platform == "darwin":
            from .mac_vault import aes_gcm
            self._mac_transform = aes_gcm
            return
        if sys.platform != "win32":
            raise VaultError()
        bcrypt = ctypes.WinDLL("Bcrypt")
        void = ctypes.c_void_p
        ulong = wintypes.ULONG
        handle_out = ctypes.POINTER(void)
        transform = (void, void, ulong, ctypes.POINTER(_AuthModeInfo), void, ulong, void, ulong,
                     ctypes.POINTER(ulong), ulong)
        self._open_provider = self._bind(bcrypt.BCryptOpenAlgorithmProvider, handle_out, wintypes.LPCWSTR,
                                         wintypes.LPCWSTR, ulong)
        self._set_property = self._bind(bcrypt.BCryptSetProperty, void, wintypes.LPCWSTR, void, ulong, ulong)
        self._create_key = self._bind(bcrypt.BCryptGenerateSymmetricKey, void, handle_out, void, ulong, void, ulong, ulong)
        self._encrypt = self._bind(bcrypt.BCryptEncrypt, *transform)
        self._decrypt = self._bind(bcrypt.BCryptDecrypt, *transform)
        self._destroy_key = self._bind(bcrypt.BCryptDestroyKey, void)
        self._close_provider = self._bind(bcrypt.BCryptCloseAlgorithmProvider, void, ulong)

    @staticmethod
    def _bind(function, *arguments):
        function.argtypes = arguments
        function.restype = wintypes.LONG
        return function

    @staticmethod
    def _check(status):
        if status != 0:
            raise VaultError()

    def _transform(self, record_id, source, iv, tag=None):
        associated = f"exchange-workbench:credentials:{record_id}:v1".encode("utf-8")
        if sys.platform == "darwin":
            return self._mac_transform(self._key, source, iv, associated, tag)
        aad = ctypes.create_string_buffer(associated)
        nonce = ctypes.create_string_buffer(iv, len(iv))
        mac = ctypes.create_string_buffer(tag if tag is not None else b"\0" * 16, 16)
        mode = ctypes.create_unicode_buffer("ChainingModeGCM")
        info = _AuthModeInfo(
            size=ctypes.sizeof(_AuthModeInfo), version=1, nonce=ctypes.addressof(nonce), nonce_size=len(iv),
            aad=ctypes.addressof(aad), aad_size=len(associated), tag=ctypes.addressof(mac), tag_size=16,
        )
        input_data = ctypes.create_string_buffer(source, len(source))
        output = ctypes.create_string_buffer(len(source))
        key_data = ctypes.create_string_buffer(self._key, len(self._key))
        provider = ctypes.c_void_p()
        key = ctypes.c_void_p()
        written = wintypes.ULONG()
        try:
            self._check(self._open_provider(ctypes.byref(provider), "AES", None, 0))
            self._check(self._set_property(provider, "ChainingMode", mode, ctypes.sizeof(mode), 0))
            self._check(self._create_key(provider, ctypes.byref(key), None, 0, key_data, len(self._key), 0))
            transform = self._encrypt if tag is None else self._decrypt
            self._check(transform(key, input_data, len(source), ctypes.byref(info), None, 0,
                                  output, len(source), ctypes.byref(written), 0))
            if written.value != len(source):
                raise VaultError()
            return output.raw, mac.raw
        finally:
            if key.value:
                self._destroy_key(key)
            if provider.value:
                self._close_provider(provider, 0)
            for buffer in (input_data, output, key_data):
                ctypes.memset(buffer, 0, ctypes.sizeof(buffer))

    def seal(self, record_id, data):
        if not isinstance(data, bytes) or not 0 < len(data) <= self._MAX_MATERIAL:
            raise VaultError()
        iv = token_bytes(12)
        ciphertext, tag = self._transform(record_id, data, iv)
        envelope = {"version": 1, "scheme": self._SCHEME, "iv": b64encode(iv).decode("ascii"),
                    "tag": b64encode(tag).decode("ascii"), "ciphertext": b64encode(ciphertext).decode("ascii")}
        return dump(envelope).encode("ascii")

    def unseal(self, record_id, envelope):
        if not isinstance(envelope, bytes) or not 0 < len(envelope) <= 16384:
            raise VaultError()
        try:
            data = load(envelope)
            fields(data, ("version", "scheme", "iv", "tag", "ciphertext"))
            if type(data["version"]) is not int or data["version"] != 1 or data["scheme"] != self._SCHEME:
                raise VaultError()
            iv, tag, ciphertext = (b64decode(data[key], validate=True) for key in ("iv", "tag", "ciphertext"))
            if len(iv) != 12 or len(tag) != 16 or not 0 < len(ciphertext) <= self._MAX_MATERIAL:
                raise VaultError()
        except (TypeError, ValueError):
            raise VaultError() from None
        return self._transform(record_id, ciphertext, iv, tag)[0]
