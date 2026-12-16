"""Read-only: why does this card boot now? Check boot chain + GPT integrity."""
import ctypes
import ctypes.wintypes as wt
import gzip
import struct
import zlib

IMG = r"C:\Users\Administrator\Downloads\bananaos rgdsp\system\banana-rgds-plus.img.gz"
DEV = r"\\.\PhysicalDrive3"
S = 512

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 1
FILE_SHARE_WRITE = 2
OPEN_EXISTING = 3
FILE_BEGIN = 0
INVALID = ctypes.c_void_p(-1).value

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.restype = wt.HANDLE
k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID,
                            wt.DWORD, wt.DWORD, wt.HANDLE]
k32.SetFilePointer.argtypes = [wt.HANDLE, ctypes.c_long,
                               ctypes.POINTER(ctypes.c_long), wt.DWORD]
k32.SetFilePointer.restype = wt.DWORD
k32.ReadFile.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD,
                         ctypes.POINTER(wt.DWORD), wt.LPVOID]
k32.CloseHandle.argtypes = [wt.HANDLE]

h = k32.CreateFileW(DEV, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None, OPEN_EXISTING, 0, None)
if h == INVALID or h is None:
    raise SystemExit(f"open failed: {ctypes.get_last_error()}")


def rd(off, n):
    lo = ctypes.c_long(off & 0xFFFFFFFF)
    hi = ctypes.c_long(off >> 32)
    if k32.SetFilePointer(h, lo, ctypes.byref(hi), FILE_BEGIN) == 0xFFFFFFFF:
        raise SystemExit(f"seek failed at {off}")
    buf = ctypes.create_string_buffer(n)
    got = wt.DWORD(0)
    if not k32.ReadFile(h, buf, n, ctypes.byref(got), None):
        raise SystemExit(f"read failed at {off}: {ctypes.get_last_error()}")
    return buf.raw[:got.value]


def u32(b, o):
    return struct.unpack_from("<I", b, o)[0]


def u64(b, o):
    return struct.unpack_from("<Q", b, o)[0]


def hdr_fields(hb):
    return {
        "revision": u32(hb, 8), "header_size": u32(hb, 12),
        "header_crc": u32(hb, 16), "my_lba": u64(hb, 24),
        "alt_lba": u64(hb, 32), "first_usable": u64(hb, 40),
        "last_usable": u64(hb, 48), "entries_lba": u64(hb, 72),
        "count": u32(hb, 80), "entry_size": u32(hb, 84),
        "entries_crc": u32(hb, 88),
    }


def crc_ok(hb):
    size = u32(hb, 12)
    tmp = bytearray(hb[:size])
    stored = u32(tmp, 16)
    tmp[16:20] = b"\0\0\0\0"
    return (zlib.crc32(bytes(tmp)) & 0xFFFFFFFF) == stored


print("=== card GPT header (LBA1) ===")
h1 = rd(S, S)
f1 = hdr_fields(h1)
for k, v in f1.items():
    print(f"  {k:<14} {v if not isinstance(v, int) or v < 2**32 else hex(v)}")
print(f"  header_crc valid: {crc_ok(h1)}")

entries = rd(f1["entries_lba"] * S, f1["count"] * f1["entry_size"])
print(f"  entries_crc match: "
      f"{(zlib.crc32(entries) & 0xFFFFFFFF) == f1['entries_crc']}")

print("\n=== partitions on card ===")
for i in range(f1["count"]):
    e = entries[i * f1["entry_size"]:(i + 1) * f1["entry_size"]]
    if e[:16] == b"\0" * 16:
        continue
    first, last = struct.unpack_from("<QQ", e, 32)
    name = e[56:128].decode("utf-16le", "replace").rstrip("\0")
    print(f"  #{i+1} {name:<16} LBA {first}..{last}  "
          f"({first*S/2**20:.0f} MiB .. {(last+1)*S/2**20:.0f} MiB)")

print("\n=== image GPT header (LBA1) ===")
want = max((f1["alt_lba"] + 1) * S, 400 * 1024 * 1024)
img = bytearray()
with open(IMG, "rb") as raw:
    gz = gzip.GzipFile(fileobj=raw)
    while len(img) < want:
        c = gz.read(1 << 22)
        if not c:
            break
        img.extend(c)
print(f"  image size: {len(img)} bytes")
fi = hdr_fields(img[S:2 * S])
for k in ("entries_lba", "alt_lba", "first_usable", "last_usable",
          "count", "entry_size", "entries_crc"):
    mark = "same" if fi[k] == f1[k] else "DIFF"
    print(f"  {k:<14} card={f1[k]:<12} image={fi[k]:<12} {mark}")

print("\n=== off-partition boot chain ===")
for label, lba, length in (("idbloader", 64, 4 * 1024 * 1024),
                           ("u-boot.itb", 16384, 8 * 1024 * 1024)):
    off = lba * S
    a = bytes(img[off:off + length])
    b = rd(off, length)
    same = a == b
    nz = sum(1 for i in range(0, length, S) if b[i:i + S] != b"\0" * S)
    print(f"  {label:<12} LBA {lba:<6} card non-zero sectors={nz:<6} "
          f"match_image={same}")
    if not same:
        for i in range(0, length, S):
            if a[i:i + S] != b[i:i + S]:
                print(f"    first diff @ LBA {lba + i//S}: "
                      f"image {a[i:i+16].hex()} card {b[i:i+16].hex()}")
                break

k32.CloseHandle(h)
