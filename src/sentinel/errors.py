"""User-facing errors: the message must tell the user what to do next."""


class SentinelError(Exception):
    """An expected, instructive failure (bad config, no audit yet, DB unreachable...)."""


def describe_error(exc: Exception) -> str:
    """ASCII-safe one-line description of an exception."""
    return f"{type(exc).__name__}: {str(exc).encode('ascii', 'replace').decode()}"
