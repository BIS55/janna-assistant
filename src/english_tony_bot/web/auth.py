"""Telegram Mini App initData HMAC validation. Raw credentials are never logged."""

import hashlib
import hmac
import json
import re
import time
from urllib.parse import parse_qsl


class InvalidInitData(ValueError):
    pass


class ForbiddenUser(ValueError):
    pass


def validate_init_data(raw, token, allowed, max_age=3600, *, now=None):
    try:
        if not raw or len(raw) > 16384 or re.search(r"%(?![0-9a-fA-F]{2})", raw):
            raise InvalidInitData()
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=True, encoding="utf-8", errors="strict", max_num_fields=32)
        fields = dict(pairs)
        if len(fields) != len(pairs) or any(not key or "\n" in key or "\r" in key for key in fields):
            raise InvalidInitData()
        received_hash = fields.pop("hash", "")
        if not re.fullmatch(r"[0-9a-f]{64}", received_hash) or not token:
            raise InvalidInitData()
        # Telegram HMAC algorithm: secret = HMAC(WebAppData, bot_token).
        check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
        secret = hmac.new(b"WebAppData", token.encode("utf-8"), hashlib.sha256).digest()
        expected = hmac.new(secret, check_string.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, received_hash):
            raise InvalidInitData()
        auth_date = fields.get("auth_date", "")
        if not re.fullmatch(r"[0-9]{1,12}", auth_date):
            raise InvalidInitData()
        timestamp = int(auth_date)
        current = time.time() if now is None else now
        if timestamp > current + 60 or current - timestamp > max_age:
            raise InvalidInitData()
        user = json.loads(fields["user"])
        if not isinstance(user, dict) or type(user.get("id")) is not int or not 0 < user["id"] <= 2**63 - 1:
            raise InvalidInitData()
    except (ValueError, KeyError, UnicodeError, TypeError) as error:
        raise InvalidInitData() from None
    if str(user["id"]) not in allowed:
        raise ForbiddenUser()
    return user["id"]
