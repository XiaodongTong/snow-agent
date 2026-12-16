from svc.clock import offset_seconds
from svc.gate import allow
from svc.parser import flag_enabled


def login(user: str) -> bool:
    if offset_seconds() != 0:
        return False
    if not flag_enabled("yes"):
        return False
    return allow(user)
