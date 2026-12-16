"""Read-only scan: find the off-partition boot chain (idbloader / U-Boot)."""
import gzip
import struct
import sys

IMG = r"C:\Users\Administrator\Downloads\bananaos rgdsp\system\banana-rgds-plus.img.gz"
LIMIT = 48 * 1024 * 1024

buf = bytearray()
with open(IMG, "rb") as raw:
    gz = gzip.GzipFile(fileobj=raw)
    while len(buf) < LIMIT:
        chunk = gz.read(1 << 20)
        if not chunk:
            break
        buf.extend(chunk)

print(f"read {len(buf)} bytes of decompressed image")

# ---- non-zero runs in the first 40 MiB, sector granularity ---------------
print("\n== non-zero sector runs (LBA, 512B) ==")
S = 512
runs = []
cur = None
for lba in range(min(len(buf) // S, 4096)):          # first 2 MiB only
    blk = buf[lba * S:(lba + 1) * S]
    nz = blk != b"\0" * S
    if nz and cur is None:
        cur = lba
    elif not nz and cur is not None:
        runs.append((cur, lba - 1))
        cur = None
if cur is not None:
    runs.append((cur, 4095))
for a, b in runs[:40]:
    print(f"  LBA {a}..{b}  (offset {a*S}..{(b+1)*S-1})")

# ---- magic hunting -------------------------------------------------------
print("\n== magic / string hits ==")
targets = {
    b"\xd0\x0d\xfe\xed": "FDT/FIT magic (u-boot.itb / dtb)",
    b"RK3568": "RK3568 string",
    b"RKNS": "RKNS (idbloader header)",
    b"U-Boot 20": "U-Boot version banner",
    b"idbloader": "idbloader string",
    b"Android": "Android string",
    b"Rockchip": "Rockchip string",
}
for needle, label in targets.items():
    pos = 0
    hits = []
    while True:
        i = buf.find(needle, pos)
        if i < 0 or len(hits) >= 12:
            break
        hits.append(i)
        pos = i + 1
    if hits:
        shown = ", ".join(f"{h} (LBA {h//S})" for h in hits[:12])
        print(f"  {label:<38} {len(hits):>3} hit(s): {shown}")
    else:
        print(f"  {label:<38} none")

# ---- what is at the conventional Rockchip offsets ------------------------
print("\n== conventional Rockchip offsets ==")
for lba in (64, 128, 2048, 16384, 32768):
    off = lba * S
    blk = buf[off:off + 64]
    printable = "".join(chr(c) if 32 <= c < 127 else "." for c in blk)
    print(f"  LBA {lba:>6} (offset {off:>9}): {blk[:16].hex()}  |{printable}|")
