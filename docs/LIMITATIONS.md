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

- **`--app` shapes the capture sink like the stream it receives.** A stream that starts
  matching later with a different layout goes to the same sink; the tap reports what that may
  have done to it.
- **`--system` and `afd run` hold programs up to 7.1.** Their sink is created before the
  program exists, as 7.1 with channel mixing off, and the channels the program lacks are
  dropped afterwards. A program with more channels than 7.1, or with channels 7.1 does not
  have (height channels, for example), needs `--layout`.
- **Dropping channels depends on what the server reports.** `afd` keeps the channels of the
  streams the tap captured. If a channel outside that set carries signal after all, it is
  kept and the file has the full layout of the capture, with a warning; `--select` or `--fold`
  then decide by hand.
- **PulseAudio remixes by itself.** Where the server cannot be kept from mixing a stream into
  the capture sink, the tap says so in a warning, and the channels in the file may be the
  server's mix rather than the program's own.
- **Channel positions without an ffmpeg name** (auxiliary positions of some devices) cannot be
  labelled; a sink or stream that has them reports no channels.
- **Not every recorder can request every layout.** ffmpeg's pulse input names no channels, so
  it is used only for layouts it records unmixed and labels correctly; the others need `parec`
  or `pw-record`. When no usable backend is installed the capture fails with exit code 5
  instead of writing a mislabelled file. `afd doctor` lists the backends.

## Sample rate and bit depth

- The rate is never changed for lossless codecs, or when a lossy codec supports the source
  rate. Opus writes 48 kHz; AAC, AC-3 and E-AC-3 use the nearest rate they support. Each such
  conversion is recorded in the manifest and reported as a warning.
- Bit depth is reduced only on request (`--bits`) or when the codec cannot hold the captured
  depth.
- Both describe what `afd` does to the capture. The server may have resampled a stream before
  the tap, when the stream's rate is not the rate of the sink it plays to. `--rate` sets the
  capture sink's rate.

## Trimming and splitting

Silence is every channel below the threshold (`--threshold`, −80 dBFS by default) for at least
`--min-silence`. The silence before and after the program is removed except for `--pad`;
`--split` cuts at silences of at least `--gap`.

- Trimming never removes a sample above the threshold, but it cannot tell an intentional
  quiet opening below the threshold from silence. Lower the threshold, or use `--no-trim`.
- A long quiet passage splits a program in two. Raise `--gap`.
- A noise floor above the threshold is program: nothing is trimmed.

## Codecs

- `flac` (default), `wav`, `wavpack` and `alac` are lossless. Use one of them for anything you
  want to keep or process further.
- `opus`, `aac`, `eac3` and `ac3` discard information, and not every codec can carry every
  channel layout, depth or rate.
- `afd` writes its own manifest and no tags: titles, cover art and other metadata of the
  source are not part of the audio the server plays.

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
- The master of an unfinished capture stays in the runtime directory as `master-<id>.caf` and
  can be turned into a file with `afd trim`. The runtime directory is cleared at logout, so do
  that before logging out.

## What afd is not

- Not an extractor: a lossless capture is what the server played, not the bytes of the
  original track. To copy a track out of a file, use a demuxer.
- Not an editor: no noise reduction, equalization, normalization or tagging.
- Not a microphone recorder: it taps what is played, not what is picked up.
- Not a sandbox: the command given to `afd run` runs with your rights.
