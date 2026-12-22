# Limitations

`afd` records the PCM audio that a Linux audio server is playing. Everything below follows from
that position in the signal path. The interfaces are described in [`CONTRACT.md`](CONTRACT.md),
the structure in [`ARCHITECTURE.md`](ARCHITECTURE.md).

## Platform

- **Linux only.** `afd` talks to the server through the PulseAudio protocol and `pactl`:
  PulseAudio itself, or PipeWire through `pipewire-pulse`.
- **The application has to play through that server.** A program that opens an ALSA hardware
  device directly, or uses an exclusive output, never sends its samples to the server. No
  mode can capture it.
- **JACK clients are not playback streams.** `--app` and `--system` work on the playback
  streams of the PulseAudio protocol. What a JACK client plays into a sink can be recorded by
  monitoring that sink.
- **`afd run` can only redirect a program that lets the server choose its output.** It sets
  `PULSE_SINK` and `PIPEWIRE_NODE` for the command. A program that names its output device
  itself, or opens an ALSA hardware device, plays where it always does, and the capture is
  silent.
- **One capture at a time**, per user. A second one is refused with exit code 75.
- **Background captures belong to the login session.** Their state is in
  `$XDG_RUNTIME_DIR/afd` and ends with the session. `afd start` is not a system service.

## Protected content

`afd` is not a DRM circumvention tool. It records what the server plays and nothing else: it
does not decrypt streams, hook into applications or read from a driver. A service or a player
that refuses to send protected audio to the server leaves nothing to record. Record only what
you are allowed to record.

## Bitstream passthrough

AC-3, E-AC-3, DTS, TrueHD and Atmos can be sent to a receiver over HDMI or S/PDIF as an
**encoded bitstream**. The player does not decode the audio then, and what it hands to the
device is not PCM: there are no channels to record.

No backend can change that. To capture such a program, switch passthrough off in the player
("bitstream", "passthrough", "S/PDIF output") so that it decodes the track itself and plays
PCM channels. Those are captured like any other surround program.

## Volume, mute and processing in the application

The tap is behind the application. What it sends to the server is what is recorded:

- the stream's volume and mute state are part of the signal — a stream at 50 % is recorded at
  half level, a muted stream as silence;
- loudness normalization, ReplayGain, an equalizer or a "night mode" in the player are already
  applied.

Set the application to 100 %, unmuted, with the processing you do not want switched off. `afd`
changes no levels; a capture that is too quiet stays too quiet, and one that clips stays
clipped.

## Monitor captures record a device

Without a target, or with `--sink`, `afd` records the monitor of an existing sink and changes
nothing on the server. The file is what that device gets:

- every application playing there is in it, including notification sounds;
- it has the sink's layout, after the server mixed each stream to it. A surround program
  played to a stereo device is already stereo there, and the lost channels cannot be
  recovered.

Use `--app`, `--system` or `afd run` to record a program rather than a device.

## Channel layouts

- **`--app` shapes the capture sink like the stream it receives**, the widest one when several
  match. A stream that starts matching later with channels that sink does not have is mixed
  into the sink's channels by the server; the tap warns and names the `--layout` that would
  hold it.
- **`--system` and `afd run` hold programs up to 7.1.** Their sink is created before the
  program exists, as 7.1, and the channels the program lacks are left out afterwards. A
  program with channels 7.1 does not have (height channels, for example) is mixed into the
  sink's channels by the server, with a warning; give `--layout` with its layout.
- **Leaving channels out depends on what the server reports.** `afd` keeps the channels of the
  streams the tap captured. If a channel outside that set carries signal after all, it is
  kept and the file has the full layout of the capture, with a warning; `--select` or `--fold`
  on the kept master then decide by hand.
- **A stream that starts already upmixed on the capture sink is recorded widened for its first
  10–21 ms.** PipeWire widens a stream inside the stream itself. `afd` switches that off
  before it moves a stream, but a stream that is born on the capture sink — every stream of
  an `afd run` program, and streams that start during a `--system` capture — has already
  played for 10 to 21 ms when `afd` gets to it. This only happens when PipeWire is configured
  to upmix (`channelmix.upmix-method` other than `none`). The tap warns, and because the
  synthesized channels carried signal, the file keeps the full 7.1 layout. `--layout` with the
  program's layout makes the sink as wide as the program, so there is nothing to upmix to.
  Without `pw-dump` and `pw-cli` the upmixing cannot be switched off at all, and the tap says
  so.
- **A mono program on the 7.1 sink comes out as two identical channels.** PipeWire plays a mono
  stream on both front channels at full level. `afd` keeps those two, and the summary says
  why. `--layout mono` makes the sink mono and the file one channel. Mixing the two channels
  down afterwards (`--downmix mono`) is not the same: the sum is 3 dB louder than the program.
- **PulseAudio remixes by itself, and is untested.** PulseAudio mixes every stream to its
  sink's channels and has no switch for that. There `--system` shapes its sink like the
  default output and `afd run` uses a stereo sink, a program with another layout is folded or
  widened, and the tap warns. `--layout` with the program's layout is required for surround.
  `afd` was built and measured on PipeWire; its PulseAudio paths have only been run against a
  mock server.
- **Channel positions without an ffmpeg name** (auxiliary positions of some devices) cannot be
  labelled; a sink or stream that has them reports no channels, and the server maps them by
  its own rules.
- **Not every recorder can request every layout.** ffmpeg's pulse input names no channels, so
  it is used only where libpulse hands it exactly the requested ones: mono, stereo and 5.1,
  and 7.1 with libpulse 17. Everything else — 5.1(side), for example — needs `parec` or
  `pw-record`. When no usable backend is installed the capture fails with exit code 5 instead
  of writing a mislabelled file. `afd doctor` lists the backends.

## Sample rate and bit depth

- **PipeWire resamples whatever is not at the graph's rate.** It does so inside the stream,
  before any sink, so no capture sink can prevent it: a 44.1 kHz program on a graph running at
  48 kHz is recorded at 48 kHz, already resampled by the server. The tap warns for every such
  stream. A program is carried unresampled only at a rate the graph may switch to
  (`default.clock.allowed-rates` in PipeWire's configuration). `--rate` sets the capture
  sink's rate; a rate the graph does not run at adds a second conversion, and the tap warns.
- What `afd` itself does: the rate is never changed for lossless codecs, or when a lossy codec
  supports the source rate. Opus writes 48 kHz; AAC, AC-3 and E-AC-3 use the nearest rate they
  support. Each such conversion is recorded in the manifest and reported as a warning.
- **PipeWire carries 32-bit float**, so that is the captured format there, whatever the program
  played. WAV and WavPack store it unchanged. FLAC and ALAC hold integers: they get 24 bits
  with dither unless `--bits` says otherwise, and the manifest notes the conversion
  (`output.notes`). A 16- or 24-bit program loses nothing audible by that, but the file is not
  bit-identical to the float capture; choose `--codec wav` or `wavpack` when it has to be.
- Float samples above full scale are legal in the capture and are kept by WAV and WavPack in
  float; integer formats clip them, and the manifest counts them.

## Disk space

The master is uncompressed and is recorded into the output directory: 8 channels of 32-bit
float at 48 kHz, the 7.1 sink of `--system` and `afd run`, are 5.5 GB per hour, a stereo
capture 1.4 GB per hour. It is removed once the output is written. A disk that fills up ends
the recording; what was recorded until then stays in the master.

## Trimming and splitting

Silence is every channel below the threshold (`--threshold`, −80 dBFS by default) for at least
`--min-silence`. The silence before and after the program is removed except for `--pad`;
`--split` cuts at silences of at least `--gap`.

- Trimming never removes a sample above the threshold, but it cannot tell an intentional
  quiet opening below the threshold from silence. Lower the threshold, or use `--no-trim`.
- A long quiet passage splits a program in two. Raise `--gap`.
- Silence shorter than `--min-silence` is never removed, also at the start and the end of a
  recording. `afd run` records enough silence around its program for both ends to be found.
  A capture you start and stop yourself begins and ends where you did that; with
  `--stop-after-silence` shorter than `--min-silence` the final silence stays in the file.
- A player decides what it plays at the end of a file. In our measurements `paplay`, `pw-play`
  and `mpv --ao=pulse` played a file to its last sample, while mpv 0.41 with its PipeWire
  output and `ffplay` stopped 37 ms early; `afd` records what reaches the server.
- A noise floor above the threshold is program: nothing is trimmed.

## Codecs

- `flac` (default), `wav`, `wavpack` and `alac` are lossless. Use one of them for anything you
  want to keep or process further.
- `opus`, `aac`, `eac3` and `ac3` discard information.
- Not every codec can carry every layout: ALAC has no ordinary 7.1 (only 7.1(wide)), AC-3 and
  E-AC-3 end at 5.1, FLAC at eight channels. A layout the chosen codec cannot hold is refused
  with the list of lossless codecs that can; it is never remixed to fit. The table is in the
  README.
- `afd` writes its own manifest and the tags given with `--tag`, no others: titles, cover art
  and other metadata of the source are not part of the audio the server plays.

## Real time

A capture takes as long as the program. If the machine cannot keep up — heavy load, a stalled
disk, a suspend — samples are lost between the server and the recorder. The recorder reports
overruns and discontinuities it sees as warnings; it cannot put the samples back.

## Interrupted captures

- The first `Ctrl-C` (or `SIGTERM`, `SIGHUP`) finishes the capture and writes the file. A
  second `Ctrl-C` aborts without encoding; the master is kept.
- `SIGKILL`, a crash or a power loss cannot be handled at that moment. The server may be left
  with `afd`'s capture sink, a moved stream or a changed default sink; `afd status` says
  `stale`, and `afd stop` — or the next `afd start` — repairs it from the journal.
- The master of an unfinished capture stays in the output directory as
  `afd-master-<date>-<time>-<id>.caf` and can be turned into a file with `afd trim`. It is
  readable up to the moment the recorder stopped.
- A stop while `afd` is still waiting for its target (`--wait`) ends the capture at once;
  nothing was recorded and no file is written.

## What afd is not

- Not an extractor: a lossless capture is what the server played, not the bytes of the
  original track. To copy a track out of a file, use a demuxer.
- Not an editor: no noise reduction, equalization, normalization or tagging.
- Not a microphone recorder: it taps what is played, not what is picked up.
- Not a sandbox: the command given to `afd run` runs with your rights.
