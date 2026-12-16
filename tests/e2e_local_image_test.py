"""End-to-end test of the local-image pipeline with a stubbed writer.

Nothing here touches a real disk: wipe/flash/elevation are replaced, so the
only thing under test is FlashWorker's local-image branch.
"""
import gzip
import os
import queue
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import flash_banana as fb

fb.MIN_LOCAL_IMAGE_BYTES = 1024  # test-size sanity floor
# The post-write read-back pass is exercised by validation_test.py; the e2e
# here only checks the local-image pipeline.
fb.verify_written_image = lambda *a, **k: None

body = bytes((i * 13) % 241 for i in range(250_000)) * 4
# Big enough to reach u-boot.itb at LBA 16384 (8 MiB).
head = bytearray(16 * 1024 * 1024 + 64 * 1024)
head[512:520] = b"EFI PART"
fb.struct.pack_into("<Q", head, 512 + 72, 2)
fb.struct.pack_into("<I", head, 512 + 80, 2)
fb.struct.pack_into("<I", head, 512 + 84, 128)
for i, name in enumerate(["boot", "banana-root-a"]):
    o = 2 * 512 + i * 128
    head[o:o + 16] = b"\xaa" * 16
    head[o + 56:o + 128] = name.encode("utf-16le").ljust(72, b"\0")
# Off-partition boot chain: the validator asserts these signatures, and so
# does the post-write check, so the fixture must carry them.
head[64 * 512:64 * 512 + 4] = b"RKNS"
head[16384 * 512:16384 * 512 + 4] = b"\xd0\x0d\xfe\xed"
payload = bytes(head) + body

tmp = tempfile.mkdtemp(prefix="banana-e2e_")
plain = os.path.join(tmp, "banana-rgds.img")
packed = os.path.join(tmp, "banana-rgds-plus.img.gz")
with open(plain, "wb") as handle:
    handle.write(payload)
with gzip.open(packed, "wb") as handle:
    handle.write(payload)


class NullGuard:
    def __init__(self, *args, **kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeApp:
    def __init__(self):
        self.queue = queue.Queue()

    def emit(self, event):
        self.queue.put(event)


def run_case(image_path: str) -> None:
    seen = {}

    def fake_flash(path, device, total, progress, cancel, log):
        seen["path"] = path
        seen["total"] = total
        sink = bytearray()

        def write_chunk(chunk):
            sink.extend(chunk)
            progress(len(sink), total, 0.01)

        written = fb._stream_with_progress(
            path, total, write_chunk, progress, cancel, 0.0
        )
        seen["bytes"] = bytes(sink)
        return written

    fb.IS_WINDOWS = False
    fb.is_elevated = lambda: True
    fb.WindowsRawAccessGuard = NullGuard
    fb.wipe_device = lambda device, log: None
    fb.revalidate_device = lambda device: device
    fb.flash_device = fake_flash
    # The boot-chain and GPT passes are covered by gpt_test.py against
    # synthetic cards; here only the pipeline is checked.
    fb.zero_gpt_regions = lambda device, image_path, log: None
    fb.verify_boot_chain = lambda image_path, device, cancel, log: {
        "start": 64 * 512, "end": 32768 * 512}
    fb.verify_gpt_layout = lambda image_path, device, cancel, log: {
        "parts": [{"name": "boot"}, {"name": "banana-root-a"}]}

    app = FakeApp()
    device = {
        "path": "/dev/null-card", "raw": "/dev/null-card",
        "label": "TEST CARD", "size": 64 << 30, "removable": True,
        "protected": False, "detail": "", "index": None,
    }
    release = {
        "name": os.path.basename(image_path), "url": "", "size": 123,
        "tag": "local image", "checksum": None, "repo": "local file",
        "local_path": image_path,
    }
    worker = fb.FlashWorker(app, "Anbernic RG DS Plus", device, release,
                            keep_image=False, local_image=image_path)
    worker.run()

    events = []
    while not app.queue.empty():
        events.append(app.queue.get())
    kinds = [event[0] for event in events]
    done = next((event for event in events if event[0] == "done"), None)

    print(f"--- {os.path.basename(image_path)}")
    print("  events      :", kinds)
    print("  downloaded  :", any("Downloading" in str(e) for e in events))
    print("  bytes match :", seen.get("bytes") == payload)
    print("  total       :", seen.get("total"), "expected", len(payload))
    print("  done tag    :", done[1]["tag"] if done else None)
    assert "done" in kinds, events
    assert seen["bytes"] == payload
    assert seen["total"] == len(payload)
    assert not any("Downloading" in str(e) for e in events)


run_case(plain)
run_case(packed)
print("E2E OK")
