# mcp_handlers.py - request handlers for the flstudio MCP server
#
# Imported by device_test.py (the Test Controller script). Kept in a separate
# file so the server can reload it with the "reload_handlers" request (its
# reload_server tool does this) without reopening FL Studio's MIDI Settings.
# Each REQUEST_HANDLERS entry takes the request's args as keyword arguments and
# returns JSON-serializable data.

import bisect
import builtins
import importlib
import math
import os
import re
import sys
import time

import channels
import device
import general
import midi
import mixer
import patterns
import playlist
import plugins
import transport
import ui

# device_test.py.py runs as __main__; its print() also forwards each line to the
# MCP server (get_fl_log), so prints here and in keybinds.py use it too
print = getattr(sys.modules.get("__main__"), "print", builtins.print)

class ForwardedStderr:
    """sys.stderr that also sends each line to the MCP server's log, so the tracebacks
    FL prints for this script's errors reach get_fl_log too"""

    def __init__(self, stream):
        self.wrapped_stream = stream
        self.pending = ""

    def write(self, text):
        if self.wrapped_stream is not None:
            self.wrapped_stream.write(text)
        self.pending += text
        *lines, self.pending = self.pending.split("\n")
        for line in lines:
            if line.strip():
                try:
                    if device.isAssigned():
                        sys.modules["__main__"].send_sysex(SYSEX_LOG, line)
                except Exception:
                    pass  # never raise from stderr
        return len(text)

    def flush(self):
        if self.wrapped_stream is not None:
            self.wrapped_stream.flush()

SYSEX_LOG = 0x01  # as in device_test.py.py
# Replace any wrapper from before a reload, so its code is current
sys.stderr = ForwardedStderr(getattr(sys.stderr, "wrapped_stream", sys.stderr))

# Channel type constants (midi.CT_Sampler, CT_GenPlug, ...) -> readable names
CHANNEL_TYPES = {getattr(midi, n): n[3:] for n in dir(midi) if n.startswith("CT_")}

def finite(value, digits):
    """Round a float for JSON; -inf (e.g. silent volume in dB) becomes None"""
    return round(value, digits) if math.isfinite(value) else None

def used_patterns():
    """Pattern numbers (1-based) that have been changed from the empty default"""
    return [p for p in range(1, patterns.patternMax() + 1) if not patterns.isPatternDefault(p)]

def match_names(query, names):
    """Positions of the names matching query (case-insensitive): the exact matches, else
    the names starting with it, so a short start like "elec" finds "Electric"."""
    query = str(query).strip().lower()
    exact = [i for i, n in enumerate(names) if n.lower() == query]
    return exact or ([i for i, n in enumerate(names) if n.lower().startswith(query)] if query else [])

def no_match(kind, query, names, matches):
    """Error for a name that matched nothing or more than one thing (lists capped at 10)"""
    if matches:
        return ValueError(f"{query!r} matches several {kind}s: {[names[i] for i in matches][:10]}")
    return ValueError(f"No {kind} named {query!r}. {kind.capitalize()}s: {names[:10]}"
                      + (f" (+{len(names) - 10} more)" if len(names) > 10 else ""))

def find_patterns(pattern):
    """Pattern numbers matching a pattern number, or a name or its start (case-insensitive);
    without one, the active pattern. Several patterns may share a name, but a start must not
    fit different names."""
    if pattern in (None, ""):
        return [patterns.patternNumber()]
    used = used_patterns()
    if isinstance(pattern, int) or str(pattern).strip().isdigit():
        number = int(pattern)
        if number not in used:
            raise ValueError(f"Pattern {number} doesn't exist or is empty")
        return [number]
    names = [patterns.getPatternName(p) for p in used]
    matches = match_names(pattern, names)
    if not matches or len({names[i].lower() for i in matches}) > 1:
        raise no_match("pattern", pattern, names, matches)
    return [used[i] for i in matches]

def find_pattern(pattern):
    """The one pattern that fits, as find_patterns; an int is taken as it is (one the server puts
    back can be empty)"""
    if isinstance(pattern, int):
        return pattern
    found = find_patterns(pattern)
    if len(found) > 1:
        raise ValueError(f"Patterns {found} are all named {pattern!r}: use a number")
    return found[0]

def find_channel(name):
    """Global channel index for a channel name or its start (case-insensitive), or a global
    index (an int, or a string of digits that isn't also a channel's name)"""
    names = [channels.getChannelName(c, True) for c in range(channels.channelCount(True))]
    if not isinstance(name, int):
        query = str(name).strip()
        matches = match_names(query, names)
        exact = bool(matches) and names[matches[0]].lower() == query.lower()
        if exact or (len(matches) == 1 and not query.isdigit()):
            return matches[0]  # with duplicate names, the first
        if not query.isdigit():
            raise no_match("channel", name, names, matches)
    index = int(name)
    if not 0 <= index < len(names):
        raise ValueError(f"Channel index {index} doesn't exist (0-{len(names) - 1})")
    return index

def channel_data(c, fields, step_count):
    """Data for one channel (global index); steps are read from the active pattern"""
    data = {"index": c, "name": channels.getChannelName(c, True)}
    if "info" in fields:
        data["type"] = CHANNEL_TYPES.get(channels.getChannelType(c, True), channels.getChannelType(c, True))
        data["plugin"] = plugins.getPluginName(c, -1, False, True) if plugins.isValid(c, -1, True) else None
        data["mixer_track"] = channels.getTargetFxTrack(c, True)
    if "mixer" in fields:
        data["volume"] = finite(channels.getChannelVolume(c, False, True), 3)
        data["volume_db"] = finite(channels.getChannelVolume(c, True, True), 1)
        data["pan"] = finite(channels.getChannelPan(c, True), 3)
        data["pitch_cents"] = channels.getChannelPitch(c, 1, True)
        data["muted"] = bool(channels.isChannelMuted(c, True))
        data["solo"] = bool(channels.isChannelSolo(c, True))
    if "steps" in fields:
        data["steps_on"] = [s for s in range(step_count) if channels.getGridBit(c, s, True)]
    if "color" in fields:
        data["color"] = rgb(channels.getChannelColor(c, True))
    return data

STEPS_PER_BEAT = 4  # FL's default 16th-note steps

def pattern_steps(p):
    """Pattern length in 16th-note steps. getPatternLength counts steps, not beats as
    documented: a pattern it reports as 32 loops after 8 beats (measured live)."""
    return int(patterns.getPatternLength(p))

def pattern_beats(p):
    return pattern_steps(p) / STEPS_PER_BEAT

def read_pattern(p, channel_indexes, fields):
    """Read one pattern. Steps need it to be the active pattern, so jump to it and back (a jump
    can select another channel)."""
    step_count = pattern_steps(p)
    original, selected = patterns.patternNumber(), channels.selectedChannel(True, 0, True)
    if "steps" in fields and p != original:
        patterns.jumpToPattern(p)
    try:
        # No fields (the pattern's color alone): no channels either
        chans = [channel_data(c, fields, step_count) for c in channel_indexes] if fields else []
    finally:
        if patterns.patternNumber() != original:
            req_restore_selection(original, selected)
    if set(fields) == {"steps"} and len(chans) > 1:
        chans = [ch for ch in chans if ch["steps_on"]]  # only steps asked for: skip channels without any
    return {"pattern": p, "name": patterns.getPatternName(p), "length_beats": pattern_beats(p),
            "color": rgb(patterns.getPatternColor(p)), "channels": chans}

def req_get_pattern_names():
    return [{"pattern": p, "name": patterns.getPatternName(p), "length_beats": pattern_beats(p)}
            for p in used_patterns()]

def req_get_channel_names():
    return [{"index": c, "name": channels.getChannelName(c, True),
             "plugin": plugins.getPluginName(c, -1, False, True) if plugins.isValid(c, -1, True) else None}
            for c in range(channels.channelCount(True))]

def req_get_pattern(pattern, channel=None, fields=("info", "mixer", "steps")):
    channel_indexes = [find_channel(channel)] if channel else list(range(channels.channelCount(True)))
    return [read_pattern(p, channel_indexes, set(fields)) for p in find_patterns(pattern)]

def req_get_channel(channel, fields=("info", "mixer")):
    """One channel's settings (no pattern needed: steps aren't included)"""
    return channel_data(find_channel(channel), set(fields) - {"steps"}, 0)

def req_get_all_patterns(fields=("info", "mixer", "steps")):
    channel_indexes = list(range(channels.channelCount(True)))
    return [read_pattern(p, channel_indexes, set(fields)) for p in used_patterns()]

def req_get_plugin_params(channel=None, name_filter="", limit=200, track=None, slot=None):
    plugin = plugin_target(channel, track, slot)
    count = plugins.getParamCount(*plugin)
    params = []
    for i in range(min(count, 4096)):  # VST indexes 4096+ are MIDI CC/aftertouch mappings, not settings
        name = plugins.getParamName(i, *plugin)
        if not name or name_filter.lower() not in name.lower():
            continue
        params.append(param_state(i, plugin))
        if len(params) >= limit:
            break
    return {"plugin": plugins.getPluginName(plugin[0], plugin[1], False, plugin[2]),
            "param_count": count, "returned": len(params), "params": params}

def req_step_notes(channel):
    """What a channel's piano roll must hold in the active pattern: the pattern's length in
    steps, and for each step where notes start (muted ones don't count) [step, MIDI number
    of a note sounding there]"""
    step_count = pattern_steps(patterns.patternNumber())
    return {"steps": step_count, "notes": [[s, channels.getCurrentStepParam(channel, s, midi.pPitch, True)]
                                           for s in range(step_count) if channels.getGridBit(channel, s, True)]}

def req_prepare_piano_roll(channel, pattern=None):
    """
    Select the pattern and channel whose notes the server is about to export.
    The piano roll itself is opened later by piano_roll_step, once FL Studio is
    in front. Returns what the channel's piano roll must hold (ExportNotes checks it)
    and the selection to restore afterwards.
    """
    c = find_channel(channel)
    p = find_patterns(pattern)[0]
    restore = {"pattern": patterns.patternNumber(), "channel": channels.selectedChannel(False, 0, True)}
    if p != patterns.patternNumber():
        patterns.jumpToPattern(p)
    channels.selectOneChannel(c, True)
    return {"pattern": p, "pattern_name": patterns.getPatternName(p), "channel": c,
            "channel_name": channels.getChannelName(c, True), "expect": req_step_notes(c),
            "restore": restore}

def req_piano_roll_step(action, channel=None):
    """
    One step of opening a channel's piano roll, driven by the server once FL Studio
    is in front. FL applies window changes only after a request returns, so the
    server sends each step separately and checks the state in between.
      "hide"  - close the piano roll
      "open"  - open it on the channel (closes it instead if it's open on that channel)
      "focus" - make it FL's focused window
      "state" - change nothing
    Returns whether it's open and the focused window caption (FL's piano roll
    caption is just "Piano roll -", without the channel name).
    """
    if action == "hide":
        ui.hideWindow(midi.widPianoRoll)
    elif action == "open":
        ui.openEventEditor(channels.getRecEventId(channel, True) + midi.REC_Chan_PianoRoll, midi.EE_PR)
    elif action == "focus":
        ui.setFocused(midi.widPianoRoll)
    elif action != "state":
        raise ValueError(f"Unknown piano roll step {action!r}")
    return {"visible": bool(ui.getVisible(midi.widPianoRoll)), "caption": ui.getFocusedFormCaption()}

def req_restore_selection(pattern, channel):
    """Put back the pattern and selected channel that were active before prepare_piano_roll"""
    if pattern != patterns.patternNumber():
        patterns.jumpToPattern(pattern)
    if channel >= 0:
        channels.selectOneChannel(channel, True)
    return True

def slot_count(t):
    """How many effect slots a mixer track has: 10 before FL 2026, whose tracks can differ (API v46)"""
    return mixer.getSlotCount(t) if hasattr(mixer, "getSlotCount") else 10

def last_mixer_track():
    """Index of the last insert track. TN_LastIns says 500 in a project with 18 inserts;
    trackCount() (20 there) counts Master and, last, FL's hidden 'current' track, which has an
    insert's name but no strip."""
    return min(mixer.getTrackInfo(getattr(midi, "TN_LastIns", 2)), mixer.trackCount() - 2)

def req_mixer_names():
    """The mixer tracks' names, Master first"""
    return [mixer.getTrackName(t) for t in range(last_mixer_track() + 1)]

def find_mixer_track(track):
    """Mixer track index from a number (0 = Master) or a name or its start (case-insensitive)"""
    last = last_mixer_track()
    if isinstance(track, int) or str(track).strip().isdigit():
        number = int(track)
        if not 0 <= number <= last:
            raise ValueError(f"Mixer track {number} doesn't exist (0-{last})")
        return number
    names = req_mixer_names()
    matches = match_names(track, names)
    if len(matches) == 1 or (matches and names[matches[0]].lower() == str(track).strip().lower()):
        return matches[0]
    raise no_match("mixer track", track, names, matches)

WINDOWS = {"mixer": midi.widMixer, "channel_rack": midi.widChannelRack,
           "playlist": midi.widPlaylist, "piano_roll": midi.widPianoRoll, "browser": midi.widBrowser}

def req_select(channel=None, mixer_track=None, focus=None):
    """Select one channel and/or a mixer track, and show and focus a window (WINDOWS key);
    returns the previous selection, to put back with another select"""
    previous = {"channel": channels.selectedChannel(False, False, True), "mixer_track": mixer.trackNumber()}
    if focus is not None:
        ui.showWindow(WINDOWS[focus])
        ui.setFocused(WINDOWS[focus])
    if channel is not None:
        channels.selectOneChannel(find_channel(channel), True)
        if focus == "channel_rack":
            ui.scrollWindow(midi.widChannelRack, find_channel(channel))
    if mixer_track is not None:
        mixer.setTrackNumber(find_mixer_track(mixer_track), getattr(midi, "curfxScrollToMakeVisible", 1))
    return previous

def req_rack_group(show=None):
    """The channel rack's filter group (no API sets it): its channels' names (channelCount() and
    getChannelName() without the global flag count in the group), how many channels there are in
    all, whether the rack shows; show True/False shows or hides the rack first"""
    if show is not None:
        (ui.showWindow if show else ui.hideWindow)(midi.widChannelRack)
    return {"names": [channels.getChannelName(c) for c in range(channels.channelCount())],
            "all": channels.channelCount(True), "visible": bool(ui.getVisible(midi.widChannelRack))}

def instrument_clues(c, track_names):
    name = channels.getChannelName(c, True)
    track = channels.getTargetFxTrack(c, True)
    return {"index": c, "name": name, "mixer_track": track, "mixer_name": mixer.getTrackName(track),
            "playlist_tracks": [t for t, n in enumerate(track_names, 1) if n == name]}

def req_instrument_link(channel=None):
    """A channel's instrument-track clues (every channel's without one): FL names a playlist
    track and the channel's mixer track after the channel when it links them, and gives both
    their default names back when it unlinks them (no API tells)"""
    track_names = [playlist.getTrackName(t) for t in range(1, playlist.trackCount() + 1)]
    names = [channels.getChannelName(c, True) for c in range(channels.channelCount(True))]
    if channel is None:
        return [instrument_clues(c, track_names) for c in range(len(names))]
    c = find_channel(channel)
    return dict(instrument_clues(c, track_names), same_name=names.count(names[c]))

def req_free_mixer_track():
    """The first insert with no channels routed to it, no effects, its default name and no
    other insert sending to it; None if there's none"""
    last = last_mixer_track()
    used = {channels.getTargetFxTrack(c, True) for c in range(channels.channelCount(True))}
    for t in range(1, last + 1):
        if (t not in used and mixer.getTrackName(t) == f"Insert {t}"
                and not any(plugins.isValid(t, s) for s in range(slot_count(t)))
                and not any(mixer.getRouteSendActive(s, t) for s in range(1, last + 1) if s != t)):
            return t
    return None

def req_active_effect(track=None, slot=None):
    """The mixer effect whose window has focus ([track, slot], its name) or None, and the
    focused FL window's caption; track and slot focus that slot's effect window first (opening
    it). While another window has focus this says None, though effect windows may be open."""
    if track is not None:
        mixer.focusEditor(find_mixer_track(track), slot)
    active = mixer.getActiveEffectIndex()
    return {"active": active, "name": plugins.getPluginName(*active, True) if active is not None else None,
            "focused": ui.getFocusedFormCaption()}

def effect_caption(t, name):
    """The window caption of an effect named name on mixer track t, as Windows lists it: the
    name, then "(<mixer track name>)", with an invisible marker character after each (an
    instrument's window with the same name and mixer track has the same caption)"""
    return f"{name}\ue5a0 ({mixer.getTrackName(t)})\ue5ff"

CAPTION_TAG = re.compile(" ?\ue5a0[^\ue5a0\ue5ff]*\ue5ff(?=\ue5a0)")  # e.g. "TRIAL VERSION", before the track's name

def req_effect_windows(captions):
    """[track, slot, caption] of the mixer effects whose window caption (effect_caption) is one
    of these (FL's open plugin windows)"""
    shown = {CAPTION_TAG.sub("", caption): caption for caption in captions}
    found = []
    for t in range(last_mixer_track() + 1):
        for s in range(slot_count(t)):
            if plugins.isValid(t, s):
                caption = effect_caption(t, plugins.getPluginName(t, s, True))
                if caption in shown:
                    found.append([t, s, shown[caption]])
    return found

def req_effect_caption(track, slot=None, name=None):
    """The window caption (effect_caption) of the effect in a mixer track's slot, or of one
    named name there"""
    t = find_mixer_track(track)
    return effect_caption(t, plugins.getPluginName(t, int(slot), True) if name is None else name)

def req_sends_into(track):
    """[track, name] of the mixer tracks with an active send into a mixer track, in track order"""
    t = find_mixer_track(track)
    return [[s, mixer.getTrackName(s)] for s in range(last_mixer_track() + 1)
            if s != t and mixer.getRouteSendActive(s, t)]

def req_mixer_view(src=None, dst=None, hide=False):
    """Show and focus the mixer, scrolled so mixer track dst's strip shows, with src the current
    track (selected without scrolling to it: its send switches show on the other strips). Returns
    whether the mixer showed before and the names the server finds strips by: src's, dst's and its
    neighbours' (None for a strip without a send switch: Master, past the last insert, src), and
    shared: how many mixer tracks have dst's name. hide: only hide the mixer."""
    if hide:
        ui.hideWindow(midi.widMixer)
        return None
    s, d = find_mixer_track(src), find_mixer_track(dst)
    visible = bool(ui.getVisible(midi.widMixer))
    ui.showWindow(midi.widMixer)
    ui.setFocused(midi.widMixer)
    mixer.setTrackNumber(d, getattr(midi, "curfxScrollToMakeVisible", 1))
    mixer.setTrackNumber(s, 0)
    last = last_mixer_track()
    name = lambda t: mixer.getTrackName(t) if 1 <= t <= last and t != s else None
    shared = sum(mixer.getTrackName(t) == mixer.getTrackName(d) for t in range(last + 1))
    return {"visible": visible, "src": mixer.getTrackName(s), "dst": mixer.getTrackName(d),
            "left": name(d - 1), "right": name(d + 1), "shared": shared}

def req_channels_on(track):
    """Indices of the channels routed to a mixer track"""
    t = find_mixer_track(track)
    return [c for c in range(channels.channelCount(True)) if channels.getTargetFxTrack(c, True) == t]

UI_KEYS = {"down": ui.down, "up": ui.up, "right": ui.right, "left": ui.left, "enter": ui.enter,
           "escape": ui.escape}

def req_ui(keys=(), close_menu=False, tool=None, node=None, hint=None):
    """FL's keyboard API, in this order: keys (UI_KEYS names, each one key press to the open popup
    menu or the focused window), close_menu (closes the open popup menu), tool (the playlist's
    tool, midi.EETool_*), node (expands (1) or collapses (0) the browser's selected folder), hint
    (the hint bar's text). Returns whether a popup menu is still open."""
    for key in keys:
        UI_KEYS[key]()
    if close_menu and ui.isInPopupMenu():
        ui.closeActivePopupMenu()
    if tool is not None:
        playlist.selectTool(int(tool))
    if node is not None:
        ui.toggleBrowserNode(int(node))
    if hint is not None:
        ui.setHintMsg(hint)
    return bool(ui.isInPopupMenu())

BROWSER_FOLDER = -100  # browser node types up to this are folders (and collections)

def req_browser(move=0, tab=None, collapse=False):
    """Move the browser's selection move items down (negative: up), after switching tab
    ("left"/"right") if given; collapse: going down, close each folder before leaving it, so
    the walk passes folders, not what's in them. Returns the tab's name (with tab) and
    [caption, file type] after each step, or of the current item. Folders open and files load
    through request ui (node=1, keys=["enter"]), not ui.selectBrowserMenuItem, whose menu
    blocks this script until it closes."""
    result = {}
    if tab:
        result["tab"] = ui.navigateBrowserTabs(midi.FPT_Left if tab == "left" else midi.FPT_Right)
    items = []
    for _ in range(abs(move)):
        if collapse and move > 0 and ui.getFocusedNodeFileType() <= BROWSER_FOLDER:
            ui.toggleBrowserNode(0)
        ui.navigateBrowser(midi.FPT_Down if move > 0 else midi.FPT_Up, False)
        items.append([ui.getFocusedNodeCaption(), ui.getFocusedNodeFileType()])
    result["items"] = items or [[ui.getFocusedNodeCaption(), ui.getFocusedNodeFileType()]]
    result["focused"] = ui.getFocusedFormCaption()  # keys go to this window
    return result

def req_get_mixer_track(track):
    t = find_mixer_track(track)
    effects = []
    for s in range(slot_count(t)):
        if plugins.isValid(t, s):
            effect = {"slot": s, "plugin": plugins.getPluginName(t, s), "on": bool(slot_switch(t, s))}
            if plugins.getPluginName(t, s, True) != effect["plugin"]:
                effect["name"] = plugins.getPluginName(t, s, True)  # renamed by the user
            effects.append(effect)
    return {
        "index": t,
        "name": mixer.getTrackName(t),
        "volume": finite(mixer.getTrackVolume(t), 3),
        "volume_db": finite(mixer.getTrackVolume(t, 1), 1),
        "pan": finite(mixer.getTrackPan(t), 3),
        "stereo_separation": finite(mixer.getTrackStereoSep(t), 3),
        "muted": bool(mixer.isTrackMuted(t)),
        "solo": bool(mixer.isTrackSolo(t)),
        "armed": bool(mixer.isTrackArmed(t)),
        "effects_enabled": bool(mixer.isTrackSlotsEnabled(t)),
        "slots": slot_count(t),
        "effects": effects,
        "sends_to": [{"track": d, "name": mixer.getTrackName(d), "level": finite(mixer.getRouteToLevel(t, d), 3)}
                     for d in range(last_mixer_track() + 1) if d != t and mixer.getRouteSendActive(t, d)],
        "channels": [channels.getChannelName(c, True) for c in range(channels.channelCount(True))
                     if channels.getTargetFxTrack(c, True) == t],
    }

# --- Changing the project ------------------------------------------------------
# Setters take only what to change (None leaves a value alone) and return the
# object's values as FL now has them; the server keeps the ones that were set.
# Colors are 0xRRGGBB (FL's utils.ColorToRGB); volumes are FL's 0-1 faders.

def rgb(color):
    return color & 0xFFFFFF  # FL may report an alpha byte too

def set_db(set_volume, get_db, db):
    """Set a fader to read db dB. FL's fader curve isn't documented, so bisect it (it has 12,800 steps)."""
    low, high = 0.0, 1.0
    for _ in range(16):
        middle = (low + high) / 2
        set_volume(middle)
        if get_db() < db:
            low = middle
        else:
            high = middle
    set_volume(high)

def set_in_mixer(put, get, value, near=5e-5):
    """put(value) and wait until get() tells it: FL 2026 changes the mixer's volume, pan, separation and mix
    levels with its next audio buffer (~10 ms), FL 2025 at once. near: how far off FL's rounding can put it"""
    put(value)
    for _ in range(100):
        if abs(get() - value) < near:
            return
        time.sleep(0.003)
    if abs(get() - value) > 0.02:
        raise RuntimeError("FL didn't change the mixer's control (is its audio device on?)")

if "solo_mutes" not in globals():  # (kept when the server reloads this file)
    solo_mutes = {}  # module -> (the track or channel a request soloed, what was muted before)

def switch_solo(module, kind, i, on, every, *all_groups):
    """Solo track or channel i of an FL module, or end its solo; every: the indexes there are. FL then unmutes all
    of them, so what was muted before the solo is muted again."""
    def call(verb, index, *args):
        return getattr(module, verb.format(kind))(index, *args, *all_groups)

    def muted():
        return [other for other in every if call("is{}Muted", other)]

    def settle():
        """The mixer mutes with its next audio buffers, and a solo meanwhile mixes them up: wait until nothing
        has changed for 50 ms"""
        now, since = muted(), time.perf_counter()
        end = since + 0.3
        while module is mixer and time.perf_counter() < min(since + 0.05, end):
            time.sleep(0.003)
            if muted() != now:
                now, since = muted(), time.perf_counter()
    soloed = [other for other in every if call("is{}Solo", other)]
    if on == (i in soloed):
        return
    first, before = solo_mutes.pop(module.__name__, (None, []))
    if on:  # from one solo to the next, the mutes from before the first one stay
        if first not in soloed:
            before = [] if soloed else muted()
        solo_mutes[module.__name__] = i, before
    call("solo{}", i, int(on))
    settle()
    if not on and first == i:
        for other in before:
            call("mute{}", other, 1)
        settle()

def req_set_channel(channel, name=None, color=None, volume=None, db=None, pan=None, muted=None, solo=None,
                    mixer_track=None):
    c = find_channel(channel)
    if name is not None:
        channels.setChannelName(c, name, True)
    if color is not None:
        channels.setChannelColor(c, color, True)
    if db is not None:
        set_db(lambda v: channels.setChannelVolume(c, v, midi.PIM_None, True),
               lambda: channels.getChannelVolume(c, 1, True), db)
    elif volume is not None:
        channels.setChannelVolume(c, volume, midi.PIM_None, True)
    if pan is not None:
        channels.setChannelPan(c, pan, midi.PIM_None, True)
    if muted is not None:
        channels.muteChannel(c, int(muted), True)
    if solo is not None:
        switch_solo(channels, "Channel", c, solo, range(channels.channelCount(True)), True)
    if mixer_track is not None:
        channels.setTargetFxTrack(c, find_mixer_track(mixer_track), True)
    return dict(channel_data(c, ("info", "mixer"), 0), color=rgb(channels.getChannelColor(c, True)))

def effect_slot(t, slot):
    slot = int(slot)
    if not (0 <= slot < slot_count(t) and plugins.isValid(t, slot)):
        raise ValueError(f"Mixer track {t} has no effect in slot {slot}")
    return slot

def slot_switch(t, slot, value=None):
    """A mixer effect slot's on switch (REC_Plug_Mute event, despite the name 1 = on); value
    sets it. Returns the switch's value."""
    event = mixer.getTrackPluginId(t, slot) + midi.REC_Plug_Mute
    if value is not None:
        general.processRECEvent(event, value, midi.REC_UpdateValue | midi.REC_UpdateControl)
    return general.processRECEvent(event, 0, midi.REC_GetValue)

def mixer_controls(t):
    """(get, set) of mixer track t's volume (0-1), pan and stereo separation (-1 to 1); set waits for FL"""
    def control(getter, setter, *near):
        get = lambda: getter(t)
        return get, lambda value: set_in_mixer(lambda v: setter(t, v, midi.PIM_None), get, value, *near)
    return (control(mixer.getTrackVolume, mixer.setTrackVolume), control(mixer.getTrackPan, mixer.setTrackPan, 1e-4),
            control(mixer.getTrackStereoSep, mixer.setTrackStereoSep, 0.01))  # (its steps are 1/64)

def mix_level(t, slot):
    """(get, set) of the mix level (0-1) of the effect in a slot of mixer track t; set waits for FL"""
    get = lambda: mixer.getPluginMixLevel(t, slot)
    return get, lambda value: set_in_mixer(lambda v: mixer.setPluginMixLevel(t, slot, v, midi.PIM_None), get, value)

def req_set_mixer_track(track, name=None, color=None, volume=None, db=None, pan=None, sep=None, muted=None,
                        solo=None, armed=None, fx_on=None, sends=None, slot_mix=None, slot_on=None):
    t = find_mixer_track(track)
    if name is not None:
        mixer.setTrackName(t, name)
    if color is not None:
        mixer.setTrackColor(t, color)
    fader, pan_knob, sep_knob = mixer_controls(t)
    if db is not None:
        set_db(fader[1], lambda: mixer.getTrackVolume(t, 1), db)
    elif volume is not None:
        fader[1](min(max(volume, 0), 1))
    if pan is not None:
        pan_knob[1](min(max(pan, -1), 1))
    if sep is not None:
        sep_knob[1](min(max(sep, -1), 1))
    if muted is not None:
        mixer.muteTrack(t, int(muted))
    if solo is not None:
        switch_solo(mixer, "Track", t, solo, range(last_mixer_track() + 1))
    if armed is not None and bool(mixer.isTrackArmed(t)) != armed:
        mixer.armTrack(t)
    if fx_on is not None:
        mixer.enableTrackSlots(t, int(fx_on))
    for dest, level in (sends or {}).items():
        # level: a 0-1 send level, True (route at the current level) or False (unroute)
        d = find_mixer_track(dest)
        mixer.setRouteTo(t, d, int(level is not False))
        if not isinstance(level, bool):
            mixer.setRouteToLevel(t, d, float(level))
    if sends:
        mixer.afterRoutingChanged()
    for slot, level in (slot_mix or {}).items():
        mix_level(t, effect_slot(t, slot))[1](min(max(float(level), 0), 1))
    for slot, on in (slot_on or {}).items():
        slot_switch(t, effect_slot(t, slot), int(on))
    data = req_get_mixer_track(t)
    data["color"] = rgb(mixer.getTrackColor(t))
    data["slot_mix"] = {e["slot"]: finite(mixer.getPluginMixLevel(t, e["slot"]), 3) for e in data["effects"]}
    data["slot_on"] = {e["slot"]: e["on"] for e in data["effects"]}
    return data

def plugin_target(channel=None, track=None, slot=None):
    """(index, slot, useGlobalIndex) of a channel's plugin, or of the effect in a mixer track's slot"""
    if channel is not None:
        c = find_channel(channel)
        if not plugins.isValid(c, -1, True):
            raise ValueError(f"Channel {channel!r} has no plugin (it may be an audio sample)")
        return c, -1, True
    if track is None or slot is None:
        raise ValueError("Give a channel, or a mixer track and slot")
    t = find_mixer_track(track)
    return t, effect_slot(t, slot), False

def find_param(param, plugin):
    """Parameter index from an index, or a name or its start (case-insensitive)"""
    count = min(plugins.getParamCount(*plugin), 4096)  # 4096+ are MIDI CC mappings
    if isinstance(param, int) or str(param).strip().isdigit():
        if not 0 <= int(param) < count:
            raise ValueError(f"Parameter {param} doesn't exist (0-{count - 1})")
        return int(param)
    names = [plugins.getParamName(i, *plugin) for i in range(count)]
    matches = match_names(param, names)
    if len(matches) == 1 or (matches and names[matches[0]].lower() == str(param).strip().lower()):
        return matches[0]  # with duplicate names, the first
    raise no_match("parameter", param, [n for n in names if n], matches)

def param_state(p, plugin, exact=False):
    """exact: the value unrounded (to put a parameter back as it was)"""
    value = plugins.getParamValue(p, *plugin)
    return {"index": p, "name": plugins.getParamName(p, *plugin),
            "value": value if exact else finite(value, 4),
            "display": plugins.getParamValueString(p, *plugin).strip() or None}

def req_set_param(param, value, channel=None, track=None, slot=None):
    """Set a plugin parameter to a 0-1 value"""
    plugin = plugin_target(channel, track, slot)
    p = find_param(param, plugin)
    plugins.setParamValue(float(value), p, plugin[0], plugin[1], midi.PIM_None, plugin[2])
    return param_state(p, plugin)

def req_param_state(param, channel=None, track=None, slot=None, exact=False):
    """A plugin parameter's value (exact: unrounded) and text (some plugins, like Vital, update
    the text only a moment after the request that set it)"""
    plugin = plugin_target(channel, track, slot)
    return param_state(find_param(param, plugin), plugin, exact)

def req_probe_param(param, values, channel=None, track=None, slot=None):
    """A parameter's display text at each 0-1 value (to find the value for a text like "-6 dB");
    the parameter is put back afterwards. Plugins that update their text late (Vital) show
    the old text at every value: the server then sets one value per request (set_param)."""
    plugin = plugin_target(channel, track, slot)
    p = find_param(param, plugin)
    original = plugins.getParamValue(p, *plugin)
    texts = []
    try:
        for value in values:
            plugins.setParamValue(float(value), p, plugin[0], plugin[1], midi.PIM_None, plugin[2])
            texts.append(plugins.getParamValueString(p, *plugin).strip())
    finally:
        plugins.setParamValue(original, p, plugin[0], plugin[1], midi.PIM_None, plugin[2])
    return dict(param_state(p, plugin), texts=texts)

def req_preset(steps=0, names=False, channel=None, track=None, slot=None):
    """Move steps presets forward (negative: back). Returns the preset count and the current
    preset's name, which FL updates only after the request returns: read it with steps=0.
    names: also each preset's name (only some plugins name them)."""
    plugin = plugin_target(channel, track, slot)
    for _ in range(abs(steps)):
        (plugins.nextPreset if steps > 0 else plugins.prevPreset)(*plugin)
    preset_name = lambda i: plugins.getName(plugin[0], plugin[1], midi.FPN_Preset, i, plugin[2])
    count = plugins.getPresetCount(*plugin)
    result = {"count": count, "current": preset_name(-1)}
    if names:
        result["names"] = [preset_name(i) for i in range(count)]
    return result

def req_set_pattern(pattern=None, clone=False, name=None, color=None):
    """Change a pattern, a new clone of it (FL puts it after the pattern), or (no pattern) a new
    empty one; a new one becomes the active pattern. (setPatternLength needs API v39.)"""
    if pattern is None:
        patterns.findFirstNextEmptyPat(midi.FFNEP_DontPromptName)
        p = patterns.patternNumber()
    else:
        found = find_patterns(pattern)
        if len(found) > 1:
            raise ValueError(f"Patterns {found} are all named {pattern!r}: use a number")
        p = found[0]
        if clone:
            if patterns.patternNumber() != p:
                patterns.jumpToPattern(p)  # so another active pattern afterwards is the clone
            patterns.clonePattern(p)
            if patterns.patternNumber() == p:
                raise RuntimeError(f"FL didn't switch to a clone of pattern {p}, so no name or color was set. "
                                   "The pattern list shows whether it made one.")
            p = patterns.patternNumber()
    if name is not None:
        patterns.setPatternName(p, name)
    if color is not None:
        patterns.setPatternColor(p, color)
    return {"pattern": p, "name": patterns.getPatternName(p)}

def find_playlist_track(track):
    """Playlist track number (1 = first) from a number, or a name or its start (case-insensitive)"""
    count = playlist.trackCount()
    if isinstance(track, int) or str(track).strip().isdigit():
        if not 1 <= int(track) <= count:
            raise ValueError(f"Playlist track {track} doesn't exist (1-{count})")
        return int(track)
    names = [playlist.getTrackName(t) for t in range(1, count + 1)]
    matches = match_names(track, names)
    if len(matches) == 1 or (matches and names[matches[0]].lower() == str(track).strip().lower()):
        return matches[0] + 1
    raise no_match("playlist track", track, names, matches)

def req_set_playlist_track(track, name=None, color=None, muted=None, solo=None):
    t = find_playlist_track(track)
    if name is not None:
        playlist.setTrackName(t, name)
    if color is not None:
        playlist.setTrackColor(t, color)
    if muted is not None:
        playlist.muteTrack(t, int(muted))
    if solo is not None:
        switch_solo(playlist, "Track", t, solo, range(1, playlist.trackCount() + 1))
    return {"track": t, "name": playlist.getTrackName(t), "color": rgb(playlist.getTrackColor(t)),
            "muted": bool(playlist.isTrackMuted(t)), "solo": bool(playlist.isTrackSolo(t))}

# Automation is recorded the way a MIDI controller records it: with FL recording,
# each value sent as a REC event with REC_Store lands in the active pattern's event
# data (or wherever FL's record settings put it). automation_start starts FL playing
# and recording; the server then calls automation_tick as fast as it can, which sends
# the ramp's value at FL's current song position, and stops FL after the last point.
# Without REC_Init: with it FL also set the control's "Init song with this position" value
# (Tools > Last tweaked), which undoing the recording doesn't remove.
MIXER_EVENTS = {"volume": midi.REC_Mixer_Vol, "pan": midi.REC_Mixer_Pan, "sep": midi.REC_Mixer_SS}
automation = {}

def automation_event(param, channel=None, track=None, slot=None):
    """(REC event id, name) of a plugin parameter, a mixer effect's "mix" level, or (track
    without slot) a mixer track's volume/pan/sep"""
    if track is not None and slot is None:
        if param not in MIXER_EVENTS:
            raise ValueError(f"Without a slot, param is one of {list(MIXER_EVENTS)}")
        return mixer.getTrackPluginId(find_mixer_track(track), 0) + MIXER_EVENTS[param], param
    plugin = plugin_target(channel, track, slot)
    if channel is None and param == "mix":
        return mixer.getTrackPluginId(plugin[0], plugin[1]) + midi.REC_Plug_MixLevel, "mix"
    p = find_param(param, plugin)
    base = (channels.getRecEventId(plugin[0], True) + midi.REC_Chan_Plugin_First if channel is not None
            else mixer.getTrackPluginId(plugin[0], plugin[1]) + midi.REC_Plug_Plugin_First)
    return base + p, plugins.getParamName(p, *plugin)

def send_value(event, value, flags):
    general.processRECEvent(event, int(round(min(max(value, 0.0), 1.0) * midi.FromMIDI_Max)),
                            flags | midi.REC_FromMIDI)

def ramp_value(points, tick):
    """Linear ramp through points [(tick, value)], held before the first and after the last"""
    tick = max(tick, points[0][0])
    for (t0, v0), (t1, v1) in zip(points, points[1:]):
        if tick <= t1:
            return v0 if t1 == t0 else v0 + (v1 - v0) * (tick - t0) / (t1 - t0)
    return points[-1][1]

def req_automation_start(param, points, channel=None, track=None, slot=None):
    if transport.isPlaying():
        raise ValueError("FL Studio is playing: stop it first")
    armed = [t for t in range(last_mixer_track() + 1) if mixer.isTrackArmed(t)]
    if armed:
        raise ValueError(f"Mixer tracks {armed} are armed for recording audio: disarm them first")
    event, name = automation_event(param, channel, track, slot)
    ppq = general.getRecPPQ()
    ticks = sorted((float(beat) * ppq, float(value)) for beat, value in points)
    song = transport.getLoopMode() == 1
    if not song and ticks[-1][0] > pattern_beats(patterns.patternNumber()) * ppq:
        raise ValueError(f"The last point is past the end of the pattern ({pattern_beats(patterns.patternNumber()):g} beats), "
                         "where FL would loop: use a longer pattern or song mode")
    song_ticks = transport.getSongLength(SONGLENGTH_ABSTICKS)
    if song and ticks[-1][0] > song_ticks:
        raise ValueError(f"The last point is past the end of the song ({song_ticks / ppq:g} beats; "
                         "an empty playlist doesn't play): place clips first or use pattern mode")
    send_value(event, ticks[0][1], midi.REC_UpdateValue | midi.REC_UpdateControl)
    automation.clear()
    automation.update(event=event, points=ticks, last=ticks[0][0])
    transport.setSongPos(int(ticks[0][0]), SONGLENGTH_ABSTICKS)
    if not transport.isRecording():
        transport.record()
    transport.start()
    return {"param": name, "into": "song" if song else f"pattern {patterns.getPatternName(patterns.patternNumber())!r}"}

def req_automation_tick():
    """Send the ramp's value at the song position; after the last point, stop FL and its recording"""
    if not automation:
        raise ValueError("No automation is being recorded")
    tick = transport.getSongPos(SONGLENGTH_ABSTICKS)
    points = automation["points"]
    # Done after the last point, when FL stopped, or when the position wrapped (pattern loop)
    done = tick >= points[-1][0] or tick < automation["last"] or not transport.isPlaying()
    ppq = general.getRecPPQ()
    early = done and max(tick, automation["last"]) < points[-1][0] - ppq / 2  # stopped, not at the end
    if tick >= points[0][0] or done:
        send_value(automation["event"], ramp_value(points, points[-1][0] if done else tick),
                   midi.REC_MIDIController & ~midi.REC_Init)
    automation["last"] = tick
    if done:
        transport.stop()
        if transport.isRecording():
            transport.record()
        automation.clear()
    return {"beat": round(tick / ppq, 3), "done": done, "early": early}

def req_undo_state():
    """Undo history position: 0 = most recent action, higher = further back;
    hint is FL's "position/length" text"""
    return {"position": general.getUndoHistoryLast(), "hint": general.getUndoLevelHint()}

def req_save_undo(name):
    """Add a named point to FL's undo history (undoing it shows "Undone: name")"""
    general.saveUndo(name, midi.UF_PL)
    return req_undo_state()

def req_undo_move(delta):
    """Move through the undo history: negative undoes, positive redoes (per the API
    docs; the server checks the direction, since FL 21 swapped related functions).
    FL 2026 ignores it while a plugin's window has the focus, so another window has it meanwhile."""
    plugin = next((w for w in (midi.widPluginEffect, midi.widPluginGenerator) if ui.getFocused(w)), None)
    other = next((w for w in WINDOWS.values() if ui.getVisible(w)), None)  # (focusing a hidden window crashes FL)
    if plugin is not None and other is not None:
        ui.setFocused(other)
    general.undoUpDown(delta)
    if plugin is not None and other is not None:
        ui.setFocused(plugin)
    return True

SONGLENGTH_ABSTICKS = getattr(midi, "SONGLENGTH_ABSTICKS", 2)  # setSongPos/getSongLength unit: ticks

def transport_state():
    """What the server checks after a transport change (FL may apply it only after the request returns)"""
    return {"playing": bool(transport.isPlaying()), "recording": bool(transport.isRecording()),
            "mode": "song" if transport.getLoopMode() else "pattern",
            "beat": round(transport.getSongPos(SONGLENGTH_ABSTICKS) / general.getRecPPQ(), 3)}

def req_transport_state():
    return transport_state()

def req_play(mode=None, beat=None):
    """
    Start or resume playback. start() toggles play/pause, so it's only called when
    not already playing. mode ("pattern"/"song") flips FL's PAT/SONG switch first;
    beat jumps there (beats from the pattern or song start), also while playing.
    Refuses while the record button is on, since playing would then record.
    """
    if transport.isRecording():
        raise ValueError("FL Studio's record button is on, so playing would record. "
                         "Turn it off with record(False) first.")
    song = transport.getLoopMode() == 1
    if mode is not None and song != (mode == "song"):
        transport.setLoopMode()
        song = not song
    if beat is not None:
        ppq = general.getRecPPQ()
        length = (transport.getSongLength(SONGLENGTH_ABSTICKS) / ppq if song
                  else pattern_beats(patterns.patternNumber()))
        if beat < 0 or (beat > 0 and beat >= length):
            raise ValueError(f"beat must be 0 to under {length:g} (the {'song' if song else 'pattern'} length)")
        transport.setSongPos(int(round(beat * ppq)), SONGLENGTH_ABSTICKS)
    if not transport.isPlaying():
        transport.start()
    return transport_state()

def req_pause():
    """Pause playback, keeping the position (start() toggles play/pause)"""
    was_playing = bool(transport.isPlaying())
    if was_playing:
        transport.start()
    return dict(transport_state(), was_playing=was_playing)

def req_stop():
    """Stop playback (FL goes back to the start)"""
    transport.stop()
    return transport_state()

def req_record(on):
    """Turn FL's record button on or off (record() toggles it)"""
    if bool(transport.isRecording()) != bool(on):
        transport.record()
    return transport_state()

# --- Keybinds ------------------------------------------------------------------
# keybinds.py (next to this file) maps key combos to actions. The keyboard
# listener (trigger\keyboard_listener.py in the repo) asks for the combos with
# "keybinds", catches them while FL Studio is focused and runs them with
# "run_keybind". Combos FL Studio already uses are switched off and reported in
# FL's Script output (and get_fl_log), so those keys keep working in FL.

def load_module(name):
    """Import, or re-import from disk, a module next to this file; its print() is forwarded"""
    module = importlib.reload(sys.modules[name]) if name in sys.modules else importlib.import_module(name)
    module.print = print
    return module

def keybind_call(action):
    """The function that runs a keybinds.py action; ValueError if it isn't valid"""
    if callable(action):
        return action
    name, args = (action, {}) if isinstance(action, str) else (tuple(action) + ({},))[:2]
    if name not in REQUEST_HANDLERS or not isinstance(args, dict):
        raise ValueError(f"unknown action {action!r}. Use a request name, (name, {{args}}) or "
                         f"a function. Requests: play, pause, stop, record")
    return lambda: REQUEST_HANDLERS[name](**args)

def read_keybinds(keybinds):
    """canonical combo -> (modifier bits, key code, function), and messages about skipped combos"""
    import fl_shortcuts
    binds, notes = {}, []
    for combo, action in getattr(keybinds, "KEYBINDS", {}).items():
        try:
            name, mods, key = fl_shortcuts.parse_combo(combo)
            call = keybind_call(action)
        except (ValueError, TypeError) as e:
            notes.append(f"{combo!r} skipped: {e}")
            continue
        used = fl_shortcuts.in_use(name)
        if used:
            notes.append(f"{name} is off, FL Studio uses it ({used}). Pick another combo.")
        elif name in binds:
            notes.append(f"{name} is listed twice; the first one is used.")
        else:
            binds[name] = (mods, key, call)
    return binds, notes

def req_keybinds():
    """Load keybinds.py from disk; returns its path and the active combos as [combo, modifier bits, key code]"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "keybinds.py")
    load_module("fl_shortcuts")
    try:
        keybinds = load_module("keybinds")
    except Exception as e:
        print(f"keybinds: keybinds.py not loaded ({type(e).__name__}: {e}). Fix it and save again.")
        raise
    binds, notes = read_keybinds(keybinds)
    for note in notes:
        print(f"keybinds: {note}")
    print(f"keybinds: {len(binds)} on" + (f", {len(notes)} skipped (see above)" if notes else ""))
    return {"file": path, "binds": [[name, mods, key] for name, (mods, key, _) in binds.items()]}

def req_run_keybind(combo):
    """Run the keybinds.py action for a combo the listener caught"""
    keybinds = sys.modules.get("keybinds") or load_module("keybinds")
    bind = read_keybinds(keybinds)[0].get(combo)
    if bind is None:
        raise KeyError(f"{combo} isn't an active combo in keybinds.py")
    try:
        bind[2]()
    except Exception as e:
        print(f"keybinds: {combo} failed: {type(e).__name__}: {e}")
        raise

API_MODULES = ("arrangement", "channels", "device", "general", "mixer", "patterns", "playlist", "plugins",
               "transport", "ui")

def req_api_names(module):
    """Function names one FL API module has in this FL version (they vary by version)"""
    if module not in API_MODULES:
        raise ValueError(f"module is one of {API_MODULES}")
    return [n for n in dir(importlib.import_module(module)) if not n.startswith("_")]

def req_save():
    """Save the project over its own file, as Ctrl+S"""
    transport.globalTransport(midi.FPT_Save, 1)

def req_piano_roll_aside(focus=None):
    """Hide the piano roll: FL's time selection functions and its jump to a marker mean the piano roll's
    own selection while it's open and had the focus last, else the playlist's. Returns the number of FL's
    focused window, None if the piano roll wasn't open. With that number, one call shows it again (on
    the selected channel) and a second one, once FL has done that, puts the focus back."""
    if focus is not None:
        if not ui.getVisible(midi.widPianoRoll):
            ui.showWindow(midi.widPianoRoll)
        elif ui.getVisible(focus):  # (focusing a hidden window crashes FL)
            ui.setFocused(focus)
        return None
    if not ui.getVisible(midi.widPianoRoll):
        return None
    focus = next((w for w in WINDOWS.values() if ui.getFocused(w)), midi.widPianoRoll)
    ui.hideWindow(midi.widPianoRoll)
    return focus

def req_song_state():
    """Song-mode facts for the playlist: song length, time selection, performance mode"""
    import arrangement
    ppq = general.getRecPPQ()
    state = {"mode": "song" if transport.getLoopMode() else "pattern", "ppq": ppq,
             "song_length_beats": transport.getSongLength(SONGLENGTH_ABSTICKS) / ppq,
             "selection_beats": [arrangement.selectionStart() / ppq, arrangement.selectionEnd() / ppq],
             "performance_mode": playlist.getPerformanceModeState()}
    return state

def req_time_selection(start=None, end=None):
    """Sets the playlist's time selection in beats (none given: clears it); returns it (see
    req_piano_roll_aside)"""
    import arrangement
    ppq = general.getRecPPQ()
    if start is None:
        arrangement.selectionClear()
    else:
        arrangement.selectionSet(round(start * ppq), round(end * ppq))
    return [arrangement.selectionStart() / ppq, arrangement.selectionEnd() / ppq]

def req_song_view(mode=None, selection=None, pattern=None, tick=None, mixer_track=None):
    """Set what FL's export window takes over: the play mode ("pattern"/"song"), the playlist's time
    selection ([start, end] ticks; [] for none) and the current pattern (its number, or name or its
    start); and what an export can change: the playhead and the current mixer track. Returns them as
    they were, to put back with another call. The piano roll must not be open (req_piano_roll_aside)."""
    import arrangement
    number = None if pattern is None else find_pattern(pattern)
    song = transport.getLoopMode() == 1
    ends = [arrangement.selectionStart(), arrangement.selectionEnd()]
    before = {"mode": "song" if song else "pattern", "selection": ends if 0 <= ends[0] < ends[1] else [],
              "pattern": patterns.patternNumber(), "tick": transport.getSongPos(SONGLENGTH_ABSTICKS),
              "mixer_track": mixer.trackNumber()}
    if mode is not None and song != (mode == "song"):
        transport.setLoopMode()
    if number is not None:
        req_restore_selection(number, channels.selectedChannel(True, 0, True))  # (a jump can select another channel)
    if selection is not None:
        arrangement.selectionClear()  # after an export, FL keeps the playhead inside the selection it exported
    if tick is not None:
        transport.setSongPos(tick, SONGLENGTH_ABSTICKS)
    if selection:
        arrangement.selectionSet(*selection)
    if mixer_track not in (None, before["mixer_track"]):
        mixer.setTrackNumber(mixer_track, getattr(midi, "curfxScrollToMakeVisible", 1))
    return before

def req_export_seconds():
    """About how long what FL would export now is: the pattern, the time selection or the song"""
    if transport.getLoopMode() != 1:
        return pattern_beats(patterns.patternNumber()) * 60 / (mixer.getCurrentTempo() / 1000)
    seconds, ticks = transport.getSongLength(midi.SONGLENGTH_MS) / 1000, transport.getSongLength(SONGLENGTH_ABSTICKS)
    selection = req_song_view()["selection"]
    if selection and ticks:
        seconds *= max(0, min(selection[1], ticks) - selection[0]) / ticks
    return seconds

def req_focus_any(show=None):
    """Focus one of FL's windows that lets FL's own shortcuts through (Ctrl+R: export): the first of
    these that shows, else the channel rack, shown for it. Returns whether that was so; show=False
    hides the rack again."""
    if show is False:
        ui.hideWindow(midi.widChannelRack)
        return False
    shown = next((w for w in (midi.widPlaylist, midi.widMixer, midi.widChannelRack) if ui.getVisible(w)), None)
    if shown is None:
        ui.showWindow(midi.widChannelRack)
    ui.setFocused(midi.widChannelRack if shown is None else shown)
    return shown is None

def req_toggle_markers(changes):
    """For each [tick, name]: FL adds a marker there, or removes the one that is at exactly that tick"""
    import arrangement
    for tick, name in changes:
        arrangement.addAutoTimeMarker(tick, name)
    return len(changes)

def req_markers():
    """[[tick, name as FL shows it], ...] of the song's markers. FL only tells a marker's place by jumping to
    it with the time from it to the next one selected (in song mode; after the last comes the first). The
    piano roll must not be open (req_piano_roll_aside)."""
    import arrangement
    before = req_song_view(mode="song")
    found = {}
    index = arrangement.jumpToMarker(1, True)
    while index >= 0 and index not in found:  # -1: no markers
        found[index] = [arrangement.selectionStart(), arrangement.getMarkerName(index)]
        index = arrangement.jumpToMarker(1, True)
    req_song_view(**before)
    return [found[i] for i in sorted(found)]

def req_audio_clips():
    """[[index, name], ...] of the audio clip channels"""
    return [[c, channels.getChannelName(c, True)] for c in range(channels.channelCount(True))
            if channels.getChannelType(c, True) == midi.CT_AudioClip]

def req_clip_channels():
    """The indexes of the audio and automation clips' channels"""
    return [c for c in range(channels.channelCount(True))
            if channels.getChannelType(c, True) in (midi.CT_AudioClip, midi.CT_AutoClip)]

def req_channel_window(channel, show):
    """Show or hide a channel's window. Showing an audio clip's makes the draw tool place that clip."""
    channels.showCSForm(find_channel(channel), int(show), True)

def req_tweak(param, value, channel=None, track=None, slot=None, restore=False):
    """Set a control through the API, which makes it FL's last tweaked one (Tools > Last
    tweaked): a plugin parameter, a mixer effect's "mix" level, or (track without slot) a mixer
    track's volume, pan or sep; value 0-1 (pan/sep: 0.5 = center). restore: only put the value
    back: set once, and not at all if it's already there (no undo entry). Returns the value it
    had, the value it has (a stepped parameter rounds) and the parameter's name (plugins only)."""
    name = None
    if track is not None and slot is None:
        t = find_mixer_track(track)
        fader, *knobs = mixer_controls(t)
        # The knobs' -1 to 1 as 0-1
        controls = dict({"volume": fader}, **{name: (lambda get=get: (get() + 1) / 2, lambda v, put=put: put(v * 2 - 1))
                                              for name, (get, put) in zip(("pan", "sep"), knobs)})
        if param not in controls:
            raise ValueError(f"Without a slot, param is one of {list(controls)}")
        get, put = controls[param]
    elif channel is None and param == "mix":
        t = find_mixer_track(track)
        get, put = mix_level(t, effect_slot(t, slot))
    else:
        plugin = plugin_target(channel, track, slot)
        p = find_param(param, plugin)
        name = plugins.getParamName(p, *plugin)
        get = lambda: plugins.getParamValue(p, *plugin)
        put = lambda v: plugins.setParamValue(v, p, plugin[0], plugin[1], midi.PIM_None, plugin[2])
    before = get()
    value = min(max(float(value), 0.0), 1.0)
    if restore:
        if abs(before - value) > 1e-6:  # value: a reply's, rounded to 6 places
            put(value)
    else:
        # A set that changes nothing may not count as a tweak: move it a little first
        put(value + 0.01 if value < 0.5 else value - 0.01)
        put(value)
    return {"before": finite(before, 6), "after": finite(get(), 6), "name": name}

# --- Playlist (mouse) -----------------------------------------------------------
# No API places clips or edits arrangements, so the server uses the mouse (only while
# the user allows it): these prepare the playlist and read FL's hint bar, which names
# what's under the mouse, so each click is checked before and after.

def req_playlist_view(bar=None, track=None, snap=None, pattern=None, draw=False, zoom=None, show=True):
    """Show and focus the playlist (show; not before the user's input is blocked: FL can come to the front);
    zoom it in (zoom > 0) or out (< 0) by that many of FL's
    steps; scroll so bar is at its left edge and track shows, set the snap (midi.Snap_*)
    and the active pattern. draw: the draw tool places it (it may have placed an audio clip before).
    Returns what to put back and the timing facts."""
    before = {"vis_bar": playlist.getVisTimeBar(), "snap": ui.getSnapMode(), "pattern": patterns.patternNumber()}
    if show:
        ui.showWindow(midi.widPlaylist)
        ui.setFocused(midi.widPlaylist)
    if zoom:
        ui.horZoom(int(zoom))
    if bar is not None:
        ui.scrollWindow(midi.widPlaylist, int(bar), 1)
    if track is not None:
        ui.scrollWindow(midi.widPlaylist, find_playlist_track(track), 0)
    if snap is not None:
        ui.setSnapMode(snap)
    if pattern is not None:
        number = find_pattern(pattern)
        if draw or number != patterns.patternNumber():
            patterns.jumpToPattern(number)
    return dict(before, ppq=general.getRecPPQ(), ppb=general.getRecPPB())

LONGEST_BAR = 256  # in beats, longer than any time signature's
BARS_CHECKED = 1000  # at least: signatures can change after the last clip too

def req_song_bars():
    """[[first tick, its bar, ticks a bar], ...] for the song's start and each change of the bars'
    length. No API lists the time signature changes and general.getRecPPB ignores them; FL's text
    for a time follows them, so this finds each bar's end in it."""
    import arrangement

    def bar_at(tick):
        return int(arrangement.currentTimeHint(1, tick).split(":")[0])  # "bar:step:tick"; 1: song mode

    start, bar, length = 0, 1, general.getRecPPB()
    changes = [[start, bar, length]]
    longest = LONGEST_BAR * general.getRecPPQ()
    song_end = transport.getSongLength(SONGLENGTH_ABSTICKS)
    while start <= song_end or bar <= BARS_CHECKED:
        if (bar_at(start + length - 1), bar_at(start + length)) != (bar, bar + 1):
            length = bisect.bisect_right(range(longest), bar, key=lambda tick: bar_at(start + tick))
            if length == longest:
                break  # FL counts no further
            if changes[-1][0] == start:
                changes.pop()
            changes.append([start, bar, length])
        start, bar = start + length, bar + 1
    return changes

ARRANGEMENT_HINT = "Current playlist arrangement: "

def req_arrangement_jog(step=None):
    """Switch to the next (step 1) or previous (-1) arrangement; no API names arrangements,
    but FL's hint does after a switch. Returns the new current one's name, or None when there
    was none to switch to. FL 2026 switches only once the request is over: ask again without step."""
    if step is not None:
        ui.setHintMsg("")
        transport.globalTransport(midi.FPT_ArrangementJog, int(step))
    hint = ui.getHintMsg()
    return hint[len(ARRANGEMENT_HINT):] if hint.startswith(ARRANGEMENT_HINT) else None

def req_hint():
    """FL's hint bar text (describes what's under the mouse) and the focused window"""
    return {"hint": ui.getHintMsg(), "focused": ui.getFocusedFormCaption(), "form_id": ui.getFocusedFormID(),
            "vis_bar": playlist.getVisTimeBar(), "vis_step": playlist.getVisTimeStep(),
            "vis_tick": playlist.getVisTimeTick()}

REQUEST_HANDLERS = {
    "rack_group": req_rack_group,
    "playlist_view": req_playlist_view,
    "song_bars": req_song_bars,
    "hint": req_hint,
    "arrangement_jog": req_arrangement_jog,
    "api_names": req_api_names,
    "save": req_save,
    "unsaved": lambda: bool(general.getChangedFlag()),
    "piano_roll_aside": req_piano_roll_aside,
    "song_state": req_song_state,
    "time_selection": req_time_selection,
    "song_view": req_song_view,
    "export_seconds": req_export_seconds,
    "mixer_names": req_mixer_names,
    "focus_any": req_focus_any,
    "toggle_markers": req_toggle_markers,
    "markers": req_markers,
    "audio_clips": req_audio_clips,
    "clip_channels": req_clip_channels,
    "channel_window": req_channel_window,
    "tweak": req_tweak,
    "keybinds": req_keybinds,
    "run_keybind": req_run_keybind,
    "transport_state": req_transport_state,
    "play": req_play,
    "pause": req_pause,
    "stop": req_stop,
    "record": req_record,
    "api_version": lambda: general.getVersion(),
    "undo_state": req_undo_state,
    "undo_move": req_undo_move,
    "save_undo": req_save_undo,
    "ping": lambda: "pong",
    "get_mixer_track": req_get_mixer_track,
    "select": req_select,
    "instrument_link": req_instrument_link,
    "free_mixer_track": req_free_mixer_track,
    "mixer_looks": lambda: [[mixer.getTrackName(t), rgb(mixer.getTrackColor(t))] for t in range(last_mixer_track() + 1)],
    "browser": req_browser,
    "ui": req_ui,
    "active_effect": req_active_effect,
    "effect_windows": req_effect_windows,
    "effect_caption": req_effect_caption,
    "channels_on": req_channels_on,
    "sends_into": req_sends_into,
    "mixer_view": req_mixer_view,
    "get_channel": req_get_channel,
    "step_notes": req_step_notes,
    "prepare_piano_roll": req_prepare_piano_roll,
    "piano_roll_step": req_piano_roll_step,
    "restore_selection": req_restore_selection,
    "get_pattern_names": req_get_pattern_names,
    "get_channel_names": req_get_channel_names,
    "get_pattern": req_get_pattern,
    "get_all_patterns": req_get_all_patterns,
    "get_plugin_params": req_get_plugin_params,
    "set_channel": req_set_channel,
    "set_mixer_track": req_set_mixer_track,
    "set_param": req_set_param,
    "param_state": req_param_state,
    "probe_param": req_probe_param,
    "preset": req_preset,
    "set_pattern": req_set_pattern,
    "set_playlist_track": req_set_playlist_track,
    "automation_start": req_automation_start,
    "automation_tick": req_automation_tick,
}
