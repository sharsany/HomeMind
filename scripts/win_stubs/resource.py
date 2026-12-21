"""Minimal resource stub for Windows."""

RLIMIT_NOFILE = 7


def getrlimit(_):
    return (8192, 8192)


def setrlimit(*a):
    return None
