"""Anonymous possession tokens; no HTTP dependencies or IP identity binding."""
import hashlib
import hmac
import re
import secrets
from threading import Lock
from src.crud.session_owners import get_secret, bind_owner


class SessionAuth:
    def __init__(self, data_root, secret=None, enabled=True):
        self.root, self.enabled = data_root, enabled
        self.path = data_root / "session_auth" / "owners.sqlite3"
        self._secret = secret
        self._lock = Lock()

    def _key(self):
        with self._lock:
            if self._secret is None:
                self._secret = get_secret(self.path, secrets.token_hex(32))
            return self._secret.encode("utf-8")

    def sign(self, owner):
        signature = hmac.new(self._key(), owner.encode("ascii"), hashlib.sha256).hexdigest()
        return owner + "." + signature

    def verify(self, token):
        if not token or not re.fullmatch(r"[0-9a-f]{64}\.[0-9a-f]{64}", token):
            return None
        owner = token.split(".", 1)[0]
        return owner if hmac.compare_digest(token, self.sign(owner)) else None

    def authorize(self, session, tokens):
        if not self.enabled:
            return None
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", session):
            raise ValueError("Invalid session identifier")
        candidates = [owner for token in tokens if (owner := self.verify(token))]
        owner = candidates[0] if candidates else secrets.token_hex(32)
        owner = bind_owner(self.path, session, candidates, owner,
                           self.root / "chat_history" / "robot_internal_v1" / session)
        if owner is None:
            raise PermissionError("会话归属校验失败，请使用原客户端凭证或新建会话")
        return self.sign(owner)
