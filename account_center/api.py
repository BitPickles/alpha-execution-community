"""Account-center routes over the Dashboard's same-origin HTTP surface."""

import logging

from monitoring.contracts import ID, Problem, load
from monitoring.http_io import body_bytes


_LOG = logging.getLogger(__name__)
PREFIX = "/api/account-center/v1/"
CONNECT_PATH = PREFIX + "accounts/connect"
VIEWERS = {"owner", "mobile"}
MAX_REQUEST_BYTES = 8192


def sensitive_path(path):
    if path == CONNECT_PATH:
        return True
    if not isinstance(path, str) or not path.startswith(PREFIX):
        return False
    parts = path[len(PREFIX):].split("/")
    if len(parts) not in {3, 5} or parts[0] != "accounts" or not ID.fullmatch(parts[1]):
        return False
    if len(parts) == 3:
        return parts[2] in {"credentials", "bindings", "delete"}
    if not ID.fullmatch(parts[3]):
        return False
    return (parts[2] == "credentials" and parts[4] in {"replace", "disable", "enable", "delete"}
            or parts[2] == "bindings" and parts[4] == "delete")


def require_local_credential_input(access, path):
    if access is None or access.mode == "local" or not sensitive_path(path):
        return
    parts = path[len(PREFIX):].split("/")
    if (path == CONNECT_PATH or (len(parts) == 3 and parts[2] == "credentials")
            or (len(parts) == 5 and parts[2] == "credentials" and parts[4] == "replace")):
        _LOG.warning("dashboard_account_credential_input_requires_local")
        raise Problem("请在本机 Dashboard 录入或替换交易所凭据", 403)


def dispatch(handler, runtime, target, *, access=None):
    path = target.path[len(PREFIX):]
    method = handler.command
    if target.query:
        raise Problem("账户中心接口不接受查询参数", 400)
    if method == "GET" and path == "info":
        return {"enabled": runtime is not None, "mode": runtime.mode if runtime else None}
    if runtime is None:
        raise Problem("账户中心暂未启用", 503)
    try:
        identity = access.authorize(handler, runtime.auth) if access is not None else None
        who = identity.principal if identity is not None else runtime.auth.authenticate(handler.headers)
        if who.role not in VIEWERS or method != "GET" and who.role != "owner":
            _LOG.warning("dashboard_account_permission_rejected")
            raise Problem("当前身份不能访问此账户中心操作", 403)
        if method == "POST":
            require_local_credential_input(access, target.path)
            if sensitive_path(target.path):
                if access is None:
                    raise Problem("此操作需要确认", 403)
                access.require_confirmation(handler, identity, target.path)
    except Problem:
        if method == "POST":
            # Windows can reset the connection when closing with the POST body unread.
            # Discard bounded bytes without parsing or logging denied credentials.
            try:
                body_bytes(handler, maximum=MAX_REQUEST_BYTES)
            except (Problem, OSError):
                pass
        raise
    body = load(body_bytes(handler, maximum=MAX_REQUEST_BYTES).decode("utf-8")) if method == "POST" else None

    parts = path.split("/")
    if method == "GET":
        if path == "session":
            return {"id": who.id, "role": who.role, "mode": runtime.mode}
        if path == "catalog":
            return runtime.catalog()
        if path == "summary":
            return runtime.summary()
        if len(parts) == 2 and parts[0] == "accounts":
            return runtime.detail(parts[1])
    elif method == "POST":
        if target.path == CONNECT_PATH:
            keys = handler.headers.get_all("Idempotency-Key") or []
            if len(keys) > 1:
                raise Problem("需要单一 Idempotency-Key 请求头", 400)
            return runtime.connect_account(who, body, keys[0] if keys else None)
        if path == "accounts":
            return runtime.add_account(who, body)
        if parts[0] == "accounts" and len(parts) == 3:
            account_id, action = parts[1:]
            if action == "delete":
                return runtime.delete_account(who, account_id, body)
            if action == "rename":
                return runtime.rename(who, account_id, body)
            if action == "refresh":
                return runtime.refresh(who, account_id, body)
            if action == "credentials":
                return runtime.add_credential(who, account_id, body)
            if action == "bindings":
                return runtime.add_binding(who, account_id, body)
        if parts[0] == "accounts" and len(parts) == 5:
            account_id, group, target_id, action = parts[1:]
            if group == "credentials" and action in {"verify", "replace", "disable", "enable", "delete"}:
                return runtime.change_credential(who, account_id, target_id, action, body)
            if group == "bindings" and action == "delete":
                return runtime.delete_binding(who, account_id, target_id, body)
    raise Problem("账户中心无此操作", 404)
