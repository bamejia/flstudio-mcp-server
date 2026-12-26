# FL Studio MCP server

An MCP server that lets an AI assistant (an MCP client such as Claude) read and control
FL Studio on Windows. It can:
- play and stop, and change the tempo;
- read and edit piano roll notes;
- read a whole song, also one that isn't open: the playlist's clips and the notes;
- change channels, mixer tracks, patterns, plugin settings and presets;
- add instruments, audio samples and effects, and move or delete effects;
- place pattern and audio clips, and manage markers and arrangements;
- duck one mixer track from another (sidechain);
- record automation and make automation clips;
- export the song to an audio file and measure how loud it is.

It talks to FL Studio through a MIDI controller script that runs inside FL, connected over a
loopMIDI virtual MIDI port. It uses FL's scripting API wherever the API can do the job, then
FL's keyboard shortcuts. The mouse is the last resort, used only when you allow it.

## How it works

```
MCP client  <-- stdio -->  trigger.py (fl_tools.py, fl_bridge.py, flp.py, audio.py)
                                |
                     loopMIDI port "loopMIDI Port" (both directions)
                                |
             FL Studio: controller script "Test Controller"
             (device_test.py + mcp_handlers.py, using FL's Python API)
```

- `trigger.py` is the entry point. It registers the tools in `fl_tools.py` and adds a
  `reload_server` tool.
- `fl_bridge.py` handles the MIDI link and the Windows helpers (focus, keys, mouse, guards):
  - requests and replies go as JSON in SysEx messages (manufacturer ID `7D`, in 200-byte chunks);
  - tempo uses plain CC messages;
  - the FL script's `print()` output comes back too, readable with `get_fl_log`.
- FL's controller API can't list the playlist's clips or read piano roll notes, but the saved
  project (`.flp`) holds them all. `flp.py` reads that file (FL Studio 20 to 25; it never writes
  to it), so FL isn't disturbed.
- To change notes, or to read them while the project has unsaved changes, the server uses FL
  itself. The controller script can't read or write files, so the server:
  1. writes a request file;
  2. brings FL to the front and presses Ctrl+Alt+Y ("Run last script again"), or, if that wasn't
     `ExportNotes`, picks it in the piano roll's Tools menu;
  3. FL reruns the `ExportNotes` piano roll script, which applies any note changes and writes
     every note to a JSON file.

## Requirements

- Windows (the server uses Windows APIs directly).
- FL Studio 2025. It was developed and tested on 25.2.5; other versions are untested.
- [loopMIDI](https://www.tobias-erichsen.de/software/loopmidi.html), a free virtual MIDI port.
- [uv](https://docs.astral.sh/uv/) and Python 3.10 or newer (`.python-version` pins 3.10).
  Dependencies come from `pyproject.toml`: `mcp[cli]` 1.30.0, `mido`, `python-rtmidi`,
  `comtypes`, `pycaw`.
- FL Studio's user data folder must **not** be on OneDrive: piano roll scripts can't read or
  write files there.

## Setup

### 1. loopMIDI port
Install loopMIDI and create a port with its default name, **`loopMIDI Port`**. The server
finds the port by that name (Windows may add a number to the end).

If the port is missing and loopMIDI isn't running, the server starts loopMIDI itself
(minimized) and waits up to 10 s for the port. It looks for
`C:\Program Files (x86)\Tobias Erichsen\loopMIDI\loopMIDI.exe`. If loopMIDI is installed
somewhere else, set the `LOOPMIDI_EXE` environment variable to its path.

### 2. Install the FL Studio script
The repo's `fl-studio-script\` folder holds the files that run inside FL Studio.
`<FL user data folder>` is usually `Documents\Image-Line\FL Studio`.

1. Copy `device_test.py`, `mcp_handlers.py`, `keybinds.py` and `fl_shortcuts.py` into
   `<FL user data folder>\Settings\Hardware\Test Controller\`. Create the folder if needed.
   The script calls itself `Test Controller` (its `# name=` line).
2. Copy `ExportNotes.pyscript` into `<FL user data folder>\Settings\Piano roll scripts\`.
   **Note:** `ExportNotes.pyscript` has the path `~\Documents\Image-Line\FL Studio` written into
   it (its `SCRIPT_DIR`). If your user data folder is somewhere else, edit that line, and also
   set the `FL_USER_DATA_DIR` environment variable for the server.
3. In FL Studio, open MIDI Settings:
   - **Input:** select `loopMIDI Port`, enable it, set Controller type to **Test Controller**,
     and give it a port number (for example 10).
   - **Output:** select `loopMIDI Port` and give it the **same** port number.
4. Open a piano roll and pick **ExportNotes** in its Tools menu (the wrench, under Scripts) once,
   so it becomes FL's "last script". If the server may use the mouse (`set_permissions`), it does
   this itself, also after an FL restart (see Limits).

### 3. Add the server to your MCP client
The server runs over stdio with `uv`. Example entry for Claude Desktop's
`claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "flstudio": {
      "command": "uv",
      "args": ["--directory", "<repo folder>", "run", "trigger.py"]
    }
  }
}
```

- Use the full path to `uv.exe` if `uv` isn't on the PATH the client uses.
- To set `LOOPMIDI_EXE` or `FL_USER_DATA_DIR`, add an `"env": { ... }` block to the entry.
- On first start, `uv` creates `.venv` and installs the dependencies.

Start FL Studio and loopMIDI, then restart your MCP client. To check the link, ask the client
to call `get_tempo`.

## Tools

Most inputs take a name, the start of a name (case-insensitive) or an index. Field lists
take short aliases (for example `mt` for `mixer_track`, `v` for `volume`); an unknown value
fails with the list of valid choices. Notes use MIDI numbers (FL calls 60 "C5"), with start
and length in beats. Playlist times use bars (1 = song start).

Tags:
- **[F]** brings FL to the front for a moment (needs the *focus* permission).
- **[M]** uses the mouse (needs the *mouse* permission).
- **[S]** can play sound (it has an `ok` flag; see "Permissions and safety").

**Transport and tempo**
- `play(mode, beat, ok)`: start or resume. It can switch pattern/song mode and jump to a beat.
  It refuses while record is on. [S]
- `pause()`: pause and keep the position.
- `stop()`: stop and go back to the start.
- `record(on)`: turn FL's record button on or off.
- `change_tempo(bpm)`: set the tempo (20-999, rounded to whole BPM).
- `get_tempo()`: the project tempo.

**Reading the project**
- `get_channel_names()` / `get_pattern_names()`: the channel rack's channels / the non-empty patterns.
- `get_channel(channel, fields)`: a channel's type, plugin, mixer track, volume, pan, pitch,
  mute/solo, and color (opt-in field `color`).
- `get_pattern(pattern, channel, fields)`: per-channel data of a pattern: steps, settings,
  notes, or the instruments used. `pattern_color` gives the pattern's color. Notes are [F]
  with unsaved changes.
- `get_all_patterns(fields)`: the same for every non-empty pattern.
- `get_mixer_track(track, fields)`: a mixer track's name, volume, pan, mute/solo/arm,
  effects, sends and routed channels.
- `get_plugin_params(channel | track+slot, name_filter, limit)`: the parameters of a channel's
  plugin or a mixer effect.
- `get_playlist(bars, track, arr, file)`: where each clip plays, per track, in bars; also
  markers, time signatures and other arrangements. It shows the project as last saved, and
  warns if FL has newer changes. `file` reads another song.

**Piano roll notes** [F]
- `get_notes(channel, pattern, out, file)`: a channel's notes; `out` writes them to a JSON file
  instead. [F] only with unsaved changes. `file` reads another song.
- `add_notes(channel, notes, pattern, return_notes)`: add notes, keeping the existing ones.
- `remove_notes(channel, notes, pattern, return_notes)`: remove matching notes.
- `replace_notes(channel, file, track, pattern)`: make a piano roll match a track of a `.mid`
  file, changing only the notes that differ.

**Editing**
- `set_channel(channel, name, color, volume | db, pan, muted, solo, track)`: change a channel.
  `track="free"` routes it to a free mixer track, like FL's Ctrl+L.
- `set_mixer_track(track, name, color, volume | db, pan, sep, muted, solo, armed, fx_on, sends,
  slot_mix, slot_on)`: change a mixer track, its routing and its effect slots.
- `set_pattern(pattern, clone, name, color)`: rename or recolor a pattern, clone it, or create an empty one.
- `set_playlist_track(track, name, color, muted, solo)`: change a playlist track.
- `set_plugin_param(param, value, channel | track+slot)`: set a parameter, as 0-1 or as the
  text FL shows ("-6 dB", "1.2 kHz", "Low pass").
- `change_preset(steps, name, channel | track+slot)`: step through presets or pick one by name.
- `sidechain(src, dst, slot, thr, ratio, att, rel, knee, input)`: duck mixer track `dst` from
  `src` (for example the bass from the kick) with a Fruity Limiter, which it adds if there is
  none. [F] [M]
- `move_effect(track, slot, to)` / `remove_effect(track, slot)`: move an effect to another slot of its
  mixer track, or delete it. [F] [M]
- `undo(steps)` / `redo(steps)`: move through FL's undo history.
- `save(ok)`: save the project over its own file, in the background. Without `ok` it only saves
  files with "claude" in their name; the assistant should ask you before it saves over yours.

**Plugins and samples**
- `add_instrument(plugin, link, track)`: add a channel with an instrument from FL's plugin
  database. It can also route the channel to a free mixer track, or make it an instrument
  track ([M]). [F]
- `add_effect(plugin, track, slot)`: add an effect to a mixer track's next free slot, or
  replace the effect in a slot. FL's browser is walked to the plugin in the background; FL
  comes to the front for about a second to load it, first closing any open mixer effect
  windows (FL would load the new effect over the last one focused). [F]
- `add_sample(file, name, link)`: add a Sampler channel with an audio file, given by its path, or by
  name if it's one of the samples that come with FL. [F]

**Playlist, arrangements, instrument tracks** [F] [M]
- `place_pattern(pattern, bar, track)`: place a pattern clip in the playlist.
- `place_audio(clip, bar, track)`: place an audio clip, one the song has or a new one from a file.
- `delete_clip(bar, track)`: delete the clip at a time on a track.
- `arrangement(action, name)`: list, add, clone, rename, delete or switch arrangements.
- `instrument_track(channel, action, track)`: link channels to a playlist track and a mixer
  track, or unlink them.
- `song_markers(add, marker, name, bar, delete)`: list, add, rename, move or delete the song's markers.
  It works in the background, without the mouse.

**Automation**
- `record_automation(param, points, channel | track+slot, ok)`: record automation by playing
  FL and moving the control in real time. With both permissions on, it sets FL's record
  filter to Automation only (with the mouse) and puts it back afterwards; otherwise
  "Automation" must already be ticked in the record filter. [S]
- `automation_clip(param, points, channel | track+slot, to | after, end, name)`: make a
  playlist automation clip with points, curves and tension. If anything fails, everything is
  undone. [F] [M]

**Export**
- `export_audio(file, bars, pattern, ok)`: export the song, some of its bars or one pattern to a WAV, MP3,
  OGG, FLAC or M4A file, with the quality last set in FL's export window. It only replaces an existing
  file with `ok`. [F]
- `measure_audio(file, start, end, step)`: how loud a WAV file is: its peak, its loudness (LUFS),
  whether it clips, and its level over time.

**Server and diagnostics**
- `set_permissions(mouse, focus)`: switch the focus and mouse permissions (see below).
- `get_fl_log(lines, contains, clear)`: recent `print()` output and errors from the FL script.
- `reload_server()`: reload `fl_bridge.py`, `flp.py`, `audio.py`, `fl_tools.py` and FL's
  `mcp_handlers.py` after you edit them, without a restart.
- `list_midi_ports()`: the MIDI output port names.

**Older MIDI-note tools** (prefer `add_notes`)
- `send_midi_note(note, velocity, duration, ok)`: send one MIDI note to FL. [S]
- `send_melody(notes_data, ok)`: record notes into the pattern by playing them over MIDI. [S]

Many edits are one FL undo step, so `undo()` reverts them; some tools report how many steps
they took.

## Permissions and safety

**Focus and mouse permissions.** Two switches, saved in `permissions.json` next to the server
files (git-ignored), so they survive restarts:
- `focus` (on by default): tools may bring FL to the front for a moment to press shortcut keys.
- `mouse` (off by default): tools may click and drag in FL.

Every focus or mouse action checks its switch first and refuses if it's off. The
`set_permissions` tool changes them; its description tells the assistant to call it only when
you explicitly ask. The server can't check who asked, though, so this is a convention, not a
lock. You can also edit `permissions.json` yourself (`{"focus": true, "mouse": false}`).

**Full-screen guard.** While a full-screen game or app is open on any monitor, every focus and
mouse action is refused, so FL never jumps in front of it. These don't count: full-screen
video in a browser or a video player, FL Studio, Claude, and screensavers.

**Keys and clicks only go to FL.** Before sending keys or clicks, tools check that FL is still
the window in front. If another window took the front (for example, you clicked somewhere
else), the tool stops instead of typing into that window.

**Your mouse and keyboard wait, and Esc stops.** While a tool has FL in front, your own mouse and
keyboard input is blocked, so you can't type or click into its work by accident. You get it back
when the tool is done, and after 10 seconds at the latest. Press Esc to stop the tool at any
time: you get your input back at once, and the tool cleans up and doesn't try again.

**Ask before sound.** `play`, `record_automation`, `send_melody` and `send_midi_note` have an
`ok` flag (default false). Without it they refuse when FL's sound would play over something:
- a full-screen app on any monitor (videos count here);
- a media player in front (for example Spotify or VLC);
- a game in front: a program inside a game store folder such as `steamapps\common`,
  `Epic Games` or `Riot Games` (their launchers count too);
- an app in front that is playing sound right now (read from Windows audio sessions).

The assistant should ask you first, and call again with `ok=true` only after you say yes.

**What mouse tools change for a moment.** While they work they may scroll or zoom the
playlist, change snap, select the draw tool, briefly hide FL windows that cover the playlist,
and temporarily rename the target playlist track. They put all of this back when they finish.

## Limits and known issues

- **ExportNotes must be FL's last-run piano roll script.** FL forgets this when it restarts, and
  loses track of it when you add or remove a script. The tools that change notes (and reading
  notes with unsaved changes) then start it from the piano roll's Tools menu, which takes a few
  seconds and the mouse. If mouse use is off (the default), run it once by hand instead.
- `get_playlist` and `get_notes` find the open project by its name in FL's `Projects` folder
  (under `Documents`, also on OneDrive). For a project saved somewhere else, give `get_playlist`
  its full path as `file`; `get_notes` then reads the piano roll instead.
- Songs saved by FL Studio's trial version, or by versions before 20, can't be read from the file.
- Note tools and mouse tools take FL's focus for a moment, and they take seconds: about
  2.5 s to place a clip, 4-8 s for an arrangement action, about 4 s to add an effect (FL is
  in front for only 0.5-2 s of that, plus about half a second per open mixer effect window).
- If FL's Settings window is open, it takes keyboard focus, and `add_effect` (which works in
  FL's browser) fails until you close it.
- `add_instrument` / `add_effect` only find plugins that have an `.fst` file in FL's plugin
  database: your `Presets\Plugin database` (its `Installed` folder is filled by FL's plugin
  scan) or FL's own `Data\Patches\Plugin database`.
- Patterns can't be deleted by script, and creating or naming patterns can't be undone.
  Playlist track changes can't be undone. Pattern length can't be set (the API call isn't in
  the tested FL version).
- Channel color changes can't be undone.
- `send_melody` takes at most 127 notes, at 0.1-beat resolution, and records into the pattern.
  Use `add_notes` instead.
- The mouse tools were tested at display scalings from 100% to 225%, also with two monitors at
  different ones. FL's own GUI scaling option (other than "System") is untested. The tools read FL's
  English hint and menu texts, so other FL languages may not work.
- While FL exports, it answers no other tools. If a virus scanner protects the export folder,
  `export_audio` can't replace a file there: use a new name.
- New tools or changed tool parameters need an MCP client restart; `reload_server` only
  reloads the code of existing tools. Changes to `trigger.py` need a client restart, and
  changes to `device_test.py` need the script reloaded in FL's MIDI Settings.
- If FL Studio was opened before loopMIDI, you may need to re-enable the port in FL's MIDI
  Settings.

## Troubleshooting

- **"No MIDI output named 'loopMIDI Port'"** (the server won't start): start loopMIDI and
  create a port named `loopMIDI Port`, or set `LOOPMIDI_EXE` so the server can start it.
- **"No reply from FL Studio within …s"**: FL isn't running, or the Test Controller script
  isn't loaded on the loopMIDI input. Check MIDI Settings (input and output on the same port
  number) and reload the script there.
- **"ExportNotes didn't respond"**: run ExportNotes once by hand from the piano roll's Tools menu
  (the wrench, under Scripts), then try again. If it still fails, check that FL's
  user data folder isn't on OneDrive and that the paths match (Setup step 2).
- **"Mouse use is switched off" / "Taking focus is switched off"**: that permission is off.
  Turn it on with `set_permissions` if you want this.
- **"A full-screen app is open (…)"**: close or minimize that app, then try again.
- **"'…' is in front instead of FL Studio"**: another window came to the front while the tool
  worked. Try again.
- **"Windows didn't let FL Studio come to the front"**: Windows blocked the focus change (it
  can, while you type in another app). Try again.
- **An `add_effect` error about FL's browser and keyboard focus**: close FL's Settings window.
- **"No instrument/effect '…' in FL's plugin database"**: check the spelling (close matches
  are listed). If the plugin is new to FL, run FL's plugin scan.
- **Anything else on the FL side**: `get_fl_log` shows the FL script's output and its tracebacks.
- **A new tool or parameter doesn't show up**: restart the MCP client.

## Optional: your own FL shortcuts (keybinds)

`keyboard_listener.py` lets you bind your own key combos to the server's actions. List them in
`keybinds.py` (in FL's `Test Controller` folder), for example
`"ctrl+alt+p": ("play", {"mode": "song"})`. The `keybinds.py` in this repo is an example set.

It only hooks the keyboard while an FL Studio window is in front, and never touches the mouse.
Combos that FL already uses are switched off and reported in FL's View > Script output.

- `.venv\Scripts\python.exe keyboard_listener.py --install`: start it now and at every sign-in.
- `--stop` stops it; `--uninstall` removes it.
- Its log: `logs\keyboard_listener.log`.

## Development

- After editing `fl_bridge.py`, `flp.py`, `audio.py`, `fl_tools.py` or
  `fl-studio-script\mcp_handlers.py`, call `reload_server`. A file with a syntax error is not loaded, and the old code keeps running.
- To try a tool before restarting the client, call it from a script in the repo's venv (it
  opens its own MIDI connection):
  `.venv\Scripts\python.exe -c "import fl_tools as t; print(t.get_tempo())"`
