"""Error types. Each maps to a stable code that clients can branch on."""


class PufferError(Exception):
    code = "ERROR"

    def __str__(self) -> str:
        return f"{self.code}: {super().__str__()}"


class Invalid(PufferError):
    code = "INVALID"


class NotFound(PufferError):
    code = "NOT_FOUND"


class Forbidden(PufferError):
    code = "FORBIDDEN"


class Conflict(PufferError):
    code = "CONFLICT"


class ScopeDenied(Forbidden):
    """The caller's key lacks a scope. Carries who and what, so the server can audit it."""

    def __init__(self, agent: str, scope: str, have: list[str]):
        super().__init__(f"this call needs the '{scope}' scope; you have: {', '.join(have)}")
        self.agent, self.scope = agent, scope
