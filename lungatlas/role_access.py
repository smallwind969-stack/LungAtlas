"""Per-role generation checks. This demo has no identity provider or credentials."""
import secrets
import threading
import time


class Policy:
    """A process-local substitute for per-seat policy files."""

    def __init__(self):
        self._epochs = {role: secrets.token_hex(16) for role in ("doctor", "engineer", "admin")}
        self._lock = threading.RLock()

    def epoch(self, role):
        with self._lock:
            return self._epochs[role]

    def set_enabled(self, role, enabled):
        """Call only after administrator authorization, never from an untrusted payload."""
        with self._lock:
            if role not in self._epochs or type(enabled) is not bool:
                raise ValueError("Invalid policy change")
            self._epochs[role] = secrets.token_hex(16) if enabled else None


class Gate:
    def __init__(self, role, policy, *, clock=time.monotonic):
        self.role = role
        self.policy = policy
        self.clock = clock
        self.cookie = "la_" + role
        self.sessions = {}
        self.lock = threading.RLock()

    def issue(self, *, ttl=600):
        """Trusted host hook following authentication. There is no public login route."""
        with self.lock:
            epoch = self.policy.epoch(self.role)
            if not epoch:
                raise PermissionError("岗位已停用")
            now = self.clock()
            for key, (expires, generation) in list(self.sessions.items()):
                if generation != epoch or expires <= now:
                    self.sessions.pop(key, None)
            token = secrets.token_urlsafe(32)
            self.sessions[token] = (now + ttl, epoch)
            return token

    def valid(self, token):
        with self.lock:
            entry = self.sessions.get(token)
            return bool(entry and entry[0] > self.clock()
                        and entry[1] == self.policy.epoch(self.role))

    def logout(self, token):
        with self.lock:
            self.sessions.pop(token, None)

    def install(self, app):
        """FastAPI role middleware for a dedicated application using buffered replies.

        The host supplies ingress controls, origin checks, and session cookies.
        Do not mount the internal model adapter on a browser-facing app.
        """
        from fastapi import Response

        @app.middleware("http")
        async def roles(request, call_next):
            token = request.cookies.get(self.cookie, "")
            request.state.role_token = token
            if not self.valid(token):
                return Response(status_code=401)
            if request.url.path == "/session/check" and request.method == "GET":
                return Response(status_code=204)
            response = await call_next(request)
            # Re-enabling a role creates a fresh generation. An old call must
            # still be rejected even when the role is currently enabled.
            if not self.valid(token):
                return Response(status_code=403)
            response.headers["Cache-Control"] = "no-store"
            return response

        return self
