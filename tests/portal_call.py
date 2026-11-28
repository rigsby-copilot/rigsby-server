"""HTTP calls to a portal, as its own page makes them (same as client/tests/test_portal.py's helper)."""

import json
import urllib.error
import urllib.request


def call(server, method, path, body=None, origin="same"):
    headers = {"Host": f"localhost:{server.port}"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    if origin == "same":
        headers["Origin"] = f"http://localhost:{server.port}"
    elif origin:
        headers["Origin"] = origin
    req = urllib.request.Request(f"http://127.0.0.1:{server.port}{path}", method=method, headers=headers,
                                 data=None if body is None else json.dumps(body).encode())
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()
