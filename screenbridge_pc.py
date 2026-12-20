#!/usr/bin/env python3
"""ScreenBridge (PC) - usa tu telefono Android como segunda pantalla.

La PC captura un monitor, lo codifica en H.264 y lo envia al telefono.
Tambien envia el audio de la PC y puede recibir toques para mover/clicar el mouse.

Novedades de esta version:
  * Activa el monitor virtual (Virtual Display Driver) al conectar y lo desactiva al
    desconectar. Necesita ejecutarse como administrador (hay un boton para reabrirlo).
  * Codifica con la GPU (AMD AMF, NVIDIA NVENC o Intel QSV) si esta disponible; si no, usa la CPU.

Dependencias: pip install av numpy mss soundcard pillow
Ejecutar:     python screenbridge_pc.py
"""
import ctypes
import json
import logging
import os
import queue
import select
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
import webbrowser
from fractions import Fraction
from logging.handlers import RotatingFileHandler
from tkinter import messagebox, ttk

# En Windows hay que declarar el proceso "DPI aware" para que las coordenadas
# del mouse y de la captura sean en pixeles reales.
if sys.platform == "win32":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass

PORT = 7777
T_HELLO, T_CONFIG, T_VIDEO = 0x01, 0x02, 0x03      # PC -> telefono
T_TOUCH, T_KEY = 0x10, 0x11                         # telefono -> PC
T_AUDIO = 0x20                                      # PC -> telefono
AUDIO_RATE = 48000
CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".screenbridge_pc.json")
LOG_PATH = os.path.join(os.path.expanduser("~"), "screenbridge.log")
log = logging.getLogger("screenbridge")


def setup_logging():
    """Registro en ~/screenbridge.log (se rota solo al llegar a 500 KB)."""
    log.setLevel(logging.INFO)
    if not log.handlers:
        h = RotatingFileHandler(LOG_PATH, maxBytes=500_000, backupCount=2, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)


def open_log():
    try:
        os.startfile(LOG_PATH)               # solo Windows
    except Exception:  # noqa: BLE001
        pass
START_CODE = b"\x00\x00\x00\x01"
# True = descartar frames cuando la tablet/cable no da abasto (menos retraso). Ponlo en False para
# enviar siempre todo (util para descartar que el descarte sea el problema).
DROP_ON_BACKLOG = True


# ------------------------------------------------------------------ utilidades

def find_adb():
    """Busca adb en el PATH y en ubicaciones habituales (Android Studio, BlueStacks)."""
    found = shutil.which("adb")
    if found:
        return found
    env = os.environ
    cands = []
    for var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        if env.get(var):
            cands.append(os.path.join(env[var], "platform-tools", "adb.exe"))
    if env.get("LOCALAPPDATA"):
        cands.append(os.path.join(env["LOCALAPPDATA"], "Android", "Sdk", "platform-tools", "adb.exe"))
    cands.append(os.path.join(os.path.expanduser("~"), "Android", "Sdk", "platform-tools", "adb"))
    for pf in (env.get("ProgramFiles"), env.get("ProgramFiles(x86)"), env.get("ProgramW6432")):
        if pf:
            for name in ("BlueStacks_nxt", "BlueStacks_msi5", "BlueStacks"):
                cands.append(os.path.join(pf, name, "HD-Adb.exe"))
    return next((c for c in cands if os.path.isfile(c)), None)


def recv_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("conexion cerrada")
        buf += chunk
    return bytes(buf)


def read_message(sock):
    mtype, length = struct.unpack(">BI", recv_exact(sock, 5))
    return mtype, recv_exact(sock, length)


def split_nals(data):
    """Separa un flujo H.264 Annex-B en unidades NAL (sin start code)."""
    idx, i = [], 0
    while True:
        j = data.find(b"\x00\x00\x01", i)
        if j < 0:
            break
        idx.append(j)
        i = j + 3
    nals = []
    for k, j in enumerate(idx):
        end = idx[k + 1] if k + 1 < len(idx) else len(data)
        nal = data[j + 3:end].rstrip(b"\x00")
        if nal:
            nals.append(nal)
    return nals


def is_keyframe(nals):
    return any((n[0] & 0x1F) == 5 for n in nals)


def extract_config(nals):
    return b"".join(START_CODE + n for n in nals if (n[0] & 0x1F) in (7, 8))


def avcc_to_annexb(extra):
    """Convierte el 'extradata' en formato avcC (SPS/PPS) a Annex-B."""
    try:
        out, pos = b"", 6
        for _ in range(extra[5] & 0x1F):                    # SPS
            ln = struct.unpack(">H", extra[pos:pos + 2])[0]
            out += START_CODE + extra[pos + 2:pos + 2 + ln]
            pos += 2 + ln
        n_pps = extra[pos]
        pos += 1
        for _ in range(n_pps):                              # PPS
            ln = struct.unpack(">H", extra[pos:pos + 2])[0]
            out += START_CODE + extra[pos + 2:pos + 2 + ln]
            pos += 2 + ln
        return out
    except Exception:  # noqa: BLE001
        return b""


def extradata_config(extra):
    """SPS/PPS (Annex-B) a partir del extradata del codificador, sea cual sea su formato."""
    if not extra:
        return b""
    extra = bytes(extra)
    if extra[:3] == b"\x00\x00\x01" or extra[:4] == START_CODE:
        return extract_config(split_nals(extra))
    if extra[0] == 1:
        return avcc_to_annexb(extra)
    return b""


def list_monitors():
    import mss
    with mss.mss() as sct:
        return [(i, m) for i, m in enumerate(sct.monitors) if i > 0]


# -------------------------------------------------------------- cursor / mouse

_ARROW = [
    "X...........", "XX..........", "XWX.........", "XWWX........", "XWWWX.......",
    "XWWWWX......", "XWWWWWX.....", "XWWWWWWX....", "XWWWWWWWX...", "XWWWWWWWWX..",
    "XWWWWWXXXXX.", "XWWXWWX.....", "XWX.XWWX....", "XX..XWWX....", "X....XWWX...",
    ".....XWWX...", "......XX....",
]


def cursor_masks(scale):
    import numpy as np
    black = np.array([[c == "X" for c in row] for row in _ARROW])
    white = np.array([[c == "W" for c in row] for row in _ARROW])
    k = np.ones((scale, scale), dtype=bool)
    return np.kron(black, k), np.kron(white, k)


def draw_cursor(arr, cx, cy, black, white):
    """Dibuja el puntero (la captura de pantalla no lo incluye) en un frame BGRA."""
    H, W = arr.shape[:2]
    if cx < 0 or cy < 0 or cx >= W or cy >= H:
        return
    h, w = black.shape
    y1, x1 = min(cy + h, H), min(cx + w, W)
    region = arr[cy:y1, cx:x1]
    region[black[:y1 - cy, :x1 - cx]] = (0, 0, 0, 255)
    region[white[:y1 - cy, :x1 - cx]] = (255, 255, 255, 255)


def cursor_pos():
    """Posicion global del puntero (solo Windows). None si no se puede."""
    if sys.platform != "win32":
        return None

    class POINT(ctypes.Structure):
        _fields_ = [("x", ctypes.c_long), ("y", ctypes.c_long)]
    p = POINT()
    if ctypes.windll.user32.GetCursorPos(ctypes.byref(p)):
        return p.x, p.y
    return None


class Mouse:
    """Inyecta mouse en la PC. Windows via ctypes; otros sistemas via pyautogui si existe."""

    def __init__(self):
        self.ok = True
        self.pg = None
        if sys.platform != "win32":
            try:
                import pyautogui
                pyautogui.FAILSAFE = False
                self.pg = pyautogui
            except Exception:  # noqa: BLE001
                self.ok = False

    def move(self, x, y):
        if sys.platform == "win32":
            ctypes.windll.user32.SetCursorPos(int(x), int(y))
        elif self.pg:
            self.pg.moveTo(int(x), int(y))

    def button(self, down):
        if sys.platform == "win32":
            ctypes.windll.user32.mouse_event(0x0002 if down else 0x0004, 0, 0, 0, 0)
        elif self.pg:
            (self.pg.mouseDown if down else self.pg.mouseUp)()


# ------------------------------------------------------- deteccion automatica

DISCOVERY_PORT = 7778
APP_ACTIVITY = "com.example.mirrorapk/.MainActivity"
VDD_URL = "https://github.com/VirtualDrivers/Virtual-Display-Driver/releases"
_NOWIN = 0x08000000 if sys.platform == "win32" else 0     # sin ventana de consola


def adb_run(adb, *args, check=True, timeout=20):
    return subprocess.run([adb, *args], check=check, capture_output=True,
                          creationflags=_NOWIN, timeout=timeout)


def adb_devices(adb):
    """Lista (serial, estado) de los dispositivos que ve adb."""
    try:
        out = adb_run(adb, "devices", check=False, timeout=15).stdout.decode(errors="ignore")
    except Exception:  # noqa: BLE001
        return []
    res = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] in ("device", "unauthorized", "offline"):
            res.append((parts[0], parts[1]))
    return res


def discover_lan(targets=None, timeout=1.0):
    """Busca el telefono en la red local con un broadcast UDP. Devuelve su IP o None."""
    if targets is None:
        targets = ["255.255.255.255"]
        try:
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                if not ip.startswith("127."):
                    targets.append(ip.rsplit(".", 1)[0] + ".255")
        except OSError:
            pass
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        s.settimeout(timeout)
        for t in targets:
            try:
                s.sendto(b"SB_DISCOVER", (t, DISCOVERY_PORT))
            except OSError:
                pass
        while True:
            data, addr = s.recvfrom(64)
            log.info("Respuesta de busqueda WiFi de %s: %r", addr[0], data[:40])
            if data.startswith(b"SB_HERE"):
                return addr[0]
    except (socket.timeout, OSError):
        return None
    finally:
        s.close()


def startup_path():
    appdata = os.environ.get("APPDATA")
    if sys.platform != "win32" or not appdata:
        return None
    return os.path.join(appdata, "Microsoft", "Windows", "Start Menu", "Programs", "Startup", "ScreenBridge.cmd")


def is_startup():
    p = startup_path()
    return bool(p and os.path.exists(p))


def set_startup(on):
    p = startup_path()
    if not p:
        return False
    try:
        if on:
            exe = sys.executable
            if exe.lower().endswith("python.exe"):
                exe = exe[:-10] + "pythonw.exe"
            with open(p, "w") as f:
                f.write(f'@echo off\r\nstart "" /min "{exe}" "{os.path.abspath(__file__)}"\r\n')
        elif os.path.exists(p):
            os.remove(p)
        return True
    except OSError:
        return False


VDD_WINGET = "install --id=VirtualDrivers.Virtual-Display-Driver -e"


def install_vdd_admin():
    """Lanza 'winget install' del monitor virtual pidiendo permisos de administrador (UAC).
    Devuelve True si Windows acepto lanzar el comando."""
    if sys.platform != "win32":
        return False
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "winget", VDD_WINGET, None, 1)
    return rc > 32


def open_display_settings():
    try:
        os.startfile("ms-settings:display")      # solo Windows
        return True
    except Exception:  # noqa: BLE001
        return False


# ----------------------------------------- monitor virtual: activar / desactivar

VDD_NAME_RE = "Virtual Display Driver|MTT|IddSample"


def is_admin():
    if sys.platform != "win32":
        return False
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return False


def relaunch_as_admin():
    """Reabre este programa con permisos de administrador (aviso UAC).
    Devuelve el codigo de ShellExecute: mayor que 32 = aceptado; 5 = se cancelo el aviso UAC."""
    if sys.platform != "win32":
        return 0
    params = " ".join(f'"{a}"' for a in [os.path.abspath(__file__)] + sys.argv[1:])
    return int(ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, params,
                                                   os.path.dirname(os.path.abspath(__file__)), 1))


def _powershell(script, timeout=25):
    return subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
                          capture_output=True, creationflags=_NOWIN, timeout=timeout)


def find_vdd_instance():
    """Devuelve (InstanceId, activo) del driver de monitor virtual, o (None, False) si no esta instalado."""
    script = ("Get-PnpDevice -Class Display -ErrorAction SilentlyContinue | "
              f"Where-Object {{ $_.FriendlyName -match '{VDD_NAME_RE}' }} | "
              "Select-Object -First 1 | ForEach-Object { $_.InstanceId + '|' + $_.Status }")
    try:
        out = _powershell(script).stdout.decode(errors="ignore").strip()
    except Exception:  # noqa: BLE001
        return None, False
    if "|" not in out:
        return None, False
    inst, status = out.rsplit("|", 1)
    return inst.strip(), status.strip().upper() == "OK"


def set_vdd_enabled(instance_id, enable):
    """Activa/desactiva el driver con pnputil (requiere administrador). Devuelve (ok, mensaje)."""
    flag = "/enable-device" if enable else "/disable-device"
    try:
        r = subprocess.run(["pnputil", flag, instance_id], capture_output=True,
                           creationflags=_NOWIN, timeout=40)
    except Exception as e:  # noqa: BLE001
        return False, str(e)
    msg = (r.stdout + r.stderr).decode(errors="ignore").strip()
    return r.returncode in (0, 3010), msg


def monitor_geoms():
    try:
        return {(m["left"], m["top"], m["width"], m["height"]) for _, m in list_monitors()}
    except Exception:  # noqa: BLE001
        return set()


def wait_for_new_monitor(before, timeout=15.0):
    """Espera a que aparezca un monitor que no estaba en 'before'. Devuelve su indice (mss) o None."""
    def find():
        for i, m in list_monitors():
            if (m["left"], m["top"], m["width"], m["height"]) not in before:
                return i, (m["left"], m["top"], m["width"], m["height"])
        return None
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            first = find()
        except Exception:  # noqa: BLE001
            first = None
        if first:
            time.sleep(1.0)                  # dejar que Windows termine de acomodar las pantallas
            try:
                again = find()
            except Exception:  # noqa: BLE001
                again = None
            return (again or first)[0]
        time.sleep(0.5)
    return None


def monitor_is_duplicate(monitors, name):
    """True si el monitor elegido ocupa la misma posicion que otro (modo 'duplicar')."""
    sel = next(((i, m) for i, m in monitors if monitor_label(i, m) == name), None)
    if not sel:
        return False
    return any(i != sel[0] and (m["left"], m["top"]) == (sel[1]["left"], sel[1]["top"]) for i, m in monitors)


def pick_monitor_name(monitors, saved=None):
    """Nombre del monitor a usar: el guardado si existe; si no, el ultimo no principal
    (el monitor virtual suele ser el ultimo); si no, el ultimo."""
    names = [monitor_label(i, m) for i, m in monitors]
    if saved in names:
        return saved
    non_primary = [monitor_label(i, m) for i, m in monitors if not m.get("is_primary")]
    if non_primary:
        return non_primary[-1]
    return names[-1] if names else ""


def monitor_label(i, m):
    return f"Monitor {i}: {m['width']}x{m['height']} en ({m['left']},{m['top']})"


# --------------------------------------------------------------- captura

class MssGrabber:
    name = "GDI (mss)"

    def __init__(self, index):
        import mss
        import numpy as np
        self.np = np
        self.sct = mss.mss()
        self.mon = self.sct.monitors[index]

    def grab(self):
        return self.np.array(self.sct.grab(self.mon))        # BGRA

    def close(self):
        try:
            self.sct.close()
        except Exception:  # noqa: BLE001
            pass


class DxcamGrabber:
    """DXGI Desktop Duplication: otro camino distinto a GDI, via GPU."""
    name = "DXGI (dxcam)"

    def __init__(self, index):
        import dxcam
        import mss
        with mss.mss() as s:
            self.mon = s.monitors[index]
        try:
            self.cam = dxcam.create(output_idx=index - 1, output_color="BGRA", processor_backend="numpy")
        except TypeError:
            self.cam = dxcam.create(output_idx=index - 1, output_color="BGRA")
        if self.cam is None:
            raise RuntimeError("dxcam no pudo iniciar")
        self.last = None
        deadline = time.time() + 2
        while self.last is None and time.time() < deadline:
            f = self.cam.grab()
            if f is None:
                time.sleep(0.02)
            else:
                self.last = f
        if self.last is None:
            raise RuntimeError("dxcam no devolvio imagen")
        if self.last.shape[:2] != (self.mon["height"], self.mon["width"]):
            raise RuntimeError("dxcam: el monitor no coincide con el elegido")

    def grab(self):
        f = self.cam.grab()          # None = la pantalla no cambio
        if f is not None:
            self.last = f
        return self.last.copy()

    def close(self):
        try:
            self.cam.release()
        except Exception:  # noqa: BLE001
            pass


class PilGrabber:
    name = "Pillow"

    def __init__(self, index):
        import mss
        import numpy as np
        from PIL import ImageGrab
        self.np, self.ImageGrab = np, ImageGrab
        with mss.mss() as s:
            self.mon = s.monitors[index]

    def grab(self):
        m = self.mon
        img = self.ImageGrab.grab(bbox=(m["left"], m["top"], m["left"] + m["width"], m["top"] + m["height"]),
                                  all_screens=True)
        return self.np.ascontiguousarray(self.np.array(img.convert("RGBA"))[:, :, [2, 1, 0, 3]])  # -> BGRA

    def close(self):
        pass


GRABBERS = {"Auto": [MssGrabber, DxcamGrabber, PilGrabber],
            "GDI (mss)": [MssGrabber, DxcamGrabber, PilGrabber],
            "DXGI (dxcam)": [DxcamGrabber, MssGrabber, PilGrabber],
            "Pillow": [PilGrabber, MssGrabber, DxcamGrabber]}


def open_grabber(classes, index, errors):
    """Abre el primer metodo de captura que funcione. Devuelve (grabber, primer_frame)."""
    for k, cls in enumerate(classes):
        g = None
        try:
            g = cls(index)
            return g, g.grab(), classes[k + 1:]
        except Exception as e:  # noqa: BLE001
            errors.append(f"{cls.name}: {e}")
            if g:
                g.close()
    return None, None, []


# ------------------------------------------------------------- codificador

# (nombre del codificador, etiqueta, [opciones a probar de mas a menos especificas])
GPU_ENCODERS = [
    ("h264_amf", "GPU AMD", [
        {"usage": "ultralowlatency", "quality": "speed", "rc": "cbr", "profile": "constrained_baseline",
         "header_insertion_mode": "idr"},
        {"usage": "ultralowlatency", "quality": "speed", "rc": "cbr", "header_insertion_mode": "idr"},
        {"usage": "ultralowlatency", "quality": "speed", "rc": "cbr"},
        {}]),
    ("h264_nvenc", "GPU NVIDIA", [
        {"preset": "p1", "tune": "ull", "rc": "cbr", "zerolatency": "1"},
        {}]),
    ("h264_qsv", "GPU Intel", [
        {"preset": "veryfast"},
        {}]),
]
ENCODER_CHOICES = ["Auto (GPU si hay)", "CPU (x264)"]


def x264_options(fps, bitrate=0):
    params = f"repeat-headers=1:keyint={fps}:min-keyint={fps}:scenecut=0"
    if bitrate:
        kbps = bitrate // 1000
        # Buffer de control de tasa de ~2 frames: acota el tamano de cada frame (sobre todo los
        # keyframes) para que no se formen rafagas que se encolen en el cable o en la tablet.
        params += f":vbv-maxrate={kbps}:vbv-bufsize={max(100, kbps * 2 // fps)}"
    return {"preset": "ultrafast", "tune": "zerolatency", "profile": "baseline", "x264-params": params}


def make_encoder(av, name, opts, w, h, fps, bitrate, pix):
    ctx = av.CodecContext.create(name, "w")
    ctx.width, ctx.height = w, h
    ctx.pix_fmt = pix
    ctx.time_base = Fraction(1, fps)
    ctx.framerate = Fraction(fps, 1)
    ctx.gop_size = fps
    ctx.bit_rate = bitrate
    if opts:
        ctx.options = dict(opts)
    ctx.open()
    return ctx


def open_encoder(av, mode, w, h, fps, bitrate):
    """Abre el mejor codificador H.264 disponible. Devuelve (contexto, etiqueta, pix_fmt).
    Cada codificador de GPU se prueba con un frame de ensayo antes de usarlo."""
    if not mode.startswith("CPU"):
        for name, label, option_sets in GPU_ENCODERS:
            pix = "nv12" if name == "h264_qsv" else "yuv420p"
            for opts in option_sets:
                try:
                    probe = make_encoder(av, name, opts, w, h, fps, bitrate, pix)
                    test = av.VideoFrame(w, h, pix)
                    test.pts = 0
                    packets = list(probe.encode(test)) + list(probe.encode(None))
                    del probe
                    if not packets:
                        raise RuntimeError("el codificador no produjo salida")
                    return make_encoder(av, name, opts, w, h, fps, bitrate, pix), label, pix
                except Exception:  # noqa: BLE001
                    continue
    ctx = make_encoder(av, "libx264", x264_options(fps, bitrate), w, h, fps, bitrate, "yuv420p")
    return ctx, "CPU (x264)", "yuv420p"


# --------------------------------------------------------------------- sesion

class Session:
    def __init__(self, on_closed, monitor, max_width, fps, send_audio, control, mouse=None,
                 backend="Auto", encoder="Auto (GPU si hay)"):
        self.on_closed = on_closed
        self.monitor_index = monitor
        self.backend = backend
        self.encoder = encoder
        self.grabber_name = ""
        self.encoder_name = ""
        self.max_width = max_width
        self.fps = fps
        self.send_audio = send_audio
        self.control = control
        self.mouse = mouse or Mouse()
        self.sock = None
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.error = None
        self.audio_error = None
        self.size = (0, 0)
        self.mon = None
        self.dropping = False        # descartando frames hasta el proximo keyframe
        self.dropped = 0
        self.force_key = False
        self.key_requested = False

    # -- conexion
    def connect(self, host, usb, adb_target=""):
        """usb=True: usa adb (despierta el telefono, abre la app y hace forward del puerto).
        adb_target: serial del dispositivo, o ip:puerto de un emulador (se hace 'adb connect')."""
        if usb:
            adb = find_adb()
            if not adb:
                raise RuntimeError("No se encontro 'adb'. Instala las platform-tools de Android "
                                   "(o Android Studio) y reinicia el programa.")
            try:
                dev = []
                if adb_target:
                    if ":" in adb_target:
                        adb_run(adb, "connect", adb_target)
                    dev = ["-s", adb_target]
                adb_run(*([adb] + dev + ["shell", "input", "keyevent", "224"]), check=False)   # despertar
                adb_run(*([adb] + dev + ["shell", "am", "start", "-n", APP_ACTIVITY]), check=False)
                adb_run(*([adb] + dev + ["forward", f"tcp:{PORT}", f"tcp:{PORT}"]))
            except subprocess.CalledProcessError as e:
                msg = ((e.stderr or b"") + (e.stdout or b"")).decode(errors="ignore").strip()
                low = msg.lower()
                if "no devices" in low or "not found" in low:
                    raise RuntimeError(
                        "adb no ve ningun celular ni emulador.\n\n"
                        "- Celular real: activa Depuracion USB, usa un cable de DATOS, desbloquea el "
                        "celular y acepta 'Permitir depuracion USB'. Comprueba con 'adb devices' en CMD.\n"
                        "- BlueStacks: activa ADB en su configuracion y escribe 127.0.0.1:5555 "
                        "(o su puerto) en el campo de adb.\n\nDetalle: " + msg)
                if "unauthorized" in low:
                    raise RuntimeError("El celular no autorizo la depuracion USB. Desbloquealo y acepta "
                                       "'Permitir depuracion USB'.\n\nDetalle: " + msg)
                raise RuntimeError("adb fallo: " + msg)
            except subprocess.TimeoutExpired:
                raise RuntimeError("adb no respondio. Revisa que ADB este activo en el telefono/emulador.")
            host = "127.0.0.1"
        if not host:
            raise RuntimeError("Escribe la IP del telefono.")
        last = None
        for _ in range(14 if usb else 1):      # la app puede tardar en abrirse
            try:
                s = socket.create_connection((host, PORT), timeout=8)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                # Buffer de envio pequeno: asi un atraso se nota enseguida (y se descarta) en vez de
                # acumular segundos de video en cola.
                s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 64 * 1024)
                if usb:
                    # adb acepta la conexion aunque la app aun no escuche: comprobar que sigue viva
                    s.settimeout(0.8)
                    try:
                        if s.recv(1, socket.MSG_PEEK) == b"":
                            raise ConnectionError("la app aun no esta lista")
                    except socket.timeout:
                        pass
                s.settimeout(None)
                self.sock = s
                log.info("Socket conectado a %s:%s (usb=%s)", host, PORT, usb)
                return
            except OSError as e:
                last = e
                log.warning("Intento de conexion fallido a %s:%s: %s", host, PORT, e)
                try:
                    s.close()
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(0.5)
        log.error("El celular no responde: %s", last)
        raise RuntimeError(f"El celular no responde. Abre la app MirrorAPK en el celular. ({last})")

    def start(self):
        threading.Thread(target=self._video_loop, daemon=True).start()
        threading.Thread(target=self._read_loop, daemon=True).start()
        if self.send_audio:
            threading.Thread(target=self._audio_loop, daemon=True).start()

    def close(self, reason=None):
        if self.stop.is_set():
            return
        self.stop.set()
        log.info("Sesion cerrada. Motivo: %s", reason or "(normal)")
        if reason and not self.error:
            self.error = reason
        for fn in (lambda: self.sock.shutdown(socket.SHUT_RDWR), lambda: self.sock.close()):
            try:
                fn()
            except Exception:  # noqa: BLE001
                pass
        self.on_closed()

    def send(self, mtype, payload=b""):
        if self.stop.is_set() or not self.sock:
            return
        try:
            with self.lock:
                self.sock.sendall(struct.pack(">BI", mtype, len(payload)) + payload)
        except OSError as e:
            log.warning("Fallo al enviar al telefono: %s", e)
            self.close()

    def send_video(self, key, data):
        """Envia un frame de video, o lo descarta si el telefono/cable no da abasto.
        Tras descartar uno se saltan todos hasta el siguiente keyframe (los intermedios no se
        pueden decodificar sin el anterior) y se pide un keyframe nuevo en cuanto hay espacio."""
        if self.stop.is_set() or not self.sock:
            return
        if not DROP_ON_BACKLOG:
            self.send(T_VIDEO, bytes([1 if key else 0]) + data)
            return
        try:
            # Si ya estamos descartando no se espera; si no, se aguarda un momento por espacio para
            # absorber rafagas pasajeras (un frame grande) sin tirar video innecesariamente.
            writable = bool(select.select([], [self.sock], [], 0 if self.dropping else 0.08)[1])
        except (OSError, ValueError):
            self.close()
            return
        if not writable:
            if not self.dropping:
                log.warning("Telefono/cable saturado: descartando video hasta el proximo keyframe")
            self.dropping = True
            self.dropped += 1
            if key:
                self.key_requested = False      # el keyframe se perdio: hay que pedir otro
            return
        if self.dropping:
            if not key:
                self.dropped += 1
                if not self.key_requested:          # hay espacio otra vez: pedir un keyframe ya
                    self.force_key = self.key_requested = True
                return
            self.dropping = False
            log.info("Video reanudado (%d frames descartados en total)", self.dropped)
        if key:
            self.key_requested = False
        self.send(T_VIDEO, bytes([1 if key else 0]) + data)

    # -- video: captura -> H.264 -> telefono
    def _video_loop(self):
        grabber = None
        try:
            import av
            import numpy as np

            errors = []
            grabber, arr, rest = open_grabber(GRABBERS[self.backend], self.monitor_index, errors)
            if grabber is None:
                raise RuntimeError(
                    "No se pudo capturar la pantalla con ningun metodo:\n- " + "\n- ".join(errors) +
                    "\n\nCausas tipicas: pantalla bloqueada, sesion de Escritorio remoto, un programa "
                    "con permisos de administrador en primer plano, o el driver de video.")
            self.grabber_name = grabber.name
            mon = self.mon = grabber.mon
            sh, sw = arr.shape[:2]
            log.info("Captura: %s, monitor %s, imagen %dx%d", grabber.name, self.monitor_index, sw, sh)
            scale = min(1.0, self.max_width / sw) if self.max_width else 1.0
            w, h = int(sw * scale) // 2 * 2, int(sh * scale) // 2 * 2
            self.size = (w, h)

            bitrate = int(min(12_000_000, max(2_000_000, w * h * self.fps * 0.07)))
            ctx, self.encoder_name, pix = open_encoder(av, self.encoder, w, h, self.fps, bitrate)
            log.info("Codificador: %s (%s), salida %dx%d @ %d fps, %d bps",
                     self.encoder_name, pix, w, h, self.fps, bitrate)
            self.send(T_HELLO, struct.pack(">HH", w, h))
            cfg_cache = b""
            st_frames, st_bytes, st_t, key_logged = 0, 0, time.perf_counter(), False

            black, white = cursor_masks(max(1, round(sh / 1080)))
            period, nxt, n = 1.0 / self.fps, time.perf_counter(), 0
            while not self.stop.is_set():
                if arr is None:
                    try:
                        arr = grabber.grab()
                        if arr.shape[:2] != (sh, sw):
                            raise RuntimeError("cambio el tamano de la pantalla")
                    except Exception as e:  # noqa: BLE001
                        errors.append(f"{grabber.name}: {e}")
                        grabber.close()
                        grabber, arr, rest = open_grabber(rest, self.monitor_index, errors)
                        if grabber is None or arr.shape[:2] != (sh, sw):
                            raise RuntimeError("La captura de pantalla fallo:\n- " + "\n- ".join(errors))
                        self.grabber_name = grabber.name
                        self.mon = mon = grabber.mon
                pos = cursor_pos()
                if pos:
                    draw_cursor(arr, pos[0] - mon["left"], pos[1] - mon["top"], black, white)
                frame = av.VideoFrame.from_ndarray(arr, format="bgra")
                arr = None
                frame = frame.reformat(width=w, height=h, format=pix)
                frame.pts = n
                n += 1
                if self.force_key:
                    self.force_key = False
                    try:
                        from av.video.frame import PictureType
                        frame.pict_type = PictureType.I
                    except Exception:  # noqa: BLE001
                        try:
                            frame.pict_type = "I"
                        except Exception:  # noqa: BLE001
                            pass
                for pkt in ctx.encode(frame):
                    nals = split_nals(bytes(pkt))
                    key = is_keyframe(nals)
                    cfg = extract_config(nals)
                    if cfg:
                        cfg_cache = cfg
                    elif not cfg_cache:                      # algunos codificadores de GPU solo
                        try:                                 # dan SPS/PPS en el extradata
                            cfg_cache = extradata_config(ctx.extradata)
                        except Exception:  # noqa: BLE001
                            pass
                    if key and cfg_cache:
                        self.send(T_CONFIG, cfg_cache)
                    self.send_video(key, bytes(pkt))
                    st_frames += 1
                    st_bytes += pkt.size
                    if key and not key_logged:
                        key_logged = True
                        log.info("Primer keyframe enviado (%d bytes, config SPS/PPS: %d bytes)",
                                 pkt.size, len(cfg_cache))
                now = time.perf_counter()
                if now - st_t >= 5:
                    log.info("Enviando: %d paquetes, %.0f KB/s, %.1f fps, descartados acumulados: %d", st_frames,
                             st_bytes / 1024 / (now - st_t), st_frames / (now - st_t), self.dropped)
                    st_frames, st_bytes, st_t = 0, 0, now
                nxt += period
                delay = nxt - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
                elif delay < -0.5:
                    nxt = time.perf_counter()
        except Exception as e:  # noqa: BLE001
            log.exception("Error en el bucle de video")
            if not self.stop.is_set():
                self.close(f"Error de captura/codificacion: {e}")
        finally:
            if grabber:
                grabber.close()

    # -- toques del telefono -> mouse
    def _read_loop(self):
        try:
            while not self.stop.is_set():
                mtype, payload = read_message(self.sock)
                if mtype == T_TOUCH and len(payload) >= 9 and self.control and self.mon:
                    self.handle_touch(*struct.unpack(">Bff", payload[:9]))
        except (ConnectionError, OSError):
            pass
        finally:
            self.close()

    def handle_touch(self, action, nx, ny):
        mon = self.mon
        x = mon["left"] + min(max(nx, 0.0), 1.0) * (mon["width"] - 1)
        y = mon["top"] + min(max(ny, 0.0), 1.0) * (mon["height"] - 1)
        self.mouse.move(x, y)
        if action == 0:
            self.mouse.button(True)
        elif action == 2:
            self.mouse.button(False)

    # -- audio de la PC -> telefono
    def _audio_loop(self):
        try:
            import numpy as np
            import soundcard as sc
            speaker = sc.default_speaker()
            mic = sc.get_microphone(id=str(speaker.name), include_loopback=True)
            with mic.recorder(samplerate=AUDIO_RATE, channels=2) as rec:
                while not self.stop.is_set():
                    data = rec.record(numframes=960)  # 20 ms
                    pcm = (np.clip(data, -1, 1) * 32767).astype("<i2").tobytes()
                    self.send(T_AUDIO, pcm)
        except Exception as e:  # noqa: BLE001
            if not self.stop.is_set():
                self.audio_error = str(e)


# ------------------------------------------------------------------------ GUI

RES_OPTIONS = {"1280 px (rapido)": 1280, "1600 px": 1600, "1920 px": 1920, "Original": 0}
FPS_OPTIONS = ["30", "45", "60"]
AUTO_INTERVAL_MS = 2500


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("ScreenBridge - telefono como segunda pantalla")
        self.resizable(False, False)
        self.session = None
        self.events = queue.Queue()
        self.monitors = []
        self.paused = False
        self.probing = False
        self.vdd_lock = threading.Lock()
        self.vdd_instance = None
        self.vdd_owned = False          # True si fuimos nosotros quienes activamos el monitor virtual
        cfg = self._load_cfg()
        pad = {"padx": 8, "pady": 3}

        self.big_status = tk.StringVar(value="Iniciando...")
        ttk.Label(self, textvariable=self.big_status, font=("Segoe UI", 13, "bold"),
                  anchor="center", wraplength=460).grid(row=0, column=0, sticky="ew", padx=10, pady=(12, 2))
        self.hint = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.hint, foreground="#a15c00", anchor="center",
                  wraplength=460).grid(row=1, column=0, sticky="ew", padx=10)

        box = ttk.LabelFrame(self, text="Conexion")
        box.grid(row=2, column=0, sticky="ew", padx=10, pady=(8, 4))
        self.auto = tk.BooleanVar(value=cfg.get("auto", True))
        self.minimize = tk.BooleanVar(value=cfg.get("minimize", True))
        self.startup = tk.BooleanVar(value=is_startup())
        self.vdd_auto = tk.BooleanVar(value=cfg.get("vdd_auto", sys.platform == "win32"))
        ttk.Checkbutton(box, text="Conectar automaticamente (cable USB o WiFi)", variable=self.auto,
                        command=self._auto_changed).grid(row=0, column=0, sticky="w", **pad)
        ttk.Checkbutton(box, text="Minimizar esta ventana al conectar", variable=self.minimize
                        ).grid(row=1, column=0, sticky="w", **pad)
        c = ttk.Checkbutton(box, text="Iniciar con Windows", variable=self.startup, command=self._startup_changed)
        c.grid(row=2, column=0, sticky="w", **pad)
        if sys.platform != "win32":
            c.state(["disabled"])
        v = ttk.Checkbutton(box, text="Activar el monitor virtual solo mientras esta conectado",
                            variable=self.vdd_auto, command=self._vdd_auto_changed)
        v.grid(row=3, column=0, sticky="w", **pad)
        if sys.platform != "win32":
            v.state(["disabled"])
        self.btn_admin = ttk.Button(box, text="Reabrir como administrador", command=self.restart_admin)
        self.btn_main = ttk.Button(box, text="Buscar celular", command=self.main_button)
        self.btn_main.grid(row=0, column=1, rowspan=2, padx=10, ipadx=14, ipady=4)

        box2 = ttk.LabelFrame(self, text="Pantalla a enviar")
        box2.grid(row=3, column=0, sticky="ew", padx=10, pady=4)
        ttk.Label(box2, text="Monitor:").grid(row=0, column=0, sticky="w", **pad)
        self.mon_var = tk.StringVar()
        self.mon_combo = ttk.Combobox(box2, textvariable=self.mon_var, state="readonly", width=38)
        self.mon_combo.grid(row=0, column=1, sticky="w", **pad)
        ttk.Button(box2, text="Actualizar", command=self.refresh_monitors).grid(row=0, column=2, **pad)
        self.vdd_warn = ttk.Label(box2, foreground="#a15c00", wraplength=440, justify="left",
                                  text="Solo hay 1 monitor: el celular mostrara una COPIA de tu pantalla. Para tener "
                                       "una pantalla extra instala el monitor virtual (una sola vez).")
        self.vdd_btn = ttk.Frame(box2)
        ttk.Button(self.vdd_btn, text="Instalar monitor virtual", command=self.install_vdd).pack(side="left", padx=(0, 6))
        ttk.Button(self.vdd_btn, text="Pagina del proyecto",
                   command=lambda: webbrowser.open(VDD_URL)).pack(side="left", padx=(0, 6))
        ttk.Button(self.vdd_btn, text="Config. de pantalla",
                   command=open_display_settings).pack(side="left")
        self.dup_warn = ttk.Label(box2, foreground="#a15c00", wraplength=440, justify="left",
                                  text="Windows tiene este monitor en modo DUPLICAR. En 'Config. de pantalla' elige "
                                       "'Extender estas pantallas' para que sea un monitor aparte.")
        ttk.Label(box2, text="Resolucion max.:").grid(row=3, column=0, sticky="w", **pad)
        self.res_var = tk.StringVar(value=cfg.get("res", "1280 px (rapido)"))
        ttk.Combobox(box2, textvariable=self.res_var, values=list(RES_OPTIONS), state="readonly",
                     width=18).grid(row=3, column=1, sticky="w", **pad)
        ttk.Label(box2, text="FPS:").grid(row=4, column=0, sticky="w", **pad)
        self.fps_var = tk.StringVar(value=cfg.get("fps", "30"))
        ttk.Combobox(box2, textvariable=self.fps_var, values=FPS_OPTIONS, state="readonly",
                     width=6).grid(row=4, column=1, sticky="w", **pad)
        ttk.Label(box2, text="Captura:").grid(row=5, column=0, sticky="w", **pad)
        self.cap_var = tk.StringVar(value=cfg.get("capture", "Auto"))
        ttk.Combobox(box2, textvariable=self.cap_var, values=list(GRABBERS), state="readonly",
                     width=18).grid(row=5, column=1, sticky="w", **pad)
        ttk.Label(box2, text="Codificador:").grid(row=7, column=0, sticky="w", **pad)
        self.enc_var = tk.StringVar(value=cfg.get("encoder", ENCODER_CHOICES[0]))
        ttk.Combobox(box2, textvariable=self.enc_var, values=ENCODER_CHOICES, state="readonly",
                     width=18).grid(row=7, column=1, sticky="w", **pad)

        box3 = ttk.LabelFrame(self, text="Opciones")
        box3.grid(row=4, column=0, sticky="ew", padx=10, pady=4)
        self.audio = tk.BooleanVar(value=cfg.get("audio", True))
        self.control = tk.BooleanVar(value=cfg.get("control", True))
        ttk.Checkbutton(box3, text="Enviar el audio de la PC al telefono", variable=self.audio
                        ).grid(row=0, column=0, sticky="w", **pad)
        ttk.Checkbutton(box3, text="Controlar la PC con el toque del telefono", variable=self.control
                        ).grid(row=1, column=0, sticky="w", **pad)
        ttk.Button(box3, text="Abrir registro (log)", command=open_log).grid(row=2, column=0, sticky="w", **pad)

        box4 = ttk.LabelFrame(self, text="Conexion manual (opcional)")
        box4.grid(row=5, column=0, sticky="ew", padx=10, pady=4)
        ttk.Label(box4, text="IP del telefono:").grid(row=0, column=0, sticky="w", **pad)
        self.ip = tk.StringVar(value=cfg.get("ip", ""))
        ttk.Entry(box4, textvariable=self.ip, width=20).grid(row=0, column=1, sticky="w", **pad)
        self.usb = tk.BooleanVar(value=cfg.get("usb", False))
        ttk.Checkbutton(box4, text="USB / emulador (adb)", variable=self.usb).grid(row=1, column=0, sticky="w", **pad)
        self.adb_target = tk.StringVar(value=cfg.get("adb_target", ""))
        ttk.Entry(box4, textvariable=self.adb_target, width=20).grid(row=1, column=1, sticky="w", **pad)
        ttk.Label(box4, text="(BlueStacks: 127.0.0.1:5555)", foreground="#777").grid(row=1, column=2, sticky="w")
        ttk.Button(box4, text="Conectar", command=self.manual_connect).grid(row=0, column=2, **pad)

        self.status = tk.StringVar(value="Desconectado")
        ttk.Label(self, textvariable=self.status, relief="sunken", anchor="w",
                  padding=4).grid(row=6, column=0, sticky="ew", pady=(6, 0))

        self.refresh_monitors(select=cfg.get("monitor"))
        self._vdd_auto_changed()
        self._update_main_button()
        self.protocol("WM_DELETE_WINDOW", self._quit)
        self.after(300, self._tick)
        self.after(500, self._auto_tick)

    # -- configuracion
    def _load_cfg(self):
        try:
            with open(CONFIG_PATH) as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _save_cfg(self):
        try:
            with open(CONFIG_PATH, "w") as f:
                json.dump({"ip": self.ip.get(), "usb": self.usb.get(), "adb_target": self.adb_target.get(),
                           "res": self.res_var.get(), "fps": self.fps_var.get(), "audio": self.audio.get(),
                           "control": self.control.get(), "monitor": self.mon_var.get(),
                           "capture": self.cap_var.get(), "encoder": self.enc_var.get(),
                           "auto": self.auto.get(), "minimize": self.minimize.get(),
                           "vdd_auto": self.vdd_auto.get()}, f)
        except OSError:
            pass

    def refresh_monitors(self, select=None):
        try:
            self.monitors = list_monitors()
        except Exception as e:  # noqa: BLE001
            self.monitors = []
            self.hint.set(f"No se pudieron leer los monitores: {e}")
        names = [monitor_label(i, m) for i, m in self.monitors]
        self.mon_combo["values"] = names
        self.mon_var.set(pick_monitor_name(self.monitors, select or self.mon_var.get()))
        # Con el monitor virtual automatico es normal ver 1 solo monitor mientras no hay conexion
        if len(names) <= 1 and not self.vdd_auto.get():
            self.vdd_warn.grid(row=1, column=0, columnspan=3, sticky="w", padx=8, pady=2)
            self.vdd_btn.grid(row=2, column=0, columnspan=3, sticky="w", padx=8, pady=2)
        else:
            self.vdd_warn.grid_remove()
            self.vdd_btn.grid_remove()
        if monitor_is_duplicate(self.monitors, self.mon_var.get()):
            self.dup_warn.grid(row=6, column=0, columnspan=3, sticky="w", padx=8, pady=2)
        else:
            self.dup_warn.grid_remove()

    def install_vdd(self):
        if sys.platform != "win32":
            messagebox.showinfo("Monitor virtual", "Esta funcion es solo para Windows.")
            return
        if not messagebox.askyesno(
                "Instalar monitor virtual",
                "Se va a ejecutar, con permisos de administrador:\n\n    winget " + VDD_WINGET +
                "\n\nInstala el controlador de codigo abierto 'Virtual Display Driver' (VirtualDrivers).\n"
                "Necesitas tener Visual C++ Redistributable instalado.\n\n¿Continuar?"):
            return
        if install_vdd_admin():
            self.hint.set("Instalando el monitor virtual... cuando termine pulsa 'Actualizar' (o espera unos segundos).")
        else:
            messagebox.showerror("Monitor virtual",
                                 "No se pudo lanzar winget. Descarga el instalador desde la pagina del proyecto "
                                 "y usa la app Virtual Driver Control (boton Install).")
            webbrowser.open(VDD_URL)

    def _startup_changed(self):
        if not set_startup(self.startup.get()):
            self.startup.set(not self.startup.get())
            messagebox.showerror("Iniciar con Windows", "No se pudo cambiar el inicio automatico.")

    # -- monitor virtual automatico
    def _vdd_auto_changed(self):
        if self.vdd_auto.get() and sys.platform == "win32" and not is_admin():
            self.btn_admin.grid(row=3, column=1, padx=10)
            self.hint.set("Para activar el monitor virtual automaticamente hay que abrir ScreenBridge "
                          "como administrador.")
        else:
            self.btn_admin.grid_remove()
            if self.hint.get().startswith("Para activar el monitor virtual"):
                self.hint.set("")
        self.refresh_monitors(select=self.mon_var.get())

    def restart_admin(self):
        self._save_cfg()
        rc = relaunch_as_admin()
        if rc > 32:
            self._quit()
        else:
            messagebox.showerror(
                "Administrador",
                f"Windows no permitio reabrir el programa como administrador (codigo {rc}).\n\n"
                "Si cancelaste el aviso de Windows, vuelve a intentarlo y pulsa 'Si'.\n"
                "Si no, abre PowerShell con clic derecho > 'Ejecutar como administrador' y ejecuta:\n"
                f'python "{os.path.abspath(__file__)}"')

    def _vdd_prepare(self):
        """(Hilo de trabajo) Activa el monitor virtual y devuelve el indice del monitor nuevo,
        o None si ya estaba activo y hay que usar el monitor elegido en la lista."""
        with self.vdd_lock:
            if not is_admin():
                raise RuntimeError(
                    "Para activar el monitor virtual automaticamente, ScreenBridge debe ejecutarse como "
                    "administrador. Pulsa 'Reabrir como administrador' o desmarca esa opcion.")
            inst, enabled = find_vdd_instance()
            if not inst:
                raise RuntimeError(
                    "No se encontro el driver 'Virtual Display Driver'. Instalalo (boton 'Instalar monitor "
                    "virtual') o desmarca 'Activar el monitor virtual solo mientras esta conectado'.")
            self.vdd_instance = inst
            log.info("Driver de monitor virtual: %s (activo=%s)", inst, enabled)
            if enabled:                      # ya estaba activo: no lo tocamos ni lo apagamos despues
                self.vdd_owned = False
                return None
            before = monitor_geoms()
            ok, msg = set_vdd_enabled(inst, True)
            log.info("Activar monitor virtual: ok=%s %s", ok, msg[:200])
            if not ok:
                raise RuntimeError("No se pudo activar el monitor virtual:\n" + msg)
            self.vdd_owned = True
            idx = wait_for_new_monitor(before)
            log.info("Monitor virtual nuevo: indice %s", idx)
            if idx is None:
                raise RuntimeError(
                    "El driver se activo, pero no aparecio ningun monitor nuevo. Abre Virtual Driver Control "
                    "y deja 'Virtual displays' en 1.")
            return idx

    def _vdd_release(self, wait=False):
        """Desactiva el monitor virtual si lo activamos nosotros."""
        def job():
            with self.vdd_lock:
                if self.vdd_owned and self.vdd_instance:
                    ok, msg = set_vdd_enabled(self.vdd_instance, False)
                    log.info("Desactivar monitor virtual: ok=%s %s", ok, msg[:200])
                    self.vdd_owned = False
        if wait:
            job()
        else:
            threading.Thread(target=job, daemon=True).start()

    # -- estado / botones
    def _update_main_button(self):
        if self.session:
            self.btn_main.configure(text="Desconectar", state="normal")
        elif self.paused or not self.auto.get():
            self.btn_main.configure(text="Buscar celular", state="normal")
        else:
            self.btn_main.configure(text="Pausar", state="normal")

    def _auto_changed(self):
        self.paused = False
        self._update_main_button()
        if self.auto.get():
            self.big_status.set("Buscando celular (USB / WiFi)...")

    def main_button(self):
        if self.session:                       # desconectar y pausar la busqueda automatica
            self.paused = True
            self._disconnect("Desconectado (pausado)")
        elif self.paused or not self.auto.get():   # reanudar
            self.paused = False
            self.auto.set(True)
            self.big_status.set("Buscando celular (USB / WiFi)...")
        else:                                  # pausar busqueda
            self.paused = True
            self.big_status.set("Busqueda en pausa")
        self._update_main_button()

    # -- busqueda automatica
    def _auto_tick(self):
        if len(self.monitors) <= 1 and not self.session:
            self.refresh_monitors()
        if self.auto.get() and not self.paused and not self.session and not self.probing:
            self.probing = True
            if not self.big_status.get().startswith("Buscando"):
                self.big_status.set("Buscando celular (USB / WiFi)...")
            threading.Thread(target=self._probe, args=(self.adb_target.get().strip(),), daemon=True).start()
        self.after(AUTO_INTERVAL_MS, self._auto_tick)

    def _probe(self, target):
        # OJO: aqui no se leen variables de Tk (este no es el hilo principal)
        found, hint = None, ""
        try:
            adb = find_adb()
            if adb:
                if target and ":" in target:
                    adb_run(adb, "connect", target, check=False, timeout=8)
                devs = adb_devices(adb)
                ready = [sn for sn, st in devs if st == "device"]
                if ready:
                    found = ("usb", ready[0])
                elif any(st == "unauthorized" for _, st in devs):
                    hint = "Acepta 'Permitir depuracion USB' en la pantalla del celular."
            else:
                hint = "No se encontro adb: solo se buscara por WiFi."
            if not found:
                ip = discover_lan()
                if ip:
                    found = ("lan", ip)
        except Exception as e:  # noqa: BLE001
            hint = f"Error al buscar: {e}"
        finally:
            if found:
                log.info("Dispositivo encontrado: %s", found)
            self.events.put(("probe", found, hint))

    # -- conexion
    def manual_connect(self):
        if self.session:
            return
        self.paused = True            # la conexion manual no debe pelear con la automatica
        self._connect(self.ip.get().strip(), self.usb.get(), self.adb_target.get().strip(), auto=False)

    def _connect(self, host, usb, target, auto):
        self.refresh_monitors(select=self.mon_var.get())
        names = list(self.mon_combo["values"])
        use_vdd = self.vdd_auto.get() and sys.platform == "win32"
        mon_index = None
        if self.mon_var.get() in names:
            mon_index = self.monitors[names.index(self.mon_var.get())][0]
        if mon_index is None and not use_vdd:
            messagebox.showerror("Monitor", "No hay un monitor seleccionado.")
            return
        sess = Session(on_closed=lambda: self.events.put(("closed", sess)), monitor=mon_index or 1,
                       max_width=RES_OPTIONS[self.res_var.get()], fps=int(self.fps_var.get()),
                       send_audio=self.audio.get(), control=self.control.get(), backend=self.cap_var.get(),
                       encoder=self.enc_var.get())
        sess.auto = auto
        sess.mode = "USB" if usb else f"WiFi ({host})"
        log.info("Conectando: modo=%s host=%r adb_target=%r monitor_virtual_auto=%s codificador=%r captura=%r",
                 sess.mode, host, target, use_vdd, self.enc_var.get(), self.cap_var.get())
        self.session = sess
        self.big_status.set("Conectando...")
        self.status.set("Conectando...")
        self._update_main_button()

        def work():
            try:
                if use_vdd:
                    self.events.put(("note", sess, "Activando el monitor virtual..."))
                    idx = self._vdd_prepare()
                    if idx:
                        sess.monitor_index = idx
                sess.connect(host, usb, target)
                sess.start()
                self.events.put(("connected", sess))
            except Exception as e:  # noqa: BLE001
                log.error("Fallo al conectar: %s", e)
                self.events.put(("error", sess, str(e)))
        threading.Thread(target=work, daemon=True).start()

    def _disconnect(self, msg, release_wait=False):
        sess, self.session = self.session, None
        if sess:
            sess.stop.set()
            for fn in (lambda: sess.sock.shutdown(socket.SHUT_RDWR), lambda: sess.sock.close()):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    pass
        self._vdd_release(wait=release_wait)       # apaga el monitor virtual si lo activamos nosotros
        self.status.set(msg)
        self.big_status.set(msg)
        self._update_main_button()

    def _tick(self):
        try:
            while True:
                ev = self.events.get_nowait()
                if ev[0] == "probe":
                    self.probing = False
                    found, hint = ev[1], ev[2]
                    self.hint.set(hint)
                    if found and not self.session and self.auto.get() and not self.paused:
                        mode, value = found
                        self._connect("" if mode == "usb" else value, mode == "usb",
                                      value if mode == "usb" else "", auto=True)
                    continue
                if ev[1] is not self.session:
                    continue
                if ev[0] == "note":
                    self.status.set(ev[2])
                elif ev[0] == "connected":
                    self._save_cfg()
                    self.big_status.set(f"Conectado por {ev[1].mode}")
                    self.status.set("Enviando pantalla...")
                    self.hint.set("")
                    self._update_main_button()
                    self.after(1500, self._show_backend)
                    if self.minimize.get():
                        self.after(2500, self.iconify)
                elif ev[0] == "error":
                    auto = getattr(ev[1], "auto", False)
                    self._disconnect("Buscando celular (USB / WiFi)..." if auto else "Error de conexion")
                    self.hint.set(ev[2][:200] if auto else "")
                    if not auto:
                        messagebox.showerror("No se pudo conectar", ev[2])
                elif ev[0] == "closed":
                    reason = ev[1].error
                    self._disconnect("Celular desconectado. Buscando..." if not self.paused else "Desconectado")
                    if reason:                      # error de captura: no insistir en bucle
                        self.paused = True
                        self._update_main_button()
                        self.big_status.set("Detenido por un error")
                        self.deiconify()
                        messagebox.showerror("ScreenBridge", reason)
        except queue.Empty:
            pass
        s = self.session
        if s and s.audio_error:
            self.status.set("Enviando pantalla · audio no disponible: " + s.audio_error[:70])
            s.audio_error = None
        self.after(300, self._tick)

    def _show_backend(self):
        s = self.session
        if s and s.grabber_name:
            self.status.set(f"Enviando pantalla ({s.grabber_name} · {s.encoder_name})")

    def _quit(self):
        self._disconnect("", release_wait=True)
        self.destroy()


if __name__ == "__main__":
    try:
        import av, mss, numpy  # noqa: F401,E401
    except ImportError as e:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror("Faltan dependencias", f"{e}\n\nInstala con:\npip install av numpy mss soundcard pillow")
        sys.exit(1)
    setup_logging()
    try:
        import av as _av
        log.info("ScreenBridge iniciado. Python %s, PyAV %s, admin=%s",
                 sys.version.split()[0], getattr(_av, "__version__", "?"), is_admin())
    except Exception:  # noqa: BLE001
        pass
    App().mainloop()