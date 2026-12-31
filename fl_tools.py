"""
The flstudio MCP server's tools. Every function in TOOLS is registered by
trigger.py and re-registered when the reload_server tool reloads this module.
"""
import collections
import contextlib
import difflib
import functools
import glob
import inspect
import json
import math
import os
import queue
import re
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, TimeoutError as StillRunning
from pathlib import Path

import mido
from mido import Message

import audio
import flp
from fl_bridge import (CC_TEMPO_LSB, CC_TEMPO_MSB, CC_TEMPO_REPLY_LSB, CC_TEMPO_REPLY_MSB,
                       CC_TEMPO_REQUEST, FL_USER_DATA_DIR, INPUT_PORT_NAME, PIANO_ROLL_SCRIPTS_DIR,
                       VK_CONTROL, VK_DOWN, VK_END, VK_ESCAPE, VK_HOME, VK_L, VK_R, VK_RETURN, VK_RIGHT,
                       VK_SHIFT, VK_UP, EXPORT_FORM, IDOK, FLStudioError, StoppedByUser,
                       class_name, ensure_listener, fl_in_front, fl_install_dir, child_windows, click, cursor_kept,
                       fl_log, fl_main_window, fl_request, focus_kept, focus_window, foreground_class, hover, fl_top_window,
                       require_fl_in_front, fl_forms, fl_top_windows, open_in_fl, permissions, press_keys,
                       press_ctrl_alt_y, require, run_export_notes,
                       save_permissions, drag, monitor_rect, parent_window, screen_grab,
                       screen_colors, send, tempo_replies, type_text, uncovered, window_dpi, window_rect,
                       window_title, mouse_parked, fl_is_in_front, fl_is_minimized, minimize_fl, ask_before_sound, stop_if_asked,
                       stop_later, close_window, exporting, file_name_box, foreground_window,
                       press_button, refuse_if_exporting, set_text, turn_wheel, no_reply, in_view,
                       STOP_FILE, STOPPED, input_blocked, refuse_if_stopped, hide_window, mouse_spot, mouse_to, pause_asked,
                       pause_here, click_inside)


def list_midi_ports():
    """Names of the MIDI output ports."""
    print("\nAvailable MIDI Input Ports:", file=sys.stderr)
    input_ports = mido.get_output_names()
    if not input_ports:
        print("  No MIDI input ports found", file=sys.stderr)
    else:
        for i, port in enumerate(input_ports):
            print(f"  {i}: {port}", file=sys.stderr)

    return input_ports

PLAY_MODES = {"p": "pattern", "pat": "pattern", "pattern": "pattern", "s": "song", "song": "song"}

def transport_request(cmd, done, **args):
    """Send a transport request, then poll FL's transport state until done(state)
    holds, since FL may apply the change only after the request returns"""
    state = fl_request(cmd, **args)
    for _ in range(20):
        if done(state):
            return state
        time.sleep(0.05)
        state = fl_request("transport_state")
    raise FLStudioError(f"FL Studio didn't apply {cmd}; its transport state is {state}")

def play(mode: str = "", beat: float | None = None, ok: bool = False):
    """
    Start or resume playback (no-op if already playing). Returns "playing".
    mode: "p"/"pattern" or "s"/"song"; sets FL's PAT/SONG switch, which stays set.
    beat: jump to this beat from the pattern/song start, also while playing.
    Fails while record is on (play would record); record(False) turns it off.
    ok: true only once the user agreed to sound now; else it refuses while a game, media or
    sound-playing app is in front or anything is full screen.
    """
    args = {}
    if mode:
        if mode.lower() not in PLAY_MODES:
            raise ValueError('mode must be "pattern"/"p" or "song"/"s"')
        args["mode"] = PLAY_MODES[mode.lower()]
    if beat is not None:
        args["beat"] = beat
    ask_before_sound(ok)
    # A jump shows as a position at (or, still playing, just past) the beat
    transport_request("play", lambda s: s["playing"] and s["mode"] == args.get("mode", s["mode"])
                      and (beat is None or beat - 0.01 <= s["beat"] < beat + 1), **args)
    return "playing"

def pause():
    """Pause, keeping the position (play resumes). Returns "paused" or "not playing"."""
    state = transport_request("pause", lambda s: not s["playing"])
    return "paused" if state.get("was_playing", True) else "not playing"

def stop():
    """Stop playback (back to the start). Returns "stopped"."""
    transport_request("stop", lambda s: not s["playing"])
    return "stopped"

def record(on: bool = True):
    """Set FL's record button (on: True/False); while on, play records. Returns "on"/"off"."""
    transport_request("record", lambda s: s["recording"] == on, on=on)
    return "on" if on else "off"


def change_tempo(bpm: float):
    """Set the tempo (bpm 20-999, rounded to whole BPM). Returns the tempo FL reports."""
    # Ensure BPM is within a reasonable range
    if bpm < 20 or bpm > 999:
        print(f"Warning: BPM value {bpm} is outside normal range (20-999)", file=sys.stderr)
        bpm = max(20, min(bpm, 999))

    bpm_int = int(round(bpm))

    send(Message('control_change', control=CC_TEMPO_MSB, value=bpm_int >> 7))
    send(Message('control_change', control=CC_TEMPO_LSB, value=bpm_int & 0x7F))

    time.sleep(0.2)  # Give FL Studio a moment to apply it
    return get_tempo()

def get_tempo(timeout: float = 2.0):
    """Project tempo in BPM. timeout: seconds to wait for FL's reply."""
    if not ensure_listener():
        raise FLStudioError(f"No MIDI input named '{INPUT_PORT_NAME}'. Available inputs: {mido.get_input_names()}")

    # Drop any stale replies left over from earlier requests
    while not tempo_replies.empty():
        tempo_replies.get_nowait()

    send(Message('control_change', control=CC_TEMPO_REQUEST, value=0))

    msb = None
    deadline = time.time() + timeout
    while (remaining := deadline - time.time()) > 0:
        try:
            msg = tempo_replies.get(timeout=remaining)
        except queue.Empty:
            break
        if msg.control == CC_TEMPO_REPLY_MSB:
            msb = msg.value
        elif msg.control == CC_TEMPO_REPLY_LSB and msb is not None:
            bpm = ((msb << 7) | msg.value) / 10
            return int(bpm) if bpm.is_integer() else bpm

    raise no_reply(timeout)

def get_fl_log(lines: int = 50, contains: str = "", clear: bool = False):
    """
    Recent print() lines of the FL controller script (last 1000 received while this server ran).
    lines: how many of the latest; contains: only lines with this text (case-insensitive);
    clear: empty the log after reading.
    """
    with contextlib.suppress(FLStudioError):  # what came in before can still be read
        ensure_listener()
    entries = [e for e in fl_log if contains.lower() in e[1].lower()][-lines:]
    if clear:
        fl_log.clear()
    if not entries:
        return ("No FL Studio script output received yet. Reload the script in FL Studio "
                "(MIDI Settings) to make it print, and check that the 'loopMIDI Port' output is enabled.")
    return "\n".join(f"{time.strftime('%H:%M:%S', time.localtime(t))}  {text}" for t, text in entries)

# --- Reading and editing the project ------------------------------------------
# Tools return only what was asked for, to keep responses small: callers pick
# fields, a single requested value comes back bare, results are keyed by name
# instead of repeating index/name/metadata, and defaults are left out.

CHANNEL_FIELD_GROUPS = {
    "info": ("type", "plugin", "mixer_track"),
    "mixer": ("volume", "volume_db", "pan", "pitch_cents", "muted", "solo"),
    "steps": ("steps",),
    "notes": ("notes",),  # opt-in: reading notes brings FL Studio to the front
    "color": ("color",),  # opt-in: the channel's color
}
CHANNEL_FIELDS = tuple(f for group in CHANNEL_FIELD_GROUPS.values() for f in group)
PATTERN_ONLY = ("instruments", "pattern_color")  # pattern tools take one of these alone

# Short aliases accepted for field names, to keep calls short (the full names work too)
FIELD_ALIASES = {
    "i": "instruments", "ins": "instruments", "inst": "instruments",
    "inf": "info", "m": "mixer", "mix": "mixer", "s": "steps", "st": "steps", "n": "notes",
    "t": "type", "pl": "plugin", "plug": "plugin", "mt": "mixer_track", "trk": "mixer_track", "track": "mixer_track",
    "v": "volume", "vol": "volume", "db": "volume_db", "p": "pan", "pc": "pitch_cents", "pitch": "pitch_cents",
    "mu": "muted", "mute": "muted", "so": "solo",
    "sep": "stereo_separation", "a": "armed", "arm": "armed", "fxon": "effects_enabled", "fx": "effects",
    "sends": "sends_to", "ch": "channels", "c": "color", "col": "color", "pcol": "pattern_color",
}

def unalias(fields):
    """Field names with short aliases replaced by the full names"""
    return [FIELD_ALIASES.get(f.lower(), f.lower()) for f in fields]

def field_choices(names):
    """Field names with their shortest alias, for error messages: "volume(v) pan(p) ..." """
    short = {}
    for alias, name in FIELD_ALIASES.items():
        if name in names and len(alias) < len(short.get(name, name)):
            short[name] = alias
    return " ".join(f"{n}({short[n]})" if n in short else n for n in names)

def expand_fields(fields, default_groups):
    """Requested fields (individual names and/or group names, full or aliased) as a
    list of individual fields"""
    expanded = []
    for f in unalias(fields or default_groups):
        expanded.extend(CHANNEL_FIELD_GROUPS.get(f, (f,)))
    if any(f in PATTERN_ONLY for f in expanded):
        raise ValueError("instruments (i) and pattern_color (pcol) each work alone, with get_pattern or "
                         "get_all_patterns")
    unknown = [f for f in expanded if f not in CHANNEL_FIELDS]
    if unknown:
        raise ValueError(f"Unknown fields {unknown}. Choose from {field_choices(CHANNEL_FIELDS)} "
                         f"or the groups {field_choices(tuple(CHANNEL_FIELD_GROUPS))}")
    return list(dict.fromkeys(expanded))

def pattern_fields(fields, default_groups):
    """expand_fields for pattern tools, which also take "instruments" (the names of the channels
    used in the pattern) or "pattern_color" on its own"""
    alone = unalias(fields or ())
    if len(alone) == 1 and alone[0] in PATTERN_ONLY:
        return alone
    return expand_fields(fields, default_groups)

def fl_groups(fields):
    """Field groups the FL script has to compute: notes are read separately, and
    they and instruments need the step grid to find the channels that have any"""
    groups = [g for g, members in CHANNEL_FIELD_GROUPS.items()
              if g != "notes" and any(f in members for f in fields)]
    if ("notes" in fields or "instruments" in fields) and "steps" not in groups:
        groups.append("steps")
    return groups

def pick(data, fields):
    """Just the requested fields: a bare value for one field, else a dict"""
    return data[fields[0]] if len(fields) == 1 else {f: data[f] for f in fields}

def labels(items, name_key, id_key):
    """Names to key results by; a name used more than once gets its id appended"""
    names = [item[name_key] for item in items]
    return [n if names.count(n) == 1 else f"{n} #{item[id_key]}" for n, item in zip(names, items)]

# Piano roll note properties at their defaults are left out of results to save space
NOTE_DEFAULTS = {"velocity": 100, "pan": 0.5, "release": 0.5, "fcut": 0.5, "fres": 0.5, "pitchofs": 0,
                 "color": 0, "slide": False, "porta": False, "muted": False}

def compact_note(n, ppq):
    note = {
        "note": n["number"],                          # MIDI number; FL Studio names 60 as C5
        "start": round(n["time_ticks"] / ppq, 4),     # beats from the pattern start
        "length": round(n["length_ticks"] / ppq, 4),  # beats
    }
    values = dict(n, velocity=min(127, round(n["velocity"] * 128)))  # FL's 0-1 velocity as MIDI 0-127
    for key, default in NOTE_DEFAULTS.items():
        value = values[key]
        if (abs(value - default) > 0.01) if isinstance(default, float) else value != default:
            note[key] = round(value, 3) if isinstance(value, float) else value
    return note

def note_order(note):
    return note["start"], note["note"]

def grid_steps(notes):
    """The steps FL's step grid marks for these notes (as get_notes): where each one starts, except
    muted notes, which the grid leaves out"""
    return {int(n["start"] * 4) for n in notes if not n.get("muted")}

def fits_channel(expect, notes):
    """Whether notes (as get_notes) can be all of a channel's in a pattern; expect: FL's step_notes.
    ExportNotes checks the open piano roll the same way before it changes anything."""
    starts = {step for step in grid_steps(notes) if step < expect["steps"]}
    return starts == {step for step, _ in expect["notes"]} and all(
        any(n["note"] == number and n["start"] * 4 < step + 1 and (n["start"] + n["length"]) * 4 > step - 0.01
            for n in notes) for step, number in expect["notes"])

# The piano roll's Tools menu: FL's own tools, then a column with the scripts. Px at 100% scaling
WRENCH = (37, 15)  # its button, from the piano roll's top left
WRENCH_MENU = (380, "bhrrsrrsrrrsrrsrsrrrrrrrsrrb")  # its least width (long script names widen it), its parts (menu_px)
SCRIPT_X, SCRIPT_ROWS_BELOW = 230, "bhrrs"  # left of the scripts' names; what's above the first one's row
SCRIPT_ROWS = 18  # from there to the menu's bottom
EXPORT_NOTES_WIDTH = 59  # of the text "ExportNotes" there
TEXT_CONTRAST = 150  # text differs at least this much (r + g + b) from its row's usual color

def piano_roll_scripts():
    """Names of the scripts FL lists in that menu, in its order: the user's and FL's own together"""
    folders = PIANO_ROLL_SCRIPTS_DIR, fl_install_dir() / "System" / "Config" / "Piano roll scripts"
    return sorted((path.stem for folder in folders for path in folder.glob("*.pyscript")), key=str.lower)

def script_text_widths(menu):
    """Widths (px at 100%) of the script names in the open menu, from the top; 0: an empty row"""
    left, top, right, _ = window_rect(menu)
    scale = menu_scale()
    xs = range(round(left + SCRIPT_X * scale), round(right - 6 * scale))
    half = round(5 * scale)
    middles = [round(top + row_middle(SCRIPT_ROWS_BELOW + "r" * i)) for i in range(SCRIPT_ROWS)]
    color = screen_grab(xs[0], middles[0] - half, xs[-1] + 1, middles[-1] + half + 1)
    widths = []
    for middle in middles:
        columns = [[sum(color(x, y)) for y in range(middle - half, middle + half + 1)] for x in xs]
        usual = collections.Counter(value for column in columns for value in column).most_common(1)[0][0]
        text = [i for i, column in enumerate(columns) if any(abs(value - usual) > TEXT_CONTRAST for value in column)]
        widths.append((text[-1] - text[0] + 1) / scale if text else 0)
    return widths

def pick_export_notes(warnings):
    """Click ExportNotes in the Tools menu of the piano roll (in front). Another script could change
    notes, so nothing is clicked (it raises) unless the menu shows as many scripts as there are
    files, with a name as wide as ExportNotes in its row."""
    names = piano_roll_scripts()
    if "ExportNotes" not in names:
        raise FLStudioError(f"ExportNotes.pyscript isn't in {PIANO_ROLL_SCRIPTS_DIR}.")
    row = names.index("ExportNotes")
    form = next((hwnd for hwnd, title in fl_forms("TEventEditForm") if title.startswith("Piano roll")), None)
    if form is None:
        raise FLStudioError("Couldn't find FL Studio's piano roll window.")

    def as_expected(widths):
        return ([width > 0 for width in widths] == [i < len(names) for i in range(SCRIPT_ROWS)]
                and abs(widths[row] - EXPORT_NOTES_WIDTH) < 5)

    with cursor_kept(), uncovered(form, warnings) as clear:
        left, top, *_ = window_rect(form)
        scale = window_scale(form)
        x, y = left + WRENCH[0] * scale, top + WRENCH[1] * scale
        clear(x, y)
        try:
            click(x, y)
            menu = next(iter(wait_for(popups, bool, 1.5)), None)
            if menu is None:
                raise FLStudioError("The piano roll's Tools menu didn't open.")
            time.sleep(0.2)  # drawn
            left, top, right, bottom = window_rect(menu)
            scale = menu_scale()
            if (right - left < WRENCH_MENU[0] * scale
                    or abs(bottom - top - menu_px(WRENCH_MENU[1])) > SNAP_MENU_SLACK * scale):
                raise FLStudioError("The menu that opened isn't the piano roll's Tools menu as expected "
                                    f"({right - left}x{bottom - top} px).")
            widths = wait_for(lambda: script_text_widths(menu), as_expected, 1.0)
            if not as_expected(widths):
                raise FLStudioError(f"Couldn't tell which script in FL's menu is ExportNotes (files: {names}; widths "
                                    f"of the names in the menu: {[round(width) for width in widths if width]}).")
            click(left + (SCRIPT_X + 30) * scale, top + row_middle(SCRIPT_ROWS_BELOW + "r" * row))
            menus_closed()
        finally:
            escape_menu()

def export_notes_again(answer, closed, before, prep, warnings):
    """Run ExportNotes after its shortcut got no answer: FL forgot it (it does when it restarts), or the
    shortcut ran another script: the last one run, or the one now in its place (FL remembers the
    last script by its position in the list, which moves when a script is added or removed).
    answer, closed: run_export_notes'; before: undo_state from before the shortcut; prep:
    prepare_piano_roll's reply. Returns its output, or None."""
    added = history_added(before)  # (FL replies once it's done with a slow script)
    state = answer(0)
    if state:
        return state
    changed = lambda: fl_request("step_notes", channel=prep["channel"]) != prep["expect"]
    undo_it = added or changed()  # added is None if FL's history is full
    if undo_it:
        move_history(added or 1, undo=True)
        if changed():
            raise FLStudioError("FL ran another piano roll script instead of ExportNotes, and its change couldn't "
                                f"be undone: check the notes of {prep['channel_name']}.")
        warnings.append("FL ran another piano roll script first; what it did was undone.")
    if permissions()["mouse"]:
        pick_export_notes(warnings)
    elif not closed and not undo_it and fl_is_in_front():
        press_ctrl_alt_y()  # in case FL missed it
    return answer(3.5)

def read_notes(channel, pattern=None, new_notes=None, removed_notes=None):
    """Export one channel's piano roll notes in a pattern (channel: name or global index),
    after removing removed_notes ({note, start}) and adding new_notes ({note, start,
    length, velocity}) if given. Returns {"notes", "removed", "warnings"}. Raises, with nothing
    changed, if FL shows another channel's notes. If ExportNotes isn't FL's last-run script, it's
    run from FL's menu (while the mouse is allowed)."""
    require("focus")  # before any change, so a refusal leaves FL as it was
    prep = fl_request("prepare_piano_roll", channel=channel, pattern=pattern)
    debug_trail, before = [], {}

    def step(action, want_open=None, timeout=1.5):
        """Send one piano roll step; FL applies it after the request returns, so poll for the result"""
        state = fl_request("piano_roll_step", action=action, channel=prep["channel"])
        deadline = time.time() + timeout
        while want_open is not None and state["visible"] != want_open and time.time() < deadline:
            time.sleep(0.05)
            state = fl_request("piano_roll_step", action="state")
        debug_trail.append(f"{action}: open={state['visible']} focused={state['caption']!r}")
        return state

    def open_piano_roll():
        # Runs once FL Studio is in front (doing this while FL is in the background
        # stops Windows from bringing it forward). FL's caption is just "Piano roll -", so
        # this only checks the piano roll has focus; ExportNotes checks the channel.
        step("hide", want_open=False)
        if not step("open", want_open=True)["visible"]:
            raise FLStudioError(f"FL Studio's piano roll didn't open. Steps: {debug_trail}")
        step("focus")
        time.sleep(0.1)
        caption = step("state")["caption"]
        if not caption.lower().startswith("piano roll"):
            raise FLStudioError(f"FL Studio's piano roll didn't get focus (focused window: {caption!r}). "
                                f"Steps: {debug_trail}")
        before.update(fl_request("undo_state"))

    warnings = []
    try:
        try:
            edits = {key: value for key, value in (("add_notes", new_notes), ("remove_notes", removed_notes)) if value}
            state = run_export_notes(
                open_piano_roll, lambda answer, closed: export_notes_again(answer, closed, before, prep, warnings),
                {"expect": prep["expect"], **edits}, warnings)
        except FLStudioError as e:
            raise FLStudioError(f"{e} Steps: {debug_trail}") if debug_trail and "Steps:" not in str(e) else e
        if state.get("wrong_channel"):
            raise FLStudioError(f"FL's piano roll didn't show the notes of {prep['channel_name']}; nothing was "
                                f"changed. Steps: {debug_trail}")
        ppq = state["ppq"]
        notes = sorted((compact_note(n, ppq) for n in state["notes"]), key=note_order)
        removed = state.get("removed", 0)
        if new_notes or removed:
            # Channels with the same notes (or none) pass ExportNotes' check: see that this one changed
            if not wait_for(lambda: fits_channel(fl_request("step_notes", channel=prep["channel"]), notes), bool, 1.0):
                move_history(1, undo=True)
                raise FLStudioError(f"FL changed the notes of another channel than {prep['channel_name']}, so the "
                                    "change was undone.")
    finally:
        fl_request("restore_selection", **prep["restore"])
    if removed_notes and removed < len(removed_notes):
        warnings.append(f"Only {removed} of {len(removed_notes)} notes were found and removed "
                        "(matched by note number and start).")
    return {"notes": notes, "removed": removed, "warnings": warnings, "ppq": ppq}

def unchanged_song():
    """The open project as its file has it (flp.Project); None if FL has newer changes, no file
    fits (its steps in the active pattern must be FL's too) or its notes can't be read"""
    if fl_request("unsaved"):
        return None
    try:
        song = flp.read(find_open_song()[0])
    except (FLStudioError, ValueError):
        return None
    if not song.notes_known():
        return None
    active = fl_request("get_pattern", pattern="", fields=["steps"])[0]
    saved = song_notes(song, active["pattern"])
    fits = all(ch["steps_on"] == saved_steps(saved.pop(ch["index"], []), active) for ch in active["channels"])
    # FL leaves out channels without steps
    return song if fits and not any(saved_steps(notes, active) for notes in saved.values()) else None

def song_notes(project, pattern):
    """{channel index: notes as get_notes} of a pattern (its number) in a saved project; {} without one"""
    found = {}
    for note in project.pattern_notes(pattern) if project else ():
        found.setdefault(note.channel, []).append(compact_note(note._asdict(), project.ppq))
    return {channel: sorted(notes, key=note_order) for channel, notes in sorted(found.items())}

def saved_steps(notes, pattern):
    """The steps FL shows for a channel's notes in a pattern (FL's data of it)"""
    return sorted(s for s in grid_steps(notes) if s < pattern["length_beats"] * 4)

def read_patterns(command, fields, **target):
    """(FL's data of the patterns, warnings) from its get_pattern or get_all_patterns, with each channel's
    notes if asked for. An unchanged project's steps and notes come from its file: to show FL's
    script a pattern's steps, the pattern has to become the active one, which marks the project
    as changed."""
    groups, warnings = fl_groups(fields), []
    song = unchanged_song() if "steps" in groups else None
    if song:
        groups = [g for g in groups if g != "steps"] or ["name"]  # no groups: FL would leave out the channels
    data = fl_request(command, fields=groups, **target)
    for pattern in data:
        saved = song_notes(song, pattern["pattern"])
        for ch in pattern["channels"]:
            if song:
                ch["notes"] = saved.get(ch["index"], [])
                ch["steps_on"] = saved_steps(ch["notes"], pattern)
            elif "notes" in fields:
                ch["notes"] = []
                # A channel with only muted notes has no steps: look if it's the one asked for
                if ch["steps_on"] or target.get("channel"):
                    read = read_notes(ch["index"], pattern["pattern"])
                    ch["notes"] = read["notes"]
                    warnings.extend(read["warnings"])
    return data, warnings

def with_warnings(result, warnings):
    """Attach warnings only when there are any"""
    return {"result": result, "warnings": warnings} if warnings else result

def shape_patterns(data, fields, single_channel):
    """Shape read_patterns' data: {pattern: {channel: picked fields}} (or just the picked fields
    for a single channel); for ["instruments"], {pattern: [names of the channels used in it]};
    for ["pattern_color"], {pattern: "#RRGGBB"}"""
    content_only = set(fields) <= {"steps", "notes"}
    shaped = {}
    for pattern, pattern_label in zip(data, labels(data, "name", "pattern")):
        if fields == ["pattern_color"]:
            shaped[pattern_label] = hex_color(pattern["color"])
            continue
        channel_labels = labels(pattern["channels"], "name", "index")
        if fields == ["instruments"]:
            # The step grid marks where notes start, so a channel with notes that aren't muted has steps
            shaped[pattern_label] = [label for ch, label in zip(pattern["channels"], channel_labels)
                                     if ch["steps_on"]]
            continue
        channels = {}
        for ch, channel_label in zip(pattern["channels"], channel_labels):
            ch["steps"] = ch.pop("steps_on", None)
            if "color" in ch:
                ch["color"] = hex_color(ch["color"])
            if content_only and not single_channel and not any(ch[f] for f in fields):
                continue
            channels[channel_label] = pick(ch, fields)
        shaped[pattern_label] = next(iter(channels.values()), None) if single_channel else channels
    return shaped

def get_pattern_names():
    """Names of the non-empty patterns."""
    data = fl_request("get_pattern_names")
    return labels(data, "name", "pattern")

def get_channel_names():
    """Channel rack channel names, in order."""
    data = fl_request("get_channel_names")
    return labels(data, "name", "index")

def get_channel(channel: str, fields: list[str] | None = None):
    """
    A channel's settings (same in every pattern).
    channel: name or its start (case-insensitive), or channel rack index (0 = first).
    fields: type(t) plugin(pl) mixer_track(mt) volume(v) volume_db(db) pan(p: -1..1)
      pitch_cents(pc) muted(mu) solo(so) color(c: "#RRGGBB"); groups info(inf: type, plugin,
      mixer_track), mixer(m: volume..solo). Default: info, mixer.
    One field returns its bare value (["mt"] -> 0); several a dict.
    """
    fields = expand_fields(fields, ("info", "mixer"))
    if any(f in ("steps", "notes") for f in fields):
        raise ValueError("Steps and notes belong to a pattern: use get_pattern or get_notes")
    data = fl_request("get_channel", channel=channel, fields=fl_groups(fields))
    if "color" in data:
        data["color"] = hex_color(data["color"])
    return pick(data, fields)

def get_pattern(pattern: str, channel: str = "", fields: list[str] | None = None):
    """
    Per-channel data of a pattern: {channel: value}.
    pattern: number, or name or its start. channel: only this one (as get_channel); empty = all.
    fields: get_channel's, plus steps(s: on-steps as 16ths from 0) and notes(n: as get_notes; with
      unsaved changes slow, FL comes to the front); or alone: instruments(i): names of the channels
      used, or pattern_color(pcol): the pattern's "#RRGGBB". Default: info, mixer, steps.
    One field gives bare values; with channel, just its value. Only steps/notes skips empty
    channels. Patterns sharing a name are keyed by pattern.
    """
    fields = pattern_fields(fields, ("info", "mixer", "steps"))
    data, warnings = read_patterns("get_pattern", fields, pattern=pattern, channel=channel or None)
    shaped = shape_patterns(data, fields, single_channel=bool(channel))
    return with_warnings(shaped if len(shaped) > 1 else next(iter(shaped.values())), warnings)

def get_all_patterns(fields: list[str] | None = None):
    """
    Every non-empty pattern's data: {pattern: {channel: value}}.
    fields: as get_pattern. Default ["s"] (steps); ["i"] gives {pattern: [channel names]},
    ["pcol"] {pattern: "#RRGGBB"}; notes(n) with unsaved changes reads every piano roll (slow).
    For channel settings use get_channel.
    """
    fields = pattern_fields(fields, ("steps",))
    data, warnings = read_patterns("get_all_patterns", fields, timeout=60.0)
    return with_warnings(shape_patterns(data, fields, single_channel=False), warnings)

def get_notes(channel: str = "", pattern: str = "", out: str = "", file: str = ""):
    """
    Piano roll notes of a channel in a pattern: [{note, start, length}]; note = MIDI number
    (60 = C5 in FL), start/length in beats from the pattern start; velocity (0-127, default
    100), pan, release, fcut, fres, pitchofs, color, slide, porta, muted only when non-default.
    channel: name or its start, or channel rack index. pattern: number, or name or its
    start; empty = active pattern.
    out: absolute path: write the notes there as JSON instead and return {notes: count, file}.
    file: another song (as get_playlist): its saved notes; pattern needed, no channel = all:
    {channel: notes}.
    Read in the background from the song's file. Only with unsaved changes FL comes to the front
    briefly (after an FL restart it also takes the mouse once, to start ExportNotes).
    """
    path = Path(out)
    if out and not path.is_absolute():
        raise ValueError(f"out must be an absolute path, got {out!r}")
    if file:
        notes, warnings = file_notes(file, channel, pattern), []
    elif channel:
        data, warnings = read_patterns("get_pattern", ["notes"], pattern=pattern, channel=channel)
        notes = data[0]["channels"][0]["notes"]
    else:
        raise ValueError('Give a channel; get_pattern with fields ["n"] reads all of them.')
    if not out:
        return with_warnings(notes, warnings)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(notes, separators=(",", ":")), encoding="utf-8")
    count = sum(map(len, notes.values())) if isinstance(notes, dict) else len(notes)
    return with_warnings({"notes": count, "file": str(path)}, warnings)

def file_notes(file, channel, pattern):
    """A saved song's notes in a pattern: a channel's, or without one {channel: notes}"""
    song = flp.read(find_song(file))
    patterns = {n: song.patterns.get(n) or f"Pattern {n}" for n in sorted(song.patterns.keys() | song.notes.keys())}
    if not pattern:
        raise ValueError(f"Give one of its patterns: {patterns}")
    notes = song_notes(song, numbered(pattern, patterns, "pattern"))
    if channel:
        return notes.get(numbered(channel, song.channels, "channel"), [])
    names = [{"index": c, "name": song.channels.get(c) or f"Channel {c}"} for c in notes]
    return dict(zip(labels(names, "name", "index"), notes.values()))

NOTE_KEYS = ("note", "start", "length", "velocity")
NOTE_KEY_ALIASES = {"n": "note", "s": "start", "l": "length", "len": "length", "v": "velocity", "vel": "velocity"}

def note_input(n, keys):
    """A note given to add_notes/remove_notes as {key: value} with the full keys. Accepts a
    list [note, start, length, velocity] or a dict with full or short keys (n, s, l, v);
    keys are the ones it must have."""
    note = dict(zip(NOTE_KEYS, n)) if isinstance(n, (list, tuple)) else {
        NOTE_KEY_ALIASES.get(k.lower(), k.lower()): v for k, v in n.items()}
    if any(k not in note for k in keys) or not 0 <= int(note["note"]) <= 127 or note["start"] < 0 \
            or note.get("length", 0) < 0:
        raise ValueError(f"Invalid note {n}: needs {list(keys)}; note 0-127, start and length at least 0")
    for k in ("note", "velocity"):  # list input arrives as floats
        if k in note:
            note[k] = int(note[k])
    return note

def add_notes(channel: str, notes: list[dict | list[float]], pattern: str = "", return_notes: bool = False):
    """
    Add notes to a channel's piano roll (existing notes kept). Returns {added, total}.
    notes: each [note, start, length, velocity?] or {n, s, l, v}: MIDI number (60 = C5),
      beats from the pattern start, beats, 0-127 (default 100). E.g. [[60,0,1],[64,1,0.5,90]].
    channel, pattern: as get_notes. return_notes: also return all of its notes.
    FL comes to the front briefly; problems come back as warnings; undo() reverts.
    """
    notes = [note_input(n, ("note", "start", "length")) for n in notes]
    read = read_notes(channel, pattern or None, new_notes=notes)
    result = {"added": len(notes), "total": len(read["notes"])}
    if return_notes:
        result["notes"] = read["notes"]
    return with_warnings(result, read["warnings"])

def remove_notes(channel: str, notes: list[dict | list[float]], pattern: str = "", return_notes: bool = False):
    """
    Remove notes from a channel's piano roll; each [note, start] or {n, s} removes one
    match. channel, pattern, return_notes: as add_notes. Returns {removed, total}, with a
    warning if some weren't found. undo() reverts.
    """
    notes = [note_input(n, ("note", "start")) for n in notes]
    read = read_notes(channel, pattern or None, removed_notes=notes)
    result = {"removed": read["removed"], "total": len(read["notes"])}
    if return_notes:
        result["notes"] = read["notes"]
    return with_warnings(result, read["warnings"])

def midi_file_notes(path, track):
    """Notes of one track of a MIDI file as [{note, start, length, velocity}] (beats).
    track: index (0 = first) or name (or its start, case-insensitive)."""
    mid = mido.MidiFile(path)
    names = [next((m.name for m in t if m.type == "track_name"), "") for t in mid.tracks]
    if str(track).lstrip("-").isdigit():
        index = int(track)
    else:
        index = next((i for i, n in enumerate(names) if n.lower().startswith(str(track).lower())), None)
    if index is None or not 0 <= index < len(mid.tracks):
        raise ValueError(f"No track {track!r} in {path}; tracks: {dict(enumerate(names))}")
    tpb, t, on, notes = mid.ticks_per_beat, 0, {}, []
    for m in mid.tracks[index]:
        t += m.time
        if m.type == "note_on" and m.velocity > 0:
            on.setdefault((m.channel, m.note), []).append((t, m.velocity))
        elif m.type in ("note_on", "note_off") and on.get((m.channel, m.note)):
            s, v = on[(m.channel, m.note)].pop(0)
            notes.append({"note": m.note, "start": s / tpb, "length": (t - s) / tpb, "velocity": v})
    return notes

def diff_notes(current, target, ppq):
    """Which of FL's current notes to remove and target notes to add so the piano roll
    matches target. Same note number, start and length within 1 FL tick, and velocity
    count as unchanged. Returns (remove, add, kept)."""
    tol = 1.01 / ppq
    pool = {}
    for n in current:
        pool.setdefault(n["note"], []).append(n)
    used, add = set(), []
    for n in sorted(target, key=lambda n: n["start"]):
        hit = next((c for c in pool.get(n["note"], []) if id(c) not in used
                    and abs(c["start"] - n["start"]) <= tol and abs(c["length"] - n["length"]) <= tol
                    and c.get("velocity", 100) == n["velocity"]), None)
        if hit:
            used.add(id(hit))
        else:
            add.append(n)
    remove = [c for c in current if id(c) not in used]
    # FL removes the first note with the same number and start (within a tick); if a kept
    # note shares that spot it could go instead, so remove it too and add it back
    spots = {(c["note"], round(c["start"] * ppq)) for c in remove}
    clash = [c for c in current if id(c) in used and any((c["note"], round(c["start"] * ppq) + d) in spots
                                                         for d in (-1, 0, 1))]
    remove += clash
    add += [{k: c.get(k, 100 if k == "velocity" else None) for k in NOTE_KEYS} for c in clash]
    return remove, add, len(used) - len(clash)

def replace_notes(channel: str, file: str, track: str = "0", pattern: str = ""):
    """
    Make a channel's piano roll match one track of a MIDI file: only the notes that differ
    are removed/added (same note, start/length within 1 FL tick and velocity = unchanged).
    file: absolute path to a .mid. track: index (0 = first) or name or its start.
    channel, pattern: as get_notes. Returns {removed, added, kept, total}. undo() reverts.
    FL comes to the front briefly (twice when something changes).
    """
    path = Path(file)
    if not path.is_absolute() or not path.is_file():
        raise ValueError(f"file must be an absolute path to an existing MIDI file, got {file!r}")
    target = midi_file_notes(path, track)
    current = read_notes(channel, pattern or None)
    remove, add, kept = diff_notes(current["notes"], target, current["ppq"])
    warnings = list(current["warnings"])
    if not remove and not add:
        return with_warnings({"removed": 0, "added": 0, "kept": kept, "total": len(current["notes"])}, warnings)
    edited = read_notes(channel, pattern or None,
                        new_notes=[{k: n[k] for k in NOTE_KEYS} for n in add],
                        removed_notes=[{"note": n["note"], "start": n["start"]} for n in remove])
    warnings += [w for w in edited["warnings"] if w not in warnings]
    result = {"removed": edited["removed"], "added": len(add), "kept": kept, "total": len(edited["notes"])}
    off_remove, off_add, _ = diff_notes(edited["notes"], target, edited["ppq"])
    if off_remove or off_add:
        warnings.append(f"FL doesn't fully match the file: {len(off_remove)} extra notes in FL, "
                        f"{len(off_add)} file notes missing.")
    return with_warnings(result, warnings)

def history_arrived(position, goal):
    """undo_state once FL is at position goal in its history, or has stopped moving away from position. FL 2026 takes
    the steps one by one after the request, and can lose a request while a step adds or removes a plugin."""
    moved, deadline = time.time(), time.time() + 20
    while True:
        try:
            state = fl_request("undo_state", timeout=0.5)
        except FLStudioError:
            if time.time() > deadline:
                raise
            moved = time.time()  # busy with a step
            continue
        if state["position"] != position:
            position, moved = state["position"], time.time()
        if position == goal or time.time() - moved > 0.5:
            return state
        time.sleep(0.02)

def move_history(steps, undo):
    """Undo (or redo) steps actions and return FL's "position/length" hint. The API
    says negative undoes, but FL 21 swapped related functions, so check which way the
    position moved (0 = most recent, higher = further back) and correct a wrong move."""
    if steps < 1:
        raise ValueError("steps must be at least 1")
    delta = -steps if undo else steps
    before = fl_request("undo_state")["position"]
    goal = max(before - delta, 0)
    fl_request("undo_move", delta=delta)
    after = history_arrived(before, goal)
    if after["position"] != before and (after["position"] > before) != undo:
        fl_request("undo_move", delta=-2 * delta)  # went the wrong way: go back past the start
        after = history_arrived(after["position"], goal)
    return after["hint"]

def undo(steps: int = 1):
    """Undo FL actions (steps; each add/remove_notes call is one). Returns FL's "position/length" (1 = latest)."""
    return move_history(steps, undo=True)

def redo(steps: int = 1):
    """Redo undone FL actions (steps). Returns FL's "position/length"."""
    return move_history(steps, undo=False)

def open_song():
    """The open project's file name, from FL's window title (no API tells it); "" before its first save"""
    refuse_if_exporting()  # the title shows the progress then
    return window_title(fl_main_window()[0]).rpartition(" - FL Studio")[0]

def open_box():
    """A message box or dialog FL has open (it holds up FL's script), or None"""
    # TFLMsgForm: a warning with its own buttons, such as saving with a trial plugin in the song
    return fl_top_window("TMsgForm") or fl_top_window("TFLMsgForm") or fl_top_window("#32770")

def save(ok: bool = False):
    """
    Save the open project over its own file (as Ctrl+S), in the background. Returns the file's name.
    ok: true only once the user said to save over this file; else it refuses a file without
    "claude" in its name.
    """
    file = open_song()
    if not file:
        raise FLStudioError("This project has no file yet, so FL would ask for a name: the user saves it once first.")
    if not ok and "claude" not in file.lower():
        raise FLStudioError(f"{file!r} is the user's own file. Ask them first; on their yes, call again with ok=true.")
    try:
        fl_request("save", timeout=30.0)
        saved = not wait_for(lambda: fl_request("unsaved"), lambda unsaved: not unsaved, 5.0)
    except FLStudioError:  # a box FL opened holds its script up
        saved = False
    if not saved:
        box = open_box()
        raise FLStudioError(f"{file!r} wasn't saved" + (f": FL Studio shows the box {window_title(box)!r}, which the "
                                                        "user has to answer." if box else ", or FL didn't answer in time."))
    return file

MIXER_TRACK_FIELDS = ("name", "volume", "volume_db", "pan", "stereo_separation", "muted", "solo",
                      "armed", "effects_enabled", "effects", "sends_to", "channels")

def get_mixer_track(track: str, fields: list[str] | None = None):
    """
    A mixer track's data.
    track: number (0 = Master; get_channel's mixer_track), or name or its start.
    fields: name volume(v: 0-1) volume_db(db) pan(p: -1..1) stereo_separation(sep) muted(mu)
      solo(so) armed(a) effects_enabled(fxon) effects(fx: {slot: plugin, "+ (off)" if off}) sends_to(sends:
      {track: level}) channels(ch: channels routed in). Default: all.
    One field returns its bare value; several a dict.
    """
    fields = unalias(fields or MIXER_TRACK_FIELDS)
    unknown = [f for f in fields if f not in MIXER_TRACK_FIELDS]
    if unknown:
        raise ValueError(f"Unknown fields {unknown}. Choose from {field_choices(MIXER_TRACK_FIELDS)}")
    data = fl_request("get_mixer_track", track=track)
    data["effects"] = {str(e["slot"]): e.get("name", e["plugin"]) + ("" if e["on"] else " (off)")
                       for e in data["effects"]}
    data["sends_to"] = {s["name"]: s["level"] for s in data["sends_to"]}
    return pick(data, fields)

def set_permissions(mouse: bool | None = None, focus: bool | None = None):
    """
    Switch what FL tools may do. Only when the user explicitly says so. mouse: clicking in
    FL (default off). focus: bringing FL to the front for a moment for shortcut keys (default
    on). Saved until changed; tools refuse what's off. Returns both.
    """
    return save_permissions(mouse=mouse, focus=focus)

def resume():
    """After the user's Esc every FL tool refuses to work: allow them again. Only once the user says to continue."""
    STOP_FILE.unlink(missing_ok=True)
    return "resumed"

def plugin_args(channel, track, slot):
    """Request args for a channel's plugin, or the effect in a mixer track's slot"""
    if bool(channel) == bool(track):
        raise ValueError("Give either channel, or track and slot")
    return {"channel": channel} if channel else {"track": track, "slot": slot}

def get_plugin_params(channel: str = "", track: str = "", slot: int | None = None, name_filter: str = "",
                      limit: int = 200):
    """
    Settings of a channel's plugin, or of the effect in a mixer track's slot (from 0):
    {param: display text, else 0-1 value}; "_more": true if cut at limit. Defaults aren't available.
    channel: as get_channel. track: as get_mixer_track. name_filter: only names containing this.
    """
    data = fl_request("get_plugin_params", timeout=30.0, name_filter=name_filter, limit=limit,
                      **plugin_args(channel, track, slot))
    params = {p["name"]: p["display"] if p["display"] is not None else p["value"] for p in data["params"]}
    if data["returned"] >= limit:
        params["_more"] = True
    return params

# A value given as display text ("-6 dB", "1.2 kHz", "Low pass") is found by probing: FL
# reports a parameter's text only for its current value, so values are set, their texts read
# and the parameter put back. Most plugins update the text at once, so probe_param tries a
# row of values in one request. Some (Vital) update it only a moment after the request: that
# row then shows the old text at every value, so LateProbe sets one value per request and
# waits for its text (texts read are reused for a call's other texts). Numbers are bracketed
# and the bracket narrowed; other texts are matched against the labels seen. The value found is
# set once more and its settled text checked: a text no value shows is refused, never replaced
# by a guess.
UNIT_PREFIXES = {"k": 1e3, "m": 1e-3, "µ": 1e-6, "u": 1e-6}
NUMBER = re.compile(r"([-+]?(?:inf|\d+(?:[.,]\d+)?|[.,]\d+))\s*([^\d\s]*)", re.IGNORECASE)
LATE_TEXT_WAIT = 1.0  # s a late plugin gets to show a value's text while its lag is unknown
LATE_TEXT_MIN = 0.3  # s the least wait for a text that doesn't change, once a lag is known
FORM = re.compile(r"[a-z]+|[#♯♭/]|(?<=\d)\.(?!\d)")  # (a dot after a number: dotted "1/16.")
DIGITS = re.compile(r"\d+(?:[.,]\d+)?")

class SameText(ValueError):
    """A parameter showed one text at every value tried"""

def number_parts(text):
    """(value in base units, unit, the step of its last digit in base units) of a display text,
    e.g. "1.25 kHz" -> (1250, "hz", 10); None if it has no number"""
    match = NUMBER.search(text or "")
    if not match:
        return None
    digits, unit, scale = match[1].replace(",", "."), match[2].lower(), 1.0
    if len(unit) > 1 and unit[0] in UNIT_PREFIXES and unit[1:] in ("hz", "s"):
        scale, unit = UNIT_PREFIXES[unit[0]], unit[1:]
    elif unit == "k":
        scale, unit = 1e3, ""
    decimals = len(digits.split(".")[1]) if "." in digits else 0
    return float(digits) * scale, unit, 10 ** -decimals * scale

def form(text):
    """What a display text says besides its first number and unit: its words and signs, and its
    other numbers ("50% right" -> ["right"], []; "1/16" -> [], [16.0]; "1/16." -> ["."], [16.0];
    "C#4" -> ["c", "#"], [])"""
    text = (text or "").lower()
    match = NUMBER.search(text)
    rest = text[:match.start()] + " " + text[match.end():] if match else text
    return FORM.findall(rest), [float(d.replace(",", ".")) for d in DIGITS.findall(rest)]

def same_form(shown, text):
    """Whether a display text has the words, signs and other numbers of the text asked for, no more
    and no fewer: "50% left" isn't "50% right" or "50%", "1/16T" or "1/16." isn't "1/16", "C#4" isn't "C4\""""
    return form(shown) == form(text)

def shows(shown, text):
    """Whether FL's display text shows the text asked for: the same number to the coarser of
    their last digits (and unit, if both have one; exactly halfway is no match: "4 st" may be a
    stepped 4, not 3.5) in the same form (same_form), or the label (or its start)"""
    want, got = number_parts(text), number_parts(shown)
    if want is None:
        return bool(shown) and shown.lower().startswith(text.lower())
    if got is None or (want[1] and got[1] and want[1] != got[1]) or not same_form(shown, text):
        return False
    if math.isinf(want[0]) or math.isinf(got[0]):
        return want[0] == got[0]
    return abs(got[0] - want[0]) < max(want[2], got[2]) / 2 * (1 - 1e-9)

class LateProbe:
    """probe(values) -> their texts, for plugins that update a text only a moment after the
    request that set it (Vital): one value per request, its text read until it changes and
    holds; a value's text is read once. The parameter is put back on exit, and its text waited
    for, so the next reader doesn't take that late text for its own."""

    def __init__(self, param, args):
        self.param, self.args = param, args
        self.original = self.original_text = None
        self.lags = []  # how long each text change took
        self.known = {}  # value -> its text
        self.late = False  # its texts come only after the request (one request showed one text)
        self.changed = False  # whether the last text_at saw the text change

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.original is None:
            return
        fl_request("set_param", param=self.param, value=self.original, **self.args)
        deadline = time.time() + LATE_TEXT_WAIT
        while self.shown() != self.original_text and time.time() < deadline:
            time.sleep(0.02)

    def shown(self):
        return fl_request("param_state", param=self.param, **self.args)["display"] or ""

    def state(self):
        """(the parameter's value now, its text now); the first read is the original to put back"""
        state = fl_request("param_state", param=self.param, exact=True, **self.args)
        if self.original is None:
            self.original, self.original_text = state["value"], state["display"] or ""
        return state["value"], state["display"] or ""

    def text_at(self, value, wait=None):
        """value's text; self.changed: whether the text shown changed to it. wait: how long a text that
        doesn't change is waited for (default: long until a lag is known)"""
        if self.original is None:
            self.state()
        old = self.shown()
        fl_request("set_param", param=self.param, value=value, **self.args)
        start = time.time()
        if wait is None:
            wait = min(LATE_TEXT_WAIT, max(LATE_TEXT_MIN, 4 * max(self.lags))) if self.lags else LATE_TEXT_WAIT
        text = self.shown()
        while text == old and time.time() - start < wait:
            time.sleep(0.02)
            text = self.shown()
        if text != old:  # (else this value shows the same text)
            self.lags.append(time.time() - start)
            # Let it hold a moment: a text that changed between requests can be an earlier value's
            hold, deadline = max(0.05, max(self.lags)), time.time() + LATE_TEXT_WAIT
            until = time.time() + hold
            while time.time() < min(until, deadline):
                time.sleep(0.02)
                later = self.shown()
                if later != text:
                    text, until = later, time.time() + hold
        self.changed = text != old
        self.known[value] = text
        return text

    def away(self, value, ok):
        """Set a value other than value whose own text shows and isn't ok(text) (a known one, else an
        end), so no text left over from an earlier value can pass the check of value; that value,
        or None if the few tried all showed an ok text. Only a text seen to change counts: one that
        didn't may still be on its way (a lag longer than the wait), so it gets the full wait."""
        now, now_text = self.state()
        known = {0.0: None, 1.0: None, self.original: self.original_text, **self.known}  # None: not read yet
        tries = [v for v, t in known.items() if v not in (value, now) and not (t and ok(t))]
        # Known texts that differ from the one shown first: a text that doesn't change takes a wait
        tries.sort(key=lambda v: 1 if known[v] is None else 2 if known[v] == now_text else 0)
        for other in tries[:3]:
            if not ok(self.text_at(other, LATE_TEXT_WAIT)) and self.changed:
                return other
        return None

    def check(self, value, ok, wait=LATE_TEXT_WAIT):
        """Set value and return its settled text; one that isn't ok(text) yet is waited for up to
        wait s more (a late text may come later than the lags seen so far, if FL is busy)"""
        shown = self.text_at(value)
        deadline = time.time() + wait
        while not ok(shown) and time.time() < deadline:
            time.sleep(0.02)
            shown = self.shown()
        self.known[value] = shown
        return shown

    def __call__(self, values):
        return [self.known[value] if value in self.known else self.text_at(value) for value in values]

def numbers_in_form(texts, text):
    """number_parts of each text in the form of the text asked for (same_form), else None"""
    return [number_parts(t) if same_form(t, text) else None for t in texts]

def closest(target, values, numbers):
    """(the value whose number is closest to target, that number), or None if none has one;
    numbers: number_parts or None"""
    found = [(abs(n[0] - target), v, n[0]) for v, n in zip(values, numbers) if n]
    return min(found)[1:] if found else None

def halve(text, target, grid, numbers, best, probe, steps=12):
    """Late plugins: bisect between the neighbouring grid values whose numbers bracket the target,
    the pair nearest the closest value (else from the closest towards a neighbour showing a label
    or another form, where the range may go on); stops once FL shows the target to its own last
    digit"""
    i = grid.index(best[0])
    if abs(numbers[i][0] - target) < numbers[i][2] / 2:
        return best[0]  # the grid already shows it
    pairs = [j for j in range(len(grid) - 1) if numbers[j] and numbers[j + 1]
             and min(numbers[j][0], numbers[j + 1][0]) <= target <= max(numbers[j][0], numbers[j + 1][0])]
    if pairs:  # (on a plateau of one shown number the closest value can be its far end)
        a = min(pairs, key=lambda j: abs(j + 0.5 - i))
        a, b = (a, a + 1) if abs(a - i) <= abs(a + 1 - i) else (a + 1, a)
    else:
        a, b = i, next((j for j in (i - 1, i + 1) if 0 <= j < len(grid) and numbers[j] is None), None)
        if b is None:
            return best[0]  # nothing brackets it (a stepped or turning parameter): the closest seen
    (a, na), b = (grid[a], numbers[a][0]), grid[b]
    for _ in range(steps):
        mid = (a + b) / 2
        parts = numbers_in_form(probe([mid]), text)[0]
        if parts is None:
            b = mid  # still a label or another form: the target is nearer a
            continue
        if abs(parts[0] - target) < abs(best[1] - target):
            best = (mid, parts[0])
        if abs(parts[0] - target) <= parts[2] / 2:
            break
        if (parts[0] - target) * (na - target) > 0:
            a, na = mid, parts[0]
        else:
            b = mid
    return best[0]

FINE_ROW = [i / 512 for i in range(513)]

def matching(text, values, texts):
    """The middle of the values whose text is the text asked for, else shows it (a label's start,
    or the number in its form), or None"""
    for match in (lambda t: t.lower() == text.lower(), lambda t: shows(t, text)):
        hits = [v for v, t in zip(values, texts) if match(t)]
        if hits:
            return hits[len(hits) // 2]
    return None

def label_value(text, values, texts, probe, late):
    """param_value for a label, or a number in a form few values show ("C#4" among note names): a
    value whose text matches, else one in a finer row (not late: that's one request)"""
    value = matching(text, values, texts)
    if value is None and not late:
        texts = probe(FINE_ROW)
        value = matching(text, FINE_ROW, texts)
    if value is None:
        raise ValueError(f"No value shows {text!r}. It shows e.g. {', '.join(dict.fromkeys(texts))[:300]}")
    return value

def param_value(text, probe, late=False):
    """The 0-1 value at which a parameter displays text; probe(values) -> their texts. late:
    probe is a LateProbe and every value tried takes a request and a wait, so fewer are tried:
    the ends first, a coarser row, then halving. Raises SameText if every value tried shows one
    text."""
    target = number_parts(text)
    size = 64 if not late else 16 if target else 32
    grid = [i / size for i in range(size + 1)]
    if late:
        ends = probe([0.0, 1.0])
        if ends[0] == ends[1]:  # (or 1's text came after the wait)
            ends[1] = probe.check(1.0, lambda shown: shown != ends[0])
        if ends[0] == ends[1]:
            raise SameText(f"This parameter shows {ends[0]!r} at 0 and at 1 (even after waiting {LATE_TEXT_WAIT:g} s "
                           "for its text): give a 0-1 value.")
        texts = ends[:1] + probe(grid[1:-1]) + ends[1:]
    else:
        texts = probe(grid)
    if len(set(texts)) == 1:
        raise SameText(f"This parameter shows {texts[0]!r} at every value tried: give a 0-1 value.")
    numbers = numbers_in_form(texts, text) if target else []
    seen = [(n[0], t) for n, t in zip(numbers, texts) if n]
    if not seen:  # a label, or a number in a form few values show
        return label_value(text, grid, texts, probe, late)
    units = {n[1] for n in numbers if n}
    if target[1] and target[1] not in units:
        raise ValueError(f"This parameter shows {texts[0]!r} to {texts[-1]!r}, not {target[1]!r}")
    if math.isinf(target[0]):  # "-inf dB": an end of the range, if it shows that
        hits = [v for v, t in zip(grid, texts) if shows(t, text)]
        if not hits:
            raise ValueError(f"No value shows {text!r} ({texts[0]!r} to {texts[-1]!r}).")
        return hits[0] if target[0] < 0 else hits[-1]
    # Out of range: only where every value tried shows such a number (a label at an end, "Off",
    # may hide more of the range; the check in text_value refuses what no value shows)
    (low, low_text), (high, high_text) = min(seen), max(seen)
    if len(seen) == len(texts) and ((target[0] < low and not shows(low_text, text))
                                    or (target[0] > high and not shows(high_text, text))):
        raise ValueError(f"This parameter shows {low_text!r} to {high_text!r}: {text!r} is out of its range.")
    best = closest(target[0], grid, numbers)
    if late:
        return halve(text, target[0], grid, numbers, best, probe)
    best, shown = best[0], any(shows(t, text) for t in texts)
    low, high = max(best - 1 / 64, 0.0), min(best + 1 / 64, 1.0)
    for _ in range(3):  # narrow around the closest value
        values = [low + (high - low) * i / 32 for i in range(33)]
        texts = probe(values)
        shown = shown or any(shows(t, text) for t in texts)
        best = (closest(target[0], values, numbers_in_form(texts, text)) or (best,))[0]
        step = (high - low) / 32
        low, high = max(best - step, 0.0), min(best + step, 1.0)
    if not shown:  # not near the closest number in its form (note names: "C4" is far from "C3")
        fine = matching(text, FINE_ROW, probe(FINE_ROW))
        best = best if fine is None else fine
    return best

def text_value(text, fast, slow):
    """find_values for one text: fast(values) -> their texts in one request; slow: LateProbe"""
    ok = lambda shown: shows(shown, text)
    refuse = lambda shown: ValueError(f"No value of {slow.param!r} shows {text!r}: the closest shows {shown!r}. "
                                      "Give a 0-1 value.")
    if not slow.late:
        try:
            value = param_value(text, fast)
        except SameText:
            slow.late = True  # a late plugin (Vital) shows the old text all through one request
        else:
            slow.lags = slow.lags or [0.0]  # its texts change within a request: no long waits
            other = slow.away(value, ok)
            shown = slow.check(value, ok, wait=0)
            if ok(shown):
                return value
            # One request at a value whose settled text differs: if it shows that text, the texts in
            # one request were right and no value shows the text asked for
            if other is not None and slow.known[other] != shown and fast([other])[0] == slow.known[other]:
                raise refuse(shown)
    # Late, or its texts in one request misled: one value per request
    value = param_value(text, slow, late=True)
    slow.away(value, ok)
    shown = slow.check(value, ok)
    if not ok(shown):
        raise refuse(shown)
    return value

def find_values(texts, param, args):
    """{text: the 0-1 value at which a plugin parameter shows it}, each checked by setting it and
    reading its settled text (the parameter is put back); ValueError if no value shows one"""
    fast = lambda values: fl_request("probe_param", param=param, values=values, **args)["texts"]
    with LateProbe(param, args) as slow:
        return {text: text_value(text, fast, slow) for text in dict.fromkeys(texts)}

def display_text(value):
    """value as a display text ("-6 dB"; also a bare number outside 0-1 given as text, "12",
    for parameters that show plain numbers), or None for a number ("0.5" too)"""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return None
    text = str(value).strip()
    try:
        return None if 0 <= float(text) <= 1 else text
    except ValueError:
        return text

def resolve_values(values, param, args):
    """0-1 values as given, or the ones for display texts (find_values: each text looked up once)"""
    texts = [display_text(value) for value in values]
    if any(text is None and not 0 <= float(value) <= 1 for value, text in zip(values, texts)):
        raise ValueError("A number value must be 0-1; give FL's display text (e.g. \"-6 dB\") otherwise")
    found = find_values([text for text in texts if text is not None], param, args)
    return [float(value) if text is None else found[text] for value, text in zip(values, texts)]

def set_plugin_param(param: str, value: float | str, channel: str = "", track: str = "", slot: int | None = None):
    """
    Set a parameter of a channel's plugin, or of the effect in a mixer track's slot (from 0).
    param: name or its start (as get_plugin_params), or index. value: 0-1, or the text FL
    shows, e.g. "-6 dB", "1.2 kHz", "50%", "Low pass" (found by trying values; a few seconds for
    plugins that show texts late, like Vital; refused if no value shows it).
    channel: as get_channel. track: as get_mixer_track. Returns the text FL shows (else the 0-1 value),
    with a warning if it isn't the text asked for.
    """
    args = plugin_args(channel, track, slot)
    target = resolve_values([value], param, args)[0]
    read = lambda: fl_request("param_state", param=param, **args)
    before = read()
    fl_request("set_param", param=param, value=target, **args)
    # Some plugins (Vital) update the text a moment later
    data = wait_for(read, lambda d: d["display"] != before["display"] or abs(before["value"] - target) < 1e-6, 1.0)
    shown = data["display"] if data["display"] is not None else data["value"]
    text = display_text(value)
    if text is not None and not shows(data["display"] or "", text):
        return with_warnings(shown, [f"FL shows {shown!r} after the set, not {text!r}."])
    return shown

def current_preset(args):
    """The plugin's current preset name, which FL updates just after a preset request returns"""
    time.sleep(0.1)
    return fl_request("preset", **args)["current"]

def change_preset(steps: int = 1, name: str = "", channel: str = "", track: str = "", slot: int | None = None):
    """
    Change the preset of a channel's plugin or of the effect in a mixer track's slot (from 0):
    steps forward (negative: back), or to the one called name (or its start; only plugins
    that name their presets). channel: as get_channel. track: as get_mixer_track.
    Returns the preset's name ("" if FL has none). FL renames a VST's channel after its preset.
    """
    args = plugin_args(channel, track, slot)
    if channel:  # the channel may be renamed after its preset: keep to its index
        args["channel"] = str(fl_request("get_channel", channel=channel, fields=[])["index"])
    if not name:
        fl_request("preset", steps=steps, **args)
        return current_preset(args)
    info = fl_request("preset", names=True, **args)
    names = [n.lower() for n in info["names"]]
    query = name.strip().lower()
    matches = ([i for i, n in enumerate(names) if n == query] or [i for i, n in enumerate(names) if n.startswith(query)]
               or [i for i, n in enumerate(names) if query in n])
    if not matches:
        raise ValueError(f"No preset {name!r}. Presets: {', '.join(n for n in info['names'] if n)[:400]}")
    target, current = matches[0], info["current"].lower()
    if names.count(current) != 1:  # no preset chosen yet, or a name used twice: step to a known one
        fl_request("preset", steps=1, **args)
        current = current_preset(args).lower()
    if names.count(current) == 1:
        forward = (target - names.index(current)) % len(names)
        fl_request("preset", steps=forward if forward <= len(names) / 2 else forward - len(names), **args)
    return current_preset(args)

def color_value(color):
    """FL's color int from "#RRGGBB" (or "RRGGBB", "0xRRGGBB")"""
    text = str(color).strip().lstrip("#")
    text = text[2:] if text.lower().startswith("0x") else text
    if not re.fullmatch(r"[0-9a-fA-F]{6}", text):
        raise ValueError(f'color must be like "#FF8800", not {color!r}')
    return int(text, 16)

def hex_color(value):
    """FL's color int (0xRRGGBB) as "#RRGGBB" """
    return f"#{value:06X}"

def set_values(cmd, given, renamed=None, **ids):
    """Send a set_* request with the given values (None = unchanged; color as "#RRGGBB") and
    return just those values as FL now has them (renamed: request key -> result key)"""
    given = {k: v for k, v in given.items() if v is not None}
    if not given:
        raise ValueError("Nothing to change")
    data = fl_request(cmd, **ids, **{k: color_value(v) if k == "color" else v for k, v in given.items()})
    switched = lambda now: all(now[k] == v for k, v in given.items() if k in ("muted", "solo"))
    if not switched(data):  # FL switches these a moment later
        number = data.get("index", data.get("track"))  # (the name may have changed)
        data = wait_for(lambda: fl_request(cmd, **{k: number for k in ids}), switched, 1, every=0.05)
    data["color"] = hex_color(data["color"])
    if isinstance(data.get("sends_to"), list):
        data["sends_to"] = {s["name"]: s["level"] for s in data["sends_to"]}
    return pick(data, [(renamed or {}).get(k, k) for k in given])

def set_channel(channel: str, name: str | None = None, color: str | None = None, volume: float | None = None,
                db: float | None = None, pan: float | None = None, muted: bool | None = None,
                solo: bool | None = None, track: str | None = None):
    """
    Change a channel; give only what to change. channel: as get_channel.
    color: "#RRGGBB". volume: 0-1 fader, or db in dB. pan: -1..1.
    track: mixer track to route it to (as get_mixer_track), or "free": as FL's Ctrl+L, to a free
    track named and colored after the channel.
    Returns the changed values as FL now has them (one value bare).
    """
    warnings = []
    given = dict(name=name, color=color, volume=volume, db=db, pan=pan, muted=muted, solo=solo)
    if track is not None and str(track).strip().lower() == "free":
        free = assign_free_mixer_track(channel, warnings)
        if not any(v is not None for v in given.values()):
            return with_warnings(free, warnings)
        track = None
    given["mixer_track"] = track
    result = set_values("set_channel", given, {"db": "volume_db"}, channel=channel)
    return with_warnings(result, warnings)

def set_mixer_track(track: str, name: str | None = None, color: str | None = None, volume: float | None = None,
                    db: float | None = None, pan: float | None = None, sep: float | None = None,
                    muted: bool | None = None, solo: bool | None = None, armed: bool | None = None,
                    fx_on: bool | None = None, sends: dict | None = None, slot_mix: dict | None = None,
                    slot_on: dict | None = None):
    """
    Change a mixer track; give only what to change. track: as get_mixer_track.
    color: "#RRGGBB". volume: 0-1 fader (0.8 = 0 dB), or db in dB. pan, sep: -1..1.
    fx_on: the track's effect slots switch. sends: {track: 0-1 level, true (route) or false
    (unroute)}. slot_mix: {slot: 0-1 effect mix}. slot_on: {slot: bool}.
    Returns the changed values as FL now has them (one value bare).
    """
    given = dict(name=name, color=color, volume=volume, db=db, pan=pan, sep=sep, muted=muted, solo=solo,
                 armed=armed, fx_on=fx_on, sends=sends, slot_mix=slot_mix, slot_on=slot_on)
    return set_values("set_mixer_track", given, {"db": "volume_db", "sep": "stereo_separation",
                                                 "fx_on": "effects_enabled", "sends": "sends_to"}, track=track)

def set_pattern(pattern: str = "", clone: bool = False, name: str | None = None, color: str | None = None):
    """
    Rename/recolor a pattern, or a new clone of it (clone: FL puts it after the pattern), or
    without pattern a new empty one; a new one becomes the active pattern.
    pattern: number, or name or its start. color: "#RRGGBB". Returns {pattern, name}.
    """
    if pattern and not clone and name is None and color is None:
        raise ValueError("Nothing to change")
    return fl_request("set_pattern", pattern=pattern or None, clone=clone, name=name,
                      color=None if color is None else color_value(color))

def set_playlist_track(track: str, name: str | None = None, color: str | None = None, muted: bool | None = None,
                       solo: bool | None = None):
    """
    Change a playlist track; give only what to change. track: number (1 = first), or name or
    its start. color: "#RRGGBB". Returns the changed values as FL now has them (one value bare).
    """
    return set_values("set_playlist_track", dict(name=name, color=color, muted=muted, solo=solo), track=track)

# --- Playlist clips with the mouse (only while the user allows it) --------------
# No API places or deletes clips, so FL's draw tool does it. Positions come from FL,
# not from pictures: the playlist's child windows bound the grid, FL's hint bar names
# the time ("bar:step:tick") or the track under the mouse, and the target track is
# renamed for the moment so its row can be found by name. Before each click the window
# under it must be the playlist, the hint must show the target time and the track
# column the target track.
HINT_TIME = re.compile(r"^(\d+):(\d+):(\d+)$")
ROW_TOKEN = "@mcp-target@"
TRACK_MODE = re.compile(r" \((Instrument|Audio) track\)$")

def track_hint(text):
    """(name, mode) from FL's hint over a playlist track's name: an instrument (or audio) track's
    name is followed by " (Instrument track)" (mode "instrument"); mode None for a plain track"""
    found = TRACK_MODE.search(text)
    return (text[:found.start()], found.group(1).lower()) if found else (text, None)

VK_P = 0x50  # the playlist's draw tool
EETOOL_PENCIL = 0  # midi.EETool_Pencil

def draw_tool():
    """The playlist's draw tool: FL's API (playlist.selectTool), the P key where it fails"""
    try:
        fl_request("ui", tool=EETOOL_PENCIL)
    except FLStudioError:
        press_keys(VK_P)

def song_bars():
    """The open song's bars (flp.Bars), from FL"""
    return flp.Bars(fl_request("song_bars"))

def hint_ticks(text, ppq, bars):
    """Ticks from the song start for a hint like "21:12:05" (bar:16th step:tick), else None"""
    match = HINT_TIME.match(text)
    return None if match is None else bars.span(int(match[1]))[0] + (int(match[2]) - 1) * ppq // 4 + int(match[3])

def playlist_layout():
    """(the playlist form, its grid rect (left, top, right, bottom) with the ruler, the x of the
    track names column), from FL's child windows: a scroller spans the grid's width above it
    and a scroll bar runs down its right side"""
    main = fl_main_window()[0]
    form = next((hwnd for hwnd, cls, title, _, visible in child_windows(main)
                 if cls == "TEventEditForm" and title.startswith("Playlist") and visible), None)
    if form is None:
        raise FLStudioError("FL Studio's playlist isn't showing.")
    inner = [(cls, rect) for _, cls, _, rect, visible in child_windows(form) if visible]
    scroller = next((rect for cls, rect in inner if cls == "TQuickScroller"), None)
    scroll_bars = sorted((rect for cls, rect in inner if cls == "TNumBar"), key=lambda rect: rect[0])
    if scroller is None or not scroll_bars:
        raise FLStudioError("Couldn't find the playlist's grid (FL Studio's layout differs from what's expected).")
    left, right = scroller[0], scroller[2]
    # With the picker panel showing, its scroll bar is the first one, left of the track names
    names_x = (scroll_bars[0][2] + left) // 2 if len(scroll_bars) > 1 else left - 100
    return form, (left, scroller[3], right, scroll_bars[-1][3]), names_x

SNAP_BUTTON = "Snap to grid"  # the playlist caption's snap button (its hint)
# Its menu (sizes at 100% scaling; None: a separator block). Main, then the items in midi.Snap_* order
SNAP_MENU = ("main", None, "line", "cell", None, "none", "1/6 step", "1/4 step", "1/3 step", "1/2 step", "step",
             "1/6 beat", "1/4 beat", "1/3 beat", "1/2 beat", "beat", "bar", None, "events", "markers")
SNAP_ITEMS = {"main": -1, "none": 3, "1/6 step": 4, "1/4 step": 5, "1/3 step": 6, "1/2 step": 7, "step": 8, "1/2 beat": 12, "beat": 13}
SNAP_NONE, SNAP_STEP = SNAP_ITEMS["none"], SNAP_ITEMS["step"]
SNAP_MENU_SLACK = 12  # px its height may differ by (FL versions, themes) and still be read
# FL's popup menus don't grow evenly with their scaling (measured px)
MENU_SIZES = {1: {"r": 19, "h": 16, "s": 7, "b": 2}, 1.25: {"r": 22, "h": 19, "s": 9, "b": 2},
              1.5: {"r": 25, "h": 22, "s": 9, "b": 2}, 1.75: {"r": 31, "h": 25, "s": 11, "b": 2},
              2: {"r": 34, "h": 28, "s": 13, "b": 3}, 2.5: {"r": 45, "h": 34, "s": 17, "b": 4},
              3: {"r": 54, "h": 45, "s": 19, "b": 4}}
CIRCLE_X = 9.2  # px (100%) into a menu: the middle of its items' circles
MENU_EDGE_XS = 3, 4  # px into a menu: right of its border and left of its items' icons, one or both at any scaling
CAPTION, RACK_CAPTION = 23.1, 26  # the height of FL's window captions and of the channel rack's, at 100%
menu_scales = {}  # {FL's main window: the scaling of its menus}, once one was read

def drawn_scale(size, usual):
    """The scaling (1 = 100%) FL draws something at that is size px high, usual px at 100%"""
    scale = size / usual
    step = round(scale * 4) / 4  # FL's own options (bigger than 100%) and Windows' usual ones
    return step if abs(step - scale) <= 0.04 else scale

def window_scale(form):
    """The scaling FL draws a window of its own at (1 = 100%), told by its caption: FL's Main GUI scaling option, or
    the main monitor's scaling when FL started, on every monitor"""
    found = next(((hwnd, rect) for hwnd, cls, _, rect, visible in child_windows(form)
                  if cls == "TNewCaption" and visible), None)
    if found is None:
        return window_dpi(form) / 96
    caption, (_, top, _, bottom) = found
    return drawn_scale(bottom - top, RACK_CAPTION if class_name(parent_window(caption)) == "TStepSeqForm" else CAPTION)

def menu_made_of(runs, sizes):
    """Whether a menu's color runs (color_runs near its left edge) are rows, headers and separators of these sizes"""
    fits = []
    for above, (start, end, _), below in zip(runs, runs[1:], runs[2:]):
        size = end - start
        if size < 12 or size == sizes["h"]:  # (< 12: a separator's line, or what's left of one beside the lit row)
            continue
        size -= sum(run[1] - run[0] == 1 for run in (above, below)) * (sizes["s"] - 1) // 2
        fits.append(size >= sizes["r"] and size % sizes["r"] == 0)
    # (the left column of a menu with two can end above the menu's bottom)
    return bool(fits) and (all(fits) or len(fits) > 3 and all(fits[:-1]))

def menu_scale():
    """The scaling FL draws its popup menus at (1 = 100%): FL has an option for it, usually the same as its windows'.
    Told by the open menu (the first one opened, drawn), once while FL runs."""
    main = fl_main_window()[0]
    if main in menu_scales:
        return menu_scales[main]
    usual, menus = window_scale(main), popups()
    left, top, _, bottom = window_rect(menus[-1]) if menus else (0, 0, 0, 0)
    for x in MENU_EDGE_XS if menus else ():
        runs = color_runs(screen_colors(left + x, range(top, bottom)))
        fits = [scale for scale, sizes in MENU_SIZES.items() if menu_made_of(runs, sizes)]
        if fits:
            menu_scales[main] = min(fits, key=lambda scale: abs(scale - usual))
            return menu_scales[main]
    return usual

def menu_px(parts):
    """The height in px of these parts of an FL popup menu together: r a row, h a section header, s a
    separator, b its top or bottom border"""
    scale = menu_scale()
    sizes = MENU_SIZES[min(MENU_SIZES, key=lambda known: abs(known - scale))]
    return sum(sizes[part] for part in parts)

def row_middle(above):
    """The middle of a popup menu's row, px below the menu's top; above: the parts above it (menu_px)"""
    return menu_px(above) + menu_px("r") / 2

def item_parts(items):
    """menu_px's parts of a menu with these items (None: a separator)"""
    return "b" + "".join("s" if item is None else "r" for item in items) + "b"

VIEW_LOG = Path(__file__).resolve().parent / "logs" / "playlist_view.log"
VIEW_LOG_MAX = 300_000  # bytes; then it becomes playlist_view.log.1

def view_log(message):
    """A line in logs\\playlist_view.log (ruler reads, scrolls and zooms of the playlist mouse
    tools, by process id), so a failure can be traced afterwards. Opened per line: more than one
    server may write it (a file kept open can't be rotated on Windows). Never stdout: it carries
    the MCP messages."""
    try:
        if VIEW_LOG.stat().st_size > VIEW_LOG_MAX:
            VIEW_LOG.replace(VIEW_LOG.with_suffix(".log.1"))
    except OSError:  # no log yet, or another server has it open this moment
        pass
    try:
        VIEW_LOG.parent.mkdir(exist_ok=True)
        with VIEW_LOG.open("a", encoding="utf-8") as log:
            log.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {os.getpid()} {message}\n")
    except OSError:  # only a trace: never fail a tool over it
        pass

GLIDE = 0.3  # s FL glides to another zoom or time (0.19-0.27 measured): a ruler read during it is wrong

def zoom_view(steps):
    """Zoom the playlist in (> 0) or out by FL's zoom steps and wait until it's there"""
    view_log(f"zoom {steps:+}")
    fl_request("playlist_view", zoom=steps)
    time.sleep(GLIDE)

def scroll_view(bar, wait=GLIDE):
    """Scroll the playlist so a bar (1 = song start) is at its left edge. FL scrolls by bars as long as
    the song's first settings say (ppb), whatever the time signatures."""
    view_log(f"scroll to bar {bar}")
    fl_request("playlist_view", bar=bar)
    time.sleep(wait)

def menu_highlight(rect):
    """(top, bottom) of an open FL popup menu's highlighted row (the dark run down its right edge),
    or None"""
    _, top, right, bottom = rect
    scale = menu_scale()
    x = right - round(6 * scale)
    color = screen_grab(x, top, x + 1, bottom)
    light = [sum(color(x, y)) for y in range(top, bottom)]
    usual = max(set(light), key=light.count)
    runs, run = [], []
    for i, value in enumerate(light):
        if value < usual * 0.7:
            if run and i != run[-1] + 1:
                runs.append(run)
                run = []
            run.append(i)
    if run:
        runs.append(run)
    runs = [r for r in runs if len(r) >= 6 * scale]
    return (top + runs[0][0], top + runs[0][-1]) if len(runs) == 1 else None

def menu_item(rect, items):
    """(middle, item) of the highlighted row of an open FL popup menu: its middle below the menu's top, None if
    there's none; item None if it isn't one of items (the menu's rows from the top, None for a separator)"""
    band = menu_highlight(rect)
    if band is None:
        return None, None
    middle, parts = (band[0] + band[1]) / 2 - rect[1], item_parts(items)
    return middle, next((item for i, item in enumerate(items, 1) if item is not None
                         and menu_px(parts[:i]) <= middle < menu_px(parts[:i + 1])), None)

def chosen_item(rect, items):
    """(middle, item) of the item whose circle is filled in an open FL popup menu, as menu_item; Nones if it isn't
    exactly one. The highlight can't tell it where the menu has no room beside its button: it opens under the mouse."""
    parts = item_parts(items)
    rows = [(menu_px(parts[:i]) + menu_px("r") / 2, item) for i, item in enumerate(items, 1) if item is not None]
    circles, backs = (screen_colors(x, [rect[1] + middle for middle, _ in rows])
                      for x in (rect[0] + CIRCLE_X * menu_scale(), rect[2] - round(6 * menu_scale())))
    filled = [row for row, circle, back in zip(rows, circles, backs) if abs(sum(circle) - sum(back)) > TEXT_CONTRAST]
    return filled[0] if len(filled) == 1 else (None, None)

def menu_like(size, menu):
    """Whether a popup menu's size (px) is about that of menu: (width at 100%, menu_px's parts)"""
    scale = menu_scale()
    return abs(size[0] - menu[0] * scale) <= 40 * scale and abs(size[1] - menu_px(menu[1])) <= 40 * scale

def hint_at(x, y, clear=None):
    """FL's hint with the mouse at (x, y), once two reads agree (it can lag a mouse move); clear:
    uncovered's, if given"""
    if clear is not None:
        clear(x, y)
    hover(x, y)
    text = fl_request("hint")["hint"].strip()
    for _ in range(4):
        again = fl_request("hint")["hint"].strip()
        if again == text:
            break
        text = again
    return text

NO_HINT = "..."  # in FL's hint bar until FL writes one there

def fresh_hint(x, y, clear=None):
    """The hint FL writes for (x, y), as soon as it's there (about 5 ms after the mouse): the bar gets NO_HINT
    first, so one from before can't be taken for it. "" where FL writes none. clear: uncovered's, if given"""
    x, y = int(x), int(y)
    if clear is not None:
        clear(x, y)
    if mouse_spot() == (x, y):  # moving onto it again is no move for FL: from the pixel beside it
        fresh_hint(x + 1, y)
    fl_request("ui", hint=NO_HINT)
    mouse_to(x, y)
    text, deadline = NO_HINT, time.perf_counter() + 0.3
    while time.perf_counter() < deadline:
        last, text = text, fl_request("hint")["hint"].strip()
        if text == last != NO_HINT:
            return text
    return "" if text == NO_HINT else text

class PlaylistMouse:
    """FL in front, the playlist scrolled to a time and track, the target track renamed to
    ROW_TOKEN, covering FL windows hidden as needed; everything (zoom too) is put back on exit"""

    def __init__(self, track, ticks=0, pattern=None, warnings=None):
        """ticks: the time. warnings: a list to add problems to (some only show up on exit)"""
        self.track, self.ticks, self.pattern = track, ticks, pattern
        self.warnings = [] if warnings is None else warnings
        self.unread_steps = 0  # zoom steps sent since the ruler was last read (put_zoom_back)
        self.edited = False  # whether the user may have changed the song during a pause (pause_point)

    def __enter__(self):
        require("mouse", "focus")
        target = fl_request("set_playlist_track", track=self.track)
        self.track, self.name = target["track"], target["name"]
        self.exits = Exits()
        try:
            self.exits.enter_context(fl_in_front(self.warnings))
            self.exits.enter_context(cursor_kept())
            self.bars = song_bars()
            view = fl_request("playlist_view", track=self.track, pattern=self.pattern, draw=self.pattern is not None)
            self.exits.callback(fl_request, "playlist_view", bar=view["vis_bar"], pattern=view["pattern"])
            self.ppq, self.ppb = view["ppq"], view["ppb"]
            # The time a bar in from the left edge (scroll_view's bars)
            fl_request("playlist_view", bar=max(1, self.ticks // self.ppb))
            fl_request("set_playlist_track", track=self.track, name=ROW_TOKEN)
            self.exits.callback(self.restore_name)
            self.form, self.grid, self.names_x = playlist_layout()
            view_log(f"start: track {self.track}, {self.ticks} ticks, the user's bar {view['vis_bar']}, grid {self.grid}, "
                     f"bars {self.bars.changes}")
            self.clear = self.exits.enter_context(uncovered(self.form, self.warnings))
            # Runs while covering windows are still hidden: it reads the ruler
            self.exits.callback(self.put_zoom_back)
            # A hint left from before (this track's name, say) would fool row(): clear it
            fl_request("ui", hint="")
        except BaseException:
            self.exits.close()
            raise
        return self

    def __exit__(self, kind, error, _):
        if kind:
            view_log(f"failed: {kind.__name__}: {error}")
        try:
            self.exits.close()
        except BaseException as exit_error:
            view_log(f"putting the view back failed: {type(exit_error).__name__}: {exit_error}")
            raise
        finally:
            view_log("done" + "".join(f"; warning: {w}" for w in self.warnings))

    def restore_name(self):
        """The target track's own name again while it has the token (rows can't be found by name
        after this). A track linked to a channel since has the channel's name: renaming it would
        rename the channel and its mixer track too."""
        if fl_request("set_playlist_track", track=self.track)["name"] != ROW_TOKEN:
            return
        default = self.name == f"Track {self.track}"
        fl_request("set_playlist_track", track=self.track, name="" if default else self.name)

    def hint(self, x, y):
        return fresh_hint(x, y, self.clear)

    def stable_hint(self, x, y):
        """hint, read again while it's empty (as for a moment after a menu closed)"""
        return wait_for(lambda: self.hint(x, y), bool, 0.6, every=0.02)

    def hint_like(self, x, y, fits):
        """stable_hint, read again for a moment while fits(hint) is False: just after a click or a menu it can
        still be about the spot before"""
        return wait_for(lambda: self.stable_hint(x, y), fits, 0.3, every=0.03)

    def x_of(self, ticks):
        """The x of a time in the grid (a tick's first pixel), from the times read on the ruler at
        three spots (once). The three must fit one scale: a hint FL hadn't rewritten yet for a
        spot gives a wrong one, and a wrong scale sends scrolls and zooms far off."""
        if not hasattr(self, "x_ticks"):
            left, top, right, _ = self.grid
            for attempt in range(3):
                if attempt:
                    fl_request("ui", hint="")  # a stale hint may have been read
                    time.sleep(0.2)
                xs = [left + (right - left) * share for share in (0.1, 0.5, 0.9)]
                read = self.ruler_times(xs, top + 8)
                fits = None not in read and read[0] < read[1] < read[2]
                if fits:
                    per_tick = (xs[2] - xs[0]) / (read[2] - read[0])
                    if per_tick >= 1.5:
                        # A tick spans pixels (zoomed in far): where each read tick starts, else up to a tick off
                        xs = [self.tick_start(x, seen, top + 8, per_tick) for x, seen in zip(xs, read)]
                        per_tick = (xs[2] - xs[0]) / (read[2] - read[0])
                    # The middle time where the outer two put it, to about a pixel
                    fits = abs(xs[0] + (read[1] - read[0]) * per_tick - xs[1]) <= 2
                view_log(f"ruler at x {[round(x) for x in xs]}: ticks {read}"
                         + (f", {per_tick:.4f} px a tick" if fits else ", don't fit one scale"))
                if fits:
                    break
            else:
                raise FLStudioError("Couldn't read the playlist's time scale from FL's hint bar (ticks "
                                    f"{read} at x {[round(x) for x in xs]}).")
            self.x_ticks = (xs[0], read[0], per_tick)
            self.last_scale, self.unread_steps = per_tick, 0  # for put_zoom_back
        x0, t0, per_tick = self.x_ticks
        return x0 + (ticks - t0) * per_tick

    def ruler_times(self, xs, y):
        """The times (ticks, None where not a time) FL's hint shows on the ruler at xs, once three
        rounds agree (FL animates zooms and scrolls)"""
        reads = []
        for _ in range(40):
            reads.append([hint_ticks(self.hint(x, y), self.ppq, self.bars) for x in xs])
            if len(reads) >= 3 and reads[-1] == reads[-2] == reads[-3]:
                return reads[-1]
            time.sleep(0.04)
        raise FLStudioError("The playlist's view kept moving (zoom or scroll).")

    def tick_start(self, x, seen, y, per_tick):
        """The first pixel of the tick the ruler shows at x (a tick spans pixels, zoomed in far)"""
        x = round(x)
        for _ in range(math.ceil(per_tick) + 1):  # at most a tick's width
            if hint_ticks(self.hint(x - 1, y), self.ppq, self.bars) != seen:
                break
            x -= 1
        return x

    def per_tick(self):
        """Pixels per tick, read from the ruler again (after a zoom or scroll)"""
        self.__dict__.pop("x_ticks", None)
        self.x_of(0)
        return self.x_ticks[2]

    def snap_menu(self):
        """Open the playlist's own snap menu (its caption's "Snap to grid" button); returns (the
        menu's rect, the chosen row's middle below its top, the item there: midi.Snap_* for
        none to step, -1 for Main, None for others). The button is found by its hint once."""
        if not hasattr(self, "snap_xy"):
            left, top, _, _ = window_rect(self.form)
            scale = window_scale(self.form)
            spots = [(left + round(27 * scale), top + round(3 * scale))]
            spots += [(x, top + round(dy * scale)) for dy in (3, 8) for x in range(left + 4, left + round(140 * scale), 3)]
            self.hint(self.grid[0] + 20, self.grid[1] + 20)  # a toolbar button writes its hint only as the mouse comes onto it
            self.snap_xy = next((spot for spot in spots if self.hint(*spot) == SNAP_BUTTON), None)
            if self.snap_xy is None:
                raise FLStudioError("Couldn't find the playlist's snap button.")
        click(*self.snap_xy)
        opened = wait_for(popups, bool, 1.5)
        if len(opened) != 1:
            close_boxes()
            raise FLStudioError("The playlist's snap menu didn't open.")
        time.sleep(0.2)  # drawn
        rect = window_rect(opened[0])
        if abs(rect[3] - rect[1] - menu_px(item_parts(SNAP_MENU))) > SNAP_MENU_SLACK * menu_scale():
            close_boxes()
            raise FLStudioError("The playlist's snap menu isn't as expected; nothing changed.")
        middle, item = chosen_item(rect, SNAP_MENU)
        if middle is None:
            close_boxes()
            raise FLStudioError("Couldn't see which snap the playlist has.")
        return rect, middle, SNAP_ITEMS.get(item)

    def snap(self, mode):
        """Snap the playlist to mode (midi.Snap_*: 3 none ... 8 step) with its own snap menu (the
        API sets only the main snap, which the playlist follows only when its snap is Main); the
        user's item is put back on exit (a click on the row that was chosen). Home + Down per
        item picks (no API picks a menu item; ui.down moves)."""
        _, middle, item = self.snap_menu()
        if item == mode:
            close_boxes()
            return

        def put_back():
            try:  # a failure only warns: it mustn't undo a finished clip
                close_boxes()
                menu = self.snap_menu()[0]
                click((menu[0] + menu[2]) // 2, menu[1] + middle)
                closed = menus_closed()
            except FLStudioError:
                closed = False
            if not closed:
                close_boxes()
                self.warnings.append("Couldn't put the playlist's snap back; pick it again in its caption.")
        press_keys(VK_HOME)  # Main
        time.sleep(0.05)
        menu_keys(["down"] * mode)  # the items after Main: Line, Cell, (none), 1/6 step, ... in midi.Snap_* order
        press_keys(VK_RETURN)
        menus_closed()
        self.exits.callback(put_back)
        now = self.snap_menu()[2]
        close_boxes()
        if now != mode:
            raise FLStudioError("Couldn't set the playlist's snap.")

    def x_at(self, ticks):
        """x (rounded) of a time on the grid, scrolled into view first when it's off it (scroll_to).
        Time 0 sits on the grid's left edge (FL shows nothing before it): 2 px in, where its
        point's hint still shows."""
        low, high = self.grid[0] + 2, self.grid[2] - 2
        x = self.x_of(ticks)
        if not low <= x <= high:
            self.scroll_to(ticks)
            x = self.x_of(ticks)
        if low - 6 <= x < low and ticks * self.x_ticks[2] < 6:
            return low
        if not low <= x <= high:
            raise FLStudioError(f"Couldn't scroll the playlist to {tick_text(ticks, self.ppq, self.bars)} at this "
                                "zoom; make it wider.")
        return round(x)

    def x_mid(self, ticks):
        """x (rounded) of a tick's middle, scrolled into view like x_at: where FL adds an automation
        point and where its hint shows (that area starts at the tick's first pixel and spans about a
        tick, so the rounded x of the tick can be a pixel short, zoomed in)"""
        x = self.x_at(ticks)
        if self.x_of(ticks + 0.5) > self.grid[2] - 2:  # the tick's start is in view, its middle isn't
            self.scroll_to(ticks)
            x = self.x_at(ticks)
        return max(x, round(self.x_of(ticks + 0.5)))  # max: x_at keeps time 0 2 px inside the grid

    def nudged(self, x, ticks_off):
        """x moved by a number of ticks (at least a pixel)"""
        move = ticks_off * self.x_ticks[2]
        return round(x + (move if abs(move) >= 1 else math.copysign(1, move)))

    def aim(self, ticks, x, y):
        """x where FL's hint at (x, y) shows that time (the ruler's reading can be a tick off far
        zoomed in)"""
        for _ in range(4):
            shown = hint_ticks(self.stable_hint(x, y), self.ppq, self.bars)
            if shown is None or abs(shown - ticks) * self.x_ticks[2] < 0.5:
                break
            x = self.nudged(x, ticks - shown)
        return x

    def bar_left(self, ticks):
        """The bar (0 = the song's first) to put at the grid's left edge so a time shows, the bar
        before its own when both fit; None where a bar is wider than the grid"""
        span = (self.grid[2] - self.grid[0]) / self.x_ticks[2]  # ticks the grid shows
        margin = max(6 / self.x_ticks[2], span * 0.05)
        bar = ticks // self.ppb
        # Zoomed far out the margin can span bars: then a bar further left keeps the time clear of it
        for left in (min(bar - 1, int((ticks - margin) // self.ppb)), bar):
            if left >= 0 and left * self.ppb + margin <= ticks <= left * self.ppb + span - margin:
                return left
        return 0 if ticks < margin else None

    def scroll_to(self, ticks):
        """Scroll so a time shows, by whole bars (FL's API); where a bar is wider than the grid,
        scroll_fine, after reading the scale again (a misread one would zoom FL far off)"""
        left = self.bar_left(ticks)
        if left is None:
            was = self.x_ticks[2]
            self.per_tick()
            view_log(f"to {ticks} ticks: a bar is wider than the grid at {was:.4f} px a tick; read again: "
                     f"{self.x_ticks[2]:.4f}")
            left = self.bar_left(ticks)
        if left is None:
            return self.scroll_fine(ticks)
        scroll_view(left + 1, wait=0)
        if not self.arrived(left):
            time.sleep(GLIDE)
            self.per_tick()
            self.bar_x = self.x_of(left * self.ppb)

    def arrived(self, left):
        """Whether the view gets to where a scroll by whole bars puts it: a bar's start goes to the same x
        each time (bar_x, read after the first scroll) and the scale stays, so two spots on the ruler tell. Then
        that's its scale (x_of), without reading it again."""
        if not hasattr(self, "bar_x"):
            return False
        start, per_tick, y = left * self.ppb, self.x_ticks[2], self.grid[1] + 8
        width = self.grid[2] - self.grid[0]

        def there(x):
            shown = hint_ticks(self.hint(x, y), self.ppq, self.bars)
            return shown is not None and abs(self.bar_x + (shown + 0.5 - start) * per_tick - x) <= 1.5 + per_tick / 2
        if not wait_for(lambda: all(there(self.grid[0] + round(width * share)) for share in (0.1, 0.9)), bool, 1, every=0.01):
            view_log(f"not where a scroll to bar {left + 1} puts it: read again")
            return False
        self.x_ticks = (self.bar_x, start, per_tick)
        return True

    def scroll_fine(self, ticks):
        """Show a time where no whole-bar scroll can (a bar wider than the grid): zoom out, scroll
        by bars so the view's middle lands near it, zoom back in (FL zooms about the middle)"""
        width, now = self.grid[2] - self.grid[0], self.x_ticks[2]

        def nearest(span):  # (the bar to put at the left edge, how far the middle is then from the time)
            left = max(0, round((ticks - span / 2) / self.ppb))
            return left, abs(ticks - left * self.ppb - span / 2)
        span = width / now  # ticks the grid shows now
        # Zoom steps after which a whole-bar scroll puts the view's middle within 30% of a grid of the
        # time, so zooming back in (about the middle) shows it
        steps = next((k for k in range(1, MAX_ZOOM) if nearest(span * ZOOM_STEP ** k)[1] < span * 0.3), None)
        if steps is None:
            raise FLStudioError(f"Couldn't scroll the playlist to {tick_text(ticks, self.ppq, self.bars)}.")
        self.make_room(steps, now)
        self.zoom(-steps)
        out = self.per_tick()
        taken = round(math.log(now / out, ZOOM_STEP))  # FL may zoom out less (where the whole song fits)
        scroll_view(nearest(width / out)[0] + 1)
        if taken:
            self.zoom(taken)
        after = self.per_tick()
        view_log(f"fine scroll to {ticks} ticks: {now:.4f} px a tick, {steps} steps out to {out:.4f}, "
                 f"{taken} back in to {after:.4f}")
        if abs(after / now - 1) > 0.03:
            raise FLStudioError(f"The playlist's zoom changed while scrolling it ({now:.3f} px a tick before, "
                                f"{after:.3f} after; {steps} zoom steps out, {taken} back in).")

    def make_room(self, steps, per_tick):
        """Before zooming out steps from per_tick: FL zooms about the view's middle and won't show
        time before 0 (it zooms out less instead), so scroll far enough from time 0 first (always,
        when the view's left edge isn't known)"""
        room = (ZOOM_STEP ** steps - 1) / 2 * (self.grid[2] - self.grid[0]) / per_tick  # ticks added each side
        if hasattr(self, "x_ticks"):
            x0, t0, _ = self.x_ticks
            if t0 + (self.grid[0] - x0) / per_tick >= room:  # the ticks at the view's left edge
                return
        scroll_view(math.ceil(room / self.ppb) + 1)

    def zoom(self, steps):
        """zoom_view, keeping the zoom from before the first one and the steps not yet read on
        the ruler, for put_zoom_back (x_ticks is fresh wherever this is called)"""
        if not hasattr(self, "start_scale"):
            self.start_scale = self.x_ticks[2]
        self.unread_steps += steps
        zoom_view(steps)

    def put_zoom_back(self):
        """On exit, after any zoom: the zoom from before it again, by FL's API, so also when the
        ruler can't be read now (the scale last read and the steps since). FL won't zoom out past
        where the whole song fits, so a view that was further out comes back only that far. Only
        warns: a failure here mustn't undo a finished clip."""
        if not hasattr(self, "start_scale"):
            return
        try:
            self.per_tick()
            read = True
        except FLStudioError as error:
            read = False
            view_log(f"zoom back: no ruler read now ({error})")
        now = self.last_scale * ZOOM_STEP ** self.unread_steps
        steps = round(math.log(self.start_scale / now, ZOOM_STEP))
        after = now if read else None
        try:
            if steps:
                after = None
                if steps < 0:
                    self.make_room(-steps, now)
                zoom_view(steps)
                after = self.per_tick()
        except FLStudioError as error:
            view_log(f"zoom back: {error}")
        view_log(f"zoom back from {now:.4f} to {self.start_scale:.4f} px a tick: {steps:+} steps, "
                 f"then {'unread' if after is None else round(after, 4)}")
        if after is None:
            self.warnings.append("Couldn't check that the playlist's zoom is as it was"
                                 + (f" (zoomed it back {steps:+} steps)." if steps else "."))
        elif after / self.start_scale - 1 > 0.03:
            self.warnings.append("FL wouldn't zoom the playlist back out as far as it was "
                                 "(it stops where the whole song fits).")
        elif after / self.start_scale - 1 < -0.03:
            self.warnings.append("Couldn't zoom the playlist back in as far as it was.")

    def zoom_out(self, px, span):
        """Zoom out if the playlist is zoomed in closer than a span of ticks needs, so it takes fewer scrolls (with
        less than a bar in view each takes seconds). Not below px a tick; put back on exit (put_zoom_back)"""
        self.x_of(0)
        now = self.x_ticks[2]
        goal = max(px, (self.grid[2] - self.grid[0]) / min(span * 1.2, BARS_IN_VIEW * self.ppb))
        steps = math.floor(math.log(now / goal, ZOOM_STEP))
        if steps > 2:  # (each zoom takes a moment too)
            self.make_room(steps, now)
            self.zoom(-steps)
            after = self.per_tick()
            view_log(f"zoom out for {span} ticks: {now:.4f} -> {after:.4f} px a tick")

    def zoom_in(self, ticks, px):
        """Zoom in (FL's zoom steps, ZOOM_STEP each) until a span of ticks is at least px wide;
        put back on exit (put_zoom_back)"""
        self.x_of(0)
        now = self.x_ticks[2]
        zoomed = 0  # zoom steps taken
        while now * ticks < px:
            if zoomed >= MAX_ZOOM:
                raise FLStudioError("Couldn't zoom the playlist in far enough for points that close.")
            steps = min(MAX_ZOOM - zoomed, max(1, math.ceil(math.log(px / (now * ticks), ZOOM_STEP))))
            self.zoom(steps)
            was, now = now, self.per_tick()
            taken = round(math.log(now / was, ZOOM_STEP))  # FL stops at its closest zoom
            zoomed += taken
            view_log(f"zoom in for {px:.1f} px over {ticks} ticks: {was:.4f} -> {now:.4f} px a tick")
            if taken < steps and now * ticks < px:
                raise FLStudioError(f"FL's playlist zooms in no further ({now:.1f} px a tick): these points are "
                                    "too close together.")

    def row(self):
        """(top, bottom) y of the target track's row: scan the track names column for the
        token, then bisect. The track gets its name back at once: FL's undo entries for clip
        changes keep the track names they saw, so undoing one later would bring the token back."""
        if not hasattr(self, "row_y"):
            try:
                self.row_y = self.find_row()
            finally:
                self.restore_name()
        return self.row_y

    def row_again(self):
        """row() after something that can scroll the tracks (FL shows a clip it makes, selects or moves): shows the
        row again if its top edge isn't where it was, and finds it if it then isn't either"""
        top, _ = self.row()

        def in_place():
            return [track_hint(self.stable_hint(self.names_x, y))[0] == self.name for y in (top - 1, top)] == [False, True]
        if not in_place():
            fl_request("playlist_view", track=self.track)
            if not wait_for(in_place, bool, 0.5, every=0.03):  # FL glides there
                view_log(f"the tracks moved: finding track {self.track}'s row again")
                del self.row_y
                fl_request("set_playlist_track", track=self.track, name=ROW_TOKEN)
        return self.row()

    def pause_point(self):
        """pause_here, if the user pressed P. All that's known of the playlist is then read again, as they may have
        scrolled, zoomed or moved it, and self.edited is set if they may have changed the song. Returns whether it paused."""
        if not pause_asked():
            return False
        before = fl_request("undo_state")
        pause_here()
        self.edited = self.edited or history_added(before) != 0
        fl_request("playlist_view", track=self.track)
        time.sleep(GLIDE)
        form, self.grid, self.names_x = playlist_layout()
        if form != self.form:
            raise FLStudioError("The playlist's window was closed while the tool was paused.")
        for known in ("x_ticks", "bar_x", "row_y", "snap_xy"):
            self.__dict__.pop(known, None)
        self.name = fl_request("set_playlist_track", track=self.track)["name"]
        fl_request("set_playlist_track", track=self.track, name=ROW_TOKEN)
        view_log(f"paused{', the song may have changed' if self.edited else ''}: track {self.track}'s row at {self.row()}")
        return True

    def token_y(self):
        """A y in the target track's row (scan the names column down for the token); sets
        self.mode from the hint there (track_hint)"""
        _, top, _, bottom = self.grid
        for step in (32, 8):  # most rows are over 32 px tall, none under 10
            for y in range(top, bottom, step):
                name, self.mode = track_hint(self.hint(self.names_x, y))
                if name == ROW_TOKEN:
                    return y
        raise FLStudioError(f"Couldn't find playlist track {self.track}'s row.")

    def find_row(self):
        for _ in range(2):
            try:
                return self.measured_row()
            except FLStudioError as error:
                view_log(f"{error} Trying again")
                time.sleep(0.5)  # FL may still have been scrolling to it
        return self.measured_row()

    def measured_row(self):
        """(top, bottom) y of the row the token is in"""
        bottom = self.grid[3]
        is_target = lambda y: track_hint(self.hint(self.names_x, y))[0] == ROW_TOKEN
        y = self.token_y()

        def edge(step):
            """The row's last y in the direction of step (px a try)"""
            inside, outside = y, y + step
            while outside < bottom and is_target(outside):
                inside, outside = outside, outside + step
            outside = min(outside, bottom)
            while abs(inside - outside) > 1:
                middle = (inside + outside) // 2
                inside, outside = (middle, outside) if is_target(middle) else (inside, middle)
            return inside
        row_top, row_bottom = edge(-16), edge(16)
        if row_bottom - row_top < 10 or not (is_target(row_top) and is_target(row_bottom)):
            raise FLStudioError(f"Couldn't measure playlist track {self.track}'s row ({row_top}-{row_bottom}).")
        return row_top, row_bottom

    def row_middle(self):
        row_top, row_bottom = self.row()
        return (row_top + row_bottom) / 2

    def row_low(self):
        """A y in the target track's row where the hint over a clip is its time: in the upper part of an
        audio clip it's about its fades"""
        row_top, row_bottom = self.row()
        return row_top + (row_bottom - row_top) * 0.8

    def checked(self, x, y):
        """FL's hint at (x, y), after checking the spot is in the target track's row"""
        if not self.grid[0] <= x < self.grid[2]:
            raise FLStudioError("That time isn't visible in the playlist; nothing clicked.")
        want = ROW_TOKEN if not hasattr(self, "row_y") else self.name
        if track_hint(self.hint(self.names_x, y))[0] != want:
            shown = self.stable_hint(self.names_x, y)  # FL's hint can lag a mouse move
            if track_hint(shown)[0] == want:
                view_log(f"track names hint lagged at y {y}")
            else:
                view_log(f"rows moved: at y {y} the track names show {shown!r}, not {want!r}")
                raise FLStudioError(f"The playlist's track rows moved (FL's hint over track {self.track}'s name: "
                                    f"{shown!r}); nothing clicked.")
        return self.stable_hint(x, y)

    def clip_at(self, x, y):
        """(start, length) in ticks of the clip FL's hint names at (x, y), or None. Over a clip
        the hint is "start for length", e.g. "3:06:00 for 2:00:00". FL writes a length as the time
        that far from the song start, counted from 0, whatever the time signatures at the clip."""
        text = self.checked(x, y)
        if " for " not in text:
            return None
        start, length = text.split(" for ", 1)
        bars, steps, ticks = (int(n) for n in length.split(":"))
        return hint_ticks(start, self.ppq, self.bars), self.bars.span(bars + 1)[0] + steps * self.ppq // 4 + ticks

def clip_ticks(bar, ppq, bars):
    """Ticks from the song start of a 1-based bar given in whole beats"""
    ticks = point_ticks(bar, ppq, bars)
    if (ticks - bars.span(bars.number(ticks))[0]) % ppq:
        raise ValueError("bar must be in whole beats (e.g. 3, or 3.25 = bar 3 beat 2 in 4/4)")
    return ticks

TIME_TEXT = re.compile(r"^\s*(\d+)\s*:\s*(\d+)\s*(?::\s*(\d+))?\s*$")

def point_ticks(time_, ppq, bars):
    """Ticks from the song start of a time: a bar number (1 = song start; decimals are parts of a
    bar, rounded to a tick) or FL's "bar:step:tick" text (16th steps from 1, ticks from 0)"""
    if isinstance(time_, str):
        time_ = time_.strip().strip("\"'")  # an untyped tool argument can arrive with its JSON quotes
        match = TIME_TEXT.match(time_)
        if match:
            bar, step, tick = int(match[1]), int(match[2]), int(match[3] or 0)
            per_step = ppq // 4
            start, length = bars.span(max(bar, 1))
            into = (step - 1) * per_step + tick
            if bar < 1 or not 0 <= into < length or tick >= per_step:
                raise ValueError(f"{time_!r}: bar from 1, step 1-{math.ceil(length / per_step)}, tick 0-{per_step - 1}")
            return start + into
        try:
            time_ = float(time_)
        except ValueError:
            raise ValueError(f"A time is a bar (3.25) or \"bar:step:tick\" (3:05:12), not {time_!r}") from None
    if not time_ >= 1:  # also refuses NaN
        raise ValueError(f"Bar {time_} is before the song start (bar 1)")
    return bars.tick(time_)

# The grids, coarsest first: (snap item, parts of a beat)
SNAP_GRIDS = ((SNAP_ITEMS["beat"], 1), (SNAP_ITEMS["1/2 beat"], 2), (SNAP_ITEMS["step"], 4), (SNAP_ITEMS["1/2 step"], 8),
              (SNAP_ITEMS["1/3 step"], 12), (SNAP_ITEMS["1/4 step"], 16), (SNAP_ITEMS["1/6 step"], 24))

def point_snap(times, ppq, whole_beats=True):
    """(midi.Snap_* mode, its cell in ticks) to place points at these times: the coarsest of beat, 1/2 beat, step,
    1/2, 1/3, 1/4, 1/6 step holding them all, else (SNAP_NONE, None). A coarser one needs less zoom.
    whole_beats: False in a song with bars of other lengths, whose beats may not count from its start: from step then."""
    for mode, parts in SNAP_GRIDS:
        if (whole_beats or parts >= 4) and ppq % parts == 0 and all(t % (ppq // parts) == 0 for t in times):
            return mode, ppq // parts
    return SNAP_NONE, None

def tick_text(ticks, ppq, bars):
    bar = bars.number(ticks)
    rest = ticks - bars.span(bar)[0]
    return f"{bar}:{rest // (ppq // 4) + 1:02d}:{rest % (ppq // 4):02d}"

def clip_text(clip, ppq, bars):
    start, length = clip
    count = f"{bars.position(start + length) - bars.position(start):g}"
    return f"{tick_text(start, ppq, bars)} for {count} bar{'' if count == '1' else 's'}"

def place_pattern(pattern: str, bar: float, track: str = "1"):
    """
    Place a clip of a pattern in the playlist with FL's draw tool (mouse: only while the user
    allows it). pattern: number, or name or its start. bar: 1 = song start, in whole beats
    (3.25 = bar 3 beat 2 in 4/4). track: playlist track number or name; the spot must be free.
    Returns FL's "start for length" (bar:step:tick). FL comes to the front; FL windows over the
    playlist hide for a moment; selects the draw tool; the playlist snaps to steps, and can zoom in,
    meanwhile.
    """
    require("mouse", "focus")  # before any change, so a refusal leaves FL as it was
    timing = fl_request("playlist_view", show=False)
    ticks = clip_ticks(bar, timing["ppq"], song_bars())
    with PlaylistMouse(track, ticks, pattern=pattern) as view:
        placed = draw_clip(view, ticks)
    return with_warnings(clip_text(placed, view.ppq, view.bars), view.warnings)

# Zoomed far out, the few pixels of a 16th step can all still show the clip that ends where it starts:
# then the playlist is zoomed in until a step is this many pixels wide
CLIP_STEP_PX = 24

def draw_spot(view, ticks, y):
    """The x near a time, on empty grid at y, where FL's draw tool starts a clip at that time (it takes the
    16th step nearest the click), or None. Raises if a clip is there."""
    x0, right = view.x_at(ticks), view.grid[2] - 1
    there = view.clip_at(min(x0 + 2, right), y)
    if there and there[0] <= ticks < sum(there):
        raise FLStudioError(f"Track {view.track} has a clip at {tick_text(ticks, view.ppq, view.bars)}; nothing placed.")
    for x in sorted(range(max(x0 - 4, view.grid[0]), min(x0 + 4, right) + 1), key=lambda x: abs(x - x0)):
        shown = hint_ticks(view.checked(x, y), view.ppq, view.bars)
        if shown is not None and abs(shown - ticks) < view.ppq // 8:
            return x
    return None

def draw_clip(view, ticks, take=None):
    """Put a clip on view's track with FL's draw tool; returns it as clip_at. take: makes FL's draw tool
    draw the one wanted, once the spot is known to be free (default: it already does)."""
    y = view.row_low()
    spot = draw_spot(view, ticks, y)
    if spot is None:
        view.zoom_in(view.ppq // 4, CLIP_STEP_PX)
        spot = draw_spot(view, ticks, y)
    if spot is None:
        raise FLStudioError(f"Couldn't find {tick_text(ticks, view.ppq, view.bars)} free on track {view.track}; "
                            "nothing placed.")
    view.snap(SNAP_STEP)  # the draw tool puts the clip on the playlist's snap
    if take is not None:
        take()
    draw_tool()
    view.checked(spot, y)  # (a window can have opened there)
    placed = ()  # until it's looked at
    with undone_on_error(lambda: placed is not None):
        click(spot, y)
        time.sleep(0.2)
        fl_request("ui", hint="")  # so the next hover shows the new clip's hint
        placed = view.clip_at(spot + 2, y)
        if placed is None or placed[0] != ticks:
            raise FLStudioError(f"The clip didn't land at {tick_text(ticks, view.ppq, view.bars)}, so none was added.")
    return placed

def place_audio(clip: str, bar: float, track: str = "1"):
    """
    Place an audio clip in the playlist, as place_pattern. clip: an audio clip channel's name, its start
    or its channel rack index, or a sample to add as a new one, as add_sample's file. The spot must be
    free; the whole sample is placed. Returns {"channel", "clip": FL's "start for length"
    (bar:step:tick)}. Undo steps: the clip, and the channel if it's new.
    """
    require("mouse", "focus")  # before any change, so a refusal leaves FL as it was
    clips = dict(fl_request("audio_clips"))
    found = [] if Path(clip).is_absolute() else match_names(clip, clips)
    if not found and clip.strip().isdecimal():
        found = [int(clip)]
        if found[0] not in clips:
            raise ValueError(f"Channel {clip} isn't an audio clip; these are: {clips or 'none'}")
    if len(found) > 1:
        raise ValueError(f"Several audio clip channels match {clip!r}: { {n: clips[n] for n in found} }")
    channel, name = (found[0], clips[found[0]]) if found else (None, None)
    sample = None if found else sample_file(clip)
    timing, rack = fl_request("playlist_view", show=False), fl_request("rack_group")
    ticks = clip_ticks(bar, timing["ppq"], song_bars())

    def take():
        """Have the draw tool draw the clip: it draws the audio clip added last, or whose window opened
        last, until a pattern is picked again"""
        nonlocal channel, name
        view.exits.callback(fl_request, "playlist_view", pattern=timing["pattern"], draw=True)
        if sample:
            channel, name = add_sample_channel(sample, "audio", sample.stem)
        else:
            fl_request("channel_window", channel=channel, show=True)
            fl_request("channel_window", channel=channel, show=False)
    warnings = []
    try:
        with (undone_on_error(lambda: sample is not None and channel is not None),
              PlaylistMouse(track, ticks, warnings=warnings) as view):
            placed = draw_clip(view, ticks, take)
    finally:
        if sample:
            warnings += rack_filter_back(rack, name)
    return with_warnings({"channel": name, "clip": clip_text(placed, view.ppq, view.bars)}, warnings)

# FL's hint names a clip up to 2 px past its end, where a right-click doesn't delete it
CLIP_END_PX = 3
CLIP_ICON_PX = 24  # at 100%: the icon at a clip's left end that opens its menu, with room to spare

def clip_spot(view, ticks):
    """(x, y, clip) where a right-click deletes the clip covering a time on view's track (clip as clip_at), or
    None: no clip, or it's too narrow at this zoom"""
    # Half a 16th step in, then closer to the time: the clip can end soon after it
    for part in (8, 16, 32, 96):
        x = view.x_at(ticks + view.ppq // part)
        # (over an automation clip's body the hint is about its points: then its title bar)
        for y in (view.row_low(), view.row()[0] + round(3 * window_scale(view.form))):
            clip = view.clip_at(x, y)
            if clip and clip[0] <= ticks < sum(clip):
                end = round(view.x_of(sum(clip))) - CLIP_END_PX
                # Right of the menu icon at the left end of the clip's visible part: a right-click there opens its menu
                past_icon = max(view.grid[0], round(view.x_of(clip[0]))) + round(CLIP_ICON_PX * window_scale(view.form))
                inside = min(max(x, past_icon), end) if past_icon < end else min(x, end)
                if inside == x or (inside > view.x_of(clip[0]) and view.clip_at(inside, y) == clip):
                    return inside, y, clip
    return None

def delete_clip(bar: float, track: str):
    """
    Delete the playlist clip covering a time on a track (mouse: only while the user allows it):
    right-click with FL's draw tool. bar: a time inside the clip, as place_pattern. track:
    number or name. Returns the deleted clip's "start for length".
    """
    require("mouse", "focus")  # before any change, so a refusal leaves FL as it was
    timing = fl_request("playlist_view", show=False)
    ticks = clip_ticks(bar, timing["ppq"], song_bars())
    with PlaylistMouse(track, ticks) as view:
        found = clip_spot(view, ticks)
        if found is None:
            view.zoom_in(view.ppq // 4, CLIP_STEP_PX)
            found = clip_spot(view, ticks)
        if found is None:
            raise FLStudioError(f"No clip covers {tick_text(ticks, view.ppq, view.bars)} on track {view.track}; "
                                "nothing deleted.")
        x, y, clip = found
        draw_tool()
        hover(x, y)
        click(x, y, "right")
        time.sleep(0.2)
        fl_request("ui", hint="")
        if view.clip_at(x, y) == clip:
            raise FLStudioError("The clip is still there after the right-click.")
    return with_warnings(clip_text(clip, view.ppq, view.bars), view.warnings)

# No API lists the playlist's clips or tells where the open project's file is: get_playlist finds
# the file by its name in these folders and reads the clips from it.
ONEDRIVE = Path(os.environ.get("OneDrive", Path.home() / "OneDrive"))  # Claude starts the server without the variable
PROJECT_FOLDERS = list(dict.fromkeys([FL_USER_DATA_DIR / "Projects",  # FL_USER_DATA_DIR can be the OneDrive one
                                      ONEDRIVE / "Documents" / "Image-Line" / "FL Studio" / "Projects"]))

def song_files(name):
    """The saved projects with this name, else those starting with it (case-insensitive). FL's
    backups only count if nothing else fits."""
    query = name.lower().removesuffix(".flp")
    files = [f for folder in PROJECT_FOLDERS for f in folder.rglob("*.flp")]
    songs = [f for f in files if "Backup" not in f.parts]
    for group in (songs, files):
        found = [f for f in group if f.stem.lower() == query] or [f for f in group if f.stem.lower().startswith(query)]
        if found:
            return found
    return []

def one_song(songs, name):
    """The only one of songs (paths); else an error that says what to do"""
    if len(songs) == 1:
        return songs[0]
    if not songs:
        raise ValueError(f"No saved project {name!r} in {' or '.join(map(str, PROJECT_FOLDERS))}. "
                         "Give the .flp's absolute path as file.")
    newest = sorted(songs, key=lambda f: f.stat().st_mtime, reverse=True)[:10]
    raise ValueError(f"{len(songs)} saved projects fit {name!r}. Give one's absolute path as file: "
                     + ", ".join(map(str, newest)))

def find_song(file):
    """The .flp file that a path or a name means"""
    if Path(file).is_absolute():
        if not Path(file).is_file():
            raise ValueError(f"There's no file {file}")
        return Path(file)
    return one_song(song_files(file), file)

def find_open_song():
    """(the open project's .flp file, warnings). Several folders can hold a file with its name:
    the right one has the channels FL shows."""
    name = open_song()
    if not name:
        raise FLStudioError("This project has no file yet: the user saves it once first.")
    files = [f for f in song_files(name) if f.name.lower() == name.lower()]
    channels = [c["name"].strip() for c in fl_request("get_channel_names")]
    unsaved = fl_request("unsaved")

    def fits(file):
        saved = list(flp.read(file).channels.values())
        return len(saved) == len(channels) and all(s in ("", c) for s, c in zip(saved, channels))  # "": no name saved

    same = [f for f in files if fits(f)]
    if files and not same and not unsaved:  # with unsaved changes, the channels may be what changed
        raise FLStudioError(f"The open song is another {name!r} than {', '.join(map(str, files))}: the channels "
                            "differ. Give its absolute path as file.")
    song = one_song(same or files, name)
    if not unsaved:
        return song, []
    return song, [f"The song has changes since its last save ({saved_at(song)}); they're missing here."]

def saved_at(file):
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(file.stat().st_mtime))

BAR_RANGE = re.compile(r"\s*(\d+(?:\.\d+)?)\s*(?:-\s*(\d+(?:\.\d+)?)\s*)?")

def bar_range(bars):
    """(first bar, end) of "25-41", or of one bar "25"; everything if empty"""
    if not bars.strip():
        return 0, math.inf
    match = BAR_RANGE.fullmatch(bars)
    first = float(match[1]) if match else 0
    end = float(match[2]) if match and match[2] else first + 1
    if not 1 <= first < end:
        raise ValueError(f'bars: "25-41" (from bar 25 up to bar 41) or one bar "25", not {bars!r}')
    return first, end

def numbered(query, names, kind):
    """The number a number, exact name or name start picks from {number: name}"""
    if query.strip().isdigit() and int(query) in names:
        return int(query)
    matches = match_names(query, names)
    if not matches and query.strip().isdigit():
        raise ValueError(f"{kind.capitalize()} {query} doesn't exist ({min(names)}-{max(names)}).")
    if len(matches) != 1:
        shown = {i: names[i] for i in matches} or {i: n for i, n in names.items() if n != f"Track {i}"}
        raise ValueError(f"{'Several' if matches else 'No'} {kind}s match {query!r}: {shown}")
    return matches[0]

def match_names(query, names):
    """The numbers in {number: name} with that name, else with a name starting with it (case-insensitive)"""
    query = query.strip().lower()
    return ([i for i, n in names.items() if n.lower() == query]
            or [i for i, n in names.items() if n.lower().startswith(query)])

def bar_text(bar):
    return f"{bar:.3f}".rstrip("0").rstrip(".")

def clip_runs(clips, bar):
    """The clips of one item on a track, in order, as "9-17, 25-41 x2" (x2: two equal ones in a row)"""
    runs = []
    for clip in clips:
        if runs:
            first, count = runs[-1]
            if (clip.start, clip.length, clip.offset) == (first.start + count * first.length, first.length, first.offset):
                runs[-1] = first, count + 1
                continue
        runs.append((clip, 1))
    texts = []
    for first, count in runs:
        unit = "second" if first.kind == "audio" else "beat"
        texts.append(f"{bar_text(bar(first.start))}-{bar_text(bar(first.start + count * first.length))}"
                     + (f" x{count}" if count > 1 else "")
                     + (f" (from {unit} {bar_text(first.offset)})" if first.offset else ""))
    return ", ".join(texts)

def clip_labels(project, clips):
    """{(kind, number): label} of the patterns and channels these clips play"""
    items = []
    for kind, number in sorted({(c.kind, c.number) for c in clips}):
        if kind == "pattern":
            name = project.patterns.get(number) or f"Pattern {number}"
        else:
            name = f"{project.channels.get(number) or f'Channel {number}'} ({kind})"
        items.append({"kind": kind, "number": number, "name": name})
    return {(item["kind"], item["number"]): label for item, label in zip(items, labels(items, "name", "number"))}

def get_playlist(bars: str = "", track: str = "", arr: str = "", file: str = ""):
    """
    The playlist's clips, read in the background from the song's last save (a warning says if FL
    has newer changes). Returns {"tracks": {"number name": {clip: "9-17, 25-41 x2"}}}: from bar 9 up
    to bar 17 (1 = song start, decimals = part of a bar), then two equal clips in a row; "(from
    beat 4)" = starts that far into its content. Clips are patterns unless marked (audio) or
    (automation). Also, when the song has them: other arrangements, markers, time signatures.
    bars: "25-41" or one bar "25": only clips sounding there. track: number, or name or its start.
    arr: arrangement, number or name (default: the one open at the save). file: another song's
    name or its start, or absolute .flp path; adds the file used and when it was saved.
    """
    first, end = bar_range(bars)
    song, warnings = (find_song(file), []) if file else find_open_song()
    project = flp.read(song)
    if not project.arrangements:
        raise ValueError(f"{song.name} has no playlist data.")
    arrangements = {i: a.name for i, a in enumerate(project.arrangements, 1)}
    shown = numbered(arr, arrangements, "arrangement") if arr else min(project.current + 1, len(arrangements))
    arrangement = project.arrangements[shown - 1]
    signatures = project.signatures(arrangement)
    bar = project.bars(signatures).position

    clips = arrangement.clips
    names = clip_labels(project, clips)
    if track:
        tracks = {t: arrangement.track_names.get(t) or f"Track {t}" for t in range(1, flp.PLAYLIST_TRACKS + 1)}
        only = numbered(track, tracks, "track")
        clips = [c for c in clips if c.track == only]
    rows = {}
    for clip in sorted(clips, key=lambda c: (c.track, c.start)):
        if bar(clip.start) < end and bar(clip.start + clip.length) > first:
            label = f"{clip.track} {arrangement.track_names.get(clip.track, '')}".strip()
            if clip.track in arrangement.muted_tracks:
                label += " (muted)"
            name = names[clip.kind, clip.number] + (" (muted)" if clip.muted else "")
            rows.setdefault(label, {}).setdefault(name, []).append(clip)

    result = {"tracks": {label: {name: clip_runs(same, bar) for name, same in items.items()}
                         for label, items in rows.items()}}
    if len(arrangements) > 1:
        result["arrangement"] = arrangements.pop(shown)
        result["others"] = arrangements
    markers = {bar_text(bar(m.tick)): m.name for m in arrangement.markers if m.name}
    if markers:
        result["markers"] = markers
    changes = {bar_text(start): f"{beats}/{unit}" for _, start, beats, unit in signatures}
    if changes != {"1": "4/4"}:
        result["signatures"] = changes
    if file:
        result["file"], result["saved"] = str(song), saved_at(song)
    return with_warnings(result, warnings)

# No API lists, adds or renames arrangements. The playlist caption's "Current Arrangement"
# button opens a menu: a header, the arrangements, a header, Clone, Rename, Delete, Merge
# with, a separator, Add one. Its underlined letters work. It opens with the current
# arrangement highlighted, so the rows' colors give the count and the current one; the
# Rename box's title names the current one; FPT_ArrangementJog switches to the next or
# previous one (wrapping) and FL's hint then names it.
ARRANGEMENT_BUTTON = "Current Arrangement"
VK_A, VK_C, VK_D = 0x41, 0x43, 0x44
RENAME_TITLE = re.compile(r"Rename (.*) as\.\.\.", re.S)
COPY_TRACKS_TITLE = "Copy track modes?"  # asked first for a new arrangement in a song with instrument or audio tracks
ARRANGEMENT_ACTIONS = {"": "list", "l": "list", "a": "add", "c": "clone", "r": "rename", "d": "delete",
                       "del": "delete", "s": "switch", "go": "switch"}
arrangement_button_x = None  # where the button was last found

def close_color(a, b):
    return max(abs(x - y) for x, y in zip(a, b)) <= 12

def color_runs(colors):
    """[start, end, color] runs of similar colors, from top to bottom"""
    runs = []
    for y, color in enumerate(colors):
        if runs and close_color(runs[-1][2], color):
            runs[-1][1] = y + 1
        else:
            runs.append([y, y + 1, color])
    return runs

class ArrangementMenu:
    """FL in front with the playlist showing; the mouse, FL windows over the playlist's
    caption and any menu or box left open are put back on exit"""

    def __enter__(self):
        require("mouse", "focus")
        self.warnings = []
        self.exits = Exits()
        try:
            self.exits.enter_context(fl_in_front(self.warnings))
            self.exits.enter_context(cursor_kept())
            fl_request("playlist_view")  # shows and focuses the playlist
            form = playlist_layout()[0]
            self.caption = next(rect for _, cls, _, rect, visible in child_windows(form)
                                if cls == "TNewCaption" and visible)
            self.clear = self.exits.enter_context(uncovered(form, self.warnings))
            self.exits.callback(self.close_popups)
        except BaseException:
            self.exits.close()
            raise
        return self

    def __exit__(self, *exc):
        self.exits.close()

    def close_popups(self):
        close_boxes(("TNameEditForm", "TMsgForm"))

    def hint(self, x, y):
        self.clear(x, y)
        hover(x, y)
        return fl_request("hint")["hint"]

    def button(self):
        """(x, y) of the Current Arrangement button, found by FL's hint along the caption"""
        global arrangement_button_x
        left, top, right, bottom = self.caption
        y = (top + bottom) // 2
        self.hint(left + 4, y)  # elsewhere first: a button's hint isn't rewritten for the same button
        if arrangement_button_x is not None and self.hint(arrangement_button_x, y) == ARRANGEMENT_BUTTON:
            return arrangement_button_x, y
        x, seen = left + 4, []  # the button is ~110 px wide at 125%
        while x < right and self.hint(x, y) != ARRANGEMENT_BUTTON:
            seen.append(fl_request("hint")["hint"])
            x += 20
        if x >= right:
            raise FLStudioError(f"Couldn't find the playlist's Current Arrangement button (caption {self.caption}, "
                                f"hints {list(dict.fromkeys(seen))[:12]}).")
        end = x
        while end + 20 < right and self.hint(end + 20, y) == ARRANGEMENT_BUTTON:
            end += 20
        arrangement_button_x = (x + end) // 2
        return arrangement_button_x, y

    def open(self):
        """Open the menu; returns (how many arrangements, the current one, 1-based)"""
        x, y = self.button()
        click(x, y)
        popup = wait_for(lambda: fl_top_window("TQuickPopupMenuWindow"), bool, 1.5)
        if not popup:
            raise FLStudioError("The Current Arrangement menu didn't open.")
        left, top, right, bottom = window_rect(popup)
        if left <= x < right and top <= y < bottom:  # then what's under the mouse is lit, not the current one
            raise FLStudioError("There's no room for the Current Arrangement menu below the playlist's caption: move "
                                "the playlist up and try again.")
        time.sleep(0.1)  # drawn
        return wait_for(lambda: self.read(popup), bool, 1)  # (again while it's not all drawn)

    def read(self, popup):
        """open's answer, from the open menu's colors"""
        left, top, _, bottom = window_rect(popup)
        scale = menu_scale()
        runs = [run for run in color_runs(screen_colors(left + round(3 * scale), range(top, bottom)))
                if run[1] - run[0] >= 10 * scale]
        # The headers share a color: the arrangements' rows lie between the first two
        headers = [run for run in runs if close_color(run[2], runs[0][2])]
        if len(headers) < 2:
            raise FLStudioError("Couldn't read the Current Arrangement menu (its layout differs).")
        first, last = top + headers[0][1], top + headers[1][0]
        count = round((last - first) / menu_px("r"))
        if count < 1 or abs(last - first - count * menu_px("r")) > count + 1:
            raise FLStudioError("Couldn't read the Current Arrangement menu (its rows differ).")
        row = (last - first) / count
        # The row below the second header (Clone) isn't highlighted
        rows = screen_colors(left + round(3 * scale), [first + (i + 0.5) * row for i in range(count)]
                             + [top + headers[1][1] + row / 2])
        lit = [i + 1 for i, color in enumerate(rows[:-1]) if not close_color(color, rows[-1])]
        if len(lit) != 1:
            raise FLStudioError("Couldn't tell the current arrangement in the menu.")
        return count, lit[0]

    def box(self, vk, cls):
        """Press a menu letter and wait for the box it opens"""
        press_keys(vk)
        form = wait_for(lambda: fl_top_window(cls) or fl_top_window("TMsgForm"), bool, 1.5)
        if form and window_title(form) == COPY_TRACKS_TITLE:
            press_keys(VK_RETURN)  # Yes
            form = wait_for(lambda: fl_top_window(cls), bool, 1.5)
        if not form or form != fl_top_window(cls):
            raise FLStudioError("FL's box for that didn't open.")
        return form

    def enter_name(self, vk, name):
        self.box(vk, "TNameEditForm")
        type_text(name)
        time.sleep(0.1)
        press_keys(VK_RETURN)
        if wait_for(lambda: fl_top_window("TNameEditForm"), lambda f: not f, 1.5):
            raise FLStudioError("FL's name box didn't close.")

    def state(self):
        """{"current": name, "index": its place in the menu, "count": arrangements}"""
        count, current = self.open()
        if count > 1:
            self.close_popups()
            return {"current": current_arrangement(), "index": current, "count": count}
        title = window_title(self.box(VK_R, "TNameEditForm"))  # no other to switch to: the Rename box
        self.close_popups()
        match = RENAME_TITLE.fullmatch(title)
        if match is None:
            raise FLStudioError(f"Unexpected rename box title {title!r}.")
        return {"current": match[1], "index": current, "count": count}

def jog_arrangement(step):
    """Switch to the next (step 1) or previous (-1) arrangement; its name, or None if there was none"""
    return (fl_request("arrangement_jog", step=step)
            or wait_for(lambda: fl_request("arrangement_jog"), bool, 0.5, every=0.03))

def current_arrangement():
    """The current arrangement's name: FL's hint names an arrangement after a switch to it, so
    switch to a neighbor and back (needs two or more)"""
    step = 1 if jog_arrangement(1) is not None else -1
    if step == -1 and jog_arrangement(-1) is None:
        raise FLStudioError("FL didn't switch arrangements.")
    name = jog_arrangement(-step)
    if name is None:
        raise FLStudioError("FL didn't switch back to the current arrangement.")
    return name

def jog_to(index, state):
    """Switch from state's current arrangement to the index-th, the shorter way round;
    returns its name"""
    ahead = (index - state["index"]) % state["count"]
    step, steps = (1, ahead) if ahead <= state["count"] / 2 else (-1, state["count"] - ahead)
    name = state["current"]
    for _ in range(steps):
        name = jog_arrangement(step)
        if name is None:
            raise FLStudioError("FL didn't switch arrangements.")
    return name

def arrangement_names(state):
    """Every arrangement's name in menu order: one switch through all, back to the current"""
    names = [None] * state["count"]
    names[state["index"] - 1] = state["current"]
    for k in range(1, state["count"] + 1):
        name = jog_arrangement(1)
        i = (state["index"] - 1 + k) % state["count"]
        if name is None or (names[i] is not None and name != names[i]):
            raise FLStudioError("FL's arrangements changed while reading them.")
        names[i] = name
    return names

def arrangement_index(name, state):
    """The 1-based arrangement a number, exact name or name start picks"""
    if name.strip().isdigit():
        index = int(name)
        if not 1 <= index <= state["count"]:
            raise ValueError(f"There are {state['count']} arrangements.")
        return index
    names = arrangement_names(state)
    found = [i + 1 for i, n in enumerate(names) if n == name] or \
            [i + 1 for i, n in enumerate(names) if n.lower().startswith(name.lower())]
    if len(found) != 1:
        raise ValueError(f"{'Several' if found else 'No'} arrangements match {name!r}: {names}")
    return found[0]

def arrangement(action: str = "", name: str = ""):
    """
    Playlist arrangements (mouse: only while the user allows it). action: list(l, default),
    add(a) (an empty one, with the same instrument tracks), clone(c) (copies the current one),
    rename(r) (the current one), delete(d) (the current one), switch(s). name: the new name (add,
    clone, rename), or the one to switch to (number = place in FL's list, or name). New and cloned
    ones become current. Returns {"names": [...], "current": number} for list, else {"current":
    name, "index": number, "count": number}. FL comes to the front and the mouse opens the
    playlist's menu.
    """
    act = ARRANGEMENT_ACTIONS.get(action.lower().strip(), action.lower().strip())
    if act not in ARRANGEMENT_ACTIONS.values():
        raise ValueError("action: list(l) add(a) clone(c) rename(r) delete(d) switch(s)")
    if act in ("add", "clone", "rename", "switch") and not name.strip():
        raise ValueError(f"{act} needs a name")
    # Results come back after the with: putting windows back can add warnings
    if act in ("list", "switch"):
        with ArrangementMenu() as menu:
            state = menu.state()
            if act == "list":
                result = {"names": arrangement_names(state), "current": state["index"]}
            else:
                index = arrangement_index(name, state)
                result = {"current": jog_to(index, state), "index": index, "count": state["count"]}
        return with_warnings(result, menu.warnings)
    with ArrangementMenu() as menu:
        count, _ = menu.open()
        if act == "delete":
            if count == 1:
                raise FLStudioError("It's the only arrangement; nothing deleted.")
            menu.box(VK_D, "TMsgForm")
            press_keys(VK_RETURN)  # Ok is the default button
            if wait_for(lambda: fl_top_window("TMsgForm"), lambda f: not f, 1.5):
                raise FLStudioError("FL's Confirm box didn't close.")
        else:
            menu.enter_name({"add": VK_A, "clone": VK_C, "rename": VK_R}[act], name)
        time.sleep(0.2)
        state = menu.state()
    expected = count - 1 if act == "delete" else count if act == "rename" else count + 1
    if state["count"] != expected:
        raise FLStudioError(f"FL has {state['count']} arrangements afterwards, expected {expected}.")
    if act != "delete" and state["current"] != name:
        menu.warnings.append(f"FL shows the name as {state['current']!r}")
    return with_warnings(state, menu.warnings)

# FL's record filter (the record button's right-click menu) decides what recording stores; no
# API reads or sets it. The button's hint names what's ticked: "Record  (automation, score)".
# The menu lists the filter first (Automation, Notes = "score", Audio, Clips): Home then Down
# reaches each, Enter toggles it and the menu stays open. One toggle per opening: keys sent
# right after a toggle were lost or closed the menu. Items are ticked before others are
# unticked, so the filter is never empty (FL seemed to refuse that).
RECORD_FILTER = ("automation", "score", "audio", "clips")
RECORD_HINT = re.compile(r"Record\s*(?:\((.*)\))?")
RECORD_MENU = (318, "bhhrrrrrrrb")  # the record button's menu: its width at 100% scaling, its parts (menu_px)
TOOLBAR = 41  # a toolbar's height at 100% (FL has a scaling option for them)
record_button_at = None  # where the button was last found

class RecordFilter:
    """FL in front; the mouse and any menu left open are put back on exit"""

    def __enter__(self):
        self.warnings = []
        self.exits = Exits()
        try:
            self.exits.enter_context(fl_in_front(self.warnings))
            self.exits.enter_context(cursor_kept())
            self.exits.callback(close_boxes)
            self.button = self.find_button()
        except BaseException:
            self.exits.close()
            raise
        return self

    def __exit__(self, *exc):
        self.exits.close()

    def items_at(self, x, y):
        """The ticked filter items if FL's hint at (x, y) is the record button's, else None"""
        match = RECORD_HINT.fullmatch(hint_at(x, y))
        return None if match is None else {item.strip() for item in (match[1] or "").split(",") if item.strip()}

    def find_button(self):
        """(x, y) of the record button, found by FL's hint along the toolbars"""
        global record_button_at
        main = fl_main_window()[0]
        bars = [rect for _, cls, _, rect, visible in child_windows(main) if cls == "TQuickEditToolBar" and visible]
        if not bars:
            raise FLStudioError("Couldn't find FL Studio's toolbar.")
        self.away = (bars[0][0] + 4, (bars[0][1] + bars[0][3]) // 2)
        hover(*self.away)  # elsewhere first: the hint may still show a message
        if record_button_at is not None and self.items_at(*record_button_at) is not None:
            return record_button_at
        scale = drawn_scale(bars[0][3] - bars[0][1], TOOLBAR)
        for left, top, right, bottom in bars:
            y = (top + bottom) // 2
            for x in range(left + 4, right, round(16 * scale)):  # the button is ~29 px wide at 100%
                if self.items_at(x, y) is not None:
                    end = x
                    while end + 4 * scale < right and self.items_at(end + 4 * scale, y) is not None:
                        end += 4 * scale
                    record_button_at = (round((x + end) / 2), y)
                    return record_button_at
        raise FLStudioError("Couldn't find FL's record button in its toolbars.")

    def ticked(self):
        """The ticked filter items, from the record button's hint"""
        hover(*self.away)  # elsewhere first: a toolbar button's hint isn't rewritten for the same button
        items = self.items_at(*self.button)
        if items is None:
            raise FLStudioError("FL's record button moved.")
        if items - set(RECORD_FILTER):
            raise FLStudioError(f"FL's record button names unknown filter items: {sorted(items)}")
        return items

    def toggle(self, item, before):
        """Toggle one filter item in the record button's menu; returns the ticked items, checked
        to differ from before by that item alone"""
        click(*self.button, button="right")
        menu = wait_for(popups, bool, 1.5)
        if len(menu) != 1:
            raise FLStudioError("The record button's menu didn't open.")
        time.sleep(0.2)  # drawn
        left, top, right, bottom = window_rect(menu[0])
        if not menu_like((right - left, bottom - top), RECORD_MENU):
            raise FLStudioError("The menu that opened isn't the record button's as expected "
                                f"({right - left}x{bottom - top} px); nothing pressed.")
        press_keys(VK_HOME)  # Home and Enter: no API (ui.enter didn't pick in FL's menus)
        time.sleep(0.15)
        menu_keys(["down"] * RECORD_FILTER.index(item))
        press_keys(VK_RETURN)
        time.sleep(0.15)
        time.sleep(0.2)
        close_boxes()
        after = self.ticked()
        if after != before ^ {item}:
            raise FLStudioError(f"Toggling {item!r} changed FL's record filter from {sorted(before)} to {sorted(after)}.")
        return after

    def set(self, wanted):
        """Tick exactly the wanted items; returns the ones ticked before"""
        before = current = self.ticked()
        order = sorted(wanted - current, key=RECORD_FILTER.index) + sorted(current - wanted, key=RECORD_FILTER.index)
        for item in order:
            current = self.toggle(item, current)
        return before

def record_automation(param: str, points: list[list], channel: str = "", track: str = "", slot: int | None = None,
                      ok: bool = False):
    """
    Record automation by playing FL with recording on and moving the control in real time
    (accurate to a few ms; plays sound). It lands where FL records automation: the active
    pattern's events (pattern mode; song mode: the pattern playing there).
    What: param of a channel's plugin or a mixer track's effect (slot 0-9; "mix" = its mix
    level), or a mixer track's (no slot) "volume", "pan" or "sep".
    points: [[beat, value], ...], linear between; value 0-1, or display text for plugin params
    (as set_plugin_param).
    FL's record filter is set to Automation only meanwhile and put back after (mouse; with
    mouse use off it stays as it is and must have Automation ticked).
    ok: true only once the user agreed to sound now; else it refuses while a game, media or
    sound-playing app is in front or anything is full screen.
    """
    if bool(channel) == bool(track):
        raise ValueError("Give either channel, or track (and slot)")
    args = {"channel": channel} if channel else {"track": track, "slot": slot}
    if track and slot is None:
        param = {"v": "volume", "vol": "volume", "p": "pan"}.get(param.lower(), param.lower())
    elif param != "mix":
        points = [[beat, v] for (beat, _), v in zip(points, resolve_values([p[1] for p in points], param, args))]
    if not points:
        raise ValueError("Give at least one point")
    ask_before_sound(ok)
    beats = max(p[0] for p in points) - min(p[0] for p in points)
    seconds = beats * 60 / max(get_tempo(), 10)
    warnings, before, error = [], None, None
    if permissions()["mouse"] and permissions()["focus"]:
        with RecordFilter() as menu:
            before = menu.set({"automation"})
        warnings += menu.warnings
    else:
        warnings.append("FL's record filter wasn't checked (mouse use or focus is off): nothing is stored "
                        "unless Automation is ticked, and other ticked items record too.")
    try:
        result = record_ramp(param, points, args, seconds)
    except Exception as e:
        error = e
    if before not in (None, {"automation"}):
        try:
            with RecordFilter() as menu:
                menu.set(before)
            warnings += menu.warnings
        except FLStudioError as e:
            note = f"Couldn't put FL's record filter back to {sorted(before)}: {e}"
            if error is not None:
                raise FLStudioError(f"{error} {note}") from error
            warnings.append(note)
    if error is not None:
        raise error
    return with_warnings(result, warnings)

def record_ramp(param, points, args, seconds):
    """Play FL recording and send the ramp's values until its last point"""
    start = fl_request("automation_start", param=param, points=points, **args)
    deadline = time.time() + seconds + 10
    sent, done, early = 0, False, False
    try:
        # (FL 2026 starts a few ms after the request; a tick would take it for stopped)
        wait_for(lambda: fl_request("transport_state"), lambda state: state["playing"], 2, every=0.003)
        while not done and time.time() < deadline:
            tick = fl_request("automation_tick")
            done, early = tick["done"], tick["early"]
            sent += 1
            time.sleep(0.005)
    finally:
        if not done:
            fl_request("stop")
            fl_request("record", on=False)
    if not done:
        raise FLStudioError("Recording didn't reach the last point in time; FL was stopped.")
    if early:
        raise FLStudioError("FL stopped playing before the last point; what it recorded until then stands.")
    return dict(start, values=sent)

# No API makes automation clips; FL's Tools > Last tweaked > Create automation clip does, for
# the control last changed (API setters count). The clip spans the time selection, goes on the
# first playlist track free over it, is flat with a point at each end, and becomes a channel
# named after the control ("Vital - Macro 1", then "... #2") and the current clip source, so
# Shift+C selects it and Shift+Down moves it down a track. Over an automation clip FL's hint
# names the point under the mouse ("Point 2/3: 4:09:00"); Shift+right-click adds a point at the
# nearest snap step without changing the level; a point's right-click menu sets its value (Type
# in value..., the last item) and the curve that ends at it (Home lands on Delete, then CURVES).
CURVES = ["smooth", "hold", "single curve", "single curve 2", "single curve 3", "double curve", "double curve 2",
          "double curve 3", "half sine", "stairs", "smooth stairs", "pulse", "wave"]
CURVE_ALIASES = {"linear": None, "lin": None, "l": None, "step": "hold", "h": "hold", "s": "smooth",
                 "sine": "half sine", "single curve 1": "single curve", "double curve 1": "double curve"}
TOOLS_MENU_X = 0.858  # the middle of TOOLS across FL's main menu bar
# The Tools menu (two columns), FL 2025's and FL 2026's: its width at 100%, its first column's parts (menu_px)
TOOLS_MENUS = (445, "brrrrhrrrrrhrrhrrhrrb"), (448, "brrrrrrhrrrrrhrrhrrhrrrhrrb")
CREATE_CLIP_ROW, COPY_VALUE_ROW = "bhhrrrrrs", "bhhrrrrrsrrhrrh"  # what's above these in its Last tweaked submenu
POINT_GAP = 8  # px at 100% scaling: points closer than this get the playlist zoomed in (their hints mix)
SNAP_CELL = 2.8  # px (100%) a snap cell needs for a click to land in it (a miss is placed again)
FREE_TICK = 2.1  # px (100%) a tick needs for points off every snap grid (no snap: FL puts them where clicked)
MAX_TICK = 6.4  # px (100%) a tick gets at FL's closest playlist zoom
POINT_HINT = re.compile(r"^Point (\d+)/(\d+): (\S+)$")
ZOOM_STEP = 1.169  # one of FL's playlist zoom steps (ui.horZoom, Page Up/Down) scales it by this
MAX_ZOOM = 30  # zoom steps
BARS_IN_VIEW = 12  # bars an automation clip is made with in view (zoom_out)
# A segment's tension: drag its handle (halfway along, on the curve) up or down. FL's tension is
# about time (> 0: fast first), so up raises it on a rise and lowers it on a fall. Measured at 125%:
# a single curve is (1 - e^(-k x)) / (1 - e^(-k)) (x, y 0-1 along the segment), k = 0.0613 per px
# dragged, up to K_MAX (tension 1) after ~225 px; right-click resets it to 0
K_MAX = 13.8
TENSION_PX = 180  # px dragged for tension 1, at 100% scaling
TENSION_GAP = 24  # px (100%) a segment needs to tell its handle from its points
CHECK_CURVES = True  # tests turn it off to look at what FL drew

def popups():
    return fl_top_windows("TQuickPopupMenuWindow")

@stop_later()  # (Escape for a menu that's closing would go to FL's window behind it and close that)
def menus_closed():
    """Wait until no FL menu is open; False if one stays open. After a choice in it FL has done with a menu
    within 10 ms but shows it fading for 1 s (3 s while the monitors are off): it's hidden then."""
    def still_open():
        menus = popups()
        try:
            if menus and not fl_request("ui"):
                for menu in menus:
                    hide_window(menu)
                time.sleep(0.02)  # FL writes a hint for what's under the mouse now
                menus = popups()
        except FLStudioError:  # FL answers nothing while a box is open: the menu fades by itself
            pass
        return menus
    return not wait_for(still_open, lambda menus: not menus, 5, every=0.02)

def open_menu(x, y, button="right"):
    """Click at (x, y) and return the FL popup menus open then ([]: none came)"""
    click(x, y, button, wait=0)
    return wait_for(popups, bool, 1.5, every=0.01)

UNDO_MARKER = "MCP automation clip"  # a named undo point before the tool's first change

UNDO_CAP = 100  # entries FL's undo history keeps

def history_length(state):
    """Entries in FL's undo history, from an undo_state reply (hint "position/length")"""
    return int(state["hint"].split("/")[-1])

def steps_since(start):
    """Undo steps back through a named undo point (included), counted from FL's history length;
    start: save_undo's reply. None if it can't tell: the history is full (its length stops
    growing at 100) or something was undone (history_added)."""
    added = history_added(start)
    return None if added is None else added + 1

def undo_through(marker, start, limit=UNDO_CAP):
    """Undo back through a named undo point (start: save_undo's reply); returns the steps taken.
    Counted from FL's history length while it can (steps_since); else FL's hint names each
    undone entry ("Undone: <name>"), read with the mouse parked off FL and the user's input blocked,
    and the walk stops at a hint that isn't an undo message or after limit steps: then everything is
    redone and it raises (it never undoes past what it can see)."""
    def undone():
        """FL's hint after an undo step. The mouse over FL can replace it: then that step is redone and undone again"""
        hint = fl_request("hint")["hint"]
        for _ in range(3):
            if hint.startswith("Undone: "):
                break
            move_history(1, undo=False)
            move_history(1, undo=True)
            hint = fl_request("hint")["hint"]
        return hint
    count = steps_since(start)
    if count is not None and 1 <= count <= limit:
        move_history(count, undo=True)
        hint = fl_request("hint")["hint"]
        if hint.startswith("Undone: ") and hint != f"Undone: {marker}":  # FL says it stopped elsewhere
            move_history(count, undo=False)
            raise FLStudioError(f"Undoing {count} step(s) didn't reach {marker!r} ({hint}); redone.")
        return count
    hint, steps = "", 0
    with input_blocked([], stops=False), mouse_parked():
        for steps in range(1, limit + 1):
            move_history(1, undo=True)
            hint = undone()
            if hint == f"Undone: {marker}":
                return steps
            if not hint.startswith("Undone: "):
                break
        move_history(steps, undo=False)
    raise FLStudioError(f"Couldn't find {marker!r} in FL's undo history (FL's hint: {hint!r}); nothing undone.")

@stop_later()
def close_boxes(boxes=("TNameEditForm",)):
    """Close FL's popup menu (API; Escape if that fails) and boxes of these classes (Escape: no
    API, and FL refuses API calls while one is open) left open"""
    for _ in range(6):
        if any(fl_top_window(cls) for cls in boxes):
            escape = foreground_class() in boxes  # (one that's closing isn't: another window would get the key)
        elif popups():
            fl_request("ui", close_menu=True)
            escape = not menus_closed()
        else:
            return
        if escape:
            if not fl_is_in_front():
                return  # Escape would go to the window in front (maybe a game)
            press_keys(VK_ESCAPE)
        time.sleep(0.2)

def menu_keys(keys):
    """Keys ("down", "up", "right", "left", "enter", "escape") to FL's open popup menu: API, the keys where it
    fails (each only while a menu is open: the API may have acted before its reply failed)"""
    if not keys:
        return
    try:
        fl_request("ui", keys=list(keys))
    except FLStudioError:
        for key in keys:
            if not popups():
                return
            press_keys({"down": VK_DOWN, "up": VK_UP, "right": VK_RIGHT, "left": 0x25, "enter": VK_RETURN,
                        "escape": VK_ESCAPE}[key])
            time.sleep(0.15)

def menu_jump(menus, vk):
    """Home or End in the one open menu, until its highlight has moved (0.1 s at most: it can be there already):
    keys sent through FL's API could overtake it"""
    rect = window_rect(menus[0])
    before = menu_highlight(rect)
    press_keys(vk)
    wait_for(lambda: menu_highlight(rect), lambda row: row not in (None, before), 0.1, every=0.005)

def wait_for_step(before):
    """Wait until FL's undo history has a new step since before (an undo_state reply); returns the steps added
    (0: none within 0.3 s; None: the history is full and can't tell)"""
    added = wait_for(lambda: history_added(before), lambda added: added != 0, 0.3, every=0.01)
    if added is None:
        time.sleep(0.15)
    return added

def value_text(value):
    return f"{value:.6f}".rstrip("0").rstrip(".") or "0"

def last_tweaked_item(row):
    """Click an item of Tools > Last tweaked in FL's main menu (FL in front); row: CREATE_CLIP_ROW
    or COPY_VALUE_ROW"""
    bar = next((rect for _, cls, _, rect, visible in child_windows(fl_main_window()[0])
                if cls == "TNewMenu" and visible), None)
    if bar is None:
        raise FLStudioError("Couldn't find FL Studio's main menu.")
    left, top, right, bottom = bar
    opened = open_menu(left + (right - left) * TOOLS_MENU_X, (top + bottom) / 2, "left")
    if len(opened) != 1:
        raise FLStudioError("FL's Tools menu didn't open.")
    time.sleep(0.1)  # drawn
    tools = opened[0]
    left, top, right, bottom = window_rect(tools)
    if not any(menu_like((right - left, bottom - top), menu) for menu in TOOLS_MENUS):
        raise FLStudioError("The menu that opened isn't FL's Tools menu as expected "
                            f"({right - left}x{bottom - top} px).")
    scale = menu_scale()
    # Last tweaked: the last row but one. A click opens its submenu at once, the mouse on it only after 0.3 s
    click(left + 60 * scale, bottom - row_middle("br"), wait=0)
    sub = wait_for(lambda: [p for p in popups() if p != tools], bool, 1.5, every=0.02)
    if len(sub) != 1:
        raise FLStudioError("FL's Last tweaked menu didn't open.")
    left, top, _, _ = window_rect(sub[0])
    click(left + 60 * scale, top + row_middle(row), wait=0)
    if not menus_closed():
        raise FLStudioError("FL's Last tweaked menu stayed open.")

RACK_FILTER = "Channel display filter"  # the channel rack caption's filter menu (its hint)
RACK_FILTER_SPOT = (112, 8)  # px (100%) from the rack's top left: on that button
# What's above All and Unsorted in its menu (menu_px): All, a separator, Automation, Unsorted, the user's groups
RACK_ALL_ROW, RACK_UNSORTED_ROW = "b", "brsr"
RACK_GROUPS_TRIED = 12  # Unsorted + up to 11 of the user's groups
MENU_ITEM_X = 30  # px (100%) into a menu: on its items' text

def rack_filter_back(before, created=None):
    """Put the channel rack's filter group back: FL switches it to "Automation" when it makes an
    automation clip ("Audio" for an audio clip), and undo doesn't switch it back (no API sets it).
    Picks rows of the rack's filter menu (All first when it showed every channel) until the group's
    channels are before's, the new clip's channel aside. before: a rack_group reply. Returns warnings."""
    def same():
        now = fl_request("rack_group")["names"]
        if created in now and len(now) > len(before["names"]):
            now.remove(created)
        return now == before["names"]
    warnings, shown = [], False
    try:
        if same():
            return []
        with fl_in_front(warnings), cursor_kept():
            shown = fl_request("rack_group", show=True)["visible"]
            rack = channel_rack_rows()[0]
            left, top, _, _ = window_rect(rack)
            scale = window_scale(rack)

            def hint(x, y):  # a caption button writes its hint only as the mouse comes onto it: cleared first
                fl_request("ui", hint="")
                hover(x, y)
                return fl_request("hint")["hint"].strip()
            hint(left + 20 * scale, top + 60 * scale)
            spots = [(left + RACK_FILTER_SPOT[0] * scale, top + RACK_FILTER_SPOT[1] * scale)]
            spots += [(x, top + RACK_FILTER_SPOT[1] * scale) for x in range(left + 4, left + round(250 * scale), 3)]
            button = next((spot for spot in spots if hint(*spot) == RACK_FILTER), None)
            if button is None:
                raise FLStudioError("couldn't find its filter button")
            button = (button[0] + 3 * scale, button[1])  # into it: the sweep stops at its left edge
            rows = [RACK_ALL_ROW] if len(before["names"]) == before["all"] else []
            rows += [RACK_UNSORTED_ROW + "r" * i for i in range(RACK_GROUPS_TRIED)] + [RACK_ALL_ROW]
            height = None  # the menu's, once seen
            below_menu = lambda row: height is not None and row_middle(row) > height - menu_px("b")
            for row in dict.fromkeys(rows):
                if below_menu(row):
                    continue
                if same():
                    break
                listed = fl_request("rack_group")["names"]
                opened = open_menu(*button, "left")
                if len(opened) != 1:
                    raise FLStudioError("its filter menu didn't open")
                time.sleep(0.2)  # drawn
                menu = window_rect(opened[0])
                height = menu[3] - menu[1]
                if below_menu(row):
                    close_boxes()
                    continue
                click(menu[0] + MENU_ITEM_X * menu_scale(), menu[1] + round(row_middle(row)))
                if not menus_closed():
                    close_boxes()
                wait_for(lambda: fl_request("rack_group")["names"], lambda names: names != listed, 0.3, every=0.02)
                if same():
                    break
            else:
                raise FLStudioError("no group in its filter menu matched")
    except FLStudioError as error:
        warnings.append(f"FL switched the channel rack's filter to another group and it couldn't be switched back "
                        f"({error}): pick it in the rack's caption.")
    finally:
        if shown and not before["visible"]:
            fl_request("rack_group", show=False)
    return warnings

INSERT_TRACK_UNDO = "Undone: Playlist insert track"  # FL's hint after undoing a track insert

def insert_playlist_track(after, ticks, warnings=None):
    """Insert an empty playlist track after one (Insert one, in the next track's menu, adds a
    track above that one); returns the new track's number"""
    before = fl_request("undo_state")
    with PlaylistMouse(after, ticks, warnings=warnings) as view:
        top, bottom = view.row()
        below = view.track + 1
        name = fl_request("set_playlist_track", track=below)["name"]
        y = bottom + (bottom - top) // 2
        if track_hint(view.stable_hint(view.names_x, y))[0] != name:
            raise FLStudioError(f"Couldn't find playlist track {below}'s name below track {view.track}.")
        click(view.names_x, y, "right")
        if not wait_for(popups, bool, 1.5):
            raise FLStudioError("The playlist track's menu didn't open.")
        press_keys(VK_END)  # End and Enter: no API
        time.sleep(0.1)
        menu_keys(["up"] * 4)  # Move down, ..., Insert one
        press_keys(VK_RETURN)
        menus_closed()
    # The insert adds one undo entry; a full history can't count it, so FL's hint names the newest
    added = history_added(before)
    if added is None:
        with mouse_parked():  # FL rewrites its hint under the mouse (over the mixer, say)
            move_history(1, undo=True)
            hint = fl_request("hint")["hint"]
            move_history(1, undo=False)
        added = 1 if hint.lower() == INSERT_TRACK_UNDO.lower() else 0
    if added != 1:
        raise FLStudioError("FL didn't insert a playlist track.")
    return below

def automation_clip(param: str, points: list[list], channel: str = "", track: str = "", slot: int | None = None,
                    to: str = "", after: str = "", end: float | str | None = None, name: str = ""):
    """
    Make a playlist automation clip (FL's Tools > Last tweaked > Create automation clip, then its
    points in the playlist; mouse: only while the user allows it).
    What: as record_automation: param of a channel's plugin or a mixer track's effect (slot 0-9;
    "mix" = its mix level), or a mixer track's (no slot) "volume", "pan" or "sep".
    points: [[bar, value, curve, tension], ...] in time order. bar: 1 = song start, decimals are
    parts of a bar rounded to a tick (3.25 = bar 3 beat 2 in 4/4), or FL's "bar:step:tick" text
    ("3:05:12": 16th steps from 1, ticks from 0; 24 ticks a step at 96 PPQ); points at least 2 ticks
    apart (4 with tension). value: 0-1 (pan/sep 0.5 = center), or display text for plugin
    params (as set_plugin_param). curve (optional): how it goes on to the next point: linear (default), hold (step),
    smooth, single curve 2/3, double curve (2/3), half sine, stairs, smooth stairs, pulse, wave.
    tension (optional): -1 to 1, FL's tension for that segment (0 default; not for hold). Linear:
    > 0 changes fast first then eases into the next point, < 0 starts slow; 1 is FL's steepest.
    Other curves: FL's own effect (stairs, pulse, wave: frequency). The last point's curve and
    tension apply only past it (end). Points added by hand later take the last curve/tension set.
    to: playlist track (number or name) for the clip; the time range must be free there.
    after: instead, insert a new track after this one for it. end: the clip's end, as a point's bar
    (default: the last point). name: rename the clip. Returns {"clip": name, "track": number, "undo": steps
    that undo it all (None if FL's history couldn't tell)}; problems come back as warnings. FL
    comes to the front; FL windows over the playlist hide for a moment; for close or fine points
    the playlist zooms in, then back; its snap changes meanwhile; FL's switch of the channel
    rack's filter to Automation is put back. The parameter is left at the first value. On an
    error everything is undone.
    """
    if bool(to) == bool(after):
        raise ValueError("Give either to (the playlist track for the clip) or after (a new track goes after it)")
    if bool(channel) == bool(track):
        raise ValueError("Give either channel, or track (and slot)")
    args = {"channel": channel} if channel else {"track": track, "slot": slot}
    if track and slot is None:
        param = {"v": "volume", "vol": "volume", "p": "pan"}.get(param.lower(), param.lower())
    plugin_param = not (track and slot is None) and param != "mix"
    require("mouse", "focus")  # before any change, so a refusal leaves FL as it was
    timing = fl_request("playlist_view", show=False)
    ppq, bars = timing["ppq"], song_bars()
    step = ppq // 4
    bar_ticks = lambda time_: point_ticks(time_, ppq, bars)

    # [ticks, 0-1 value, curve on to the next point (None: linear), its tension]; a display text
    # stays text until after the undo marker (its probe leaves an undo entry: counted, undone on error)
    clip = []
    for point in points:
        if not 2 <= len(point) <= 4:
            raise ValueError("Each point is [bar, value], [bar, value, curve] or [bar, value, curve, tension]")
        value = display_text(point[1]) if plugin_param else None
        if value is None:
            value = float(point[1])
            if not 0 <= value <= 1:
                raise ValueError("A value must be 0-1")
        curve = str(point[2]).strip().lower() if len(point) > 2 and point[2] not in (None, "") else "linear"
        curve = CURVE_ALIASES.get(curve, curve)
        if curve is not None and curve not in CURVES:
            raise ValueError(f"curve is one of linear, {', '.join(CURVES)}")
        tension = float(point[3]) if len(point) > 3 and point[3] is not None else 0.0
        if not -1 <= tension <= 1:
            raise ValueError("tension is -1 to 1")
        if tension and curve == "hold":
            raise ValueError("A hold segment has no tension")
        clip.append([bar_ticks(point[0]), value, curve, tension])
    if not clip:
        raise ValueError("Give at least one point")
    if any(b[0] <= a[0] for a, b in zip(clip, clip[1:])):
        raise ValueError("Points must be in time order, at different times")
    start = clip[0][0]
    end_ticks = clip[-1][0] if end is None else bar_ticks(end)
    if end_ticks <= start or end_ticks < clip[-1][0]:
        raise ValueError("The clip needs an end after its first point and not before its last (end, or a 2nd point)")
    if end_ticks > clip[-1][0]:
        clip.append([end_ticks, clip[-1][1], None, 0.0])
    clip[-1][2:] = [None, 0.0]
    segments = list(zip(clip, clip[1:]))
    # The snap the points between the ends are added on (FL places the clip's ends itself)
    snap_mode, cell = point_snap([c[0] for c in clip[1:-1]], ppq, whole_beats=len(bars.changes) == 1 and timing["ppb"] % ppq == 0)
    # px per tick (100%) the playlist needs: points apart enough to tell, tension handles from their
    # points, snap cells wide enough to click in (or ticks, without a snap)
    gaps = [(TENSION_GAP if a[3] else POINT_GAP) / (b[0] - a[0]) for a, b in segments]  # TENSION_GAP > POINT_GAP
    need = max(gaps + [SNAP_CELL / cell if cell else FREE_TICK])
    if need > MAX_TICK:
        a, b = segments[gaps.index(max(gaps))]
        raise ValueError(f"Points at {tick_text(a[0], ppq, bars)} and {tick_text(b[0], ppq, bars)} are too close for "
                         f"FL's playlist (at least {math.ceil(POINT_GAP / MAX_TICK)} ticks apart, "
                         f"{math.ceil(TENSION_GAP / MAX_TICK)} with tension).")

    names_before = collections.Counter(c["name"] for c in fl_request("get_channel_names"))
    rack_before = fl_request("rack_group")
    tweaked = view = None
    notes = []  # both playlist views' warnings
    undo_start = fl_request("save_undo", name=UNDO_MARKER)
    try:
        # Display texts -> 0-1 values first: a refused one stops the tool before the playlist changes
        found = find_values([c[1] for c in clip if isinstance(c[1], str)], param, args)
        for c in clip:
            if isinstance(c[1], str):
                c[1] = found[c[1]]
        target = insert_playlist_track(after, start, notes) if after else to
        with PlaylistMouse(target, start, warnings=notes) as view:
            scale = window_scale(view.form)
            top, bottom = view.row()
            head_y = top + round(3 * scale)
            # FL's undo history holds 100 entries; past that the marker (and the undo) is lost.
            # Entries: those since the marker (an insert, the probes'), tweak, create, Shift+C,
            # a Shift+Down per track, 4 resets, then per point
            entries = ((history_added(undo_start) or 0) + 3 + view.track - 1 + (4 if len(clip) > 2 else 0)
                       + (len(clip) - 2) + len(clip)
                       + sum(1 for c in clip[:-1] if c[2]) + 2 * sum(1 for c in clip[:-1] if c[3]))
            if entries > 95:
                raise ValueError(f"Too many points for FL's undo history (about {entries} steps, 95 at most): "
                                 "split them into more clips.")
            x_at = view.x_at
            def point_x(ticks):
                """x where FL's hint names a point: mid-tick (x_mid); for the clip's last point 2 px
                left of its tick, the clip's right edge, where the mouse can be just off the clip"""
                return x_at(ticks) - round(2 * scale) if ticks == end_ticks else view.x_mid(ticks)
            view.zoom_out(need * scale, end_ticks - start)
            if to:  # over any clip's header the hint is "start for length", over the grid a time
                spacing = max(step, (end_ticks - start) // 64)
                for ticks in range(start, end_ticks, spacing):
                    x = x_at(min(ticks + step // 2, (ticks + end_ticks) // 2))
                    for _ in range(3):  # FL can show a passing status ("Finalizing") for a moment
                        shown = view.stable_hint(x, head_y)
                        if hint_ticks(shown, ppq, bars) is not None or " for " in shown:
                            break
                        time.sleep(0.4)
                    if hint_ticks(shown, ppq, bars) is None:
                        raise FLStudioError(f"Track {view.track} isn't free at {tick_text(ticks, ppq, bars)} "
                                            f"(FL's hint: {shown!r}); nothing made.")
            if view.pause_point():
                view.zoom_out(need * scale, end_ticks - start)
            view.zoom_in(1, need * scale)
            if len(clip) > 2:
                view.snap(snap_mode)
            view.exits.callback(close_boxes)  # runs first on the way out, with FL still in front

            # Create it: the control as last tweaked, the time selection as its range
            tweaked = fl_request("tweak", param=param, value=clip[0][1], **args)
            selection = fl_request("song_state")["selection_beats"]  # the playlist's, now it has the focus
            fl_request("time_selection", start=start / ppq, end=end_ticks / ppq)
            try:
                last_tweaked_item(CREATE_CLIP_ROW)
            finally:
                fl_request("time_selection", **({"start": selection[0], "end": selection[1]}
                                                 if selection[1] > selection[0] >= 0 else {}))
            def new_channels():
                now = fl_request("get_channel_names")
                added = collections.Counter(c["name"] for c in now) - names_before
                return [c for c in now if added[c["name"]]]
            made = wait_for(new_channels, bool, 3)
            if len(made) != 1:
                raise FLStudioError("FL made no automation clip.")
            created = made[0]["name"]
            if tweaked["name"] and tweaked["name"].lower() not in created.lower():
                raise FLStudioError(f"FL made the clip {created!r} for another control than {tweaked['name']!r}.")

            # Bring it down to the track: it went on the first track free over its range
            fl_request("playlist_view")  # the playlist takes the keys
            time.sleep(GLIDE)  # FL shows the track it's on
            view.__dict__.pop("x_ticks", None)  # in case the view moved
            view.row_again()
            head_x = x_at(start + min(end_ticks - start, ppq) // 2)
            press_keys(VK_SHIFT, VK_C)
            time.sleep(0.15)

            def on_target():
                """Whether the clip is on the target track: looked for twice, as it could be moved past it. FL scrolls
                to the clip when it's selected or moved out of view."""
                for last in (False, True):
                    try:
                        if view.clip_at(head_x, view.row_again()[0] + round(3 * scale)) == (start, end_ticks - start):
                            return True
                    except FLStudioError:  # still scrolling
                        if last:
                            raise
                        time.sleep(GLIDE)
                return False
            for move in range(view.track):
                if on_target():
                    break
                unmoved = fl_request("undo_state")
                press_keys(VK_SHIFT, VK_DOWN)
                if wait_for_step(unmoved) == 0 and move == 0:  # FL missed the keys: once more
                    fl_request("playlist_view")
                    time.sleep(0.3)
                    press_keys(VK_SHIFT, VK_C)
                    time.sleep(0.15)
            else:
                raise FLStudioError(f"Couldn't bring the new clip to track {view.track}.")

            body_top = body_bottom = copied = None  # copied: the value Copy value took last

            def measure():
                """Where the clip is: its row, and the body under its header (value 1 at its top, 0 at its bottom)"""
                nonlocal top, bottom, head_y, body_top, body_bottom
                top, bottom = view.row_again()
                head_y = top + round(3 * scale)
                x = x_at(start + min(end_ticks - start, ppq) // 2)
                inside, outside = head_y, min(top + round(40 * scale), bottom - 2)
                while outside - inside > 1:
                    middle = (inside + outside) // 2
                    inside, outside = (middle, outside) if " for " in view.stable_hint(x, middle) else (inside, middle)
                body_top, body_bottom = outside + 0.5, bottom - 0.5

            def pause_point():
                """Pause between two points if the user pressed P; then the clip is looked for where it was"""
                nonlocal copied
                if not view.pause_point():
                    return
                if window_scale(view.form) != scale:
                    raise FLStudioError("The playlist was moved to a screen with another scaling while the tool was paused.")
                view.zoom_out(need * scale, end_ticks - start)
                view.zoom_in(1, need * scale)
                x = x_at(start + min(end_ticks - start, ppq) // 2)
                if view.clip_at(x, view.row()[0] + round(3 * scale)) != (start, end_ticks - start):
                    raise FLStudioError(f"After the pause the clip isn't on track {view.track} any more.")
                if len(clip) > 2:
                    view.snap(snap_mode)
                measure()
                copied = None  # the user may have copied something else
            measure()
            y_of = lambda value: round(body_bottom - value * (body_bottom - body_top))
            point_hint = lambda k, n, ticks: f"Point {k}/{n}: {tick_text(ticks, ppq, bars)}"

            def on_point(shown, expected):
                """Over a point FL's hint is "Point k/n: time", or for controls with a value text
                (mixer volume: "0.0dB") that text; elsewhere a time or a tension handle"""
                if shown.startswith("Point "):
                    return shown == expected
                return bool(shown) and hint_ticks(shown, ppq, bars) is None and " for " not in shown

            def point_menu(x, y, expected):
                for again in (False, True):
                    shown = view.hint_like(x, y, lambda shown: on_point(shown, expected))
                    if not on_point(shown, expected):
                        raise FLStudioError(f"Expected FL's hint {expected!r} at a point, got {shown!r}.")
                    menus = open_menu(x, y)
                    if len(menus) == 1:
                        time.sleep(0.05)
                        return menus
                    view_log(f"{len(menus)} menus after a right-click on {expected}")
                    if menus or again:  # none: FL missed the click, once more
                        raise FLStudioError("The point's menu didn't open.")

            def choose_curve(menus, k, curve):
                """In point k's open menu choose a curve (Home lands on Delete, then CURVES)"""
                menu_jump(menus, VK_HOME)  # Home and Enter: no API
                menu_keys(["down"] * (CURVES.index(curve) + 1))
                press_keys(VK_RETURN)
                if not menus_closed():
                    raise FLStudioError(f"The point's menu stayed open setting point {k}'s curve.")

            def handle_y(k, x, guess):
                """y of the tension handle of the segment ending at point k (by its hint, ~18 px
                tall at 125%), searched out from guess across the track's row"""
                want = f"Point {k - 1} to {k} tension"
                guess = min(max(guess, top + 2), bottom - 1)
                for d in range(0, bottom - top, max(1, round(7 * scale))):
                    for y in dict.fromkeys((guess - d, guess + d)):
                        if top + 2 <= y <= bottom - 1 and view.stable_hint(x, y) == want:
                            return y
                raise FLStudioError(f"Couldn't find the tension handle between points {k - 1} and {k}.")

            def line_y(x):
                """y of the clip's line at x: the mean of the brightest pixels down the body"""
                ys = range(int(body_top) - 1, int(body_bottom) + 2)
                for y in (ys[0], ys[len(ys) // 2], ys[-1]):
                    view.clear(x, y)
                color = screen_grab(x, ys[0], x + 1, ys[-1] + 1)
                light = {y: sum(color(x, y)) for y in ys}
                bright = [y for y in ys if light[y] >= max(light.values()) * 0.8]
                return sum(bright) / len(bright)

            # A point FL adds takes the curve and the tension last changed, in any clip (choosing
            # the curve a point already has doesn't count). So on the clip's one segment first:
            # its end point to hold, then single curve (FL's default, linear); its tension up a
            # little, then reset (right-click the handle: no menu)
            level = tweaked["after"]  # FL's own value (a stepped parameter rounds)
            if len(clip) > 2:
                for curve in ("hold", "single curve"):
                    choose_curve(point_menu(point_x(end_ticks), y_of(level), point_hint(2, 2, end_ticks)), 2, curve)
                x = x_at((start + end_ticks) // 2)
                y = handle_y(2, x, y_of(level))
                drag(x, y, y - round(10 * scale))
                click(x, handle_y(2, x, y), "right")
                time.sleep(0.2)

            # Add the points between the ends, while the line is still flat. A segment's tension
            # handle sits on the line halfway along it, where an evenly spaced point would go, so
            # click off the line, clear of the handle (tall in a low track): the point still lands on it
            n = 2
            for k, (ticks, *_) in enumerate(clip[1:-1], start=2):
                pause_point()
                y = y_of(level)
                offs = [y_of(level - share if level > 0.5 else level + share) for share in (0.35, 0.5)]
                off = next((o for o in offs if not view.stable_hint(point_x(ticks), o).endswith(" tension")), offs[-1])
                x = spot = view.aim(ticks, point_x(ticks), off)  # mid-tick: FL adds it at the tick under the mouse
                if cell:  # into its snap cell (a click a little before it could go to the one before): not where the point lands
                    x = min(view.nudged(x, cell / 4), view.grid[2] - 2)
                for again in (False, True):
                    view.hint(x, off)
                    without = fl_request("undo_state")
                    click(x, off, "right", held=(VK_SHIFT,), wait=0)
                    wait_for_step(without)
                    shown = view.hint_like(spot, y, lambda shown: on_point(shown, point_hint(k, n + 1, ticks)))
                    found = POINT_HINT.match(shown)
                    landed = hint_ticks(found[3], ppq, bars) if found and found[1] == str(k) else None
                    if again or landed in (None, ticks):
                        break
                    # FL put it a tick or so off: undo it, and click once more, moved by that
                    view_log(f"point {k} landed at {landed}, not {ticks} ticks: again")
                    move_history(1, undo=True)
                    x, spot = (view.nudged(at, ticks - landed) for at in (x, spot))
                n += 1
                if not on_point(shown, point_hint(k, n, ticks)):
                    raise FLStudioError(f"Adding a point at {tick_text(ticks, ppq, bars)}: FL's hint shows {shown!r}.")

            # Their values and curves. Type in value... (the menu's last item) opens a box that takes 0-1 when
            # FL's hint names points "Point k/n", but the control's units when it shows a value
            # there (mixer volume: dB): then set the control, Copy value (Last tweaked menu) and
            # Paste value (the point menu's item above Type in value). A point's curve is the segment
            # ending at it
            typed = bool(POINT_HINT.match(view.stable_hint(point_x(start), y_of(level))))
            for k, (ticks, value, *_) in enumerate(clip, start=1):
                pause_point()
                x, pasted = point_x(ticks), False
                if abs(value - level) >= 1e-6:
                    if not typed and copied != value:
                        fl_request("tweak", param=param, value=value, **args)
                        last_tweaked_item(COPY_VALUE_ROW)
                        copied = value
                    menus = point_menu(x, y_of(level), point_hint(k, n, ticks))
                    if typed:
                        front = foreground_class()
                        press_keys(VK_END)
                        press_keys(VK_RETURN)
                        if wait_for(foreground_class, lambda c: c != front, 1.5, every=0.02) == front:
                            raise FLStudioError("FL's value box didn't open.")
                        time.sleep(0.05)
                        type_text(value_text(value))
                        press_keys(VK_RETURN)
                        wait_for(foreground_class, lambda c: c == front, 1.5, every=0.02)
                        menus_closed()  # this menu can still be fading: it would count as the next one
                    else:
                        menu_jump(menus, VK_END)  # End and Enter: no API
                        menu_keys(["up"])
                        press_keys(VK_RETURN)
                        if not menus_closed():
                            raise FLStudioError("The point's menu stayed open pasting its value.")
                        pasted = True  # that makes its curve hold too
                    shown = view.hint_like(x, y_of(value), lambda shown: on_point(shown, point_hint(k, n, ticks)))
                    if not on_point(shown, point_hint(k, n, ticks)):
                        raise FLStudioError(f"Point {k} didn't take the value {value_text(value)} (FL's hint: {shown!r}).")
                curve = clip[k - 2][2] or ("single curve" if pasted else None)  # FL's default
                if k > 1 and curve:
                    choose_curve(point_menu(x, y_of(value), point_hint(k, n, ticks)), k, curve)

            # Each segment, with both its ends done: a held one has no tension handle; the others' tensions
            # go from 0, each handle dragged up or down (in pieces where the screen's edge is nearer; it moves
            # along with the curve); then the linear and single curves FL drew are checked
            for k in range(2, n + 1):
                pause_point()
                (t0, v0, curve, tension), (t1, v1) = clip[k - 2], clip[k - 1][:2]
                # Not where a segment is too short or narrow to tell its middle
                check = (CHECK_CURVES and curve in (None, "single curve")
                         and abs(v1 - v0) * (body_bottom - body_top) >= 8 * scale
                         and (t1 - t0) * view.x_ticks[2] >= TENSION_GAP * scale)
                if not (check or tension or curve == "hold"):
                    continue
                x = x_at((t0 + t1) // 2)
                if curve == "hold":
                    # A straight segment has its handle halfway in time and value; points close together leave it
                    # only the gap between their hint areas, so look along the middle (as wide as
                    # TENSION_GAP), between the points
                    middle, half = view.x_of((t0 + t1) / 2), TENSION_GAP * scale / 2
                    low = max(view.x_of(t0) + 1, middle - half, view.grid[0] + 2)
                    high = min(view.x_of(t1) - 1, middle + half, view.grid[2] - 2)
                    handle = f"Point {k - 1} to {k} tension"
                    if any(view.stable_hint(x, y_of((v0 + v1) / 2)) == handle
                           for x in range(math.ceil(low), math.floor(high) + 1, max(1, round(2 * scale)))):
                        raise FLStudioError(f"Point {k}'s curve didn't change to hold.")
                if tension:
                    y = handle_y(k, x, y_of((v0 + v1) / 2))
                    sign = -1 if (tension > 0) == (v1 >= v0) else 1  # -1: up
                    _, low, _, high = monitor_rect(x, y)
                    left = round(abs(tension) * TENSION_PX * scale)
                    while left > 0:
                        room = y - low - 2 if sign < 0 else high - 3 - y
                        if room < 5:
                            raise FLStudioError(f"No room on screen to drag the tension between points {k - 1} and {k}.")
                        move = min(left, room)
                        drag(x, y, y + sign * move)
                        left -= move
                        if left:
                            y = handle_y(k, x, y)
                if not check:
                    continue
                # Its middle (where its handle sits) is where its tension puts it
                f = 1 / (1 + math.exp(-K_MAX * tension / 2))  # how far along it is halfway in time
                view.hint(x, head_y)  # the mouse off the body, so nothing there is lit
                seen, want = line_y(x), body_bottom - (v0 + (v1 - v0) * f) * (body_bottom - body_top)
                if abs(seen - want) > 2.5 * scale:
                    shape = "straight" if not tension else f"with tension {tension:g}"
                    raise FLStudioError(f"FL didn't draw the curve from point {k - 1} to {k} {shape} "
                                        f"(its middle is {seen - want:+.0f} px off).")
            if copied is not None:
                fl_request("tweak", param=param, value=clip[0][1], **args)  # left at the first value
            placed_on, warnings = view.track, view.warnings
    except Exception as error:
        def rack_note():  # FL's switch of the channel rack's filter isn't undone: put it back
            try:
                return "".join(" " + w for w in rack_filter_back(rack_before))
            except Exception as rack_error:
                return f" Couldn't check the channel rack's filter: {rack_error}"
        # The view's warnings say what it couldn't put back (the playlist's zoom, say)
        view_notes = "".join(" " + w for w in notes)
        if view and view.edited:  # an undo would take the user's changes back too
            raise FLStudioError(f"{error} The user may have changed the song during the pause, so nothing was undone: what "
                                f"this made is still there, before their changes in FL's history.{rack_note()}{view_notes}") from error
        try:
            steps = undo_through(UNDO_MARKER, undo_start)
        except FLStudioError as undo_error:
            raise FLStudioError(f"{error} Then couldn't undo its steps: {undo_error}{rack_note()}{view_notes}") from error
        if tweaked:  # the undo usually puts it back: then nothing is set (no entry, the redo list kept)
            fl_request("tweak", param=param, value=tweaked["before"], restore=True, **args)
        note = rack_note() + view_notes
        if steps > 1 or note:
            undid = f" Undid its {steps - 1} step(s){'.' if view_notes else '; FL is as before.'}" if steps > 1 else ""
            raise FLStudioError(f"{error}{undid}{note}") from error
        raise
    warnings += rack_filter_back(rack_before, created)
    # Count its undo steps (marker included), then redo them. A redone clip has FL's name again,
    # so rename it after (a rename isn't an undo entry)
    steps = None if view.edited else steps_since(undo_start)
    if view.edited:
        warnings.append("The user may have changed the song during the pause, so the undo steps weren't counted.")
    elif steps is None:
        try:
            steps = undo_through(UNDO_MARKER, undo_start)
        except (FLStudioError, StoppedByUser):
            steps = None  # the clip stands; how many undo steps it took is unknown
        else:
            move_history(steps, undo=False)
    if name:
        fl_request("set_channel", channel=created, name=name)
        created = name
    return with_warnings({"clip": created, "track": placed_on, "undo": steps}, warnings)

def wait_for(read, done, timeout, every=0.2):
    """Poll read() (every some seconds) until done(value) or timeout; returns the last value. FL can be
    too busy to answer for a moment (loading a plugin), so request errors are retried until timeout."""
    deadline = time.time() + timeout
    while True:
        stop_if_asked()
        try:
            value = read()
            if done(value) or time.time() > deadline:
                return value
        except FLStudioError:
            if time.time() > deadline:
                raise
        time.sleep(every)

# Plugins load the way FL's browser loads them. An instrument's .fst from the plugin
# database, opened in FL, becomes a new channel. An effect's .fst opened that way always
# goes to Master, so the browser is walked to it instead (ui.toggleBrowserNode opens a
# folder) and ui.enter (only while FL is the active app) loads it into the slot of the effect
# whose window had focus last, while that window is open (replacing the effect), else into
# the next free slot of the selected channel's mixer track
# (not the selected mixer track; no channel selected: nothing loads). The browser's
# "Plugin database" is the user's folder only (its Installed folder has every plugin FL's
# plugin scan found); FL's own folder has every native's .fst.
PLUGIN_KINDS = {"Generators": "instrument", "Effects": "effect"}

def plugin_database_dirs():
    """(the user's plugin database, FL's own)"""
    return (FL_USER_DATA_DIR / "Presets" / "Plugin database",
            fl_install_dir() / "Data" / "Patches" / "Plugin database")

def find_preset(plugin, kind):
    """(path parts below Plugin database, file) of a plugin's .fst; kind "Generators" or
    "Effects". Name exact, else its start, else contained (case-insensitive); the user's
    folder first, then Installed, then the shortest path."""
    user_dir, fl_dir = plugin_database_dirs()
    presets = {}
    for root in (user_dir, fl_dir):
        for folder in (root / kind, root / "Installed" / kind):
            for file in folder.rglob("*.fst"):
                presets.setdefault(file.relative_to(root).parts, file)
    names = {}
    for parts in presets:
        names.setdefault(parts[-1][:-4].lower(), parts[-1][:-4])
    query = plugin.strip().lower()
    matches = ([n for n in names if n == query] or [n for n in names if n.startswith(query)]
               or [n for n in names if query in n])
    if len(matches) != 1:
        what = PLUGIN_KINDS[kind]
        if matches:
            raise ValueError(f"{plugin!r} matches several {what}s: {', '.join(sorted(names[m] for m in matches)[:15])}")
        close = [names[n] for n in difflib.get_close_matches(query, list(names), 5, 0.5)]
        raise ValueError(f"No {what} {plugin!r} in FL's plugin database" + (f". Close: {', '.join(close)}" if close else ""))
    parts = min((p for p in presets if p[-1][:-4].lower() == matches[0]),
                key=lambda p: (not presets[p].is_relative_to(user_dir), p[0] != "Installed", len(p), p))
    return parts, presets[parts]

def browser(move=0, tab=None, collapse=False):
    """Move FL's browser selection (collapse: close the folders passed going down); [caption,
    type] of each item passed (or the current one)"""
    return fl_request("browser", move=move, tab=tab, **({"collapse": True} if collapse else {}))

def browser_names(parts):
    """Lower-case names of every folder and .fst below Plugin database/parts, as the browser shows them"""
    return {item.name.lower() for item in plugin_database_dirs()[0].joinpath(*parts).rglob("*")
            if item.is_dir() or item.suffix.lower() == ".fst"}

def find_below(name, expected, check_current):
    """Move down FL's browser to the next item called name, closing the folders passed (so the
    walk stays at this level). expected: the names that may pass on the way (None: any), so
    walking out of the folder is caught."""
    if check_current:
        caption = browser()["items"][0][0]
        if caption.lower() == name.lower():
            return
    for _ in range(40):
        items = browser(move=25, collapse=True)["items"]
        last = len(items) - 1  # where the selection is: at the bottom FL stops, so the last item repeats
        while last and items[last] == items[last - 1]:
            last -= 1
        for i, (caption, _) in enumerate(items[:last + 1]):
            if caption.lower() == name.lower():
                if i < last:
                    browser(move=i - last)
                return
            if expected is not None and caption.lower() not in expected:
                raise FLStudioError(f"Found {caption!r} in FL Studio's browser while looking for {name!r}.")
        if last < len(items) - 1:
            break  # the bottom
    raise FLStudioError(f"Couldn't find {name!r} in FL Studio's browser.")

def browser_keys(*vks):
    """Press keys in FL's browser, only if FL is still in front and the browser has keyboard focus
    (elsewhere Ctrl+R exports the song)"""
    require_fl_in_front()
    if browser()["focused"] != "Browser":
        raise FLStudioError("FL Studio's browser didn't get keyboard focus, so no keys were sent.")
    press_keys(*vks)


def browser_enter():
    """Load the browser's selected file (ui.enter: FL acts on it only while it's the active app,
    so FL must be in front) if the browser is FL's focused window"""
    require_fl_in_front()
    if browser()["focused"] != "Browser":
        raise FLStudioError("FL Studio's browser isn't its focused window, so nothing was loaded.")
    fl_request("ui", keys=["enter"])


def walk_browser(path):
    """Select path (folders, then the file) in FL's browser, in the ALL tab, opening folders
    through the API and closing the ones passed. Expects the browser to be FL's focused window
    (FL needn't be in front)."""
    browser(tab="right")  # switching tabs selects the tab's first item
    for _ in range(8):
        if browser(tab="left")["tab"].upper() == "ALL":
            break
    else:
        raise FLStudioError("Couldn't find the ALL tab in FL Studio's browser.")
    if not browser()["items"][0][0]:
        raise FLStudioError("FL Studio's browser has nothing selected to start from.")
    for _ in range(40):  # to the top, where moving up stops
        items = browser(move=-100)["items"]
        if items[-1] == items[-2]:
            break
    else:
        raise FLStudioError("Couldn't reach the top of FL Studio's browser.")
    for depth, name in enumerate(path):
        find_below(name, browser_names(path[1:depth]) if depth else None, check_current=depth > 0)
        if depth < len(path) - 1:
            open_folder(browser_names(path[1:depth + 1]))

def open_folder(names):
    """Open the selected browser folder (ui node=1: opens, never closes) and select its first
    item. names: what may be in it. FL may act late, so it's asked again until the next item
    is one of them."""
    for _ in range(3):
        fl_request("ui", node=1)
        for _ in range(8):
            time.sleep(0.15)
            if browser(move=1)["items"][0][0].lower() in names:
                return
            browser(move=-1)
    raise FLStudioError("Couldn't open a folder in FL Studio's browser.")

def plugin_window_titles():
    """Titles of FL Studio's open plugin windows (effects' and instruments')"""
    return [title for _, title in fl_forms("TPluginForm")]

def effects_with_open_windows():
    """[track, slot, caption] of the mixer effects whose window may be open (an instrument's
    window with the same name and mixer track has the same caption)"""
    titles = plugin_window_titles()
    return fl_request("effect_windows", captions=titles) if titles else []

def close_effect_windows():
    """Close FL's open mixer effect windows (ui.escape: FL must be in front): the browser loads
    into the slot of the effect whose window had focus last while that window is open, replacing
    it, even once another window has focus (the API then reports no active effect)."""
    for track, slot, caption in effects_with_open_windows():
        if not close_effect_window(track, slot, caption, "its window wasn't closed and the new effect could "
                                                         "replace it: close it and try again"):
            raise FLStudioError(f"Couldn't close the window of the effect in mixer track {track}'s slot {slot}, "
                                "so the new effect could replace it: close it and try again.")

def close_effect_window(track, slot, caption, consequence):
    """Close a mixer effect's window (ui.escape with it focused, Esc if that fails; FL must be in
    front); whether it closed. consequence: focus_effect's error end if it can't get focus."""
    # Focusing opens its window if the caption was an instrument's; counting the windows with
    # that caption tells whether Esc closed it, whichever window has focus afterwards
    focus_effect(track, slot, consequence)
    count = plugin_window_titles().count(caption)
    require_fl_in_front()
    fl_request("ui", keys=["escape"])
    closed = plugin_window_closed(caption, count)
    if not closed and fl_request("active_effect")["active"] == [track, slot]:
        press_keys(VK_ESCAPE)  # the API's didn't close it
        closed = plugin_window_closed(caption, count)
    return closed

def plugin_window_closed(caption, count):
    """Whether fewer than count of FL's plugin windows have this caption, within half a second"""
    deadline = time.time() + 0.5
    while plugin_window_titles().count(caption) >= count:
        if time.time() > deadline:
            return False
        time.sleep(0.1)
    return True

def assign_free_mixer_track(channel, warnings):
    """FL's Ctrl+L on one channel, through the API: routes it to the first free mixer track
    (request free_mixer_track; one undo step) and names and colors that track after the channel,
    as Ctrl+L does (an undo keeps the name and color, as with Ctrl+L). Returns the track, or the
    one the channel already has alone. Ctrl+L itself only when no track is free by that test."""
    info = fl_request("set_channel", channel=channel)
    before = info["mixer_track"]
    if before and fl_request("get_mixer_track", track=before)["channels"] == [info["name"]]:
        return before
    free = fl_request("free_mixer_track")
    if free is not None:
        fl_request("set_channel", channel=channel, mixer_track=free)
        fl_request("set_mixer_track", track=free, name=info["name"], color=info["color"])
        return free
    with fl_in_front(warnings):
        previous = fl_request("select", channel=channel, focus="channel_rack")
        time.sleep(0.3)
        press_keys(VK_CONTROL, VK_L)
        track = wait_for(lambda: get_channel(channel, ["mt"]), lambda t: t != before, 3.0)
    if previous["channel"] >= 0:
        fl_request("select", channel=previous["channel"])
    if track == before:
        raise FLStudioError(f"Ctrl+L didn't change the channel's mixer track (still {track}).")
    return track

def add_instrument(plugin: str, link: bool = False, track: bool = False):
    """
    Add a channel with an instrument from FL's plugin database, as FL's browser does.
    plugin: name or its start, e.g. "vital". link: also route it to a free mixer track (FL's Ctrl+L).
    track: also make it an instrument track (as instrument_track; mouse).
    Returns the new channel's name, or {channel, mixer_track} with link, plus playlist_track with
    track. FL may open the plugin's window.
    """
    _, preset = find_preset(plugin, "Generators")
    warnings = []
    if track:
        require("mouse")  # instrument_track needs it: check before adding, so a refusal leaves FL as it was
    with focus_kept(warnings):
        index, name = open_preset(preset)
    if track:
        linked = instrument_track(str(index))
        result = {"channel": name, **linked.get("result", linked)[name]}
        return with_warnings(result, warnings + linked.get("warnings", []))
    if not link:
        return with_warnings(name, warnings)
    track = assign_free_mixer_track(str(index), warnings)
    return with_warnings({"channel": name, "mixer_track": track}, warnings)

# FL has no API to load a sample. A copy of its own Sampler or Audio Clip preset with the sample's path
# put in, opened as an instrument's preset, does it. FL loads a file it can't read as an empty channel
# without a word, so the file is read here first.
SAMPLE_PRESETS = {"sampler": "Sampler/Sampler.fst", "audio": "Misc/Audio Clip.fst"}  # in FL's Generators
SAMPLE_FORMATS = (".wav", ".wv", ".flac", ".ogg", ".mp3", ".aif", ".aiff")

def sample_file(file):
    """The sample at an absolute path, or the one in FL's packs with this name, else a name starting with
    it, else containing it"""
    path = Path(file.strip().strip('"'))
    if not path.is_absolute():
        query = path.name.lower().removesuffix(path.suffix.lower() if path.suffix.lower() in SAMPLE_FORMATS else "")
        packs = fl_install_dir() / "Data" / "Patches" / "Packs"
        names = {f: f.stem.lower() for f in packs.rglob("*") if f.suffix.lower() in SAMPLE_FORMATS}
        found = ([f for f, n in names.items() if n == query] or [f for f, n in names.items() if n.startswith(query)]
                 or [f for f, n in names.items() if query in n]) if query else []
        if len(found) != 1:
            shown = ", ".join(str(f.relative_to(packs)) for f in found[:15])
            raise ValueError(f"{len(found) or 'No'} samples in FL's packs fit {file!r}"
                             + (f": {shown}" if found else "; give another file's absolute path") + ".")
        path = found[0]
    if not path.is_file():
        raise ValueError(f"There's no file {path}.")
    if path.suffix.lower() not in SAMPLE_FORMATS:
        raise ValueError(f"FL loads samples as {' '.join(SAMPLE_FORMATS)}, not {path.name}.")
    audio.seconds(path)  # raises if it's no audio
    return path

FL_2026_API = 41  # general.getVersion(): 40 in FL 25.2.5, 46 in 26.2.3
LOADING_TIMEOUT = 2.0  # for requests while a plugin loads: FL 2026 can lose one then

def settled(read, hold=0.3, timeout=10.0):
    """read()'s value once it has stayed the same for hold seconds, or the last one at the timeout"""
    value, since = read(), time.time()
    deadline = since + timeout
    while time.time() < min(since + hold, deadline):
        time.sleep(0.05)
        if (now := read()) != value:
            value, since = now, time.time()
    return value

def open_preset(preset):
    """Add a channel by opening its preset in FL (the caller keeps the focus); returns (index, name)"""
    names = lambda: [c["name"] for c in fl_request("get_channel_names", timeout=LOADING_TIMEOUT)]
    before = names()
    more = lambda now: len(now) > len(before)
    try:
        open_in_fl(preset)
        after = wait_for(names, more, 20.0, every=0.05)
        if not more(after):
            raise FLStudioError(f"FL Studio didn't add a {preset.stem} channel within 20s.")
    except StoppedByUser:
        if more(wait_for(names, more, 5.0, every=0.05)):  # FL adds it all the same
            move_history(1, undo=True)
        raise
    index = next((i for i, (a, b) in enumerate(zip(after, before)) if a != b), len(before))
    if fl_request("api_version") >= FL_2026_API:  # other names come first there: Sampler, Generator, Fruity Wrapper
        after = settled(lambda: wait_for(names, more, 5.0))
    return index, after[index]

def add_sample_channel(sample, kind, name):
    """Add a channel (kind: SAMPLE_PRESETS) with a sample, FL's focus kept by the caller; returns (index, name)"""
    template = plugin_database_dirs()[1] / "Generators" / SAMPLE_PRESETS[kind]
    stem = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)[:100].strip(". ") or "Sample"
    with tempfile.TemporaryDirectory() as folder:
        preset = Path(folder) / f"{'_' * Path(stem).is_reserved()}{stem}.fst"  # FL names the channel after it
        preset.write_bytes(flp.sample_preset(template.read_bytes(), sample))
        index, shown = open_preset(preset)
    if shown != name:
        fl_request("set_channel", channel=index, name=name)
    return index, name

def add_sample(file: str, name: str = "", link: bool = False):
    """
    Add a Sampler channel with an audio file, to play from patterns (place_audio puts one in the playlist).
    file: absolute path, or a sample's name in FL's packs, its start or a part (e.g. "808 kick").
    name: the channel's (default: the file's). link: also route it to a free mixer track (FL's Ctrl+L).
    Returns the channel's name, or {channel, mixer_track} with link.
    """
    sample, warnings = sample_file(file), []
    with focus_kept(warnings):
        index, name = add_sample_channel(sample, "sampler", name.strip() or sample.stem)
    if not link:
        return with_warnings(name, warnings)
    return with_warnings({"channel": name, "mixer_track": assign_free_mixer_track(str(index), warnings)}, warnings)

def effect_names(index, timeout=10.0):
    """{slot: plugin} of a mixer track's effects"""
    return {e["slot"]: e["plugin"] for e in fl_request("get_mixer_track", timeout=timeout, track=index)["effects"]}

def channel_on_track(index, selected, warnings):
    """A channel on mixer track index (the selected one first) for FL's browser to load an
    effect through, and the track to route it back to when none was on it: then one (the
    selected one first) is routed there for the moment. Never an instrument track's channel: FL
    moves its mixer track's effects along with it, so the new one would leave with it too."""
    on_track = fl_request("channels_on", track=index)
    if on_track:
        return (selected if selected in on_track else on_track[0]), None
    plain = sorted((link for link in fl_request("instrument_link") if not linked(link)),
                   key=lambda link: link["index"] != selected)
    channel = next((link for link in plain if fl_request("get_channel", channel=link["index"], fields=["info"])["type"]
                    != "AutoClip"), None)
    if channel is None:
        raise FLStudioError(f"FL's browser loads effects through a channel on the mixer track; {index} has none, and "
                            "no channel can be routed there for the moment (instrument tracks would take the effect "
                            "along): add a channel that isn't one.")
    fl_request("set_channel", channel=channel["index"], mixer_track=index)
    warnings.append(f"No channel was on mixer track {index}, so {channel['name']} was routed there for the "
                    "moment (FL's browser loads onto the selected channel's track): 3 undo steps.")
    return channel["index"], channel["mixer_track"]

@contextlib.contextmanager
def channel_decides(channel, file):
    """FL 2026's browser loads an effect onto the mixer track of the channel whose window had the focus last,
    if any is open, not the selected channel's: then this channel's window is shown meanwhile (FL in front,
    the browser at the file, as before)."""
    shown = plugin_window_titles()
    if fl_request("api_version") < FL_2026_API or not shown:
        yield
        return
    fl_request("channel_window", channel=channel, show=True)
    opened = len(wait_for(plugin_window_titles, lambda now: len(now) > len(shown), 0.5, every=0.05)) > len(shown)
    try:
        fl_request("select", focus="browser")
        time.sleep(0.2)
        if browser()["items"][0][0].lower() != file.lower():
            raise FLStudioError("FL Studio's browser moved off the plugin, so nothing was loaded. Try again.")
        yield
    finally:
        if opened:
            fl_request("channel_window", channel=channel, show=False)

def replace_effect(index, slot, same, warnings):
    """Load the browser's selected effect over a mixer slot's (FL in front, the browser at the
    file); False if nothing changed. same: the slot already holds that plugin."""
    state = lambda: (fl_request("undo_state", timeout=LOADING_TIMEOUT)["hint"],
                     effect_names(index, LOADING_TIMEOUT).get(slot))
    before = state()
    # Enter once loaded nothing here, so it's pressed again when nothing changed. Not for the
    # same plugin: then only the undo history shows the load, and a full one may not
    for wait in (15.0,) if same else (5.0, 10.0):
        focus_effect(index, slot)
        fl_request("select", focus="browser")
        time.sleep(0.5)  # 0.3 s: Enter loaded nothing about 1 time in 8
        browser_enter()
        if wait_for(state, lambda s: s != before, wait) != before:
            return True
    if same:
        warnings.append("FL's undo history didn't change, so the replacement couldn't be confirmed.")
    return same

def restore_after_load(previous, channel, route_back):
    """Put back what add_effect changed: the channel's route, the mixer track selection and the
    channel selection (only if it changed). Each on its own, so one failing doesn't skip the
    others; returns their problems."""
    steps = []
    if route_back is not None:
        steps.append(lambda: fl_request("set_channel", channel=channel, mixer_track=route_back))
    steps.append(lambda: fl_request("select", mixer_track=previous["mixer_track"]))
    if channel is not None and channel != previous["channel"]:
        steps.append(lambda: fl_request("select", channel=previous["channel"]))
    problems = []
    for step in steps:
        try:
            step()
        except FLStudioError as error:
            problems.append(f"Couldn't put back the selection or routing: {error}")
    return problems

def activate_effect(index, slot):
    """Focus a mixer effect's window through the API (opened if closed; FL must be in front);
    request active_effect's reply. FL's main window comes first: while a detached window (the
    mixer) has focus, FL doesn't focus an effect window that is already open."""
    focus_window(fl_main_window()[0])
    return fl_request("active_effect", track=index, slot=slot)

def focus_effect(index, slot, consequence="nothing was replaced"):
    """Make a mixer effect the active one (its window focused, opened if closed): FL's browser
    loads into its slot. consequence: the error's end if its window doesn't get focus."""
    effect = activate_effect(index, slot)
    time.sleep(0.3)
    if effect["active"] != [index, slot] or not fl_request("active_effect")["focused"].startswith(effect["name"]):
        raise FLStudioError(f"Couldn't focus the effect in mixer track {index}'s slot {slot}, so {consequence}.")

def add_effect(plugin: str, track: str, slot: int | None = None):
    """
    Add an effect from FL's plugin database to a mixer track's next free slot, or replace the
    effect in slot (from 0). plugin: name or its start, e.g. "fruity filter". track: as
    get_mixer_track. Returns the slot. FL's browser is walked to the plugin in the background
    (folders passed are closed); FL then comes to the front for about a second to load it
    (longer if it must reread its browser for a new plugin), first closing every open mixer
    effect window (about half a second each).
    Adding selects a channel on that mixer track for a moment; with none there, one that isn't an
    instrument track is routed there and back (3 undo steps).
    """
    parts, _ = find_preset(plugin, "Effects")
    if not plugin_database_dirs()[0].joinpath(*parts).exists():
        # The user's plugin database is also their favorites menu, so nothing is copied into it
        raise ValueError(f"{parts[-1][:-4]} isn't in your plugin database, the only one FL's browser "
                         "shows: find it with FL's plugin manager (scan) or favorite it first.")
    data = fl_request("get_mixer_track", track=track)
    index, used = data["index"], {e["slot"]: e["plugin"] for e in data["effects"]}
    if slot is not None and slot not in used:
        raise ValueError(f"Mixer track {index} has no effect in slot {slot}; leave slot out to add one.")
    if slot is None and len(used) >= data["slots"]:
        raise ValueError(f"Mixer track {index} has no free effect slot.")
    name, path = parts[-1][:-4], ("Plugin database",) + parts
    warnings, problems = [], []
    # Loading (ui.enter) acts only while FL is the active app: refuse before any change
    require("focus")
    previous = fl_request("select", mixer_track=index)
    channel = route_back = None
    try:
        # The walk comes before the routing below, so a refusal leaves no undo steps
        with fl_in_front(warnings):
            fl_request("select", focus="browser")
            time.sleep(0.2)
            try:
                walk_browser(path)
            except FLStudioError:
                # FL's browser keeps its folder list: reread it (no API) for files added since
                fl_request("select", focus="browser")
                time.sleep(0.2)
                browser_keys(VK_CONTROL, VK_R)
                time.sleep(1.5)
                walk_browser(path)
            close_effect_windows()
            fl_request("select", focus="browser")
            time.sleep(0.2)
            if browser()["items"][0][0].lower() != parts[-1].lower():
                walk_browser(path)  # closing a window moved the browser's selection
            if slot is None:
                # Routed only now, so a failed walk leaves no routing undo steps behind
                channel, route_back = channel_on_track(index, previous["channel"], warnings)
                fl_request("select", channel=channel)
                with channel_decides(channel, parts[-1]):
                    start = fl_request("undo_state")
                    browser_enter()
                    after = wait_for(lambda: effect_names(index, LOADING_TIMEOUT), lambda n: n != used, 15.0)
                new = [s for s in after if s not in used]
                if after == used and (steps := history_added(start)):
                    move_history(steps, undo=True)
                    raise FLStudioError(f"FL loaded {name} onto another mixer track; that was undone.")
                if after != used and not new:  # a window close_effect_windows didn't know was open
                    move_history(history_added(start) or 1, undo=True)
                    raise FLStudioError(f"FL replaced an effect with {name} instead of adding it; that was undone. "
                                        f"Close mixer track {index}'s effect windows and try again.")
            else:
                new = [slot] if replace_effect(index, slot, used[slot].lower() == name.lower(), warnings) else []
    finally:
        problems = restore_after_load(previous, channel, route_back)
    if not new:
        raise FLStudioError(f"FL Studio didn't load {name} within 15s." + "".join(f" {p}" for p in problems))
    return with_warnings(new[0], warnings + problems)

# No API moves or deletes an effect. In the mixer's list of the current track's slots, Shift+wheel over a
# slot swaps it with the one below or above, and a slot's arrow opens its menu. Its rows differ by plugin
# but end the same way above its first section header: Replace, Delete..., a separator, (FL 2026: Delete slot...,
# Insert slot..., a separator,) Patcherize, Patcherize all. Headers are bands of one color. Sizes: px at 100% scaling.
FX_ARROW_X = 10.4  # from the list's left
FX_HEADERS = 3  # at least, in every effect's menu
FX_BOXES = ("TMsgForm", "TNameEditForm")

def slot_effects(index):
    """What each effect slot of a mixer track holds: (plugin, its name, whether it's on), or None"""
    data = fl_request("get_mixer_track", track=index)
    held = {e["slot"]: (e["plugin"], e.get("name"), e["on"]) for e in data["effects"]}
    return [held.get(slot) for slot in range(data["slots"])]

@contextlib.contextmanager
def slot_list(index, count, warnings):
    """FL in front, showing mixer track index's effect slots (count of them); yields spot(slot, arrow=False): (x, y) on
    the slot, or on its menu's arrow. The mixer is put back afterwards."""
    previous = fl_request("select")["mixer_track"]
    with Exits() as exits:
        exits.enter_context(fl_in_front(warnings))
        exits.enter_context(cursor_kept())
        exits.callback(warn_if_fails, warnings, f"Couldn't make mixer track {previous} the current one again",
                       fl_request, "select", mixer_track=previous)
        view = fl_request("mixer_view", src=index, dst=index)
        if not view["visible"]:
            exits.callback(warn_if_fails, warnings, "Couldn't hide the mixer again",
                           fl_request, "mixer_view", hide=True)
        form = mixer_form(view["src"])
        panels = [rect for _, cls, _, rect, visible in child_windows(form) if visible and cls == "TVectorPanel"]
        # The slot list is a panel over the lower one of the track's, as wide
        inner = [p for p in panels for q in panels if (p[0], p[2]) == (q[0], q[2]) and q[1] < p[1] and p[3] < q[3]]
        if len(inner) != 1:
            raise FLStudioError("Couldn't find the mixer's effect slots (its layout differs).")
        left, top, right, bottom = inner[0]
        clear, scale = exits.enter_context(uncovered(form, warnings)), window_scale(form)

        def spot(slot, arrow=False):
            # The slots fill the list (known for 10; if FL 2026 shows another count otherwise, its hint tells)
            x, middle = left + FX_ARROW_X * scale, lambda n: top + (bottom - top) * (n + 0.5) / count
            y = middle(slot)
            # Checked at the arrow: over a plugin's name the hint can be its latency
            named = lambda hint: re.search(rf"\bslot {slot + 1}\b", hint)
            def look():
                hint = hint_at(x, y, clear)
                if not named(hint):  # late in a mixer just shown; in FL 2026 an old one until the mouse was elsewhere
                    hover(x, middle((slot + 1) % count))
                return hint
            hint = wait_for(look, named, 1, every=0.05)
            if not named(hint):
                raise FLStudioError(f"Couldn't find effect slot {slot} in the mixer (FL's hint there: {hint!r}).")
            return (x if arrow else (left + right) // 2), y
        yield spot

def effect_in(track, slot):
    """(mixer track number, its slot_effects) after checking that slot holds an effect"""
    index = fl_request("get_mixer_track", track=track)["index"]
    effects = slot_effects(index)
    if not 0 <= slot < len(effects) or effects[slot] is None:
        raise ValueError(f"Mixer track {index} has no effect in slot {slot}; it has {effect_names(index) or 'none'}.")
    return index, effects

@contextlib.contextmanager
def undone_on_error(changed):
    """If what's inside fails, undo what it added to FL's history. changed() tells how many steps that is when
    the history can't."""
    start = fl_request("undo_state")
    try:
        yield
    except BaseException:
        with stop_later():
            added = history_added(start)
            steps = int(changed()) if added is None else added
            if steps:
                move_history(steps, undo=True)
        raise

def move_effect(track: str, slot: int, to: int):
    """
    Move an effect of a mixer track to another slot (from 0), with the mouse; those between move over by
    one, as in FL. track: as get_mixer_track. Returns the track's {slot: plugin}. One undo step per
    slot moved. The mixer comes to the front for about a second.
    """
    require("mouse", "focus")
    index, effects = effect_in(track, slot)
    if not 0 <= to < len(effects) or to == slot:
        raise ValueError(f"to: another slot, 0-{len(effects) - 1}.")
    warnings, step, stages = [], 1 if to > slot else -1, [list(effects)]  # stages: the slots after each move
    moves = lambda: next((n for n, stage in enumerate(stages) if stage == slot_effects(index)), 0)
    with undone_on_error(moves), slot_list(index, len(effects), warnings) as spot:
        for at in range(slot, to, step):
            effects[at], effects[at + step] = effects[at + step], effects[at]
            stages.append(list(effects))
            start = fl_request("undo_state")
            turn_wheel(*spot(at), -step, held=(VK_SHIFT,))
            # (two alike look the same after they've changed places: then only FL's history tells)
            moved = lambda: slot_effects(index) == effects and history_added(start) != 0
            if not wait_for(moved, bool, 1.5, every=0.05):
                raise FLStudioError(f"FL didn't move the effect from slot {at} to {at + step}; its moves were undone.")
    return with_warnings(effect_names(index), warnings)

def delete_row(rect, below):
    """The y of Delete's middle in the open menu of an effect slot, told by the headers and the separators below it.
    below: the parts (menu_px) between Delete and the first header"""
    left, top, _, bottom = rect
    # Left of the icons (a menu too tall for the screen goes on in a second column)
    runs = color_runs(screen_colors(left + round(3 * menu_scale()), range(top, bottom)))
    headers = [run for run in runs if abs(run[1] - run[0] - menu_px("h")) <= 2]
    if len(headers) >= FX_HEADERS and all(close_color(run[2], headers[0][2]) for run in headers):
        header = headers[0][0]
        lines = [header - menu_px(below[i + 1:]) - menu_px("s") / 2 for i, part in enumerate(below) if part == "s"]
        if all(any(run[1] - run[0] <= 3 and abs((run[0] + run[1]) / 2 - line) <= 2 for run in runs) for line in lines):
            return top + header - row_middle(below)
    raise FLStudioError("The effect's menu isn't as expected; nothing was chosen.")

def remove_effect(track: str, slot: int):
    """
    Delete the effect in a mixer track's slot (from 0), with the mouse (undo brings it back with its
    settings). track: as get_mixer_track. Returns the deleted plugin's name. The mixer comes to the
    front for about 2 s.
    """
    require("mouse", "focus")
    index, effects = effect_in(track, slot)
    warnings, before = [], list(effects)
    removed, effects[slot] = effects[slot], None
    with undone_on_error(lambda: slot_effects(index) != before), slot_list(index, len(effects), warnings) as spot:
        try:
            click(*spot(slot, arrow=True))
            menus = wait_for(popups, bool, 1.5, every=0.05)
            if not menus:
                raise FLStudioError("The effect's menu didn't open.")
            time.sleep(0.2)  # drawn
            rect = window_rect(menus[0])
            below = "srrsrr" if fl_request("api_version") >= FL_2026_API else "srr"
            click(rect[0] + MENU_ITEM_X * menu_scale(), delete_row(rect, below))
            try:
                if not wait_for(lambda: foreground_class() == "TMsgForm", bool, 1.5, every=0.05):
                    if box := open_box():
                        close_window(box)
                    raise FLStudioError("FL didn't ask to confirm deleting the effect.")
                press_keys(VK_RETURN)
            finally:
                menus_closed()
        finally:
            close_boxes(FX_BOXES)
        if not wait_for(lambda: slot_effects(index) == effects, bool, 2, every=0.05):
            raise FLStudioError(f"FL didn't delete just the effect in slot {slot}; what changed was undone.")
    return with_warnings(removed[1] or removed[0], warnings)

# Sidechain ducking the way a user does it in FL 2025: no API sets a route's sidechain flag
# (mixer.setRouteTo makes normal sends) or a Fruity Limiter's SIDECHAIN input (not one of its
# API parameters). With src the current mixer track, every other insert strip has a send switch
# just above the mixer's scroll bar, its hint "Enable send from <src> to <strip's track>"; its
# right-click menu: Route to this track, ... only, a separator, Sidechain to this track, ... only
# (FL's API keys work in it). The Limiter's COMP tab has the SIDECHAIN selector (hint "Sidechain
# input number"); its right-click menu lists "(none)", then the tracks that sidechain into the
# Limiter's track, one row each (FL's API keys don't work in it). Sizes: px at 100% scaling.
LIMITER = "Fruity Limiter"
MIXER_STRIP = 44.8  # an insert strip's width, about (FL rounds it: 44 px at 100%, 56 at 125%)
SEND_SWITCH_X = 0.53  # the send switch's middle across its strip, from the strip's left
SEND_ROW_UP = 30  # the send switches' middle above the top of the mixer's scroll bar
SEND_ROW_UP_NO_BAR = 41  # above the strips' bottom when every insert fits (no scroll bar)
SEND_ROW_SEARCH = (0, 4, -4, 8, -8, 12, -12, 16, -16)  # px tried around that
ROUTE_MENU = ("route", "route only", None, "sidechain", "sidechain only")  # None: a separator
ROUTE_MENU_WIDTH, ROUTE_MENU_SLACK = 167.2, 8
SIDECHAIN_HINTS = "Sidechain input number", "Sidechain input: "  # FL 2025's, FL 2026's (with the input's name)
LIMITER_TABS = 20  # the height of its LIMIT/COMP tabs at 100%
SIDECHAIN_SPOT = (258, 19)  # the selector's middle, left of and above its window's bottom right corner
SIDECHAIN_AREA = (360, 40)  # searched (from that corner) when it isn't at the spot
INPUT_MENU_EDGE = 3.2  # its menu's border above the first row and below the last (52 px for 2 rows at 125%)
SELECTOR_HALF = (16, 10)  # around the selector's middle: its look is compared before and after
DUCK_DEFAULTS = {"Comp threshold": "-24dB", "Comp ratio": "4:1", "Comp attack time": "1ms",
                 "Comp release time": "150ms"}  # for a Limiter the tool adds

@stop_later()
def escape_menu():
    """Close an FL popup menu that FL's API can't close (Esc), then any other (close_boxes)"""
    if popups() and fl_is_in_front():
        press_keys(VK_ESCAPE)
        menus_closed()
    close_boxes()

def mixer_form(name):
    """The mixer's window, once its title names the current track"""
    want = f"Mixer - {name}"
    found = wait_for(lambda: [hwnd for hwnd, title in fl_forms("TFXForm") if title == want], bool, 1.5)
    if not found:
        titles = [title for _, title in fl_forms("TFXForm")]
        raise FLStudioError(f"The mixer didn't show {name} as its current track (mixer windows: {titles}).")
    return found[0]

def send_switch(form, clear, view, dst):
    """(x, y) of the send switch from view["src"] on mixer track dst's strip (view: mixer_view's
    reply). Strips are found by their switches' hints; a name shared by other tracks is told
    apart by the strips beside it."""
    scale = window_scale(form)
    shown = [(cls, rect) for _, cls, _, rect, visible in child_windows(form) if visible]
    panels = [rect for cls, rect in shown if cls == "TVectorPanel"]
    within = lambda a, b: a != b and a[0] >= b[0] and a[1] >= b[1] and a[2] <= b[2] and a[3] <= b[3]
    panels = [a for a in panels if not any(within(a, b) or within(b, a) for b in panels)]  # not the effects' (nested)
    if not panels:
        raise FLStudioError("Couldn't find the mixer's insert strips (its layout differs).")
    bars_of = lambda panel: [rect for cls, rect in shown if cls == "TQuickScrollBoxScroller"
                             and rect[0] < panel[2] and rect[2] > panel[0] and panel[1] < rect[1] <= panel[3]]
    inserts = max(panels, key=lambda panel: (bool(bars_of(panel)), panel[2] - panel[0]))
    (left, top, right, bottom), bars = inserts, bars_of(inserts)
    pitch, marker, seen = MIXER_STRIP * scale, f" send from {view['src']} to ", []

    def target(x, y):
        """The track named by the send switch's hint at (x, y), else None"""
        hint = hint_at(x, y, clear)
        seen.append(hint)
        return hint.split(marker, 1)[1] if marker in hint else None
    row = min(bar[1] for bar in bars) - SEND_ROW_UP * scale if bars else bottom - SEND_ROW_UP_NO_BAR * scale
    xs = [x for x in (left + (k + SEND_SWITCH_X) * pitch for k in range(3)) if x < right]
    spot = next(((x, row + dy * scale) for dy in SEND_ROW_SEARCH for x in xs
                 if target(x, row + dy * scale) is not None), None)
    if spot is None:
        raise FLStudioError(f"Couldn't find the mixer's send switches (hints there: {list(dict.fromkeys(seen))[:8]}).")
    x, y = spot

    def switch_middle(x):
        """The middle of the switch at x, from its edges"""
        name, step, ends = target(x, y), 3 * scale, []
        for sign in (-1, 1):
            end = x
            while abs(end + sign * step - x) < pitch / 2 and target(end + sign * step, y) == name:
                end += sign * step
            ends.append(end)
        return sum(ends) / 2
    middle = switch_middle(x)
    strips, k, measure = {}, -int((middle - left) // pitch), 4
    while middle + k * pitch < right:
        x = middle + k * pitch
        strips[k] = target(x, y)
        if strips[k] and k >= measure:  # the strips' real width, before the difference adds up
            pitch, measure = (switch_middle(x) - middle) / k, 4 * k
        k += 1
    found = [k for k, name in strips.items() if name == view["dst"]]
    if found and (len(found) > 1 or view["shared"] > 1):
        # A shared name (the strip seen may be another track's): a strip beside it must name one of
        # dst's neighbours, and neither may name another track
        sides = [(side, want) for side, want in ((-1, view["left"]), (1, view["right"])) if want is not None]
        found = [k for k in found if all(strips.get(k + side) in (None, want) for side, want in sides)
                 and any(strips.get(k + side) == want for side, want in sides)]
        if len(found) != 1:
            raise FLStudioError(f"Several mixer tracks are named {view['dst']!r} and the strips beside them don't "
                                f"tell which strip is mixer track {dst}: rename one and try again.")
    if not found:
        raise FLStudioError(f"Couldn't find {view['dst']}'s strip in the mixer (strips seen: "
                            f"{[name for name in strips.values() if name]}).")
    x = middle + found[0] * pitch
    if target(x, y) != view["dst"]:
        raise FLStudioError(f"{view['dst']}'s send switch moved in the mixer while it was read.")
    if "Cannot send" in seen[-1]:
        raise FLStudioError(f"FL can't send {view['src']} to {view['dst']}; nothing changed.")
    return x, y

def feeds(d, s):
    """Whether mixer track d's sends reach s, directly or through others (FL won't send s back
    into d then: a feedback loop)"""
    seen, todo = {s}, [s]
    while todo:
        senders = {t for t, _ in fl_request("sends_into", track=todo.pop())} - seen
        if d in senders:
            return True
        seen |= senders
        todo += senders
    return False

def pick_sidechain_route(x, y, done):
    """Right-click a send switch and choose Sidechain to this track, checked by the menu's size
    and its highlighted row before Enter; on a problem the menu is closed and it raises. done:
    sidechain's undo bookkeeping."""
    click(x, y, "right")
    try:
        menus = wait_for(popups, lambda p: len(p) == 1, 1.5)
        if len(menus) != 1:
            raise FLStudioError("The send switch's menu didn't open; nothing changed.")
        time.sleep(0.1)  # drawn
        rect = window_rect(menus[0])
        size, scale = (rect[2] - rect[0], rect[3] - rect[1]), menu_scale()
        expected = ROUTE_MENU_WIDTH * scale, menu_px(item_parts(ROUTE_MENU))
        if any(abs(got - want) > ROUTE_MENU_SLACK * scale for got, want in zip(size, expected)):
            raise FLStudioError(f"The send switch's menu isn't the expected one ({size[0]}x{size[1]} px); "
                                "nothing changed.")
        for _ in range(len(ROUTE_MENU) + 1):
            if menu_item(rect, ROUTE_MENU)[1] == "sidechain":
                break
            menu_keys(["down"])
            time.sleep(0.1)
        else:
            raise FLStudioError("Couldn't see the send switch's menu highlight Sidechain to this track; "
                                "nothing changed.")
        done["sure"] = False
        menu_keys(["enter"])
    except BaseException:
        close_boxes()
        raise
    if not menus_closed():
        close_boxes()

def route_sidechain(s, d, routes, exits, warnings, done):
    """Add FL's sidechain route from mixer track s to d with the mixer's send switch (FL in front;
    routes: the tracks s sent to before, which must stay; exits: the caller's ExitStack, which puts
    the mixer back; done: sidechain's undo bookkeeping). Returns whether FL's API shows the route
    (else only FL's undo history does)."""
    view = fl_request("mixer_view", src=s, dst=d)
    if not view["visible"]:
        exits.callback(warn_if_fails, warnings, "Couldn't hide the mixer again", fl_request, "mixer_view", hide=True)
    form = mixer_form(view["src"])
    time.sleep(0.4)  # FL glides to dst's strip (about 0.25 s)
    with uncovered(form, warnings) as clear:
        x, y = send_switch(form, clear, view, d)
        start = fl_request("undo_state")
        pick_sidechain_route(x, y, done)
    route = f"the sidechain route from {view['src']} to {view['dst']}"
    shown = s in wait_for(lambda: [t for t, _ in fl_request("sends_into", track=d)], lambda t: s in t, 1.0)
    if not shown:  # FL's API may not count a sidechain-only send
        made = history_added(start)
        if not made:  # (None: the history can't tell)
            raise FLStudioError(f"FL didn't add {route}." if made == 0 else f"Couldn't confirm FL added {route}.")
    own_steps(done, 1, route=True)
    lost = set(routes) - {r["track"] for r in fl_request("get_mixer_track", track=s)["sends_to"]}
    if lost:  # the menu's "... only" item
        raise FLStudioError(f"Adding {route} removed {view['src']}'s other routes (to mixer track(s) "
                            f"{', '.join(map(str, sorted(lost)))}).")
    return shown

class Exits(contextlib.ExitStack):
    """An ExitStack that the user's Esc doesn't cut short (stop_later)"""
    def __exit__(self, *exc):
        with stop_later():
            return super().__exit__(*exc)

def warn_if_fails(warnings, message, call, *args, **kwargs):
    """call(*args, **kwargs); its FLStudioError becomes a warning (for putting things back)"""
    try:
        call(*args, **kwargs)
    except FLStudioError as error:
        warnings.append(f"{message}: {error}")

def input_row(listed, s, sources, names, given, new_route):
    """The row of the Limiter's SIDECHAIN menu to pick (0 = (none)): given (input), else src's
    place among the tracks sending into the Limiter's track when the menu lists them all, or the
    only row when src is surely the only sidechain (new_route: src's route was just added)"""
    if listed < 1:
        raise FLStudioError(f"The Limiter lists no sidechain input: FL doesn't count {names[s]}'s send as a "
                            "sidechain.")
    if given is not None:
        if given > listed:
            raise ValueError(f"The Limiter lists {listed} sidechain input(s): input {given} isn't one.")
        return given
    if s in sources and listed == len(sources):
        return sources.index(s) + 1
    if s in sources and listed == 1 and new_route:
        return 1
    raise ValueError(f"The Limiter lists {listed} sidechain inputs, so it can't tell which is {names[s]} (tracks "
                     f"sending into its track: {', '.join(names[t] for t in sources)}): give input (1 = the "
                     "first it lists).")

def caption_forms(caption):
    """FL's open plugin windows with this caption"""
    return [hwnd for hwnd, title in fl_forms("TPluginForm") if title == caption]

def limiter_window(d, slot, caption, windows_at_start, exits, warnings):
    """The Limiter's window, opened (and focused) through the API; closed again on exit if the call
    opened it. windows_at_start: the windows with its caption when the call started (before
    add_effect). Another plugin's window can have that caption (an effect of the same name on a
    mixer track of the same name, or an instrument's), so the Limiter's is the one that appears:
    add_effect's, or the one the API opens after closing the Limiter's own if a window with its
    caption is open."""
    before = caption_forms(caption)
    fresh = [hwnd for hwnd in before if hwnd not in windows_at_start]
    if len(fresh) == 1:
        form, after = fresh[0], before
        active = activate_effect(d, slot)["active"]
    else:
        if before and not close_effect_window(d, slot, caption, "its window couldn't be told from another "
                                                                "window with its name"):
            raise FLStudioError("Couldn't close the Limiter's window to tell it from another window with its name.")
        before = caption_forms(caption)
        active = activate_effect(d, slot)["active"]
        after = wait_for(lambda: caption_forms(caption), lambda found: len(found) > len(before), 2.0)
        new = [hwnd for hwnd in after if hwnd not in before]
        form = new[0] if len(new) == 1 else None
    if len(after) > len(windows_at_start):
        exits.callback(close_limiter, d, slot, caption, warnings)
    if active != [d, slot] or form is None:
        raise FLStudioError(f"Couldn't open the window of the Limiter in mixer track {d}'s slot {slot}.")
    time.sleep(0.2)  # drawn
    return form

def close_limiter(d, slot, caption, warnings):
    try:
        if not close_effect_window(d, slot, caption, "its window stays open"):
            warnings.append("Couldn't close the Limiter's window again.")
    except FLStudioError as error:
        warnings.append(f"Couldn't close the Limiter's window again: {error}")

def sidechain_selector(form, clear):
    """(x, y, scale) of the Limiter's SIDECHAIN selector (by its hint), its COMP tab shown first; scale: what FL draws
    the Limiter at, told by its tabs (the menus' can differ)"""
    tabs = [rect for _, cls, _, rect, visible in child_windows(form) if cls == "TQuickTabSelector" and visible]
    if len(tabs) != 1:
        raise FLStudioError("Couldn't find the Limiter's LIMIT/COMP tabs.")
    left, top, right, bottom = tabs[0]
    scale = drawn_scale(bottom - top, LIMITER_TABS)
    x, y = left + (right - left) * 3 // 4, (top + bottom) // 2  # COMP: the right half
    clear(x, y)
    click(x, y)
    time.sleep(0.2)
    _, _, right, bottom = window_rect(form)
    spot = SIDECHAIN_SPOT
    area = [(dx, dy) for dy in range(8, SIDECHAIN_AREA[1] + 1, 8) for dx in range(8, SIDECHAIN_AREA[0] + 1, 12)]
    spots = sorted(area, key=lambda p: abs(p[0] - spot[0]) + abs(p[1] - spot[1]))  # nearest first
    seen = []
    for dx, dy in [spot] + spots:
        x, y = right - dx * scale, bottom - dy * scale
        hint = hint_at(x, y, clear)
        if hint.startswith(SIDECHAIN_HINTS):
            return x, y, scale
        seen.append(hint)
    raise FLStudioError(f"Couldn't find the Limiter's SIDECHAIN selector (hints: {list(dict.fromkeys(seen))[:8]}).")

def pick_input(clear, x, y, scale, row_for, done):
    """Right-click the SIDECHAIN selector (sidechain_selector's reply) and click its menu's row row_for(inputs
    listed) (0 = (none)); returns whether the selector's look changed. done: sidechain's undo bookkeeping."""
    half_x, half_y = SELECTOR_HALF[0] * scale, SELECTOR_HALF[1] * scale

    def look():
        hint_at(x, y, clear)  # the mouse on it both times (hovering may change its look)
        color = screen_grab(x - half_x, y - half_y, x + half_x, y + half_y)
        return [color(px, py) for px in range(int(x - half_x), int(x + half_x), 2)
                for py in range(int(y - half_y), int(y + half_y), 2)]
    before = look()
    click(x, y, "right")
    try:
        menus = wait_for(popups, lambda p: len(p) == 1, 1.5)
        if len(menus) != 1:
            raise FLStudioError("The Limiter's SIDECHAIN menu didn't open.")
        time.sleep(0.1)  # drawn
        left, top, right, bottom = window_rect(menus[0])
        edge, row = INPUT_MENU_EDGE * menu_scale(), menu_px("r")
        inside = bottom - top - 2 * edge
        rows = round(inside / row)
        if rows < 1 or abs(inside - rows * row) > rows + 1:
            raise FLStudioError(f"Couldn't read the Limiter's SIDECHAIN menu ({right - left}x{bottom - top} px: "
                                "its rows differ).")
        pick = row_for(rows - 1)
        done["sure"] = False  # (FL's undo steps for the input aren't known)
        click((left + right) // 2, top + edge + (pick + 0.5) * row)
        if not menus_closed():
            raise FLStudioError("The Limiter's SIDECHAIN menu didn't close.")
    except BaseException:
        escape_menu()
        raise
    changed = lambda after: sum(sum(abs(a - b) for a, b in zip(p, q)) > 40 for p, q in zip(before, after)) >= 3
    return changed(wait_for(look, changed, 1.0))

def comp_values(given, track, slot, added):
    """{param: 0-1 value} for the Limiter's compressor params given (an added one's defaults
    first), looked up before anything changes, so a text it can't show fails first"""
    args, values = plugin_args("", str(track), slot), {}
    for param, value in given.items():
        default = added and value is None and DUCK_DEFAULTS.get(param)
        if value is None and not default:
            continue
        try:
            values[param] = resolve_values([default if value is None else value], param, args)[0]
        except ValueError:
            if param != "Comp ratio" or not default:
                raise
            values[param] = resolve_values(["1:4"], param, args)[0]  # if FL writes ratios 1:x
    return values

def set_comp(values, track, slot, warnings):
    """Set the Limiter's params to comp_values' values; {param: text FL shows}"""
    comp = {}
    for param, value in values.items():
        shown = set_plugin_param(param, value, track=str(track), slot=slot)
        if isinstance(shown, dict):
            warnings += shown["warnings"]
            shown = shown["result"]
        comp[param] = shown
    return comp

UNCOUNTED = "FL's undo history can't be counted (full, or something was undone before)"
UNCOUNTED_STEPS = 10  # undone at most beyond sidechain's own steps: comp_values' text lookups add some

def own_steps(done, steps, **made):
    """Note the undo steps sidechain just made (made: what they did). They dropped anything undone
    before, so from here on FL's history can be counted if that was why it couldn't."""
    done.update(made, steps=done["steps"] + steps, sure=True)
    if done["start"]["position"]:
        done.update(start=fl_request("undo_state"), before=done["steps"])

def undo_own(done, s, d):
    """After an error, undo what sidechain added: counted from FL's history, else its own steps
    when it knows them all, and on until the API shows the mixer as it was (redone if it never
    does). done: start (undo_state when counting started), before (its steps up to then), steps,
    sure (whether steps is all of them), route, added (slot) and channels (dst's) once made.
    FLStudioError if it couldn't."""
    made = history_added(done["start"])
    if made is not None:
        if done["before"] + made:
            move_history(done["before"] + made, undo=True)
        return
    if done["start"]["position"] and fl_request("undo_state") == done["start"]:
        return  # nothing was added: that would have moved the position to 0
    if not done["sure"]:
        raise FLStudioError(f"{UNCOUNTED}: nothing undone. Check the mixer and undo the changes yourself.")
    if not done["steps"]:
        return

    def left():
        """Whether some of sidechain's changes are still there"""
        return (done.get("route") and s in [t for t, _ in fl_request("sends_into", track=d)]
                or done.get("added") is not None and (
                    any(e["slot"] == done["added"] for e in fl_request("get_mixer_track", track=d)["effects"])
                    or fl_request("channels_on", track=d) != done["channels"]))
    undone = done["steps"]
    move_history(undone, undo=True)
    while left() and undone < done["steps"] + UNCOUNTED_STEPS:
        move_history(1, undo=True)
        undone += 1
    if left():
        move_history(undone, undo=False)
        raise FLStudioError(f"{UNCOUNTED}, and undoing {undone} step(s) didn't remove the changes, so they "
                            "were redone: undo them yourself.")

def sidechain(src: str, dst: str, slot: int | None = None, thr: str | None = None, ratio: str | None = None,
              att: str | None = None, rel: str | None = None, knee: str | None = None, input: int | None = None):
    """
    Duck mixer track dst from src (e.g. pads from the kick): FL's "Sidechain to this track" route
    from src to dst (src's other routes stay; skipped if src already sends to dst), then dst's
    Fruity Limiter takes src as its sidechain input, with its compressor set.
    src, dst: as get_mixer_track (inserts; not Master). slot: the Limiter's slot (from 0); default dst's
    first Fruity Limiter, else one is added (add_effect) with thr -24dB, ratio 4:1, att 1ms, rel
    150ms unless given. thr, ratio, att, rel, knee: comp threshold, ratio, attack, release, knee as
    FL shows them ("-24dB", "4:1", "1ms", "150ms", "50%") or 0-1; an existing Limiter keeps what
    isn't given. input: the Limiter's sidechain input (1 = the first source it lists), needed only
    when it can't tell src's.
    Uses the mouse; FL comes to the front for some seconds; the mixer, the current mixer track and
    the Limiter's window are put back. Undo steps: the route (if new), an added Limiter's (as
    add_effect), FL's for the input and params. On an error its changes are undone.
    Returns {"slot", "added": true if added, "comp": {param: text FL shows}}.
    """
    require("mouse", "focus")
    source, target = fl_request("get_mixer_track", track=src), fl_request("get_mixer_track", track=dst)
    s, d = source["index"], target["index"]
    if s == d:
        raise ValueError("src and dst are the same mixer track.")
    if s == 0:
        raise ValueError("Master can't be a sidechain source.")
    if d == 0:
        raise ValueError("Master can't be ducked by this tool: pick an insert as dst.")
    if input is not None and input < 1:
        raise ValueError("input starts at 1 (the first source the Limiter lists).")
    effects = {e["slot"]: e for e in target["effects"]}
    if slot is not None and effects.get(slot, {}).get("plugin") != LIMITER:
        held = effects[slot]["plugin"] if slot in effects else "nothing"
        raise ValueError(f"Slot {slot} of mixer track {d} holds {held}, not a {LIMITER}.")
    if slot is None:
        slot = next((k for k in sorted(effects) if effects[k]["plugin"] == LIMITER), None)
    added = slot is None
    caption = fl_request("effect_caption", track=d, **({"name": LIMITER} if added else {"slot": slot}))
    windows_at_start = caption_forms(caption)  # (before add_effect, which opens the window)
    given = {"Comp threshold": thr, "Comp ratio": ratio, "Comp attack time": att, "Comp release time": rel,
             "Comp knee": knee}
    names = {s: source["name"], d: target["name"]}
    routes = [route["track"] for route in source["sends_to"]]
    new_route = d not in routes
    if new_route and feeds(d, s):
        raise ValueError(f"{names[d]} already sends into {names[s]} (maybe through other tracks), so FL can't send "
                         f"{names[s]} to it: a feedback loop.")
    warnings, done = [], {"start": fl_request("undo_state"), "before": 0, "steps": 0, "sure": True}  # (undo_own)
    previous = fl_request("select")["mixer_track"]
    try:
        if added:
            channels = fl_request("channels_on", track=d)
            done["sure"] = False
            slot = add_effect(LIMITER, str(d))
            if isinstance(slot, dict):
                warnings += slot["warnings"]
                slot = slot["result"]
            own_steps(done, 1 if channels else 3, added=slot, channels=channels)  # as add_effect's
        values = comp_values(given, d, slot, added)
        with Exits() as exits:
            exits.enter_context(fl_in_front(warnings))
            exits.enter_context(cursor_kept())
            exits.callback(warn_if_fails, warnings, f"Couldn't make mixer track {previous} the current one again",
                           fl_request, "select", mixer_track=previous)
            shown = route_sidechain(s, d, routes, exits, warnings, done) if new_route else True
            if not shown and input is None:
                raise FLStudioError(f"FL's API doesn't show the sidechain route from {names[s]} to {names[d]}, so the "
                                    "Limiter's input for it isn't known: give input (1 = the first source it lists).")
            into = fl_request("sends_into", track=d)
            names.update(dict(into))
            sources = [t for t, _ in into]
            form = limiter_window(d, slot, caption, windows_at_start, exits, warnings)
            with in_view(form), uncovered(form, warnings) as clear:
                selector = sidechain_selector(form, clear)
                row_for = lambda listed: input_row(listed, s, sources, names, input, new_route)
                changed = pick_input(clear, *selector, row_for, done)
            if not changed:
                if new_route:  # the input couldn't have been src before
                    raise FLStudioError("The Limiter's SIDECHAIN input didn't change.")
                warnings.append("The Limiter's SIDECHAIN display didn't change: it may have had that input already.")
        comp = set_comp(values, d, slot, warnings)
    except BaseException as error:
        notes, undo_failed = [], False
        try:
            undo_own(done, s, d)
        except FLStudioError as undo_error:
            notes.append(f"Then couldn't undo its changes: {undo_error}")
            undo_failed = True
        if warnings:  # (from putting things back)
            notes.append(f"Also: {'; '.join(warnings)}")
        if not notes or not (undo_failed or isinstance(error, (ValueError, FLStudioError))):
            raise
        kind = ValueError if isinstance(error, ValueError) and not undo_failed else FLStudioError
        raise kind(" ".join([str(error)] + notes)) from error
    result = {"slot": slot}
    if added:
        result["added"] = True
    if comp:
        result["comp"] = comp
    return with_warnings(result, warnings)

# No API makes instrument tracks. A channel button's menu (right-click) ends its left column
# with "Assign to new instrument track", or "Unassign from instrument track" once linked; its
# right column starts with Cut, so Home, Right, Up reaches it whatever the channel type.
# FL's hint over a channel button is the channel's name. Linking names the first free
# playlist track and a free mixer track after the channel; unlinking gives both their
# default names back (routing stays). Each is one undo entry.
# A chosen playlist track: its name's menu, Track mode > Instrument track > Use existing
# channel, lists the channels that aren't instrument tracks yet, in order. FL first asks to
# reroute a channel that isn't alone on a mixer track, and its own pick (like Ctrl+L) only
# sees channels the channel rack's filter group shows, so the tool routes it through the API
# first. FL may rename the channel after its plugin ("DirectWave Player"); the tool renames it
# back. Undo leaves the mixer track named after the channel.
INSTRUMENT_ACTIONS = {"": "assign", "a": "assign", "assign": "assign", "s": "separate", "sep": "separate",
                      "separate": "separate", "u": "separate", "unassign": "separate"}
CHANNEL_BUTTON_X = 120  # in the channel buttons, right of the rows' left edge (100%): near their left end, as
# their width is the user's (the rack's splitter)
VK_I, VK_T, VK_U = 0x49, 0x54, 0x55

def linked(link):
    """Whether an instrument_link reply has an instrument track's clues: a mixer track and
    playlist tracks named like the channel (a plain track and an insert may merely share its
    name: Ctrl+L names the insert after the channel; see linked_track)"""
    return link["mixer_track"] > 0 and link["mixer_name"] == link["name"] and bool(link["playlist_tracks"])

def track_mode(track, warnings=None):
    """A playlist track's mode from FL's hint over its name: "instrument", "audio" or None (mouse)"""
    with PlaylistMouse(track, warnings=warnings) as view:
        try:
            view.token_y()
        finally:
            view.restore_name()
        return view.mode

def clue_key(link):
    return link["index"], link["name"], link["mixer_track"], link["mixer_name"], tuple(link["playlist_tracks"])

def linked_track(link, seen, warnings=None):
    """The playlist track a channel is linked to (its instrument or audio track), or None: of the
    tracks its clues name (linked), the one FL's hint calls an instrument or audio track (mouse;
    seen: {clue_key: answer}, kept across calls)"""
    if not linked(link):
        return None
    key = clue_key(link)
    if key not in seen:
        seen[key] = next((t for t in link["playlist_tracks"] if track_mode(t, warnings)), None)
    return seen[key]

def history_added(start):
    """Entries added to FL's undo history since an undo_state (or save_undo) reply, less those undone
    again; None if it can't tell: the history is full (its length stops growing at UNDO_CAP), or more was undone"""
    now = fl_request("undo_state")
    done = lambda state: history_length(state) - state["position"]
    added = done(now) - done(start)
    return added if added >= 0 and history_length(now) < UNDO_CAP else None

def restore_names(links, mixer_looks=()):
    """Give channels back the names they had, and mixer tracks (if given) their names and colors:
    FL may rename a channel after its plugin when linking it, linking gives the mixer track the
    channel's name and color, and undo puts none of these back. A linked channel's rename
    renames its tracks too. A mixer track's default name goes back as "" (FL's own default)."""
    for link, now in zip(links, fl_request("instrument_link")):
        if now["name"] != link["name"]:
            fl_request("set_channel", channel=link["index"], name=link["name"])
    for t, (look, now) in enumerate(zip(mixer_looks, fl_request("mixer_looks") if mixer_looks else ())):
        if now[0] != look[0]:
            fl_request("set_mixer_track", track=t, name="" if look[0] == f"Insert {t}" else look[0])
        if now[1] != look[1]:
            fl_request("set_mixer_track", track=t, color=look[1])

def restore_default_name(index, name):
    """Give a channel FL's default name back ("" does), unless that isn't the name it had"""
    if fl_request("set_channel", channel=index, name="")["name"] != name:
        fl_request("set_channel", channel=index, name=name)

def route_to_free_mixer_track(index):
    """Route a channel to the first free insert (request free_mixer_track); one undo step"""
    free = fl_request("free_mixer_track")
    if free is None:
        raise FLStudioError("No free mixer track (one with no channels, no effects, no sends into it and its "
                            "default name).")
    fl_request("set_channel", channel=index, mixer_track=free)
    return free

def link_on_track(before, track, links, seen, warnings=None):
    """Make a playlist track the channel's instrument track from its menu (mouse): Track mode >
    Instrument track > Use existing channel. Returns (playlist track, undo steps: 2 when the
    channel was first routed to a free mixer track). links: every channel's instrument_link
    reply; seen: linked_track's answers. On an error its own changes are undone."""
    unlinked = [link["index"] for link in links if linked_track(link, seen, warnings) is None]
    start = fl_request("undo_state")
    routed = pressed = False
    try:
        with PlaylistMouse(track, warnings=warnings) as view:
            try:
                top, bottom = view.row()
                if view.mode:
                    raise ValueError(f"Playlist track {view.track} is already an {view.mode} track: separate it "
                                     "first or pick another track.")
                if (not before["mixer_track"]
                        or fl_request("channels_on", track=before["mixer_track"]) != [before["index"]]):
                    route_to_free_mixer_track(before["index"])
                    routed = True
                click(view.names_x, (top + bottom) // 2, "right")
                if len(wait_for(popups, lambda p: len(p) == 1, 1.5)) != 1:
                    raise FLStudioError(f"Playlist track {view.track}'s menu didn't open.")
                for depth, key in enumerate((VK_T, VK_I, VK_U), 2):
                    press_keys(key)
                    menus = wait_for(popups, lambda p, depth=depth: len(p) == depth, 1.5)
                    if len(menus) != depth:
                        raise FLStudioError("Couldn't open Track mode > Instrument track > Use existing channel in "
                                            f"playlist track {view.track}'s menu.")
                _, menu_top, _, menu_bottom = window_rect(menus[0])  # the newest menu is in front
                listed = round((menu_bottom - menu_top - menu_px("bb")) / menu_px("r"))
                if listed != len(unlinked):  # FL 2026 leaves the audio and automation clips' channels out
                    clips = fl_request("clip_channels")
                    unlinked = [index for index in unlinked if index not in clips]
                if listed != len(unlinked):
                    raise FLStudioError(f"FL lists {listed} channels to link, expected {len(unlinked)}.")
                if before["index"] not in unlinked:
                    raise FLStudioError(f"FL doesn't offer {before['name']}, a clip's channel.")
                menu_keys(["down"] * (unlinked.index(before["index"]) + 1))
                pressed = True
                press_keys(VK_RETURN)
                menus_closed()
                if wait_for(lambda: fl_top_window("TMsgForm"), bool, 0.5):
                    press_keys(VK_ESCAPE)
                    wait_for(lambda: fl_top_window("TMsgForm"), lambda box: not box, 1.5)
                    raise FLStudioError("FL asked to reroute the channel (cancelled).")
            except BaseException:
                close_boxes()
                raise
        after = wait_for(lambda: fl_request("instrument_link", channel=before["index"]),
                         lambda a: view.track in a["playlist_tracks"], 2.0)
        if view.track in after["playlist_tracks"]:
            return view.track, 1 + routed
        other = any(linked(a) != linked(b) for a, b in zip(links, fl_request("instrument_link")))
        raise FLStudioError(f"FL didn't link {before['name']} to playlist track {view.track}"
                            f"{' (it linked another channel: undone)' if other else ''}.")
    except BaseException as error:
        # Undo what it added: counted from FL's history; when that can't tell (full), the routing
        # plus a link if any channel's clues changed after Enter
        try:
            made = history_added(start)
            if made is None:
                made = routed + (pressed and any(linked(a) != linked(b)
                                                 for a, b in zip(links, fl_request("instrument_link"))))
            if made:
                move_history(made, undo=True)
        except FLStudioError as undo_error:
            raise FLStudioError(f"{error} Then couldn't undo its changes: {undo_error}") from error
        raise

def channel_rack_rows():
    """(the channel rack window, its rows' rect), showing it first (it may be detached or docked)"""
    def find():
        racks = fl_forms("TStepSeqForm")
        return racks[0][0] if racks else None
    rack = wait_for(find, bool, 1.5)
    if not rack:
        raise FLStudioError("FL Studio's channel rack didn't show.")
    panels = [rect for _, cls, _, rect, visible in child_windows(rack)
              if cls == "TVectorPanel" and visible and rect[2] - rect[0] > 100]
    if not panels:
        raise FLStudioError("Couldn't find the channel rack's rows (FL Studio's layout differs from what's expected).")
    return rack, max(panels, key=lambda rect: rect[3] - rect[1])

def channel_button(name, hint, rows, scale):
    """(x, y) on the channel button FL's hint names: scan down the button column, then the
    middle between the row's edges"""
    left, top, _, bottom = rows
    x = left + CHANNEL_BUTTON_X * scale
    y = top + 2
    while y < bottom and hint(x, y) != name:
        y += 8
    if y >= bottom:
        raise FLStudioError(f"Couldn't find {name!r}'s button in the channel rack (a filter group may hide it: "
                            "show All, or give a playlist track to assign).")

    def edge(inside, outside):
        while abs(inside - outside) > 1:
            middle = (inside + outside) // 2
            inside, outside = (middle, outside) if hint(x, middle) == name else (inside, middle)
        return inside
    below = y
    while below + 8 < bottom and hint(x, below + 8) == name:
        below += 8
    return x, (edge(y, max(top, y - 8)) + edge(below, min(bottom, below + 8))) // 2

def instrument_track(channel: str | list[str], action: str = "", track: str | list[str] = ""):
    """
    Make channels instrument tracks (mouse: only while the user allows it): each linked to a
    playlist track and a mixer track, both named after it (names and colors then follow the
    channel).
    channel: name, its start or index, or a list. action: assign (a, default) or separate (s):
    "Unassign from instrument track", the tracks get their default names back, routing stays.
    track (assign): the playlist track to use, number or name (a list: one per channel), not an
    instrument or audio track yet; a channel not alone on a mixer track is first routed to a
    free one. Without it FL picks the first free playlist track and a free mixer track; then
    (and to separate) the channel must show in the channel rack's filter group.
    Returns {channel: {playlist_track, mixer_track}}; an entry also has "undo": 2 when it took
    two undo steps (routed first; otherwise one each) or "note": "already linked" (nothing
    done). A channel FL renames after its plugin gets its name back. FL comes to the front. On
    an error everything is undone.
    """
    try:
        action = INSTRUMENT_ACTIONS[action.strip().lower()]
    except KeyError:
        raise ValueError("action: assign(a) separate(s)") from None
    names = [channel] if isinstance(channel, str) else list(channel)
    tracks = [] if track in ("", None) else [track] if isinstance(track, (str, int)) else list(track)
    if tracks and action == "separate":
        raise ValueError("track is only for assign.")
    if tracks and len(tracks) != len(names):
        raise ValueError(f"Give one track per channel ({len(names)} channels, {len(tracks)} tracks).")
    links, mixer_looks = fl_request("instrument_link"), fl_request("mixer_looks")
    start = fl_request("undo_state")
    warnings, done, steps, result, seen, named = [], 0, 0, {}, {}, []
    with fl_in_front(warnings), cursor_kept():
        previous = None
        try:
            for i, name in enumerate(names):
                before = fl_request("instrument_link", channel=name)
                target = fl_request("set_playlist_track", track=tracks[i])["track"] if tracks else None
                on = linked_track(before, seen, warnings)
                if action == "assign" and on is not None:
                    if target is not None and target != on:
                        raise ValueError(f"{before['name']} is already an instrument track (playlist track "
                                         f"{on}): separate it first.")
                    result[before["name"]] = {"playlist_track": on, "mixer_track": before["mixer_track"],
                                              "note": "already linked"}
                    continue
                if action == "separate" and on is None:
                    raise ValueError(f"{before['name']} isn't an instrument track.")
                if before["same_name"] > 1:
                    raise ValueError(f"Several channels are named {before['name']!r} (FL's hint shows only names): "
                                     "rename one first.")
                if target is not None:
                    target, taken = link_on_track(before, target, fl_request("instrument_link"), seen, warnings)
                    done, steps = done + 1, steps + taken
                    restore_names(links)  # FL may have renamed the channel after its plugin
                    after = fl_request("instrument_link", channel=before["index"])
                    seen[clue_key(after)] = target
                    result[after["name"]] = {"playlist_track": target, "mixer_track": after["mixer_track"],
                                             **({"undo": taken} if taken > 1 else {})}
                    continue
                selected = fl_request("select", channel=before["index"], focus="channel_rack")
                previous = selected if previous is None else previous
                time.sleep(0.2)
                rack, rows = channel_rack_rows()
                scale = window_scale(rack)
                with uncovered(rack, warnings) as clear:
                    def hint(x, y):
                        clear(x, y)
                        hover(x, y)
                        return fl_request("hint")["hint"]
                    # Where nothing has a hint FL keeps the last one, maybe the channel's name: make
                    # it the filter button's
                    left, top, _, _ = window_rect(rack)
                    hint(left + RACK_FILTER_SPOT[0] * scale, top + RACK_FILTER_SPOT[1] * scale)
                    try:
                        x, y = channel_button(before["name"], hint, rows, scale)
                    except FLStudioError:
                        # A channel with FL's default name has an empty hint until it's given that name
                        fl_request("set_channel", channel=before["index"], name=before["name"])
                        named.append(before)
                        x, y = channel_button(before["name"], hint, rows, scale)
                    click(x, y, "right")
                    menu = wait_for(popups, bool, 1.5)
                    if len(menu) != 1:
                        raise FLStudioError(f"{before['name']}'s channel menu didn't open.")
                    press_keys(VK_HOME)  # Home and Enter: no API
                    time.sleep(0.1)
                    menu_keys(["right", "up"])
                    # The lit row must be the left column's last (Delete... sits above it)
                    left, top, _, bottom = window_rect(menu[0])
                    scale = menu_scale()
                    spots = (bottom - 12 * scale, top + 34 * scale)
                    if close_color(*wait_for(lambda: screen_colors(left + 8 * scale, spots),
                                             lambda colors: not close_color(*colors), 1)):  # FL may draw it late
                        raise FLStudioError(f"Couldn't reach the instrument track item in {before['name']}'s "
                                            "channel menu; nothing changed.")
                    press_keys(VK_RETURN)
                    menus_closed()
                after = wait_for(lambda: fl_request("instrument_link", channel=before["index"]),
                                 lambda a: a["playlist_tracks"] != before["playlist_tracks"], 2.0)
                added = [t for t in after["playlist_tracks"] if t not in before["playlist_tracks"]]
                removed = [t for t in before["playlist_tracks"] if t not in after["playlist_tracks"]]
                if (added if action == "assign" else removed):
                    done, steps = done + 1, steps + 1
                    restore_names(links)
                    name_now = fl_request("instrument_link", channel=before["index"])["name"]
                    result[name_now] = {"playlist_track": (added or removed)[0], "mixer_track": after["mixer_track"]}
                    continue
                if added or removed:  # the item did the opposite
                    move_history(1, undo=True)
                raise FLStudioError(f"FL didn't {'link' if action == 'assign' else 'unlink'} {before['name']} "
                                    f"({'undone' if added or removed else 'nothing changed'}).")
        except Exception as e:
            close_boxes()
            # Undo what's left: counted from FL's history when it can tell (a step undone on the
            # way, or a full history, can't: then the steps counted for the channels done)
            made = history_added(start)
            made = steps if made is None else made
            if made:
                move_history(made, undo=True)
            # Undo keeps names and mixer looks; a wrong link may have changed another channel's
            restore_names(links, mixer_looks)
            if made:
                raise FLStudioError(f"{e} Undid the {done} channel(s) changed before it.") from e
            raise
        finally:
            for link in named:
                restore_default_name(link["index"], link["name"])
            if previous is not None and previous["channel"] >= 0:
                fl_request("select", channel=previous["channel"])
    return with_warnings(result, warnings)

def send_melody(notes_data, ok: bool = False):
    """
    (Legacy; prefer add_notes.) Records notes by playing them over MIDI (plays sound): notes_data
    lines "note,velocity,length,position" (beats; 0.1 resolution; max 127).
    ok: true only once the user agreed to sound now; else it refuses while a game, media or
    sound-playing app is in front or anything is full screen.
    """
    # Parse the notes_data string into a list of note tuples
    notes = []
    for line in notes_data.strip().split('\n'):
        if not line.strip():
            continue

        parts = line.strip().split(',')
        if len(parts) != 4:
            print(f"Warning: Skipping invalid line: {line}", file=sys.stderr)
            continue

        try:
            note = min(127, max(0, int(parts[0])))
            velocity = min(127, max(0, int(parts[1])))
            length = max(0, float(parts[2]))
            position = max(0, float(parts[3]))
            notes.append((note, velocity, length, position))
        except ValueError:
            print(f"Warning: Skipping line with invalid values: {line}", file=sys.stderr)
            continue

    if not notes:
        return "No valid notes found in input data"
    ask_before_sound(ok)

    # Create the MIDI data array (5 values per note)
    midi_data = []
    for note, velocity, length, position in notes:
        # 1. Note value (0-127)
        midi_data.append(note)

        # 2. Velocity value (0-127)
        midi_data.append(velocity)

        # 3. Length whole part (0-127)
        length_whole = min(127, int(length))
        midi_data.append(length_whole)

        # 4. Length decimal part (0-9)
        length_decimal = int(round((length - length_whole) * 10)) % 10
        midi_data.append(length_decimal)

        # 5. Position whole part (0-127)
        position_whole = min(127, int(position))
        midi_data.append(position_whole)

        # 6. Position decimal part (0-9)
        position_decimal = int(round((position - position_whole) * 10)) % 10
        midi_data.append(position_decimal)

    # Start MIDI transfer
    print(f"Transferring {len(notes)} notes ({len(midi_data)} MIDI values)...", file=sys.stderr)

    # Initial toggle signal (note 0)
    midi_note(0)
    time.sleep(0.01)

    # Send total count of notes
    midi_note(min(127, len(notes)))
    time.sleep(0.01)

    # Send all MIDI data values
    for value in midi_data:
        midi_note(value)

    midi_note(127)
    return f"Melody successfully transferred: {len(notes)} notes ({len(midi_data)} MIDI values) sent to FL Studio"

def send_midi_note(note: int, velocity: int = 1, duration: float = 0.01, ok: bool = False):
    """
    Send a MIDI note on to FL, then off after duration seconds (may play sound). Returns "sent".
    ok: true only once the user agreed to sound now; else it refuses while a game, media or
    sound-playing app is in front or anything is full screen.
    """
    ask_before_sound(ok)
    midi_note(note, velocity, duration)
    return "sent"

def midi_note(note, velocity=1, duration=0.01):
    """Send a MIDI note on, then off after duration seconds"""
    note_on = Message('note_on', note=note, velocity=velocity)
    send(note_on)
    time.sleep(duration)
    note_off = Message('note_off', note=note, velocity=0)
    send(note_off)
    print(f"Sent MIDI note {note} (off)", file=sys.stderr)
    #time.sleep(0.1)  # Small pause between messages

# FL's API adds a marker, or removes the one that is at exactly that tick (whatever its type), so moving
# and renaming take both. FL shows the special types with a suffix; the API makes only plain ones.
SPECIAL_MARKER = re.compile(r" - (marker (loop|skip|pause)|loop|start|pattern length|unused|time signature)$")

@contextlib.contextmanager
def piano_roll_aside(warnings):
    """The piano roll hidden meanwhile, so that FL's time selection is the playlist's. FL can come to the front
    as it goes and as it comes back: the user's input is blocked then, and their window gets the focus back."""
    def focus_back(front):
        if fl_is_in_front() and foreground_window() != front:
            focus_window(front)

    def show_again():
        with input_blocked(warnings, stops=False):
            front = foreground_window()
            fl_request("piano_roll_aside", focus=focus)
            focus_back(front)
            fl_request("piano_roll_aside", focus=focus)  # (the second time its focus)
            focus_back(front)

    with Exits() as exits:
        with input_blocked(warnings):
            front, focus = foreground_window(), fl_request("piano_roll_aside")
            if focus is not None:
                exits.callback(warn_if_fails, warnings, "Couldn't show the piano roll again as it was", show_again)
            focus_back(front)
        yield

def read_markers(warnings):
    """{tick: name} of the song's markers, in order"""
    if fl_request("transport_state")["playing"]:
        raise FLStudioError("The song is playing, and reading its markers moves the playhead: stop it first.")
    with piano_roll_aside(warnings):
        markers = fl_request("markers")
    ticks = [tick for tick, _ in markers]
    if ticks != sorted(set(ticks)) or ticks[:1] == [-1]:
        raise FLStudioError(f"FL didn't tell where the song's markers are (it said {markers}).")
    return dict(markers)

def marker_bar(tick, bars):
    bar = round(bars.position(tick), 3)
    return int(bar) if bar == int(bar) else bar

def find_marker(marker, markers, bars):
    """The tick of the one marker in {tick: name} with that name, else a name starting with it, else at
    that bar"""
    found = match_names(marker, markers) or [tick for tick in markers if str(marker_bar(tick, bars)) == marker.strip()]
    if len(found) != 1:
        shown = [[marker_bar(tick, bars), markers[tick]] for tick in found or markers]
        raise ValueError(f"{'Several' if found else 'No'} markers fit {marker!r}: {shown}")
    return found[0]

def song_markers(add: list[list] | None = None, marker: str = "", name: str = "", bar: float | None = None,
                 delete: bool = False):
    """
    List or change the song's markers (verse, chorus, ...), in the background (an open piano roll closes
    for a moment). add: [[bar, name], ...] (bar 1 = song start; decimals are parts of a bar). marker: one
    to change, by its name, its start or its bar: give a new name and/or bar, or delete=true. Returns
    [[bar, name], ...] as they are then (special ones end in their type, e.g. " - time signature"). Undo
    steps: 1 for each added or deleted, 2 for a change. Not while playing.
    """
    changing = bool(name.strip()) or bar is not None
    if bool(marker) != (changing or delete) or (changing and delete):
        raise ValueError("To change a marker give marker and a new name and/or bar, or marker and delete=true.")
    warnings = []
    bars, markers = song_bars(), read_markers(warnings)
    wanted, changes = dict(markers), []

    def put(text, place, tick=None):
        text = str(text).strip()
        if place < 1 or not text:
            raise ValueError(f"A marker needs a bar from 1 and a name, not {place!r}, {text!r}.")
        tick = bars.tick(place) if tick is None else tick
        if tick in wanted:
            raise ValueError(f"There's a marker at bar {marker_bar(tick, bars)} already: {wanted[tick]!r}.")
        wanted[tick] = text
        changes.append([tick, text])
    if marker:
        tick = find_marker(marker, markers, bars)
        old = wanted.pop(tick)
        changes.append([tick, old])
        if changing:
            if SPECIAL_MARKER.search(old):
                raise ValueError(f"{old!r} is a special marker, which FL's API can't make again: the user changes it.")
            put(name or old, 1 if bar is None else bar, tick if bar is None else None)
    for place, text in add or []:
        put(text, float(place))
    if changes:
        with undone_on_error(lambda: len(read_markers(warnings).items() ^ markers.items())):
            fl_request("toggle_markers", changes=changes)
            now = read_markers(warnings)
            if now != wanted:
                raise FLStudioError("FL's markers didn't come out as asked, so that was undone: "
                                    f"{[[marker_bar(tick, bars), text] for tick, text in now.items()]}")
        bars = song_bars()  # (a deleted one can have changed the time signature)
    return with_warnings([[marker_bar(tick, bars), wanted[tick]] for tick in sorted(wanted)], warnings)

# No API exports a song. Ctrl+R opens Windows' save dialog (the name's ending picks the format), then
# FL's export window, whose Start button Enter presses. FL exports what it would play (the song, its
# time selection or the pattern), with the quality settings last used there. It creates the file at
# once, answers no requests until it's done and closes the window then.
EXPORT_FORMATS = (".wav", ".mp3", ".ogg", ".flac", ".m4a")
EXPORT_FOLDER = FL_USER_DATA_DIR / "Audio" / "Rendered"  # FL's own for exports
EXPORT_WAIT = 45.0  # s one call waits for FL: a longer export goes on, and another call picks it up
CUT_SHORT = 0.9  # an export under this share of its expected length was probably cancelled
# The part of FL's export window with "Split mixer tracks", a window of its own; px at 100%
SPLIT_FORMATS = (".wav", ".flac")
SPLIT_PANEL, EXPORT_PANEL_WIDTH = "Miscellaneous", 417.6
SPLIT_SWITCH, FOLD_ARROW = (188, 36), (409, 9)  # the middle of its circle; what folds the panel in and out
LIT = 150  # the brightest of a switch's r, g, b is above this when it's on (239), far below when off (68)

if "exports" not in globals():
    exports = {}  # path -> Future, until its result was returned; kept across reloads

def audio_path(file):
    """The absolute path for file: a path, or a name in FL's folder for exports; .wav is added to one
    without an export format's ending"""
    path = Path(file.strip())
    if not path.is_absolute():
        if len(path.parts) != 1:
            raise ValueError(f"file: an absolute path, or just a name (for {EXPORT_FOLDER}), not {file!r}.")
        path = EXPORT_FOLDER / path
    if re.search(r'[<>:"|?*\x00-\x1f]', path.name) or not path.name or path.is_reserved():
        raise ValueError(f"Windows doesn't allow the file name {path.name!r}.")
    return path if path.suffix.lower() in EXPORT_FORMATS else path.with_name(path.name + ".wav")

def in_background(work, *args):
    """A Future for work(*args), in a thread that doesn't keep the server from closing"""
    future = Future()

    def run():
        try:
            future.set_result(work(*args))
        except BaseException as error:
            future.set_exception(error)
    threading.Thread(target=run, daemon=True).start()
    return future

def split_files(path):
    """The files next to path named as FL names those it makes with "Split mixer tracks" on:
    <path's name>_<mixer track>, for WAV and FLAC"""
    return sorted(path.parent.glob(f"{glob.escape(path.stem)}_*{path.suffix}"))

def exported_files(path, started):
    """What an export to path that began at started (time.time()) has made so far: path (a new file),
    or with "Split mixer tracks" on a file for each mixer track (FL deletes the empty ones at the end)"""
    if path.exists():
        return [path]
    files = []
    for file in split_files(path):
        with contextlib.suppress(FileNotFoundError):
            if file.stat().st_mtime >= started:
                files.append(file)
    return files

def split_panel():
    """The part of FL's export window with "Split mixer tracks": (window, scaling, folded out, switched on), or None"""
    form = fl_top_window(EXPORT_FORM)
    for hwnd, _, title, (left, top, right, bottom), visible in child_windows(form) if form else ():
        if title == SPLIT_PANEL and visible and right > left:
            scale = (right - left) / EXPORT_PANEL_WIDTH
            x, y = left + SPLIT_SWITCH[0] * scale, top + SPLIT_SWITCH[1] * scale
            return hwnd, scale, y < bottom, max(*screen_colors(x, [y])[0]) > LIT
    return None

@contextlib.contextmanager
def split_switched_on(warnings):
    """"Split mixer tracks" on in FL's open export window meanwhile. FL reads it as the export starts, and it can be
    put back from then on: FL would remember it for the user's own exports."""
    seen, clicked = [], []

    def settled(out=None, on=None):
        """split_panel once it's the same three times (it's still being drawn at first), and as asked"""
        seen.append(split_panel())
        panel = seen[-1]
        same = panel and seen[-3:] == [panel] * 3
        return panel if same and out in (None, panel[2]) and on in (None, panel[3]) else None

    def switch(spot, **wanted):
        clicked.append(spot)
        click_inside(panel, spot[0] * scale, spot[1] * scale)
        now = wait_for(lambda: settled(**wanted), bool, 2, every=0.05)
        if not now:
            raise FLStudioError("Couldn't switch \"Split mixer tracks\" on in FL's export window.")
        return now
    found = wait_for(settled, bool, 3, every=0.05)
    if not found:
        raise FLStudioError("Didn't find \"Split mixer tracks\" in FL's export window.")
    panel, scale, out, on = found
    try:
        if not out:
            on = switch(FOLD_ARROW, out=True)[3]
        if not on:
            switch(SPLIT_SWITCH, on=True)
        yield
    finally:
        if not all([click_inside(panel, x * scale, y * scale) for x, y in reversed(clicked)]):
            warnings.append("\"Split mixer tracks\" may still be on in FL's export window: the user can switch it off there.")

def cancel_export(path, started):
    """Close the windows start_export opened, the top one first (the first can still be about to open), which
    also stops FL's export, and delete what it wrote"""
    give_up = time.time() + 5
    end = time.time() + 1.5
    while time.time() < min(end, give_up):
        window = open_box() or fl_top_window(EXPORT_FORM)
        if window:
            close_window(window)
            end = time.time() + 0.5
        time.sleep(0.1)
    for file in exported_files(path, started):
        with contextlib.suppress(OSError):  # (FL can still have it open)
            file.unlink()

def start_export(path, started, split, warnings):
    """Have FL (in front) export what it would play now to path, a new file, or (split) to one for each mixer
    track; returns once it has begun. started: time.time() from before"""
    try:
        press_keys(VK_CONTROL, VK_R)
        dialog = wait_for(lambda: fl_top_window("#32770"), bool, 5, every=0.05)
        name = wait_for(lambda: file_name_box(dialog), bool, 2, every=0.05) if dialog else None
        if not name or not wait_for(lambda: set_text(name, str(path)), bool, 2, every=0.05):
            raise FLStudioError("FL's window for the exported file's name didn't open as expected.")
        press_button(dialog, IDOK)
        # (it's in front a moment before it's visible, which exporting() goes by)
        if not wait_for(lambda: exporting() and foreground_class() == EXPORT_FORM, bool, 5, every=0.05):
            box = open_box()
            shown = f": FL shows {window_title(box)!r}" if box else ""
            raise FLStudioError(f"FL's export window didn't open{shown}.")
        with split_switched_on(warnings) if split else contextlib.nullcontext():
            press_keys(VK_RETURN)
            if not wait_for(lambda: exported_files(path, started) or not exporting(), bool, 5, every=0.05):
                raise FLStudioError("FL's export didn't start.")
        if split and path.exists():
            raise FLStudioError("FL didn't split the mixer tracks, so the export was stopped.")
    except BaseException:
        cancel_export(path, started)
        raise

def put_view_back(before):
    """Set FL's view to before (song_view's reply) until it holds: right after an export FL can still
    move the playhead, or lose the request"""
    if not wait_for(lambda: fl_request("song_view", timeout=1, **before) == before, bool, 3):
        raise FLStudioError("FL kept changing them")

def wait_for_answer():
    """Wait until FL answers again: what's sent just as an export ends can get lost, so ask again each second"""
    with contextlib.suppress(FLStudioError):  # then what needs FL next says so
        wait_for(lambda: fl_request("transport_state", timeout=1), bool, 10)

def begin_export(path, bars, pattern, ok, split):
    """Start FL's export to path (export_audio's arguments); returns finish_export's Future"""
    if bars and pattern:
        raise ValueError("Give bars or pattern, not both.")
    if split and path.suffix.lower() not in SPLIT_FORMATS:
        raise ValueError(f"FL splits only {' and '.join(SPLIT_FORMATS)} files into mixer tracks, not {path.suffix}.")
    if not path.parent.is_dir():
        raise ValueError(f"There's no folder {path.parent}.")
    if path.exists() and not ok and not split:
        raise FLStudioError(f"{path} exists. ok=true replaces it: ask the user first unless you made it.")
    require("focus")
    box = open_box()
    if box:
        raise FLStudioError(f"FL Studio shows {window_title(box)!r}: the user has to answer it first.")
    if fl_request("transport_state")["recording"]:
        raise FLStudioError("FL is recording: stop it first.")
    if fl_request("get_mixer_track", track=0)["muted"]:
        raise FLStudioError("The Master track is muted: FL exports nothing then.")
    if not ok:
        tracks = {f"{path.stem}_{name}{path.suffix}".lower() for name in fl_request("mixer_names")}
        there = [file.name for file in split_files(path) if file.name.lower() in tracks]
        if there:
            raise FLStudioError(f"{there[0]} exists in {path.parent}, named as FL names a mixer track's file: with \"Split mixer "
                                f"tracks\" on, this export would replace it{f' and {len(there) - 1} more' if there[1:] else ''}. "
                                "ok=true allows that: ask the user first unless you made it.")
    if pattern:
        view = {"mode": "pattern", "pattern": pattern}
    else:
        view = {"mode": "song", "selection": [song_bars().tick(bar) for bar in bar_range(bars)] if bars.strip() else []}
    warnings = []
    with Exits() as exits:
        if fl_is_minimized():  # it opens itself while it exports, so it's minimized again only after that
            exits.callback(warn_if_fails, warnings, "Couldn't minimize FL Studio again", minimize_fl)
        exits.enter_context(piano_roll_aside(warnings))
        before = fl_request("song_view", **view)
        exits.callback(warn_if_fails, warnings, "Couldn't put back the play mode, time selection, playhead "
                       "and mixer track", put_view_back, before)
        expected = fl_request("export_seconds")
        if not expected:
            raise ValueError("There's nothing to export: the song or that part of it is empty.")
        replaced = None
        if path.exists():  # (for split too: Windows' dialog would ask about it; it's put back after)
            aside = path.with_name(f"{path.stem} (replaced {time.strftime('%Y-%m-%d %H%M%S')}){path.suffix}")
            try:
                replaced = path.rename(aside)
            except OSError as error:
                raise FLStudioError(f"{path} can't be replaced ({error.strerror}): another program has it open, or the "
                                    "user's virus scanner protects it. Use another name, or ask them.") from None
            exits.callback(lambda: path.exists() or replaced.rename(path))
        started = time.time()
        try:
            with fl_in_front(warnings, minimize=False):
                if fl_request("focus_any"):
                    exits.callback(warn_if_fails, warnings, "Couldn't hide the channel rack again",
                                   fl_request, "focus_any", show=False)
                exits.callback(wait_for_answer)  # last, so it runs before the others
                start_export(path, started, split, warnings)
        except StoppedByUser:
            if exported_files(path, started):  # it had begun
                cancel_export(path, started)
            raise
        return in_background(finish_export, path, started, expected, replaced, exits.pop_all(), warnings)

def finish_export(path, started, expected, replaced, exits, warnings):
    """Wait until FL has exported to path, then put FL's view back (exits). Returns export_audio's result."""
    with exits:  # (puts a replaced file back if FL made none with its name)
        while exporting():
            time.sleep(0.1)
        files = exported_files(path, started)
    if not files:
        raise FLStudioError("FL exported nothing: was its export window closed?")
    seconds = audio.seconds(files[0])
    if seconds < expected * CUT_SHORT:
        warnings.append(f"It's shorter than the about {expected:.0f} s expected: was the export cancelled?"
                        + (f" The file it replaced is still there as {replaced.name!r}."
                           if replaced and replaced.exists() else ""))
    elif replaced and files == [path]:
        try:
            replaced.unlink()
        except OSError as error:
            warnings.append(f"The file it replaced is still there: {error}")
    result = ({"file": str(path)} if files == [path] else
              {"folder": str(path.parent), "files": [file.name for file in files]})
    return with_warnings({**result, "seconds": round(seconds, 2)}, warnings)

def export_audio(file: str = "", bars: str = "", pattern: str = "", ok: bool = False, split: bool = False):
    """
    Export the open song to an audio file. Returns {"file", "seconds"}.
    file: absolute path, or a name in FL's Audio\\Rendered folder (default: the song's); its ending
    picks wav (default), mp3, ogg, flac or m4a. bars: "25-41" or one bar "25"; pattern: number, or name
    or its start: only that. ok: true to replace existing files.
    split: true for a file per mixer track that sounds, all in one export (wav, flac): "<name>_<track>";
    returns {"folder", "files", "seconds"}.
    Quality is as last set in FL's export window (without split, "Split mixer tracks" too). FL comes to
    the front for about 2 s, stops playing, and answers no other tools until it's done. If a long export
    isn't done in 45 s, the reply says so: call again with the same file for its result.
    """
    running = next((path for path, export in exports.items() if not export.done()), None)
    path = running if running and not file else audio_path(file or Path(open_song()).stem or "untitled")
    if path not in exports:
        exports[path] = begin_export(path, bars, pattern, ok, split)
    try:
        result = exports[path].result(timeout=EXPORT_WAIT)
    except StillRunning:
        return f"FL is still exporting {path}. Call export_audio again with this file."
    except BaseException:
        del exports[path]
        raise
    del exports[path]
    return result

def measure_audio(file: str, start: float = 0, end: float | None = None, step: float | None = None):
    """
    How loud a WAV file is. Returns {"seconds", "peak_db" (0 = full scale), "lufs" (integrated
    loudness), "clipped" (samples at full scale, if any)}.
    file: absolute path, or a name in FL's Audio\\Rendered folder (export_audio's). start, end: seconds,
    to measure only that part. step: seconds; adds "levels", the RMS dB of each step (up to 400), e.g.
    0.05 to see ducking.
    """
    return audio.measure(audio_path(file), start, end, step)

def after_reload():
    """Run by reload_server after reloading this module: also reload the FL script's request handlers"""
    try:
        return fl_request("reload_handlers", timeout=5.0)
    except (FLStudioError, StoppedByUser) as e:
        return f"FL Studio handlers not reloaded: {e}"

TOOLS = [
    list_midi_ports, play, pause, stop, record, change_tempo, get_tempo, get_fl_log,
    get_pattern_names, get_channel_names, get_channel, get_pattern, get_all_patterns, get_notes, add_notes,
    remove_notes, replace_notes, undo, redo, save,
    set_permissions, resume, get_mixer_track, get_plugin_params, set_plugin_param, change_preset, set_channel,
    set_mixer_track, set_pattern, set_playlist_track, get_playlist, place_pattern, place_audio, delete_clip, arrangement,
    song_markers, record_automation, automation_clip, instrument_track, add_instrument, add_sample, add_effect,
    move_effect, remove_effect, sidechain, send_melody, send_midi_note, export_audio, measure_audio,
]

# A tool's description is its docstring, sent whenever the tools load: drop the indentation
for _tool in TOOLS:
    _tool.__doc__ = inspect.cleandoc(_tool.__doc__ or "")

AFTER_ESC = {resume, set_permissions, pause, stop}  # what still works after the user's Esc

def heeding_esc(tool):
    """The tool, refusing after the user's Esc until resume; if Esc came while it ran, its error or result says so"""
    @functools.wraps(tool)
    def run(*args, **kwargs):
        refuse_if_stopped()
        try:
            result = tool(*args, **kwargs)
        except Exception as error:
            if STOP_FILE.exists() and STOPPED not in str(error):
                raise FLStudioError(f"{error} {STOPPED}") from error
            raise
        return with_warnings(result, [STOPPED] if STOP_FILE.exists() else [])
    return tool if tool in AFTER_ESC else run

def one_block(tool):
    """The tool as the MCP server runs it: a result that isn't text is sent as one line of JSON.
    FastMCP would send a list as one text block per item (Claude shows them run together, so
    channel names merged) and a dict as indented JSON (more tokens)."""
    call = heeding_esc(tool)

    @functools.wraps(tool)
    def run(*args, **kwargs):
        result = call(*args, **kwargs)
        if result is None or isinstance(result, str):
            return result
        return json.dumps(result, ensure_ascii=False, separators=(",", ":"), default=str)
    return run

# The module's functions stay as they are (tests and other tools call them)
TOOLS = [one_block(_tool) for _tool in TOOLS]
