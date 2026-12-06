"""Use an explicitly selected macOS keychain and the system AES-GCM implementation."""

import ctypes as c
from contextlib import contextmanager
from functools import lru_cache
from secrets import token_bytes
from threading import Lock

from .vault import VaultError


COMPONENT_ERROR = "macOS 凭据保护组件暂不可用。恢复后请回到账户页点击「重试」。"
LOCKED = "无法打开本机钥匙串。请在 macOS「钥匙串访问」解锁登录钥匙串，再回到账户页点击「重试」。"
_KEYCHAIN_LOCK = Lock()


@lru_cache(maxsize=1)
def _aes():
    try:
        library = c.CDLL('/usr/lib/system/libcommonCrypto.dylib')
        pair = library.CCCryptorGCMOneshotEncrypt, library.CCCryptorGCMOneshotDecrypt
    except (OSError, AttributeError):
        raise VaultError(COMPONENT_ERROR) from None
    for function in pair:
        function.argtypes = [c.c_uint32, c.c_void_p, c.c_size_t, c.c_void_p, c.c_size_t,
                             c.c_void_p, c.c_size_t, c.c_void_p, c.c_size_t, c.c_void_p,
                             c.c_void_p, c.c_size_t]
        function.restype = c.c_int32
    return pair


def aes_gcm(key, data, iv, associated, tag=None):
    if len(key) != 32 or len(iv) != 12 or not data or tag is not None and len(tag) != 16:
        raise VaultError()
    encrypt, decrypt = _aes()
    function = encrypt if tag is None else decrypt
    key_buffer = c.create_string_buffer(key, len(key))
    source = c.create_string_buffer(data, len(data))
    output = c.create_string_buffer(len(data))
    mac = c.create_string_buffer(tag or bytes(16), 16)
    try:
        result = function(0, key_buffer, len(key), iv, len(iv), associated, len(associated),
                          source, len(data), output, mac, len(mac))
        if result != 0:
            raise VaultError()
        return output.raw, mac.raw
    finally:
        for buffer in (key_buffer, source, output):
            c.memset(buffer, 0, len(buffer))


class _KeychainAPI:
    def __init__(self):
        security = c.CDLL('/System/Library/Frameworks/Security.framework/Security')
        self.default = security.SecKeychainCopyDefault
        self.default.argtypes = [c.POINTER(c.c_void_p)]
        self.release = c.CDLL('/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation').CFRelease
        self.release.argtypes = [c.c_void_p]
        self.release.restype = None
        prefix = [c.c_void_p, c.c_uint32, c.c_char_p, c.c_uint32, c.c_char_p]
        self.find = security.SecKeychainFindGenericPassword
        self.find.argtypes = [*prefix, c.POINTER(c.c_uint32), c.POINTER(c.c_void_p), c.c_void_p]
        self.add = security.SecKeychainAddGenericPassword
        self.add.argtypes = [*prefix, c.c_uint32, c.c_void_p, c.c_void_p]
        self.free = security.SecKeychainItemFreeContent
        self.free.argtypes = [c.c_void_p, c.c_void_p]
        self.status = security.SecKeychainGetStatus
        self.status.argtypes = [c.c_void_p, c.POINTER(c.c_uint32)]
        self.get_ui = security.SecKeychainGetUserInteractionAllowed
        self.get_ui.argtypes = [c.POINTER(c.c_ubyte)]
        self.set_ui = security.SecKeychainSetUserInteractionAllowed
        self.set_ui.argtypes = [c.c_ubyte]
        for function in (self.default, self.find, self.add, self.free, self.status, self.get_ui, self.set_ui):
            function.restype = c.c_int32

    @contextmanager
    def noninteractive(self):
        # This setting belongs to the process. Restore its prior state before admitting another request.
        with _KEYCHAIN_LOCK:
            previous = c.c_ubyte()
            if self.get_ui(c.byref(previous)) or previous.value and self.set_ui(False):
                raise VaultError(LOCKED)
            try:
                yield
            finally:
                if previous.value and self.set_ui(True):
                    raise VaultError(COMPONENT_ERROR)


@lru_cache(maxsize=1)
def _keychain():
    try:
        return _KeychainAPI()
    except (OSError, AttributeError):
        raise VaultError(COMPONENT_ERROR) from None


class MacKeychainVault:
    _SERVICE = b'com.alphaexecution.account-center'
    _ACCOUNT = b'database-wrapping-key-v1'
    _PREFIX = b'MACOS1\0'

    def __init__(self, keychain=None):
        # Load Security.framework on the first account request. Other local modules can always start.
        self.keychain = keychain

    @contextmanager
    def _selected(self, api):
        if self.keychain is not None:
            if not self.keychain:
                raise VaultError(LOCKED)
            yield self.keychain
            return
        ref = c.c_void_p()
        if api.default(c.byref(ref)) != 0 or not ref.value:
            raise VaultError(LOCKED)
        try:
            yield ref
        finally:
            api.release(ref)

    def _wrapping_key(self, *, create):
        api = _keychain()
        with api.noninteractive(), self._selected(api) as ref:
            flags = c.c_uint32()
            if api.status(ref, c.byref(flags)) or not flags.value & 1:  # kSecUnlockStateStatus
                raise VaultError(LOCKED)
            identity = (ref, len(self._SERVICE), self._SERVICE, len(self._ACCOUNT), self._ACCOUNT)
            return self._read_or_create(api, identity, create)

    def _read_or_create(self, api, identity, create):
        size, pointer = c.c_uint32(), c.c_void_p()
        result = api.find(*identity, c.byref(size), c.byref(pointer), None)
        if result == -25300 and create:  # errSecItemNotFound
            value = token_bytes(32)
            result = api.add(*identity, len(value), value, None)
            if result == 0:
                return value
            if result == -25299:  # Another process created this entry.
                return self._read_or_create(api, identity, False)
        if result == -25300:
            raise VaultError("当前钥匙串缺少该账户库的保护密钥。请切回创建它时使用的钥匙串，再回到账户页点击「重试」。")
        if result != 0:
            raise VaultError(LOCKED)
        try:
            if not pointer.value or size.value != 32:
                raise VaultError()
            return c.string_at(pointer.value, size.value)
        finally:
            if pointer.value:
                api.free(None, pointer)

    def seal(self, data, context):
        if not isinstance(data, bytes) or len(data) != 32:
            raise VaultError()
        iv = token_bytes(12)
        ciphertext, tag = aes_gcm(self._wrapping_key(create=True), data, iv, context)
        return self._PREFIX + iv + tag + ciphertext

    def unseal(self, envelope, context):
        if not isinstance(envelope, bytes) or not envelope.startswith(self._PREFIX):
            raise VaultError()
        raw = envelope[len(self._PREFIX):]
        if len(raw) != 60:
            raise VaultError()
        clear, _ = aes_gcm(self._wrapping_key(create=False), raw[28:], raw[:12], context, raw[12:28])
        return clear
