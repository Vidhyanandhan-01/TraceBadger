"""Direct USB driver for the ComMarker Omni X (BSL "LCS2.1" board, USB 04B4:1004 "SEA-LASER").

Talks to the Cypress CYUSB3 driver (the one CypressDriverInstaller.exe installs for
ComMarker) through its CyAPI IOCTLs, so no driver swap is needed. Only one program
can hold the laser at a time: close ComMarker Studio first.

Protocol (reverse-engineered from USB captures, see captures/PROTOCOL_NOTES.md):
  frame    fe ff | len u16 BE | b4 | b5 | payload | chk
  chk      (d[6] + d[7] + d[L-4] + d[L-3] + d[L-2]) & 0xFF
  command  EP 0x06 -> reply EP 0x88, b4 = 0x80, b5 = 0 (reply b5 = 1), cmd u16 at [6:8]
  data     EP 0x02 -> ack EP 0x84,   b4 = seq (1..15), b5 = 0, records then a 00 pad byte

STAGE 1: only read-only commands are allowed (sync, device info, status).
Job/motion commands are encoded here (and self-tested offline), but sending
them is blocked until the later stages are verified.
"""
import ctypes
import ctypes.wintypes as wt
import struct
import sys
import time

VID, PID = 0x04B4, 0x1004
CYUSB_GUID = '{AE18AA60-7F6A-11d4-97DD-00010229B959}'

EP_CMD_OUT, EP_CMD_IN = 0x06, 0x88
EP_DATA_OUT, EP_DATA_IN = 0x02, 0x84

# Lens profiles: mm (field centre = 0,0; +X right, +Y back) -> galvo units, as ComMarker maps them.
#   u = CENTER + Sx*x*(1 + kx*y^2),  v = CENTER + Sy*y*(1 + ky*x^2)
# A (70 x 70 mm, the lens fitted): fitted to ComMarker's 70 mm square in capture 3, max error 1 unit (0.001 mm).
# B (150 x 150 mm): linear scale from captures 1-2 (ComMarker was set to lens B then); approximate, no bow.
LENSES = {
    'A': dict(Sx=688.8106, kx=2.924317e-05, Sy=679.6304, ky=0.0, field=70.0),
    'B': dict(Sx=349.5, kx=0.0, Sy=345.7, ky=0.0, field=150.0),
}
LENS = 'A'
CENTER = 0x8000
CLOCK_HZ = 48_000_000

# Commands that only read from the board (all seen in ComMarker's connect sequence).
READ_ONLY_CMDS = {0xAA05, 0xFFF1, 0xF0F0, 0xFFFB}


# --------------------------------------------------------------------------- framing
def checksum(frame_wo_chk: bytes) -> int:
    d = frame_wo_chk + b'\x00'          # index as if the checksum byte were present
    L = len(d)
    return (d[6] + d[7] + d[L - 4] + d[L - 3] + d[L - 2]) & 0xFF


def frame(b4: int, b5: int, payload: bytes) -> bytes:
    L = 6 + len(payload) + 1
    body = b'\xfe\xff' + struct.pack('>H', L) + bytes([b4, b5]) + payload
    return body + bytes([checksum(body)])


def cmd_packet(cmd: int, args: bytes = b'', size: int = 20) -> bytes:
    """Command-channel request: fe ff len 80 00 cmd(2) args... zero-padded to size."""
    payload = struct.pack('>H', cmd) + args
    pad = size - 7 - len(payload)
    if pad < 0:
        raise ValueError('args too long')
    return frame(0x80, 0x00, payload + b'\x00' * pad)


def parse_frame(d: bytes):
    if len(d) < 8 or d[:2] != b'\xfe\xff':
        raise ProtocolError('bad magic: %s' % d[:16].hex())
    L = struct.unpack('>H', d[2:4])[0]
    if L != len(d):
        raise ProtocolError('length field %d != %d' % (L, len(d)))
    if checksum(d[:-1]) != d[-1]:
        raise ProtocolError('bad checksum in %s' % d.hex())
    return d[4], d[5], d[6:-1]


# --------------------------------------------------------------------------- job records
def set_lens(name):
    global LENS
    if name not in LENSES:
        raise ValueError('lens must be one of %s' % ', '.join(LENSES))
    LENS = name


def _xy(x_mm: float, y_mm: float):
    """mm (field centre = 0,0) -> galvo units through the current lens profile."""
    L = LENSES[LENS]
    half = L['field'] / 2 + 0.5
    if abs(x_mm) > half or abs(y_mm) > half:
        raise ValueError('point (%.2f, %.2f) mm is outside lens %s\'s %g mm field'
                         % (x_mm, y_mm, LENS, L['field']))
    x = round(CENTER + L['Sx'] * x_mm * (1 + L['kx'] * y_mm * y_mm))
    y = round(CENTER + L['Sy'] * y_mm * (1 + L['ky'] * x_mm * x_mm))
    if not (0 <= x <= 0xFFFF and 0 <= y <= 0xFFFF):
        raise ValueError('point (%.2f, %.2f) mm is outside the galvo range' % (x_mm, y_mm))
    return x, y


def rec_move(x: int, y: int, t_us: int, delay: int = 0, laser: bool = False) -> bytes:
    """18-byte move: op 0x41 = laser off, 0x45 = laser on. x/y in galvo units."""
    op = 0x45 if laser else 0x41
    return (bytes([0x02, op, 18, 0]) + struct.pack('>HH', t_us, delay)
            + x.to_bytes(3, 'big') + y.to_bytes(3, 'big') + b'\x00' * 4)


def rec_laser_params(freq_hz: float, pulse_us: float) -> bytes:
    """Record 0x0218: period and pulse width in 48 MHz ticks."""
    period = round(CLOCK_HZ / freq_hz)
    pulse = round(pulse_us * CLOCK_HZ / 1e6)
    # 02 18 1e 00 | 01 00 | period u32 BE [6:10] | 0 u32 | pulse u32 BE [14:18] | 12 zero bytes
    return (bytes([0x02, 0x18, 30, 0, 0x01, 0x00]) + struct.pack('>I', period)
            + b'\x00' * 4 + struct.pack('>I', pulse) + b'\x00' * 12)


# --------------------------------------------------------------------------- autofocus (captures 4-5)
# ComMarker's Focus button: read the head's height sensor (an RS485 Modbus device the board forwards
# to with command 0xAAC1), move Z by (target - height), read again, repeat until on target.
#   aac1 0c <ctr> <modbus request>   write to the sensor       (request = 01 04 0000 0002 crc: read 2 input regs)
#   aac1 04 <ctr>                    read the sensor's reply   -> aac1 <n> 00 <n bytes of modbus reply>
#   reply 01 04 04 <u32 BE distance in um> crc;  0x7FFFFFFF = nothing in range ("height out of range")
#   Z move: one data packet, record 03 a0 len 0x1c (byte 4: 02 = increase distance, 00 = decrease;
#           steps u16 BE @12, 800 steps/mm; bytes 14..27 fixed) then a 0a00 wait record.
FOCUS_TARGET_MM = 181.0          # every successful ComMarker focus ended at exactly 181.000 mm
Z_STEPS_PER_MM = 800             # 4.2 mm = 3359, 6.8 mm = 5440, 0.2 mm = 159, 0.1 mm = 80 steps
FOCUS_TOL_MM = 0.05              # sensor reads in 0.1 mm-ish steps; ComMarker re-moved after a 0.2 mm miss
FOCUS_MAX_TRIES = 4
FOCUS_MAX_MOVE_MM = 30.0         # refuse bigger single moves (largest seen: 6.8 mm)
HEIGHT_OUT_OF_RANGE = 0x7FFFFFFF
MODBUS_READ_HEIGHT = bytes.fromhex('010400000002')


def modbus_crc(data: bytes) -> bytes:
    crc = 0xFFFF
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0xA001 if crc & 1 else crc >> 1
    return bytes([crc & 0xFF, crc >> 8])


def parse_height_reply(payload: bytes):
    """aac1 sub-04 reply payload -> height in um (int), HEIGHT_OUT_OF_RANGE, or None if no reply yet."""
    n = payload[2]
    if n == 0:
        return None
    m = payload[4:4 + n]
    if len(m) != 9 or m[:3] != b'\x01\x04\x04' or modbus_crc(m[:7]) != m[7:9]:
        raise ProtocolError('bad height-sensor reply: %s' % payload.hex())
    return struct.unpack('>I', m[3:7])[0]


def z_move_payload(steps: int, increase: bool) -> bytes:
    """Data-packet records for one Z move, as ComMarker sends them (only dir and steps change)."""
    if not (0 < steps <= round(FOCUS_MAX_MOVE_MM * Z_STEPS_PER_MM)):
        raise ValueError('Z move of %d steps is out of range' % steps)
    return (bytes.fromhex('03a01c00') + bytes([0x02 if increase else 0x00]) + b'\x00' * 7
            + struct.pack('>H', steps) + bytes.fromhex('07d02710ff00001900ff12c01400')
            + bytes.fromhex('0a000800000007d0'))


class FocusError(Exception):
    pass


class HeightOutOfRange(FocusError):
    """The height sensor sees nothing in range (it returned 0x7FFFFFFF), so nothing was moved."""


def data_packet(seq: int, records: bytes) -> bytes:
    return frame(seq, 0x00, records + b'\x00')


def _record_ops(records: bytes):
    i = 0
    while i + 4 <= len(records):
        L = records[i + 2] | records[i + 3] << 8
        if L < 4:
            raise ValueError('bad record length at %d' % i)
        yield records[i + 1]
        i += L


def _dist_mm(a, b):
    """Distance between two points in mm."""
    return ((b[0] - a[0]) ** 2 + (b[1] - a[1]) ** 2) ** 0.5


MAX_STEP_MM = 2.0                                       # ComMarker splits lines into <= 2 mm steps
MAX_STEP_US = 60000                                     # keep each step's time under the record's 16-bit limit


def _segment(a, b, speed_mm_s, laser=False, corner_delay=0):
    """Split a->b (mm) into equal steps <= 2 mm like ComMarker, each mapped through the lens.
    Returns (records, seconds)."""
    L = _dist_mm(a, b)
    # a step's time is a 16-bit count of us: below ~33 mm/s a 2 mm step would not fit, so use shorter steps
    step = min(MAX_STEP_MM, speed_mm_s * MAX_STEP_US / 1e6)
    n = max(1, int(-(-L // step)))
    t_us = max(1, round(L / n / speed_mm_s * 1e6))
    recs = []
    for i in range(1, n + 1):
        u, v = _xy(a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n)
        recs.append(rec_move(u, v, t_us, corner_delay if i == n else 0, laser))
    return recs, n * t_us / 1e6 + (corner_delay / 1e6 if corner_delay else 0)


def check_settings(speed, freq_hz, pulse_us, passes=1):
    if not (1 <= speed <= 15000):                       # ComMarker Studio's own limits for the Omni X
        raise ValueError('speed must be 1..15000 mm/s')
    if not (20e3 <= freq_hz <= 200e3):
        raise ValueError('frequency must be 20..200 kHz')
    if not (1 <= pulse_us <= 50):
        raise ValueError('pulse width must be 1..50 us')
    if not (1 <= passes <= 500):
        raise ValueError('passes must be 1..500')


JUMP_DELAY_US = 500                                     # ComMarker's jump delay before each line


def mark_records(polylines_mm, speed, jump_speed=4000.0):
    """One pass: for each polyline a jump (laser off) then marked steps. Returns (records, seconds)."""
    body = []
    t = 0.0
    pos = (0.0, 0.0)
    for poly in polylines_mm:
        pts = [(float(x), float(y)) for x, y in poly]
        if len(pts) < 2:
            continue
        jt = max(1, round(_dist_mm(pos, pts[0]) / jump_speed * 1e6))
        body.append(rec_move(*_xy(*pts[0]), jt, JUMP_DELAY_US))
        t += (jt + JUMP_DELAY_US) / 1e6
        for a, b in zip(pts, pts[1:]):
            recs, tt = _segment(a, b, speed, laser=True, corner_delay=80)
            body += recs
            t += tt
        body[-1] = body[-1][:6] + struct.pack('>H', 100) + body[-1][8:]   # end-of-line delay 100
        pos = pts[-1]
    return body, t


def polylines_from_segments(groups, tol=1e-6):
    """[[(x0,y0,x1,y1), ...], ...] -> polylines, joining segments that continue each other."""
    polys = []
    for g in groups:
        cur = None
        for (x0, y0, x1, y1) in g:
            if cur and abs(cur[-1][0] - x0) < tol and abs(cur[-1][1] - y0) < tol:
                cur.append((x1, y1))
            else:
                if cur:
                    polys.append(cur)
                cur = [(x0, y0), (x1, y1)]
        if cur:
            polys.append(cur)
    return polys


# --------------------------------------------------------------------------- Windows / CYUSB3
class ProtocolError(Exception):
    pass


class DoorOpen(PermissionError):
    """The laser door is open (before a mark, or it was opened during one)."""


STATUS_HOOK = None          # optional callable(status_frame), called on every status read (e.g. to show the door)


def read_door():
    """Open the laser, read one status frame, close. Returns (state_byte, door_open). Read-only, ~5 ms."""
    lz = OmniX(log=lambda *a: None)
    try:
        st = lz.status()
        return st[10], lz.door_open(st)
    finally:
        lz.close()


class LaserNotFound(Exception):
    pass


if sys.platform == 'win32':
    _k32 = ctypes.WinDLL('kernel32', use_last_error=True)
    _setupapi = ctypes.WinDLL('setupapi', use_last_error=True)

    class GUID(ctypes.Structure):
        _fields_ = [('Data1', wt.DWORD), ('Data2', wt.WORD), ('Data3', wt.WORD), ('Data4', ctypes.c_ubyte * 8)]

    class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _fields_ = [('cbSize', wt.DWORD), ('InterfaceClassGuid', GUID), ('Flags', wt.DWORD),
                    ('Reserved', ctypes.c_void_p)]

    class OVERLAPPED(ctypes.Structure):
        _fields_ = [('Internal', ctypes.c_void_p), ('InternalHigh', ctypes.c_void_p),
                    ('Offset', wt.DWORD), ('OffsetHigh', wt.DWORD), ('hEvent', wt.HANDLE)]

    _setupapi.SetupDiGetClassDevsW.restype = wt.HANDLE
    _setupapi.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(GUID), wt.LPCWSTR, wt.HWND, wt.DWORD]
    _setupapi.SetupDiEnumDeviceInterfaces.argtypes = [wt.HANDLE, ctypes.c_void_p, ctypes.POINTER(GUID),
                                                      wt.DWORD, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA)]
    _setupapi.SetupDiGetDeviceInterfaceDetailW.argtypes = [wt.HANDLE, ctypes.POINTER(SP_DEVICE_INTERFACE_DATA),
                                                           ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD),
                                                           ctypes.c_void_p]
    _setupapi.SetupDiDestroyDeviceInfoList.argtypes = [wt.HANDLE]
    _k32.CreateFileW.restype = wt.HANDLE
    _k32.CreateFileW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.c_void_p, wt.DWORD, wt.DWORD, wt.HANDLE]
    _k32.CreateEventW.restype = wt.HANDLE
    _k32.CreateEventW.argtypes = [ctypes.c_void_p, wt.BOOL, wt.BOOL, wt.LPCWSTR]
    _k32.DeviceIoControl.argtypes = [wt.HANDLE, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.c_void_p, wt.DWORD,
                                     ctypes.POINTER(wt.DWORD), ctypes.POINTER(OVERLAPPED)]
    _k32.GetOverlappedResult.argtypes = [wt.HANDLE, ctypes.POINTER(OVERLAPPED), ctypes.POINTER(wt.DWORD), wt.BOOL]
    _k32.WaitForSingleObject.argtypes = [wt.HANDLE, wt.DWORD]
    _k32.WaitForSingleObject.restype = wt.DWORD
    _k32.CancelIoEx.argtypes = [wt.HANDLE, ctypes.POINTER(OVERLAPPED)]
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.ResetEvent.argtypes = [wt.HANDLE]

INVALID_HANDLE = ctypes.c_void_p(-1).value


def _ctl(index, method=0):
    return (0x22 << 16) | (index << 2) | method          # FILE_DEVICE_UNKNOWN, FILE_ANY_ACCESS


IOCTL_ADAPT_GET_DRIVER_VERSION = _ctl(0)
IOCTL_ADAPT_RESET_PIPE = _ctl(11)
IOCTL_ADAPT_GET_FRIENDLY_NAME = _ctl(16)
IOCTL_ADAPT_ABORT_PIPE = _ctl(17)
IOCTL_ADAPT_SEND_NON_EP0_DIRECT = _ctl(18, 3)           # METHOD_NEITHER
SINGLE_TRANSFER_SIZE = 38                               # CyAPI SINGLE_TRANSFER, pack(1)


def _guid(s):
    import uuid
    u = uuid.UUID(s)
    g = GUID()
    g.Data1, g.Data2, g.Data3 = u.fields[0], u.fields[1], u.fields[2]
    for i, b in enumerate(u.bytes[8:]):
        g.Data4[i] = b
    return g


def find_device_paths():
    """Device-interface paths of CYUSB3 devices with our VID/PID."""
    g = _guid(CYUSB_GUID)
    hinfo = _setupapi.SetupDiGetClassDevsW(ctypes.byref(g), None, None, 0x02 | 0x10)  # PRESENT|DEVICEINTERFACE
    if hinfo == INVALID_HANDLE:
        raise ctypes.WinError(ctypes.get_last_error())
    paths = []
    try:
        i = 0
        while True:
            ifd = SP_DEVICE_INTERFACE_DATA()
            ifd.cbSize = ctypes.sizeof(ifd)
            if not _setupapi.SetupDiEnumDeviceInterfaces(hinfo, None, ctypes.byref(g), i, ctypes.byref(ifd)):
                break
            i += 1
            need = wt.DWORD()
            _setupapi.SetupDiGetDeviceInterfaceDetailW(hinfo, ctypes.byref(ifd), None, 0, ctypes.byref(need), None)
            buf = ctypes.create_string_buffer(need.value)
            ctypes.c_uint32.from_buffer(buf).value = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            if not _setupapi.SetupDiGetDeviceInterfaceDetailW(hinfo, ctypes.byref(ifd), buf, need,
                                                              None, None):
                continue
            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            if ('vid_%04x&pid_%04x' % (VID, PID)) in path.lower():
                paths.append(path)
    finally:
        _setupapi.SetupDiDestroyDeviceInfoList(hinfo)
    return paths


class CyUsbDevice:
    """Minimal CyAPI replacement: bulk transfers through the CYUSB3 driver."""

    def __init__(self, path=None):
        if path is None:
            paths = find_device_paths()
            if not paths:
                raise LaserNotFound('No SEA-LASER (04B4:1004) on the Cypress CYUSB3 driver. '
                                    'Is the laser on and plugged in, and the driver installed?')
            path = paths[0]
        self.path = path
        h = _k32.CreateFileW(path, 0xC0000000, 0x3, None, 3, 0x40000000, None)  # RW, share RW, OPEN_EXISTING, OVERLAPPED
        if h == INVALID_HANDLE:
            err = ctypes.get_last_error()
            if err in (5, 32):
                raise LaserNotFound('The laser is busy (error %d). Close ComMarker Studio and try again.' % err)
            raise ctypes.WinError(err)
        self.h = h
        self.event = _k32.CreateEventW(None, True, False, None)

    def close(self):
        if getattr(self, 'h', None):
            _k32.CloseHandle(self.h)
            _k32.CloseHandle(self.event)
            self.h = None

    def _ioctl(self, code, inbuf, outbuf, timeout_ms, ep=None):
        ov = OVERLAPPED()
        ov.hEvent = self.event
        _k32.ResetEvent(self.event)
        n = wt.DWORD()
        inp = ctypes.create_string_buffer(bytes(inbuf), len(inbuf)) if inbuf else None
        ok = _k32.DeviceIoControl(self.h, code, inp, len(inbuf) if inbuf else 0,
                                  outbuf, len(outbuf) if outbuf is not None else 0,
                                  ctypes.byref(n), ctypes.byref(ov))
        if not ok:
            err = ctypes.get_last_error()
            if err != 997:                                # ERROR_IO_PENDING
                raise ctypes.WinError(err)
            if _k32.WaitForSingleObject(self.event, timeout_ms) != 0:
                _k32.CancelIoEx(self.h, ctypes.byref(ov))
                _k32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(n), True)
                if ep is not None:
                    self.abort_pipe(ep)
                raise TimeoutError('USB transfer timed out (ep 0x%02x)' % (ep or 0))
            if not _k32.GetOverlappedResult(self.h, ctypes.byref(ov), ctypes.byref(n), False):
                raise ctypes.WinError(ctypes.get_last_error())
        return n.value

    def driver_version(self):
        out = ctypes.create_string_buffer(4)
        self._ioctl(IOCTL_ADAPT_GET_DRIVER_VERSION, None, out, 1000)
        return struct.unpack('<I', out.raw)[0]

    def abort_pipe(self, ep):
        try:
            self._ioctl(IOCTL_ADAPT_ABORT_PIPE, bytes([ep]), None, 1000)
        except OSError:
            pass

    def reset_pipe(self, ep):
        self._ioctl(IOCTL_ADAPT_RESET_PIPE, bytes([ep]), None, 1000)

    def bulk(self, ep, data_or_len, timeout_ms=1000):
        xfer = bytearray(SINGLE_TRANSFER_SIZE)
        xfer[13] = ep                                   # ucEndpointAddress (after 12-byte union + reserved)
        if ep & 0x80:
            buf = ctypes.create_string_buffer(data_or_len)
            n = self._ioctl(IOCTL_ADAPT_SEND_NON_EP0_DIRECT, xfer, buf, timeout_ms, ep)
            return buf.raw[:n]
        buf = ctypes.create_string_buffer(bytes(data_or_len), len(data_or_len))
        return self._ioctl(IOCTL_ADAPT_SEND_NON_EP0_DIRECT, xfer, buf, timeout_ms, ep)


# --------------------------------------------------------------------------- laser
class OmniX:
    def __init__(self, dev=None, log=print, allow_motion=False):
        self.dev = dev or CyUsbDevice()
        self.log = log
        self.allow_motion = allow_motion

    def close(self):
        self.dev.close()

    def _xfer(self, pkt, ep_out, ep_in, timeout_ms=1000):
        n = self.dev.bulk(ep_out, pkt, timeout_ms)
        if n != len(pkt):
            raise ProtocolError('short write %d/%d' % (n, len(pkt)))
        return self.dev.bulk(ep_in, 512, timeout_ms)

    def command(self, cmd, args=b'', size=20, _sensor=False):
        if cmd not in READ_ONLY_CMDS and not self.allow_motion and not _sensor:
            raise PermissionError('command 0x%04X is blocked in stage 1 (read-only)' % cmd)
        rsp = self._xfer(cmd_packet(cmd, args, size), EP_CMD_OUT, EP_CMD_IN)
        b4, b5, payload = parse_frame(rsp)
        if b5 != 1 or struct.unpack('>H', payload[:2])[0] != cmd:
            raise ProtocolError('unexpected reply to 0x%04X: %s' % (cmd, rsp.hex()))
        return rsp, payload

    def sync(self):
        """Raw 12-byte '01 23' packet ComMarker sends first on connect; board answers 'fa01'."""
        rsp = self._xfer(bytes.fromhex('012300000000000000000000'), EP_CMD_OUT, EP_CMD_IN)
        return rsp

    def status(self):
        st = self.command(0xAA05)[0]
        if STATUS_HOOK is not None:
            try:
                STATUS_HOOK(st)
            except Exception:                           # a display hook must never break a job
                pass
        return st

    def device_info(self):
        info = {}
        info['fff1'] = self.command(0xFFF1)[0]
        info['f0f0'] = self.command(0xF0F0)[0]
        for sub in (0x09, 0x11, 0x10, 0x01, 0x02, 0x03, 0x04, 0x05, 0x06):
            info['fffb_01%02x' % sub] = self.command(0xFFFB, bytes([0x01, sub]), size=24)[0]
        return info

    # ----------------------------------------------------------------- stage 2: session + preview
    _seq = 1
    _aac0_ctr = 0x0A

    def state(self):
        """Status reply byte 10: 0x01 idle, 0x03/0x04 running (seen during mark/preview)."""
        return self.status()[10]

    def door_open(self, st=None):
        """Status byte 25 bit 0x02: set = door open (found with `watch`, 2026-11-28)."""
        st = st or self.status()
        return bool(st[25] & 0x02)

    def send_data(self, records: bytes, preview_only=True, timeout_ms=1000):
        """One data-channel packet; waits for the board's 'fa01' ACK.

        Right after the laser is powered on, the board answers the first data packet with an extra
        'ff f3 ffff' message and then the normal 'fa01' ACK. ComMarker reads the ACK endpoint again and
        gets the real ACK (captures/fresh_start_20261207_172534.pcap, 1.3 ms later), so we do the same.
        Not reading it left that ACK in the pipe and put every later ACK one packet behind."""
        if preview_only:
            for op in _record_ops(records):
                if op in (0x45, 0x10):
                    raise PermissionError('laser-on record 0x%02x blocked in preview mode' % op)
        seq = self._seq
        self._seq = 1 if seq >= 0x0F else seq + 1
        rsp = self._xfer(data_packet(seq, records), EP_DATA_OUT, EP_DATA_IN, timeout_ms)
        b4, b5, payload = parse_frame(rsp)
        if (b4, b5) == (0xFF, 0xF3):
            self.log('board sent ff f3 before the ACK (normal after a power-on); reading the ACK')
            rsp = self.dev.bulk(EP_DATA_IN, 512, timeout_ms)
            b4, b5, payload = parse_frame(rsp)
        if b4 != seq or b5 != 1 or payload[:2] != b'\xfa\x01':
            raise ProtocolError('bad data ACK for seq %d: %s' % (seq, rsp.hex()))
        return True

    def drain_data_acks(self, max_reads=8, timeout_ms=50):
        """Read and drop replies left on the data ACK endpoint by an earlier run that stopped mid-way.
        Returns how many were dropped. A read with nothing waiting just times out."""
        n = 0
        for _ in range(max_reads):
            try:
                rsp = self.dev.bulk(EP_DATA_IN, 512, timeout_ms)
            except (TimeoutError, OSError):
                break
            if not rsp:
                break
            self.log('dropped a stale data ACK: %s' % rsp.hex())
            n += 1
        return n

    def send_records(self, recs, preview_only=True, max_packet=494):
        buf = b''
        for r in recs:
            if len(buf) + len(r) + 8 > max_packet:
                self.send_data(buf, preview_only)
                buf = b''
            buf += r
        if buf:
            self.send_data(buf, preview_only)

    def _cmd(self, cmd, hexargs='', size=20):
        """Session/job commands, copied byte-for-byte from ComMarker's captures."""
        if not self.allow_motion:
            raise PermissionError('motion commands not enabled')
        return self.command(cmd, bytes.fromhex(hexargs), size)

    def _aac0(self, sub, values_hex, flag):
        ctr = self._aac0_ctr
        self._aac0_ctr = (ctr + 1) & 0xFF
        return self._cmd(0xAAC0, '%02x%02xa55a%s%04x' % (sub, ctr, values_hex, flag))

    def session_setup(self):
        """What ComMarker does right after the handshake (capture 1, t=53.75 s)."""
        self._cmd(0xAA10, '0001')
        self._cmd(0xAA34)
        self._cmd(0xAA10, '0003')
        self.drain_data_acks()
        # After a power-on the board answers this packet with ff f3 and then the ACK (see send_data).
        self.send_data(rec_move(CENTER, CENTER, 10000, 100))
        self._cmd(0xAA10, '0001')
        self._cmd(0xAA2E, '01')
        self._cmd(0xAACA, '0000010000000960000001e0000001e000000960', 30)

    @staticmethod
    def _job_header_records(freq_hz, pulse_us):
        return [rec_move(CENTER, CENTER, 1, 100),
                bytes.fromhex('0208080000000000'),
                rec_laser_params(freq_hz, pulse_us),
                bytes.fromhex('021a1400') + b'\x00' * 16]

    def start_job(self, preview):
        """ComMarker's job start (capture 2, t=24.58 s): arm, job header packet, aa24."""
        self._aac0(0x0C, '058205c2', 1)
        self._cmd(0xAACA, '0000000000000960000001e0000001e000000960', 30)
        self._cmd(0xAA10, '0001')
        self._cmd(0xAA10, '0003')
        self.send_records([bytes.fromhex('021206000%d00' % (1 if preview else 0)),
                           bytes.fromhex('02210c00ffffffff01000000'),
                           bytes.fromhex('021b0c000000000000000000')])
        self._cmd(0xAA24, '0000000003e8')

    def abort(self):
        """Emergency stop: flush the job buffer (what ComMarker's stop does), then disarm."""
        for cmd, a in ((0xAA10, '0001'), (0xAA10, '0003')):
            try:
                self._cmd(cmd, a)
            except Exception as e:                     # keep going; best effort
                self.log('abort: %04x failed: %s' % (cmd, e))
        try:
            self._aac0(0x0A, '0380020a', 0)
            self._aac0(0x0C, '058205c2', 0)
            self._cmd(0xAA2C)
        except Exception as e:
            self.log('abort: disarm failed: %s' % e)

    def mark(self, polylines_mm, speed=1000.0, freq_hz=40e3, pulse_us=1.0, jump_speed=4000.0,
             fire=False, passes=1, abort=None, progress=None, extra_polylines=None, extra_passes=0):
        """Mark polylines (mm, field centre = 0,0) with the laser ON. Needs fire=True and the door closed.
        extra_polylines / extra_passes: a part of the job burned that many more times, spread evenly
        between the full passes (used to give the weaker front-left half of the field more passes)."""
        if not (fire and self.allow_motion):
            raise PermissionError('mark() needs allow_motion=True and fire=True')
        check_settings(speed, freq_hz, pulse_us, passes)
        if not extra_polylines:
            extra_passes = 0
        if not (0 <= extra_passes <= 500):
            raise ValueError('extra passes must be 0..500')
        st = self.status()
        if st[10] != 0x01:
            raise ProtocolError('laser is not idle (status %s)' % st.hex())
        if self.door_open(st):
            raise DoorOpen('the laser door is open - close it to fire')
        body, t_pass = mark_records(polylines_mm, speed, jump_speed)
        xbody, t_x = mark_records(extra_polylines, speed, jump_speed) if extra_passes else ([], 0.0)
        t_total = t_pass * passes + t_x * extra_passes
        self.log('mark: %d records per pass, %d pass(es) + %d partial pass(es), ~%.1f s, %.0f mm/s, %.1f kHz, %.1f us'
                 % (len(body), passes, extra_passes, t_total, speed, freq_hz / 1e3, pulse_us))
        tail = [bytes.fromhex('0a00080000000064'), bytes.fromhex('02050400'),
                rec_move(CENTER, CENTER, 5000, 200),
                bytes.fromhex('0210080000000000'), bytes.fromhex('0a00080000000002')]

        def records():
            yield bytes.fromhex('0210080001000000')            # laser gate on
            yield from self._job_header_records(freq_hz, pulse_us)
            for i in range(passes):
                yield from body
                for _ in range((i + 1) * extra_passes // passes - i * extra_passes // passes):
                    yield from xbody
            yield from tail

        t0 = time.time()

        def check():
            if abort is not None and abort.is_set():
                raise KeyboardInterrupt('aborted')
            st = self.status()
            if self.door_open(st):
                raise DoorOpen('the laser door was opened during marking - job aborted')
            if progress:
                progress(min(0.99, (time.time() - t0) / max(t_total, 1e-3)))
            return st

        self.start_job(preview=False)
        try:
            self._stream(records(), check, preview_only=False)
            deadline = time.time() + t_total * 1.5 + 10
            seen_busy = False
            while True:
                st = check()
                if st[10] == 0x04 or st[18] == 0x00:
                    seen_busy = True
                elif seen_busy and st[10] == 0x03 and st[18] == 0x01:
                    break
                if time.time() > deadline:
                    raise TimeoutError('job did not finish in time (status %s)' % st.hex())
                time.sleep(0.02)
        except BaseException as e:
            self.log('ABORTING: %s' % (e or type(e).__name__))
            self.abort()
            raise
        self._cmd(0xAA2C)
        self.send_data(bytes.fromhex('0a00080000000002') + bytes.fromhex('00000400'), preview_only=False)
        self._cmd(0xAA10, '0001')
        self._aac0(0x0A, '0380020a', 0)
        self._aac0(0x0C, '058205c2', 0)
        time.sleep(0.1)
        if progress:
            progress(1.0)
        self.log('mark finished in %.1f s; state %02x' % (time.time() - t0, self.state()))

    # ----------------------------------------------------------------- autofocus
    _aac1_ctr = 0x0A

    def _aac1(self, sub, data=b''):
        ctr = self._aac1_ctr
        self._aac1_ctr = (ctr + 1) & 0xFF
        return self.command(0xAAC1, bytes([sub, ctr]) + data, _sensor=True)[1]

    def read_height_um(self):
        """Ask the head's height sensor for the distance. Read-only (nothing moves). Returns um,
        or HEIGHT_OUT_OF_RANGE. ComMarker waits ~200 ms between the request and reading the reply."""
        self._aac1(0x0C, MODBUS_READ_HEIGHT + modbus_crc(MODBUS_READ_HEIGHT))
        for _ in range(8):
            time.sleep(0.2)
            h = parse_height_reply(self._aac1(0x04))
            if h is not None:
                return h
        raise FocusError('the height sensor did not answer')

    def read_height_mm(self):
        h = self.read_height_um()
        if h == HEIGHT_OUT_OF_RANGE or h & 0x80000000:
            raise HeightOutOfRange('Height out of range: the focus sensor sees nothing within its range. '
                                   'Check that the material is under the laser head and the head is not too high or too low.')
        return h / 1000.0

    def z_move(self, delta_mm):
        """Move the head so the measured distance changes by delta_mm (+ = further from the material)."""
        if not self.allow_motion:
            raise PermissionError('motion commands not enabled')
        steps = round(abs(delta_mm) * Z_STEPS_PER_MM)
        if steps == 0:
            return
        payload = z_move_payload(steps, delta_mm > 0)
        self._cmd(0xAA10, '0001')
        self._cmd(0xAA10, '0003')
        self.send_data(payload, preview_only=False)
        deadline = time.time() + 2.0 + abs(delta_mm) * 0.5
        seen_busy = False
        try:
            while True:
                st = self.status()
                if st[18] == 0x00:
                    seen_busy = True
                elif seen_busy and st[18] == 0x01:
                    break
                if time.time() > deadline:
                    if not seen_busy:             # a very short move can finish between two polls
                        break
                    raise TimeoutError('Z move did not finish (status %s)' % st.hex())
                time.sleep(0.02)
        finally:
            self._cmd(0xAA10, '0001')

    def focus(self, target_mm=None):
        """ComMarker's Focus button. Returns the final height in mm. Raises HeightOutOfRange
        (nothing moved) or FocusError."""
        target = FOCUS_TARGET_MM if target_mm is None else target_mm
        st = self.status()
        if st[10] != 0x01:
            raise ProtocolError('laser is not idle (status %s)' % st.hex())
        h = self.read_height_mm()
        self.log('focus: height %.3f mm, target %.3f mm' % (h, target))
        for _ in range(FOCUS_MAX_TRIES):
            err = target - h
            if abs(err) <= FOCUS_TOL_MM:
                self.log('focus: done at %.3f mm' % h)
                return h
            if abs(err) > FOCUS_MAX_MOVE_MM:
                raise HeightOutOfRange('Height out of range: the head would have to move %.1f mm (limit %g mm).'
                                       % (err, FOCUS_MAX_MOVE_MM))
            self.log('focus: moving %+.3f mm' % err)
            self.z_move(err)
            h2 = self.read_height_mm()
            if abs(target - h2) > abs(err) + 0.3:
                raise FocusError('the head moved the wrong way (%.3f -> %.3f mm); stopped' % (h, h2))
            h = h2
            self.log('focus: height %.3f mm' % h)
        if abs(target - h) <= FOCUS_TOL_MM:
            return h
        raise FocusError('could not reach %.3f mm (stopped at %.3f mm)' % (target, h))

    def _stream(self, records, check, preview_only, max_packet=494, check_every=32):
        """Pack records into data packets and send them, calling check() every few packets.
        The board NAKs while its buffer is full, so data writes get a long timeout."""
        buf = b''
        n = 0
        for r in records:
            if len(buf) + len(r) + 8 > max_packet:
                self.send_data(buf, preview_only, timeout_ms=30000)
                buf = b''
                n += 1
                if n % check_every == 0:
                    check()
            buf += r
        if buf:
            self.send_data(buf, preview_only, timeout_ms=30000)

    def stop_preview(self):
        """ComMarker's preview stop (capture 1, t=75.72 s)."""
        self._cmd(0xAA10, '0001')
        self._cmd(0xAA10, '0003')
        self._aac0(0x0A, '0380020a', 0)
        self._aac0(0x0C, '058205c2', 0)
        self._cmd(0xAA2C)
        self._cmd(0xAA10, '0001')

    def preview(self, polylines_mm, seconds=5.0, speed=3000.0, jump_speed=3000.0, abort=None):
        """Trace polylines with the laser OFF (op 0x41 only), for about `seconds` (or until abort is set)."""
        st = self.status()
        if st[10] != 0x01:
            raise ProtocolError('laser is not idle (status %s)' % st.hex())
        self.log('door: %s' % ('OPEN' if self.door_open(st) else 'closed - open it to see the preview'))
        lap = []
        t_lap = 0.0
        last = None                                     # last point, mm
        for poly in polylines_mm:
            pts = [(float(x), float(y)) for x, y in poly]
            if last is not None and pts and pts[0] != last:   # laser-off move to the next polyline
                recs, t = _segment(last, pts[0], jump_speed)
                lap += recs
                t_lap += t
            for a, b in zip(pts, pts[1:]):
                recs, t = _segment(a, b, speed, corner_delay=80)
                lap += recs
                t_lap += t
            if pts:
                last = pts[-1]
        if not lap:
            raise ValueError('nothing to preview')
        start = (float(polylines_mm[0][0][0]), float(polylines_mm[0][0][1]))
        if last != start:                               # close the lap back to the start
            recs, t = _segment(last, start, jump_speed)
            lap += recs
            t_lap += t
        first = _xy(*start)
        dist = _dist_mm((0.0, 0.0), start)
        laps = max(1, min(20000, int(seconds / max(t_lap, 1e-3))))
        self.log('preview: %d records per lap, %.1f ms per lap, %d laps (~%.1f s)'
                 % (len(lap), t_lap * 1e3, laps, laps * t_lap))
        self.start_job(preview=True)
        recs = self._job_header_records(40e3, 1.0)
        recs.append(rec_move(first[0], first[1], max(1, round(dist / jump_speed * 1e6)), 500))
        for _ in range(laps):
            recs += lap
        self.send_records(recs)
        t_end = time.time() + laps * t_lap + 0.3
        states = []
        while time.time() < t_end:
            if abort is not None and abort.is_set():
                self.log('preview stopped')
                break
            states.append(self.state())
            time.sleep(0.1)
        self.stop_preview()
        time.sleep(0.2)
        self.log('status bytes during preview: %s; after stop: %02x'
                 % (sorted(set(states)), self.state()))


# --------------------------------------------------------------------------- self-test / probe
# Replies ComMarker received from this exact board (captures 1 and 2 were identical).
EXPECTED = {
    'sync': 'feff00140003fa010000000000000000000000fb',
    'fff1': 'feff00148001fff10400000000000000000000f0',
    'f0f0': 'feff003c8001f0f000001403418919890043c99e879331230000000000000000000000000000000000000000000000000112000300012025100e00fe',
    'fffb_0109': 'feff00148001fffb0000600000000000000000fa',
    'fffb_0111': 'feff001c8001fffb0000418919890043c99e879331231403000000fa',
    'fffb_0110': 'feff00148001fffb0000800000000000000000fa',
    'fffb_0101': 'feff00188001fffb000030303032000000000000000000fa',
    'fffb_0102': 'feff00188001fffb000000000000000000000000000000fa',
    'fffb_0103': 'feff00188001fffb000000000000000000000000000000fa',
    'fffb_0104': 'feff00188001fffb000000000000000000000000000000fa',
    'fffb_0105': 'feff00188001fffb00003030303000000000253034580086',
    'fffb_0106': 'feff00188001fffb00002d8025e5e690f0b326e52380009d',
    'status': 'feff00288001aa050000010000000000000001007ffffffc3ffd03000000000000000000000000af',
}


def selftest():
    """Offline: our encoders must reproduce packets captured from ComMarker byte-for-byte."""
    cases = [
        (cmd_packet(0xAA05), 'feff00148000aa050000000000000000000000af'),
        (cmd_packet(0xFFFB, b'\x01\x11', 24), 'feff00188000fffb011100000000000000000000000000fa'),
        (cmd_packet(0xAA24, bytes.fromhex('0000000003e8')), 'feff00148000aa240000000003e80000000000ce'),
        (cmd_packet(0xAACA, bytes.fromhex('0000000000000960000001e0000001e000000960'), 30),
         'feff001e8000aaca0000000000000960000001e0000001e00000096000dd'),
        (rec_laser_params(40e3, 1), '02181e000100000004b00000000000000030000000000000000000000000'),
        (rec_laser_params(60e3, 2), '02181e000100000003200000000000000060000000000000000000000000'),
        (rec_move(0x593D, 0xA277, 1955, 0, True), '0245120007a3000000593d00a27700000000'),
        (data_packet(1, rec_move(0x8000, 0x8000, 10000, 100)), 'feff001a01000241120027100064008000008000000000000043'),
        (data_packet(0x0e, bytes.fromhex('0a00080000000002') + bytes.fromhex('00000400')),
         'feff00140e000a0008000000000200000400000e'),
        # autofocus (captures 4-5)
        (cmd_packet(0xAAC1, bytes([0x0C, 0x0A]) + MODBUS_READ_HEIGHT + modbus_crc(MODBUS_READ_HEIGHT)),
         'feff00148000aac10c0a01040000000271cb00a7'),
        (cmd_packet(0xAAC1, bytes([0x04, 0x0B])), 'feff00148000aac1040b0000000000000000006b'),
        (data_packet(2, z_move_payload(80, False)),
         'feff002c020003a01c000000000000000000005007d02710ff00001900ff12c014000a000800000007d0007a'),
        (data_packet(3, z_move_payload(3359, True)),
         'feff002c030003a01c0002000000000000000d1f07d02710ff00001900ff12c014000a000800000007d0007a'),
        (data_packet(5, z_move_payload(5440, True)),
         'feff002c050003a01c000200000000000000154007d02710ff00001900ff12c014000a000800000007d0007a'),
    ]
    ok = True
    for h, want in (('feff00168001aac109000104040002b2a02e9c000007', 176800),
                     ('feff00168001aac109000104040002c3080b720000dd', 181000),
                     ('feff00168001aac109000104047fffffffd3d000003b', HEIGHT_OUT_OF_RANGE)):
        got = parse_height_reply(parse_frame(bytes.fromhex(h))[2])
        if got != want:
            ok = False
            print('HEIGHT MISMATCH: %s -> %s, want %s' % (h, got, want))
    for got, want in cases:
        g = got.hex()
        if g != want:
            ok = False
            print('MISMATCH\n  got  %s\n  want %s' % (g, want))
    for name, h in EXPECTED.items():
        parse_frame(bytes.fromhex(h))                   # checksum/length must validate
    # lens A: points ComMarker sent for its 70 x 70 mm square (capture 3, lens A selected)
    saved = LENS
    try:
        set_lens('A')
        for mm, want in (((-35, 35), (7796, 56555)), ((35, 35), (57740, 56555)), ((35, -35), (57740, 8981)),
                         ((-35, -35), (7796, 8981)), ((35, 1), (56877, 33448)), ((35, 17), (57080, 44322)),
                         ((0, 35), (32768, 56555)), ((0, 0), (32768, 32768))):
            got = _xy(*mm)
            if max(abs(got[0] - want[0]), abs(got[1] - want[1])) > 1:
                ok = False
                print('LENS A MISMATCH at %s mm: got %s want %s' % (mm, got, want))
        recs, _ = _segment((-35, 35), (35, 35), 3000)
        if len(recs) != 35 and len(recs) != 36:
            ok = False
            print('70 mm edge split into %d steps' % len(recs))
        set_lens('B')
        x, y = _xy(-7.87, 4.02)
        if (x, y) != (30017, 34158):
            ok = False
            print('LENS B: centre of capture-1 square -> (%d, %d), capture had (30017, 34158)' % (x, y))
    finally:
        set_lens(saved)
    print('selftest', 'PASSED' if ok else 'FAILED')
    return ok


def probe(log=print):
    """Stage 1 on hardware: connect, read-only handshake, status polls. Nothing moves or fires."""
    paths = find_device_paths()
    log('device interfaces found: %d' % len(paths))
    for p in paths:
        log('  ' + p)
    dev = CyUsbDevice()
    try:
        v = dev.driver_version()
        log('CYUSB3 driver version: %d.%d.%d.%d' % (v >> 24, (v >> 16) & 0xFF, (v >> 8) & 0xFF, v & 0xFF))
    except OSError as e:
        log('driver version query failed: %s' % e)
    laser = OmniX(dev, log)
    results = {}
    try:
        results['sync'] = laser.sync()
        results.update(laser.device_info())
        for i in range(5):
            results['status'] = laser.status()
            time.sleep(0.1)
    finally:
        laser.close()
    match = 0
    for k, want in EXPECTED.items():
        got = results.get(k)
        same = got is not None and got.hex() == want
        match += same
        log('%-10s %s  %s' % (k, 'MATCH ' if same else 'DIFFERS', got.hex() if got is not None else '(none)'))
        if not same and got is not None:
            log('%-10s         expected %s' % ('', want))
    log('%d/%d replies identical to what ComMarker received' % (match, len(EXPECTED)))
    return results


def watch(seconds=30.0, log=print):
    """Read-only: poll status at 10 Hz and print every byte that changes (find the door bit)."""
    laser = OmniX(log=log)
    try:
        laser.sync()
        laser.device_info()
        prev = laser.status()
        log('t=0.0s status %s' % prev.hex())
        t0 = time.time()
        while time.time() - t0 < seconds:
            time.sleep(0.1)
            cur = laser.status()
            if cur != prev:
                diffs = ', '.join('byte %d: %02x->%02x' % (i, a, b)
                                  for i, (a, b) in enumerate(zip(prev, cur)) if a != b)
                log('t=%.1fs %s' % (time.time() - t0, diffs))
                prev = cur
        log('done')
    finally:
        laser.close()


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == 'probe':
        probe()
    elif len(sys.argv) > 1 and sys.argv[1] == 'watch':
        watch(float(sys.argv[2]) if len(sys.argv) > 2 else 30.0)
    elif len(sys.argv) > 1 and sys.argv[1] == 'preview':
        # preview [size_mm] [seconds]: square centred on the field, laser OFF (op 0x41 only)
        size = float(sys.argv[2]) if len(sys.argv) > 2 else 20.0
        secs = float(sys.argv[3]) if len(sys.argv) > 3 else 5.0
        if not (0 < size <= 60):
            sys.exit('size must be 0..60 mm')
        h = size / 2
        sq = [(-h, h), (h, h), (h, -h), (-h, -h), (-h, h)]
        wait_door = '--wait-door-open' in sys.argv
        lz = OmniX(allow_motion=True)
        try:
            lz.sync()
            lz.device_info()
            if wait_door:
                print('waiting up to 120 s for the door to be opened...', flush=True)
                t0 = time.time()
                while not lz.door_open():
                    if time.time() - t0 > 120:
                        sys.exit('door was not opened; nothing sent')
                    time.sleep(0.2)
                print('door open after %.1f s; starting in 2 s' % (time.time() - t0), flush=True)
                time.sleep(2)
            lz.session_setup()
            lz.preview([sq], seconds=secs)
        finally:
            lz.close()
    elif len(sys.argv) > 1 and sys.argv[1] in ('height', 'focus'):
        # height: read the focus sensor only (nothing moves); focus: ComMarker's Focus button (moves Z)
        lz = OmniX(allow_motion=sys.argv[1] == 'focus')
        try:
            lz.sync()
            lz.device_info()
            try:
                if sys.argv[1] == 'height':
                    print('height: %.3f mm (focus target %.3f mm)' % (lz.read_height_mm(), FOCUS_TARGET_MM))
                else:
                    lz.session_setup()
                    print('FOCUSED at %.3f mm' % lz.focus())
            except FocusError as e:
                sys.exit(str(e))
        finally:
            lz.close()
    elif len(sys.argv) > 1 and sys.argv[1] == 'mark':
        # mark [size_mm] [speed_mm_s] [freq_khz] [pulse_us]: ONE square centred on the field, laser ON
        a = sys.argv[2:] + [None] * 4
        size = float(a[0] or 10)
        speed = float(a[1] or 1000)
        freq = float(a[2] or 40) * 1e3
        pulse = float(a[3] or 1)
        if not (0 < size <= 30):
            sys.exit('size must be 0..30 mm for this test')
        h = size / 2
        sq = [(-h, h), (h, h), (h, -h), (-h, -h), (-h, h)]
        print('About to MARK a %.1f mm square at the field centre: %.0f mm/s, %.0f kHz, %.1f us, 1 pass.'
              % (size, speed, freq / 1e3, pulse))
        if input('Door closed, scrap in place, glasses on? Type FIRE to mark: ').strip() != 'FIRE':
            sys.exit('not confirmed - nothing sent')
        lz = OmniX(allow_motion=True)
        try:
            lz.sync()
            lz.device_info()
            lz.session_setup()
            lz.mark([sq], speed=speed, freq_hz=freq, pulse_us=pulse, fire=True)
        finally:
            lz.close()
    else:
        sys.exit(0 if selftest() else 1)
