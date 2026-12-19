"""Lapiz para ScreenBridge: inyecta un lapiz sintetico de Windows (Windows Ink).

Usa CreateSyntheticPointerDevice / InjectSyntheticPointerInput de user32 (Windows 10 version
1809 o superior). No necesita instalar ningun driver. Da presion e inclinacion a programas
que aceptan Windows Ink (Krita, Photoshop con Windows Ink, Clip Studio, OneNote, Paint...).
Si no esta disponible, el lapiz se comporta como un mouse.
"""
import ctypes
import logging
import sys

log = logging.getLogger("screenbridge")

PT_PEN = 3
POINTER_FEEDBACK_DEFAULT = 1

POINTER_FLAG_NEW = 0x00000001
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_FIRSTBUTTON = 0x00000010
POINTER_FLAG_PRIMARY = 0x00002000
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000

PEN_FLAG_BARREL = 0x00000001
PEN_FLAG_INVERTED = 0x00000002
PEN_FLAG_ERASER = 0x00000004
PEN_MASK_PRESSURE = 0x00000001
PEN_MASK_TILT_X = 0x00000004
PEN_MASK_TILT_Y = 0x00000008

# acciones del protocolo (telefono -> PC)
A_DOWN, A_MOVE, A_UP, A_HOVER, A_LEAVE = 0, 1, 2, 3, 4
F_BARREL, F_ERASER = 1, 2


# Tipos de tamano fijo (iguales a los de Windows; asi se pueden revisar tambien fuera de Windows)
DWORD = UINT = ctypes.c_uint32
INT = ctypes.c_int32
HANDLE = HWND = ctypes.c_void_p


class POINT(ctypes.Structure):
    _fields_ = [("x", ctypes.c_int32), ("y", ctypes.c_int32)]


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_int32), ("top", ctypes.c_int32),
                ("right", ctypes.c_int32), ("bottom", ctypes.c_int32)]


class POINTER_INFO(ctypes.Structure):
    _fields_ = [("pointerType", DWORD), ("pointerId", UINT),
                ("frameId", UINT), ("pointerFlags", DWORD),
                ("sourceDevice", HANDLE), ("hwndTarget", HWND),
                ("ptPixelLocation", POINT), ("ptHimetricLocation", POINT),
                ("ptPixelLocationRaw", POINT), ("ptHimetricLocationRaw", POINT),
                ("dwTime", DWORD), ("historyCount", UINT),
                ("InputData", INT), ("dwKeyStates", DWORD),
                ("PerformanceCount", ctypes.c_uint64), ("ButtonChangeType", DWORD)]


class POINTER_PEN_INFO(ctypes.Structure):
    _fields_ = [("pointerInfo", POINTER_INFO), ("penFlags", DWORD),
                ("penMask", DWORD), ("pressure", UINT),
                ("rotation", UINT), ("tiltX", INT), ("tiltY", INT)]


class POINTER_TOUCH_INFO(ctypes.Structure):      # solo para que la union tenga el tamano correcto
    _fields_ = [("pointerInfo", POINTER_INFO), ("touchFlags", DWORD),
                ("touchMask", DWORD), ("rcContact", RECT),
                ("rcContactRaw", RECT), ("orientation", UINT),
                ("pressure", UINT)]


class _INFO_UNION(ctypes.Union):
    _fields_ = [("touchInfo", POINTER_TOUCH_INFO), ("penInfo", POINTER_PEN_INFO)]


class POINTER_TYPE_INFO(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", DWORD), ("u", _INFO_UNION)]


class PenInjector:
    """inject(...) devuelve False si el lapiz de Windows no esta disponible (usar el mouse)."""

    def __init__(self):
        self.available = False
        self.dev = None
        self.in_range = False
        self.in_contact = False
        self.error = ""
        if sys.platform != "win32":
            self.error = "solo Windows"
            return
        try:
            user32 = ctypes.windll.user32
            self._create = user32.CreateSyntheticPointerDevice
            self._create.restype = HANDLE
            self._create.argtypes = [DWORD, ctypes.c_uint32, DWORD]
            self._inject = user32.InjectSyntheticPointerInput
            self._inject.restype = ctypes.c_int
            self._inject.argtypes = [HANDLE, ctypes.POINTER(POINTER_TYPE_INFO), UINT]
            self._destroy = user32.DestroySyntheticPointerDevice
            self._destroy.restype = None
            self._destroy.argtypes = [HANDLE]
            self.dev = self._create(PT_PEN, 1, POINTER_FEEDBACK_DEFAULT)
            if not self.dev:
                self.error = f"CreateSyntheticPointerDevice fallo (error {ctypes.GetLastError()})"
                return
            self.available = True
        except (AttributeError, OSError) as e:
            self.error = f"Windows sin API de lapiz sintetico (necesita Windows 10 1809+): {e}"

    def close(self):
        if self.dev:
            try:
                self._destroy(self.dev)
            except Exception:  # noqa: BLE001
                pass
            self.dev = None
        self.available = False

    def _send(self, x, y, flags, penflags, pressure, tilt_x, tilt_y):
        info = POINTER_TYPE_INFO()
        info.type = PT_PEN
        pen = info.penInfo
        pi = pen.pointerInfo
        pi.pointerType = PT_PEN
        pi.pointerId = 0
        pi.pointerFlags = flags
        pi.ptPixelLocation.x = int(round(x))
        pi.ptPixelLocation.y = int(round(y))
        pen.penFlags = penflags
        pen.penMask = PEN_MASK_PRESSURE | PEN_MASK_TILT_X | PEN_MASK_TILT_Y
        pen.pressure = max(0, min(1024, int(pressure * 1024)))
        pen.tiltX = max(-90, min(90, int(tilt_x)))
        pen.tiltY = max(-90, min(90, int(tilt_y)))
        if not self._inject(self.dev, ctypes.byref(info), 1):
            self.error = f"InjectSyntheticPointerInput fallo (error {ctypes.GetLastError()})"
            log.warning(self.error)
            return False
        return True

    def inject(self, action, x, y, pressure, tilt_x, tilt_y, barrel=False, eraser=False):
        """x, y: pixeles de pantalla (coordenadas del escritorio virtual de Windows).
        pressure: 0..1. tilt_x, tilt_y: grados -90..90."""
        if not self.available:
            return False
        penflags = (PEN_FLAG_BARREL if barrel else 0) | ((PEN_FLAG_INVERTED | PEN_FLAG_ERASER) if eraser else 0)
        ok = True
        if action == A_LEAVE:
            if self.in_contact:                                   # soltar antes de salir
                ok = self._send(x, y, POINTER_FLAG_UP | POINTER_FLAG_INRANGE, penflags, 0, tilt_x, tilt_y)
                self.in_contact = False
            if self.in_range:
                ok = self._send(x, y, POINTER_FLAG_UPDATE, penflags, 0, tilt_x, tilt_y) and ok
                self.in_range = False
            return ok
        base = POINTER_FLAG_INRANGE | POINTER_FLAG_PRIMARY
        if not self.in_range:                                      # primer evento: el lapiz entra en rango
            ok = self._send(x, y, POINTER_FLAG_NEW | base, penflags, 0, tilt_x, tilt_y)
            self.in_range = True
        if action == A_DOWN:
            if not self.in_contact:
                ok = self._send(x, y, POINTER_FLAG_DOWN | POINTER_FLAG_INCONTACT | POINTER_FLAG_FIRSTBUTTON | base,
                                penflags, pressure, tilt_x, tilt_y) and ok
                self.in_contact = True
        elif action == A_MOVE:
            if self.in_contact:
                ok = self._send(x, y, POINTER_FLAG_UPDATE | POINTER_FLAG_INCONTACT | POINTER_FLAG_FIRSTBUTTON | base,
                                penflags, pressure, tilt_x, tilt_y) and ok
            else:
                ok = self._send(x, y, POINTER_FLAG_UPDATE | base, penflags, 0, tilt_x, tilt_y) and ok
        elif action == A_UP:
            if self.in_contact:
                ok = self._send(x, y, POINTER_FLAG_UP | base, penflags, 0, tilt_x, tilt_y) and ok
                self.in_contact = False
        elif action == A_HOVER:
            ok = self._send(x, y, POINTER_FLAG_UPDATE | base, penflags, 0, tilt_x, tilt_y) and ok
        return ok
