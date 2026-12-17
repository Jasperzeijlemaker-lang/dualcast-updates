#!/usr/bin/env python3
"""
DualCast Receiver for Linux (made for the MeLE PCG02 stick, works on any Intel mini PC).

Speaks the same protocol as the Android TV receiver, so the phone app needs no changes:
  TCP 47700  control (JSON lines): hello/displays, start/stop, cursor, identify, snip, capture, keyframe, touch
  TCP 47701  video: one JSON header line, then packets [int32 len][int64 ptsUs][byte flags][payload]
  TCP 47702  audio: one JSON header line, then PCM 16-bit LE
  UDP 47703  TV-drawn pointer (unused here: the phone draws the pointer into the picture)
  mDNS       _dualcast._tcp

Each monitor (sway output) gets one full-screen window. A monitor that stretches one picture
over two panels is split into two panes, exactly like the Android receiver. Video is decoded
by the Intel chip (VA-API) when available, otherwise in software.
"""
VERSION = "L1.6"

import base64, fcntl, hashlib, json, os, re, socket, struct, subprocess, sys, threading, time, urllib.request, queue

import gi
gi.require_version("Gst", "1.0")
gi.require_version("GstVideo", "1.0")
gi.require_version("Gtk", "3.0")
gi.require_version("GdkPixbuf", "2.0")
from gi.repository import Gst, GstVideo, Gtk, Gdk, GLib, GdkPixbuf  # noqa: E402

CONTROL_PORT, VIDEO_PORT, AUDIO_PORT, POINTER_PORT = 47700, 47701, 47702, 47703
FLAG_CONFIG, FLAG_KEY = 1, 2
UPDATE_URL = "https://raw.githubusercontent.com/Jasperzeijlemaker-lang/dualcast-updates/main/linux/latest.json"
NAME = "DualCast · " + (os.environ.get("DUALCAST_NAME") or socket.gethostname())


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def pane_key(screen, part):
    return screen * 4 + (part + 1)


def ip_address():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "not on Wi-Fi yet"


# --------------------------------------------------------------------------- monitors

def swaymsg(*args, t=None):
    cmd = ["swaymsg"] + (["-t", t] if t else []) + list(args)
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return ""


def sway_outputs():
    """Active monitors, HDMI first, so the dual monitor (HDMI) is the first screen."""
    try:
        outs = json.loads(swaymsg(t="get_outputs") or "[]")
    except ValueError:
        outs = []
    outs = [o for o in outs if o.get("active")]
    outs.sort(key=lambda o: (not o["name"].startswith("HDMI"), o["name"]))
    return outs


def monitors():
    """[(name, width, height, fps, label)] for each monitor."""
    outs = sway_outputs()
    if outs:
        res = []
        for o in outs:
            m = o.get("current_mode") or {}
            w = m.get("width") or o["rect"]["width"]
            h = m.get("height") or o["rect"]["height"]
            fps = (m.get("refresh") or 60000) / 1000.0
            label = " ".join(x for x in (o.get("make"), o.get("model")) if x and x != "Unknown").strip() or o["name"]
            res.append((o["name"], w, h, fps, label))
        return res
    # Not running under sway (testing on a desktop): use GDK's monitor list.
    d = Gdk.Display.get_default()
    res = []
    for i in range(d.get_n_monitors()):
        m = d.get_monitor(i)
        g = m.get_geometry()
        sc = m.get_scale_factor()
        res.append((f"MON-{i}", g.width * sc, g.height * sc, (m.get_refresh_rate() or 60000) / 1000.0, m.get_model() or f"Monitor {i + 1}"))
    return res


def decoder_for(codec):
    enc = "h265" if "hevc" in codec else "h264"
    for name in (f"va{enc}dec", f"vaapi{enc}dec", f"avdec_{enc}"):
        if Gst.ElementFactory.find(name):
            return enc, name
    return enc, None


def hw_decoding():
    return any(Gst.ElementFactory.find(n) for n in ("vah265dec", "vaapih265dec"))


def hello(kind):
    disp = [{"i": i, "w": w, "h": h, "fps": fps, "name": label, "hdr": False}
            for i, (_, w, h, fps, label) in enumerate(monitors())]
    big = [3840, 2160] if hw_decoding() else [1920, 1080]
    return {"t": kind, "name": NAME, "displays": disp,
            "decoders": {"video/hevc": big, "video/avc": big},
            "version": VERSION, "pointerUdp": False}


# --------------------------------------------------------------------------- touch + pen

# Android MotionEvent values, so the phone can replay them as-is.
DOWN, UP, MOVE, CANCEL, POINTER_DOWN, POINTER_UP, HOVER_MOVE, HOVER_ENTER, HOVER_EXIT = 0, 1, 2, 3, 5, 6, 7, 9, 10
TOOL_FINGER, TOOL_STYLUS, TOOL_ERASER = 1, 2, 4
BUTTON_STYLUS_PRIMARY, BUTTON_STYLUS_SECONDARY = 32, 64


class Tracker:
    """Turns touch/pen events into Android-style multi-pointer messages (x, y are 0..1)."""

    def __init__(self):
        self.pts = []      # [[id, x, y, pressure, tool]] in pointer-index order
        self.ids = {}      # our sequence -> Android pointer id
        self.buttons = 0

    def _msg(self, action):
        return {"t": "touch", "a": action, "b": self.buttons, "pt": [list(p) for p in self.pts]}

    def _free_id(self):
        used = set(self.ids.values())
        return next(i for i in range(32) if i not in used)

    def down(self, seq, x, y, p, tool):
        if seq in self.ids:
            return self.move(seq, x, y, p)
        pid = self._free_id()
        self.ids[seq] = pid
        self.pts.append([pid, x, y, p, tool])
        idx = len(self.pts) - 1
        return self._msg(DOWN if idx == 0 else POINTER_DOWN | (idx << 8))

    def move(self, seq, x, y, p):
        pid = self.ids.get(seq)
        if pid is None:
            return None
        for pt in self.pts:
            if pt[0] == pid:
                pt[1], pt[2], pt[3] = x, y, p
        return self._msg(MOVE)

    def up(self, seq, x, y, p):
        pid = self.ids.pop(seq, None)
        if pid is None:
            return None
        idx = next(i for i, pt in enumerate(self.pts) if pt[0] == pid)
        self.pts[idx][1], self.pts[idx][2], self.pts[idx][3] = x, y, 0.0
        msg = self._msg(UP if len(self.pts) == 1 else POINTER_UP | (idx << 8))
        del self.pts[idx]
        return msg

    def cancel(self):
        if not self.pts:
            return None
        msg = self._msg(CANCEL)
        self.pts.clear(); self.ids.clear()
        return msg

    def hover(self, action, x, y, tool):
        """Pen near the screen but not touching (enter / move / exit)."""
        return {"t": "touch", "a": action, "b": self.buttons, "pt": [[0, x, y, 0.0, tool]]}


# --------------------------------------------------------------------------- one pane

CSS = b"""
window, .pane { background-color: #000000; }
.idle { color: #cfd3dc; }
.num { color: #ffffff; background-color: rgba(59,91,219,0.92); border-radius: 48px; }
"""


class Pane(Gtk.Overlay):
    """One separate screen on a monitor (the whole monitor, or one half of a split monitor)."""

    use_gl = False    # decided at startup by gpu_works()

    def __init__(self, app, key, label):
        super().__init__()
        self.app, self.key, self.label = app, key, label
        self.get_style_context().add_class("pane")
        self.pipeline = self.src = self.video = None
        self.codec = None
        self.rebuilds = []
        self.last = None          # (Gst.Buffer, Gst.Caps) of the newest decoded frame
        self.config = None        # codec setup bytes, put in front of the next key frame
        self.gen = 0
        self.frames = 0
        self.frozen = None        # GdkPixbuf while snipping
        self.box = None
        self.tracker = Tracker()
        self.last_move = 0.0

        self.base = Gtk.EventBox()
        self.base.get_style_context().add_class("pane")
        self.add(self.base)

        self.idle = Gtk.Label()
        self.idle.get_style_context().add_class("idle")
        self.idle.set_justify(Gtk.Justification.CENTER)
        self.add_overlay(self.idle)

        self.snip = Gtk.DrawingArea()
        self.snip.connect("draw", self._draw_snip)
        self.snip.set_no_show_all(True)
        self.add_overlay(self.snip)

        self.num = Gtk.Label()
        self.num.get_style_context().add_class("num")
        self.num.set_halign(Gtk.Align.CENTER); self.num.set_valign(Gtk.Align.CENTER)
        self.num.set_no_show_all(True)
        self.add_overlay(self.num)

        # Mouse arrow, used when the phone's "TV draws the pointer" switch is on.
        self.cur = Gtk.DrawingArea()
        self.cur.connect("draw", self._draw_cursor)
        self.cur.set_no_show_all(True)
        self.cur_pos = (0.5, 0.5)
        self.add_overlay(self.cur)
        self.set_overlay_pass_through(self.cur, True)

        # Touch and pen land on this invisible layer on top of everything.
        self.touch = Gtk.EventBox()
        self.touch.set_visible_window(False)
        self.touch.add_events(Gdk.EventMask.TOUCH_MASK | Gdk.EventMask.BUTTON_PRESS_MASK | Gdk.EventMask.BUTTON_RELEASE_MASK |
                              Gdk.EventMask.POINTER_MOTION_MASK | Gdk.EventMask.PROXIMITY_IN_MASK | Gdk.EventMask.PROXIMITY_OUT_MASK)
        self.touch.connect("touch-event", self._on_touch)
        self.touch.connect("button-press-event", self._on_pen)
        self.touch.connect("button-release-event", self._on_pen)
        self.touch.connect("motion-notify-event", self._on_pen)
        self.touch.connect("proximity-in-event", self._on_pen)
        self.touch.connect("proximity-out-event", self._on_pen)
        self.add_overlay(self.touch)
        self.connect("size-allocate", lambda *_: self._refresh_idle())
        self._refresh_idle()

    # ---------------- idle text
    def _refresh_idle(self):
        h = max(self.get_allocated_height(), 300)
        big = int(h * 0.06); small = int(h * 0.035)
        self.idle.set_markup(
            f"<span size='{big * 750}' weight='bold'>{GLib.markup_escape_text(self.label)}</span>\n"
            f"<span size='{small * 750}'>{GLib.markup_escape_text(NAME)}  ·  {ip_address()}  ·  {VERSION}\n"
            f"Waiting for your phone. Open DualCast and tap Start casting.</span>")

    # ---------------- video
    def start_stream(self, codec):
        """Main thread. A new video connection: build the decode pipeline; returns (generation, appsrc)."""
        self.stop_stream()
        self.codec = codec
        self.config = None
        self.rebuilds = []
        self.gen += 1
        if not self._build():
            return None
        return self.gen, self.src

    def _teardown(self):
        if self.pipeline:
            self.pipeline.set_state(Gst.State.NULL)
            self.pipeline.get_bus().remove_signal_watch()
        if self.video:
            self.base.remove(self.video)
        self.pipeline = self.src = self.video = None

    def _rebuild(self, gen):
        """Video problem: rebuild the picture on the same connection and ask the phone for a fresh frame."""
        if gen != self.gen or not self.codec:
            return False
        now = time.monotonic()
        self.rebuilds = [t for t in self.rebuilds if now - t < 60] + [now]
        self._teardown()
        if len(self.rebuilds) > 6 or not self._build():
            log(f"pane {self.key}: too many video problems; closing this stream")
            self.stop_stream()
            return False
        self.app.server.send({"t": "keyframe", "s": self.key // 4, "p": self.key % 4 - 1})
        return False

    def _build(self):
        codec = self.codec
        enc, dec_name = decoder_for(codec)
        if not dec_name:
            log("no decoder for", codec)
            return False
        p = Gst.Pipeline.new(f"pane{self.key}")
        src = Gst.ElementFactory.make("appsrc")
        src.set_property("is-live", True)
        src.set_property("format", Gst.Format.TIME)
        src.set_property("do-timestamp", True)
        src.set_property("max-bytes", 16_000_000)
        src.set_property("caps", Gst.Caps.from_string(f"video/x-{enc},stream-format=byte-stream,alignment=au"))
        parse = Gst.ElementFactory.make(f"{enc}parse")
        dec = Gst.ElementFactory.make(dec_name)
        if dec_name.startswith("avdec") and dec.find_property("max-threads"):
            dec.set_property("max-threads", 4)
        raw = Gst.ElementFactory.make("capsfilter")
        raw.set_property("caps", Gst.Caps.from_string("video/x-raw"))     # plain memory, so Snip can copy frames
        q = Gst.ElementFactory.make("queue")
        q.set_property("max-size-buffers", 2); q.set_property("leaky", 2)
        elems = [src, parse, dec, raw, q]
        widget = None
        if Pane.use_gl and Gst.ElementFactory.find("gtkglsink"):
            elems.append(Gst.ElementFactory.make("videoconvert"))   # does nothing when the format already fits
            gl = Gst.ElementFactory.make("gtkglsink")
            gl.set_property("force-aspect-ratio", False)
            sink = Gst.ElementFactory.make("glsinkbin")
            sink.set_property("sink", gl)
            sink.set_property("sync", False)
            widget = gl.get_property("widget")
            elems.append(sink)
        else:
            conv = Gst.ElementFactory.make("videoconvert")
            sink = Gst.ElementFactory.make("gtksink")
            sink.set_property("force-aspect-ratio", False)
            sink.set_property("sync", False)
            widget = sink.get_property("widget")
            elems += [conv, sink]
        for e in elems:
            p.add(e)
        for a, b in zip(elems, elems[1:]):
            a.link(b)
        dec.get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._on_frame)
        bus = p.get_bus()
        bus.add_signal_watch()
        bus.connect("message::error", self._on_error)
        self.base.add(widget)
        widget.show()
        self.idle.hide()
        self.pipeline, self.src, self.video = p, src, widget
        self.frames = 0
        if widget.get_realized():
            p.set_state(Gst.State.PLAYING)
        else:
            # GPU drawing needs its on-screen area ready before the video starts.
            widget.connect("realize", lambda w: GLib.idle_add(lambda: (p.set_state(Gst.State.PLAYING), False)[1]))
        log(f"pane {self.key}: decoding {codec} with {dec_name} -> {'GL' if Pane.use_gl else 'software'} display")
        return True

    def _on_frame(self, pad, info):
        buf = info.get_buffer()
        caps = pad.get_current_caps()
        if buf and caps:
            self.last = (buf, caps)
            self.frames += 1
            if self.frames % 300 == 1:
                log(f"pane {self.key}: drew {self.frames} frames")
        return Gst.PadProbeReturn.OK

    def _on_error(self, bus, msg):
        err, dbg = msg.parse_error()
        log(f"pane {self.key}: video error: {err.message} ({(dbg or '')[:160]})")
        # GPU drawing that fails before the first frame (or says GL) -> draw in software from now on.
        if Pane.use_gl and (self.frames == 0 or "GL" in err.message or "gl" in (dbg or "").lower()):
            log("GPU display failed; switching to software display")
            Pane.use_gl = False
        GLib.idle_add(self._rebuild, self.gen)

    def push(self, gen, data, flags):
        """Network thread."""
        if gen != self.gen:
            return False
        if self.src is None:          # rebuilding right now: skip this frame
            return True
        if flags & FLAG_CONFIG:
            self.config = data
            return True
        if self.config and (flags & FLAG_KEY or self.frames == 0):
            data = self.config + data
        buf = Gst.Buffer.new_wrapped(data)
        if flags & FLAG_KEY == 0:
            buf.set_flags(Gst.BufferFlags.DELTA_UNIT)
        return self.src.emit("push-buffer", buf) == Gst.FlowReturn.OK

    def stop_stream(self, gen=None):
        if gen is not None and gen != self.gen:
            return False
        self._teardown()
        self.codec = None
        self.last = None
        self.cur.hide()
        self.idle.show()
        self._refresh_idle()
        return False

    # ---------------- mouse arrow
    def move_cursor(self, x, y, visible):
        self.cur_pos = (min(max(x, 0.0), 1.0), min(max(y, 0.0), 1.0))
        if visible:
            self.cur.show()
            self.cur.queue_draw()
        else:
            self.cur.hide()

    def _draw_cursor(self, w, cr):
        W, H = w.get_allocated_width(), w.get_allocated_height()
        x, y = self.cur_pos[0] * W, self.cur_pos[1] * H
        k = max(H / 1080.0, 0.6) * 1.6      # arrow size follows the screen height
        pts = [(0, 0), (0, 17), (4, 13), (7, 20), (10, 19), (7, 12), (12, 12)]
        cr.move_to(x + pts[0][0] * k, y + pts[0][1] * k)
        for px, py in pts[1:]:
            cr.line_to(x + px * k, y + py * k)
        cr.close_path()
        cr.set_source_rgb(1, 1, 1); cr.fill_preserve()
        cr.set_line_width(max(1.0, 1.2 * k)); cr.set_source_rgb(0, 0, 0); cr.stroke()
        return False

    # ---------------- identify
    def show_number(self, n):
        h = max(self.get_allocated_height(), 300)
        px = int(h * 0.32)
        self.num.set_markup(f"<span size='{px * 750}' weight='heavy'>  {n}  </span>")
        self.num.show()
        GLib.timeout_add(4000, lambda: (self.num.hide(), False)[1])

    # ---------------- snip / print screen
    def frame_pixbuf(self):
        """The newest decoded frame as an RGB picture (None if nothing is showing)."""
        if not self.last:
            return None
        buf, caps = self.last
        sample = Gst.Sample.new(buf, caps, None, None)
        rgb = GstVideo.video_convert_sample(sample, Gst.Caps.from_string("video/x-raw,format=RGB"), 2 * Gst.SECOND)
        s = rgb.get_caps().get_structure(0)
        w, h = s.get_value("width"), s.get_value("height")
        b = rgb.get_buffer()
        ok, m = b.map(Gst.MapFlags.READ)
        data = bytes(m.data)
        b.unmap(m)
        stride = len(data) // h
        return GdkPixbuf.Pixbuf.new_from_bytes(GLib.Bytes.new(data), GdkPixbuf.Colorspace.RGB, False, 8, w, h, stride)

    @staticmethod
    def jpeg(pb, r=(0.0, 0.0, 1.0, 1.0)):
        w, h = pb.get_width(), pb.get_height()
        x1 = max(0, min(w - 1, int(r[0] * w))); y1 = max(0, min(h - 1, int(r[1] * h)))
        x2 = max(x1 + 1, min(w, int(r[2] * w))); y2 = max(y1 + 1, min(h, int(r[3] * h)))
        sub = pb.new_subpixbuf(x1, y1, x2 - x1, y2 - y1)
        ok, data = sub.save_to_bufferv("jpeg", ["quality"], ["92"])
        return bytes(data)

    def snip_start(self):
        self.frozen = self.frame_pixbuf()
        self.box = None
        self.snip.show()
        self.snip.queue_draw()

    def snip_box(self, r):
        self.box = r
        self.snip.queue_draw()

    def snip_cancel(self):
        self.frozen = self.box = None
        self.snip.hide()

    def snip_end(self, r):
        pb = self.frozen or self.frame_pixbuf()
        self.snip_cancel()
        return self.jpeg(pb, r) if pb else None

    def _draw_snip(self, w, cr):
        W, H = w.get_allocated_width(), w.get_allocated_height()
        if self.frozen:
            fw, fh = self.frozen.get_width(), self.frozen.get_height()
            cr.save(); cr.scale(W / fw, H / fh)
            Gdk.cairo_set_source_pixbuf(cr, self.frozen, 0, 0); cr.paint(); cr.restore()
        cr.set_source_rgba(0, 0, 0, 0.53)
        if not self.box:
            cr.rectangle(0, 0, W, H); cr.fill()
            cr.set_source_rgb(1, 1, 1); cr.select_font_face("Sans"); cr.set_font_size(max(18, H * 0.035))
            t = "Draw a box  ·  click = whole screen  ·  Esc = cancel"
            ext = cr.text_extents(t); cr.move_to((W - ext.width) / 2, H * 0.08); cr.show_text(t)
            return
        l, t, r, b = self.box[0] * W, self.box[1] * H, self.box[2] * W, self.box[3] * H
        for rect in ((0, 0, W, t), (0, b, W, H - b), (0, t, l, b - t), (r, t, W - r, b - t)):
            cr.rectangle(*rect)
        cr.fill()
        cr.set_source_rgb(1, 1, 1); cr.set_line_width(4); cr.rectangle(l, t, r - l, b - t); cr.stroke()

    # ---------------- touch + pen -> phone
    def _norm(self, ev):
        w, h = max(1, self.get_allocated_width()), max(1, self.get_allocated_height())
        return min(1.0, max(0.0, ev.x / w)), min(1.0, max(0.0, ev.y / h))

    def _send(self, msg, is_move):
        if not msg:
            return
        if is_move:
            now = time.monotonic()
            if now - self.last_move < 0.008:   # ~120 moves a second is plenty
                return
            self.last_move = now
        msg["s"], msg["p"] = self.key // 4, self.key % 4 - 1
        self.app.server.send(msg)

    @staticmethod
    def _seq(ev):
        m = re.search(r"GdkEventSequence at (0x[0-9a-f]+)", repr(ev.sequence))
        return m.group(1) if m else repr(ev.sequence)

    def _on_touch(self, w, ev):
        x, y = self._norm(ev)
        t = ev.type
        seq = self._seq(ev)
        if t == Gdk.EventType.TOUCH_BEGIN:
            self._send(self.tracker.down(seq, x, y, 1.0, TOOL_FINGER), False)
        elif t == Gdk.EventType.TOUCH_UPDATE:
            self._send(self.tracker.move(seq, x, y, 1.0), True)
        elif t == Gdk.EventType.TOUCH_END:
            self._send(self.tracker.up(seq, x, y, 0.0), False)
        elif t == Gdk.EventType.TOUCH_CANCEL:
            self._send(self.tracker.cancel(), False)
        return True

    def _on_pen(self, w, ev):
        dev = ev.get_source_device()
        src = dev.get_source() if dev else None
        if src not in (Gdk.InputSource.PEN, Gdk.InputSource.ERASER):
            return True     # touch-emulated or mouse events: ignore (the phone's mouse drives the pointer)
        tool = TOOL_ERASER if src == Gdk.InputSource.ERASER else TOOL_STYLUS
        t = ev.type
        if t in (Gdk.EventType.PROXIMITY_IN, Gdk.EventType.PROXIMITY_OUT):
            if not self.tracker.pts:
                self._send(self.tracker.hover(HOVER_ENTER if t == Gdk.EventType.PROXIMITY_IN else HOVER_EXIT, 0.5, 0.5, tool), False)
            return True
        x, y = self._norm(ev)
        ok, p = ev.get_axis(Gdk.AxisUse.PRESSURE)
        p = p if ok else 1.0
        if t == Gdk.EventType.BUTTON_PRESS:
            if ev.button == 1:
                self._send(self.tracker.down("pen", x, y, max(p, 0.01), tool), False)
            else:   # barrel buttons
                self.tracker.buttons |= BUTTON_STYLUS_PRIMARY if ev.button == 2 else BUTTON_STYLUS_SECONDARY
        elif t == Gdk.EventType.BUTTON_RELEASE:
            if ev.button == 1:
                self._send(self.tracker.up("pen", x, y, 0.0), False)
            else:
                self.tracker.buttons &= ~(BUTTON_STYLUS_PRIMARY if ev.button == 2 else BUTTON_STYLUS_SECONDARY)
        elif t == Gdk.EventType.MOTION_NOTIFY:
            if "pen" in self.tracker.ids:
                self._send(self.tracker.move("pen", x, y, p), True)
            else:
                self._send(self.tracker.hover(HOVER_MOVE, x, y, tool), True)
        return True


# --------------------------------------------------------------------------- one monitor

class ScreenWin(Gtk.Window):
    def __init__(self, app, index, output):
        super().__init__(title=f"DualCast-{output}")
        self.app, self.index, self.output = app, index, output
        self.set_decorated(False)
        self.split = None
        self.panes = []
        self.row = Gtk.Box()
        self.row.set_homogeneous(True)
        self.add(self.row)
        self.apply_split("none")
        self.show_all()
        GLib.timeout_add(400, self._place)

    def _place(self):
        if os.environ.get("SWAYSOCK"):
            swaymsg(f'[title="^DualCast-{self.output}$"] move container to output {self.output}, fullscreen enable')
        else:
            self.fullscreen()
        return False

    def apply_split(self, mode):
        if mode == self.split and self.panes:
            return
        for p in self.panes:
            p.stop_stream()
            self.row.remove(p)
        self.panes = []
        self.split = mode
        self.row.set_orientation(Gtk.Orientation.HORIZONTAL if mode == "h" else Gtk.Orientation.VERTICAL)
        parts = [-1] if mode == "none" else [0, 1]
        for part in parts:
            if part < 0:
                label = f"Screen {self.index + 2}"
            else:
                label = f"Screen {self.index * 2 + 2 + part} · " + (("top", "bottom") if mode == "v" else ("left", "right"))[part]
            pane = Pane(self.app, pane_key(self.index, part), label)
            self.panes.append(pane)
            self.row.pack_start(pane, True, True, 0)
        self.row.show_all()
        for p in self.panes:
            p.snip.hide(); p.num.hide()


# --------------------------------------------------------------------------- network

class Server:
    def __init__(self, app):
        self.app = app
        self.active = None          # socket of the phone that is casting
        self.out_q = queue.Queue()
        self.zc = None
        self.cur_lock = threading.Lock()
        self.cur_pending = {}

    @property
    def casting(self):
        return self.active is not None

    def start(self):
        for port, fn in ((CONTROL_PORT, self.control), (VIDEO_PORT, self.video), (AUDIO_PORT, self.audio)):
            threading.Thread(target=self._listen, args=(port, fn), daemon=True).start()
        threading.Thread(target=self._sender, daemon=True).start()
        threading.Thread(target=self._udp_sink, daemon=True).start()
        threading.Thread(target=self._advertise, daemon=True).start()

    def _listen(self, port, fn):
        ss = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        ss.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        while True:     # if an old copy still holds the port, wait for it instead of giving up
            try:
                ss.bind(("0.0.0.0", port))
                break
            except OSError as e:
                log(f"port {port} busy ({e}); retrying")
                time.sleep(3)
        ss.listen(8)
        log(f"listening on {port}")
        while True:
            c, addr = ss.accept()
            c.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=self._run, args=(fn, c), daemon=True).start()

    @staticmethod
    def _run(fn, c):
        try:
            fn(c)
        except Exception as e:
            log(f"{fn.__name__}: {e}")
        finally:
            try:
                c.close()
            except OSError:
                pass

    def _sender(self):
        while True:
            sock, line = self.out_q.get()
            try:
                sock.sendall(line)
            except OSError:
                pass

    def send(self, msg, sock=None):
        s = sock or self.active
        if s is not None:
            self.out_q.put((s, (json.dumps(msg, separators=(",", ":")) + "\n").encode()))

    @staticmethod
    def _read_line(f):
        line = f.readline(40_000_000)
        return line.decode("utf-8", "replace").strip() if line else None

    def _on_main(self, fn, *args):
        """Run fn on the GTK thread and wait for its result."""
        box, ev = {}, threading.Event()

        def run():
            try:
                box["r"] = fn(*args)
            except Exception as e:
                log("ui:", e)
            ev.set()
            return False
        GLib.idle_add(run)
        ev.wait(10)
        return box.get("r")

    def control(self, c):
        f = c.makefile("rb")
        self.send(self._on_main(hello, "hello"), c)
        mine = False
        try:
            while True:
                line = self._read_line(f)
                if line is None:
                    break
                try:
                    m = json.loads(line)
                except ValueError:
                    continue
                t = m.get("t")
                if t == "probe":
                    return
                if t == "start":
                    self.active, mine = c, True
                    log("phone started casting")
                elif t == "stop":
                    if self.active is c:
                        self.active = None
                    mine = False
                    log("phone stopped casting")
                elif t == "cursor":
                    self._cursor(m)
                elif t == "identify":
                    mp = m.get("map") or {}
                    GLib.idle_add(self.app.identify, mp)
                elif t == "snip":
                    self._snip(m, c)
                elif t == "capture":
                    self._capture(m, c)
        finally:
            if mine and self.active is c:
                self.active = None
                log("phone disconnected")

    def _pane(self, m):
        return self.app.pane(pane_key(m.get("s", 0), m.get("p", -1)))

    def _cursor(self, m):
        """The phone sends this on every mouse move; only the newest one per screen is drawn."""
        k = pane_key(m.get("s", 0), m.get("p", -1))
        with self.cur_lock:
            first = not self.cur_pending
            self.cur_pending[k] = (float(m.get("x", 0.5)), float(m.get("y", 0.5)), bool(m.get("v", True)))
        if first:
            GLib.idle_add(self._cursor_flush)

    def _cursor_flush(self):
        with self.cur_lock:
            todo, self.cur_pending = self.cur_pending, {}
        for k, (x, y, v) in todo.items():
            p = self.app.pane(k)
            if p:
                p.move_cursor(x, y, v)
        return False

    def _reply_jpeg(self, c, n, jpg, err=None):
        r = {"t": "captured", "n": n}
        if jpg:
            r["jpg"] = base64.b64encode(jpg).decode()
        else:
            r["error"] = err or "nothing on screen"
        self.send(r, c)

    def _snip(self, m, c):
        op, n = m.get("op"), m.get("n", 0)
        r = m.get("r") or [0, 0, 1, 1]
        pane = self._on_main(self._pane, m)
        if pane is None:
            if op == "end":
                self._reply_jpeg(c, n, None, "that screen isn't showing")
            return
        if op == "start":
            GLib.idle_add(pane.snip_start)
        elif op == "box":
            GLib.idle_add(pane.snip_box, r)
        elif op == "cancel":
            GLib.idle_add(pane.snip_cancel)
        elif op == "end":
            jpg = self._on_main(pane.snip_end, r)
            self._reply_jpeg(c, n, jpg)

    def _capture(self, m, c):
        pane = self._on_main(self._pane, m)
        n = m.get("n", 0)
        if pane is None:
            return self._reply_jpeg(c, n, None, "that screen isn't showing")
        pb = self._on_main(pane.frame_pixbuf)
        self._reply_jpeg(c, n, Pane.jpeg(pb) if pb else None)

    def video(self, c):
        c.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
        f = c.makefile("rb", buffering=512 * 1024)
        header = json.loads(self._read_line(f) or "{}")
        screen, part = header.get("s", 0), header.get("p", -1)
        split = "none" if part < 0 else header.get("split", "v")
        codec = header.get("codec", "video/hevc")
        log(f"video for screen {screen} part {part}: {codec} {header.get('w')}x{header.get('h')}")
        pane = self._on_main(self.app.prepare, screen, split, pane_key(screen, part))
        if pane is None:
            log("no such screen", screen)
            return
        started = self._on_main(pane.start_stream, codec)
        if not started:
            return
        gen, _ = started
        hdr = struct.Struct(">iqb")
        try:
            while True:
                h = f.read(13)
                if len(h) < 13:
                    break
                size, pts, flags = hdr.unpack(h)
                if not 0 <= size <= 64 * 1024 * 1024:
                    break
                data = f.read(size)
                if len(data) < size:
                    break
                if not pane.push(gen, data, flags):
                    break
        finally:
            GLib.idle_add(pane.stop_stream, gen)
            log(f"video for screen {screen} part {part} ended")

    def audio(self, c):
        f = c.makefile("rb")
        header = json.loads(self._read_line(f) or "{}")
        rate, ch = header.get("rate", 48000), header.get("ch", 2)
        p = Gst.parse_launch(f"appsrc name=a is-live=true format=time do-timestamp=true "
                             f"caps=audio/x-raw,format=S16LE,layout=interleaved,rate={rate},channels={ch} "
                             f"! queue max-size-time=200000000 leaky=downstream ! audioconvert ! audioresample ! autoaudiosink sync=false")
        a = p.get_by_name("a")
        p.set_state(Gst.State.PLAYING)
        try:
            while True:
                d = f.read(3840)
                if not d:
                    break
                a.emit("push-buffer", Gst.Buffer.new_wrapped(d))
        finally:
            p.set_state(Gst.State.NULL)

    @staticmethod
    def _udp_sink():
        # The phone draws the pointer itself; just accept (and drop) TV-pointer packets.
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind(("0.0.0.0", POINTER_PORT))
        except OSError:
            return
        while True:
            s.recv(64)

    def _advertise(self):
        try:
            from zeroconf import IPVersion, ServiceInfo, Zeroconf
        except ImportError:
            log("zeroconf missing: use Add by IP on the phone")
            return
        last_ip = None
        while True:
            ip = ip_address()
            if ip != last_ip and not ip.startswith("not"):
                try:
                    if self.zc:
                        self.zc.close()
                    self.zc = Zeroconf(ip_version=IPVersion.V4Only)
                    info = ServiceInfo("_dualcast._tcp.local.", f"{NAME}._dualcast._tcp.local.",
                                       addresses=[socket.inet_aton(ip)], port=CONTROL_PORT,
                                       server=socket.gethostname() + ".local.")
                    self.zc.register_service(info)
                    log(f"advertised as {NAME} at {ip}")
                    last_ip = ip
                except Exception as e:
                    log("mDNS:", e)
            time.sleep(15)


# --------------------------------------------------------------------------- app

class App:
    def __init__(self):
        css = Gtk.CssProvider()
        css.load_from_data(CSS)
        Gtk.StyleContext.add_provider_for_screen(Gdk.Screen.get_default(), css, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)
        self.wins = []
        self.layout = None
        self.server = Server(self)
        self.rebuild()
        self.server.start()
        GLib.timeout_add_seconds(5, self._watch_monitors)
        threading.Thread(target=self._updater, daemon=True).start()

    def rebuild(self):
        mons = monitors()
        names = [m[0] for m in mons]
        if names == self.layout:
            return
        self.layout = names
        for w in self.wins:
            for p in w.panes:
                p.stop_stream()
            w.destroy()
        self.wins = [ScreenWin(self, i, name) for i, name in enumerate(names)]
        log("monitors:", ", ".join(f"{n} {w}x{h}@{fps:.0f}" for n, w, h, fps, _ in mons))
        map_touch(names)
        if self.server.casting:
            self.server.send(hello("displays"))

    def _watch_monitors(self):
        self.rebuild()
        return True

    def win(self, index):
        return self.wins[index] if 0 <= index < len(self.wins) else None

    def pane(self, key):
        w = self.win(key // 4)
        if not w:
            return None
        return next((p for p in w.panes if p.key == key), None)

    def prepare(self, screen, split, key):
        w = self.win(screen)
        if not w:
            return None
        w.apply_split(split)
        return self.pane(key)

    def identify(self, mp):
        for w in self.wins:
            for p in w.panes:
                n = int(mp.get(str(p.key), 0) or 0)
                if n > 0:
                    p.show_number(n)
        return False

    def _updater(self):
        time.sleep(30)
        while True:
            if not self.server.casting:
                try:
                    check_update()
                except Exception as e:
                    log("update check:", e)
            time.sleep(600)


def map_touch(names):
    """Touch and pen go to the touch monitor: the USB-C one (not HDMI) when there are two."""
    if not os.environ.get("SWAYSOCK") or not names:
        return
    target = os.environ.get("DUALCAST_TOUCH_OUTPUT") or next((n for n in names if not n.startswith("HDMI")), names[-1])
    for kind in ("touch", "tablet_tool"):
        swaymsg(f"input type:{kind} map_to_output {target}")
    log(f"touch and pen mapped to {target}")


def vtuple(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def check_update():
    info = json.load(urllib.request.urlopen(f"{UPDATE_URL}?t={int(time.time())}", timeout=20))
    if vtuple(info["version"]) <= vtuple(VERSION):
        return
    log(f"updating {VERSION} -> {info['version']}")
    data = urllib.request.urlopen(info["url"], timeout=120).read()
    if hashlib.sha256(data).hexdigest() != info["sha256"]:
        log("update download was damaged; will retry later")
        return
    path = os.path.realpath(__file__)
    tmp = path + ".new"
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.chmod(tmp, 0o755)
    os.replace(tmp, path)
    log("update installed; restarting")
    os._exit(0)     # run.sh starts the new version


GL_PROBE = r"""
import gi, sys
gi.require_version("Gtk", "3.0"); gi.require_version("Gst", "1.0")
from gi.repository import Gtk, GLib, Gst
Gst.init(None)
p = Gst.parse_launch("videotestsrc num-buffers=10 ! video/x-raw,width=320,height=180 ! glsinkbin name=s sink=\"gtkglsink force-aspect-ratio=false\"")
w = Gtk.Window(); w.add(p.get_by_name("s").get_property("sink").get_property("widget"))
def done(ok):
    print("GL-OK" if ok else "GL-FAIL", flush=True); p.set_state(Gst.State.NULL); Gtk.main_quit(); return False
bus = p.get_bus(); bus.add_signal_watch()
bus.connect("message::eos", lambda *a: done(True))
bus.connect("message::error", lambda *a: done(False))
GLib.timeout_add(8000, done, False)
w.show_all(); p.set_state(Gst.State.PLAYING); Gtk.main()
"""


def gpu_works():
    """Try GPU drawing in a throwaway process: if the GPU isn't usable it can crash, and that must not be us."""
    forced = os.environ.get("DUALCAST_SINK")
    if forced:
        return forced == "gl"
    if not Gst.ElementFactory.find("gtkglsink"):
        return False
    import glob
    if not glob.glob("/dev/dri/renderD*"):
        return False    # no real graphics chip: "GPU" drawing would just be slow software drawing
    try:
        out = subprocess.run([sys.executable, "-c", GL_PROBE], capture_output=True, text=True, timeout=12).stdout
        return "GL-OK" in out
    except Exception:
        return False


_lock = None


def single_instance():
    """Only one receiver per screen manager (a second copy would open duplicate windows)."""
    global _lock
    path = os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "dualcast.lock")
    _lock = open(path, "w")
    try:
        fcntl.flock(_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        log("another DualCast receiver is already running; exiting")
        sys.exit(0)


def main():
    single_instance()
    Gst.init(None)
    Gtk.init(None)
    Pane.use_gl = gpu_works()
    log(f"DualCast Receiver {VERSION} starting ({'Intel video chip' if hw_decoding() else 'software'} decoding, "
        f"{'GPU' if Pane.use_gl else 'software'} drawing)")
    App()
    Gtk.main()


if __name__ == "__main__":
    main()
