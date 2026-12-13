import argparse, cv2, numpy as np
import time, os, json, select, glob, sys, threading, logging, traceback
from collections import deque

try:
    import torch
    import torch.nn as nn
    TORCH_AVAILABLE = True
except ImportError:
    TORCH_AVAILABLE = False
    nn = None

try:
    from pipewire_capture import PortalCapture, CaptureStream, is_available
    PIPEWIRE_AVAILABLE = True
except ImportError:
    PIPEWIRE_AVAILABLE = False
    def is_available(): return False

os.environ.setdefault("QT_QPA_PLATFORM", "wayland")
from PyQt5.QtCore import Qt, QTimer, QMetaObject
from PyQt5.QtGui import QImage, QPainter
from PyQt5.QtWidgets import QApplication, QWidget

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")

SETTINGS_PATH = "settings.txt"
DEFAULT_SETTINGS = {"preset": 0, "intensity": 1.0, "forward": False}
_settings_lock = threading.Lock()


def load_settings(path=SETTINGS_PATH):
    if not os.path.exists(path):
        return dict(DEFAULT_SETTINGS)
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        out = dict(DEFAULT_SETTINGS)
        out.update({k: data[k] for k in DEFAULT_SETTINGS if k in data})
        out["preset"] = max(0, min(9, int(out["preset"])))
        out["intensity"] = max(0.0, min(1.0, float(out["intensity"])))
        out["forward"] = bool(out["forward"])
        return out
    except Exception as exc:
        print(f"Could not read {path}: {exc} — using defaults.")
        return dict(DEFAULT_SETTINGS)


def save_settings(settings, path=SETTINGS_PATH):
    with _settings_lock:
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(settings, f, indent=2)
        except Exception as exc:
            print(f"Could not write {path}: {exc}")


def get_physical_resolution():
    for p in glob.glob("/sys/class/drm/card*-*/modes"):
        try:
            with open(p) as f:
                first = f.readline().strip()
                if "x" in first:
                    w, h = first.split("x")
                    return int(w), int(h)
        except Exception:
            pass
    return None


def get_physical_monitor_size():
    res = get_physical_resolution()
    if res:
        return res
    try:
        from screeninfo import get_monitors
        m = get_monitors()[0]
        return m.width, m.height
    except Exception:
        pass
    return 1920, 1080


KEY_ESC = 1
KEY_5   = 6
KEY_6   = 7
KEY_8   = 9
KEY_9   = 10
KEY_Q   = 16
SETTING_KEYS = {KEY_ESC, KEY_5, KEY_6, KEY_8, KEY_9, KEY_Q}

QT_TO_LINUX = {
    Qt.Key_Escape: KEY_ESC,
    Qt.Key_5: KEY_5,
    Qt.Key_6: KEY_6,
    Qt.Key_8: KEY_8,
    Qt.Key_9: KEY_9,
    Qt.Key_Q: KEY_Q,
}


try:
    import evdev
    from evdev import ecodes
    EVDEV_AVAILABLE = True
except ImportError:
    EVDEV_AVAILABLE = False
    ecodes = None
    print("python-evdev not installed. Global keys disabled.")


def find_keyboards():
    if not EVDEV_AVAILABLE:
        return []
    try:
        paths = evdev.list_devices()
    except Exception as exc:
        print(f"evdev.list_devices failed: {exc}")
        return []
    boards = []
    for path in paths:
        try:
            dev = evdev.InputDevice(path)
        except PermissionError:
            print(f"Permission denied: {path}")
            continue
        except Exception:
            continue
        try:
            if ecodes.EV_KEY in dev.capabilities():
                boards.append(dev)
            else:
                dev.close()
        except Exception:
            dev.close()
    return boards


class EvdevKeyListener:
    def __init__(self, verbose=False):
        self.verbose = verbose
        self.devices = find_keyboards()
        self.running = True
        self.enabled = bool(self.devices)
        self.on_press = None
        self.on_release = None
        self._pressed = set()
        self._thread = None
        self._logged_first = False
        if not self.enabled:
            print("No readable EV_KEY devices. Global keys disabled.")
            print('Fix: sudo usermod -aG input "$USER" && re-login.')

    def _set_nonblocking(self, d):
        try:
            d.set_blocking(False)
            return
        except AttributeError:
            pass
        except Exception as exc:
            print(f"set_blocking on {d.path}: {exc}")
        try:
            os.set_blocking(d.fd, False)
            return
        except AttributeError:
            pass
        except Exception as exc:
            print(f"os.set_blocking on {d.path}: {exc}")
        try:
            import fcntl
            fl = fcntl.fcntl(d.fd, fcntl.F_GETFL)
            fcntl.fcntl(d.fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
        except Exception as exc:
            print(f"fcntl on {d.path}: {exc}")

    def start(self, on_press, on_release=None):
        self.on_press = on_press
        self.on_release = on_release
        for d in self.devices:
            self._set_nonblocking(d)
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        print(f"evdev: listening on {len(self.devices)} device(s)")
        for d in self.devices:
            print(f"  {d.path}: {d.name!r}")

    def _run(self):
        fds = {d.fd: d for d in self.devices}
        while self.running:
            try:
                r, _, _ = select.select(list(fds.keys()), [], [], 0.2)
            except Exception as exc:
                print(f"select failed: {exc}")
                break
            for fd in r:
                dev = fds[fd]
                while True:
                    try:
                        event = dev.read_one()
                    except (PermissionError, OSError):
                        break
                    if event is None:
                        break
                    if event.type != ecodes.EV_KEY:
                        continue

                    keycode = event.code
                    state = event.value

                    if not self._logged_first:
                        print(f"evdev: FIRST EVENT code={keycode} "
                              f"state={state} dev={dev.name!r}")
                        self._logged_first = True

                    if state == 1:
                        if self.verbose or keycode in SETTING_KEYS:
                            print(f"[evdev] {dev.name!r} DOWN code={keycode}")
                        if keycode in self._pressed:
                            continue
                        self._pressed.add(keycode)
                        if self.on_press:
                            try:
                                self.on_press(keycode, "EVDEV")
                            except Exception as exc:
                                print(f"on_press error: {exc}")
                                traceback.print_exc()
                    elif state == 0:
                        if self.verbose or keycode in SETTING_KEYS:
                            print(f"[evdev] {dev.name!r} UP code={keycode}")
                        if keycode not in self._pressed:
                            continue
                        self._pressed.discard(keycode)
                        if self.on_release:
                            try:
                                self.on_release(keycode, "EVDEV")
                            except Exception as exc:
                                print(f"on_release error: {exc}")

    def stop(self):
        self.running = False
        for d in self.devices:
            try:
                d.close()
            except Exception:
                pass


if TORCH_AVAILABLE:
    class ResBlock(nn.Module):
        def __init__(self, c):
            super().__init__()
            self.block = nn.Sequential(
                nn.Conv2d(c, c, 3, 1, 1), nn.InstanceNorm2d(c), nn.ReLU(True),
                nn.Conv2d(c, c, 3, 1, 1), nn.InstanceNorm2d(c))

        def forward(self, x):
            return x + self.block(x)

    class UNetGenerator(nn.Module):
        def __init__(self, in_ch=3, base_ch=64):
            super().__init__()
            self.enc1 = nn.Sequential(nn.Conv2d(in_ch, base_ch, 4, 2, 1), nn.ReLU(True))
            self.enc2 = nn.Sequential(
                nn.Conv2d(base_ch, base_ch * 2, 4, 2, 1),
                nn.InstanceNorm2d(base_ch * 2), nn.ReLU(True))
            self.enc3 = nn.Sequential(
                nn.Conv2d(base_ch * 2, base_ch * 4, 4, 2, 1),
                nn.InstanceNorm2d(base_ch * 4), nn.ReLU(True))
            self.middle = nn.Sequential(*[ResBlock(base_ch * 4) for _ in range(4)])
            self.dec3 = nn.Sequential(
                nn.ConvTranspose2d(base_ch * 4, base_ch * 2, 4, 2, 1),
                nn.InstanceNorm2d(base_ch * 2), nn.ReLU(True))
            self.dec2 = nn.Sequential(
                nn.ConvTranspose2d(base_ch * 4, base_ch, 4, 2, 1),
                nn.InstanceNorm2d(base_ch), nn.ReLU(True))
            self.dec1 = nn.Sequential(
                nn.ConvTranspose2d(base_ch * 2, in_ch, 4, 2, 1), nn.Tanh())

        def forward(self, x):
            e1 = self.enc1(x); e2 = self.enc2(e1); e3 = self.enc3(e2)
            m = self.middle(e3); d3 = self.dec3(m)
            d2 = self.dec2(torch.cat([d3, e2], 1))
            return self.dec1(torch.cat([d2, e1], 1))

    def load_model(ckpt_path, device="cuda"):
        model = UNetGenerator(in_ch=3, base_ch=64)
        state = torch.load(ckpt_path, map_location=device)
        cleaned = {k[len("module."):] if k.startswith("module.") else k: v
                   for k, v in state.items()}
        model.load_state_dict(cleaned)
        return model.to(device).eval()

    def neural_render_raw(frame_bgr, model, device):
        rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        h, w = rgb.shape[:2]
        net_h = max(8, (h // 8) * 8)
        net_w = max(8, (w // 8) * 8)
        if (net_h, net_w) != (h, w):
            rgb = cv2.resize(rgb, (net_w, net_h), interpolation=cv2.INTER_LINEAR)
        t = torch.from_numpy(rgb).float().div_(127.5).sub_(1.0)
        t = t.permute(2, 0, 1).unsqueeze(0).to(device)
        with torch.no_grad():
            out = model(t)
        out = out.squeeze(0).float().cpu()
        out = (out * 0.5 + 0.5).clamp_(0.0, 1.0)
        np_out = (out.permute(1, 2, 0).numpy() * 255.0).astype(np.uint8)
        bgr = cv2.cvtColor(np_out, cv2.COLOR_RGB2BGR)
        if bgr.shape[:2] != (h, w):
            bgr = cv2.resize(bgr, (w, h), interpolation=cv2.INTER_LINEAR)
        return bgr


class FPSTracker:
    def __init__(self, window=30):
        self.times = deque(maxlen=window)

    def update(self):
        self.times.append(time.time())

    def fps(self):
        if len(self.times) < 2:
            return 0.0
        dt = self.times[-1] - self.times[0]
        return (len(self.times) - 1) / dt if dt > 0 else 0.0


def build_presets(mon_w, mon_h):
    out = []
    for pct in range(100, 0, -10):
        w = max(8, (mon_w * pct // 100) // 8 * 8)
        h = max(8, (mon_h * pct // 100) // 8 * 8)
        out.append((w, h))
    return out


def draw_hud(canvas, fps, cap_wh, mon_wh, presets, settings, last_key):
    mon_w, mon_h = mon_wh
    pw, ph = presets[settings["preset"]]
    lines = [f"FPS:        {fps:5.1f}"]
    if cap_wh is None:
        lines.append("Mode:       TEST (no capture)")
    else:
        lines.append(f"Capture:    {cap_wh[0]}x{cap_wh[1]}")
    lines += [
        f"Display:    {mon_w}x{mon_h}",
        f"Preset:     {settings['preset'] + 1}/10   ({pw}x{ph})   [9 / 6]",
        f"Intensity:  {settings['intensity']:.2f}              [8 / 5]",
        f"Forward:    {'ON ' if settings['forward'] else 'OFF'}              [Q]",
        f"Quit:       [Esc]",
    ]
    if last_key is not None:
        lines.append(f"Last key:   {last_key}")
    else:
        lines.append("Last key:   —")

    box_w, box_h = 400, len(lines) * 20 + 12
    h, w = canvas.shape[:2]
    x0, y0 = w - box_w - 10, 10
    overlay = canvas.copy()
    cv2.rectangle(overlay, (x0, y0), (x0 + box_w, y0 + box_h), (0, 0, 0), -1)
    cv2.addWeighted(overlay, 0.6, canvas, 0.4, 0, canvas)
    for i, text in enumerate(lines):
        if i == len(lines) - 1:
            color = (180, 220, 255)
        else:
            color = (255, 255, 255)
        cv2.putText(canvas, text, (x0 + 8, y0 + 20 + i * 20),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
    return canvas


class Overlay(QWidget):
    def __init__(self, mon_w, mon_h):
        super().__init__()
        self.setWindowFlags(Qt.FramelessWindowHint
                            | Qt.WindowStaysOnTopHint
                            | Qt.Tool)
        self.setFocusPolicy(Qt.StrongFocus)
        self.setAttribute(Qt.WA_TranslucentBackground, False)
        self.resize(mon_w, mon_h)
        self.showFullScreen()

        self.frame = None
        self.key_handler = None

        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.timer.start(16)

    def set_frame(self, bgr):
        self.frame = bgr

    def _tick(self):
        if self.frame is not None:
            self.update()

    def keyPressEvent(self, event):
        if self.key_handler:
            kc = QT_TO_LINUX.get(event.key())
            if kc is not None:
                self.key_handler(kc, "QT")
                event.accept()
                return
        super().keyPressEvent(event)

    def paintEvent(self, e):
        if self.frame is None:
            return
        qimg = QImage(self.frame.data,
                      self.frame.shape[1], self.frame.shape[0],
                      self.frame.strides[0], QImage.Format_BGR888)
        p = QPainter(self)
        p.drawImage(self.rect(), qimg)
        p.end()


def main():
    ap = argparse.ArgumentParser(
        description="HyPER-GAN overlay — keybind test build")
    ap.add_argument("--model", default="gta2cs.pth")
    ap.add_argument("--test", action="store_true",
                    help="Skip capture+model, show animated test pattern")
    ap.add_argument("--debug-keys", action="store_true",
                    help="Log every key event")
    args = ap.parse_args()

    settings = load_settings()
    print(f"Settings loaded from {SETTINGS_PATH}: {settings}")

    mon_w, mon_h = get_physical_monitor_size()
    print(f"Monitor: {mon_w}x{mon_h}")

    presets = build_presets(mon_w, mon_h)

    app = QApplication(sys.argv)
    overlay = Overlay(mon_w, mon_h)

    last_key_info = {"desc": None, "time": 0.0}
    last_key_lock = threading.Lock()

    last_event = {}
    dedupe_lock = threading.Lock()

    def dispatch(keycode, source):
        now = time.time()
        with dedupe_lock:
            prev = last_event.get(keycode)
            if prev and prev[0] != source and (now - prev[1]) < 0.05:
                return
            last_event[keycode] = (source, now)
        handle_key(keycode, source)

    def handle_key(keycode, source):
        with last_key_lock:
            last_key_info["desc"] = f"code {keycode} ({source})"
            last_key_info["time"] = time.time()

        if keycode == KEY_ESC:
            print(f"[{source}] Esc → quit")
            QMetaObject.invokeMethod(app, "quit", Qt.QueuedConnection)
            return
        if keycode == KEY_Q:
            settings["forward"] = not settings["forward"]
            print(f"[{source}] Q → forward = {settings['forward']}")
            save_settings(settings)
            return
        if keycode == KEY_9:
            old = settings["preset"]
            settings["preset"] = max(0, old - 1)
            pw, ph = presets[settings["preset"]]
            print(f"[{source}] 9 → preset {old + 1}→{settings['preset'] + 1}/10 "
                  f"({pw}x{ph})")
            save_settings(settings)
            return
        if keycode == KEY_6:
            old = settings["preset"]
            settings["preset"] = min(9, old + 1)
            pw, ph = presets[settings["preset"]]
            print(f"[{source}] 6 → preset {old + 1}→{settings['preset'] + 1}/10 "
                  f"({pw}x{ph})")
            save_settings(settings)
            return
        if keycode == KEY_8:
            old = settings["intensity"]
            settings["intensity"] = min(1.0, round(old + 0.05, 2))
            print(f"[{source}] 8 → intensity {old:.2f}→{settings['intensity']:.2f}")
            save_settings(settings)
            return
        if keycode == KEY_5:
            old = settings["intensity"]
            settings["intensity"] = max(0.0, round(old - 0.05, 2))
            print(f"[{source}] 5 → intensity {old:.2f}→{settings['intensity']:.2f}")
            save_settings(settings)
            return
        if args.debug_keys:
            print(f"[{source}] key {keycode} (unhandled)")

    overlay.key_handler = dispatch

    key_listener = EvdevKeyListener(verbose=args.debug_keys)
    if key_listener.enabled:
        key_listener.start(dispatch)
    else:
        print("Using Qt key events only — focus the overlay window to test.")

    if args.test:
        print("=== TEST MODE: no capture, no model ===")

        def render_test():
            fps_tracker = FPSTracker()
            while key_listener.running:
                t = time.time()
                r = int(127 + 127 * np.sin(t * 1.3))
                g = int(127 + 127 * np.sin(t * 1.3 + 2.0))
                b = int(127 + 127 * np.sin(t * 1.3 + 4.0))
                canvas = np.empty((mon_h, mon_w, 3), dtype=np.uint8)
                canvas[:] = (b, g, r)

                with last_key_lock:
                    lk = (last_key_info["desc"]
                          if time.time() - last_key_info["time"] < 3.0
                          else None)

                fps_tracker.update()
                draw_hud(canvas, fps_tracker.fps(), None,
                         (mon_w, mon_h), presets, settings, lk)
                overlay.set_frame(canvas)
                time.sleep(0.001)

        threading.Thread(target=render_test, daemon=True).start()
    else:
        if not TORCH_AVAILABLE:
            print("PyTorch not available. Run with --test.")
            return
        if not is_available():
            print("ScreenCast portal unavailable. Run with --test.")
            return

        device = "cuda" if torch.cuda.is_available() else "cpu"
        print(f"Device: {device}")
        try:
            model = load_model(args.model, device=device)
        except Exception as exc:
            print(f"Failed to load model: {exc}")
            print("Run with --test to skip capture+model.")
            return
        print(f"Model loaded: {type(model).__name__}")

        session = PortalCapture().select_window()
        if session is None:
            print("Window selection cancelled.")
            return

        hint_w = getattr(session, "width", 0) or 1920
        hint_h = getattr(session, "height", 0) or 1080
        stream = CaptureStream(session.fd, session.node_id,
                               hint_w, hint_h, capture_interval=0.0)
        stream.start()

        first = None
        deadline = time.time() + 10.0
        while time.time() < deadline:
            f = stream.get_frame()
            if f is not None:
                first = f
                break
            if getattr(stream, "window_invalid", False):
                print("Window closed before first frame.")
                stream.stop(); session.close()
                return
            time.sleep(0.01)

        if first is None:
            print("Timed out waiting for first frame.")
            stream.stop(); session.close()
            return

        cap_h, cap_w = first.shape[:2]
        print(f"Capture: {cap_w}x{cap_h}")
        print(f"Preset {settings['preset'] + 1}/10 = "
              f"{presets[settings['preset']][0]}x{presets[settings['preset']][1]}")

        def render_capture():
            nonlocal cap_w, cap_h
            f = first
            fps_tracker = FPSTracker()
            while key_listener.running:
                try:
                    if f is None:
                        f = stream.get_frame()
                        if f is None:
                            if getattr(stream, "window_invalid", False):
                                print("Capture ended.")
                                QMetaObject.invokeMethod(
                                    app, "quit", Qt.QueuedConnection)
                                return
                            time.sleep(0.002)
                            continue
                    bgr = (cv2.cvtColor(f, cv2.COLOR_BGRA2BGR)
                           if f.ndim == 3 and f.shape[2] == 4 else f)
                    f = None

                    fh, fw = bgr.shape[:2]
                    if (fw, fh) != (cap_w, cap_h):
                        cap_w, cap_h = fw, fh
                        print(f"Capture size -> {cap_w}x{cap_h}")

                    pw, ph = presets[settings["preset"]]
                    model_in = cv2.resize(bgr, (pw, ph),
                                          interpolation=cv2.INTER_LINEAR)
                    enhanced = neural_render_raw(model_in, model, device)
                    display = cv2.resize(enhanced, (mon_w, mon_h),
                                         interpolation=cv2.INTER_LINEAR)

                    inten = settings["intensity"]
                    if inten <= 0.0:
                        display = cv2.resize(bgr, (mon_w, mon_h),
                                             interpolation=cv2.INTER_LINEAR)
                    elif inten < 1.0:
                        orig = cv2.resize(bgr, (mon_w, mon_h),
                                          interpolation=cv2.INTER_LINEAR)
                        display = cv2.addWeighted(
                            orig, 1.0 - inten, display, inten, 0.0)

                    with last_key_lock:
                        lk = (last_key_info["desc"]
                              if time.time() - last_key_info["time"] < 3.0
                              else None)

                    fps_tracker.update()
                    draw_hud(display, fps_tracker.fps(),
                             (cap_w, cap_h), (mon_w, mon_h),
                             presets, settings, lk)
                    overlay.set_frame(display)
                    time.sleep(0.001)
                except Exception:
                    traceback.print_exc()
                    time.sleep(0.05)

        threading.Thread(target=render_capture, daemon=True).start()

    try:
        app.exec_()
    finally:
        save_settings(settings)
        key_listener.stop()
        try: stream.stop()
        except Exception: pass
        try: session.close()
        except Exception: pass


if __name__ == "__main__":
    main()
