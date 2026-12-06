"""Scoped local API identities and transaction-scoped idempotency."""
from dataclasses import dataclass
from hashlib import sha256
from hmac import compare_digest
import re

from .contracts import Problem, dump, identifier, load

TOKEN = re.compile(r"[A-Za-z0-9_-]{32,256}", re.ASCII)


@dataclass(frozen=True)
class Principal:
    id: str
    role: str
    allowed: frozenset = frozenset()


class Auth:
    def __init__(self, entries):
        self._entries = {}
        actors = set()
        for token, who in entries:
            if not isinstance(token, str) or not TOKEN.fullmatch(token) or token in self._entries:
                raise ValueError("角色令牌至少需 32 个 URL 安全字符且互不重复")
            identifier(who.id)
            if who.id in actors:
                raise ValueError("身份 ID 必须唯一")
            actors.add(who.id)
            self._entries[token] = who

    def authenticate(self, headers):
        values = headers.get_all("Authorization") or []
        if len(values) != 1 or not values[0].startswith("Bearer "):
            raise Problem("请提供当前身份的访问令牌", 401)
        token = values[0][7:]
        if not TOKEN.fullmatch(token):
            raise Problem("访问令牌无效", 401)
        principal = next((who for key, who in self._entries.items() if compare_digest(token, key)), None)
        if principal is None:
            raise Problem("访问令牌无效", 401)
        return principal


def idempotent(db, who, key, request, action):
    identifier(key)
    digest = sha256(dump(request).encode("utf-8")).hexdigest()
    old = db.execute("SELECT request_hash,reply FROM idempotency WHERE actor=? AND key=?", (who.id, key)).fetchone()
    if old:
        if old["request_hash"] != digest:
            raise Problem("幂等键已用于不同请求", 409)
        return load(old["reply"])
    result = action()
    db.execute("INSERT INTO idempotency VALUES (?,?,?,?)", (who.id, key, digest, dump(result)))
    return result
