"""Read-only compare of the off-partition boot chain: image vs card."""
import ctypes
import ctypes.wintypes as wt
import gzip

IMG = r"C:\Users\Administrator\Downloads\bananaos rgdsp\system\banana-rgds-plus.img.gz"
DEV = r"\\.\PhysicalDrive3"
S = 512

REGIONS = [
    ("idbloader (RKNS)", 64, 4096),        # 32 KiB .. 2 MiB
    ("u-boot.itb (FIT)", 16384, 32768),    # 8 MiB .. 16 MiB
]

GENERIC_READ = 0x80000000
FILE_SHARE_READ = 1
FILE_SHARE_WRITE = 2
OPEN_EXISTING = 3
FILE_BEGIN = 0
INVALID_HANDLE = ctypes.c_void_p(-1).value

k32 = ctypes.WinDLL("kernel32", use_last_error=True)
k32.CreateFileW.restype = wt.HANDLE
k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID,
                            wt.DWORD, wt.DWORD, wt.HANDLE]
k32.SetFilePointer.restype = wt.DWORD
k32.SetFilePointer.argtypes = [wt.HANDLE, wt.LONG, wt.LPVOID, wt.DWORD]
k32.ReadFile.argtypes = [wt.HANDLE, wt.LPVOID, wt.DWORD,
                         ctypes.POINTER(wt.DWORD), wt.LPVOID]
k32.CloseHandle.argtypes = [wt.HANDLE]

h = k32.CreateFileW(DEV, GENERIC_READ, FILE_SHARE_READ | FILE_SHARE_WRITE,
                    None, OPEN_EXISTING, 0, None)
if h == INVALID_HANDLE or h is None:
    raise SystemExit(f"cannot open {DEV}: error {ctypes.get_last_error()}")


def read_card(offset: int, length: int) -> bytes:
    lo = ctypes.c_ulong(offset & 0xFFFFFFFF)
    hi = ctypes.c_ulong(offset >> 32)
    k32.SetFilePointer(h, 0, None, FILE_BEGIN)
    k32.SetFilePointer(h, 0, None, FILE_BEGIN)
    # Re-seek properly: SetFilePointer(low, &high, FILE_BEGIN)
    k32.SetFilePointer.restype = wt.DWORD
    moved = k32.SetFilePointer(h, ctypes.c_long(offset & 0xFFFFFFFF),
                               ctypes.byref(ctypes.c_long(offset >> 32)),
                               FILE_BEGIN)
    buf = ctypes.create_string_buffer(length)
    got = wt.DWORD(0)
    ok = k32.ReadFile(h, buf, length, ctypes.byref(got), None)
    if not ok:
        raise SystemExit(f"ReadFile failed at {offset}: "
                         f"error {ctypes.get_last_error()}")
    return buf.raw[:got.value]


# ---- image side -----------------------------------------------------------
import io

want = max(lba + cnt for _, lba, cnt in REGIONS) * S
img = bytearray()
with open(IMG, "rb") as raw:
    gz = gzip.GzipFile(fileobj=raw)
    while len(img) < want:
        chunk = gz.read(1 << 20)
        if not chunk:
            break
        img.extend(chunk)
print(f"image decompressed: {len(img)} bytes\n")

for label, lba, count in REGIONS:
    off = lba * S
    length = count * S
    a = bytes(img[off:off + length])
    b = read_card(off, length)

    print(f"== {label}  LBA {lba}..{lba+count-1}  "
          f"({off}..{off+length-1}) ==")
    nz_a = sum(1 for i in range(0, len(a), S) if a[i:i + S] != b"\0" * S)
    nz_b = sum(1 for i in range(0, len(b), S) if b[i:i + S] != b"\0" * S)
    print(f"   image: {nz_a} non-zero sectors   card: {nz_b} non-zero sectors")

    if a == b:
        print("   VERDICT: identical\n")
        continue

    diffs = []
    for i in range(0, min(len(a), len(b)), S):
        if a[i:i + S] != b[i:i + S]:
            diffs.append(i // S + lba)
    print(f"   VERDICT: DIFFERENT - {len(diffs)} differing sector(s)")
    print(f"   first 12: {diffs[:12]}")
    first = diffs[0]
    i = (first - lba) * S
    print(f"   @LBA {first}: image {a[i:i+32].hex()}")
    print(f"              card  {b[i:i+32].hex()}")
    print()

k32.CloseHandle(h)
