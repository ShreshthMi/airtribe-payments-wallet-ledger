"""One error shape everywhere: {"code", "message", "request_id"}."""


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def not_found(what: str) -> ApiError:
    return ApiError(404, "NOT_FOUND", f"{what} not found")


def forbidden(msg: str = "You can only act on your own resources") -> ApiError:
    return ApiError(403, "FORBIDDEN", msg)


def insufficient_funds(account_id: int, balance: int, needed: int) -> ApiError:
    return ApiError(
        422,
        "INSUFFICIENT_FUNDS",
        f"Account {account_id} has {balance} paise, needs {needed} paise",
    )
