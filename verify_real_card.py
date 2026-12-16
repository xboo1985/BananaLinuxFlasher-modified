"""Read-only: run the shipped verifiers against the live card."""
import sys
sys.path.insert(0, r"C:\Users\Administrator\Doubao\chats\2026-12-15\new-chat\banana-flasher-local")
import flash_banana as fb

IMG = r"C:\Users\Administrator\Downloads\bananaos rgdsp\system\banana-rgds-plus.img.gz"
DEV = {"path": r"\\.\PhysicalDrive3", "raw": r"\\.\PhysicalDrive3",
       "label": "TF card", "index": 3, "protected": False}

print("=== verify_boot_chain ===")
try:
    fb.verify_boot_chain(IMG, DEV, None, print)
    print("RESULT: PASS")
except fb.FlasherError as exc:
    print(f"RESULT: FAIL -> {exc}")

print("\n=== verify_gpt_layout ===")
try:
    r = fb.verify_gpt_layout(IMG, DEV, None, print)
    print("RESULT: PASS")
    print("  parts      :", [p["name"] for p in r["parts"]])
    print("  extra_parts:", r["extra_parts"])
except fb.FlasherError as exc:
    print(f"RESULT: FAIL -> {exc}")
