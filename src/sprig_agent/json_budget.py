"""Count compact or indented UTF-8 JSON without a complete encoded allocation."""

import json

STRING_BLOCK = 4096
MAX_CACHED_KEYS = 128
MAX_KEY_CHARS = 64
JSON_OPTIONS = {"ensure_ascii": False, "separators": (",", ":")}
_encode_atom = json.JSONEncoder(**JSON_OPTIONS).encode


class JsonBudgetExceeded(ValueError):
    """The serialized JSON cannot fit the caller's byte budget."""


def _count_string(value, add):
    if len(value) <= STRING_BLOCK:
        add(len(_encode_atom(value).encode("utf-8")))
        return
    add(2)  # Opening and closing quotes. Remove the two quotes from each block.
    for start in range(0, len(value), STRING_BLOCK):
        add(len(_encode_atom(value[start:start + STRING_BLOCK]).encode("utf-8")) - 2)


def _key_text(key):
    if isinstance(key, str):
        return key
    if key is None or isinstance(key, (bool, int, float)):
        return _encode_atom(key)
    raise TypeError("JSON object keys must be strings or JSON scalars")


def _count(value, add, keys, indent, depth):
    # Charge each token directly, without passing it back through every
    # enclosing array and object. Check the budget before visiting siblings.
    if isinstance(value, str):
        _count_string(value, add)
        return
    if not isinstance(value, (list, tuple, dict)):
        # Let the reference encoder validate scalar types and format numbers.
        add(len(_encode_atom(value).encode("utf-8")))
        return
    add(2)
    if not value:
        return
    padding = 0 if indent is None else 1 + indent * (depth + 1)
    if isinstance(value, dict):
        colon = 1 if indent is None else 2
        for index, (key, item) in enumerate(value.items()):
            key = _key_text(key)
            extra = padding + (index > 0)
            if type(key) is str and len(key) <= MAX_KEY_CHARS:
                size = keys.get(key)
                if size is None:
                    size = len(_encode_atom(key).encode("utf-8"))
                    if len(keys) < MAX_CACHED_KEYS:
                        keys[key] = size
                add(extra + size + colon)
            else:
                add(extra)
                _count_string(key, add)
                add(colon)
            _count(item, add, keys, indent, depth + 1)
    else:
        for index, item in enumerate(value):
            if padding or index:
                add(padding + (index > 0))
            _count(item, add, keys, indent, depth + 1)
    if indent is not None:
        add(1 + indent * depth)


def encoded_size(value, *, max_bytes=None, check_cancelled=None, indent=None):
    # None uses JSON_OPTIONS; an integer matches json.dumps(ensure_ascii=False,
    # indent=indent) with the standard indented separators, including indent=0.
    if indent is not None and (type(indent) is not int or indent < 0):
        raise ValueError("JSON indentation must be a nonnegative integer or None")
    if max_bytes is not None and (type(max_bytes) is not int or max_bytes < 0):
        raise ValueError("JSON byte budget must be a nonnegative integer")
    if check_cancelled is not None:
        check_cancelled()
    total = 0

    def add(amount):
        nonlocal total
        if check_cancelled is not None:
            check_cancelled()
        total += amount
        if max_bytes is not None and total > max_bytes:
            raise JsonBudgetExceeded("context byte budget exceeded; request was not sent")

    # Only short keys repeat predictably across schemas and transcript rows.
    # The bounded dictionary belongs to this call. Never retain chat data.
    _count(value, add, {}, indent, 0)
    return total
