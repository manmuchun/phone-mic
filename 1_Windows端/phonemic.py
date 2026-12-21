"""PhoneMic Windows 端（与 Android 端 PhoneMic 配套）。

流程（与 macOS 端、Android 端完全一致）：
1. 启动后通过 mDNS/Bonjour 广播自己（服务名 "Win-<主机名>"，类型 _phonemic._tcp，TCP 端口 50007）；
2. 同时浏览同一 Wi‑Fi 下手机广播的 "PhoneMic-<型号>"，在首页显示为图标；
3. 点手机图标（或手机点本机图标）→ 建立 TCP 连接并互相发送 "HELLO <名字>\\n"；
4. 进入说话界面：中间的大圆随手机音量发光（Windows 端没有麦克风，说话在手机上点一下大圆开启）；
5. 手机开启麦克风后持续发送 48kHz 单声道 Int16 PCM 帧（再点一下大圆关闭），Windows 端写入环形缓冲并播放：
   优先输出到虚拟声卡 "CABLE Input"（VB-Cable / VoiceMeeter），这样其它软件（Zoom/微信/OBS…）
   把该虚拟声卡选为麦克风即可；找不到虚拟声卡时退回默认输出设备（只能从扬声器听到）。

只用 Python 标准库（tkinter + socket + ctypes/waveOut），不需要 pip 安装任何东西。
运行：双击 PhoneMic.exe（或 run.bat / python phonemic.py）；自检：PhoneMic.exe --selftest
"""

import math
import os
import queue
import socket
import struct
import sys
import threading
import time

import tkinter as tk

try:
    import ctypes
    from ctypes import wintypes
except Exception:  # noqa: BLE001
    ctypes = None
    wintypes = None

PORT = 50007
SERVICE_TYPE = "_phonemic._tcp.local."
PHONE_PREFIX = "PhoneMic-"
WIN_PREFIX = "Win-"
SAMPLE_RATE = 48000
HOLD_HINT = "已断开连接。点一下手机图标可重新连接"


# ----------------------------------------------------------------------------
# 音频：环形缓冲 / PCM 帧解析 / 播放
# ----------------------------------------------------------------------------

class Ring:
    """线程安全的单声道 Float32 环形缓冲。"""

    def __init__(self, seconds=2):
        self.cap = SAMPLE_RATE * seconds
        self.buf = [0.0] * self.cap
        self.head = 0
        self.count = 0
        self.peak = 0.0
        self.lock = threading.Lock()

    def append(self, samples):
        if not samples:
            return
        with self.lock:
            pk = self.peak
            cap = self.cap
            buf = self.buf
            for s in samples:
                a = abs(s)
                if a > pk:
                    pk = a
                if self.count == cap:
                    self.head = (self.head + 1) % cap
                    self.count -= 1
                buf[(self.head + self.count) % cap] = s
                self.count += 1
            self.peak = pk

    def read(self, n):
        out = [0.0] * n
        with self.lock:
            k = min(n, self.count)
            cap = self.cap
            buf = self.buf
            head = self.head
            for i in range(k):
                out[i] = buf[(head + i) % cap]
            self.head = (head + k) % cap
            self.count -= k
        return out

    def reset(self):
        with self.lock:
            self.head = 0
            self.count = 0
            self.peak = 0.0

    def consume_peak(self):
        with self.lock:
            p = self.peak
            self.peak = 0.0
            return p


def _resample(samples, src_rate, dst_rate):
    if not samples or src_rate <= 0 or dst_rate <= 0:
        return samples
    ratio = dst_rate / src_rate
    out_n = max(1, int(len(samples) * ratio))
    out = [0.0] * out_n
    last = len(samples) - 1
    for i in range(out_n):
        pos = i / ratio
        i0 = min(last, int(pos))
        i1 = min(last, i0 + 1)
        frac = pos - i0
        out[i] = samples[i0] * (1.0 - frac) + samples[i1] * frac
    return out


class FrameParser:
    """解析 [UInt32 样本数][UInt32 采样率][UInt32 声道数][Int16 LE 样本...]（12 字节头）。"""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf.extend(data)
        frames = []
        while len(self.buf) >= 12:
            count, rate, channels = struct.unpack_from("<III", self.buf, 0)
            if (rate <= 0 or rate > 384000 or channels <= 0 or channels > 8
                    or count <= 0 or count > 480000):
                self.buf.clear()
                break
            need = 12 + count * channels * 2
            if len(self.buf) < need:
                break
            payload = bytes(self.buf[12:need])
            del self.buf[:need]
            total = count * channels
            shorts = struct.unpack("<%dh" % total, payload)
            if channels == 1:
                mono = [v / 32768.0 for v in shorts]
            else:
                mono = []
                for i in range(count):
                    s = 0.0
                    base = i * channels
                    for c in range(channels):
                        s += shorts[base + c]
                    mono.append(s / channels / 32768.0)
            if rate != SAMPLE_RATE:
                mono = _resample(mono, rate, SAMPLE_RATE)
            frames.append(mono)
        return frames


if ctypes is not None:
    class _WAVEFORMATEX(ctypes.Structure):
        _fields_ = [
            ("wFormatTag", wintypes.WORD),
            ("nChannels", wintypes.WORD),
            ("nSamplesPerSec", wintypes.DWORD),
            ("nAvgBytesPerSec", wintypes.DWORD),
            ("nBlockAlign", wintypes.WORD),
            ("wBitsPerSample", wintypes.WORD),
            ("cbSize", wintypes.WORD),
        ]

    class _WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_void_p),
            ("dwBufferLength", wintypes.DWORD),
            ("dwBytesRecorded", wintypes.DWORD),
            ("dwUser", ctypes.c_void_p),
            ("dwFlags", wintypes.DWORD),
            ("dwLoops", wintypes.DWORD),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ctypes.c_void_p),
        ]

    class _WAVEOUTCAPSW(ctypes.Structure):
        _fields_ = [
            ("wMid", wintypes.WORD),
            ("wPid", wintypes.WORD),
            ("vDriverVersion", wintypes.UINT),
            ("szPname", wintypes.WCHAR * 32),
            ("dwFormats", wintypes.DWORD),
            ("wChannels", wintypes.WORD),
            ("wReserved1", wintypes.WORD),
            ("dwSupport", wintypes.DWORD),
        ]


class AudioPlayer:
    """Windows 上用系统自带 winmm waveOut 播放环形缓冲（零第三方依赖）；优先选虚拟声卡 CABLE Input。"""

    WAVE_MAPPER = 0xFFFFFFFF
    WHDR_DONE = 0x00000001

    def __init__(self, ring):
        self.ring = ring
        self.stream = None          # 非 None 表示正在播放
        self.device_name = ""
        self.using_virtual = False
        self.use_virtual = True     # 本程序播放目标：True=虚拟声卡（作为麦克风），False=默认输出（仅监听）
        self.available = (os.name == "nt" and ctypes is not None)
        self.handle = None
        self._running = False
        self._thread = None
        self._bufs = []
        self._hdrs = []

    @staticmethod
    def _winmm():
        if os.name != "nt" or ctypes is None:
            return None
        return ctypes.windll.winmm

    @staticmethod
    def find_virtual_device():
        """返回虚拟声卡（CABLE Input / VoiceMeeter Input）的 waveOut 设备号；没有则返回 None。"""
        mm = AudioPlayer._winmm()
        if mm is None:
            return None
        keywords = ("cable input", "voicemeeter input", "vb-audio", "virtual cable")
        try:
            count = int(mm.waveOutGetNumDevs())
        except Exception:  # noqa: BLE001
            return None
        for i in range(count):
            caps = _WAVEOUTCAPSW()
            try:
                if mm.waveOutGetDevCapsW(ctypes.c_uint(i), ctypes.byref(caps), ctypes.sizeof(caps)) != 0:
                    continue
            except Exception:  # noqa: BLE001
                continue
            if any(k in caps.szPname.lower() for k in keywords):
                return i
        return None

    def _caps_name(self, dev_id):
        mm = self._winmm()
        caps = _WAVEOUTCAPSW()
        try:
            if mm.waveOutGetDevCapsW(ctypes.c_uint(dev_id & 0xFFFFFFFF), ctypes.byref(caps),
                                     ctypes.sizeof(caps)) == 0:
                return caps.szPname
        except Exception:  # noqa: BLE001
            pass
        return ""

    def start(self):
        if not self.available or self.stream is not None:
            return
        mm = self._winmm()
        device = self.find_virtual_device() if self.use_virtual else None
        self.using_virtual = device is not None
        dev_id = device if device is not None else self.WAVE_MAPPER
        self.device_name = self._caps_name(dev_id)
        fmt = _WAVEFORMATEX()
        fmt.wFormatTag = 1  # PCM
        fmt.nChannels = 1
        fmt.nSamplesPerSec = SAMPLE_RATE
        fmt.wBitsPerSample = 16
        fmt.nBlockAlign = 2
        fmt.nAvgBytesPerSec = SAMPLE_RATE * 2
        fmt.cbSize = 0
        handle = ctypes.c_void_p()
        rc = mm.waveOutOpen(ctypes.byref(handle), ctypes.c_uint(dev_id & 0xFFFFFFFF),
                            ctypes.byref(fmt), 0, 0, 0)
        if rc != 0:
            raise RuntimeError("waveOutOpen 失败（错误码 %d），设备：%s" % (rc, self.device_name or dev_id))
        self.handle = handle
        self._running = True
        self.stream = True
        self._thread = threading.Thread(target=self._play_loop, daemon=True)
        self._thread.start()

    def _play_loop(self):
        mm = self._winmm()
        handle = self.handle
        frames = 480            # 10ms
        buf_bytes = frames * 2
        buf_count = 4
        self._bufs = [ctypes.create_string_buffer(buf_bytes) for _ in range(buf_count)]
        self._hdrs = []
        in_use = [False] * buf_count
        try:
            for b in self._bufs:
                hdr = _WAVEHDR()
                hdr.lpData = ctypes.cast(b, ctypes.c_void_p).value
                hdr.dwBufferLength = buf_bytes
                hdr.dwFlags = 0
                mm.waveOutPrepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                self._hdrs.append(hdr)
            idx = 0
            while self._running:
                hdr = self._hdrs[idx]
                if in_use[idx]:
                    waited = 0
                    while self._running and not (hdr.dwFlags & self.WHDR_DONE):
                        time.sleep(0.002)
                        waited += 1
                        if waited > 500:
                            break
                samples = self.ring.read(frames)
                ints = [max(-32768, min(32767, int(s * 32767.0))) for s in samples]
                data = struct.pack("<%dh" % frames, *ints)
                ctypes.memmove(self._bufs[idx], data, buf_bytes)
                hdr.dwBufferLength = buf_bytes
                mm.waveOutWrite(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
                in_use[idx] = True
                idx = (idx + 1) % buf_count
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                mm.waveOutReset(handle)
                for hdr in self._hdrs:
                    mm.waveOutUnprepareHeader(handle, ctypes.byref(hdr), ctypes.sizeof(hdr))
            except Exception:  # noqa: BLE001
                pass

    def stop(self):
        if not self._running and self.handle is None:
            self.stream = None
            return
        self._running = False
        thread = self._thread
        if thread is not None:
            thread.join(timeout=0.6)
        self._thread = None
        mm = self._winmm()
        handle = self.handle
        self.handle = None
        self.stream = None
        self._hdrs = []
        self._bufs = []
        if mm is not None and handle is not None:
            try:
                mm.waveOutReset(handle)
                mm.waveOutClose(handle)
            except Exception:  # noqa: BLE001
                pass

    def switch_output(self, use_virtual):
        """独立切换本程序的播放目标（不影响系统默认设备）：True=虚拟声卡，False=默认输出设备。

        正在播放时会自动重启播放器；正在说话界面时由调用方刷新提示。返回当前目标描述。
        """
        self.use_virtual = bool(use_virtual)
        if self.stream is not None:
            self.stop()
            self.start()
        return self.current_target()

    def current_target(self):
        """返回 (显示文本, 是否虚拟声卡, 虚拟声卡是否已安装)。"""
        has_virtual = self.find_virtual_device() is not None
        if self.stream is not None:
            name = self.device_name or ("虚拟声卡 CABLE Input" if self.using_virtual else "默认输出设备")
            return (name, self.using_virtual, has_virtual)
        if self.use_virtual and has_virtual:
            return ("虚拟声卡 CABLE Input", True, has_virtual)
        name = (self._caps_name(self.WAVE_MAPPER) if self.available else "") or "默认输出设备"
        return (name, False, has_virtual)


# ----------------------------------------------------------------------------
# mDNS 广播 / 浏览
# ----------------------------------------------------------------------------

def _local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except Exception:  # noqa: BLE001
        return "127.0.0.1"
    finally:
        s.close()


def _encode_name(name):
    out = bytearray()
    for label in name.rstrip(".").split("."):
        b = label.encode("utf-8")
        if len(b) > 63:
            b = b[:63]
        if not b:
            continue
        out.append(len(b))
        out.extend(b)
    out.append(0)
    return bytes(out)


def _decode_name(data, offset):
    labels = []
    end = offset
    jumps = 0
    while offset < len(data) and jumps < 64:
        length = data[offset]
        if length == 0:
            offset += 1
            if jumps == 0:
                end = offset
            break
        if (length & 0xC0) == 0xC0:
            if offset + 1 >= len(data):
                break
            ptr = ((length & 0x3F) << 8) | data[offset + 1]
            if jumps == 0:
                end = offset + 2
            offset = ptr
            jumps += 1
            continue
        offset += 1
        labels.append(data[offset:offset + length].decode("utf-8", "ignore"))
        offset += length
        if jumps == 0:
            end = offset
    return ".".join(labels), end


_MDNS_ADDR = ("224.0.0.251", 5353)
_TYPE_A, _TYPE_PTR, _TYPE_TXT, _TYPE_SRV, _TYPE_ANY = 1, 12, 16, 33, 255
_CLASS_IN = 1


def _rr(name, rtype, rdata, ttl=120, cache_flush=False):
    cls = _CLASS_IN | (0x8000 if cache_flush else 0)
    return _encode_name(name) + struct.pack(">HHIH", rtype, cls, ttl, len(rdata)) + rdata


def _build_message(questions=None, answers=None, flags=0):
    questions = questions or []
    answers = answers or []
    header = struct.pack(">HHHHHH", 0, flags, len(questions), len(answers), 0, 0)
    body = bytearray()
    for qname, qtype in questions:
        body.extend(_encode_name(qname))
        body.extend(struct.pack(">HH", qtype, _CLASS_IN))
    for record in answers:
        body.extend(record)
    return header + bytes(body)


class Discovery:
    """纯标准库实现的 mDNS（与 Android NSD / Bonjour 互通）+ TCP 50007 监听。

    - 广播自己：PTR/SRV/TXT/A 记录（服务名 "Win-<主机名>"），并响应其他设备的查询；
    - 浏览手机：定期发 PTR 查询，解析响应里 "PhoneMic-" 开头的服务（PTR + SRV + A）；
    - 监听 TCP 50007：手机点了电脑图标时主动连入。
    """

    def __init__(self, ui_q, on_incoming):
        self.ui_q = ui_q
        self.on_incoming = on_incoming
        self.server_sock = None
        self.sock = None
        self.running = False
        self.peers = {}                 # 服务名 -> (显示名, ip, port)
        self._instances = {}            # 小写实例名 -> {"name","port","host","expires"}
        self._addrs = {}                # 小写主机名 -> (ip, expires)
        self._lock = threading.Lock()
        self.instance = "%s.%s" % (self.my_name(), SERVICE_TYPE)
        self.hostname = self.instance.split(".")[0].lower().replace(" ", "-") + ".local"
        self.ip = _local_ip()

    @staticmethod
    def my_name():
        host = socket.gethostname().split(".")[0]
        return (WIN_PREFIX + host)[:40]

    # ---- 生命周期 ----

    def start(self):
        # 1) TCP 服务器：接受手机主动连入（手机点了本机图标）
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", PORT))
        s.listen(5)
        self.server_sock = s
        threading.Thread(target=self._accept_loop, args=(s,), daemon=True).start()

        # 2) mDNS：绑定 5353（失败则退回随机端口），加入组播组
        u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        u.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            u.bind(("", 5353))
        except OSError:
            u.bind(("", 0))
        try:
            u.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 255)
            u.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_LOOP, 1)
        except OSError:
            pass
        try:
            mreq = struct.pack("=4s4s", socket.inet_aton(_MDNS_ADDR[0]), socket.inet_aton("0.0.0.0"))
            u.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, mreq)
        except OSError:
            pass
        self.sock = u
        self.running = True
        threading.Thread(target=self._recv_loop, daemon=True).start()
        threading.Thread(target=self._tick_loop, daemon=True).start()

    def stop(self):
        self.running = False
        for s in (self.sock, self.server_sock):
            try:
                if s is not None:
                    s.close()
            except Exception:  # noqa: BLE001
                pass
        self.sock = None
        self.server_sock = None

    def _accept_loop(self, s):
        while self.running:
            try:
                conn, _addr = s.accept()
            except OSError:
                break
            self.on_incoming(conn)

    # ---- 发送 ----

    def _records(self):
        inst = self.instance
        host = self.hostname
        srv = struct.pack(">HHH", 0, 0, PORT) + _encode_name(host)
        return [
            _rr(SERVICE_TYPE, _TYPE_PTR, _encode_name(inst), ttl=120, cache_flush=False),
            _rr(inst, _TYPE_SRV, srv, ttl=120, cache_flush=True),
            _rr(inst, _TYPE_TXT, b"\x00", ttl=120, cache_flush=True),
            _rr(host, _TYPE_A, socket.inet_aton(self.ip), ttl=120, cache_flush=True),
        ]

    def _send_response(self):
        sock = self.sock
        if sock is None:
            return
        try:
            sock.sendto(_build_message(answers=self._records(), flags=0x8400), _MDNS_ADDR)
        except Exception:  # noqa: BLE001
            pass

    def _send_query(self):
        sock = self.sock
        if sock is None:
            return
        try:
            sock.sendto(_build_message(questions=[(SERVICE_TYPE, _TYPE_PTR)], flags=0), _MDNS_ADDR)
        except Exception:  # noqa: BLE001
            pass

    def _tick_loop(self):
        last_announce = 0.0
        while self.running:
            now = time.time()
            if now - last_announce > 8.0:
                self._send_response()
                last_announce = now
            self._send_query()
            self._prune()
            time.sleep(2.0)

    # ---- 接收与解析 ----

    def _recv_loop(self):
        while self.running:
            sock = self.sock
            if sock is None:
                break
            try:
                data, _addr = sock.recvfrom(9000)
            except OSError:
                if not self.running:
                    break
                time.sleep(0.05)
                continue
            try:
                self._handle_packet(data)
            except Exception:  # noqa: BLE001
                pass

    def _handle_packet(self, data):
        if len(data) < 12:
            return
        flags, qd, an, ns, ar = struct.unpack_from(">HHHHH", data, 2)
        offset = 12
        questions = []
        for _ in range(qd):
            qname, offset = _decode_name(data, offset)
            if offset + 4 > len(data):
                return
            qtype, _qclass = struct.unpack_from(">HH", data, offset)
            offset += 4
            questions.append((qname, qtype))
        records = []
        for _ in range(an + ns + ar):
            name, offset = _decode_name(data, offset)
            if offset + 10 > len(data):
                break
            rtype, _rclass, ttl, rdlength = struct.unpack_from(">HHIH", data, offset)
            offset += 10
            rdata_offset = offset
            rdata = data[offset:offset + rdlength]
            offset += rdlength
            records.append((name, rtype, ttl, rdata_offset, rdata))

        is_response = bool(flags & 0x8000)
        if not is_response:
            for qname, qtype in questions:
                if qname.lower() == SERVICE_TYPE.lower() and qtype in (_TYPE_PTR, _TYPE_ANY):
                    self._send_response()
                    break
            return

        now = time.time()
        changed = False
        with self._lock:
            for name, rtype, ttl, rdata_offset, rdata in records:
                lname = name.lower()
                if rtype == _TYPE_PTR and lname == SERVICE_TYPE.lower():
                    try:
                        inst, _ = _decode_name(data, rdata_offset)
                    except Exception:  # noqa: BLE001
                        continue
                    if not inst.lower().startswith(PHONE_PREFIX.lower()):
                        continue
                    key = inst.lower()
                    if ttl == 0:
                        if self._instances.pop(key, None) is not None:
                            changed = True
                        continue
                    item = self._instances.setdefault(key, {"name": inst, "port": None, "host": None})
                    item["name"] = inst
                    item["expires"] = now + max(ttl, 30)
                    changed = True
                elif rtype == _TYPE_SRV:
                    if rdata_offset + 6 > len(data):
                        continue
                    port = struct.unpack_from(">H", data, rdata_offset + 4)[0]
                    try:
                        target, _ = _decode_name(data, rdata_offset + 6)
                    except Exception:  # noqa: BLE001
                        continue
                    item = self._instances.get(lname)
                    if item is None:
                        continue
                    if ttl == 0:
                        item["port"] = None
                        item["host"] = None
                    else:
                        item["port"] = port
                        item["host"] = target.lower()
                        item["expires"] = now + max(ttl, 30)
                    changed = True
                elif rtype == _TYPE_A and len(rdata) == 4:
                    if ttl == 0:
                        self._addrs.pop(lname, None)
                    else:
                        self._addrs[lname] = (socket.inet_ntoa(rdata), now + max(ttl, 30))
                    changed = True
        if changed:
            self._publish()

    def _prune(self):
        now = time.time()
        changed = False
        with self._lock:
            for key in [k for k, v in self._instances.items() if v.get("expires", 0) < now]:
                del self._instances[key]
                changed = True
            for host in [h for h, (_ip, exp) in self._addrs.items() if exp < now]:
                del self._addrs[host]
                changed = True
        if changed:
            self._publish()

    def _publish(self):
        suffix = "." + SERVICE_TYPE.lower()
        result = {}
        with self._lock:
            for info in self._instances.values():
                host = info.get("host")
                port = info.get("port")
                if not host or not port:
                    continue
                addr = self._addrs.get(host)
                if not addr:
                    continue
                inst = info["name"]
                full = inst[:-len(suffix)] if inst.lower().endswith(suffix) else inst
                if full.lower().startswith(PHONE_PREFIX.lower()):
                    display = full[len(PHONE_PREFIX):].strip()
                else:
                    display = full
                result[full] = (display or full, addr[0], int(port))
        if result != self.peers:
            self.peers = result
            self.ui_q.put(("peers", dict(result)))


# ----------------------------------------------------------------------------
# 会话：TCP 连接 + HELLO 握手 + 接收音频帧
# ----------------------------------------------------------------------------

def _read_line(sock):
    data = bytearray()
    while len(data) < 1024:
        b = sock.recv(1)
        if not b or b == b"\n":
            break
        if b != b"\r":
            data.extend(b)
    return data.decode("utf-8", "ignore").strip()


class Session:
    def __init__(self, ring, ui_q):
        self.ring = ring
        self.ui_q = ui_q
        self.lock = threading.Lock()
        self.sock = None
        self.gen = 0
        self.phase = "idle"          # idle / connecting / connected
        self.peer_name = ""
        self.last_frame = 0.0
        self.my_name = Discovery.my_name()

    def _emit(self, event):
        self.ui_q.put(event)

    # ---- 对外操作 ----

    def call(self, host, port, display):
        """首页点了手机图标：主动连到手机的 50007 端口。"""
        self.hangup()
        with self.lock:
            self.gen += 1
            gen = self.gen
            self.phase = "connecting"
            self.peer_name = display
        self._emit(("talk", display, "正在连接 %s…" % display))

        def run():
            try:
                sock = socket.create_connection((host, port), timeout=5)
                sock.settimeout(None)
            except Exception as e:  # noqa: BLE001
                with self.lock:
                    if gen == self.gen:
                        self.phase = "idle"
                self._emit(("home", "连接失败：%s\n请确认电脑与手机在同一 Wi‑Fi，且手机上的 PhoneMic 已打开" % e))
                return
            self._handshake(sock, display, gen)

        threading.Thread(target=run, daemon=True).start()

    def adopt(self, sock):
        """手机主动连入（在 accept 线程里调用）。"""
        self.hangup()
        with self.lock:
            self.gen += 1
            gen = self.gen
            self.phase = "connecting"
            self.peer_name = "手机"
        try:
            sock.settimeout(None)
        except Exception:  # noqa: BLE001
            pass
        self._emit(("talk", "手机", "正在握手…"))
        threading.Thread(target=self._handshake, args=(sock, "手机", gen), daemon=True).start()

    def hangup(self):
        with self.lock:
            self.gen += 1
            sock = self.sock
            self.sock = None
            self.phase = "idle"
        if sock is not None:
            try:
                sock.close()
            except Exception:  # noqa: BLE001
                pass

    # ---- 内部实现 ----

    def _handshake(self, sock, fallback_name, gen):
        with self.lock:
            if gen != self.gen:
                _safe_close(sock)
                return
            self.sock = sock
            self.peer_name = fallback_name
        try:
            sock.sendall(("HELLO %s\n" % self.my_name).encode("utf-8"))
            line = _read_line(sock)
        except Exception as e:  # noqa: BLE001
            self._close(gen, sock, "握手失败：%s" % e)
            return

        name = fallback_name
        raw = line
        if raw.upper().startswith("HELLO"):
            raw = raw[5:].strip()
        if raw.startswith(PHONE_PREFIX):
            raw = raw[len(PHONE_PREFIX):].strip()
        if raw:
            name = raw

        with self.lock:
            if gen != self.gen:
                _safe_close(sock)
                return
            self.peer_name = name
            self.phase = "connected"
        self._emit(("talk", name, "已连接 · 在手机上点一下大圆开启麦克风（再点一下关闭）"))

        parser = FrameParser()
        try:
            while True:
                data = sock.recv(65536)
                if not data:
                    break
                with self.lock:
                    if gen != self.gen:
                        return
                for samples in parser.feed(data):
                    self.ring.append(samples)
                    self.last_frame = time.time()
        except Exception:  # noqa: BLE001
            pass
        self._close(gen, sock, HOLD_HINT)

    def _close(self, gen, sock, hint):
        _safe_close(sock)
        with self.lock:
            if gen != self.gen:
                return
            self.gen += 1
            self.sock = None
            self.phase = "idle"
        self._emit(("home", hint))


def _safe_close(sock):
    try:
        sock.close()
    except Exception:  # noqa: BLE001
        pass


"""Windows 虚拟声卡（VB-Cable）一键安装模块，供 phonemic.py 调用。

流程（全部由应用内触发，用户只点一次“是”授权）：
1. 若程序目录或 drivers/ 子目录下已有 VBCABLE_Driver_Pack*.zip 就直接用本地包（完全离线内嵌）；
2. 否则从 VB-Audio 官网下载驱动包（失败会给出官网地址与“放本地 zip”的提示）；
3. 解压后以管理员权限（UAC 弹窗）静默执行 `VBCABLE_Setup_x64.exe -i -h`；
4. 轮询等待 “CABLE Input” 出现（最多约 30 秒），没出现则提示重启电脑。

用法约定：CABLE Input 是播放设备（本程序把声音写进去），
其它软件（Zoom / 微信 / OBS / 系统设置…）把“麦克风/输入”选为 CABLE Output 即可。
"""
import ctypes
import os
import tempfile
import time
import urllib.request
import zipfile

VB_CABLE_URLS = [
    "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack45.zip",
    "https://download.vb-audio.com/Download_CABLE/VBCABLE_Driver_Pack43.zip",
]
VB_CABLE_PAGE = "https://vb-audio.com/Cable/"


def find_local_driver_zip():
    """在程序目录及其 drivers/ 子目录里找 VBCABLE_Driver_Pack*.zip。"""
    base = os.path.dirname(os.path.abspath(__file__))
    for folder in (base, os.path.join(base, "drivers")):
        try:
            names = sorted(os.listdir(folder))
        except Exception:  # noqa: BLE001
            continue
        for name in names:
            low = name.lower()
            if low.startswith("vbcable_driver_pack") and low.endswith(".zip"):
                return os.path.join(folder, name)
    return None


def _download(url, dest, progress):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 PhoneMic"})
    with urllib.request.urlopen(req, timeout=60) as resp, open(dest, "wb") as f:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        last_pct = -1
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total > 0:
                pct = int(done * 100 / total)
                if pct != last_pct and pct % 5 == 0:
                    last_pct = pct
                    progress("正在下载虚拟声卡驱动包… %d%%" % pct)
            else:
                progress("正在下载虚拟声卡驱动包… 已下载 %d KB" % (done // 1024))


def install_virtual_cable(progress, done_cb, find_device_cb):
    """在后台线程中执行安装。

    progress(text)           进度文本回调
    done_cb(ok, message)     结束回调（ok=True 表示安装流程已执行成功）
    find_device_cb()         返回 None 或虚拟声卡设备号（用来确认 CABLE Input 已出现）
    """
    tmp = tempfile.mkdtemp(prefix="phonemic_vbcable_")
    try:
        zip_path = find_local_driver_zip()
        if zip_path is None:
            progress("未找到本地驱动包，准备从 VB-Audio 官网下载…")
            errors = []
            for url in VB_CABLE_URLS:
                dest = os.path.join(tmp, "vbcable.zip")
                try:
                    _download(url, dest, progress)
                    zip_path = dest
                    break
                except Exception as e:  # noqa: BLE001
                    errors.append("%s -> %s" % (url.rsplit("/", 1)[-1], e))
            if zip_path is None:
                done_cb(
                    False,
                    "下载虚拟声卡驱动包失败：%s\n\n两种解决办法：\n"
                    "1) 用浏览器打开 %s 手动下载安装；\n"
                    "2) 把下载到的 VBCABLE_Driver_Pack*.zip 放到本程序目录（或 drivers 子目录）里，"
                    "再点一次“一键安装虚拟声卡”。" % ("; ".join(errors), VB_CABLE_PAGE),
                )
                return

        progress("正在解压驱动包…")
        unpack = os.path.join(tmp, "unpacked")
        with zipfile.ZipFile(zip_path) as zf:
            zf.extractall(unpack)

        setup = None
        for name in os.listdir(unpack):
            if name.lower() == "vbcable_setup_x64.exe":
                setup = os.path.join(unpack, name)
        if setup is None:
            done_cb(False, "驱动包里没有找到 VBCABLE_Setup_x64.exe，请确认拿到的是 VBCABLE_Driver_Pack*.zip")
            return

        progress("即将弹出管理员授权窗口（UAC），请点“是”完成安装…")
        try:
            shell32 = ctypes.windll.shell32
            shell32.ShellExecuteW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_int,
            ]
            shell32.ShellExecuteW.restype = ctypes.c_void_p
            # VB-Cable 安装器参数：-i 安装，-h 隐藏安装界面
            rc = shell32.ShellExecuteW(None, "runas", setup, "-i -h", unpack, 1) or 0
        except Exception as e:  # noqa: BLE001
            done_cb(False, "无法启动安装程序：%s" % e)
            return
        if int(rc) <= 32:
            done_cb(False, "安装程序未能启动（管理员授权被取消？）。也可以用管理员身份手动运行 VBCABLE_Setup_x64.exe")
            return

        progress("安装程序已启动，正在等待虚拟声卡 “CABLE Input” 出现…")
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(1.0)
            if find_device_cb() is not None:
                done_cb(
                    True,
                    "虚拟声卡安装成功：已检测到 CABLE Input。\n"
                    "在其它软件（Zoom / 微信 / OBS / 系统设置…）里把“麦克风/输入”选为 “CABLE Output” 即可。",
                )
                return
        done_cb(
            True,
            "安装程序已执行完成，但暂未检测到 CABLE Input。\n"
            "请重启电脑后再打开 PhoneMic；若仍未出现，请手动运行驱动包里的 VBCABLE_Setup_x64.exe。",
        )
    except Exception as e:  # noqa: BLE001
        done_cb(False, "安装虚拟声卡出错：%s" % e)


# ----------------------------------------------------------------------------
# 一键恢复：卸载 VB-Cable
# ----------------------------------------------------------------------------

def _run_setup_elevated(setup, args, workdir):
    """以管理员身份（UAC 授权）运行 VBCABLE_Setup_x64.exe；启动失败抛 RuntimeError。"""
    try:
        shell32 = ctypes.windll.shell32
        shell32.ShellExecuteW.argtypes = [
            ctypes.c_void_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_int,
        ]
        shell32.ShellExecuteW.restype = ctypes.c_void_p
        rc = shell32.ShellExecuteW(None, "runas", setup, args, workdir, 1) or 0
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("无法启动安装程序：%s" % e)
    if int(rc) <= 32:
        raise RuntimeError("安装程序未能启动（管理员授权被取消？）。也可以用管理员身份手动运行 VBCABLE_Setup_x64.exe")
    return int(rc)


def _find_extracted_setup():
    """在之前安装时解压过的临时目录里找 VBCABLE_Setup_x64.exe（用于一键恢复）。"""
    tmp = tempfile.gettempdir()
    try:
        names = os.listdir(tmp)
    except Exception:  # noqa: BLE001
        return None
    for name in sorted(names, reverse=True):
        if not name.startswith("phonemic_vbcable_"):
            continue
        setup = os.path.join(tmp, name, "unpacked", "VBCABLE_Setup_x64.exe")
        if os.path.isfile(setup):
            return setup
    return None


def _prepare_setup(progress, tmp):
    """取安装器：先找已解压的；再找本地 zip；最后从官网下载。返回 (setup, unpack) 或抛 RuntimeError。"""
    setup = _find_extracted_setup()
    if setup is not None:
        return setup, os.path.dirname(setup)

    zip_path = find_local_driver_zip()
    if zip_path is None:
        progress("未找到本地驱动包，准备从 VB-Audio 官网下载…")
        errors = []
        for url in VB_CABLE_URLS:
            dest = os.path.join(tmp, "vbcable.zip")
            try:
                _download(url, dest, progress)
                zip_path = dest
                break
            except Exception as e:  # noqa: BLE001
                errors.append("%s -> %s" % (url.rsplit("/", 1)[-1], e))
        if zip_path is None:
            raise RuntimeError(
                "下载虚拟声卡驱动包失败：%s\n\n两种解决办法：\n"
                "1) 用浏览器打开 %s 手动下载；\n"
                "2) 把下载到的 VBCABLE_Driver_Pack*.zip 放到本程序目录（或 drivers 子目录）里，再点一次按钮。"
                % ("; ".join(errors), VB_CABLE_PAGE)
            )

    progress("正在解压驱动包…")
    unpack = os.path.join(tmp, "unpacked")
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(unpack)
    for name in os.listdir(unpack):
        if name.lower() == "vbcable_setup_x64.exe":
            return os.path.join(unpack, name), unpack
    raise RuntimeError("驱动包里没有找到 VBCABLE_Setup_x64.exe，请确认拿到的是 VBCABLE_Driver_Pack*.zip")


def uninstall_virtual_cable(progress, done_cb, find_device_cb):
    """一键恢复：一次管理员授权静默卸载 VB-Cable（-u -h），等待 CABLE Input 从系统里消失。

    progress(text) / done_cb(ok, message) / find_device_cb() 含义与 install_virtual_cable 相同。
    """
    tmp = tempfile.mkdtemp(prefix="phonemic_vbcable_")
    try:
        try:
            setup, unpack = _prepare_setup(progress, tmp)
        except RuntimeError as e:
            done_cb(False, str(e))
            return

        progress("即将弹出管理员授权窗口（UAC），请点“是”卸载虚拟声卡…")
        try:
            # -u 卸载，-h 隐藏界面
            _run_setup_elevated(setup, "-u -h", unpack)
        except RuntimeError as e:
            done_cb(False, str(e))
            return

        progress("卸载程序已启动，正在等待系统移除 “CABLE Input”…")
        deadline = time.time() + 30
        while time.time() < deadline:
            time.sleep(1.0)
            if find_device_cb() is None:
                done_cb(
                    True,
                    "已恢复原状：虚拟声卡已卸载，声音切回默认输出设备。\n"
                    "（之前在其它软件里选过 CABLE Output 的，记得改回原来的麦克风）",
                )
                return
        done_cb(
            True,
            "卸载程序已执行，但系统里仍能检测到 CABLE Input。\n"
            "请重启电脑后再打开 PhoneMic 检查；仍有残留可到 控制面板 → 程序和功能 手动卸载 VB-Audio Virtual Cable。",
        )
    except Exception as e:  # noqa: BLE001
        done_cb(False, "卸载虚拟声卡出错：%s" % e)


# ----------------------------------------------------------------------------
# 连接辅助：USB 数据线（adb 隧道）/ 手动 IP / 本机 IP
# ----------------------------------------------------------------------------

def _adb_path():
    """在 PATH 和常见 Android SDK 位置查找 adb.exe；找不到返回 None。"""
    import shutil
    p = shutil.which("adb")
    if p:
        return p
    cands = []
    local = os.environ.get("LOCALAPPDATA", "")
    if local:
        cands.append(os.path.join(local, "Android", "Sdk", "platform-tools", "adb.exe"))
    for root in ("C:/platform-tools", "C:/Android/platform-tools",
                 "D:/platform-tools", "D:/Android/platform-tools"):
        cands.append(os.path.join(root, "adb.exe"))
    for c in cands:
        if os.path.isfile(c):
            return c
    return None


def _run_cmd(args, timeout=8):
    """运行外部命令并返回标准输出文本（失败返回空串）；Windows 下隐藏控制台窗口。"""
    import subprocess
    try:
        kwargs = {}
        if os.name == "nt":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0
            kwargs["startupinfo"] = si
            kwargs["creationflags"] = 0x08000000
        out = subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=timeout, **kwargs)
        return out.stdout.decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return ""


def adb_devices():
    """列出已授权 USB 调试的安卓机，并为每台建立 adb forward 隧道。

    返回 [(名称, "127.0.0.1", 本机端口)]；没有 adb 或没有设备时返回 []。
    """
    adb = _adb_path()
    if not adb:
        return []
    text = _run_cmd([adb, "devices", "-l"])
    entries = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("List of devices") or line.startswith("*"):
            continue
        parts = line.split()
        if len(parts) < 2 or parts[1] != "device":
            continue
        serial = parts[0]
        model = "Android"
        for part in parts[2:]:
            if part.startswith("model:"):
                model = part[len("model:"):].replace("_", " ")
        entries.append((serial, model))
    entries.sort()
    result = []
    for i, (serial, model) in enumerate(entries):
        local_port = 50107 + i
        _run_cmd([adb, "-s", serial, "forward", "tcp:%d" % local_port, "tcp:%d" % PORT])
        result.append((model, "127.0.0.1", local_port))
    return result


def local_ips():
    """返回本机的局域网 IPv4 地址列表（供界面显示）。"""
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip not in ips and not ip.startswith("127."):
                ips.append(ip)
    except Exception:  # noqa: BLE001
        pass
    return ips


def parse_host_port(text, default_port=PORT):
    """解析 "192.168.1.5" / "192.168.1.5:50007" / "phone.local" → (host, port)；非法返回 None。"""
    text = (text or "").strip()
    if text.startswith("http://"):
        text = text[len("http://"):]
    text = text.strip("/")
    if not text:
        return None
    if ":" in text:
        host, port_text = text.rsplit(":", 1)
        try:
            port = int(port_text)
        except ValueError:
            return None
        if not host.strip() or port <= 0 or port > 65535:
            return None
        return host.strip(), port
    return text, default_port


# ----------------------------------------------------------------------------
# 界面
# ----------------------------------------------------------------------------

UI_BG_TOP = (246, 247, 250)
UI_BG_BOT = (240, 242, 246)
UI_INK = "#0F1115"
UI_SUB = "#5F6875"
UI_FAINT = "#98A2B3"
UI_CARD = "#FFFFFF"
UI_BORDER = "#E3E7EE"
UI_SHADOW = "#D9DEE7"
UI_PILL_DARK = "#16181D"
UI_BLUE = "#2F6FED"
UI_BLUE_SOFT = "#E8F0FE"
UI_RED = "#DC2626"
UI_FONT = "Microsoft YaHei UI"

_FONT_CACHE = {}


def _enable_dpi_awareness():
    """让 Windows 不再把窗口位图拉伸（否则整屏发雾、边缘发虚）。"""
    if os.name != "nt" or ctypes is None:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor DPI aware
    except Exception:  # noqa: BLE001
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:  # noqa: BLE001
            pass


def _ui_font(size, bold=False):
    """返回可测量宽度的 tkfont.Font（带缓存）。

    Tk 的 scaling 被固定为 1.0，字号使用负值 = 像素，保证在高 DPI 下清晰且与像素布局一致。
    """
    import tkinter.font as tkfont
    key = (size, bold)
    f = _FONT_CACHE.get(key)
    if f is None:
        px = max(9, int(round(size * 1.36)))
        f = tkfont.Font(family=UI_FONT, size=-px, weight="bold" if bold else "normal")
        _FONT_CACHE[key] = f
    return f


def _hex_rgb(color):
    color = (color or "#FFFFFF").lstrip("#")
    return int(color[0:2], 16), int(color[2:4], 16), int(color[4:6], 16)


def _png_write(path, w, h, rgba):
    import zlib
    def chunk(tag, payload):
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    raw = bytearray()
    stride = w * 4
    for y in range(h):
        raw.append(0)
        raw.extend(rgba[y * stride:(y + 1) * stride])
    data = (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes(raw), 6))
            + chunk(b"IEND", b""))
    with open(path, "wb") as f:
        f.write(data)


_IMG_DIR = []


def _ui_img_dir():
    if _IMG_DIR:
        return _IMG_DIR[0]
    import tempfile
    base = os.path.join(tempfile.gettempdir(), "phonemic_ui_cache")
    try:
        os.makedirs(base, exist_ok=True)
        _IMG_DIR.append(base)
    except Exception:  # noqa: BLE001
        _IMG_DIR.append(tempfile.mkdtemp(prefix="phonemic_ui_"))
    return _IMG_DIR[0]


def _round_png(w, h, radius, fill, stroke=None, stroke_w=0):
    """生成抗锯齿圆角矩形 PNG（超采样 3 次垂直 + 水平解析覆盖），返回文件路径（带缓存）。"""
    w = max(2, int(round(w)))
    h = max(2, int(round(h)))
    r = min(float(radius), w / 2.0, h / 2.0)
    key = "%dx%d_r%.1f_%s_%s_%s" % (w, h, r, (fill or "").lstrip("#"),
                                    (stroke or "").lstrip("#"), int(stroke_w))
    path = os.path.join(_ui_img_dir(), key + ".png")
    if os.path.isfile(path):
        return path

    fr, fg, fb = _hex_rgb(fill)
    sr, sg, sb = _hex_rgb(stroke) if stroke else (fr, fg, fb)
    sw = float(stroke_w) if stroke else 0.0
    inner = max(0.0, r - sw)
    ss = 2 if w * h > 120000 else 3
    data = bytearray(w * h * 4)
    hw, hh = w / 2.0, h / 2.0
    for y in range(h):
        acc = None
        bacc = None
        for sy in range(ss):
            py = y + (sy + 0.5) / ss
            dy = max(abs(py - hh) - (hh - r), 0.0)
            if dy > r:
                continue
            span = (hw - r) + math.sqrt(max(0.0, r * r - dy * dy))
            if acc is None:
                acc = [0.0] * w
                bacc = [0.0] * w
            x0 = hw - span
            x1 = hw + span
            for x in range(max(0, int(x0)), min(w, int(math.ceil(x1)))):
                cov = min(x + 1, x1) - max(x, x0)
                if cov <= 0:
                    continue
                cov = min(1.0, cov)
                acc[x] += cov / ss
                if sw > 0.0:
                    idy = max(abs(py - hh) - (hh - r), 0.0)
                    if idy <= inner:
                        ispan = (hw - r) + math.sqrt(max(0.0, inner * inner - idy * idy))
                        icov = min(x + 1, hw + ispan) - max(x, hw - ispan)
                        if icov < 0:
                            icov = 0.0
                        if icov > 1:
                            icov = 1.0
                        bacc[x] += (cov - min(1.0, icov)) / ss
        if acc is None:
            continue
        base = y * w * 4
        for x in range(w):
            a = acc[x]
            if a <= 0.002:
                continue
            alpha = int(round(255 * min(1.0, a)))
            if alpha <= 0:
                continue
            t = min(1.0, bacc[x] / a) if sw > 0.0 else 0.0
            data[base + x * 4] = int(fr * (1 - t) + sr * t)
            data[base + x * 4 + 1] = int(fg * (1 - t) + sg * t)
            data[base + x * 4 + 2] = int(fb * (1 - t) + sb * t)
            data[base + x * 4 + 3] = alpha
    _png_write(path, w, h, data)
    return path


class App:
    """PhoneMic Windows 端主窗口：浅灰渐变 + 圆角卡片 + 胶囊按钮的简化高级感界面。"""

    W = 1240
    H = 800

    def __init__(self):
        self.ui_q = queue.Queue()
        self.ring = Ring()
        self.player = AudioPlayer(self.ring)
        self.session = Session(self.ring, self.ui_q)
        self.discovery = None

        self.wifi_peers = {}        # 服务名 -> (显示名, ip, port)
        self.adb_peers = []         # [(名称, host, port)]
        self.manual_peers = {}      # 名称 -> (显示名, host, port)
        self.adb_tool = None
        self.view = "home"          # home / settings / talk
        self.talk_active = False
        self.level = 0.0
        self.use_virtual = True     # 本程序播放目标：True=虚拟声卡（作为麦克风），False=默认输出（仅监听）
        self.settings_msg = ""
        self.home_notice = ""
        self.cable_busy = False
        self._closing = False
        self._pill_seq = 0
        self._card_seq = 0
        self._circle_ids = {}
        self._circle_c = (self.W // 2, 336)
        self._last_talk_peer = ""
        self._last_talk_status = ""
        self._photos = {}

        self._build_window()
        self.root.after(300, self._poll_adb_async)
        self.root.after(50, self._tick)
        self.root.after(150, self._start_discovery)

    # ---- 窗口 ----

    def _build_window(self):
        self.root = tk.Tk()
        try:
            self.root.tk.call("tk", "scaling", 1.0)   # 字号按像素计，避免 DPI 缩放错位
        except Exception:  # noqa: BLE001
            pass
        self.root.title("PhoneMic")
        self.root.geometry("%dx%d" % (self.W, self.H))
        self.root.resizable(False, False)
        self.root.configure(bg="#EFF1F5")
        self.canvas = tk.Canvas(self.root, width=self.W, height=self.H, bg="#EFF1F5", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._redraw_all()

    # ---- 绘制基础件 ----

    def _img(self, path):
        img = self._photos.get(path)
        if img is None:
            img = tk.PhotoImage(file=path)
            self._photos[path] = img
        return img

    def _round_rect(self, x1, y1, x2, y2, r, **kw):
        """用抗锯齿 PNG 画圆角矩形/圆（替代 None-AA 的 Canvas 多边形）。kw: fill/outline/width/tags。"""
        c = self.canvas
        fill = kw.get("fill") or "#FFFFFF"
        stroke = kw.get("outline") or None
        width = int(kw.get("width", 1) or 1) if stroke else 0
        tags = kw.get("tags")
        w = max(2, int(round(x2 - x1)))
        h = max(2, int(round(y2 - y1)))
        path = _round_png(w, h, r, fill, stroke, width)
        extra = {"tags": tags} if tags is not None else {}
        return c.create_image(x1, y1, image=self._img(path), anchor="nw", **extra)

    def _pill(self, x, y, text, command, style="dark", w=None, h=40, size=10, bold=True):
        c = self.canvas
        if w is None:
            w = _ui_font(size, bold).measure(text) + 44
        if style == "dark":
            fill, fg, outline = UI_PILL_DARK, "#FFFFFF", ""
        elif style == "soft":
            fill, fg, outline = UI_BLUE_SOFT, UI_BLUE, ""
        else:
            fill, fg, outline = UI_CARD, UI_INK, UI_BORDER
        if command is None and style == "soft":
            bold = False
        self._pill_seq += 1
        tag = "pill_%d" % self._pill_seq
        self._round_rect(x, y, x + w, y + h, h / 2.0, fill=fill, outline=outline, width=1, tags=tag)
        c.create_text(x + w / 2.0, y + h / 2.0, text=text, fill=fg, font=_ui_font(size, bold), tags=tag)
        if command is not None:
            c.tag_bind(tag, "<Button-1>", lambda _e: command())
            c.tag_bind(tag, "<Enter>", lambda _e: c.config(cursor="hand2"))
            c.tag_bind(tag, "<Leave>", lambda _e: c.config(cursor=""))
        return w

    def _chip(self, x, y, text, fill=UI_CARD, fg=UI_SUB, outline=UI_BORDER, size=9, h=26, tags=None):
        c = self.canvas
        w = _ui_font(size).measure(text) + 26
        kw = {"tags": tags} if tags is not None else {}
        self._round_rect(x, y, x + w, y + h, h / 2.0, fill=fill, outline=outline, width=1, **kw)
        c.create_text(x + w / 2.0, y + h / 2.0, text=text, fill=fg, font=_ui_font(size), **kw)
        return w

    def _draw_backdrop(self):
        c = self.canvas
        w, h = self.W, self.H
        rt, gt, bt = UI_BG_TOP
        rb, gb, bb = UI_BG_BOT
        for y in range(0, h, 1):
            t = y / float(max(1, h - 1))
            r = int(rt + (rb - rt) * t)
            g = int(gt + (gb - gt) * t)
            b = int(bt + (bb - bt) * t)
            c.create_line(0, y, w, y, fill="#%02x%02x%02x" % (r, g, b))
        # 纯渐变背景：不再叠加大块白色曲面，避免发雾；层次交给纯白卡片 + 细边框

    def _draw_topbar(self):
        c = self.canvas
        self._round_rect(40, 26, 74, 60, 17, fill=UI_PILL_DARK)
        c.create_text(57, 43, text="P", fill="#FFFFFF", font=_ui_font(14, True))
        c.create_text(86, 43, text="PhoneMic", fill=UI_INK, font=_ui_font(16, True), anchor="w")
        x = 242
        for key, label, w in (("home", "设备", 96), ("settings", "虚拟麦克风", 136)):
            active = (self.view == key) or (key == "home" and self.view == "talk")
            self._pill(x, 22, label, lambda k=key: self._switch_view(k),
                       style="dark" if active else "light", w=w, h=40, size=10)
            x += w + 10
        # 右上：状态胶囊 + 圆形设置按钮（参考图右上角的小控件）
        ips = local_ips()
        ip = ips[0] if ips else "未检测到网络"
        text_w = _ui_font(9).measure(ip) + 44
        x2 = self.W - 64 - 48
        x1 = x2 - text_w
        self._round_rect(x1, 27, x2, 57, 15, fill=UI_CARD, outline=UI_BORDER, width=1)
        c.create_text(x1 + 15, 42, text="●", fill="#34C759", font=_ui_font(9))
        c.create_text(x1 + 28, 42, text=ip, fill=UI_SUB, font=_ui_font(9), anchor="w")
        gear_tag = "gear_btn"
        self._round_rect(self.W - 64 - 40, 25, self.W - 64, 62, 18,
                         fill=UI_CARD, outline=UI_BORDER, width=1, tags=gear_tag)
        c.create_text(self.W - 64 - 20, 43, text="⚙", fill=UI_SUB,
                      font=("Segoe UI Symbol", -15), tags=gear_tag)
        c.tag_bind(gear_tag, "<Button-1>", lambda _e: self._switch_view("settings"))
        c.tag_bind(gear_tag, "<Enter>", lambda _e: c.config(cursor="hand2"))
        c.tag_bind(gear_tag, "<Leave>", lambda _e: c.config(cursor=""))

    def _switch_view(self, name):
        if self.view == "talk":
            return
        self.view = name
        self._redraw_all()

    def _redraw_all(self):
        self.canvas.delete("all")
        self._circle_ids = {}
        self._draw_backdrop()
        self._draw_topbar()
        if self.view == "home":
            self._draw_home()
        elif self.view == "settings":
            self._draw_settings()
        else:
            self._draw_talk()

    # ---- 设备列表（合并 Wi‑Fi / USB(adb) / 手动） ----

    def _merged_devices(self):
        items = []
        for _n, (display, host, port) in self.wifi_peers.items():
            items.append((display, host, int(port), "Wi‑Fi"))
        for _n, (display, host, port) in self.manual_peers.items():
            items.append((display, host, int(port), "手动"))
        for model, host, port in self.adb_peers:
            items.append((model, host, int(port), "USB 数据线"))
        seen = set()
        result = []
        for display, host, port, source in items:
            key = (host, port)
            if key in seen:
                continue
            seen.add(key)
            result.append((display, host, port, source))
        return result

    def _draw_device_card(self, dev, x, y, cw, ch, area_tag):
        display, host, port, source = dev
        c = self.canvas
        tag = "devcard_%d" % self._card_seq
        self._card_seq += 1
        tags = (area_tag, tag)
        self._round_rect(x, y, x + cw, y + ch, 24, fill=UI_CARD, outline=UI_BORDER, width=1, tags=tags)
        # 大号“产品图”占位：柔和蓝底 + 手机线框
        cx = x + cw / 2.0
        card_top = y + 24
        self._round_rect(cx - 96, card_top, cx + 96, card_top + 128, 24,
                         fill=UI_BLUE_SOFT, outline="", tags=tags)
        self._round_rect(cx - 34, card_top + 20, cx + 34, card_top + 110, 15,
                         fill="#FFFFFF", outline=UI_INK, width=3, tags=tags)
        self._round_rect(cx - 25, card_top + 34, cx + 25, card_top + 90, 9,
                         fill="#EAF2FF", outline="", tags=tags)
        c.create_line(cx - 11, card_top + 100, cx + 11, card_top + 100, fill=UI_INK,
                      width=3, capstyle="round", tags=tags)
        # 名称（大号）+ 来源 + 提示
        name = display if len(display) <= 13 else display[:12] + "…"
        c.create_text(x + 24, y + ch - 66, text=name, fill=UI_INK,
                      font=_ui_font(20, True), anchor="w", tags=tags)
        self._chip(x + 24, y + ch - 44, source, size=9, h=24, tags=tags)
        c.create_text(x + cw - 24, y + ch - 32, text="点一下连接 →", fill=UI_BLUE,
                      font=_ui_font(10, True), anchor="e", tags=tags)
        c.tag_bind(tag, "<Button-1>", lambda _e, h=host, p=port, d=display: self.session.call(h, p, d))
        c.tag_bind(tag, "<Enter>", lambda _e: c.config(cursor="hand2"))
        c.tag_bind(tag, "<Leave>", lambda _e: c.config(cursor=""))

    def _render_devices(self):
        c = self.canvas
        c.delete("dev_area")
        devices = self._merged_devices()
        top = 252
        if not devices:
            x1, y1, x2, y2 = 64, top, self.W - 64, top + 268
            self._round_rect(x1, y1, x2, y2, 26, fill=UI_CARD, outline=UI_BORDER, width=1, tags="dev_area")
            cy = (y1 + y2) / 2.0
            ring_cx = x1 + 190
            self._round_rect(ring_cx - 92, cy - 92, ring_cx + 92, cy + 92, 92, fill="#EAF0FA", tags="dev_area")
            self._round_rect(ring_cx - 66, cy - 66, ring_cx + 66, cy + 66, 66, fill="#D9E4F5", tags="dev_area")
            self._round_rect(ring_cx - 42, cy - 42, ring_cx + 42, cy + 42, 42, fill="#C3D4F0", tags="dev_area")
            self._round_rect(ring_cx - 20, cy - 34, ring_cx + 20, cy + 34, 10,
                             fill="#FFFFFF", outline=UI_INK, width=3, tags="dev_area")
            tx = x1 + 360
            c.create_text(tx, cy - 34, text="正在搜索附近的手机…", fill=UI_INK,
                          font=_ui_font(18, True), anchor="w", tags="dev_area")
            c.create_text(tx, cy + 4, text="请在手机上打开 PhoneMic（手机端首页会显示本机 IP）",
                          fill=UI_SUB, font=_ui_font(11), anchor="w", tags="dev_area")
            self._chip(tx, cy + 30, "不在同一 Wi‑Fi？用数据线或网络共享，再点“+ 手动连接手机”",
                       size=9, h=26, tags="dev_area")
            return
        cw, ch, gap = 340, 240, 20
        for i, dev in enumerate(devices[:6]):
            col = i % 3
            row = i // 3
            x = 64 + col * (cw + gap)
            y = top + row * (ch + gap)
            self._draw_device_card(dev, x, y, cw, ch, "dev_area")

    def _draw_home(self):
        c = self.canvas
        c.create_text(64, 128, text="设备", fill=UI_INK, font=_ui_font(30, True), anchor="w")
        c.create_text(64, 168, text="同一 Wi‑Fi 自动发现；不在同一网络时可用 USB 数据线，或开启 USB / 蓝牙网络共享后手动连接",
                      fill=UI_SUB, font=_ui_font(11), anchor="w")
        w1 = self._pill(64, 194, "+ 手动连接手机（输入 IP）", self._open_manual_dialog, style="dark", h=44, size=10)
        hint = self.home_notice
        if not hint:
            if self.adb_tool is None:
                hint = "未检测到 adb（USB 数据线自动连接为可选功能）"
            elif not self.adb_peers:
                hint = "已检测到 adb：数据线连接手机并允许 USB 调试后会自动出现"
        if hint:
            self._chip(64 + w1 + 12, 203, hint[:46], size=9, h=26)
        self._render_devices()
        c.create_text(64, self.H - 22,
                      text="提示：蓝牙本身不能传麦克风音频；USB / 蓝牙网络共享属于网络连接，可用“+ 手动连接手机”输入手机显示的 IP（端口 50007）",
                      fill=UI_FAINT, font=_ui_font(9), anchor="w")

    def _open_manual_dialog(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("手动连接手机")
        dlg.configure(bg="#F5F6F9")
        dlg.geometry("470x280")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()
        tk.Label(dlg, text="手动连接手机", bg="#F5F6F9", fg=UI_INK,
                 font=_ui_font(12, True)).pack(anchor="w", padx=24, pady=(20, 4))
        tk.Label(dlg, text="在手机 PhoneMic 首页可以看到本机 IP。\n适用于 USB 网络共享 / 蓝牙网络共享 / 跨网段等场景。",
                 bg="#F5F6F9", fg=UI_SUB, font=_ui_font(8), justify="left").pack(anchor="w", padx=24)
        row = tk.Frame(dlg, bg="#F5F6F9")
        row.pack(fill="x", padx=24, pady=(14, 8))
        ip_var = tk.StringVar()
        port_var = tk.StringVar(value=str(PORT))
        e1 = tk.Entry(row, textvariable=ip_var, font=_ui_font(10), relief="flat", highlightthickness=1,
                      highlightbackground=UI_BORDER, highlightcolor=UI_BLUE, bg="white")
        e1.pack(side="left", fill="x", expand=True, ipady=6)
        tk.Label(row, text=":", bg="#F5F6F9", fg=UI_SUB, font=_ui_font(10)).pack(side="left", padx=6)
        e2 = tk.Entry(row, textvariable=port_var, font=_ui_font(10), relief="flat", highlightthickness=1,
                      highlightbackground=UI_BORDER, highlightcolor=UI_BLUE, bg="white", width=7)
        e2.pack(side="left", ipady=6)
        err = tk.Label(dlg, text="", bg="#F5F6F9", fg=UI_RED, font=_ui_font(8))
        err.pack(anchor="w", padx=24)

        def submit(_e=None):
            text = ip_var.get().strip()
            if ":" in text:
                parsed = parse_host_port(text)
            else:
                try:
                    port = int(port_var.get().strip() or PORT)
                except ValueError:
                    port = -1
                parsed = (text, port) if text and 0 < port <= 65535 else None
            if not parsed:
                err.config(text="请输入正确的手机 IP（例如 192.168.43.1）和端口（默认 50007）")
                return
            host, port = parsed
            name = "manual:%s:%d" % (host, port)
            self.manual_peers[name] = (host, host, port)
            dlg.destroy()
            if self.view != "home":
                self.view = "home"
                self._redraw_all()
            else:
                self._render_devices()
            self.session.call(host, port, host)

        btns = tk.Frame(dlg, bg="#F5F6F9")
        btns.pack(fill="x", padx=24, pady=(6, 0))
        tk.Button(btns, text="连接", command=submit, relief="flat", bg=UI_PILL_DARK, fg="white",
                  activebackground="#2A2D35", activeforeground="white", font=_ui_font(9, True),
                  padx=24, pady=6, cursor="hand2", bd=0).pack(side="right")
        tk.Button(btns, text="取消", command=dlg.destroy, relief="flat", bg="#FFFFFF", fg=UI_INK,
                  highlightthickness=1, highlightbackground=UI_BORDER, font=_ui_font(9),
                  padx=24, pady=6, cursor="hand2", bd=0).pack(side="right", padx=(0, 10))
        e1.focus_set()
        dlg.bind("<Return>", submit)
        dlg.bind("<Escape>", lambda _e: dlg.destroy())

    # ---- 虚拟麦克风页 ----

    def _draw_settings(self):
        c = self.canvas
        c.create_text(64, 120, text="虚拟麦克风", fill=UI_INK, font=_ui_font(26, True), anchor="w")
        c.create_text(64, 154, text="只在说话时使用虚拟声卡；不用时保持系统原样（本程序从不修改系统默认输出 / 默认输入设备）",
                      fill=UI_SUB, font=_ui_font(10), anchor="w")
        self._render_settings()

    def _render_settings(self):
        c = self.canvas
        c.delete("v_settings")
        has_virtual = AudioPlayer.find_virtual_device() is not None
        self.has_virtual = has_virtual
        target_text, target_virtual, _ = self.player.current_target()

        # 卡片 1：当前输出目标（仅本程序）
        x1, y1, x2, y2 = 64, 186, 640, 392

        self._round_rect(x1, y1, x2, y2, 24, fill=UI_CARD, outline=UI_BORDER, width=1, tags="v_settings")
        c.create_text(x1 + 28, y1 + 34, text="当前输出目标（仅本程序）", fill=UI_SUB, font=_ui_font(10),
                      anchor="w", tags="v_settings")
        c.create_text(x1 + 28, y1 + 74, text=target_text, fill=UI_INK, font=_ui_font(17, True),
                      anchor="w", tags="v_settings")
        if target_virtual:
            desc = "说话时声音写入虚拟声卡，其它软件把麦克风选为 CABLE Output 即可。"
        elif has_virtual:
            desc = "说话时只从电脑扬声器播放（仅监听）。"
        else:
            desc = "未安装虚拟声卡；说话时只会从扬声器播放。"
        c.create_text(x1 + 28, y1 + 106, text=desc, fill=UI_SUB, font=_ui_font(10), anchor="w", tags="v_settings")
        self._pill(x1 + 28, y1 + 136, "使用虚拟声卡（作为麦克风）", lambda: self._set_output(True),
                   style="dark" if target_virtual else "light", h=40, size=10)
        self._pill(x1 + 306, y1 + 136, "切回默认输出（仅监听）", lambda: self._set_output(False),
                   style="light" if target_virtual else "dark", h=40, size=10)

        # 卡片 2：驱动管理（独立功能，与“切回默认输出”互不绑定）
        x1, y1, x2, y2 = 64, 416, 640, 644

        self._round_rect(x1, y1, x2, y2, 24, fill=UI_CARD, outline=UI_BORDER, width=1, tags="v_settings")
        c.create_text(x1 + 28, y1 + 34, text="虚拟声卡驱动（独立功能）", fill=UI_SUB, font=_ui_font(10),
                      anchor="w", tags="v_settings")
        state_text = "已安装：CABLE Input / CABLE Output" if has_virtual else "未安装"
        c.create_text(x1 + 28, y1 + 70, text=state_text, fill=UI_INK, font=_ui_font(15, True),
                      anchor="w", tags="v_settings")
        c.create_text(x1 + 28, y1 + 102,
                      text="安装 / 卸载驱动不会改动系统的默认输出、默认输入设备；卸载前若正在使用会先停止使用并切回原输出。",
                      fill=UI_SUB, font=_ui_font(9), anchor="w", width=x2 - x1 - 56, tags="v_settings")
        if has_virtual:
            self._pill(x1 + 28, y1 + 136, "卸载虚拟声卡驱动（需管理员授权）", self._on_restore_cable,
                       style="light", h=40, size=10)
        else:
            self._pill(x1 + 28, y1 + 136, "一键安装虚拟声卡（需管理员授权）", self._on_install_cable,
                       style="dark", h=40, size=10)
        if self.settings_msg:
            c.create_text(x1 + 28, y1 + 198, text=self.settings_msg, fill=UI_BLUE, font=_ui_font(9),
                          anchor="nw", width=x2 - x1 - 56, tags="v_settings")

        # 卡片 3：连接方式说明
        x1, y1, x2, y2 = 664, 186, self.W - 64, 644

        self._round_rect(x1, y1, x2, y2, 24, fill=UI_CARD, outline=UI_BORDER, width=1, tags="v_settings")
        c.create_text(x1 + 26, y1 + 34, text="连接方式", fill=UI_SUB, font=_ui_font(10), anchor="w", tags="v_settings")
        lines = [
            ("同一 Wi‑Fi", "自动发现，点设备卡片即可连接"),
            ("USB 数据线", "手机开 USB 调试并允许本机，电脑装有 adb 时自动出现设备"),
            ("USB / 蓝牙网络共享", "手机开网络共享后，在“设备”页点“+ 手动连接手机”，输入手机显示的 IP"),
            ("热点 / 跨网段", "让电脑连手机热点，或手动输入手机 IP（端口 50007）"),
            ("蓝牙本身", "系统不允许第三方应用用蓝牙传麦克风音频，请用上面任一方式"),
        ]
        yy = y1 + 74
        for title, body in lines:
            c.create_text(x1 + 26, yy, text="•  " + title, fill=UI_INK, font=_ui_font(10, True),
                          anchor="w", tags="v_settings")
            c.create_text(x1 + 42, yy + 24, text=body, fill=UI_SUB, font=_ui_font(9),
                          anchor="w", width=x2 - x1 - 70, tags="v_settings")
            yy += 72

    def _set_output(self, use_virtual):
        """独立功能：切换本程序播放目标（虚拟声卡 / 默认输出），不影响系统默认设备。"""
        if use_virtual and AudioPlayer.find_virtual_device() is None:
            self.settings_msg = "还没有安装虚拟声卡：请先在下面安装驱动，再选择“使用虚拟声卡”。"
            self._render_settings()
            return
        self.use_virtual = bool(use_virtual)
        if self.player.available:
            if self.talk_active:
                try:
                    self.player.switch_output(self.use_virtual)
                    self.settings_msg = "已切换为：%s" % (
                        self.player.device_name or ("虚拟声卡" if self.use_virtual else "默认输出设备"))
                except Exception as e:  # noqa: BLE001
                    self.settings_msg = "切换输出失败：%s" % e
            else:
                self.player.use_virtual = self.use_virtual
                self.settings_msg = "已设为：%s（下次说话时生效；未使用时不会占用设备）" % (
                    "虚拟声卡（作为麦克风）" if self.use_virtual else "默认输出设备（仅监听）")
        else:
            self.settings_msg = "当前系统不支持内置播放，仅保存偏好"
        self._render_settings()
        if self.talk_active:
            self._refresh_talk_texts()

    # ---- 说话页 ----

    def _talk_target_state(self):
        has_virtual = AudioPlayer.find_virtual_device() is not None
        if self.talk_active:
            target_text, is_virtual, _ = self.player.current_target()
            return target_text, is_virtual, has_virtual
        if self.use_virtual and has_virtual:
            return "虚拟声卡 CABLE Input", True, has_virtual
        return "默认输出设备", False, has_virtual

    def _draw_talk_target(self):
        c = self.canvas
        c.delete("talk_target")
        target_text, is_virtual, _ = self._talk_target_state()
        text = "输出：" + target_text
        w = _ui_font(9).measure(text) + 30
        x2 = self.W - 64
        x1 = x2 - w
        self._round_rect(x1, 30, x2, 60, 15, fill=UI_CARD, outline=UI_BORDER, width=1, tags=("talk_target",))
        c.create_text((x1 + x2) / 2.0, 45, text=text, fill=UI_BLUE if is_virtual else UI_SUB,
                      font=_ui_font(9), tags=("talk_target",))

    def _refresh_talk_texts(self):
        if self.view != "talk" or not hasattr(self, "_talk_peer"):
            return
        c = self.canvas
        c.itemconfig(self._talk_peer, text=("已连接：" + self._last_talk_peer) if self._last_talk_peer else "")
        c.itemconfig(self._talk_status, text=self._last_talk_status)
        target_text, is_virtual, has_virtual = self._talk_target_state()
        if is_virtual:
            foot = "声音已写入虚拟声卡（%s）：在其它软件里把麦克风选为 CABLE Output 即可；不用时系统保持原样" % target_text
        elif has_virtual:
            foot = "当前仅从扬声器播放（仅监听）：可点下方切换为“使用虚拟声卡（作为麦克风）”"
        else:
            foot = "未安装虚拟声卡：当前仅从扬声器播放；可在“虚拟麦克风”页一键安装"
        c.itemconfig(self._talk_foot, text=foot)
        self._draw_talk_target()
        c.delete("talk_quick")
        if has_virtual:
            label = "切回默认输出（仅监听）" if is_virtual else "使用虚拟声卡（作为麦克风）"
            self._pill_quick(self.W // 2 - 104, 688, label, not is_virtual)

    def _pill_quick(self, x, y, label, use_virtual):
        c = self.canvas
        w = _ui_font(10, True).measure(label) + 44
        h = 40
        tag = "talk_quick"
        self._round_rect(x, y, x + w, y + h, h / 2.0, fill=UI_CARD, outline=UI_BORDER, width=1, tags=tag)
        c.create_text(x + w / 2.0, y + h / 2.0, text=label, fill=UI_INK, font=_ui_font(10, True), tags=tag)
        c.tag_bind(tag, "<Button-1>", lambda _e: self._quick_toggle_output(use_virtual))
        c.tag_bind(tag, "<Enter>", lambda _e: c.config(cursor="hand2"))
        c.tag_bind(tag, "<Leave>", lambda _e: c.config(cursor=""))

    def _quick_toggle_output(self, use_virtual):
        self._set_output(use_virtual)
        if self.view == "talk":
            self._refresh_talk_texts()

    def _draw_talk(self):
        c = self.canvas
        self._pill(64, 24, "←  返回", self._on_back, style="light", h=42, size=10)
        cx, cy = self._circle_c
        self._circle_ids = {}
        self._halo_size = 472
        self._ring_size = 396
        self._disc_size = 308
        self._circle_ids["halo"] = self._round_rect(
            cx - self._halo_size / 2, cy - self._halo_size / 2,
            cx + self._halo_size / 2, cy + self._halo_size / 2,
            self._halo_size / 2, fill="#E9EEF7")
        self._circle_ids["ring"] = self._round_rect(
            cx - self._ring_size / 2, cy - self._ring_size / 2,
            cx + self._ring_size / 2, cy + self._ring_size / 2,
            self._ring_size / 2, fill="#D8E3F5")
        self._circle_ids["disc"] = self._round_rect(
            cx - self._disc_size / 2, cy - self._disc_size / 2,
            cx + self._disc_size / 2, cy + self._disc_size / 2,
            self._disc_size / 2, fill="#7FA8F2")
        self._circle_ids["text"] = c.create_text(cx, cy + 4, text="等待手机开启麦克风", fill="#FFFFFF",
                                                 font=_ui_font(14, True), width=230, justify="center")
        self._talk_peer = c.create_text(self.W // 2, 606, text="", fill=UI_INK, font=_ui_font(22, True))
        self._talk_status = c.create_text(self.W // 2, 642, text="", fill=UI_SUB, font=_ui_font(11),
                                          width=780, justify="center")
        self._talk_foot = c.create_text(self.W // 2, self.H - 22, text="", fill=UI_FAINT,
                                        font=_ui_font(9), width=920, justify="center")
        self._refresh_talk_texts()
        self._update_circle(self.level, False)

    def _update_circle(self, level, receiving):
        if not self._circle_ids:
            return
        c = self.canvas
        if receiving and level > 0.42:
            color = "#1D4ED8"
        elif receiving and level > 0.12:
            color = "#2563EB"
        elif receiving:
            color = "#3B82F6"
        else:
            color = "#7FA8F2"
        size = getattr(self, "_disc_size", 308)
        path = _round_png(size, size, size / 2.0, color)
        c.itemconfig(self._circle_ids["disc"], image=self._img(path))
        c.itemconfig(self._circle_ids["text"], text="手机正在说话…" if receiving else "等待手机开启麦克风")

    # ---- 会话联动 ----

    def _enter_talk(self, peer, status):
        first = not self.talk_active
        self.talk_active = True
        self._last_talk_peer = peer or ""
        self._last_talk_status = status or ""
        if first:
            self.level = 0.0
            self.ring.reset()
            if self.player.available and self.player.stream is None:
                try:
                    self.player.use_virtual = self.use_virtual
                    self.player.start()
                except Exception as e:  # noqa: BLE001
                    self._last_talk_status = "播放启动失败：%s" % e
            self.view = "talk"
            self._redraw_all()
        else:
            if self.view != "talk":
                self.view = "talk"
                self._redraw_all()
            else:
                self._refresh_talk_texts()

    def _enter_home(self, hint):
        self.talk_active = False
        self.player.stop()
        self.ring.reset()
        self.level = 0.0
        if hint:
            self.home_notice = hint
        self.view = "home"
        self._redraw_all()

    def _handle(self, event):
        kind = event[0]
        if kind == "peers":
            if event[1] != self.wifi_peers:
                self.wifi_peers = event[1]
                if self.view == "home":
                    self._render_devices()
        elif kind == "adb":
            tool, devices = event[1], event[2]
            changed = (tool != self.adb_tool or devices != self.adb_peers)
            self.adb_tool, self.adb_peers = tool, devices
            if changed and self.view == "home":
                self._redraw_all()
            if not self._closing:
                self.root.after(2500, self._poll_adb_async)
        elif kind == "talk":
            self._enter_talk(event[1], event[2])
        elif kind == "home":
            self._enter_home(event[1])
        elif kind in ("cable_progress", "restore_progress"):
            self.settings_msg = event[1]
            if self.view == "settings":
                self._render_settings()
            elif self.view == "talk":
                self.canvas.itemconfig(self._talk_status, text=event[1])
            elif self.view == "home":
                self.home_notice = event[1]
                self._redraw_all()
        elif kind == "cable_done":
            self._finish_cable_install(event[1], event[2])
        elif kind == "restore_done":
            self._finish_restore(event[1], event[2])

    def _tick(self):
        try:
            while True:
                self._handle(self.ui_q.get_nowait())
        except queue.Empty:
            pass
        if self.view == "talk" and self.talk_active:
            peak = self.ring.consume_peak()
            target = min(1.0, peak * 1.8)
            self.level = max(target, self.level * 0.85)
            receiving = (time.time() - self.session.last_frame) < 0.4
            self._update_circle(self.level, receiving)
        self.root.after(50, self._tick)

    def _start_discovery(self):
        try:
            self.discovery = Discovery(self.ui_q, self.session.adopt)
            self.discovery.start()
        except Exception as e:  # noqa: BLE001
            self.home_notice = "发现服务启动失败：%s（请检查 50007 端口占用 / 防火墙）" % e
            if self.view == "home":
                self._redraw_all()

    def _poll_adb_async(self):
        def run():
            try:
                tool = _adb_path()
                devices = adb_devices() if tool else []
            except Exception:  # noqa: BLE001
                tool, devices = None, []
            self.ui_q.put(("adb", tool, devices))
        threading.Thread(target=run, daemon=True).start()

    # ---- 虚拟声卡：安装（独立功能） ----

    def _on_install_cable(self):
        if self.cable_busy:
            return
        self.cable_busy = True
        self.settings_msg = "正在准备虚拟声卡驱动包…"
        if self.view == "settings":
            self._render_settings()

        def progress(text):
            self.ui_q.put(("cable_progress", text))

        def done(ok, message):
            self.ui_q.put(("cable_done", ok, message))

        threading.Thread(
            target=install_virtual_cable,
            args=(progress, done, AudioPlayer.find_virtual_device),
            daemon=True,
        ).start()

    def _finish_cable_install(self, ok, message):
        self.cable_busy = False
        self.settings_msg = message
        has_virtual = AudioPlayer.find_virtual_device() is not None
        if ok and has_virtual and self.talk_active and self.player.available:
            try:
                self.player.stop()
                self.ring.reset()
                self.player.use_virtual = self.use_virtual
                self.player.start()
            except Exception as e:  # noqa: BLE001
                self.settings_msg = "播放启动失败：%s" % e
        if self.view == "settings":
            self._render_settings()
        elif self.view == "talk":
            self._refresh_talk_texts()
        elif self.view == "home":
            self._redraw_all()

    # ---- 虚拟声卡：卸载驱动（独立功能，不改系统默认设备） ----

    def _on_restore_cable(self):
        if self.cable_busy:
            return
        self.cable_busy = True
        self.settings_msg = "正在准备卸载虚拟声卡驱动…"
        if self.view == "settings":
            self._render_settings()

        def progress(text):
            self.ui_q.put(("restore_progress", text))

        def done(ok, message):
            self.ui_q.put(("restore_done", ok, message))

        threading.Thread(
            target=uninstall_virtual_cable,
            args=(progress, done, AudioPlayer.find_virtual_device),
            daemon=True,
        ).start()

    def _finish_restore(self, ok, message):
        self.cable_busy = False
        self.settings_msg = message
        still_installed = AudioPlayer.find_virtual_device() is not None
        if ok and not still_installed:
            # 驱动已卸载：若正在使用虚拟声卡，仅让本程序停止使用并切回默认输出（系统默认设备从未被改动）
            self.use_virtual = False
            if self.talk_active and self.player.available:
                try:
                    self.player.stop()
                    self.ring.reset()
                    self.player.use_virtual = False
                    self.player.start()
                except Exception as e:  # noqa: BLE001
                    self.settings_msg = "播放启动失败：%s" % e
        if self.view == "settings":
            self._render_settings()
        elif self.view == "talk":
            self._refresh_talk_texts()
        elif self.view == "home":
            self._redraw_all()

    # ---- 退出 ----

    def _on_back(self):
        self.session.hangup()
        self._enter_home("已断开连接。点一下设备卡片可重新连接")

    def _on_close(self):
        self._closing = True
        try:
            self.session.hangup()
            self.player.stop()
            if self.discovery is not None:
                self.discovery.stop()
        except Exception:  # noqa: BLE001
            pass
        self.root.destroy()


def _selftest():
    """无界面自检（用于验证 EXE / 脚本能否正常运行）：帧解析、重采样、环形缓冲、mDNS 报文、waveOut 设备枚举。"""
    lines = []
    ok = True
    try:
        samples = [100, -32768, 32767, 0]
        pkt = struct.pack("<III", len(samples), 48000, 1) + struct.pack("<4h", *samples)
        frames = FrameParser().feed(pkt)
        assert len(frames) == 1 and len(frames[0]) == 4
        lines.append("FrameParser OK")

        mono441 = struct.pack("<III", 441, 44100, 1) + struct.pack("<441h", *([1000] * 441))
        f2 = FrameParser().feed(mono441)
        assert len(f2) == 1 and len(f2[0]) in (479, 480, 481)
        lines.append("Resample OK")

        ring = Ring(seconds=1)
        ring.append([0.5, -0.25])
        assert ring.consume_peak() == 0.5
        assert ring.read(3) == [0.5, -0.25, 0.0]
        lines.append("Ring OK")

        msg = _build_message(
            questions=[(SERVICE_TYPE, _TYPE_PTR)],
            answers=[_rr(SERVICE_TYPE, _TYPE_PTR, _encode_name("PhoneMic-Test." + SERVICE_TYPE))],
            flags=0x8400,
        )
        name, off = _decode_name(msg, 12)
        assert name.lower() == SERVICE_TYPE.rstrip(".").lower()
        assert len(msg) > 20
        # 检查 _handle_packet 能解析一个真实响应报文
        d = Discovery(lambda _e: None, lambda _c: None)
        d._handle_packet(msg)
        lines.append("mDNS codec OK, my_name=%s" % Discovery.my_name())

        assert parse_host_port("192.168.43.1") == ("192.168.43.1", 50007)
        assert parse_host_port("10.0.0.2:60000") == ("10.0.0.2", 60000)
        assert parse_host_port("http://192.168.137.1:50007/") == ("192.168.137.1", 50007)
        assert parse_host_port("") is None
        assert parse_host_port("1.2.3.4:abc") is None
        assert isinstance(local_ips(), list)
        assert isinstance(adb_devices(), list)
        lines.append("conn helpers OK (adb=%s, ips=%d)" % (bool(_adb_path()), len(local_ips())))

        p2 = AudioPlayer(Ring(seconds=1))
        p2.switch_output(False)
        _t, is_virtual, _hv = p2.current_target()
        assert is_virtual is False
        p2.switch_output(True)
        assert p2.use_virtual is True
        assert isinstance(p2.current_target()[0], str)
        lines.append("output split OK")

        img_path = _round_png(46, 26, 13, "#FFFFFF", "#000000", 1)
        assert os.path.isfile(img_path) and os.path.getsize(img_path) > 0
        lines.append("AA image OK")

        if os.name == "nt" and ctypes is not None:
            count = int(ctypes.windll.winmm.waveOutGetNumDevs())
            lines.append("waveOut devices=%d virtual=%s" % (count, AudioPlayer.find_virtual_device()))
        lines.append("selftest result: OK")
    except Exception as e:  # noqa: BLE001
        ok = False
        lines.append("selftest FAIL: %r" % (e,))
    text = "\n".join(lines)
    print(text)
    try:
        import tempfile
        path = os.path.join(tempfile.gettempdir(), "phonemic_selftest.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write(text + "\n")
    except Exception:  # noqa: BLE001
        pass
    return 0 if ok else 1


def main():
    _enable_dpi_awareness()
    if "--selftest" in sys.argv:
        sys.exit(_selftest())
    if "--uitest" in sys.argv:
        app = App()
        app.root.withdraw()
        app.root.update()
        for view in ("home", "settings", "talk"):
            app.view = view
            app._redraw_all()
            app.root.update()
        app.root.destroy()
        print("UI OK")
        sys.exit(0)
    App().root.mainloop()


if __name__ == "__main__":
    main()
