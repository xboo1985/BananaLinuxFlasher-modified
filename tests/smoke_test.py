"""Smoke test for the local-image additions (no GUI, no real card)."""
import gzip
import io
import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import flash_banana as fb

payload = bytes((i * 7) % 251 for i in range(300_000)) * 4  # ~1.2 MB

tmp = tempfile.mkdtemp(prefix="banana-smoke_")
plain = os.path.join(tmp, "test.img")
packed = os.path.join(tmp, "test.img.gz")

with open(plain, "wb") as handle:
    handle.write(payload)
with gzip.open(packed, "wb") as handle:
    handle.write(payload)

print("is_gzip_file(plain) =", fb.is_gzip_file(plain))
print("is_gzip_file(gz)    =", fb.is_gzip_file(packed))
print("image_uncompressed_size(plain) =", fb.image_uncompressed_size(plain))
print("image_uncompressed_size(gz)    =", fb.image_uncompressed_size(packed))

for path in (plain, packed):
    sink = io.BytesIO()
    written = fb._stream_with_progress(
        path, len(payload), sink.write,
        lambda done, total, elapsed: None,
        threading.Event(), 0.0,
    )
    ok = sink.getvalue() == payload and written == len(payload)
    print(f"stream {os.path.basename(path)}: written={written} match={ok}")
    assert ok

# Model guessing mirrors what the GUI does.
names = ["banana-rgds-plus.img.gz", "banana-rgds.img.gz",
         "banana-retroid-pocket-classic.img.gz", "random.img"]
print("model tokens:", [(n, fb._model_tokens(n)) for n in names])
print("SMOKE OK")
