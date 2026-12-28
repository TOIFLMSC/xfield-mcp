import hashlib
import json
import math
import re


class Fault(Exception):
    def __init__(self, code, message="Операция остановлена.", next_action="Проверьте параметры и состояние задания."):
        super().__init__(code)
        self.code, self.message, self.next_action = code, message, next_action

    def result(self, *, mode="simulate", **fields):
        return dict(ok=False, state=self.code, mode=mode, account_access_verified=False,
                    code=self.code, message=self.message,
                    next_action=self.next_action, **fields)


def ok(state, *, mode="simulate", **fields):
    return dict(ok=True, state=state, mode=mode, account_access_verified=False, **fields)


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def segment(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", value) is not None


def bounded_json(value, *, chars, nodes=2048, depth=12):
    stack = [(value, 0)]
    while stack:
        item, level = stack.pop()
        nodes -= 1
        if nodes < 0 or level > depth:
            raise ValueError
        if isinstance(item, str):
            chars -= len(item)
        elif isinstance(item, dict):
            if len(item) * 2 > nodes:
                raise ValueError
            stack.extend((entry, level + 1) for pair in item.items() for entry in pair)
        elif isinstance(item, list):
            if len(item) > nodes:
                raise ValueError
            stack.extend((entry, level + 1) for entry in item)
        elif type(item) is int and item.bit_length() > 64:
            raise ValueError
        elif type(item) is float and not math.isfinite(item):
            raise ValueError
        if chars < 0:
            raise ValueError
