"""Sensitivity rules shared by WHS protocol results, expectations and logs."""

import re
from typing import Any

MASK = "***"
SECRET_NAME_PATTERN = r"password|passwd|secret|token|pin\b|pincode|pin_"
_SECRET_NAME = re.compile(SECRET_NAME_PATTERN, re.IGNORECASE)


def secret(name: str, password_control: bool = False) -> bool:
    return password_control or bool(_SECRET_NAME.search(name))


def masked(name: str, value: Any, password_control: bool = False) -> Any:
    return MASK if value and secret(name, password_control) else value
