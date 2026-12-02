"""Commands the process tests run under the supervisor (standard library only)::

    python process_child.py connect PORT      connect to 127.0.0.1:PORT; exit 7 when refused
    python process_child.py environment       print the environment as JSON
    python process_child.py descriptor N      print whether descriptor N is open

``connect`` only ever addresses the loopback listener owned by the test that started it.
"""

import json
import os
import socket
import sys


def main(argv: list[str]) -> int:
    command, *values = argv
    if command == "connect":
        try:
            with socket.create_connection(("127.0.0.1", int(values[0])), timeout=3) as connection:
                connection.sendall(b"hello")
        except OSError as exc:
            print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
            return 7
        print("connected")
    elif command == "environment":
        print(json.dumps(dict(os.environ)))
    elif command == "descriptor":
        try:
            os.fstat(int(values[0]))
            print("open")
        except OSError:
            print("closed")
    else:
        return 64
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
