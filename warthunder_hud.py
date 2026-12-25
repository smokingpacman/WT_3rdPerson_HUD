"""War Thunder centre-screen HUD (Windows, Python 3.9+, no extra packages).

Shows air speed, altitude, flaps, gear, air brake and throttle either side
of the screen centre, a vertical throttle bar on the far right of them, and an
artificial horizon ball at the left edge, halfway up. It hides itself when there is
no active flight, and while you hold M (map) or Tab (scores). If the signal drops out
during a flight it stays up, and shows "--" once the numbers are too old to trust.
Reads the telemetry the game serves at http://127.0.0.1:8111. It does not
capture the screen, read game memory or press any keys.

The game must be in Borderless (or Windowed) mode, not Fullscreen.

Run:        python warthunder_hud.py
Preview:    python warthunder_hud.py --demo      (fake numbers, no game needed)
Hide/show:  press Ctrl+Shift+' at any time
Customise:  press Ctrl+Shift+; at any time, or start with --edit
Check:      python warthunder_hud.py --stats     (prints how well it is keeping up)

In customise mode, drag things to move them. The panel shows, hides, resizes,
aligns and recolours them. The layout is saved in hud_settings.json, next to this script.
Delete that file to go back to the standard layout.

Height above ground (AGL) only works in planes with a radar altimeter dial. The
game does not report it for any others, so they show "--".

Press Ctrl+C in this window to quit.
"""
import argparse
import copy
import http.client
import json
import math
import queue
import random
import signal
import socket
import struct
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import colorchooser
from urllib.parse import urlsplit

SETTINGS_FILE = Path(__file__).with_name("hud_settings.json")
DRAW_MS = 16               # how often the ball moves. Raise to 33 for half the work
IDLE_MS = 50               # used instead when there is no ball to move
TEXT_SECONDS = 0.05        # how often the numbers and the bar are looked at
# The game answers one page at a time: about 10 ms each when all is well, but far slower
# in a busy battle, and not at all for about 3 seconds while a map loads. So ask for one page
# at a time, and never drop a question that is only slow to be answered.
# Seconds between questions for (the ball, the numbers).
FULL_SPEED = (0.025, 0.1)      # 40 and 10 a second
CAREFUL_SPEED = (0.07, 0.2)    # 14 and 5 a second: used for a while after any trouble
CAREFUL_SECONDS = 10.0         # how long for. Doubles if the trouble comes straight back
# Every question uses up a connection, which Windows clears after up to 4 minutes. At full
# speed that is at most 12,000 waiting to clear. More than this means they are not clearing.
MOST_USED_UP = 14000
PAUSE_SECONDS = 0.005      # the least rest between two questions
IDLE_SECONDS = 1.0         # how often to ask while there is no flight
ASK_AGAIN_SECONDS = 0.3    # no answer yet: ask again, while still listening for the first
MOST_ASKED = 3             # the most questions waiting for an answer at once
GIVE_UP_SECONDS = 4.0      # longer than the game stops for while loading a map
# The game hangs up after every answer, and Windows then keeps that connection's port number
# out of use for up to 4 minutes. It hands out about 16,000, shared by every program, so a busy
# browser tab can use them all up and leave the HUD with none. These are outside that range.
OWN_PORTS = range(20000, 45000)
HOLD_SECONDS = 2.0         # keep a number this long if the game leaves it out of an answer
MATCH_CHECK_SECONDS = 1.0  # how often to ask if a match is loaded while nothing changes
OLD_SECONDS = 5.0          # show "--" once the numbers are older than this
NO_FLIGHT_SECONDS = 1.0    # hide once the game has said "not flying" for this long
GAME_GONE_SECONDS = 15.0   # hide once the game has not answered at all for this long
FROZEN_SECONDS = 1.0       # if nothing changes for this long, ask if a match is loaded

GREEN, AMBER = "#5CFF7A", "#FFB52E"
OUTLINE = "#000000"
SKY, GROUND, RING, WHITE = "#2F7FD0", "#7A4F2A", "#1C2126", "#FFFFFF"
EDIT_BG, PANEL_BG = "#2B3640", "#1C2126"
CLEAR = "#010101"          # this exact colour becomes see-through


def radar_height(dials):
    """The radar altimeter dial, in the plane's own units, or None if it has none."""
    for name, value in dials.items():
        if name.startswith(("radio_altitude", "radar_altitude")) and isinstance(value, (int, float)):
            return value
    return None


def dial_is_feet(dials, height):
    """Compare the normal altimeter dial with the true height in metres.

    Returns True for feet, False for metres, or None if it cannot tell.
    """
    if not height or height < 100:
        return None
    for name in ("altitude_10k", "altitude_hour", "altitude_min"):
        value = dials.get(name)
        if isinstance(value, (int, float)):
            for factor, feet in ((1 / 0.3048, True), (1, False)):
                if abs(value / height / factor - 1) < 0.1:
                    return feet
    return None


# Everything that can go wrong with a page: no answer, a garbled one, or nonsense.
PAGE_ERRORS = (OSError, http.client.HTTPException, ValueError)


def count_used_up(table, port):
    """Count closed connections to the game that Windows has not cleared, in its own table."""
    rows = struct.iter_unpack("<5I", table[4:4 + 20 * struct.unpack_from("<I", table)[0]])
    wanted = socket.htons(port)
    return sum(state == 11 and wanted in (here & 0xFFFF, there & 0xFFFF)     # 11: TIME_WAIT
               for state, _, here, _, there in rows)


def windows_connections():
    """Windows' table of connections, or None if it cannot be read."""
    if sys.platform != "win32":
        return None
    import ctypes
    size = ctypes.c_ulong(1 << 20)
    for _ in range(4):
        table = ctypes.create_string_buffer(size.value)
        problem = ctypes.WinDLL("iphlpapi").GetTcpTable(table, ctypes.byref(size), 0)
        if problem != 122:                  # 122: it needs more room
            return None if problem else table.raw
        size.value += 1 << 16
    return None


class Pace:
    """Decides how fast to ask: full speed, or careful for a while after any trouble."""

    def __init__(self, port):
        self.port = port
        self.careful_until, self.careful_for = 0.0, CAREFUL_SECONDS
        self.crowded = False                # too many connections waiting to clear

    def trouble(self):
        now = time.monotonic()
        if now < self.careful_until:
            return                          # already being careful
        if now - self.careful_until > 60:   # it had been fine for a good while
            self.careful_for = CAREFUL_SECONDS
        self.careful_until = now + self.careful_for
        self.careful_for = min(300.0, self.careful_for * 2)

    @property
    def full(self):
        return not self.crowded and time.monotonic() >= self.careful_until

    def watch(self):
        """Keeps an eye on the connections, in its own thread."""
        while True:
            table = windows_connections()
            if table is None:
                return
            used_up = count_used_up(table, self.port)
            if used_up > MOST_USED_UP and not self.crowded:
                print(f"{time.strftime('%H:%M:%S')} Slowing down: {used_up:,} old connections to the game "
                      "have not been cleared.\n         Close any browser tab showing the game's map. If this "
                      "keeps appearing, restart the PC.", flush=True)
            self.crowded = used_up > (MOST_USED_UP - 1000 if self.crowded else MOST_USED_UP)
            time.sleep(15)


class Link:
    """Asks the game for pages, directly, ignoring any Windows proxy or VPN settings.

    If an answer is late it asks again, but still accepts the first one. A lost answer then
    costs a fraction of a second, and a slow one is never thrown away.
    """

    def __init__(self, base_url):
        parts = urlsplit(base_url)
        self.host, self.port = parts.hostname or "127.0.0.1", parts.port or 80
        self.path = parts.path.rstrip("/")
        self.usual = 0.01                   # how long answers have been taking, in seconds
        self.waiting = threading.Semaphore(MOST_ASKED)
        self.asked_again = 0
        self.pace = Pace(self.port)
        # Start from the clock, which moves on as fast as we use ports up. Then a HUD that is
        # closed and opened again starts past the ones the last run used, not among them.
        self.own_port = OWN_PORTS[int(time.time() * 50) % len(OWN_PORTS)]
        self.own_failures = 0               # in a row

    def new_connection(self, first_try):
        """Use one of our own port numbers, or one from Windows if that is not working."""
        source = None
        if first_try and self.own_failures < 20:
            self.own_port = OWN_PORTS[(self.own_port - OWN_PORTS.start + 1) % len(OWN_PORTS)]
            source = ("127.0.0.1" if self.host == "127.0.0.1" else "", self.own_port)
        return http.client.HTTPConnection(self.host, self.port, timeout=GIVE_UP_SECONDS,
                                          source_address=source)

    def page(self, name):
        links = []
        try:
            return self.first_answer(name, links)
        finally:
            for link in links:              # stop listening for any that are still missing
                try:
                    link.sock.shutdown(socket.SHUT_RDWR)
                except (OSError, AttributeError):
                    pass                    # already finished

    def first_answer(self, name, links):
        answers = queue.SimpleQueue()
        started = time.monotonic()
        asked = failed = 0
        ask_next, error = started, TimeoutError()
        while True:
            now = time.monotonic()
            if now - started >= GIVE_UP_SECONDS:
                raise error
            if now >= ask_next:
                if self.waiting.acquire(blocking=False):
                    # Take turns, so that if one way is blocked the other gets through.
                    links.append(self.new_connection(first_try=asked % 2 == 0))
                    threading.Thread(target=self.ask, args=(links[-1], name, answers), daemon=True).start()
                    asked += 1
                    if asked > 1:
                        self.asked_again += 1
                        if not failed:      # late, rather than a port that was in use
                            self.pace.trouble()
                # Give it longer each time, and longer still if the game is always slow.
                ask_next = now + min(1.5, max(ASK_AGAIN_SECONDS, self.usual * 4) * 2 ** max(0, asked - 1))
            try:
                good, answer = answers.get(timeout=max(0.001, min(ask_next, started + GIVE_UP_SECONDS) - now))
            except queue.Empty:
                continue
            if good:
                self.usual += (time.monotonic() - started - self.usual) * 0.1
                return answer
            error, failed = answer, failed + 1
            if failed >= 2:                 # refused or garbled twice: let the caller decide
                raise error
            ask_next = time.monotonic()     # that port may just be in use: try another way now

    def ask(self, link, name, answers):
        """Fetch one page and put (worked, page or error) in answers. Runs in its own thread."""
        try:
            try:
                link.connect()
            except OSError as err:
                # If the game is closed it refuses, which says nothing about our port.
                if link.source_address and not isinstance(err, (ConnectionRefusedError, TimeoutError)):
                    self.own_failures += 1
                    self.own_port = random.choice(OWN_PORTS)    # get away from the ones in use
                raise
            if link.source_address:
                self.own_failures = 0
            link.request("GET", f"{self.path}/{name}", headers={"Connection": "close"})
            reply = link.getresponse()
            body = reply.read()
            if reply.status != 200:
                raise ValueError(f"error {reply.status}")
            page = json.loads(body.decode("utf-8", errors="replace"))
            if not isinstance(page, dict):
                raise ValueError("not the kind of data expected")
            answers.put((True, page))
        except PAGE_ERRORS as err:
            answers.put((False, err))
        finally:
            link.close()
            self.waiting.release()


class Held:
    """Remembers each number for a moment, so one missing from an answer does not blink."""

    def __init__(self):
        self.values = {}

    def add(self, page, now):
        """Take in a new answer. Returns every number that is still recent."""
        for name, value in page.items():
            if value is not None:
                self.values[name] = (value, now)
        self.values = {name: pair for name, pair in self.values.items()
                       if now - pair[1] < HOLD_SECONDS}
        return {name: pair[0] for name, pair in self.values.items()}


class Telemetry(threading.Thread):
    """Reads the game in the background so a slow reply never freezes the HUD."""

    def __init__(self, base_url):
        super().__init__(daemon=True)
        self.link = Link(base_url)
        self.want_dials = True          # only needed for the ball and height above ground
        self.latest = None              # (state, time received)
        self.dials = None               # (roll, pitch and radar readings, time received)
        self.next_state = self.next_dials = 0.0
        self.held_state, self.held_dials = Held(), Held()
        self.next_match_check, self.match_is_loaded = 0.0, True
        self.counts = {"numbers": 0, "ball": 0, "missed": 0, "slowest": 0.0}   # for --stats
        self.not_flying_since = None    # when the game began saying there is no flight
        self.last_data, self.changed_at = None, 0.0
        self.plane, self.feet = None, None
        self.status = "starting up."

    def page(self, name):
        started = time.monotonic()
        try:
            return self.link.page(name)
        except PAGE_ERRORS:
            self.counts["missed"] += 1
            raise
        finally:
            self.counts["slowest"] = max(self.counts["slowest"], time.monotonic() - started)

    def run(self):
        threading.Thread(target=self.link.pace.watch, daemon=True).start()
        ball_turns = 0          # since the numbers were last read
        while True:
            now = time.monotonic()
            idle = self.flight_over()
            want_ball = self.want_dials and not idle
            # Our own port numbers are plentiful. The ones shared with other programs are not.
            full = self.link.pace.full and self.link.own_failures < 20
            dials_seconds, state_seconds = FULL_SPEED if full else CAREFUL_SPEED
            # If the game is too slow for everything, the ball gets two turns in three.
            if now >= self.next_state and (ball_turns >= 2 or not want_ball):
                self.next_state = now + (IDLE_SECONDS if idle else state_seconds)
                ball_turns = 0
                if not self.read_state():
                    self.next_state = now
                    time.sleep(0.2)
            elif want_ball and now >= self.next_dials:
                self.next_dials = now + dials_seconds
                self.read_dials()
                ball_turns += 1
            due = self.next_state
            if want_ball:
                due = min(self.next_dials, self.next_state) if ball_turns >= 2 else self.next_dials
            # Leave the game at least as much time free as it spent answering, within reason.
            rest = max(PAUSE_SECONDS, min(0.03, time.monotonic() - now))
            time.sleep(max(rest, due - time.monotonic()))

    def read_state(self):
        """Read the main numbers. Returns False if the game did not answer."""
        try:
            state = self.page("state")
        except PAGE_ERRORS as err:
            self.status = f"the game is not answering ({type(err).__name__})."
            if isinstance(err, ConnectionRefusedError):     # closed, not merely slow
                self.status = "the game is closed."
                if self.not_flying_since is None:
                    self.not_flying_since = time.monotonic()
            return False
        self.counts["numbers"] += 1
        now = time.monotonic()
        if not state.get("valid"):
            problem = "the game says you are not flying."
        elif state.get("IAS, km/h") is None:
            problem = "this vehicle does not report an air speed."
        elif self.is_frozen(state, now) and not self.match_loaded():
            problem = "no match is loaded."
        else:
            self.latest = (self.held_state.add(state, now), now)
            self.not_flying_since, self.status = None, "flying."
            return True
        self.status = problem
        if self.not_flying_since is None:
            self.not_flying_since = now
        return True

    def is_frozen(self, data, now):
        """True if the game keeps repeating exactly the same numbers."""
        if self.last_data is None:          # nothing to compare with: wait for a change
            self.last_data, self.changed_at = data, now - FROZEN_SECONDS
        elif data != self.last_data:
            self.last_data, self.changed_at = data, now
        return now - self.changed_at >= FROZEN_SECONDS

    def match_loaded(self):
        """False only if the game says there is no map, as in the hangar."""
        if time.monotonic() >= self.next_match_check:
            time.sleep(PAUSE_SECONDS)
            try:
                self.match_is_loaded = self.page("map_info.json").get("valid") is not False
            except PAGE_ERRORS:
                self.match_is_loaded = True
            self.next_match_check = time.monotonic() + MATCH_CHECK_SECONDS
        return self.match_is_loaded

    def read_dials(self):
        try:
            dials = self.page("indicators")
        except PAGE_ERRORS:
            return
        self.counts["ball"] += 1
        if not dials.get("valid"):
            return
        found = {}
        # The game gives the dial's own movement, opposite to the plane's.
        for ours, theirs in (("roll", "aviahorizon_roll"), ("pitch", "aviahorizon_pitch")):
            if isinstance(dials.get(theirs), (int, float)):
                found[ours] = -dials[theirs]
        if dials.get("type") != self.plane:
            self.plane, self.feet = dials.get("type"), None
            self.held_dials = Held()        # a new plane may not have the same dials
        feet = dial_is_feet(dials, self.latest[0].get("H, m") if self.latest else None)
        if feet is not None:
            self.feet = feet                # remember it for when we are low
        found["radar"], found["radar feet"] = radar_height(dials), self.feet
        now = time.monotonic()
        self.dials = (self.held_dials.add(found, now), now)

    def read(self):
        """The newest numbers, or None if they are too old to trust."""
        latest, dials, now = self.latest, self.dials, time.monotonic()
        if not latest or now - latest[1] >= OLD_SECONDS:
            return None
        if dials and now - dials[1] < OLD_SECONDS:
            return {**latest[0], **dials[0]}
        return latest[0]

    def flight_over(self):
        """True if there is no flight, not merely a gap in the signal."""
        latest, since, now = self.latest, self.not_flying_since, time.monotonic()
        return (latest is None or now - latest[1] >= GAME_GONE_SECONDS
                or (since is not None and now - since >= NO_FLIGHT_SECONDS))


class Demo:
    """Made-up numbers for checking the position and size of the HUD."""

    def flight_over(self):
        return False

    status = "demo."

    def read(self):
        t = time.monotonic()
        return {
            "IAS, km/h": round(520 + 180 * math.sin(t / 4)),
            "H, m": round(2400 + 900 * math.sin(t / 7)),
            "radar": max(0, round(700 + 750 * math.sin(t / 7))),
            "radar feet": False,
            "flaps, %": (0, 20, 33, 100)[int(t / 3) % 4],
            "gear, %": round(min(100, max(0, 50 + 150 * math.sin(t / 3)))),
            "airbrake, %": (0, 100)[int(t / 4) % 2],
            "throttle 1, %": round(55 + 55 * math.sin(t / 3)),
            "roll": 60 * math.sin(t / 2),
            "pitch": 25 * math.sin(t / 3),
        }


def top_throttle(state):
    """The game lists one throttle per engine: return the highest, or None."""
    return max((v for k, v in state.items() if k.startswith("throttle ") and v is not None),
               default=None)


def ground_height(state, dial_units):
    """Height above the ground in metres, or None if the plane cannot measure it."""
    value = state.get("radar")
    if value is None:
        return None
    feet = state.get("radar feet") if dial_units == "auto" else dial_units == "feet"
    return max(0, value * 0.3048 if feet else value)


def readings(state, imperial, dial_units="auto"):
    """Turn game data into {element: (text, is_warning)}.

    Flaps, gear and brake are warnings when out, even partly, and throttle when
    above 100% (WEP).
    """
    speed, height = state.get("IAS, km/h"), state.get("H, m")
    flaps, gear, brake = (state.get(f"{part}, %") for part in ("flaps", "gear", "airbrake"))
    throttle, ground = top_throttle(state), ground_height(state, dial_units)
    if imperial:
        speed = None if speed is None else speed / 1.852
        height = None if height is None else height / 0.3048
        ground = None if ground is None else ground / 0.3048

    def part(percent, stowed, out=None):
        if percent is None:
            return "--", False              # this plane does not report it
        if percent <= 0:
            return stowed, False
        return out if out and percent >= 100 else f"{percent:.0f}%", True

    return {
        "speed": ("--" if speed is None else f"{speed:.0f}", False),
        "height": ("--" if height is None else f"{height:,.0f}", False),
        "ground": ("--" if ground is None else f"{ground:,.0f}", False),
        "flaps": part(flaps, "UP"),
        "gear": part(gear, "UP", "DOWN"),   # a percentage while it is moving
        "brake": ("--" if brake is None else "ON" if brake > 0 else "OFF",
                  bool(brake and brake > 0)),
        "throttle": ("--" if throttle is None else f"{throttle:.0f}%",
                     bool(throttle and throttle > 100)),
    }


class OutlinedText:
    """Text with a black edge, so it stays readable over sky, cloud or ground."""

    def __init__(self, canvas, x, y, anchor, pixels, edge, text, colour):
        self.canvas, self.shown = canvas, (text, colour)
        font = ("Consolas", -pixels, "bold")
        offsets = [(dx, dy) for dx in (-edge, 0, edge) for dy in (-edge, 0, edge) if dx or dy]
        self.edges = [
            canvas.create_text(x + dx, y + dy, anchor=anchor, font=font, fill=OUTLINE, text=text)
            for dx, dy in offsets
        ]
        self.face = canvas.create_text(x, y, anchor=anchor, font=font, fill=colour, text=text)

    def set(self, text, colour):
        if (text, colour) == self.shown:
            return
        self.shown = (text, colour)
        for item in self.edges:
            self.canvas.itemconfigure(item, text=text)
        self.canvas.itemconfigure(self.face, text=text, fill=colour)


class ThrottleBar:
    """Vertical bar that fills upwards. The part above 100% (WEP) fills in the warning colour."""

    TOP_PERCENT = 110

    def __init__(self, canvas, x, top, bottom, width, edge, colour, warning):
        self.canvas, self.x, self.right = canvas, x, x + width
        self.top, self.bottom = top, bottom
        self.shown = None
        canvas.create_rectangle(x - edge * 2, top - edge * 2, x + width + edge * 2,
                                bottom + edge * 2, fill=OUTLINE, outline="")
        canvas.create_rectangle(x - edge, top - edge, x + width + edge, bottom + edge,
                                fill=colour, outline="")
        canvas.create_rectangle(x, top, x + width, bottom, fill=RING, outline="")
        self.normal = canvas.create_rectangle(x, bottom, x + width, bottom, fill=colour, outline="")
        self.boost = canvas.create_rectangle(x, bottom, x + width, bottom, fill=warning, outline="")
        self.marks = {}
        for percent in (25, 50, 75, 100):
            y = self.height_of(percent)
            start = x if percent == 100 else x + width * 0.55
            self.marks[percent] = canvas.create_line(start, y, x + width, y, width=edge)
        self.set(None)

    def height_of(self, percent):
        percent = max(0, min(self.TOP_PERCENT, percent))
        return self.bottom - (self.bottom - self.top) * percent / self.TOP_PERCENT

    def set(self, percent):
        percent = percent or 0              # not reported: leave the bar empty
        if percent == self.shown:
            return
        self.shown = percent
        full = self.height_of(100)
        level = self.height_of(percent)
        self.canvas.coords(self.normal, self.x, max(level, full), self.right, self.bottom)
        self.canvas.coords(self.boost, self.x, min(level, full), self.right, full)
        for item, visible in ((self.normal, percent > 0), (self.boost, percent > 100)):
            self.canvas.itemconfigure(item, state="normal" if visible else "hidden")
        # Black marks where the bar covers them, white where it does not.
        for mark, item in self.marks.items():
            self.canvas.itemconfigure(item, fill=OUTLINE if percent >= mark else WHITE)


class HorizonBall:
    """Artificial horizon. Roll is positive to the right, pitch positive nose up."""

    DEGREES_SHOWN = 40              # from the middle of the ball to its edge

    def __init__(self, canvas, centre, radius):
        self.canvas, self.c, self.r = canvas, centre, radius
        self.thin = max(1, round(radius / 90))
        self.font = ("Consolas", -max(8, round(radius * 0.14)), "bold")
        self.shown = None
        c, rim = centre, radius * 1.2
        canvas.create_oval(c - rim, c - rim, c + rim, c + rim, fill=RING, outline=OUTLINE,
                           width=self.thin)
        # Fixed bank marks around the rim: numbers every 30 degrees, ticks between.
        for angle in range(-90, 91, 10):
            x, y = math.sin(math.radians(angle)), -math.cos(math.radians(angle))
            if angle and angle % 30 == 0:
                canvas.create_text(c + x * radius * 1.1, c + y * radius * 1.1,
                                   text=str(abs(angle)), fill=WHITE, font=self.font)
            else:
                inner = 1.03 if angle == 0 else 1.1
                canvas.create_line(c + x * radius * inner, c + y * radius * inner,
                                   c + x * radius * 1.17, c + y * radius * 1.17,
                                   fill=WHITE, width=self.thin)

        self.make_moving_parts()

    def make_moving_parts(self):
        """Make every shape once. Drawing then only moves them, which is far less work."""
        canvas, c, r, thin = self.canvas, self.c, self.r, self.thin
        nowhere = (c, c, c, c)
        canvas.create_oval(c - r, c - r, c + r, c + r, fill=SKY, outline="", tags="live")
        self.ground = canvas.create_polygon(*nowhere, c, c, fill=GROUND, outline="", tags="live")
        self.horizon = canvas.create_line(nowhere, fill=WHITE, width=thin, tags="live")
        # Pitch lines every 10 degrees, with the angle written at both ends.
        self.marks = {}
        for mark in range(-80, 90, 10):
            if mark:
                line = canvas.create_line(nowhere, fill=WHITE, width=thin, state="hidden", tags="mark")
                ends = [canvas.create_text(c, c, text=str(abs(mark)), fill=WHITE, font=self.font,
                                           state="hidden", tags="mark") for _ in range(2)]
                self.marks[mark] = (line, *ends)
        self.marks_shown, self.text_angle = set(), 0
        # Bank pointer inside the rim: always points at the sky.
        self.pointer = canvas.create_polygon(*nowhere, c, c, fill=AMBER, outline="", tags="live")
        # Your plane: two fixed wings and a small centre mark, clear of the numbers.
        for colour, width in ((OUTLINE, thin * 4), (AMBER, thin * 2)):
            for points in (
                (c - r * 0.75, c, c - r * 0.45, c, c - r * 0.45, c + r * 0.08),
                (c + r * 0.75, c, c + r * 0.45, c, c + r * 0.45, c + r * 0.08),
                (c - r * 0.05, c, c + r * 0.05, c),
            ):
                canvas.create_line(points, fill=colour, width=width, tags="live")
        canvas.create_oval(c - r, c - r, c + r, c + r, fill="#444B52", outline=OUTLINE, tags="none")
        canvas.create_text(c, c, text="N/A", fill=WHITE, tags="none",
                           font=("Consolas", -round(r * 0.35), "bold"))
        self.working = None

    def draw(self, roll, pitch):
        now = None if roll is None or pitch is None else (round(roll, 1), round(pitch, 1))
        if self.shown == (now,):
            return
        self.shown = (now,)
        canvas, c, r = self.canvas, self.c, self.r
        if self.working != (now is not None):
            self.working = now is not None
            canvas.itemconfigure("live", state="normal" if self.working else "hidden")
            canvas.itemconfigure("none", state="hidden" if self.working else "normal")
            canvas.itemconfigure("mark", state="hidden")
            self.marks_shown = set()
        if now is None:
            return

        bank, scale = math.radians(roll), r / self.DEGREES_SHOWN
        up = (-math.sin(bank), -math.cos(bank))         # towards the sky, on screen
        along = (math.cos(bank), -math.sin(bank))       # along the horizon

        def at(sideways, upwards):
            return (c + along[0] * sideways + up[0] * upwards,
                    c + along[1] * sideways + up[1] * upwards)

        # Always keep a sliver of both colours, so you can tell which way is up.
        horizon = max(-0.88 * r, min(0.88 * r, -pitch * scale))
        reach = math.acos(-horizon / r)
        ground = []
        for step in range(41):
            angle = -reach + 2 * reach * step / 40
            ground += at(r * math.sin(angle), -r * math.cos(angle))
        canvas.coords(self.ground, ground)
        half = math.sqrt(r * r - horizon * horizon)
        canvas.coords(self.horizon, *at(-half, horizon), *at(half, horizon))

        if round(roll) != self.text_angle:
            self.text_angle = round(roll)
            for _, *ends in self.marks.values():
                for text in ends:
                    canvas.itemconfigure(text, angle=self.text_angle % 360)
        half, visible = r * 0.17, set()
        for mark, (line, left, right) in self.marks.items():
            height = (mark - pitch) * scale
            if abs(height) < 0.72 * r:
                visible.add(mark)
                canvas.coords(line, *at(-half, height), *at(half, height))
                canvas.coords(left, *at(-r * 0.29, height))
                canvas.coords(right, *at(r * 0.29, height))
        for mark in visible ^ self.marks_shown:
            for item in self.marks[mark]:
                canvas.itemconfigure(item, state="normal" if mark in visible else "hidden")
        self.marks_shown = visible
        canvas.coords(self.pointer, *at(0, r * 0.98), *at(-r * 0.06, r * 0.86),
                      *at(r * 0.06, r * 0.86))


class Glide:
    """Moves the ball smoothly from one reading to the next, instead of jumping."""

    LONGEST = 0.5       # seconds to reach a new reading, at most

    def __init__(self):
        self.target = self.start = self.shown = None
        self.begun, self.gap = 0.0, 0.05

    def at(self, roll, pitch, now):
        if roll is None or pitch is None:
            self.target = None
            return roll, pitch
        if self.target is None:
            self.start = self.shown = (roll, pitch)
            self.target, self.begun = (roll, pitch), now
        elif (roll, pitch) != self.target:
            # Take about as long as readings have been taking to arrive.
            self.gap += (min(self.LONGEST, now - self.begun) - self.gap) * 0.3
            self.start, self.target, self.begun = self.shown, (roll, pitch), now
        turn = (self.target[0] - self.start[0] + 180) % 360 - 180   # the short way round
        if abs(turn) > 120:                 # over the top of a loop the dial flips: so do we
            self.start, turn = self.target, 0
        share = min(1.0, (now - self.begun) / max(0.001, self.gap))
        self.shown = ((self.start[0] + turn * share + 180) % 360 - 180,
                      self.start[1] + (self.target[1] - self.start[1]) * share)
        return self.shown


class Overlay:
    """Windows calls that let clicks pass through and keep the HUD on top."""

    GWL_EXSTYLE = -20
    # LAYERED | TRANSPARENT (click-through) | TOOLWINDOW (no taskbar) | NOACTIVATE
    STYLE = 0x80000 | 0x20 | 0x80 | 0x8000000

    def __init__(self, window):
        import ctypes
        from ctypes import wintypes
        self.user32 = u = ctypes.WinDLL("user32")
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetAncestor.restype = wintypes.HWND
        u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        u.GetWindowLongW.restype = ctypes.c_long
        u.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND] + [ctypes.c_int] * 4 + [wintypes.UINT]
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.GetForegroundWindow.restype = wintypes.HWND
        u.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
        u.GetWindow.restype = wintypes.HWND
        self.topmost = wintypes.HWND(-1)
        self.handle = u.GetAncestor(window.winfo_id(), 2)
        self.editing = False

    def show(self, visible):
        self.user32.ShowWindow(self.handle, 4 if visible else 0)    # 4: without taking focus

    @staticmethod
    def any_covered(overlays):
        """True if the window in use, normally the game, is in front of any of these."""
        user32, missing = overlays[0].user32, {overlay.handle for overlay in overlays}
        window = user32.GetForegroundWindow()
        for _ in range(2000):
            if not window or not missing:
                break
            window = user32.GetWindow(window, 3)        # 3: the next one in front of it
            missing.discard(window)
        return bool(missing)

    def fix_style(self):
        old = self.user32.GetWindowLongW(self.handle, self.GWL_EXSTYLE)
        new = old | self.STYLE
        if self.editing:                    # let the mouse grab it
            new &= ~(0x20 | 0x8000000)
        if new != old:
            self.user32.SetWindowLongW(self.handle, self.GWL_EXSTYLE, new)

    def refresh(self):
        self.fix_style()
        # NOSIZE | NOMOVE | NOACTIVATE: only changes the stacking order
        self.user32.SetWindowPos(self.handle, self.topmost, 0, 0, 0, 0, 0x1 | 0x2 | 0x10)


class Hotkey(threading.Thread):
    """Asks Windows to tell us when our shortcuts are pressed, even in the game."""

    # id: (key code, what to call it, what to do if another program has it)
    KEYS = {
        1: (0xBA, "Ctrl+Shift+;", "start with --edit to customise"),
        2: (0xDE, "Ctrl+Shift+'", "close this window to get rid of the HUD"),
    }

    def __init__(self):
        super().__init__(daemon=True)
        self.customise, self.toggle = threading.Event(), threading.Event()

    def run(self):
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32")
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND,
                                       wintypes.UINT, wintypes.UINT]
        working = 0
        for number, (code, name, advice) in self.KEYS.items():
            # CONTROL | SHIFT | NOREPEAT
            if user32.RegisterHotKey(None, number, 0x2 | 0x4 | 0x4000, code):
                working += 1
            else:
                print(f"Another program is using {name} so {advice}.", flush=True)
        if not working:
            return
        message = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            if message.message == 0x0312:   # WM_HOTKEY
                (self.customise if message.wParam == 1 else self.toggle).set()


class HideKeys:
    """Checks whether M or Tab is held down. The game still gets them as normal."""

    KEYS = (ord("M"), 0x09)     # 0x09 is Tab

    def __init__(self):
        import ctypes
        self.state = ctypes.WinDLL("user32").GetAsyncKeyState
        self.state.argtypes, self.state.restype = [ctypes.c_int], ctypes.c_short

    def held(self):
        return any(self.state(key) & 0x8000 for key in self.KEYS)


# name: (label in the panel, title on the HUD, standard alignment, text height)
TEXTS = {
    "speed": ("Air speed", "IAS", "e", 40),
    "flaps": ("Flaps", "FLAPS", "e", 26),
    "gear": ("Gear", "GEAR", "e", 26),
    "height": ("Altitude", "ALT", "w", 40),
    "ground": ("Height above ground", "AGL", "w", 26),
    "brake": ("Air brake", "AIR BRAKE", "w", 26),
    "throttle": ("Throttle number", "THROTTLE", "w", 26),
}
ALIGNMENTS = (("w", "Left"), ("center", "Centre"), ("e", "Right"))
LABELS = {name: text[0] for name, text in TEXTS.items()}
LABELS.update(bar="Throttle bar", ball="Horizon ball")

# Shown in customise mode when you are not flying.
SAMPLE = {"IAS, km/h": 612, "H, m": 2431, "radar": 480, "radar feet": False, "flaps, %": 20, "gear, %": 100,
          "airbrake, %": 0, "throttle 1, %": 85, "roll": 20, "pitch": 8}


def standard_settings(args, half_screen):
    """Positions are measured from the screen centre, as if it were 1080 high."""
    s, gap, down = args.size, args.gap, args.down

    def item(x, y, size, show=True):
        return {"x": x, "y": y, "size": size, "show": show}

    settings = {
        "elements": {
            "speed": item(-gap, down - 18 * s, s),
            "flaps": item(-gap, down + 50 * s, s),
            "gear": item(-gap, down + 100 * s, s),
            "height": item(gap, down - 18 * s, s),
            "ground": item(gap, down - 76 * s, s),
            "brake": item(gap, down + 50 * s, s),
            "throttle": item(gap, down + 100 * s, s),
            "bar": item(gap + 155 * s, down + 28 * s, s),
            "ball": item(20 + 107 * args.ball_size - half_screen + args.ball_right,
                         -args.ball_up, args.ball_size, not args.no_ball),
        },
        "units": args.units,
        "radar_dial": "auto",
        "flip_roll": args.flip_roll,
        "flip_pitch": args.flip_pitch,
        "hide_for_map": True,
        "colour": GREEN,
        "warning": AMBER,
    }
    for name, text in TEXTS.items():
        settings["elements"][name]["align"] = text[2]
    return settings


def load_settings(settings):
    """Apply the saved layout over the standard one. Returns True if there was one."""
    if not SETTINGS_FILE.exists():
        return False
    try:
        saved = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        new = copy.deepcopy(settings)
        for name, item in new["elements"].items():
            theirs = saved["elements"].get(name, {})
            for key in ("x", "y", "size"):
                item[key] = float(theirs.get(key, item[key]))
            item["size"] = max(0.3, min(5.0, item["size"]))
            item["show"] = bool(theirs.get("show", item["show"]))
            if name in TEXTS and theirs.get("align") in dict(ALIGNMENTS):
                item["align"] = theirs["align"]
        if "ground" not in saved["elements"]:   # saved before this existed: sit above altitude
            above = new["elements"]["height"]
            new["elements"]["ground"].update(
                x=above["x"], y=above["y"] - 58 * above["size"], size=above["size"],
                align=above["align"])
        if saved.get("radar_dial") in ("auto", "metres", "feet"):
            new["radar_dial"] = saved["radar_dial"]
        for key in ("flip_roll", "flip_pitch", "hide_for_map"):
            new[key] = bool(saved.get(key, new[key]))
        if saved.get("units") in ("metric", "imperial"):
            new["units"] = saved["units"]
        for key in ("colour", "warning"):
            value = saved.get(key, "")
            if len(value) == 7 and value[0] == "#":
                int(value[1:], 16)
                new[key] = value
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as err:
        print(f"Could not use {SETTINGS_FILE.name}, so using the standard layout: {err!r}")
        return False
    settings.update(new)
    return True


class Element:
    """One movable piece of the HUD, in its own see-through window."""

    def __init__(self, hud, name):
        self.hud, self.name = hud, name
        self.editing = self.visible = False
        self.window = window = tk.Toplevel(hud.root)
        window.title("War Thunder HUD")
        window.overrideredirect(True)
        window.attributes("-topmost", True)
        window.attributes("-alpha", 0.0)
        self.canvas = tk.Canvas(window, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self.glide = Glide()
        self.layout()
        self.overlay = None
        if sys.platform == "win32":
            window.attributes("-transparentcolor", CLEAR)
            window.update()
            self.overlay = Overlay(window)
            self.overlay.refresh()
            self.overlay.show(False)

    @property
    def item(self):
        return self.hud.settings["elements"][self.name]

    def layout(self):
        """Draw everything again, at the current size and colours."""
        settings, base = self.hud.settings, self.hud.base
        colour, warning = settings["colour"], settings["warning"]
        scale = base * self.item["size"]
        px = lambda n: max(1, round(n * scale))
        canvas, edge = self.canvas, px(1.6)
        canvas.delete("all")
        if self.name == "ball":
            radius = max(20, px(85))
            width = height = round(radius * 2.5)
            self.anchor = (width // 2, height // 2)
            self.drawing = HorizonBall(canvas, width / 2, radius)
        elif self.name == "bar":
            width, height = px(28), px(176)
            self.anchor = (px(4), height // 2)
            self.drawing = ThrottleBar(canvas, px(4), px(4), height - px(4), px(20), edge,
                                       colour, warning)
        else:
            _, title, _, pixels = TEXTS[self.name]
            side = self.item["align"]
            if self.name in ("speed", "height", "ground"):
                imperial = settings["units"] == "imperial"
                units = ("kt", "ft") if imperial else ("km/h", "m")
                title += " " + units[self.name != "speed"]
            big = pixels == 40
            width, height = px(156 if big else 96), px(64 if big else 50)
            x = {"w": px(4), "center": width // 2, "e": width - px(4)}[side]
            y = px(41 if big else 34)
            self.anchor = (x, y)
            OutlinedText(canvas, x, y - px(30 if big else 24), side, px(16), edge, title, colour)
            self.drawing = OutlinedText(canvas, x, y, side, px(pixels), edge, "", colour)
        self.width, self.height = width, height
        canvas.configure(bg=EDIT_BG if self.editing else CLEAR)
        self.window.configure(bg=EDIT_BG if self.editing else CLEAR)
        if self.editing:
            chosen = self.hud.editor and self.hud.editor.chosen == self.name
            canvas.create_rectangle(0, 0, width - 1, height - 1,
                                    outline=WHITE if chosen else "#7C8B99")
        self.place()

    def place(self):
        """Move the window to its spot, keeping all of it on the screen."""
        hud, item = self.hud, self.item
        x = round(hud.screen_w / 2 + item["x"] * hud.base) - self.anchor[0]
        y = round(hud.screen_h / 2 + item["y"] * hud.base) - self.anchor[1]
        x = max(0, min(hud.screen_w - self.width, x))
        y = max(0, min(hud.screen_h - self.height, y))
        self.window.geometry(f"{self.width}x{self.height}+{x}+{y}")
        return ((x + self.anchor[0] - hud.screen_w / 2) / hud.base,
                (y + self.anchor[1] - hud.screen_h / 2) / hud.base)

    def move_to(self, x, y):
        self.item.update(x=x, y=y)
        self.item["x"], self.item["y"] = self.place()

    def align(self, side):
        """Line the text up differently, leaving its box where it is."""
        old = self.anchor[0]
        self.item["align"] = side
        self.layout()
        self.hud.next_texts = 0.0
        self.move_to(self.item["x"] + (self.anchor[0] - old) / self.hud.base, self.item["y"])

    def update(self, state, texts):
        settings = self.hud.settings
        if self.name == "ball":
            roll, pitch = state.get("roll"), state.get("pitch")
            roll, pitch = self.glide.at(roll, pitch, time.monotonic())
            self.drawing.draw(
                None if roll is None else -roll if settings["flip_roll"] else roll,
                None if pitch is None else -pitch if settings["flip_pitch"] else pitch)
        elif self.name == "bar":
            self.drawing.set(top_throttle(state))
        else:
            text, is_warning = texts[self.name]
            self.drawing.set(text, settings["warning" if is_warning else "colour"])

    def show(self, visible):
        if visible != self.visible:
            self.visible = visible
            self.window.attributes("-alpha", 1.0 if visible else 0.0)
            if self.overlay:
                self.overlay.show(visible)

    def set_editing(self, editing):
        self.editing = editing
        self.window.configure(cursor="fleur" if editing else "")
        if self.overlay:
            self.overlay.editing = editing
            self.overlay.refresh()
        self.layout()
        self.hud.next_texts = 0.0           # layout() leaves the text blank


class Editor:
    """Customise mode: drag things around, and a panel for everything else."""

    SNAP = 6        # line up with other things when this close

    def __init__(self, hud):
        self.hud = hud
        self.before = copy.deepcopy(hud.settings)
        self.chosen, self.drag = None, None
        self.syncing = False
        self.build_panel()
        self.sync()
        for name, element in hud.elements.items():
            element.set_editing(True)
            canvas = element.canvas
            canvas.bind("<Button-1>", lambda event, n=name: self.grab(n, event))
            canvas.bind("<B1-Motion>", self.move)
            canvas.bind("<MouseWheel>", lambda event, n=name: self.wheel(n, event))
        self.panel.lift()
        self.panel.focus_force()

    def build_panel(self):
        hud = self.hud
        self.panel = panel = tk.Toplevel(hud.root, bg=PANEL_BG, padx=16, pady=12)
        panel.title("Customise HUD")
        panel.resizable(False, False)
        panel.attributes("-topmost", True)
        panel.protocol("WM_DELETE_WINDOW", self.cancel)
        panel.bind("<Escape>", lambda event: self.cancel())
        for key, dx, dy in (("Left", -1, 0), ("Right", 1, 0), ("Up", 0, -1), ("Down", 0, 1)):
            panel.bind(f"<{key}>", lambda event, x=dx, y=dy: self.nudge(x, y))
            panel.bind(f"<Shift-{key}>", lambda event, x=dx, y=dy: self.nudge(x * 10, y * 10))

        plain = {"bg": PANEL_BG, "fg": WHITE}
        ticks = dict(plain, selectcolor=EDIT_BG, activebackground=PANEL_BG,
                     activeforeground=WHITE, takefocus=0, anchor="w", highlightthickness=0)
        tk.Label(panel, justify="left", **plain, text=(
            "Drag anything on the screen to move it.\n"
            "Click one, then use the arrow keys to nudge it (Shift = bigger steps)."
        )).grid(row=0, column=0, columnspan=4, sticky="w", pady=(0, 8))
        tk.Label(panel, text="Show", **plain).grid(row=1, column=0, sticky="w")
        tk.Label(panel, text="Size %", **plain).grid(row=1, column=1, sticky="w")
        tk.Label(panel, text="Align text", **plain).grid(row=1, column=3, sticky="w")

        choice = dict(ticks, indicatoron=False, selectcolor="#2F7A45", padx=8, pady=2, anchor="center")
        tk.Label(panel, text="All text", **plain).grid(row=2, column=0, sticky="w")
        everything = tk.Frame(panel, bg=PANEL_BG)
        everything.grid(row=2, column=3, sticky="w", padx=(16, 0), pady=(0, 4))
        self.align_all = tk.StringVar(panel)
        for side, text in ALIGNMENTS:
            tk.Radiobutton(everything, text=text, value=side, variable=self.align_all,
                           command=lambda a=side: self.align(TEXTS, a), **choice).pack(side="left")

        self.shows, self.sizes, self.aligns = {}, {}, {}
        for row, (name, label) in enumerate(LABELS.items(), start=3):
            self.shows[name] = tk.BooleanVar(panel)
            self.sizes[name] = tk.DoubleVar(panel)
            tk.Checkbutton(panel, text=label, variable=self.shows[name], command=self.apply,
                           **ticks).grid(row=row, column=0, sticky="w", padx=(0, 16))
            tk.Scale(panel, variable=self.sizes[name], from_=50, to=300, resolution=5,
                     orient="horizontal", length=220, command=lambda value: self.apply(),
                     troughcolor=EDIT_BG, highlightthickness=0, takefocus=0, bd=0,
                     activebackground=GREEN, **plain).grid(row=row, column=1, columnspan=2)
            if name in TEXTS:
                self.aligns[name] = tk.StringVar(panel)
                frame = tk.Frame(panel, bg=PANEL_BG)
                frame.grid(row=row, column=3, sticky="sw", padx=(16, 0))
                for side, text in ALIGNMENTS:
                    tk.Radiobutton(frame, text=text, value=side, variable=self.aligns[name],
                                   command=lambda n=name, a=side: self.align([n], a),
                                   **choice).pack(side="left")

        self.imperial = tk.BooleanVar(panel)
        self.flip_roll, self.flip_pitch = tk.BooleanVar(panel), tk.BooleanVar(panel)
        self.hide_on_keys = tk.BooleanVar(panel)
        row = 3 + len(LABELS)
        for text, variable in (
            ("Hide the HUD while holding M (map) or Tab (scores)", self.hide_on_keys),
            ("Use knots and feet", self.imperial),
            ("Ball tilts the wrong way: flip it", self.flip_roll),
            ("Ball swaps climbing and diving: flip it", self.flip_pitch),
        ):
            tk.Checkbutton(panel, text=text, variable=variable, command=self.apply, **ticks).grid(
                row=row, column=0, columnspan=4, sticky="w", pady=(8 if variable is self.hide_on_keys else 0, 0))
            row += 1

        radar = tk.Frame(panel, bg=PANEL_BG)
        radar.grid(row=row, column=0, columnspan=4, sticky="w", pady=(8, 0))
        row += 1
        self.radar_dial = tk.StringVar(panel)
        tk.Label(radar, text="Radar altimeter dial reads in", **plain).pack(side="left", padx=(0, 8))
        for value, text in (("auto", "Work it out"), ("metres", "Metres"), ("feet", "Feet")):
            tk.Radiobutton(radar, text=text, value=value, variable=self.radar_dial,
                           command=self.apply, **choice).pack(side="left")

        colours = tk.Frame(panel, bg=PANEL_BG)
        colours.grid(row=row, column=0, columnspan=4, sticky="w", pady=8)
        self.swatches = {}
        for key, text in (("colour", "Main colour"), ("warning", "Warning colour")):
            self.swatches[key] = tk.Button(colours, text=text, fg="#000000", padx=8, takefocus=0,
                                           command=lambda k=key: self.pick_colour(k))
            self.swatches[key].pack(side="left", padx=(0, 8))

        buttons = tk.Frame(panel, bg=PANEL_BG)
        buttons.grid(row=row + 1, column=0, columnspan=4, sticky="ew")
        for text, action in (("Save and close", self.save), ("Cancel", self.cancel),
                             ("Reset everything", self.reset)):
            tk.Button(buttons, text=text, command=action, padx=8, takefocus=0).pack(
                side="left", padx=(0, 8))
        self.status = tk.Label(panel, text="Ctrl+Shift+; also saves and closes. Ctrl+Shift+' hides or shows the HUD.", **plain)
        self.status.grid(row=row + 2, column=0, columnspan=4, sticky="w", pady=(8, 0))

        panel.update_idletasks()
        x = (hud.screen_w - panel.winfo_reqwidth()) // 2
        y = max(0, (hud.screen_h - panel.winfo_reqheight()) // 2)
        panel.geometry(f"+{x}+{y}")

    def sync(self):
        """Make the panel match the settings."""
        settings = self.hud.settings
        self.syncing = True
        for name, item in settings["elements"].items():
            self.shows[name].set(item["show"])
            self.sizes[name].set(round(item["size"] * 100))
            if name in TEXTS:
                self.aligns[name].set(item["align"])
        sides = {settings["elements"][name]["align"] for name in TEXTS}
        self.align_all.set(sides.pop() if len(sides) == 1 else "mixed")
        self.imperial.set(settings["units"] == "imperial")
        self.radar_dial.set(settings["radar_dial"])
        self.flip_roll.set(settings["flip_roll"])
        self.flip_pitch.set(settings["flip_pitch"])
        self.hide_on_keys.set(settings["hide_for_map"])
        for key, button in self.swatches.items():
            button.configure(bg=settings[key], activebackground=settings[key])
        self.syncing = False

    def apply(self):
        """Make the settings match the panel."""
        if self.syncing:
            return
        settings = self.hud.settings
        for name, item in settings["elements"].items():
            item["show"] = self.shows[name].get()
            item["size"] = self.sizes[name].get() / 100
        settings["units"] = "imperial" if self.imperial.get() else "metric"
        settings["radar_dial"] = self.radar_dial.get()
        settings["flip_roll"] = self.flip_roll.get()
        settings["flip_pitch"] = self.flip_pitch.get()
        settings["hide_for_map"] = self.hide_on_keys.get()
        self.hud.layout()

    def align(self, names, side):
        for name in names:
            self.hud.elements[name].align(side)
        self.sync()

    def pick_colour(self, key):
        colour = colorchooser.askcolor(self.hud.settings[key], parent=self.panel)[1]
        if colour and not self.hud.quit and self.hud.editor is self:
            self.hud.settings[key] = colour
            self.sync()
            self.hud.layout()

    def grab(self, name, event):
        self.chosen = name
        item = self.hud.settings["elements"][name]
        self.drag = (event.x_root, event.y_root, item["x"], item["y"])
        self.hud.layout()
        self.panel.focus_force()

    def move(self, event):
        if not self.drag:
            return
        mouse_x, mouse_y, x, y = self.drag
        others = [i for n, i in self.hud.settings["elements"].items()
                  if n != self.chosen and i["show"]]
        new_x = x + (event.x_root - mouse_x) / self.hud.base
        new_y = y + (event.y_root - mouse_y) / self.hud.base
        # Line up with where it started, the centre, other things, or their mirror image.
        lines_x = [x, 0] + [i["x"] for i in others] + [-i["x"] for i in others]
        lines_y = [y, 0] + [i["y"] for i in others]
        self.hud.elements[self.chosen].move_to(self.snap(new_x, lines_x), self.snap(new_y, lines_y))

    def snap(self, value, lines):
        nearest = min(lines, key=lambda line: abs(line - value))
        return nearest if abs(nearest - value) <= self.SNAP else value

    def nudge(self, dx, dy):
        if self.chosen:
            item = self.hud.settings["elements"][self.chosen]
            self.hud.elements[self.chosen].move_to(item["x"] + dx, item["y"] + dy)

    def wheel(self, name, event):
        size = self.sizes[name].get() + (5 if event.delta > 0 else -5)
        self.sizes[name].set(max(50, min(300, size)))
        self.apply()

    def save(self):
        try:
            SETTINGS_FILE.write_text(json.dumps(self.hud.settings, indent=2), encoding="utf-8")
        except OSError as err:
            self.status.configure(text=f"Could not save: {err}", fg=AMBER)
            return
        print(f"Layout saved to {SETTINGS_FILE.name}.", flush=True)
        self.close()

    def cancel(self):
        self.hud.settings = self.before
        self.close()

    def reset(self):
        self.hud.settings = copy.deepcopy(self.hud.standard)
        self.sync()
        self.hud.layout()

    def close(self):
        self.hud.editor = None
        for element in self.hud.elements.values():
            for event in ("<Button-1>", "<B1-Motion>", "<MouseWheel>"):
                element.canvas.unbind(event)
            element.set_editing(False)
        self.panel.destroy()


class Hud:
    def __init__(self, source, args):
        self.source = source
        self.quit = self.visible = False
        self.hidden = False                 # switched off with Ctrl+Shift+'
        self.editor = None
        self.root = root = tk.Tk()
        root.withdraw()
        self.screen_w, self.screen_h = root.winfo_screenwidth(), root.winfo_screenheight()
        self.base = self.screen_h / 1080    # same look at 1080p, 1440p and 4K
        self.standard = standard_settings(args, self.screen_w / 2 / self.base)
        self.settings = copy.deepcopy(self.standard)
        if load_settings(self.settings):
            print(f"Using your saved layout from {SETTINGS_FILE.name}.")
        self.elements = {name: Element(self, name) for name in LABELS}
        self.next_refresh = 0.0
        self.last_report = None
        self.next_texts = 0.0
        self.stats = args.stats
        self.frames, self.slowest_frame, self.last_frame = 0, 0.0, time.monotonic()
        self.stats_from = self.last_frame
        self.hotkey = self.hide_keys = None
        if sys.platform == "win32":
            self.hotkey = Hotkey()
            self.hotkey.start()
            self.hide_keys = HideKeys()
        if args.edit:
            self.editor = Editor(self)

    def layout(self):
        for element in self.elements.values():
            element.layout()
        self.next_texts = 0.0

    def toggle_editor(self):
        if self.editor:
            self.editor.save()
        else:
            self.hidden = False
            self.editor = Editor(self)

    def report(self, text):
        """Say why the HUD is on or hidden, whenever that changes."""
        if text != self.last_report:
            self.last_report = text
            print(time.strftime("%H:%M:%S"), text, flush=True)

    def print_stats(self, now):
        """How well things are keeping up, every 5 seconds, for finding problems."""
        self.frames += 1
        self.slowest_frame = max(self.slowest_frame, now - self.last_frame)
        self.last_frame = now
        seconds = now - self.stats_from
        if seconds < 5:
            return
        counts = self.source.counts
        self.source.counts = dict.fromkeys(counts, 0)
        link = self.source.link
        again, link.asked_again = link.asked_again, 0
        if self.stats or counts["missed"]:      # always say so when something was lost
            print(f"{time.strftime('%H:%M:%S')} per second: numbers {counts['numbers'] / seconds:.0f}, "
                  f"ball {counts['ball'] / seconds:.0f}, drawn {self.frames / seconds:.0f}. "
                  f"Answers: usually {link.usual * 1000:.0f} ms, slowest {counts['slowest'] * 1000:.0f} ms, "
                  f"asked again {again}, lost {counts['missed']}. "
                  f"{'Full' if link.pace.full and link.own_failures < 20 else 'Careful'} speed. "
                  f"Longest gap in drawing {self.slowest_frame * 1000:.0f} ms.", flush=True)
        self.frames, self.slowest_frame, self.stats_from = 0, 0.0, now

    def keep_in_front(self):
        """Games like to jump back in front. Only move the windows if one has: every move
        makes Windows redraw the screen, which can make the game itself stutter."""
        overlays = [e.overlay for e in self.elements.values() if e.overlay and e.visible]
        for overlay in overlays:
            overlay.fix_style()
        if overlays and Overlay.any_covered(overlays):
            for overlay in overlays:
                overlay.refresh()

    def tick(self):
        if self.quit:
            self.root.destroy()
            return
        now = time.monotonic()
        ball_moves = self.visible and self.elements["ball"].item["show"]
        self.root.after(DRAW_MS if ball_moves else IDLE_MS, self.tick)
        if hasattr(self.source, "counts"):
            self.print_stats(now)
        if self.hotkey and self.hotkey.customise.is_set():
            self.hotkey.customise.clear()
            self.toggle_editor()
        if self.hotkey and self.hotkey.toggle.is_set():
            self.hotkey.toggle.clear()
            if not self.editor:             # always visible while customising
                self.hidden = not self.hidden
        # With no flight data, an empty state makes every reading show "--".
        live = self.source.read()
        state = live or (SAMPLE if self.editor else {})
        key_held = (self.hide_keys and not self.editor and self.settings["hide_for_map"]
                    and self.hide_keys.held())
        self.source.want_dials = bool(self.editor) or not self.hidden and any(
            self.elements[name].item["show"] for name in ("ball", "ground"))
        over = not self.editor and self.source.flight_over()
        self.visible = not (self.hidden or key_held or over)
        if self.hidden:
            self.report("HUD hidden. Press Ctrl+Shift+' to show it.")
        elif over:
            self.report(f"HUD hidden: {self.source.status}")
        elif key_held:
            self.report("HUD hidden: M or Tab is held.")
        elif live or self.editor:
            self.report("HUD on.")
        else:
            self.report(f"HUD on, but the signal is lost: {self.source.status}")
        texts = None
        if now >= self.next_texts:
            self.next_texts = now + TEXT_SECONDS
            texts = readings(state, self.settings["units"] == "imperial", self.settings["radar_dial"])
        for element in self.elements.values():
            showing = self.visible and element.item["show"]
            if showing and not element.visible:     # it was not being kept up to date
                texts = texts or readings(state, self.settings["units"] == "imperial",
                                          self.settings["radar_dial"])
                self.next_refresh = 0.0
            if showing and (texts or element.name == "ball"):
                element.update(state, texts)
            element.show(showing)
        if not self.editor and now >= self.next_refresh:
            self.keep_in_front()
            self.next_refresh = now + 0.25

    def run(self):
        def stop(*_):
            self.quit = True
        signal.signal(signal.SIGINT, stop)
        self.tick()
        self.root.mainloop()


def main():
    parser = argparse.ArgumentParser(description="War Thunder centre-screen HUD")
    parser.add_argument("--demo", action="store_true", help="show fake numbers, no game needed")
    parser.add_argument("--stats", action="store_true", help="print how well it is keeping up")
    parser.add_argument("--edit", action="store_true", help="start in customise mode")
    # The rest set the standard layout. A layout saved in customise mode replaces them.
    parser.add_argument("--size", type=float, default=1.0, help="text size, 1 is normal")
    parser.add_argument("--gap", type=float, default=315, help="distance from centre to each side")
    parser.add_argument("--down", type=float, default=0, help="move down, negative moves up")
    parser.add_argument("--units", choices=("metric", "imperial"), default="metric")
    parser.add_argument("--no-ball", action="store_true", help="hide the artificial horizon")
    parser.add_argument("--ball-size", type=float, default=1.0, help="ball size, 1 is normal")
    parser.add_argument("--ball-right", type=float, default=0, help="move the ball right")
    parser.add_argument("--ball-up", type=float, default=0, help="move the ball up, negative moves down")
    parser.add_argument("--flip-roll", action="store_true", help="if the ball tilts the wrong way")
    parser.add_argument("--flip-pitch", action="store_true", help="if climbing and diving are swapped")
    parser.add_argument("--url", default="http://127.0.0.1:8111")
    args = parser.parse_args()
    if args.size <= 0 or args.ball_size <= 0 or args.gap < 0:
        parser.error("--size and --ball-size must be above 0 and --gap cannot be negative")

    if sys.platform == "win32":
        import ctypes
        try:                                # use real pixels on scaled displays
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except (AttributeError, OSError):
            pass
        # Two copies would both be asking the game for pages, and slow each other down.
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_wchar_p]
        kernel32.CreateMutexW(None, 0, "WarThunderHudPython")     # Windows frees it when we stop
        if ctypes.get_last_error() == 183:
            sys.exit("The HUD is already running. Close its other window first.")
        ctypes.WinDLL("winmm").timeBeginPeriod(1)   # accurate short pauses

    if args.demo:
        source = Demo()
        print("Demo mode: these numbers are made up.")
    else:
        source = Telemetry(args.url)
        source.start()
    print("HUD running. Ctrl+Shift+' hides or shows it, Ctrl+Shift+; customises it. "
          "Press Ctrl+C here to quit.", flush=True)
    Hud(source, args).run()
    print("Stopped.")


if __name__ == "__main__":
    main()
