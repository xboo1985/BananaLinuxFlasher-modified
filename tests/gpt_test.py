"""Boot-chain + GPT verification tests (no real disk involved).

Builds a synthetic BananaOS-like card image laid out like the real one:

    LBA     0        protective MBR
    LBA     1        primary GPT header
    LBA     2..33    primary entry table (128 x 128 B)
    LBA    64        idbloader  (magic "RKNS")   <- off-partition boot chain
    LBA 16384        u-boot.itb (FIT magic)      <- off-partition boot chain
    LBA 32768        boot partition
    LBA 32832        banana-root-a
    LBA 32967        backup entry table
    LBA 32999        backup GPT header

Checks:
  * an exact copy passes verify_boot_chain / verify_gpt_layout
  * a corrupted primary header (bogus entries_lba) is rejected
  * a corrupted primary entry table is rejected
  * a missing backup header is rejected
  * a wiped idbloader (the real black-screen cause) is rejected *first*
  * zero_gpt_regions blanks exactly the GPT structures
  * repair_boot_chain_from_image heals both, and never touches payload
"""
import builtins
import os
import struct
import sys
import tempfile
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import flash_banana as fb

S = 512
TOTAL_LBA = 33000
ALT_LBA = 32999
ALT_ENTRIES_LBA = 32967
BOOT_FIRST, BOOT_LAST = 32768, 32831
ROOT_FIRST, ROOT_LAST = 32832, 32895


def crc(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def make_entries(parts) -> bytes:
    entries = bytearray(128 * 128)
    for i, (name, first, last) in enumerate(parts):
        off = i * 128
        entries[off:off + 16] = bytes([i + 1] * 16)
        struct.pack_into("<QQ", entries, off + 32, first, last)
        entries[off + 56:off + 128] = name.encode("utf-16le").ljust(72, b"\0")
    return bytes(entries)


def make_header(my, alt, entries_lba, last_usable, entries_crc) -> bytes:
    h = bytearray(S)
    h[0:8] = b"EFI PART"
    struct.pack_into("<I", h, 8, 0x00010000)
    struct.pack_into("<I", h, 12, 92)
    struct.pack_into("<QQ", h, 24, my, alt)
    struct.pack_into("<QQ", h, 40, 64, last_usable)
    h[56:72] = b"\x01" * 16
    struct.pack_into("<Q", h, 72, entries_lba)
    struct.pack_into("<III", h, 80, 128, 128, entries_crc)
    struct.pack_into("<I", h, 16, crc(bytes(h[:92])))
    return bytes(h)


def build(tmp: str) -> str:
    img = bytearray(TOTAL_LBA * S)

    mbr = bytearray(S)
    mbr[510:512] = b"\x55\xaa"
    mbr[446 + 4] = 0xEE                      # GPT protective partition type
    struct.pack_into("<I", mbr, 446 + 8, 1)
    struct.pack_into("<I", mbr, 446 + 12, ALT_LBA)
    img[0:S] = mbr

    entries = make_entries([("boot", BOOT_FIRST, BOOT_LAST),
                            ("banana-root-a", ROOT_FIRST, ROOT_LAST)])
    ecrc = crc(entries)

    img[S:2 * S] = make_header(1, ALT_LBA, 2, ALT_ENTRIES_LBA - 1, ecrc)
    img[2 * S:2 * S + len(entries)] = entries
    img[ALT_ENTRIES_LBA * S:ALT_ENTRIES_LBA * S + len(entries)] = entries
    img[ALT_LBA * S:(ALT_LBA + 1) * S] = make_header(
        ALT_LBA, 1, ALT_ENTRIES_LBA, ALT_ENTRIES_LBA - 1, ecrc)

    # ---- off-partition boot chain ---------------------------------------
    img[64 * S:64 * S + 4] = b"RKNS"
    img[64 * S + 4:64 * S + 4096] = b"\xA5" * 4092        # idbloader body
    img[16384 * S:16384 * S + 4] = b"\xd0\x0d\xfe\xed"    # FIT header
    img[16384 * S + 4:16384 * S + 8192] = b"\x5A" * 8188  # u-boot.itb body

    # ---- payload --------------------------------------------------------
    img[BOOT_FIRST * S:BOOT_LAST * S] = b"\xBB" * ((BOOT_LAST - BOOT_FIRST) * S)
    img[ROOT_FIRST * S:ROOT_LAST * S] = b"\xCC" * ((ROOT_LAST - ROOT_FIRST) * S)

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
PATCH_BLOB = [bytearray()]
DEV = {"path": "fake", "raw": "fake", "index": None}


def patched_open(file, *a, **k):
    if isinstance(file, str) and file == "fake":
        return FakeDev(PATCH_BLOB[0])
    return _orig_open(file, *a, **k)


def fresh(mutate=None):
    tmp = tempfile.mkdtemp(prefix="gpt-test_")
    path = build(tmp)
    blob = bytearray(_orig_open(path, "rb").read())
    if mutate:
        mutate(blob)
    PATCH_BLOB[0] = blob
    builtins.open = patched_open
    return path, blob


def run_case(title, mutate=None, expect=None, check="boot"):
    path, _ = fresh(mutate)
    try:
        fn = fb.verify_boot_chain if check == "boot" else fb.verify_gpt_layout
        if expect:
            try:
                fn(path, DEV, None, lambda m: None)
            except fb.FlasherError as exc:
                msg = str(exc)
                assert expect in msg, f"{title}: got {msg}"
                print(f"{title}: rejected -> {msg.splitlines()[0]}")
            else:
                raise AssertionError(f"{title}: should have been rejected")
        else:
            fn(path, DEV, None, lambda m: None)
            print(f"{title}: OK")
    finally:
        builtins.open = _orig_open


# ---- happy path ----------------------------------------------------------
run_case("exact copy / boot chain")
run_case("exact copy / gpt", check="gpt")

# ---- boot chain must be checked first and catch the real failure ----------
run_case("wiped idbloader (real black screen)",
         lambda b: b.__setitem__(slice(64 * S, 64 * S + 4096), b"\0" * 4096),
         "idbloader")

run_case("wiped u-boot.itb",
         lambda b: b.__setitem__(slice(16384 * S, 16384 * S + 8192),
                                 b"\0" * 8192),
         "u-boot.itb")

run_case("stale u-boot byte",
         lambda b: b.__setitem__(16384 * S + 100, b[16384 * S + 100] ^ 0xFF),
         "u-boot.itb")


# ---- GPT cases -----------------------------------------------------------
def corrupt_header(b):
    b[S + 72:S + 80] = struct.pack("<Q", 18733)
    h = bytearray(b[S:2 * S])
    struct.pack_into("<I", h, 16, 0)
    struct.pack_into("<I", h, 16, crc(bytes(h[:92])))
    b[S:2 * S] = h


run_case("bogus entries_lba", corrupt_header, "分区表指针", check="gpt")
run_case("corrupt entries", lambda b: b.__setitem__(2 * S + 56,
                                                    b[2 * S + 56] ^ 0xFF),
         "分区表 CRC", check="gpt")
run_case("missing backup",
         lambda b: b.__setitem__(slice(ALT_LBA * S, (ALT_LBA + 1) * S),
                                 b"\0" * S),
         "备份", check="gpt")


def test_zero():
    path, blob = fresh()
    before = bytes(blob)
    try:
        fb.zero_gpt_regions(DEV, path, lambda m: None)
    finally:
        builtins.open = _orig_open
    head_len = 2 * S + 128 * 128
    assert blob[:head_len] == b"\0" * head_len, "head not zeroed"
    assert blob[ALT_LBA * S:ALT_LBA * S + S + 128 * 128] == \
        b"\0" * (S + 128 * 128), "backup not zeroed"
    # The bootloader must survive: it is outside the GPT and is what the
    # BootROM reads first.
    assert blob[64 * S:64 * S + 4] == b"RKNS", "idbloader was clobbered"
    assert blob[16384 * S:16384 * S + 4] == b"\xd0\x0d\xfe\xed", \
        "u-boot.itb was clobbered"
    assert blob[BOOT_FIRST * S:BOOT_LAST * S] == \
        before[BOOT_FIRST * S:BOOT_LAST * S], "boot payload touched"
    print("zero_gpt_regions: OK (GPT blanked, boot chain + payload intact)")


test_zero()


def test_repair():
    """A card with a wiped bootloader *and* a stale header is healed."""
    damaged = bytearray()

    def wreck(b):
        b[64 * S:64 * S + 4096] = b"\0" * 4096          # idbloader gone
        b[16384 * S:16384 * S + 8192] = b"\0" * 8192    # u-boot.itb gone
        b[S + 72:S + 80] = struct.pack("<Q", 18733)     # stale header
        h = bytearray(b[S:2 * S])
        struct.pack_into("<I", h, 16, 0)
        struct.pack_into("<I", h, 16, crc(bytes(h[:92])))
        b[S:2 * S] = h
        b[ALT_LBA * S:(ALT_LBA + 1) * S] = b"\0" * S
        damaged.extend(b[BOOT_FIRST * S:ROOT_LAST * S])

    path, blob = fresh(wreck)
    payload_before = bytes(blob[BOOT_FIRST * S:ROOT_LAST * S])
    try:
        try:
            fb.verify_boot_chain(path, DEV, None, lambda m: None)
        except fb.FlasherError as exc:
            print(f"repair: precondition -> {str(exc).splitlines()[0]}")
        else:
            raise AssertionError("repair: wrecked boot chain should be rejected")

        fb.repair_boot_chain_from_image(path, DEV, lambda m: None)
        fb.verify_boot_chain(path, DEV, None, lambda m: None)
        fb.verify_gpt_layout(path, DEV, None, lambda m: None)
        print("repair: boot chain + GPT healed")
        assert bytes(blob[BOOT_FIRST * S:ROOT_LAST * S]) == payload_before, \
            "repair touched the payload"
        print("repair: payload untouched")
    finally:
        builtins.open = _orig_open


test_repair()


def test_magic_precheck():
    """validate-time magic check rejects an image with no bootloader."""
    tmp = tempfile.mkdtemp(prefix="gpt-magic_")
    path = build(tmp)
    with _orig_open(path, "r+b") as fh:
        fh.seek(64 * S)
        fh.write(b"\0\0\0\0")
    try:
        fb.check_boot_chain_magic(path)
    except fb.FlasherError as exc:
        print(f"magic precheck: rejected -> {str(exc).splitlines()[0]}")
    else:
        raise AssertionError("magic precheck should reject")


test_magic_precheck()


def test_recheck_clean():
    path, _ = fresh()
    try:
        fb.post_write_recheck(path, DEV, None, lambda m: None, settle=0)
    finally:
        builtins.open = _orig_open
    print("post_write_recheck: clean card passes without repair")


test_recheck_clean()


def extend_like_bananaos(blob):
    """Reproduce what the掌机 does on first boot: grow the GPT over the whole
    card and add a `banana-data` partition after root-b."""
    new_alt = 32940
    new_alt_entries = 32908
    parts = [("boot", BOOT_FIRST, BOOT_LAST),
             ("banana-root-a", ROOT_FIRST, ROOT_LAST),
             ("banana-data", ROOT_LAST + 1, new_alt - 10)]
    entries = make_entries(parts)
    ecrc = crc(entries)
    last_usable = new_alt - 10
    blob[S:2 * S] = make_header(1, new_alt, 2, last_usable, ecrc)
    blob[2 * S:2 * S + len(entries)] = entries
    blob[new_alt_entries * S:new_alt_entries * S + len(entries)] = entries
    blob[new_alt * S:(new_alt + 1) * S] = make_header(
        new_alt, 1, new_alt_entries, last_usable, ecrc)


def test_booted_card_passes():
    """A card the OS already grew must still count as bootable."""
    path, blob = fresh()
    extend_like_bananaos(blob)
    try:
        r = fb.verify_gpt_layout(path, DEV, None, print)
    finally:
        builtins.open = _orig_open
    names = [p["name"] for p in r["parts"]]
    assert "banana-data" in names, names
    assert r["extra_parts"] == ["banana-data"], r["extra_parts"]
    print(f"booted card: OK, parts={names}, extra={r['extra_parts']}")


test_booted_card_passes()


def test_repair_keeps_data_partition():
    """Repairing a booted card must not roll the GPT back and lose banana-data."""
    path, blob = fresh()
    extend_like_bananaos(blob)
    entries_after_boot = bytes(blob[2 * S:2 * S + 128 * 128])
    try:
        fb.repair_boot_chain_from_image(path, DEV, print)
        r = fb.verify_gpt_layout(path, DEV, None, lambda m: None)
    finally:
        builtins.open = _orig_open
    assert bytes(blob[2 * S:2 * S + 128 * 128]) == entries_after_boot, \
        "repair rewrote the partition table of a healthy card"
    assert "banana-data" in [p["name"] for p in r["parts"]], r["parts"]
    print("repair: healthy GPT preserved, banana-data intact")


test_repair_keeps_data_partition()
def test_mbr_grown():
    """The 0xEE record's size grows with the card -- not a corruption."""
    path, blob = fresh()
    extend_like_bananaos(blob)
    struct.pack_into("<I", blob, 446 + 12, 61067263)   # spans the whole card
    PATCH_BLOB[0] = blob
    builtins.open = patched_open
    try:
        r = fb.verify_gpt_layout(path, DEV, None, lambda m: None)
    finally:
        builtins.open = _orig_open
    print(f"mbr grown: OK parts={[p['name'] for p in r['parts']]}")


test_mbr_grown()


def test_bad_mbr():
    """A clobbered MBR must still be rejected."""
    path, blob = fresh(lambda b: b.__setitem__(510, 0x00))  # kill 0x55AA
    PATCH_BLOB[0] = blob
    builtins.open = patched_open
    try:
        try:
            fb.verify_gpt_layout(path, DEV, None, lambda m: None)
        except fb.FlasherError as exc:
            print(f"bad mbr: rejected -> {str(exc).splitlines()[0]}")
        else:
            raise AssertionError("bad mbr should be rejected")
    finally:
        builtins.open = _orig_open


test_bad_mbr()
print("BOOT CHAIN + GPT TESTS OK")
