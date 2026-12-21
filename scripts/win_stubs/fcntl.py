"""Minimal fcntl stub so Home Assistant's test harness imports on Windows."""

LOCK_EX = LOCK_NB = LOCK_SH = LOCK_UN = 0


def flock(*a, **k):
    return None


def lockf(*a, **k):
    return None


def fcntl(*a, **k):
    return 0
