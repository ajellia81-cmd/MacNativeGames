"""Network-free fixtures for private input and output boundaries on macOS."""
import hashlib
import io
import os
from pathlib import Path
import tempfile


class PrivateStore:
    def __init__(self):
        self.received = {}

    def read(self, credential, denied):
        if credential != "fixture-input-read" or denied:
            raise PermissionError
        return b"fixture input"

    def deliver(self, credential, destination, data, denied):
        if credential != "fixture-output-write" or destination != "fixture-private" or denied:
            raise PermissionError
        self.received[destination] = data


def route(store, work, *, read_denied=False, damaged=False, delivery_denied=False, destination="fixture-private"):
    log = io.StringIO()
    result = False
    try:
        with tempfile.TemporaryDirectory(dir=work) as temp:
            try:
                data = store.read("fixture-input-read", read_denied)
            except PermissionError:
                log.write("input denied")
                return result, log.getvalue()
            path = Path(temp) / "staged"
            path.write_bytes(data + b"corruption" if damaged else data)
            if hashlib.sha256(path.read_bytes()).digest() != hashlib.sha256(b"fixture input").digest():
                log.write("input integrity failed")
                return result, log.getvalue()
            output = Path(temp) / "result"
            output.write_bytes(b"fixture private result")
            try:
                store.deliver("fixture-output-write", destination, output.read_bytes(), delivery_denied)
            except PermissionError:
                log.write("private delivery denied")
                return result, log.getvalue()
            result = True
            log.write("private delivery accepted")
    finally:
        assert not tuple(Path(work).iterdir())
    return result, log.getvalue()


def main():
    scenarios = [
        ({}, True, "private delivery accepted"),
        ({"read_denied": True}, False, "input denied"),
        ({"damaged": True}, False, "input integrity failed"),
        ({"destination": "fixture-public"}, False, "private delivery denied"),
        ({"delivery_denied": True}, False, "private delivery denied"),
    ]
    for kwargs, expected, message in scenarios:
        with tempfile.TemporaryDirectory(dir=os.environ.get("RUNNER_TEMP")) as work:
            store = PrivateStore()
            assert route(store, work, **kwargs) == (expected, message)
            assert set(store.received) == ({"fixture-private"} if expected else set())
            print(message + "; workspace cleaned")
    store = PrivateStore()
    for call in (lambda: store.read("fixture-output-write", False),
                 lambda: store.deliver("fixture-input-read", "fixture-private", b"x", False)):
        try:
            call()
        except PermissionError:
            continue
        raise AssertionError("Input and output roles must be separate")
    print("Cross-role requests denied")


if __name__ == "__main__":
    main()
