"""Start with -S so the audit hook precedes site packages and the test suite."""
import sys


def deny_network(event, _args):
    if event.startswith("socket."):
        raise PermissionError("Offline acceptance forbids Python DNS and sockets")


sys.addaudithook(deny_network)

import runpy
import site
import socket

for probe in (lambda: socket.getaddrinfo("localhost", 80), lambda: socket.socket(socket.AF_INET),
              lambda: socket.socket(socket.AF_INET6)):
    try:
        probe()
    except PermissionError:
        continue
    raise AssertionError("Offline guard failed its negative control")

site.main()  # Load the installed virtual environment only after the guard is active.

if __name__ == "__main__":
    if len(sys.argv) == 1:
        import unittest

        unittest.main(module=None, argv=[sys.argv[0], "discover", "-s", "tests", "-v"])
    else:
        del sys.argv[0]
        if sys.argv[0] == "-m":
            del sys.argv[0]
            runpy.run_module(sys.argv[0], run_name="__main__", alter_sys=True)
        else:
            runpy.run_path(sys.argv[0], run_name="__main__")
