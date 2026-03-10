"""
Custom exceptions for fileproxy.

These allow users to distinguish fileproxy infrastructure errors
(server not running, timeout, etc.) from exceptions raised by the
proxied function itself.
"""


class FileProxyError(Exception):
    """Base exception for all fileproxy infrastructure errors.

    This is NOT raised for errors in the proxied function — those are
    re-raised as their original exception type. FileProxyError only
    covers problems with the file-based communication itself.
    """


class ServerNotRunningError(FileProxyError):
    """Raised when the server does not acknowledge a request within the timeout."""


class ServerStartupCleanupWarning(FileProxyError):
    """Warning-level: stale files detected during server startup."""
