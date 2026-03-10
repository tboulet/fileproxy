"""
fileproxy — File-based RPC for network-isolated compute nodes.

Usage:

    Server side (login node with internet):

        import fileproxy

        def my_func(*args, **kwargs):
            ...  # does something that requires internet

        if __name__ == "__main__":
            fileproxy.run_server({"my_func": my_func})

    Client side (compute node without internet):

        import fileproxy

        my_func = fileproxy.proxy("my_func")
        result = my_func(*args, **kwargs)
"""

from fileproxy.server import FileProxyServer, run_server
from fileproxy.client import proxy
from fileproxy.status import status
from fileproxy.exceptions import FileProxyError, ServerNotRunningError

__all__ = [
    "FileProxyServer",
    "run_server",
    "proxy",
    "status",
    "FileProxyError",
    "ServerNotRunningError",
]
