"""CamStream for Windows: finds your iPhone on the network, receives the HEVC stream
and exposes it as a virtual webcam ("Unity Video Capture") for Zoom, Discord, Chrome, OBS, etc."""
import collections
import io
import json
import os
import queue
import socket
import subprocess
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

import av
import customtkinter as ctk
import numpy as np
import pyvirtualcam
from PIL import Image
from zeroconf import ServiceBrowser, ServiceListener, Zeroconf

SERVICE = "_camstream._tcp.local."
DEFAULT_PORT = 5000
UC_URL = "https://github.com/schellingb/UnityCapture/archive/refs/heads/master.zip"
DATA_DIR = Path(os.environ.get("PROGRAMDATA", "C:/ProgramData")) / "CamStream"
DEFAULT_MBPS = {(1080, 30): 15, (1080, 60): 25, (2160, 30): 40, (2160, 60): 70}

BAT = (
    "@echo off\r\n"
    '>"%~dp0result.txt" echo started\r\n'
    '"%windir%\\System32\\regsvr32.exe" {flag}/s "%~dp0UnityCaptureFilter64.dll"\r\n'
    '>>"%~dp0result.txt" echo 64=%errorlevel%\r\n'
    '"%windir%\\SysWOW64\\regsvr32.exe" {flag}/s "%~dp0UnityCaptureFilter32.dll"\r\n'
    '>>"%~dp0result.txt" echo 32=%errorlevel%\r\n'
)

GREEN, ORANGE, RED, GRAY = "#2ecc71", "#f39c12", "#e74c3c", "#8a8a8a"


# --------------------------------------------------------------------------- virtual camera
def open_camera(w, h, fps):
    try:
        return pyvirtualcam.Camera(width=w, height=h, fps=fps, backend="unitycapture")
    except Exception as first:
        try:
            return pyvirtualcam.Camera(width=w, height=h, fps=fps)  # e.g. OBS virtual cam if present
        except Exception:
            raise RuntimeError(f"Virtual camera unavailable: {first}") from first


def check_vcam():
    """Really tries to open the Unity Capture device. Returns (ok, message)."""
    try:
        cam = pyvirtualcam.Camera(width=640, height=480, fps=30, backend="unitycapture")
        dev = cam.device
        cam.close()
        return True, dev
    except Exception as e:
        return False, str(e)


def run_elevated(path):
    """Runs a file as admin and WAITS for it to finish (UAC prompt appears)."""
    ps = f"Start-Process -FilePath '{path}' -Verb RunAs -WindowStyle Hidden -Wait"
    return subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
        capture_output=True, text=True, stdin=subprocess.DEVNULL,
        creationflags=0x08000000, timeout=180)


# --------------------------------------------------------------------------- discovery
class Finder(ServiceListener):
    def __init__(self):
        self.found = {}

    def _update(self, zc, type_, name):
        try:
            info = zc.get_service_info(type_, name, timeout=2000)
            if info:
                v4 = [a for a in info.parsed_addresses() if ":" not in a]
                if v4:
                    self.found[name] = (name.split(".")[0], v4[0], info.port)
        except Exception:
            pass

    def add_service(self, zc, type_, name): self._update(zc, type_, name)
    def update_service(self, zc, type_, name): self._update(zc, type_, name)
    def remove_service(self, zc, type_, name): self.found.pop(name, None)


class Counter:
    """File-like wrapper: counts received bytes and time spent waiting on the network."""
    def __init__(self, f):
        self.f, self.bytes, self.wait = f, 0, 0.0

    def read(self, n=-1):
        t = time.perf_counter()
        d = self.f.read(n)
        self.wait += time.perf_counter() - t
        if d:
            self.bytes += len(d)
        return d


_FAST = {"ok": True}


def to_rgb(frame, w, h):
    if _FAST["ok"]:
        try:
            return frame.reformat(width=w, height=h, format="rgb24",
                                  interpolation="FAST_BILINEAR").to_ndarray()
        except Exception:
            _FAST["ok"] = False
    return frame.reformat(width=w, height=h, format="rgb24").to_ndarray()


# --------------------------------------------------------------------------- streaming thread
class Streamer(threading.Thread):
    """This thread receives + decodes. A second thread feeds the virtual camera at a steady
    frame rate from a small jitter buffer, so uneven network arrival doesn't look like stutter."""

    def __init__(self, app, host, port):
        super().__init__(daemon=True)
        self.app, self.host, self.port = app, host, port
        self.sock = None
        self.stopping = threading.Event()
        self.frames = collections.deque(maxlen=4)
        self.repeats = 0

    def send_settings(self, settings):
        if self.sock:
            try:
                self.sock.sendall((json.dumps(settings) + "\n").encode())
            except OSError:
                pass

    def stop(self):
        self.stopping.set()
        if self.sock:
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                self.sock.close()
            except OSError:
                pass

    def _sender(self):
        app = self.app
        cam, key, last, black, n, starve = None, None, None, None, 0, 0
        try:
            while not self.stopping.is_set():
                w, h, fps = app.out_w, app.out_h, app.out_fps
                if cam is None or key != (w, h, fps):
                    if cam:
                        cam.close()
                    cam = open_camera(w, h, fps)
                    key = (w, h, fps)
                    last = None
                    black = np.zeros((h, w, 3), np.uint8)
                    self.frames.clear()
                    app.log(f"Virtual camera output {w}x{h} @ {fps}fps ({cam.device})")

                # keep ~2 frames buffered so uneven arrival doesn't show up as stutter
                if len(self.frames) >= 2 or (len(self.frames) >= 1 and starve >= 3):
                    last = self.frames.popleft()
                    starve = 0
                else:
                    starve += 1
                    if last is not None:
                        self.repeats += 1
                if last is not None and last.shape[:2] != (h, w):
                    last = None
                cam.send(last if last is not None else black)
                n += 1
                if app.want_preview and n % 6 == 0 and last is not None:
                    step = max(1, w // 640)
                    app.preview_frame = np.ascontiguousarray(last[::step, ::step])
                cam.sleep_until_next_frame()
        except Exception as e:
            if not self.stopping.is_set():
                app.log(f"Virtual camera error: {e}")
                app.set_status("Disconnected", RED)
                self.stop()
        finally:
            if cam:
                try:
                    cam.close()
                except Exception:
                    pass

    def run(self):
        app = self.app
        sender = None
        try:
            app.set_status("Connecting…", ORANGE)
            app.log(f"Connecting to {self.host}:{self.port}")
            s = socket.create_connection((self.host, self.port), timeout=6)
            s.settimeout(None)
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            self.sock = s
            self.send_settings(app.settings)

            sender = threading.Thread(target=self._sender, daemon=True)
            sender.start()

            reader = Counter(s.makefile("rb", buffering=0))
            c = av.open(reader, format="hevc", options={"fflags": "nobuffer", "flags": "low_delay"})
            st = c.streams.video[0]
            threads = 4 if app.settings.get("height", 1080) >= 2160 else 2
            for attr, val in (("thread_type", "AUTO"), ("thread_count", threads)):
                try:
                    setattr(st, attr, val)
                except Exception:
                    pass

            n, conv, first = 0, 0.0, True
            t0, b0, w0, r0 = time.time(), 0, 0.0, 0
            for frame in c.decode(video=0):
                if self.stopping.is_set():
                    break
                if first:
                    first = False
                    app.set_status("Streaming", GREEN)
                    app.log(f"Receiving {frame.width}x{frame.height}")
                t1 = time.perf_counter()
                self.frames.append(to_rgb(frame, app.out_w, app.out_h))
                conv += time.perf_counter() - t1
                n += 1
                now = time.time()
                if now - t0 >= 1:
                    dt = now - t0
                    mbps = (reader.bytes - b0) * 8 / dt / 1e6
                    busy = max(0.0, 100 - (reader.wait - w0) / dt * 100)
                    rep = self.repeats - r0
                    app.msgq.put(("stats", f"{n / dt:.0f} fps in  ·  {mbps:.1f} Mbps  ·  "
                                           f"{frame.width}×{frame.height}  ·  convert {conv / n * 1000:.0f} ms  ·  "
                                           f"busy {busy:.0f}%  ·  repeated {rep}/s"))
                    t0, b0, w0, r0, n, conv = now, reader.bytes, reader.wait, self.repeats, 0, 0.0
        except Exception as e:
            if not self.stopping.is_set():
                if isinstance(e, (ConnectionRefusedError, socket.timeout, TimeoutError)):
                    app.log("Couldn't reach the phone. Is CamStream open on it, on the same network?")
                else:
                    app.log(f"Stopped: {e}")
                app.set_status("Disconnected", RED)
        finally:
            self.stopping.set()
            if self.sock:
                try:
                    self.sock.close()
                except OSError:
                    pass
            if sender:
                sender.join(timeout=3)
            app.msgq.put(("stopped", None))


# --------------------------------------------------------------------------- app
def section(parent, text):
    ctk.CTkLabel(parent, text=text, font=ctk.CTkFont(size=11, weight="bold"),
                 text_color=GRAY).pack(anchor="w", padx=20, pady=(14, 4))


class App(ctk.CTk):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self.title("CamStream")
        self.geometry("1040x720")
        self.resizable(False, False)

        self.msgq = queue.Queue()
        self.streamer = None
        self.test_stop = None
        self.preview_frame = None
        self.want_preview = True
        self.out_w, self.out_h, self.out_fps = 1920, 1080, 30
        self.settings = {}
        self.phones = {}

        self.finder = Finder()
        try:
            self.zc = Zeroconf()
            ServiceBrowser(self.zc, SERVICE, self.finder)
        except Exception:
            self.zc = None

        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        # ---------------- sidebar
        side = ctk.CTkFrame(self, width=340, corner_radius=0)
        side.grid(row=0, column=0, sticky="nsw")
        side.grid_propagate(False)
        side.pack_propagate(False)

        ctk.CTkLabel(side, text="CamStream", font=ctk.CTkFont(size=26, weight="bold")).pack(
            anchor="w", padx=20, pady=(20, 0))
        self.pill = ctk.CTkLabel(side, text="● Disconnected", text_color=RED,
                                 font=ctk.CTkFont(size=13, weight="bold"))
        self.pill.pack(anchor="w", padx=20, pady=(2, 0))

        section(side, "PHONE")
        self.phone = ctk.CTkComboBox(side, values=[], width=300)
        self.phone.set("")
        self.phone.pack(padx=20)
        self.btn = ctk.CTkButton(side, text="Connect", height=40, width=300,
                                 font=ctk.CTkFont(size=14, weight="bold"), command=self.toggle)
        self.btn.pack(padx=20, pady=(8, 0))
        self.btn_colors = (self.btn.cget("fg_color"), self.btn.cget("hover_color"))

        section(side, "LENS")
        self.lens_seg = ctk.CTkSegmentedButton(side, values=["0.5x", "1x", "5x"],
                                               command=lambda v: self.apply_changes())
        self.lens_seg.set("1x")
        self.lens_seg.pack(fill="x", padx=20)
        ctk.CTkLabel(side, text="Ultra Wide  ·  Main  ·  Telephoto", text_color=GRAY,
                     font=ctk.CTkFont(size=11)).pack(anchor="w", padx=20, pady=(2, 0))

        section(side, "QUALITY")
        self.res_seg = ctk.CTkSegmentedButton(side, values=["1080p", "4K"], command=self.on_quality)
        self.res_seg.set("1080p")
        self.res_seg.pack(fill="x", padx=20)
        self.fps_seg = ctk.CTkSegmentedButton(side, values=["30 fps", "60 fps"], command=self.on_quality)
        self.fps_seg.set("30 fps")
        self.fps_seg.pack(fill="x", padx=20, pady=(6, 0))

        self.br_label = ctk.CTkLabel(side, text="BITRATE   15 Mbps",
                                     font=ctk.CTkFont(size=11, weight="bold"), text_color=GRAY)
        self.br_label.pack(anchor="w", padx=20, pady=(14, 4))
        self.slider = ctk.CTkSlider(side, from_=5, to=100, number_of_steps=95, command=self.on_slide)
        self.slider.set(15)
        self.slider.pack(fill="x", padx=20)
        self.slider.bind("<ButtonRelease-1>", lambda e: self.apply_changes())

        self.flip_sw = ctk.CTkSwitch(side, text="Flip 180°", command=self.apply_changes)
        self.flip_sw.pack(anchor="w", padx=20, pady=(16, 0))
        self.prev_sw = ctk.CTkSwitch(side, text="Show preview", command=self.on_preview_toggle)
        self.prev_sw.select()
        self.prev_sw.pack(anchor="w", padx=20, pady=(8, 0))

        section(side, "VIRTUAL CAMERA")
        self.vcam_label = ctk.CTkLabel(side, text="Checking…", text_color=GRAY, anchor="w")
        self.vcam_label.pack(anchor="w", padx=20)
        row = ctk.CTkFrame(side, fg_color="transparent")
        row.pack(fill="x", padx=20, pady=(6, 0))
        ctk.CTkButton(row, text="Install", width=90, command=self.install_vcam).pack(side="left")
        ctk.CTkButton(row, text="Remove", width=90, fg_color="#444", hover_color="#555",
                      command=self.remove_vcam).pack(side="left", padx=6)
        self.test_btn = ctk.CTkButton(row, text="Test", width=90, fg_color="#444", hover_color="#555",
                                      command=self.toggle_test)
        self.test_btn.pack(side="left")

        # ---------------- main area
        main = ctk.CTkFrame(self, fg_color="transparent")
        main.grid(row=0, column=1, sticky="nsew", padx=18, pady=18)
        self.preview = ctk.CTkLabel(main, text="No video yet", width=640, height=360,
                                    fg_color="#121212", corner_radius=10, text_color=GRAY)
        self.preview.pack(anchor="w")
        self.stats = ctk.CTkLabel(main, text="", text_color=GRAY, anchor="w")
        self.stats.pack(anchor="w", pady=(6, 10))

        head = ctk.CTkFrame(main, fg_color="transparent")
        head.pack(fill="x")
        ctk.CTkLabel(head, text="LOG", font=ctk.CTkFont(size=11, weight="bold"),
                     text_color=GRAY).pack(side="left")
        ctk.CTkButton(head, text="Copy", width=60, height=22, fg_color="#444", hover_color="#555",
                      command=self.copy_log).pack(side="right")
        self.logbox = ctk.CTkTextbox(main, height=200, width=640, font=ctk.CTkFont(family="Consolas", size=12))
        self.logbox.pack(anchor="w", pady=(4, 0))
        self.logbox.configure(state="disabled")

        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.apply_changes()
        self.log("Open CamStream on your iPhone, pick it above and press Connect.")
        self.after(500, self.refresh_phones)
        self.after(100, self.tick)
        self.after(300, self.refresh_vcam)

    # ---- thread-safe helpers
    def log(self, text):
        self.msgq.put(("log", text))

    def set_status(self, text, color):
        self.msgq.put(("state", (text, color)))

    # ---- controls
    def on_slide(self, v):
        self.br_label.configure(text=f"BITRATE   {int(float(v))} Mbps")

    def on_quality(self, _=None):
        h = 2160 if self.res_seg.get() == "4K" else 1080
        fps = 60 if self.fps_seg.get().startswith("60") else 30
        m = DEFAULT_MBPS[(h, fps)]
        self.slider.set(m)
        self.on_slide(m)
        self.apply_changes()

    def on_preview_toggle(self):
        self.want_preview = bool(self.prev_sw.get())

    def apply_changes(self, *_):
        h = 2160 if self.res_seg.get() == "4K" else 1080
        fps = 60 if self.fps_seg.get().startswith("60") else 30
        self.out_w, self.out_h, self.out_fps = (3840 if h == 2160 else 1920), h, fps
        self.settings = {"lens": self.lens_seg.get(), "height": h, "fps": fps,
                         "mbps": int(self.slider.get()), "flip": bool(self.flip_sw.get())}
        if self.streamer:
            self.streamer.send_settings(self.settings)

    def refresh_phones(self):
        self.phones = {f"{n}  ({ip})": (ip, port) for n, ip, port in list(self.finder.found.values())}
        self.phone.configure(values=list(self.phones))
        if not self.phone.get() and self.phones:
            self.phone.set(next(iter(self.phones)))
        self.after(1500, self.refresh_phones)

    def toggle(self):
        if self.streamer:
            self.streamer.stop()
            return
        if self.test_stop is not None:
            self.test_stop.set()
        text = self.phone.get().strip()
        if text in self.phones:
            host, port = self.phones[text]
        else:
            host, _, p = text.partition(":")
            port = int(p) if p.isdigit() else DEFAULT_PORT
        if not host:
            self.log("Pick your phone from the list, or type its IP address.")
            return
        self.apply_changes()
        self.streamer = Streamer(self, host, port)
        self.streamer.start()
        self.btn.configure(text="Disconnect", fg_color="#c0392b", hover_color="#a93226")

    def copy_log(self):
        self.clipboard_clear()
        self.clipboard_append(self.logbox.get("1.0", "end"))

    # ---- main-thread message pump
    def tick(self):
        try:
            while True:
                kind, val = self.msgq.get_nowait()
                if kind == "log":
                    self.logbox.configure(state="normal")
                    self.logbox.insert("end", time.strftime("%H:%M:%S  ") + val + "\n")
                    self.logbox.see("end")
                    self.logbox.configure(state="disabled")
                elif kind == "state":
                    self.pill.configure(text="● " + val[0], text_color=val[1])
                elif kind == "stats":
                    self.stats.configure(text=val)
                elif kind == "stopped":
                    self.streamer = None
                    self.btn.configure(text="Connect", fg_color=self.btn_colors[0], hover_color=self.btn_colors[1])
                    self.pill.configure(text="● Disconnected", text_color=RED)
                    self.stats.configure(text="")
                    self.preview.configure(image=None, text="No video yet")
                    self.preview_frame = None
                elif kind == "vcam":
                    ok, msg = val
                    if ok:
                        self.vcam_label.configure(text=f"✓ Installed ({msg})", text_color=GREEN)
                    else:
                        self.vcam_label.configure(text="✗ Not installed. Click Install", text_color=ORANGE)
                        self.log(f"Virtual camera check: {msg}")
                elif kind == "test_done":
                    self.test_stop = None
                    self.test_btn.configure(text="Test")
        except queue.Empty:
            pass
        fr = self.preview_frame
        if fr is not None and self.want_preview:
            img = ctk.CTkImage(light_image=Image.fromarray(fr), size=(640, 360))
            self.preview.configure(image=img, text="")
            self._img = img
            self.preview_frame = None
        self.after(100, self.tick)

    # ---- virtual camera install / test
    def refresh_vcam(self):
        if self.streamer or self.test_stop is not None:
            return
        threading.Thread(target=lambda: self.msgq.put(("vcam", check_vcam())), daemon=True).start()

    def install_vcam(self):
        self._vcam_job(install=True)

    def remove_vcam(self):
        self._vcam_job(install=False)

    def _vcam_job(self, install):
        if self.streamer:
            self.log("Disconnect first.")
            return

        def work():
            try:
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                if install:
                    self.log("Downloading virtual camera driver (Unity Capture)…")
                    data = urllib.request.urlopen(UC_URL, timeout=60).read()
                    self.log(f"Downloaded {len(data) // 1024} KB")
                    z = zipfile.ZipFile(io.BytesIO(data))
                    names = z.namelist()
                    found = {}
                    for n in names:
                        base = n.rsplit("/", 1)[-1]
                        if base in ("UnityCaptureFilter32.dll", "UnityCaptureFilter64.dll"):
                            if base not in found or "/Install/" in n:
                                found[base] = n
                    if len(found) < 2:
                        self.log("Archive contents: " + ", ".join(names[:30]))
                        raise RuntimeError("driver DLLs not found in the download")
                    for base, n in found.items():
                        (DATA_DIR / base).write_bytes(z.read(n))
                    self.log("Driver files saved")
                elif not (DATA_DIR / "UnityCaptureFilter64.dll").exists():
                    self.log("Nothing to remove (driver files not found).")
                    return

                bat = DATA_DIR / ("install.bat" if install else "uninstall.bat")
                bat.write_text(BAT.format(flag="" if install else "/u "))
                result = DATA_DIR / "result.txt"
                if result.exists():
                    result.unlink()
                self.log("Waiting for the Windows admin prompt. Click Yes…")
                r = run_elevated(bat)
                if r.returncode != 0:
                    raise RuntimeError("admin prompt was declined or failed: " + (r.stderr or "").strip()[:200])
                txt = result.read_text().strip().replace("\n", "  ") if result.exists() else "no result file"
                self.log(f"regsvr32 results: {txt}  (0 = success)")
                if install:
                    ok, msg = check_vcam()
                    self.msgq.put(("vcam", (ok, msg)))
                    self.log("Virtual camera ready ✓" if ok else f"Still not working: {msg}")
                else:
                    self.msgq.put(("vcam", check_vcam()))
                    self.log("Virtual camera removed")
            except Exception as e:
                self.log(f"Failed: {e}")

        threading.Thread(target=work, daemon=True).start()

    def toggle_test(self):
        if self.streamer:
            self.log("Disconnect first to run the test pattern.")
            return
        if self.test_stop is not None:
            self.test_stop.set()
            return
        self.test_stop = threading.Event()
        self.test_btn.configure(text="Stop")
        threading.Thread(target=self._test_worker, args=(self.test_stop,), daemon=True).start()

    def _test_worker(self, stop):
        cam = None
        try:
            w, h, fps = 1280, 720, 30
            cam = open_camera(w, h, fps)
            self.log(f"Test pattern running on '{cam.device}'. Open Zoom/Discord and pick that camera.")
            cols = [(235, 235, 235), (235, 235, 16), (16, 235, 235), (16, 235, 16),
                    (235, 16, 235), (235, 16, 16), (16, 16, 235)]
            base = np.zeros((h, w, 3), np.uint8)
            bw = w // 7
            for i, c in enumerate(cols):
                base[:int(h * 0.7), i * bw:(i + 1) * bw] = c
            base[int(h * 0.7):] = np.linspace(0, 255, w, dtype=np.uint8)[None, :, None]
            t0 = time.time()
            while not stop.is_set() and time.time() - t0 < 60:
                x = int((time.time() - t0) * 250) % (w - 90)
                f = base.copy()
                f[int(h * 0.78):int(h * 0.78) + 70, x:x + 90] = (255, 0, 0)
                cam.send(f)
                cam.sleep_until_next_frame()
        except Exception as e:
            self.log(f"Test failed: {e}")
        finally:
            if cam:
                cam.close()
            self.log("Test pattern stopped")
            self.msgq.put(("test_done", None))

    def on_close(self):
        if self.streamer:
            self.streamer.stop()
        if self.test_stop is not None:
            self.test_stop.set()
        if self.zc:
            try:
                self.zc.close()
            except Exception:
                pass
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
