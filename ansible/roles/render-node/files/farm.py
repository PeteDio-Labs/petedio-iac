"""Share one animation job's frames between GPUs (PET-1383): the relay the cards meet at.

It runs on a lab host, so the job's host opens no inbound port: the worker sends the job here, its own card
claims frames like any other, and it fetches the frames the others send. Nothing here carries a credential:
only the owner's address may open or close a job, only listed addresses may read it or send a frame, and
anyone may read `/holds`, which names lanes and nothing else; the gateway and the listed addresses also get the
held job's id and frame counts there.

    python3 farm.py --root /var/lib/render-node/relay --owner 192.168.50.182 --allow 192.168.50.246,192.168.50.252

    GET  /holds                  {"holds": [lane, ...]}: the cards in use. Thalamus reads it and moves Qwen off them.
                                 For the gateway and listed addresses it adds "job": {"id", "done", "total", "secondsLeft"}, or null.
                                 While a test is on, it adds "away": [lane]: Thalamus moves live calls off that
                                 card and leaves its models loaded (PET-1382).
    GET  /job                    {"id", "key", "files"}: 404 when there is no job or it is complete.
    GET  /file/<name>            one job file.
    POST /hello?lane=L           the card is still here.
    GET  /frame/<n>?key=K        204 when the frame still needs a render, 200 when it is done.
    POST /claim/<n>?lane=L&key=K {"ok": true} when this card renders frame n. 409 for another job's key.
    PUT  /frame/<n>?lane=L&key=K the rendered JPEG.

The owner alone:

    POST /open?key=K             {"files": {name: base64}}: hold this job. The same key keeps its frames.
    GET  /status?key=K           {"done": [n, ...], "count": {lane: frames}}: 404 when the job is not held.
    GET  /jpeg/<n>?key=K         a finished frame.
    POST /release?lane=L&key=K   give the card's claimed frame back.
    POST /close?key=K            drop the job. A job whose owner is quiet for two minutes is dropped too.
    POST /away?minutes=N         a test is on for up to N minutes (1 to 60). Send it again to stay away.
    POST /back                   the test is over.

The gateway alone (`--gateway`):

    POST /all?minutes=N          render mode is on for N minutes (0 to 5, 0 ends it): a spare card may render
                                 too, and /holds says "all": true. The gateway renews it while the mode is on.
                                 0 answers 409 until the spare card drops, so no Qwen call loads beside Blender.
    POST /all?minutes=N&lend=L   the same, and the spare card L goes back to Qwen: /holds says "lent": L.
"""
import argparse
import base64
import json
import re
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

try:
    from . import anim_job  # noqa: E402
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import anim_job  # noqa: E402

LANE = re.compile(r"[a-z0-9][a-z0-9-]{0,23}")
SEEN_S = 45          # a card that has not checked in for this long no longer holds its lane
# A spare card is held for Qwen's sake until it drops. This outlasts node.py's LOST wait and three slow calls, so
# Blender is dead before the relay forgets a card that never said so.
SPARE_HELD_S = 180
CLAIM_S = 600        # a claimed frame with no result goes back after this long
OWNER_S = 120        # a job whose owner has not asked for this long is dropped, so no card stays held
MAX_FRAME = 20 << 20
MAX_OPEN = 200 << 20  # one job's files as base64 in JSON
MAX_AWAY_MIN = 60     # a test that stops renewing gives the card back after at most this long
AWAY_LANE = "laptop"  # the owner's card, and the only one it can take out of the chat lanes


class Farm:
    def __init__(self, job_id: str, key: str, files: dict[str, bytes], total: int, frames_dir: Path, clock=time.monotonic):
        self.job_id, self.key, self.files, self.total, self.dir, self.clock = job_id, key, files, total, frames_dir, clock
        self.dir.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.claims: dict[int, tuple[str, float]] = {}
        self.seen: dict[str, float] = {}
        self.count: dict[str, int] = {}
        # Frames a restarted relay finds on disk took no time here, so the rate leaves them out.
        self.opened, self.had = clock(), self.finished()

    def current(self) -> "Farm":
        return self

    def path(self, n: int) -> Path:
        return self.dir / f"{n:04d}.jpg"

    def done(self, n: int) -> bool:
        return self.path(n).exists()

    def finished(self) -> int:
        return sum(self.done(n) for n in range(self.total))

    def progress(self) -> dict:
        """What anyone may read about the job: its id, frames done and total, and the seconds left once a frame has arrived."""
        done = self.finished()
        out = {"id": self.job_id, "done": done, "total": self.total}
        if self.had < done:
            out["secondsLeft"] = round((self.clock() - self.opened) * (self.total - done) / (done - self.had))
        return out

    def complete(self) -> bool:
        return all(self.done(n) for n in range(self.total))

    def hello(self, lane: str) -> None:
        with self.lock:
            self.seen[lane] = self.clock()

    def leave(self, lane: str) -> None:
        with self.lock:
            self.seen.pop(lane, None)
            self.claims = {n: c for n, c in self.claims.items() if c[0] != lane}

    def holds(self) -> list[str]:
        if self.complete():
            return []
        with self.lock:
            return sorted(lane for lane, at in self.seen.items() if self.clock() - at < SEEN_S)

    def release(self, lane: str) -> None:
        """Give the card's claimed frame back while it still holds its lane."""
        with self.lock:
            self.claims = {n: c for n, c in self.claims.items() if c[0] != lane}

    def claim(self, n: int, lane: str) -> bool:
        with self.lock:
            self.seen[lane] = self.clock()
            if not 0 <= n < self.total or self.done(n):
                return False
            held = self.claims.get(n)
            if held and held[0] != lane and self.clock() - held[1] < CLAIM_S:
                return False
            self.claims[n] = (lane, self.clock())
            return True

    def put(self, n: int, lane: str, data: bytes) -> bool:
        """Keep one frame. Only a whole JPEG for a frame of this job is kept."""
        if not 0 <= n < self.total or len(data) > MAX_FRAME or not (data[:2] == b"\xff\xd8" and data[-2:] == b"\xff\xd9"):
            return False
        with self.lock:
            part = self.dir / f"{n:04d}.part"
            part.write_bytes(data)
            part.replace(self.path(n))
            self.claims.pop(n, None)
            self.count[lane] = self.count.get(lane, 0) + 1
        return True


class Relay:
    """Holds at most one job, which its owner opens, keeps alive by asking, and closes."""

    def __init__(self, root: Path, owner: str, clock=time.monotonic, gateway: str = ""):
        self.root, self.owner, self.clock, self.gateway = root, owner, clock, gateway
        self.all_until = 0.0
        self.lent = ""  # the spare card the gateway has taken back for now
        self.cards: dict[str, float] = {}  # each card's last check-in, whatever job it was for
        self.spares: set[str] = set()  # spare cards that checked in and have not dropped, kept on disk
        self.farm: Farm | None = None
        self.heard = 0.0
        self.away_until = 0.0
        self.lock = threading.Lock()
        # Blender outlives a restart of this relay, so a spare card it was holding is held again from now.
        self.held_file = root / "spares.json"
        try:
            self.spares = {str(c) for c in json.loads(self.held_file.read_text())}
        except FileNotFoundError:
            pass
        self.cards = {c: clock() for c in self.spares}

    def hold_spare(self, lane: str, held: bool) -> None:
        """Note a spare card on disk, or forget it. A write that fails raises, so the card gets no answer and stays off."""
        with self.lock:
            spares = self.spares | {lane} if held else self.spares - {lane}
            if spares == self.spares:
                return
            self.root.mkdir(parents=True, exist_ok=True)
            part = self.held_file.with_suffix(".part")
            part.write_text(json.dumps(sorted(spares)))
            part.replace(self.held_file)
            self.spares = spares

    def spare_held(self, lane: str) -> bool:
        """True while a spare card may still run Blender: it checked in and has not dropped."""
        return self.clock() - self.cards.get(lane, -SPARE_HELD_S) < SPARE_HELD_S

    def all_cards(self) -> bool:
        return self.clock() < self.all_until

    def away(self) -> bool:
        return self.clock() < self.away_until

    def current(self) -> Farm | None:
        with self.lock:
            if self.farm and self.clock() - self.heard > OWNER_S:
                self.farm = None
            return self.farm

    def touch(self) -> None:
        self.heard = self.clock()

    def open(self, key: str, files: dict[str, bytes]) -> None:
        """Raise ValueError for a job that `anim_job.check` refuses."""
        anim_job.need(anim_job.JOB_ID.fullmatch(key) is not None, "bad key")
        job = anim_job.check(files)
        with self.lock:
            self.touch()
            if self.farm and self.farm.key == key:
                return
            self.root.mkdir(parents=True, exist_ok=True)
            for old in self.root.iterdir():
                if old.name != key:
                    shutil.rmtree(old, ignore_errors=True)  # one job at a time: the last one's frames go
            self.farm = Farm(job["job"]["id"], key, files, len(job["anim"]["frames"]), self.root / key, self.clock)

    def close(self, key: str) -> None:
        with self.lock:
            if self.farm and self.farm.key == key:
                self.farm = None


def serve(pool: "Farm | Relay", port: int, allow: set[str], host: str = "0.0.0.0") -> ThreadingHTTPServer:
    """Start a farm or a relay on its own thread. Call `.shutdown()` and `.server_close()` to stop it."""
    relay = pool if isinstance(pool, Relay) else None
    if relay:
        allow = allow | {relay.owner}

    class Handler(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, *args):
            pass

        def reply(self, code: int, body: bytes = b"", kind: str = "application/json"):
            self.send_response(code)
            self.send_header("content-type", kind)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def body(self, limit: int) -> bytes | None:
            size = self.headers.get("content-length") or ""
            if not size.isdigit() or not 0 < int(size) <= limit:
                return None
            return self.rfile.read(int(size))

        def owner_route(self, head: str, frame: int | None, key: str, lane: str):
            """The job's host: open it, watch it, fetch its frames, close it."""
            if self.command == "POST" and head == "open":
                data = self.body(MAX_OPEN)
                if data is None:
                    return self.reply(413)
                try:
                    files = {str(n): base64.b64decode(v, validate=True) for n, v in json.loads(data)["files"].items()}
                    relay.open(key, files)
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    return self.reply(400)
                return self.reply(200, b"{}")
            if self.command == "POST" and head == "back":
                relay.away_until = 0.0
                return self.reply(200, b"{}")
            if self.command == "POST" and head == "close":
                relay.close(key)
                return self.reply(200, b"{}")
            farm = relay.current()
            if not farm or farm.key != key:
                return self.reply(404)
            relay.touch()
            if self.command == "GET" and head == "status":
                done = [n for n in range(farm.total) if farm.done(n)]
                return self.reply(200, json.dumps({"done": done, "count": dict(farm.count)}).encode())
            if self.command == "GET" and head == "jpeg" and frame is not None and frame < farm.total and farm.done(frame):
                return self.reply(200, farm.path(frame).read_bytes(), "image/jpeg")
            if self.command == "POST" and head == "release" and lane:
                farm.release(lane)
                return self.reply(200, b"{}")
            return self.reply(404)

        def away_route(self, query: dict):
            minutes = (query.get("minutes") or [""])[0]
            if not re.fullmatch(r"\d{1,2}", minutes) or not 1 <= int(minutes) <= MAX_AWAY_MIN:
                return self.reply(400)
            relay.away_until = relay.clock() + int(minutes) * 60
            return self.reply(200, b"{}")

        def route(self):
            url = urlsplit(self.path)
            farm = pool.current()
            if self.command == "GET" and url.path == "/holds":
                holds: dict = {"holds": farm.holds() if farm else []}
                if relay and relay.away():
                    holds["away"] = [AWAY_LANE]
                if relay and relay.all_cards():
                    holds["all"] = True
                    if relay.lent:
                        holds["lent"] = relay.lent
                        # A lent card is free only when it says so, even after its job closed or changed.
                        if relay.spare_held(relay.lent) and relay.lent not in holds["holds"]:
                            holds["holds"].append(relay.lent)
                if relay and farm and holds["holds"]:  # changes with each frame that arrives, so the gateway sees a stall
                    holds["progress"] = f"{farm.key}:{sum(farm.count.values())}"
                # The job is for the gateway and the addresses that may read it. Null is "no job", so a reader can tell
                # it from a relay that does not say.
                if relay and self.client_address[0] in allow | {relay.gateway}:
                    holds["job"] = farm.progress() if farm else None
                return self.reply(200, json.dumps(holds).encode())
            if relay and self.command == "POST" and url.path == "/all":
                if self.client_address[0] != relay.gateway:
                    return self.reply(403)
                minutes = (parse_qs(url.query).get("minutes") or [""])[0]
                if not re.fullmatch(r"[0-5]", minutes):
                    return self.reply(400)
                lend = (parse_qs(url.query).get("lend") or [""])[0]
                if lend and not LANE.fullmatch(lend):
                    return self.reply(400)
                relay.lent = lend
                relay.all_until = relay.clock() + int(minutes) * 60
                busy = not int(minutes) and any(relay.spare_held(c) for c in list(relay.spares))
                return self.reply(409 if busy else 200, b"{}")
            if self.client_address[0] not in allow:
                return self.reply(403)
            _, head, *rest = url.path.split("/", 2)
            arg = rest[0] if rest else ""
            query = parse_qs(url.query)
            lane = (query.get("lane") or [""])[0]
            lane = lane if LANE.fullmatch(lane) else ""
            if relay and lane and self.command == "POST":
                if head == "hello" and query.get("spare") == ["1"]:
                    if not relay.all_cards() or relay.lent == lane:  # the mode ended since this card asked
                        return self.reply(409)
                    relay.hold_spare(lane, True)
                if head in ("hello", "claim"):
                    relay.cards[lane] = relay.clock()
                elif head == "drop":  # Blender has stopped on this card, whatever became of its job
                    relay.cards.pop(lane, None)
                    relay.hold_spare(lane, False)
                    if farm:
                        farm.leave(lane)
                    return self.reply(200, b"{}")
            key = (query.get("key") or [""])[0]
            frame = int(arg) if re.fullmatch(r"\d{1,6}", arg) else None
            if head in ("open", "close", "status", "jpeg", "release", "away", "back"):
                if not relay or self.client_address[0] != relay.owner:
                    return self.reply(403)
                if head == "away" and self.command == "POST":
                    return self.away_route(query)
                return self.owner_route(head, frame, key, lane)
            if not farm:
                return self.reply(404)
            # A card still on an earlier job must not take or send this one's frames.
            if head in ("frame", "claim") and key != farm.key:
                return self.reply(409)
            if self.command == "GET" and head == "job" and not farm.complete():
                return self.reply(200, json.dumps({"id": farm.job_id, "key": farm.key, "files": sorted(farm.files)}).encode())
            if self.command == "GET" and head == "file" and arg in farm.files:
                return self.reply(200, farm.files[arg], "application/octet-stream")
            if self.command == "GET" and head == "frame" and frame is not None:
                return self.reply(200 if farm.done(frame) else 204)
            if self.command == "POST" and head == "hello" and lane:
                farm.hello(lane)
                return self.reply(200, b"{}")
            if self.command == "POST" and head == "claim" and frame is not None and lane:
                return self.reply(200, json.dumps({"ok": farm.claim(frame, lane)}).encode())
            if self.command == "PUT" and head == "frame" and frame is not None and lane:
                data = self.body(MAX_FRAME)
                if data is None:
                    return self.reply(413)
                return self.reply(200 if farm.put(frame, lane, data) else 400)
            return self.reply(404)

        do_GET = do_POST = do_PUT = route

    server = ThreadingHTTPServer((host, port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="farm")
    ap.add_argument("--root", type=Path, required=True, help="where the held job's frames go")
    ap.add_argument("--owner", required=True, help="the one address that may open and close a job")
    ap.add_argument("--allow", default="", help="the addresses of the other cards' hosts, comma-separated")
    ap.add_argument("--gateway", default="", help="the one address that may turn render mode on, so a spare card joins")
    ap.add_argument("--port", type=int, default=8530)
    a = ap.parse_args(argv)
    allow = {x.strip() for x in a.allow.split(",") if x.strip()}
    serve(Relay(a.root, a.owner, gateway=a.gateway), a.port, allow)
    print(f"farm: listening on {a.port}; owner {a.owner}; {len(allow)} card host(s)", flush=True)
    threading.Event().wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
