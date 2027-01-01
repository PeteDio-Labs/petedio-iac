"""One card's side of the frame farm (farm.py). Plain Python, so it runs inside Blender too."""
import base64
import functools
import http.client
import json
import urllib.request

FARM_GONE = 3  # render_anim.py exits with this when the farm fails, which is no fault of the job
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # the farm is one LAN address


def bound(source: str):
    """An opener whose connections leave from `source`. A host with a second route to the farm, such as a
    VPN, would otherwise arrive from an address the farm doesn't list."""
    class Bound(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(functools.partial(http.client.HTTPConnection, source_address=(source, 0)), req)

    return urllib.request.build_opener(urllib.request.ProxyHandler({}), Bound)


class Client:
    def __init__(self, base: str, lane: str, ollama: str | None = None, opener=None, key: str = "", source: str | None = None):
        self.key = key
        self.spare = False  # set on a card that renders only in render mode
        self.base, self.lane, self.ollama = base.rstrip("/"), lane, ollama.rstrip("/") if ollama else None
        self.opener = opener or (bound(source) if source else _OPENER)
        self.local = opener or _OPENER  # this card's Ollama, which no source address applies to

    def call(self, method: str, path: str, data: bytes | None = None):
        with self.opener.open(urllib.request.Request(self.base + path, data=data, method=method), timeout=30) as r:
            return r.status, r.read()

    def job(self) -> dict | None:
        status, body = self.call("GET", "/job")
        return json.loads(body) if status == 200 else None

    def file(self, name: str) -> bytes:
        return self.call("GET", f"/file/{name}")[1]

    def all_cards(self) -> bool:
        """True while render mode is on and Qwen has not borrowed this card back, so a spare card may take frames."""
        holds = json.loads(self.call("GET", "/holds")[1])
        return holds.get("all") is True and holds.get("lent") != self.lane

    def drop(self) -> None:
        self.call("POST", f"/drop?lane={self.lane}", b"")

    def hello(self) -> None:
        self.call("POST", f"/hello?lane={self.lane}{'&spare=1' if self.spare else ''}", b"")

    def needed(self, n: int) -> bool:
        return self.call("GET", f"/frame/{n}?key={self.key}")[0] == 204

    def claim(self, n: int) -> bool:
        return bool(json.loads(self.call("POST", f"/claim/{n}?lane={self.lane}&key={self.key}", b"")[1]).get("ok"))

    def put(self, n: int, data: bytes) -> None:
        self.call("PUT", f"/frame/{n}?lane={self.lane}&key={self.key}", data)

    def busy(self) -> bool:
        """True while a chat model sits on this card, or Ollama cannot say. An embedder stays beside a render.
        With no Ollama URL the caller checks the card some other way."""
        if not self.ollama:
            return False
        try:
            with self.local.open(self.ollama + "/api/ps", timeout=10) as r:
                models = json.loads(r.read())["models"]
            return any("embed" not in m["name"] for m in models)
        except (OSError, ValueError, KeyError, TypeError):
            return True


class Owner(Client):
    """The job's host, which connects out to the relay."""

    def open(self, files: dict[str, bytes]) -> None:
        body = {"files": {n: base64.b64encode(d).decode() for n, d in files.items()}}
        self.call("POST", f"/open?key={self.key}", json.dumps(body).encode())

    def status(self) -> dict:
        return json.loads(self.call("GET", f"/status?key={self.key}")[1])

    def jpeg(self, n: int) -> bytes:
        return self.call("GET", f"/jpeg/{n}?key={self.key}")[1]

    def release(self) -> None:
        self.call("POST", f"/release?lane={self.lane}&key={self.key}", b"")

    def close(self) -> None:
        self.call("POST", f"/close?key={self.key}", b"")
