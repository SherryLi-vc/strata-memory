"""Python-process network denial. This does not attest native-library networking."""

import json
import os
import socket


def install():
    def deny(event):
        def blocked(*args, **kwargs):
            with open(os.environ["E03_NETWORK_EVENTS"], "a", encoding="utf-8") as stream:
                stream.write(json.dumps({"event": event, "pid": os.getpid()}) + "\n")
            raise OSError("E03_NETWORK_BLOCKED")

        return blocked

    for name in ("connect", "connect_ex", "sendto"):
        setattr(socket.socket, name, deny(name))
    socket.getaddrinfo = deny("getaddrinfo")
    os.environ["E03_GUARD_ACTIVE"] = "1"
