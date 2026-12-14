# device_test.py
# name=Test Controller

import transport
import midi
import channels
import general
import device
import mixer
import time
import sys
import json

# --- Script output forwarding ---------------------------------------------
# Every print() also goes to the MCP server as SysEx over the loopMIDI port, so
# the server can read this script's output (its get_fl_log tool). Frame format,
# shared with fl_bridge.py:
#   F0 7D <type> <msg id> <chunk hi> <chunk lo> <count hi> <count lo> <payload> F7
# 7D is the MIDI "non-commercial" manufacturer ID; the payload is a chunk of
# ASCII JSON, and the server joins a message's chunks before parsing.
SYSEX_ID = 0x7D
SYSEX_LOG = 0x01      # FL -> server: a print() line
SYSEX_REPLY = 0x02    # FL -> server: {"id", "ok", "result" | "error"}
SYSEX_REQUEST = 0x10  # server -> FL: {"id", "cmd", "args"}
SYSEX_CHUNK_SIZE = 200
_sysex_msg_id = 0
_builtin_print = print

def send_sysex(msg_type, obj):
    global _sysex_msg_id
    payload = json.dumps(obj).encode("ascii")  # json escapes non-ASCII, keeping every byte 7-bit
    chunks = [payload[i:i + SYSEX_CHUNK_SIZE] for i in range(0, len(payload), SYSEX_CHUNK_SIZE)] or [b""]
    count = len(chunks)
    _sysex_msg_id = (_sysex_msg_id + 1) & 0x7F
    for index, chunk in enumerate(chunks):
        header = bytes([0xF0, SYSEX_ID, msg_type, _sysex_msg_id,
                        index >> 7, index & 0x7F, count >> 7, count & 0x7F])
        device.midiOutSysex(header + chunk + bytes([0xF7]))

def print(*args, sep=" ", end="\n", **kwargs):
    _builtin_print(*args, sep=sep, end=end, **kwargs)
    try:
        if device.isAssigned():
            send_sysex(SYSEX_LOG, sep.join(str(a) for a in args))
    except Exception as e:
        _builtin_print(f"(log forwarding failed: {type(e).__name__}: {e})")

# --- MCP server requests -----------------------------------------------------
# The server sends JSON requests as SysEx (same framing); each is answered with
# one SysEx reply. Our own log lines and replies also loop back in on the same
# loopMIDI port, so only SYSEX_REQUEST messages are acted on.
_partial_requests = {}  # msg id -> {chunk index: bytes}

def OnSysEx(event):
    data = bytes(event.sysex or b"")
    if data[:1] == b"\xf0":
        data = data[1:]
    if data[-1:] == b"\xf7":
        data = data[:-1]
    if len(data) < 7 or data[0] != SYSEX_ID:
        return
    event.handled = True
    if data[1] != SYSEX_REQUEST:
        return
    msg_id = data[2]
    index = (data[3] << 7) | data[4]
    count = (data[5] << 7) | data[6]
    if index == 0:
        _partial_requests[msg_id] = {}  # message ids wrap around; drop any stale leftovers
    chunks = _partial_requests.setdefault(msg_id, {})
    chunks[index] = data[7:]
    if len(chunks) < count:
        return
    del _partial_requests[msg_id]
    handle_request(json.loads(b"".join(chunks[i] for i in range(count)).decode("ascii")))

def handle_request(request):
    try:
        cmd = request["cmd"]
        handler = reload_handlers if cmd == "reload_handlers" else mcp_handlers.REQUEST_HANDLERS[cmd]
        reply = {"id": request["id"], "ok": True, "result": handler(**request.get("args", {}))}
    except Exception as e:
        reply = {"id": request.get("id"), "ok": False, "error": f"{type(e).__name__}: {e}"}
    send_sysex(SYSEX_REPLY, reply)

# The request handlers live in mcp_handlers.py next to this script, so the
# server can reload them (the "reload_handlers" request) without reopening
# MIDI Settings. Changes to this file itself still need a manual reload.
try:
    import mcp_handlers
except ImportError:
    # FL normally puts this script's folder on the import path; add it if not
    import os
    sys.path.insert(0, os.path.expanduser(os.path.join(
        "~", "Documents", "Image-Line", "FL Studio", "Settings", "Hardware", "Test Controller")))
    import mcp_handlers

def reload_handlers():
    import importlib
    importlib.reload(mcp_handlers)
    return f"Reloaded mcp_handlers ({len(mcp_handlers.REQUEST_HANDLERS)} commands)"

# send_melody's transfer (OnMidiMsg): note 0 starts it, then the note count, then 6 values a note
receiving_mode = False
note_count = 0
midi_data = []
midi_notes_array = []
tempo_msb = 0  # CC 113's value, until CC 114 applies the tempo

def OnInit():
    """Called when FL Studio loads the script"""
    print("MCP Test Controller script loaded")

def OnDeInit():
    """Called when FL Studio unloads the script"""
    print("MCP Test Controller script unloaded")

def change_tempo(bpm):
    """
    Change the tempo in FL Studio to the specified BPM value

    Args:
        bpm (float): The desired tempo in beats per minute
    """
    # FL Studio stores tempo as BPM * 1000
    tempo_value = int(bpm * 1000)

    # Use processRECEvent to set the tempo
    # REC_Tempo is the event ID for tempo
    # REC_Control | REC_UpdateControl flags ensure the value is set and the UI updates
    general.processRECEvent(
        midi.REC_Tempo,
        tempo_value,
        midi.REC_Control | midi.REC_UpdateControl
    )

def OnMidiMsg(event, timestamp=0):
    """Called when a processed MIDI message is received: the tempo CCs and send_melody's notes"""
    global receiving_mode, note_count, midi_data, midi_notes_array, tempo_msb

    # Tempo change: CC 113 = BPM high 7 bits, CC 114 = BPM low 7 bits (applies it)
    if event.status >= midi.MIDI_CONTROLCHANGE and event.status < midi.MIDI_CONTROLCHANGE + 16:
        if event.data1 == 113:
            tempo_msb = event.data2
            event.handled = True
            return
        if event.data1 == 114:
            bpm = (tempo_msb << 7) | event.data2
            tempo_msb = 0
            bpm = max(20, min(bpm, 999))
            change_tempo(bpm)
            print(f"Tempo changed to {bpm} BPM")
            event.handled = True
            return
        # Tempo request: reply with BPM * 10 as CC 116 (high 7 bits) + CC 117 (low 7 bits)
        if event.data1 == 115:
            tempo_x10 = int(round(mixer.getCurrentTempo() / 100))
            device.midiOutMsg(midi.MIDI_CONTROLCHANGE, 0, 116, (tempo_x10 >> 7) & 0x7F)
            device.midiOutMsg(midi.MIDI_CONTROLCHANGE, 0, 117, tempo_x10 & 0x7F)
            print(f"Sent current tempo: {tempo_x10 / 10} BPM")
            event.handled = True
            return
        # Our own tempo replies loop back in on the same port; ignore them
        if event.data1 in (116, 117):
            event.handled = True
            return

    # Only process Note On messages with velocity > 0
    if event.status >= midi.MIDI_NOTEON and event.status < midi.MIDI_NOTEON + 16 and event.data2 > 0:
        note_value = event.data1

        # Toggle receiving mode with note 0
        if note_value == 0 and not receiving_mode:
            receiving_mode = True
            print("Started receiving MIDI notes")
            midi_data = []
            note_count = 0
            midi_notes_array = []
            event.handled = True
            return

        # Only process further messages if in receiving mode
        if not receiving_mode:
            return

        # Second message is the note count
        if note_count == 0:
            note_count = note_value
            print(f"Expecting {note_count} notes")
            event.handled = True
            return

        # All subsequent messages are MIDI values (6 per note)
        midi_data.append(note_value)

        # Process completed notes (every 6 values)
        if len(midi_data) >= 6 and len(midi_data) % 6 == 0:
            # Process the last complete note
            i = len(midi_data) - 6
            note = midi_data[i]
            velocity = midi_data[i+1]
            length_whole = midi_data[i+2]
            length_decimal = midi_data[i+3]
            position_whole = midi_data[i+4]
            position_decimal = midi_data[i+5]

            # Calculate full values
            length = length_whole + (length_decimal / 10.0)
            position = position_whole + (position_decimal / 10.0)

            # Add to notes array
            midi_notes_array.append((note, velocity, length, position))
            print(f"Added note: note={note}, velocity={velocity}, length={length:.1f}, position={position:.1f}")
            print(f"Current array size: {len(midi_notes_array)}")

            if len(midi_notes_array) >= note_count or note_value == 127:
                print(f"Received all {len(midi_notes_array)} notes or termination signal")
                receiving_mode = False

                # Only process if we have actual notes
                if midi_notes_array:
                    # Print all collected notes
                    print(f"Collected {len(midi_notes_array)} notes:")
                    for i, (note, vel, length, pos) in enumerate(midi_notes_array):
                        print(f"  Note {i+1}: note={note}, velocity={vel}, length={length:.1f}, position={pos:.1f}")

                    print("\nFinal array:")
                    print(midi_notes_array)

                    # Process the notes using the record_notes_batch function
                    record_notes_batch(midi_notes_array)

                event.handled = True
                return

def record_notes_batch(notes_array):
    """
    Records a batch of notes to FL Studio, handling simultaneous notes properly

    Args:
        notes_array: List of tuples, each containing (note, velocity, length_beats, position_beats)
    """
    # Sort notes by their starting position
    sorted_notes = sorted(notes_array, key=lambda x: x[3])

    # Group notes by their starting positions
    position_groups = {}
    for note in sorted_notes:
        position = note[3]  # position_beats is the 4th element (index 3)
        if position not in position_groups:
            position_groups[position] = []
        position_groups[position].append(note)

    # Process each position group
    positions = sorted(position_groups.keys())
    for position in positions:
        notes_at_position = position_groups[position]

        # Find the longest note in this group to determine recording length
        max_length = max(note[2] for note in notes_at_position)

        # Make sure transport is stopped first
        if transport.isPlaying():
            transport.stop()

        # Get the current channel
        channel = channels.selectedChannel()

        # Get the project's PPQ (pulses per quarter note)
        ppq = general.getRecPPQ()

        # Calculate ticks based on beats
        position_ticks = int(position * ppq)

        # Set playback position
        transport.setSongPos(position_ticks, 2)  # 2 = SONGLENGTH_ABSTICKS

        # Toggle recording mode if needed
        if not transport.isRecording():
            transport.record()

        print(f"Recording {len(notes_at_position)} simultaneous notes at position {position}")

        # Start playback to begin recording
        transport.start()

        # Record all notes at this position simultaneously
        for note, velocity, _, _ in notes_at_position:
            channels.midiNoteOn(channel, note, velocity)

        tempo = mixer.getCurrentTempo() / 1000  # FL gives BPM * 1000
        print(f"Using tempo: {tempo} BPM")

        # Calculate the time to wait in seconds based on the longest note
        seconds_to_wait = (max_length * 60) / tempo

        print(f"Waiting for {seconds_to_wait:.2f} seconds...")

        # Wait the calculated time
        time.sleep(seconds_to_wait)

        # Send note-off events for all notes
        for note, _, _, _ in notes_at_position:
            channels.midiNoteOn(channel, note, 0)

        # Stop playback
        transport.stop()

        # Exit recording mode if it was active
        if transport.isRecording():
            transport.record()

        # Small pause between recordings to avoid potential issues
        time.sleep(0.2)

    print("All notes recorded successfully")

    # Return to beginning
    transport.setSongPos(0, 2)
