import re

UUID = re.compile(r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")
TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")


class ApiError(Exception):
    def __init__(self, status, message, code=None):
        super().__init__(message)
        self.status = status
        self.code = code


def require(condition, message="Проверьте данные запроса."):
    if not condition:
        raise ApiError(400, message)


def is_uuid(value):
    return isinstance(value, str) and UUID.fullmatch(value) is not None


def text_field(value, limit, allow_empty=False):
    return (isinstance(value, str) and (allow_empty or bool(value.strip())) and len(value) <= limit
            and not any(0xD800 <= ord(char) <= 0xDFFF for char in value))
