from pkg.leaf import apply_rate

DEFAULT_RATE = 0


def charge(cents: int) -> int:
    if cents < 0:
        return DEFAULT_RATE
    return apply_rate(cents)
