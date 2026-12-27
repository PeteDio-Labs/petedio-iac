"""One card's side of the frame farm (farm.py). Plain Python, so it runs inside Blender too."""
import base64
import json
import urllib.request

FARM_GONE = 3  # render_anim.py exits with this when the farm fails, which is no fault of the job
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # the farm is one LAN address


class Client:
    def __init__(self, base: str, lane: str, ollama: str | None = None, opener=None, key: str = ""):
        self.key = key
        self.base, self.lane, self.ollama = base.rstrip("/"), lane, ollama.rstrip("/") if ollama else None
        self.opener = opener or _OPENER

    def call(self, method: str, path: str, data: bytes | None = None):
        with self.opener.open(urllib.request.Request(self.base + path, data=data, method=method), timeout=30) as r:
            return r.status, r.read()

    def job(self) -> dict | None:
        status, body = self.call("GET", "/job")
        return json.loads(body) if status == 200 else None

    def file(self, name: str) -> bytes:
        return self.call("GET", f"/file/{name}")[1]

    def hello(self) -> None:
        self.call("POST", f"/hello?lane={self.lane}", b"")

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
            with self.opener.open(self.ollama + "/api/ps", timeout=10) as r:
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
