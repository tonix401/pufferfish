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
