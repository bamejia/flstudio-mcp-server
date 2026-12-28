"""
Reads saved FL Studio projects (.flp); FL Studio isn't needed. FL's scripting API can't list
the playlist's clips or the piano roll's notes, the file holds them all.

A project is two chunks: FLhd (format, channel count, ticks per beat) and FLdt, a list of
events, each an id byte and a value. The id gives the value's size: below 64 one byte, below
128 two, below 192 four, from there on as many as the count before it says. An event belongs
to the newest pattern, channel or arrangement event before it. No official description
exists: these facts were checked on 2885 projects saved by FL 20 to 25 and a test song from FL 26.
"""
import bisect
import math
import struct
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import NamedTuple

# Event ids
BEATS_PER_BAR, BEAT_UNIT = 17, 18
CHANNEL_TYPE = 21
REGISTERED = 28  # 0: saved by the trial version
MARKER_BEATS, MARKER_UNIT = 33, 34
NEW_CHANNEL, NEW_PATTERN, NEW_ARRANGEMENT = 64, 65, 99
CURRENT_ARRANGEMENT = 100
MARKER = 148  # its place in ticks, its type in the top byte
THREE_BYTES = 172  # FL 25.2's own, the one id that breaks the size rule
OLD_CHANNEL_NAME = 192  # in presets older than FL 12
PATTERN_NAME, SAMPLE, VERSION, MARKER_NAME = 193, 196, 199, 205
PLUGIN, CHANNEL_NAME = 201, 203  # also a mixer effect's, later on
PLUGIN_DATA = 213
NOTES, CLIPS, TRACK, TRACK_NAME, ARRANGEMENT_NAME = 224, 233, 238, 239, 241

SIGNATURE_MARKER = 8  # marker type: the time signature changes here
AUTOMATION_CHANNEL = 5  # channel type
WRAPPER, WRAPPED_NAME = "Fruity Wrapper", 54  # the plugin that holds other makers' plugins, their name's id in its data
PLAYLIST_TRACKS = 500

# A clip: place, PATTERN_BASE, its channel or PATTERN_BASE + its pattern, length, 499 - track
# index, group, 2 unknown bytes, flags, 4 unknown bytes, where in its content it starts and ends
CLIP = struct.Struct("<IHHIHH2xH4x4s4x")
CLIP_SIZES = (88, 80, 60, 32)  # FL 26, FL 25, FL 21-24, FL 20
PATTERN_BASE = 20480
CLIP_MUTED = 0x2000
OFF_THE_SONG = 0x7FFFFF80  # FL parks some clips here, 5 million bars in

# A note: place, flags, channel, length, number, group, pitch offset + 120, 1 unknown byte, release,
# color + more flags, pan, velocity, filter cutoff and resonance
NOTE = struct.Struct("<IHHIHHBxBBBBBB")
NOTE_SLIDE = 8  # in the first flags
NOTE_COLOR, NOTE_PORTA, NOTE_MUTED = 15, 16, 32  # in the color byte


class Clip(NamedTuple):
    """start, length: ticks. offset: where in its content it starts, in beats (audio: seconds)"""
    track: int
    start: int
    length: int
    kind: str  # "pattern", "audio" or "automation"
    number: int  # of its pattern or channel
    muted: bool
    offset: float


class Note(NamedTuple):
    """The names and values of FL's piano roll scripts, as ExportNotes.pyscript writes them"""
    channel: int
    number: int
    time_ticks: int
    length_ticks: int
    velocity: float
    pan: float
    release: float
    fcut: float
    fres: float
    pitchofs: int
    color: int
    slide: bool
    porta: bool
    muted: bool


class Bars:
    """How FL counts the playlist's bars: each time signature change starts a new bar, and ends the
    one before it early if it's inside it"""

    def __init__(self, changes):
        """changes: [(first tick, its bar, ticks a bar)] for the song's start and each change, in order"""
        self.changes = changes

    def number(self, tick):
        """The bar a tick is in (1 = song start)"""
        first, bar, length = self.changes[bisect.bisect_right(self.changes, tick, key=lambda c: c[0]) - 1]
        return bar + int((tick - first) // length)

    def span(self, bar):
        """(a bar's first tick, the ticks in it)"""
        i = bisect.bisect_right(self.changes, bar, key=lambda c: c[1])
        first, number, length = self.changes[i - 1]
        start = first + (bar - number) * length
        return start, min(length, self.changes[i][0] - start) if i < len(self.changes) else length

    def position(self, tick):
        """The bar a tick is in, with decimals for the part of that bar before it"""
        bar = self.number(tick)
        start, length = self.span(bar)
        return bar + (tick - start) / length

    def tick(self, position):
        """The tick of a bar number, its decimals a part of that bar (rounded to a tick)"""
        start, length = self.span(int(position))
        return start + round(position % 1 * length)


@dataclass
class Marker:
    tick: int
    changes_signature: bool
    name: str = ""
    beats: int = 4
    unit: int = 4


@dataclass
class Arrangement:
    name: str = ""
    clips: list[Clip] = field(default_factory=list)
    markers: list[Marker] = field(default_factory=list)
    track_names: dict[int, str] = field(default_factory=dict)  # only tracks with a name of their own
    muted_tracks: set[int] = field(default_factory=set)


@dataclass
class Project:
    ppq: int  # ticks per beat
    beats: int = 4  # the time signature at the song start
    unit: int = 4
    patterns: dict[int, str] = field(default_factory=dict)  # names; only patterns with a name of their own
    notes: dict[int, bytes] = field(default_factory=dict)  # by pattern, for pattern_notes
    channels: dict[int, str] = field(default_factory=dict)
    arrangements: list[Arrangement] = field(default_factory=list)
    current: int = 0  # index of the arrangement that was open

    def notes_known(self):
        """Whether the notes are in the format this module knows"""
        return not any(len(value) % NOTE.size for value in self.notes.values())

    def pattern_notes(self, pattern):
        """The Notes of all channels in a pattern (its number)"""
        if not self.notes_known():
            raise ValueError("The song's notes are in a format this tool doesn't know.")
        return [Note(channel, number, start, length, velocity / 128, pan / 128, release / 128, fcut / 255, fres / 255,
                     pitch - 120, more & NOTE_COLOR, bool(flags & NOTE_SLIDE), bool(more & NOTE_PORTA),
                     bool(more & NOTE_MUTED))
                for start, flags, channel, length, number, _, pitch, release, more, pan, velocity, fcut, fres
                in NOTE.iter_unpack(self.notes.get(pattern, b""))]

    def signatures(self, arrangement):
        """The time signatures as [(first tick, its bar, beats, unit)]; a change starts a new bar"""
        found = [(0, 1, self.beats, self.unit)]
        for marker in sorted(arrangement.markers, key=lambda m: m.tick):
            if marker.changes_signature:
                bar = math.ceil(self.bars(found).position(marker.tick))
                found.append((marker.tick, bar, marker.beats, marker.unit))
        return found

    def bars(self, signatures):
        """The Bars that time signatures (as signatures() gives them) make"""
        return Bars([(first, bar, self.ppq * 4 * beats // unit) for first, bar, beats, unit in signatures])


def fixed_size(event):
    """The size of an event's value, for ids below 192"""
    return 3 if event == THREE_BYTES else (1, 2, 4)[event // 64]

def events(data, position):
    """The (id, value) events from position on; values of 192 and up are bytes, the others numbers"""
    while position < len(data):
        event = data[position]
        position += 1
        if event < 192:
            size = fixed_size(event)
        else:  # the count: 7 bits per byte, the lowest first; the top bit says another byte follows
            size = shift = 0
            more = True
            while more:
                size |= (data[position] & 0x7F) << shift
                more = data[position] & 0x80
                shift += 7
                position += 1
        value = data[position:position + size]
        yield event, value if event >= 192 else int.from_bytes(value, "little")
        position += size

def event_bytes(event, value):
    """An event as a file has it (events reads it)"""
    if event < 192:
        return bytes([event]) + value.to_bytes(fixed_size(event), "little")
    count, size = bytearray(), len(value)
    while size > 0x7F:
        count.append(size & 0x7F | 0x80)
        size >>= 7
    return bytes([event, *count, size]) + value

def sample_preset(preset, sample):
    """One of FL's own channel presets (.fst: a Sampler or audio clip, its bytes) with a sample file in it"""
    start = 8 + struct.unpack_from("<I", preset, 4)[0] + 8
    body = b""
    for event, value in events(preset, start):
        if event == VERSION:
            value = b"20.0.0\0"  # texts are UTF-16 from FL 12 on
        elif event == OLD_CHANNEL_NAME:  # FL names the channel after the preset's file; a sample comes here
            event, value = SAMPLE, f"{sample}\0".encode("utf-16-le")
        body += event_bytes(event, value)
    return preset[:start - 4] + struct.pack("<I", len(body)) + body

def text(value):
    return value.decode("utf-16-le", "replace").rstrip("\0").strip()

def read_clips(value, ppq, channel_types):
    """The clips of a CLIPS event"""
    size = next((s for s in CLIP_SIZES if len(value) % s == 0
                 and all(CLIP.unpack_from(value, at)[1] == PATTERN_BASE for at in range(0, len(value), s))), None)
    if size is None:
        raise ValueError("its playlist is in a format this tool doesn't know")
    clips = []
    for at in range(0, len(value), size):
        start, _, item, length, row, _, flags, offset = CLIP.unpack_from(value, at)
        if start >= OFF_THE_SONG:
            continue
        if item > PATTERN_BASE:
            kind, number = "pattern", item - PATTERN_BASE
            offset = struct.unpack("<i", offset)[0] / ppq
        else:
            kind, number = "automation" if channel_types.get(item) == AUTOMATION_CHANNEL else "audio", item
            offset = struct.unpack("<f", offset)[0] / (1 if kind == "automation" else 1000)
        clips.append(Clip(PLAYLIST_TRACKS - row, start, length, kind, number, bool(flags & CLIP_MUTED),
                          round(offset, 3) if offset > 0 else 0))  # "from the start" is 0, -1 or not a number
    return clips

def wrapped_plugin(value):
    """The plugin's name in the wrapper's PLUGIN_DATA: a number, then fields (id, size, value)"""
    at = 4
    while at + 12 <= len(value):
        number, size = struct.unpack_from("<IQ", value, at)
        at += 12
        if number == WRAPPED_NAME:
            return value[at:at + size].decode("utf-8", "replace")
        at += size
    return ""

def read(path):
    """The Project saved in a .flp file. ValueError if it can't be read."""
    try:
        return parse(Path(path).read_bytes())
    except (ValueError, IndexError, struct.error) as e:
        reason = str(e) if type(e) is ValueError else "it's damaged"
        raise ValueError(f"Can't read {Path(path).name}: {reason}.") from None

def parse(data):
    if data[:4] != b"FLhd":
        raise ValueError("it isn't an FL Studio project")
    header_size, _, _, ppq = struct.unpack_from("<IHHH", data, 4)
    first_event = 8 + header_size + 8
    if len(data) < first_event + struct.unpack_from("<I", data, first_event - 4)[0]:
        raise ValueError("it isn't complete (FL may still be saving it)")
    project = Project(ppq)
    pattern = channel = plugin = arrangement = marker = None
    channel_types = {}
    for event, value in events(data, first_event):
        if event == VERSION:
            version = value.decode("ascii", "replace").rstrip("\0")
            if int(version.split(".")[0]) < 20:
                raise ValueError(f"it was saved by FL Studio {version}; this tool reads FL Studio 20 and newer")
        elif event == REGISTERED and value == 0:
            raise ValueError("FL Studio's trial version saved it, which scrambles the file")
        elif event == NEW_PATTERN:
            pattern = value
        elif event == PATTERN_NAME:
            project.patterns[pattern] = text(value)
        elif event == NOTES:
            project.notes[pattern] = value
        elif event == NEW_CHANNEL:
            channel = value
            project.channels[channel] = ""
        elif event == NEW_ARRANGEMENT:
            arrangement = Arrangement()
            project.arrangements.append(arrangement)
            track = 0
        elif event == CURRENT_ARRANGEMENT:
            project.current = value
        elif arrangement is None:
            if event == BEATS_PER_BAR:
                project.beats = value
            elif event == BEAT_UNIT:
                project.unit = value
            elif event == CHANNEL_TYPE:
                channel_types[channel] = value
            elif event == CHANNEL_NAME:
                project.channels[channel] = text(value)
            elif event == SAMPLE and not project.channels[channel]:  # FL shows the file's name then
                project.channels[channel] = PureWindowsPath(text(value)).stem
            elif event == PLUGIN:
                plugin = text(value)
            elif event == PLUGIN_DATA and plugin == WRAPPER and not project.channels[channel]:  # and the plugin's
                project.channels[channel] = wrapped_plugin(value)
        elif event == ARRANGEMENT_NAME:
            arrangement.name = text(value)
        elif event == CLIPS:
            arrangement.clips = read_clips(value, ppq, channel_types)
        elif event == TRACK:
            track = struct.unpack_from("<I", value)[0]
            if not value[12]:  # its switch is off
                arrangement.muted_tracks.add(track)
        elif event == TRACK_NAME:
            arrangement.track_names[track] = text(value)
        elif event == MARKER:
            marker = Marker(value & 0xFFFFFF, value >> 24 == SIGNATURE_MARKER)
            arrangement.markers.append(marker)
        elif event == MARKER_BEATS:
            marker.beats = value
        elif event == MARKER_UNIT:
            marker.unit = value
        elif event == MARKER_NAME:
            marker.name = text(value)
    return project
