"""Tests for pre-flight image validation and post-write read-back verification."""
import gzip
import os
import struct
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import flash_banana as fb

fb.MIN_LOCAL_IMAGE_BYTES = 1024  # test-size sanity floor


def make_gpt_image(size: int, labels: list[str]) -> bytes:
    # The off-partition boot chain (idbloader @ 32 KiB, u-boot.itb @ 8 MiB) is
    # part of a real card image and is asserted during validation, so the
    # synthetic image has to be big enough to hold it.
    size = max(size, 17 * 1024 * 1024)
    buf = bytearray(size)
    buf[512:520] = b"EFI PART"
    struct.pack_into("<Q", buf, 512 + 72, 2)
    struct.pack_into("<I", buf, 512 + 80, max(len(labels), 1))
    struct.pack_into("<I", buf, 512 + 84, 128)
    for i, name in enumerate(labels):
        o = 2 * 512 + i * 128
        buf[o:o + 16] = b"\xaa" * 16
        buf[o + 56:o + 128] = name.encode("utf-16le").ljust(72, b"\0")
    buf[64 * 512:64 * 512 + 4] = b"RKNS"
    buf[16384 * 512:16384 * 512 + 4] = b"\xd0\x0d\xfe\xed"
    return bytes(buf)


def write_gzip(path: str, data: bytes) -> None:
    with gzip.open(path, "wb") as handle:
        handle.write(data)


tmp = tempfile.mkdtemp(prefix="banana-valid_")
good = make_gpt_image(300_000, ["boot", "banana-root-a"])

plain = os.path.join(tmp, "good.img")
with open(plain, "wb") as handle:
    handle.write(good)

gz = os.path.join(tmp, "good.img.gz")
write_gzip(gz, good)

# 1. Plain GPT image validates.
report = fb.validate_local_image(plain)
assert report["partitions"] == ["boot", "banana-root-a"], report
assert report["decompressed_size"] == len(good)
print("plain image OK:", report["partitions"], report["decompressed_size"])

# 2. Gzipped GPT image validates.
report = fb.validate_local_image(gz)
assert report["partitions"] == ["boot", "banana-root-a"]
print("gzip image OK:", report["partitions"])

# 3. Concatenated gzip members are accepted: official BananaOS images ship
#    that way (several members concatenated), so this is not a corrupt merge.
multi = os.path.join(tmp, "multi.img.gz")
with open(multi, "wb") as out:
    out.write(open(gz, "rb").read())
    out.write(open(gz, "rb").read())
multi_report = fb.validate_local_image(multi)
assert multi_report["gzip_members"] == 2, multi_report
assert multi_report["partitions"] == ["boot", "banana-root-a"]
print("concatenated members accepted:", multi_report["gzip_members"])

# 4. Truncated gzip is rejected.
trunc = os.path.join(tmp, "trunc.img.gz")
with open(gz, "rb") as src, open(trunc, "wb") as dst:
    dst.write(src.read()[:-200])
try:
    fb.validate_local_image(trunc)
    raise AssertionError("truncated gzip should have been rejected")
except fb.FlasherError as exc:
    assert "提前结束" in str(exc) or "损坏" in str(exc), exc
    print("truncated gzip rejected:", str(exc).split("\n")[0])

# 5. Wrong partition layout is rejected.
wrong = os.path.join(tmp, "wrong.img")
with open(wrong, "wb") as handle:
    handle.write(make_gpt_image(300_000, ["foo", "bar"]))
try:
    fb.validate_local_image(wrong)
    raise AssertionError("wrong layout should have been rejected")
except fb.FlasherError as exc:
    assert "banana-root-a" in str(exc), exc
    print("wrong layout rejected:", str(exc).split("\n")[0])

# 6. Read-back verify passes on an exact copy, fails on a tampered card.
device = {"path": os.path.join(tmp, "card.img"),
          "raw": os.path.join(tmp, "card.img")}
with open(device["path"], "wb") as handle:
    handle.write(good)

cancel = fb.threading.Event()
logs = []
fb.verify_written_image(plain, device, cancel, logs.append)
print("verify exact copy OK")

with open(device["path"], "r+b") as handle:
    handle.seek(100_000)
    handle.write(b"\xff" * 20)
try:
    fb.verify_written_image(plain, device, cancel, logs.append)
    raise AssertionError("tampered card should have failed verification")
except fb.FlasherError as exc:
    assert "校验失败" in str(exc), exc
    print("tampered card rejected:", str(exc).split("\n")[0])

print("VALIDATION TESTS OK")
