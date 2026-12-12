"""One error shape everywhere: {"code", "message", "request_id"}."""

# Errors that describe a passing condition, not an answer to the request. They are
# never saved under an Idempotency-Key, so a retry with the same key runs again.
RETRYABLE_CODES = {"JOB_ALREADY_RUNNING", "SERVICE_BUSY", "IDEMPOTENCY_IN_PROGRESS"}


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str, retryable: bool | None = None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.retryable = (status >= 500 or code in RETRYABLE_CODES) if retryable is None else retryable


def not_found(what: str) -> ApiError:
    return ApiError(404, "NOT_FOUND", f"{what} not found")


def forbidden(msg: str = "You can only act on your own resources") -> ApiError:
    return ApiError(403, "FORBIDDEN", msg)


def service_busy() -> ApiError:
    return ApiError(503, "SERVICE_BUSY", "The service is busy; retry shortly with the same Idempotency-Key")


def insufficient_funds(account_id: int, balance: int, needed: int) -> ApiError:
    return ApiError(
        422,
        "INSUFFICIENT_FUNDS",
        f"Account {account_id} has {balance} paise, needs {needed} paise",
    )
