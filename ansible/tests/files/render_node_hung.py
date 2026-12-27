"""A node stops a hung Blender when its job ends, is replaced or stalls (PET-1383). Runs the role's copy."""
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "roles/render-node/files"))
import node  # noqa: E402

HERE = {"id": "j", "key": "abc", "files": []}
BOUND = 3600  # fake seconds: far past node's own limits, so an unbounded wait fails here and does not hang CI


def case(name, later, root):
    """The farm answers once with this job, then `later` for good, while Blender never ends."""
    answers, hellos, clock = [HERE], [], [0]

    class Card:
        base, lane, ollama = "http://f", "1660s", "http://o"

        def job(self):
            answer = answers.pop(0) if answers else later
            if isinstance(answer, Exception):
                raise answer
            return answer

        def hello(self):
            hellos.append(1)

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

    def sleep(seconds):
        clock[0] += seconds
        if clock[0] > BOUND:
            sys.exit(f"FAIL: {name}: the node still waits on a hung Blender after {BOUND} s")

    with mock.patch.object(node.subprocess, "Popen", Hung), mock.patch.object(node.anim_job, "check", lambda files: None), \
            mock.patch.object(node.time, "sleep", sleep), mock.patch.object(node.time, "monotonic", lambda: clock[0]):
        result = node.step(Card(), Path(root) / name, Path("blender"), "GPU-x")
    if result != "failed" or not Hung.killed:
        sys.exit(f"FAIL: {name}: result={result} killed={Hung.killed}")
    if name != "same" and len(hellos) != 1:
        sys.exit(f"FAIL: {name}: {len(hellos)} check-ins, so the card stayed held after the job was over")
    print(f"PASS: {name}: a hung Blender was killed after {clock[0]} s")


with tempfile.TemporaryDirectory() as tmp:
    case("gone", OSError("farm closed"), tmp)
    case("complete", None, tmp)
    case("replaced", {**HERE, "key": "def"}, tmp)
    case("same", HERE, tmp)
