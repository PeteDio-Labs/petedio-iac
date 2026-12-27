"""A node stops a Blender that does not end once the farm stops answering (PET-1383). Runs the role's copy."""
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "roles/render-node/files"))
import node  # noqa: E402

BOUND = 100  # polls: far past node's own limit, so an unbounded loop fails here and does not hang CI


class Card:
    base, lane, ollama = "http://f", "1660s", "http://o"
    seen = False

    def job(self):
        return {"id": "j", "key": "abc", "files": []}

    def hello(self):
        if self.seen:  # it answers once, then the farm is gone
            raise OSError("farm closed")
        self.seen = True

    def busy(self):
        return False


class Hung:
    killed = False

    def __init__(self, cmd, env=None):
        self.returncode = None

    def poll(self):
        return self.returncode

    def kill(self):
        type(self).killed = True
        self.returncode = -9

    def wait(self):
        return self.returncode


polls = []


def sleep(_):
    polls.append(1)
    if len(polls) > BOUND:
        sys.exit(f"FAIL: the node still waits on a hung Blender after {BOUND} polls")


with tempfile.TemporaryDirectory() as root, mock.patch.object(node.subprocess, "Popen", Hung), \
        mock.patch.object(node.anim_job, "check", lambda files: None), mock.patch.object(node.time, "sleep", sleep):
    result = node.step(Card(), Path(root) / "n", Path("blender"), "GPU-x")
if result != "failed" or not Hung.killed:
    sys.exit(f"FAIL: result={result} killed={Hung.killed}")
print(f"PASS: a hung Blender was killed after {len(polls)} polls with no farm")
