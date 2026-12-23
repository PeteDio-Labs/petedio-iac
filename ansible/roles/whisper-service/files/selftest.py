"""Transcribes a two second tone with the installed model (PET-1084).

/health proves only that the model loaded. A broken audio library passed it and failed every real request.
This decodes a WAV file and runs it through the model, so the play fails when transcription cannot run.
The server's voice filter would drop a tone, so it is off here. The words that come back do not matter.
"""

import math
import os
import struct
import sys
import tempfile
import wave

from faster_whisper import WhisperModel

model = WhisperModel(
    sys.argv[1],
    device=sys.argv[2],
    compute_type=sys.argv[3],
    download_root=sys.argv[4],
    local_files_only=True,
)
with tempfile.NamedTemporaryFile(suffix=".wav") as tmp:
    with wave.open(tmp.name, "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 6))) for i in range(32000)))
    segments, info = model.transcribe(tmp.name, language="en", vad_filter=False)
    count = len(list(segments))  # the generator does the work only when read
print(f"selftest: transcribed {info.duration:.1f}s of audio into {count} segments ({os.path.basename(sys.argv[1])})")
