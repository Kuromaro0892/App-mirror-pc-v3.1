"""Codificacion de video de ScreenBridge: tiles que cambiaron + compresion LZ4.

La imagen se divide en cuadros de TILE x TILE pixeles. En cada cuadro de video solo se
envian los cuadros que cambiaron respecto al ultimo enviado, comprimidos con LZ4. Una
pantalla de escritorio casi no cambia de un cuadro al siguiente, asi que el ancho de banda
es bajo cuando no hay mucho movimiento y no se pierde nada de calidad (salvo el paso opcional
de 32 a 16 bits de color).

Formato de cada mensaje T_FRAME (lo lee FrameAssembler.java en el telefono):
    flags(u8)  bit0 = ultimo mensaje del cuadro, bit1 = datos sin comprimir
    ntiles(u16 BE), ulen(u32 BE), datos
    datos (antes de comprimir) = [indice de tile u16 LE] * n  +  [pixeles del tile] * n
"""
import struct

import numpy as np

try:
    import cv2
except ImportError:  # noqa: BLE001
    cv2 = None
import lz4.block

TILE = 64
FMT_RGB565, FMT_RGBA8888 = 0, 1
MAX_CHUNK_BYTES = 1_000_000          # tamano maximo (sin comprimir) de un mensaje

COLOR_CHOICES = ["16 bits (rapido)", "32 bits (mejor color)"]
LZ4_CHOICES = ["Rapido", "Muy rapido", "Alta compresion"]


def lz4_compress(data, level):
    """level: indice en LZ4_CHOICES."""
    if level == 2:
        return lz4.block.compress(data, mode="high_compression", compression=4, store_size=False)
    return lz4.block.compress(data, mode="fast", acceleration=1 if level == 0 else 8, store_size=False)


def resize_bgra(arr, w, h):
    if arr.shape[1] == w and arr.shape[0] == h:
        return arr
    if cv2 is not None:
        return cv2.resize(arr, (w, h), interpolation=cv2.INTER_AREA)
    from PIL import Image
    return np.asarray(Image.fromarray(arr).resize((w, h), Image.BILINEAR))


def bgra_to_565(bgra):
    """BGRA uint8 (h,w,4) -> RGB565 uint16 (h,w), el formato de Bitmap.Config.RGB_565."""
    h, w = bgra.shape[:2]
    if cv2 is not None:
        return cv2.cvtColor(bgra, cv2.COLOR_BGRA2BGR565).view(np.uint16).reshape(h, w)
    r = bgra[:, :, 2].astype(np.uint16)
    g = bgra[:, :, 1].astype(np.uint16)
    b = bgra[:, :, 0].astype(np.uint16)
    return ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)


def bgra_to_rgba32(bgra):
    """BGRA uint8 (h,w,4) -> uint32 (h,w) con bytes en memoria R,G,B,A (ARGB_8888 de Android)."""
    h, w = bgra.shape[:2]
    if cv2 is not None:
        rgba = cv2.cvtColor(bgra, cv2.COLOR_BGRA2RGBA)
    else:
        rgba = np.ascontiguousarray(bgra[:, :, [2, 1, 0, 3]])
    return rgba.view(np.uint32).reshape(h, w)


class FrameEncoder:
    def __init__(self, w, h, color32=False, level=0):
        self.w, self.h = w, h
        self.color32 = color32
        self.level = level
        self.tx = -(-w // TILE)
        self.ty = -(-h // TILE)
        dt = np.uint32 if color32 else np.uint16
        shape = (self.ty * TILE, self.tx * TILE)        # con relleno hasta multiplo de TILE
        self.prev = np.zeros(shape, dt)
        self.cur = np.zeros(shape, dt)
        self.first = True
        self.bpp = 4 if color32 else 2
        self.tile_bytes = TILE * TILE * self.bpp
        self.per_chunk = max(1, MAX_CHUNK_BYTES // (self.tile_bytes + 2))

    @property
    def pixfmt(self):
        return FMT_RGBA8888 if self.color32 else FMT_RGB565

    def hello_payload(self):
        return struct.pack(">HHBB", self.w, self.h, self.pixfmt, TILE)

    def encode(self, bgra):
        """bgra: imagen (h, w, 4) uint8 ya al tamano de salida. Devuelve lista de payloads T_FRAME
        (vacia si nada cambio) y la cantidad de tiles enviados."""
        h, w = self.h, self.w
        conv = bgra_to_rgba32(bgra) if self.color32 else bgra_to_565(bgra)
        self.cur[:h, :w] = conv
        T, tx, ty = TILE, self.tx, self.ty
        if self.first:
            self.first = False
            ys, xs = np.divmod(np.arange(tx * ty), tx)
        else:
            changed = (self.cur != self.prev).reshape(ty, T, tx, T).any(axis=(1, 3))
            ys, xs = np.nonzero(changed)
        self.cur, self.prev = self.prev, self.cur        # lo enviado pasa a ser la referencia
        n = len(ys)
        if n == 0:
            return [], 0
        # los datos de los tiles estan ahora en self.prev
        tiles = self.prev.reshape(ty, T, tx, T).transpose(0, 2, 1, 3)[ys, xs]   # (n, T, T)
        idx = (ys * tx + xs).astype("<u2")
        out = []
        for a in range(0, n, self.per_chunk):
            b = min(n, a + self.per_chunk)
            raw = idx[a:b].tobytes() + np.ascontiguousarray(tiles[a:b]).tobytes()
            comp = lz4_compress(raw, self.level)
            flags = 1 if b == n else 0
            if len(comp) >= len(raw):
                flags |= 2
                comp = raw
            out.append(struct.pack(">BHI", flags, b - a, len(raw)) + comp)
        return out, n
