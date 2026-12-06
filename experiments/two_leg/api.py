"""Local, browser-session-only API for the controlled dual-leg terminal."""

from hashlib import sha256
import re
from urllib.parse import unquote

from experiments.dashboard_v2.version import DASHBOARD_VERSION

from monitoring.contracts import Problem, dump, fields, identifier, integer, load
from monitoring.http_io import body_bytes, required_header

from .model import GROUP_ACTIONS, GROUP_ID


PREFIX = "/api/trade-terminal/v1/"
ACTIONS = frozenset({"confirm", "pause", "resume", "cancel", "modify"}) | GROUP_ACTIONS
PLAN_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,63}", re.ASCII)


def _action_path(path):
    if not isinstance(path, str) or not path.startswith(PREFIX):
        return None
    parts = path[len(PREFIX):].split("/")
    if len(parts) == 3 and parts[0] == "plans" and PLAN_ID.fullmatch(parts[1]) and parts[2] in ACTIONS:
        return parts[1], parts[2]
    return None


def sensitive_path(path):
    return _action_path(path) is not None


def _authorize(handler, access):
    if access.mode != "local" or handler.headers.get_all("X-Dashboard-Request") != ["browser"]:
        raise Problem("交易终端只接受本机 Dashboard 浏览器会话", 403)
    identity = access.authorize(handler, None)
    if identity.principal.role != "owner":
        raise Problem("交易终端需要本机所有者会话", 403)
    return identity


def _scope(path, revision, intent):
    digest = sha256(dump(intent).encode("utf-8")).hexdigest()
    return f"{path}:{revision}:{digest}"


def _check_intent(action, intent):
    if type(intent) is not dict or "revision" in intent:
        raise Problem("确认内容不符合计划操作", 400)
    if action in GROUP_ACTIONS:
        if set(intent) != {"group"} or type(intent["group"]) is not str or not GROUP_ID.fullmatch(intent["group"]):
            raise Problem("需要当前订单组标识", 400)
    elif action != "modify" and intent:
        raise Problem("此操作仅接受计划版本", 400)


def issue_confirmation(handler, runtime, access, body):
    data = fields(body, ("path", "revision"), ("intent",))
    path = data["path"]
    action_path = _action_path(path)
    if runtime is None or action_path is None:
        raise Problem("本机交易终端未提供此操作", 404)
    identity = _authorize(handler, access)
    plan_id, action = action_path
    revision = integer(data["revision"])
    intent = data.get("intent", {})
    _check_intent(action, intent)
    current = runtime.detail(plan_id, reference=False)["plan"]
    if current["revision"] != revision:
        raise Problem("计划已修改，请刷新后再确认", 409)
    if action in GROUP_ACTIONS and (current.get("recovery", {}).get("group_id") != intent["group"] or
                                    action not in current["available_actions"]):
        raise Problem("订单组或可用操作已更新，请刷新", 409)
    return access.issue_confirmation(identity, _scope(path, revision, intent))


def dispatch(handler, runtime, target, *, access):
    path = target.path[len(PREFIX):]
    if target.query:
        raise Problem("交易终端接口只接受固定路径", 400)
    if handler.command == "GET" and path == "info":
        return {"enabled": runtime is not None and access.mode == "local",
                "mode": "SIMULATION" if runtime is not None else None, "live_enabled": False,
                "dashboard_version": DASHBOARD_VERSION}
    if runtime is None or access.mode != "local":
        raise Problem("本机交易终端未启用", 404)
    if handler.command == "GET" and path == "health":
        return runtime.health()

    posted = (load(body_bytes(handler, maximum=8192).decode("utf-8")) if handler.command == "POST" else None)
    identity = _authorize(handler, access)
    parts = path.split("/")
    if handler.command == "GET":
        if path == "state":
            return {**runtime.state(), "can_manage": True}
        if len(parts) == 2 and parts[0] == "plans" and PLAN_ID.fullmatch(parts[1]):
            return runtime.detail(parts[1])
        if (len(parts) == 3 and parts[0] == "plans" and PLAN_ID.fullmatch(parts[1])
                and parts[2] in {"public-depth", "exit-depth"}):
            return runtime.public_depth(parts[1], exit_quote=parts[2] == "exit-depth")
        if len(parts) == 2 and parts[0] == "opportunities":
            return runtime.prefill(unquote(parts[1], errors="strict"))
    elif handler.command == "POST":
        if path == "preview":
            return runtime.plans.preview_open(posted)
        if len(parts) == 3 and parts[0] == "positions" and PLAN_ID.fullmatch(parts[1]) and parts[2] == "preview":
            return runtime.plans.preview_close(parts[1], posted)
        if path == "plans":
            request_key = identifier(required_header(handler, "Idempotency-Key"))
            return {"id": runtime.plans.create_open(posted, request_key=request_key)}
        if len(parts) == 3 and parts[0] == "positions" and PLAN_ID.fullmatch(parts[1]) and parts[2] == "close":
            request_key = identifier(required_header(handler, "Idempotency-Key"))
            return {"id": runtime.plans.create_close(parts[1], posted, request_key=request_key)}
        if len(parts) == 3 and parts[0] == "positions" and PLAN_ID.fullmatch(parts[1]) and parts[2] == "spot-custody":
            request_key = identifier(required_header(handler, "Idempotency-Key"))
            return {"revision": runtime.plans.record_spot_custody(parts[1], posted, request_key=request_key)}
        action_path = _action_path(target.path)
        if action_path is not None:
            if type(posted) is not dict:
                raise Problem("需要明确的计划版本", 400)
            plan_id, action = action_path
            revision = integer(posted.get("revision"))
            intent = {key: value for key, value in posted.items() if key != "revision"}
            _check_intent(action, intent)
            access.require_confirmation(handler, identity, _scope(target.path, revision, intent))
            runtime.plans.action(plan_id, action, posted)
            return {"id": plan_id}
    raise Problem("交易终端无此操作", 404)
