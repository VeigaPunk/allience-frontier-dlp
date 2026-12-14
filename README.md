# Allience Frontier DLP (`afd`)

Record what **any application** is playing on Linux, with the channels it really has. `afd` taps
a PipeWire or PulseAudio output, records it losslessly with `ffmpeg`, trims the silence around
the program, and writes an audio file that keeps the program's channel layout — stereo stays
stereo, 5.1 stays 5.1, 7.1 stays 7.1 — next to a JSON manifest that says how the sound is
distributed across the channels.

It is the reverse of [`aft`](https://github.com/VeigaPunk/allience-frontier-transcription): `aft`
plays media into a virtual microphone; `afd` records what is being played. Every change it makes
to the audio server is undone when the capture ends, also after a crash.

Works with PipeWire (through `pipewire-pulse`) and PulseAudio. Python 3.9+, standard library
only; `ffmpeg`, `ffprobe` and `pactl` do the audio work.

```sh
afd record --app firefox -o lecture.flac   # one application, until Ctrl-C
afd run -o film.flac -- mpv film.mkv       # one player, from its first sample to its last
afd toggle                                 # bind to a key: start / stop in the background
```

## Why

Screen recorders capture a stereo mix of everything. `afd` captures one program, or everything,
the way the audio server carries it, which is what you want when you:

- keep the real surround channels of a film or a game instead of a stereo fold-down;
- archive a lecture, a stream or a session while it plays, without the notification sounds;
- need to know what is actually in each channel: level, loudness, silence, duplicated channels;
- want a file that starts at the first sample of the program and ends at its last.

`afd` records PCM audio that your audio server is playing. It does not decrypt anything and does
not bypass output protection; see [Limitations](#limitations).

## Quick start

```sh
git clone https://github.com/VeigaPunk/allience-frontier-dlp
cd allience-frontier-dlp
./install.sh                  # installs ~/.local/bin/afd
                              # PREFIX=/usr/local ./install.sh for a system-wide copy
afd doctor                    # checks ffmpeg, the capture backends and the audio server
afd devices                   # sinks and playback streams with their channel layouts
afd record --app firefox      # record Firefox until Ctrl-C
```

Requirements:

- Linux with PipeWire (through `pipewire-pulse`) or PulseAudio;
- Python 3.9 or newer — no third-party Python packages;
- `ffmpeg` and `ffprobe`;
- `pactl` (package `pulseaudio-utils` on Debian, Ubuntu and Fedora, `libpulse` on Arch).

Optional: `parec` or `pw-record` as capture backends for channel layouts that ffmpeg's pulse
input cannot request exactly, and `notify-send` for desktop notifications from background
captures.

`afd record` writes a FLAC file into the current directory, named after the application, what
it was playing and the start time, and prints a summary: the file, what was captured, how much
silence was trimmed, loudness, and a table with the level and the share of the energy of every
channel. Stop it with `Ctrl-C`: the capture is finished cleanly, routing is restored, the file
is written. A second `Ctrl-C` aborts instead: routing is still restored and the lossless master
is kept, but no file is encoded.

Remove the installed copy with `./install.sh --uninstall`; your configuration is left in place.
The installer copies files and nothing else: it never edits keybindings or desktop settings.
You can also run from the checkout without installing (`bin/afd …`), or install the package
with `python3 -m pip install .`.

## Commands

| Command | What it does |
| --- | --- |
| `afd record [TARGET] [OPTIONS] [-o OUT]` | Capture in the foreground. `Ctrl-C` (or `SIGTERM`) finishes cleanly. |
| `afd run [OPTIONS] [-o OUT] -- CMD [ARG…]` | Play `CMD` into the capture sink and record until it exits. |
| `afd start [TARGET] [OPTIONS] [-o OUT]` | Same as `record`, in the background. |
| `afd stop` | Finish the background capture and print the file; repairs leftovers of a crashed one. |
| `afd toggle [TARGET] [OPTIONS]` | `stop` if a background capture is active, `start` otherwise. Bind this to a key. |
| `afd status [--json]` | `active`, `inactive` or `stale`. |
| `afd devices [--json]` | Sinks and playback streams with their channel layouts. |
| `afd doctor [--json]` | The toolchain, the usable capture backends, the audio server, and what to install. |
| `afd analyze FILE [--json]` | Channel distribution, loudness and silence of any audio file. |
| `afd trim FILE [-o OUT] [POST OPTIONS]` | Trim, select, fold or re-encode an existing audio file. |

`TARGET` chooses what is captured:

| Target | Captures |
| --- | --- |
| none | the monitor of the default sink: everything you hear |
| `--sink NAME` | the monitor of that sink |
| `--app SEL` | the playback streams matching `SEL`, and nothing else; repeatable |
| `--system` | every playback stream, by taking over the default sink |

A selector made of digits is a stream index. Anything else is a case-insensitive regular
expression searched in the application name, the binary name and the media name. `afd devices`
shows all three.

Capture options:

| Option | Effect |
| --- | --- |
| `--layout LAYOUT` | Channel layout of the capture sink: an ffmpeg name (`5.1`, `7.1`, `5.1(side)`, …) or channels such as `FL+FR+LFE`. Default: match the program. |
| `--rate HZ` | Sample rate of the capture sink. Default: match the program. |
| `--no-listen` | Do not keep the rerouted audio audible while it is captured. |
| `--listen-sink NAME` | Sink on which rerouted audio stays audible. Default: the default sink. |
| `--no-follow` | With `--app`: do not take streams that start matching later. |
| `--wait SEC` | With `--app`: wait this long for the first matching stream. |
| `--backend NAME` | `auto` (default), `ffmpeg-pulse`, `parec` or `pw-record`. |
| `--duration SEC` | Stop after this long. |
| `--stop-after-silence SEC` | Stop once audio was heard and this much silence followed. |
| `-o OUT` | Output file, or a directory for a generated name. |
| `--keep-master` | Keep the lossless master after a successful capture. |
| `--json` | Print one JSON document instead of the summary. |
| `-q`, `-v` | No summary; diagnostics and tracebacks. |

The post-processing options are listed under [Output](#output-and-manifest). `afd COMMAND
--help` shows everything a command accepts.

Exit codes:

| Code | Meaning |
| --- | --- |
| `0` | success |
| `1` | failure |
| `2` | usage error, including an output file that already exists |
| `3` | not active: `stop` with nothing to stop, `status` when the state is `inactive` or `stale` |
| `4` | the recorder did not start or died |
| `5` | a required tool is missing or the audio server cannot be reached |
| `6` | no such sink, stream or input file |
| `75` | busy: another `afd` is capturing or changing state (key repeat, for example) |

## Capture modes

```mermaid
flowchart LR
    APP[playing app] --> T{target}
    T -->|no target · --sink| MON[sink.monitor]
    T -->|--app| CS1[("afd_sink<br/>shaped like the stream")]
    T -->|--system · afd run| CS2[("afd_sink<br/>7.1, nothing mixed")]
    CS1 --> CSM[afd_sink.monitor]
    CS2 --> CSM
    CS1 -. listen .-> SPK[speakers]
    CS2 -. listen .-> SPK
    MON --> REC[recorder]
    CSM --> REC
    REC --> M[(lossless master)]
    M --> P[trim · analyze · encode]
    P --> O[audio file + manifest]
```

- **monitor** (no target, or `--sink NAME`) records the monitor of an existing sink and changes
  nothing on the server. The file holds what that device gets: every application playing there,
  in the sink's own layout. If the server already mixed a surround program down to a stereo
  sink, the missing channels are gone before `afd` sees them. This is the mode for "record what
  I hear".
- **isolate** (`--app SEL`) creates a capture sink with the channel map and the rate of the
  stream it receives, moves the matching streams onto it and records that sink. Other
  applications are not in the file. Streams that start matching later are taken too unless
  `--no-follow` is given; `--wait SEC` waits for the first one.
- **system** (`--system`) makes the capture sink the default sink and moves every playback
  stream onto it. The program is not known when the sink is created, so the sink is 7.1 with
  channel mixing off: every channel of a program up to 7.1 lands unmixed on its own position
  and the rest stay silent.
- **exec** (`afd run -- CMD`) creates the same 7.1 sink, starts `CMD` with `PULSE_SINK` pointing
  at it, and stops when `CMD` exits. Nothing else is captured, and the file starts with the
  program's first sample: `CMD` is started only once the recorder is running. The summary
  reports `CMD`'s exit status; `CMD` is stopped if `afd` is.

After a `system` or `run` capture `afd` looks at the streams it captured and keeps exactly the
channels they have: a stereo program gives a stereo file, a 5.1 program a 5.1 file. A channel
that would be dropped but carries signal is kept, with a warning. Give `--layout` to decide the
sink's layout yourself (for a program wider than 7.1, for example); then nothing is dropped.

While a program is rerouted it stays audible on your normal output (`listen`); `--no-listen`
turns that off, `--listen-sink NAME` chooses another output. When the capture ends — normally,
on an error, on `Ctrl-C` — every moved stream goes back to the sink it came from, the default
sink is restored and `afd`'s modules are unloaded, before post-processing starts.

## Surround and quality

`afd` exists to keep what was played, not to produce a pleasant stereo file.

- **Nothing is mixed on the way in.** A stereo program is never widened into synthetic centre,
  LFE or rear channels, and a 5.1 or 7.1 program is never folded down. Where a server cannot
  guarantee that — PulseAudio remixes by itself — `afd` says so in a warning.
- **The recorder asks for exactly what the tap carries**: the same sample format, rate and
  channels, so the server converts nothing. A backend that cannot request a layout exactly is
  not chosen automatically.
- **The file declares the true layout.** Channels are named, not just counted: 5.1 with rear
  channels and 5.1 with side channels are different layouts and stay different.
- **The rate is never changed** for lossless codecs, or when a lossy codec supports the source
  rate. Opus writes 48 kHz; AAC, AC-3 and E-AC-3 use the nearest rate they support. Every such
  conversion is in the manifest and reported as a warning.
- **Bit depth is reduced only on request**, or when the codec cannot hold the captured depth.
- **Trimming is sample-accurate and never removes program samples.**
- **Warnings are not hidden.** Whatever may have degraded a capture — a remixing server,
  overruns or discontinuities while recording, a rate conversion — is printed, returned in
  `--json` and written to the manifest.

The tap is behind the application: what `afd` records is what the application sent to the
server. A stream volume below 100 %, a muted stream, or loudness normalization in the player
are part of the recording.

## Output and manifest

The default output is FLAC. Post-processing options, for `record`, `run`, `start`, `toggle` and
`trim`:

| Option | Effect |
| --- | --- |
| `--codec NAME` | `flac` (default), `wav`, `wavpack`, `alac`, `opus`, `aac`, `eac3`, `ac3`. |
| `--bits N` | `16`, `24` or `32`. Default: the most the codec keeps of the capture. |
| `--bitrate RATE` | Bitrate for a lossy codec. |
| `--no-trim` | Keep the silence before and after the program. |
| `--threshold DB` | Silence is every channel below this level (default −80 dBFS). |
| `--min-silence SEC` | Shorter dips are program, not silence (default 0.2). |
| `--pad SEC` | Silence kept before and after the program (default 0.05). |
| `--split` | One file per program section. |
| `--gap SEC` | Silence that separates two sections (default 2.0). |
| `--select LAYOUT` | Keep only this layout's channels, unmixed. They must be channels the capture has. |
| `--fold` | Drop the channels that stayed silent. |
| `--downmix LAYOUT` | Mix down to this layout. The only option that mixes channels. |
| `--no-manifest` | Do not write the JSON manifest. |

`flac`, `wav`, `wavpack` and `alac` are lossless; `opus`, `aac`, `eac3` and `ac3` are not.

Where the file goes:

- `-o FILE` writes that file; a missing suffix is filled in from the codec. If it already
  exists, `afd` refuses before it captures anything.
- `-o DIRECTORY` (an existing directory, or a path ending in `/`) and no `-o` at all generate
  `<application>-<media>-<date>-<time>.<suffix>`, from the first captured stream. A generated
  name that is taken gets `-2`, `-3`, … appended. Nothing is ever overwritten.
- `--split` writes `<stem>-01<suffix>`, `<stem>-02<suffix>`, ….
- `afd trim FILE` without `-o` writes `<stem>-trimmed<suffix>` next to the input.

The recorder first writes a lossless **master** into the runtime directory
(`$XDG_RUNTIME_DIR/afd`). It is deleted after the file was written, unless `--keep-master` is
given. If anything fails after recording started — the encoder, a full disk, a killed `afd` —
the master stays, `afd` prints where, and `afd trim MASTER -o OUT` finishes the job.

The manifest is `<output>.json`; its schema is described in
[`docs/MANIFEST.md`](docs/MANIFEST.md). It records where the audio came from (mode, selectors,
the captured streams with their channel maps), how it was recorded (backend, format, rate,
channels, duration, why the recording stopped, warnings), what was trimmed, the analysis
(per-channel peak, RMS, activity and share of the energy, loudness, sections, duplicated
channels) and the output file. `afd analyze FILE` prints the same analysis for any file ffmpeg
can read.

```sh
afd record --app mpv -o film.flac               # the stream's own layout
afd record --system --split -o ~/Music/         # one file per section, generated names
afd run --codec wavpack -o game.wv -- ./game    # 7.1 sink, the channels the game has
afd record --sink alsa_output.hdmi --duration 60 --codec wav
afd trim take.caf --select 5.1 -o take.flac     # keep six channels of a wider master
afd analyze take.flac --json
```

## Hotkey

Bind a key to:

```sh
afd toggle
```

It starts a background capture with the target from your configuration, or stops the running
one and writes the file. Pressing it again while the previous press is still being handled is
safe: the second one exits with code 75 and changes nothing. A capture running in a terminal
(`afd record`, `afd run`) is never touched by `toggle`, `start` or `stop`; they report busy.

Put the target and the output directory into the configuration file so the key needs no
arguments:

```sh
AFD_APP=firefox
AFD_OUTPUT=~/Recordings/
```

With `notify-send` installed, a notification tells you when a capture started, where the file
was saved, or why the capture failed. `AFD_NOTIFY=0` turns that off.

Ready-made snippets are in [`integrations/`](integrations/): Hyprland, Sway, i3, xbindkeys (any
X11 desktop), GNOME and KDE. They use `Scroll_Lock`, so that `afd` and `aft` (which uses
`Pause`) can be bound side by side. Installing `afd` never edits your keybindings.

## Configuration

`${XDG_CONFIG_HOME:-~/.config}/afd/config`, or the file named by `$AFD_CONFIG`. Plain
`KEY=VALUE` lines, read as data — the file is never sourced or executed. `#` starts a comment,
quotes around a value are removed, a leading `~/` is expanded. An unknown key or a malformed
line is reported on every run and otherwise ignored.

A value is taken from, in rising priority: the built-in default, the configuration file, the
environment variable of the same name, the command-line option.

| Key | Option | Meaning |
| --- | --- | --- |
| `AFD_SINK` | `--sink` | Sink to monitor. |
| `AFD_APP` | `--app` | Stream selector to isolate. |
| `AFD_SYSTEM` | `--system` | `1` = capture everything. |
| `AFD_LAYOUT` | `--layout` | Capture-sink layout. |
| `AFD_RATE` | `--rate` | Capture-sink rate in Hz. |
| `AFD_NO_LISTEN` | `--no-listen` | `1` = do not keep rerouted audio audible. |
| `AFD_LISTEN_SINK` | `--listen-sink` | Sink on which rerouted audio stays audible. |
| `AFD_NO_FOLLOW` | `--no-follow` | `1` = do not take streams that match later. |
| `AFD_WAIT` | `--wait` | Seconds to wait for the first matching stream. |
| `AFD_BACKEND` | `--backend` | `auto`, `ffmpeg-pulse`, `parec` or `pw-record`. |
| `AFD_DURATION` | `--duration` | Stop after this many seconds. |
| `AFD_STOP_AFTER_SILENCE` | `--stop-after-silence` | Stop after this much silence, once audio was heard. |
| `AFD_THRESHOLD` | `--threshold` | Silence threshold in dBFS, for stopping and for trimming. |
| `AFD_NO_TRIM` | `--no-trim` | `1` = keep leading and trailing silence. |
| `AFD_MIN_SILENCE` | `--min-silence` | Seconds below which a dip is program. |
| `AFD_PAD` | `--pad` | Seconds of silence kept around the program. |
| `AFD_SPLIT` | `--split` | `1` = one file per section. |
| `AFD_GAP` | `--gap` | Seconds of silence between sections. |
| `AFD_CODEC` | `--codec` | Output codec. |
| `AFD_BITS` | `--bits` | Output bit depth. |
| `AFD_BITRATE` | `--bitrate` | Bitrate of a lossy codec. |
| `AFD_SELECT` | `--select` | Layout whose channels are kept. |
| `AFD_FOLD` | `--fold` | `1` = drop silent channels. |
| `AFD_DOWNMIX` | `--downmix` | Layout to mix down to. |
| `AFD_NO_MANIFEST` | `--no-manifest` | `1` = no manifest. |
| `AFD_OUTPUT` | `-o` | Output file or directory. |
| `AFD_KEEP_MASTER` | `--keep-master` | `1` = keep the lossless master. |
| `AFD_NOTIFY` | | `0` = no desktop notifications. |

A target on the command line replaces the configured one as a whole: `afd record --sink X`
monitors `X` even when `AFD_APP` is set. `afd run` ignores the configured target. Booleans
accept `1`/`0`, `yes`/`no`, `true`/`false` and `on`/`off`.

Read from the environment only:

| Variable | Meaning |
| --- | --- |
| `AFD_CONFIG` | Another configuration file. |
| `AFD_RUNTIME_DIR` | State directory. Default `$XDG_RUNTIME_DIR/afd`, created with mode 0700. |
| `AFD_SINK_NAME` | Name of the capture sink. Default `afd_sink`. |
| `AFD_FFMPEG`, `AFD_FFPROBE`, `AFD_PACTL`, `AFD_PAREC`, `AFD_PW_RECORD`, … | Executable to use for that tool: `AFD_` plus the tool's name in capitals. |

## How it works

1. **Tap.** `afd` asks the server for its sinks and playback streams and opens a tap for the
   target. A monitor tap changes nothing. The other modes write every change into a journal in
   the runtime directory before making it, then create the capture sink, move streams, switch
   the default sink, and loop the capture sink back to your output.
2. **Record.** The recorder captures the tap's source in the tap's own format, rate and
   channels into a lossless master that stays readable even if the recorder is killed. It
   stops on `Ctrl-C`, `afd stop`, `--duration`, `--stop-after-silence`, or when the source
   disappears.
3. **Restore.** The tap is closed: streams go back to the sink they came from, by name; the
   default sink is restored; only modules whose name and arguments are `afd`'s are unloaded.
   This happens before post-processing and on every way out.
4. **Post-process.** The master is trimmed, analyzed, reduced to the program's channels where
   the sink was wider, encoded, and described in the manifest.

`afd start` runs the same four steps in a detached worker. `afd stop` asks the worker to
finish, waits for the file and prints its path. If the worker is gone — killed, crashed, the
machine suspended at the wrong moment — `afd stop` repairs the server from the journal and from
the modules that are still loaded, and says `repaired`. `afd status` says `stale` until then,
and the next `afd start` or `afd toggle` repairs first as well.

One capture runs at a time per user. A lock that the kernel releases when its holder dies
guards the capture, so a crashed `afd` never blocks the next one, and a repair never runs
underneath a live capture.

The packages and the types they exchange are described in
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md); the contract between them and the acceptance
gates are in [`docs/CONTRACT.md`](docs/CONTRACT.md).

## App notes

- **Browsers** (Firefox, Chromium, Chrome, Brave, Edge): `afd record --app firefox`. Each tab
  that plays is a stream of its own; a selector that matches the browser takes all of them.
  To take one, use its index from `afd devices`, or a regular expression on the media name.
- **mpv**: `afd run -- mpv film.mkv` is the most exact way to capture a file's audio as mpv
  plays it. Keep mpv on the PulseAudio or PipeWire output and do not pass audio through
  (`--audio-spdif` empty); see passthrough under [Limitations](#limitations).
- **VLC**: use the PulseAudio or PipeWire output module, with S/PDIF passthrough off.
- **Games, Wine and Proton**: choose the speaker setup in the game (5.1, 7.1) and capture with
  `afd run -- ./game` or `--system`. The 7.1 capture sink is what the game sees as the output
  device, so it can play all of its channels.
- **Spotify and other streaming clients**: their loudness normalization and volume are part of
  what they play. Switch them off for the unaltered signal.
- **Flatpak and Snap applications** play through the same server and show up in `afd devices`
  like any other, as long as the sandbox has audio access.
- **Calls** (Discord, Zoom, browsers): `afd` records what an application plays, which is the
  other side of a call, not your microphone.
- **JACK applications** are not playback streams of the PulseAudio protocol, so `--app` and
  `--system` do not see them. What they play into a sink is captured by monitoring that sink.

## Limitations

More detail on each point is in [`docs/LIMITATIONS.md`](docs/LIMITATIONS.md).

- **PCM only, no DRM circumvention.** `afd` records samples the audio server plays. It does not
  decrypt, and a player that refuses to send protected audio to the server leaves nothing to
  record.
- **Bitstream passthrough is not captured.** AC-3, E-AC-3, DTS, TrueHD or Atmos sent to a
  receiver over HDMI or S/PDIF as an encoded bitstream is not PCM: the server passes it on
  without decoding it. Switch passthrough off in the player, so that it decodes to PCM
  channels, to capture them.
- **Stream volume is part of the recording.** The tap is behind the application's volume
  control. Set the application to 100 % and unmuted for a full-level capture.
- **A monitor capture records the device**, not a program: everything that plays there, in the
  sink's layout, after the server's mixing.
- **`--system` and `afd run` hold programs up to 7.1.** For a wider program give `--layout`.
- **PulseAudio remixes by itself.** On PipeWire `afd` can keep the server from mixing into the
  capture sink; on PulseAudio it cannot always, and warns when the result may be affected.
- **Real time.** A capture takes as long as the program, and a machine that cannot keep up
  loses samples; the recorder's warnings say when that happened.
- **One capture at a time.**
- **Linux only.** Other systems have no PulseAudio-compatible server to tap.

## Troubleshooting

- **Something looks missing**: run `afd doctor`. It names the tool and the package to install.
- **`afd status` says `stale`**, or the default sink is still `afd_sink` after a crash: run
  `afd stop`. It repairs the server and prints `repaired`.
- **Exit code 75**: another `afd` is capturing, or two key presses overlapped. `afd status`
  tells which.
- **Exit code 6**: the sink or stream does not exist. Compare your selector with `afd devices`;
  for an application that has not started playing yet, add `--wait 30`.
- **The file is silent or the capture never starts trimming**: check that the application plays
  to the sink you tapped, is not muted, and is not using bitstream passthrough.
- **A surround program came out stereo**: in monitor mode the file has the sink's layout, and a
  stereo output device gets a stereo mix. Capture with `--app`, `--system` or `afd run`, and
  make sure the player itself is set to output surround.
- **The file has more channels than the program**: `afd` kept a channel because it carried
  signal; the warning names it. `--select LAYOUT` forces a layout, `--fold` drops whatever is
  silent.
- **No sound while capturing**: you passed `--no-listen`, or the output you listen on is not
  the default sink; name it with `--listen-sink`.
- **`refusing to overwrite`**: choose another `-o`, or a directory to get a generated name.
- **A background capture failed**: the notification and `afd stop` give the reason; the
  worker's log is `worker-*.log` in the runtime directory. An unfinished capture leaves
  `master-*.caf` there: `afd trim master-….caf -o OUT.flac` turns it into a file.
- **Warnings about remixing or resampling**: the server changed the audio before `afd` got it.
  `--layout` and `--rate` pin the capture sink to the program's layout and rate.

## Development

```sh
tests/run.sh                                 # hermetic suite: no audio server, no media files
python3 -m unittest discover -s tests -t .   # the same, without the wrapper
AFD_LIVE=1 tests/run.sh                      # plus the live end-to-end tests
shellcheck install.sh bin/afd integrations/gnome.sh tests/run.sh
```

The hermetic suite needs no audio server: the server and the external tools are replaced by
mocks, and every signal is synthesized with ffmpeg `lavfi`. The repository holds no media
files. The suite has to pass on Python 3.9 and on the current Python.

The live tests need `ffmpeg` and a PipeWire installation. With `AFD_LIVE=1` they start a
PipeWire graph of their own — `pipewire`, `wireplumber` and `pipewire-pulse` in a private
runtime directory, without hardware and without a session bus — and run every capture mode
against it, so they cannot touch the audio of the desktop they run on.
`AFD_LIVE_SERVER=session` runs them on your own server instead, on null sinks only and
without the tests that take over the default sink. `AFD_TEST_SCRATCH` names the directory for
temporary files.

| Path | Contents |
| --- | --- |
| `afd/contracts.py`, `afd/formats.py` | Types, errors and exit codes shared by all packages; channel, layout and sample-format tables. |
| `afd/server/` | Sinks and streams, taps, the journal, restore and repair. |
| `afd/capture/` | Toolchain probe and the recorder backends. |
| `afd/post/` | Trim, analysis, channel selection, encoding, manifest. |
| `afd/cli.py`, `afd/runner.py` | Options, summaries, and the one place that runs a capture from tap to file. |
| `afd/session.py`, `afd/config.py` | Background captures (`start`, `stop`, `toggle`, `status`) and the configuration file. |
| `docs/` | Contract, architecture, limitations, manifest schema. |
| `integrations/` | Hotkey snippets. |

## License

MIT © 2026 VeigaPunk
