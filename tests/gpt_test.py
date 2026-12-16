"""GPT structure verification tests (no real disk involved).

Builds a synthetic BananaOS-like GPT image, then checks:
  * an exact copy passes verify_gpt_layout / parse_gpt
  * a corrupted primary header (bogus entries_lba) is rejected
  * a corrupted primary entry table is rejected
  * a missing backup header is rejected
  * zero_gpt_regions blanks exactly the structural sectors
"""
import builtins
import os
import struct
import sys
import tempfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import flash_banana as fb

S = 512


def crc(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def make_image(tmp: str, alt_lba: int = 4096) -> str:
    img = bytearray((alt_lba + 1) * S)
    mbr = bytearray(S)
    mbr[510:512] = b"\x55\xaa"
    struct.pack_into("<I", mbr, 446 + 8, 1)
    struct.pack_into("<I", mbr, 446 + 12, alt_lba)
    img[0:S] = mbr
    entries = bytearray(128 * 128)
    for i, (name, first, last) in enumerate(
            [("boot", 2048, 4095), ("banana-root-a", 4096, 8191)]):
        off = i * 128
        entries[off:off + 16] = bytes([i + 1] * 16)
        struct.pack_into("<QQ", entries, off + 32, first, last)
        entries[off + 56:off + 128] = name.encode("utf-16le").ljust(72, b"\0")
    ecrc = crc(bytes(entries))

    def header(my, alt, entries_lba, first_u, last_u):
        h = bytearray(S)
        h[0:8] = b"EFI PART"
        struct.pack_into("<I", h, 8, 0x00010000)
        struct.pack_into("<I", h, 12, 92)
        struct.pack_into("<QQ", h, 24, my, alt)
        struct.pack_into("<QQ", h, 40, first_u, last_u)
        h[56:72] = b"\x01" * 16
        struct.pack_into("<Q", h, 72, entries_lba)
        struct.pack_into("<III", h, 80, 128, 128, ecrc)
        struct.pack_into("<I", h, 16, crc(bytes(h[:92])))
        return bytes(h)

    img[S:2 * S] = header(1, alt_lba, 2, 2048, alt_lba - 33)
    img[2 * S:2 * S + len(entries)] = entries
    img[(alt_lba - 32) * S:(alt_lba - 32) * S + len(entries)] = entries
    img[alt_lba * S:(alt_lba + 1) * S] = header(alt_lba, 1, alt_lba - 32,
                                               2048, alt_lba - 33)
    path = os.path.join(tmp, "test.img")
    with open(path, "wb") as fh:
        fh.write(img)
    return path


class FakeDev:
    def __init__(self, blob: bytearray):
        self.blob = blob
        self.pos = 0

    def seek(self, off):
        self.pos = off

    def read(self, n):
        d = bytes(self.blob[self.pos:self.pos + n])
        self.pos += len(d)
        return d

    def write(self, b):
        self.blob[self.pos:self.pos + len(b)] = b
        self.pos += len(b)
        return len(b)

    def flush(self):
        pass

    def fileno(self):
        return -1

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


_orig_open = builtins.open


def patched_open(file, *a, **k):
    if isinstance(file, str) and file == "fake":
        return FakeDev(PATCH_BLOB[0])
    return _orig_open(file, *a, **k)


PATCH_BLOB = [bytearray()]


def run_case(title, mutate=None, expect_error=None):
    tmp = tempfile.mkdtemp(prefix="gpt-test_")
    path = make_image(tmp)
    blob = bytearray(open(path, "rb").read())
    if mutate:
        mutate(blob)
    PATCH_BLOB[0] = blob
    builtins.open = patched_open
    dev = {"path": "fake", "raw": "fake", "index": None}
    try:
        if expect_error:
            try:
                fb.verify_gpt_layout(path, dev, None, print)
            except fb.FlasherError as exc:
                assert expect_error in str(exc), (title, str(exc))
                print(f"{title}: rejected -> {str(exc).splitlines()[0]}")
            else:
                raise AssertionError(f"{title}: should have been rejected")
        else:
            r = fb.verify_gpt_layout(path, dev, None, print)
            print(f"{title}: OK parts={[p['name'] for p in r['parts']]}")
    finally:
        builtins.open = _orig_open


run_case("exact copy")


def corrupt_header(b):
    b[S + 72:S + 80] = struct.pack("<Q", 18733)
    h = bytearray(b[S:2 * S])
    struct.pack_into("<I", h, 16, 0)
    struct.pack_into("<I", h, 16, crc(bytes(h[:92])))
    b[S:2 * S] = h


run_case("bogus entries_lba", corrupt_header, "分区表位置")


def corrupt_entries(b):
    b[2 * S + 56] ^= 0xFF


run_case("corrupt entries", corrupt_entries, "主条目表")


def drop_backup(b):
    b[4096 * S:4097 * S] = b"\0" * S


run_case("missing backup", drop_backup, "备份")


def test_zero():
    tmp = tempfile.mkdtemp(prefix="gpt-zero_")
    path = make_image(tmp)
    blob = bytearray(open(path, "rb").read())
    before = bytes(blob)
    PATCH_BLOB[0] = blob
    builtins.open = patched_open
    try:
        fb.zero_gpt_regions({"path": "fake", "raw": "fake", "index": None},
                            path, lambda m: None)
    finally:
        builtins.open = _orig_open
    head_len = 2 * S + 128 * 128
    assert blob[:head_len] == b"\0" * head_len, "head not zeroed"
    assert blob[4096 * S:4096 * S + S + 128 * 128] == b"\0" * (S + 128 * 128), \
        "backup not zeroed"
    assert blob[2048 * S:4095 * S] == before[2048 * S:4095 * S], "data touched"
    print("zero_gpt_regions: OK (head+backup blanked, data untouched)")


test_zero()


def test_repair():
    """A card whose LBA1 points at garbage is healed from the image."""
    tmp = tempfile.mkdtemp(prefix="gpt-repair_")
    path = make_image(tmp)
    blob = bytearray(open(path, "rb").read())
    # Simulate exactly the observed failure: stale header pointing at a bogus
    # entry table, plus the backup rewritten for a larger card.
    blob[S + 72:S + 80] = struct.pack("<Q", 18733)
    blob[S + 32:S + 40] = struct.pack("<Q", 61067263)
    h = bytearray(blob[S:2 * S])
    struct.pack_into("<I", h, 16, 0)
    struct.pack_into("<I", h, 16, crc(bytes(h[:92])))
    blob[S:2 * S] = h
    blob[4096 * S:4097 * S] = b"\0" * S
    # Payload must survive untouched.
    blob[2048 * S:2049 * S] = b"S" * S
    # boot payload only: 2048..4095; the backup table lives at 4064/4096 and
    # is *supposed* to be rewritten by a repair.
    payload_before = bytes(blob[2048 * S:4000 * S])

    PATCH_BLOB[0] = blob
    builtins.open = patched_open
    try:
        try:
            fb.verify_gpt_layout(path, {"path": "fake", "raw": "fake"}, None,
                                 lambda m: None)
        except fb.FlasherError as exc:
            print(f"repair: precondition rejected -> {str(exc).splitlines()[0]}")
        else:
            raise AssertionError("repair: corrupted card should be rejected")

        fb.repair_gpt_from_image(path, {"path": "fake", "raw": "fake"},
                                 lambda m: None)
        r = fb.verify_gpt_layout(path, {"path": "fake", "raw": "fake"}, None,
                                 lambda m: None)
        print(f"repair: healed -> parts={[p['name'] for p in r['parts']]}")
        assert bytes(blob[2048 * S:4000 * S]) == payload_before, \
            "repair touched the payload"
        print("repair: payload untouched")
    finally:
        builtins.open = _orig_open


test_repair()


def test_post_write_recheck_clean():
    """post_write_recheck passes a card whose structures are still correct."""
    tmp = tempfile.mkdtemp(prefix="gpt-recheck_")
    path = make_image(tmp)
    PATCH_BLOB[0] = bytearray(open(path, "rb").read())
    builtins.open = patched_open
    try:
        fb.post_write_recheck(path, {"path": "fake", "raw": "fake"}, None,
                              lambda m: None, settle=0)
    finally:
        builtins.open = _orig_open
    print("post_write_recheck: clean card passes without repair")


test_post_write_recheck_clean()
print("GPT TESTS OK")
