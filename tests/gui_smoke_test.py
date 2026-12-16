"""GUI-level smoke test: build the window, poke the new controls, close it."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import flash_banana as fb


def main() -> int:
    app = fb.BananaFlasherApp()
    try:
        app.update_idletasks()
        # New local-image widgets exist and behave like the other buttons.
        app.start_btn.set_text("刷入本地镜像")
        app.start_btn.set_text("下载并刷机")
        app.pick_btn.configure(state="disabled")
        app.pick_btn.configure(state="normal")
        app.clear_btn.configure(state="normal")
        app._set_running(True)
        app._set_running(False)
        app.local_image_path = r"C:\tmp\banana-rgds-plus.img.gz"
        app._set_running(False)          # Clear button must re-enable
        app.local_image_path = None
        app._set_running(False)          # ...and disable again
        app._guess_model_from_name("banana-retroid-pocket-classic.img.gz")
        app._guess_model_from_name("banana-rgds.img.gz")
        app._guess_model_from_name("banana-rgds-plus.img.gz")
        assert app.model_var.get() == "Anbernic RG DS Plus"
        app.update()
        print("GUI OK")
        return 0
    finally:
        app._closing = True
        app.destroy()


if __name__ == "__main__":
    sys.exit(main())
