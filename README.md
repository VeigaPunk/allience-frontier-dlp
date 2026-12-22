# Allience Frontier DLP (`afd`)

Record what **any application** is playing on Linux, with the channels it really has. `afd` taps
a PipeWire or PulseAudio output, records it losslessly with `ffmpeg`, trims the silence around
the program, and writes an audio file that keeps the program's channel layout — stereo stays
stereo, 5.1 stays 5.1, 7.1 stays 7.1 — next to a JSON manifest that says how the sound is
distributed across the channels.

It is the reverse of [`aft`](https://github.com/VeigaPunk/allience-frontier-transcription): `aft`
plays media into a virtual microphone; `afd` records what is being played. Every change it makes
to the audio server is undone when the capture ends, also after a crash.

Built and tested on PipeWire (through `pipewire-pulse`); it also speaks to PulseAudio, with the
limits listed [below](#limitations). Python 3.9+, standard library only; `ffmpeg`, `ffprobe`
and `pactl` do the audio work.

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
afd doctor                    # the tools, the capture backends, the audio server
afd devices                   # sinks and playback streams with their channel layouts
afd record --app firefox      # record Firefox until Ctrl-C
```

Requirements:

- Linux with PipeWire (and `pipewire-pulse`) or PulseAudio;
- Python 3.9 or newer — no third-party Python packages;
- `ffmpeg` and `ffprobe`;
- `pactl` (package `pulseaudio-utils` on Debian, Ubuntu and Fedora, `libpulse` on Arch).

Optional tools, used when they are installed (`afd doctor` lists what is missing and what for):

| Tool | Used for |
| --- | --- |
| `parec`, `pw-record` | Capture backends for channel layouts that ffmpeg's pulse input cannot request by name. |
| `pw-dump`, `pw-cli` | On PipeWire: seeing and switching off the upmixing of a captured stream. |
| `pw-metadata` | On PipeWire: reading the sample rates the graph runs at. |
| `notify-send` | Desktop notifications from background captures. |

`afd record` writes a FLAC file into the current directory, named after the application, what
it was playing and the start time, and prints a summary: what was captured, the file and its
format, how much silence was trimmed, loudness, and a table with the level and the share of
the energy of every channel. Stop it with `Ctrl-C`: the capture is finished cleanly, routing
is restored, the file is written. A second `Ctrl-C` while it is still recording aborts
instead: routing is restored all the same and the lossless master is kept, but no file is
encoded.

Background use:

```sh
afd start --system            # record everything; returns at once
afd status                    # active | inactive | stale
afd stop                      # finish, print the file, restore the server
```

Remove the installed copy with `./install.sh --uninstall`; your configuration is left in place.
`--dry-run` shows what installing or removing would change, and `./install.sh --check` tells
whether the installed copy is the one of this checkout (exit 1 when it is not).
The installer copies files and nothing else: it never edits keybindings or desktop settings.
You can also run from the checkout without installing (`bin/afd …`), or install the package
with pip, for example into a virtual environment (`pip install .`).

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
| `afd doctor [--json]` | The tools, the usable capture backends, the audio server, and what to install. |
| `afd analyze FILE [--json]` | Channel distribution, loudness and silence of any audio file. |
| `afd verify FILE… [--json]` | Check outputs against the size and SHA-256 in their manifests. |
| `afd trim FILE [-o OUT] [POST OPTIONS]` | Trim, select, fold, mix down or re-encode an existing audio file. |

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
| `--rate HZ` | Sample rate of the capture sink. Default: the rate the server carries the program at. |
| `--no-listen` | Do not keep the rerouted audio audible while it is captured. |
| `--listen-sink NAME` | Sink on which rerouted audio stays audible. Default: the default sink. |
| `--no-follow` | With `--app`: do not take streams that start matching later. |
| `--wait SEC` | With `--app`: wait this long for the first matching stream. |
| `--backend NAME` | `auto` (default), `ffmpeg-pulse`, `parec` or `pw-record`. |
| `--duration SEC` | Stop after this long. |
| `--stop-after-silence SEC` | Stop once audio was heard and this much silence followed. Shorter than `--min-silence`, that silence stays in the file. |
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
| `1` | failure, or a capture that was stopped before it produced a file |
| `2` | usage error, including an output file that already exists |
| `3` | not active: `stop` with nothing to stop, `status` when the state is `inactive` or `stale` |
| `4` | the recorder did not start or died; the `run` command could not be started |
| `5` | a required tool is missing or the audio server cannot be reached |
| `6` | no such sink, stream or input file; a recording that holds no program |
| `75` | busy: another `afd` is capturing or changing state (key repeat, for example) |

## Capture modes

```mermaid
flowchart LR
    APP[playing app] --> T{target}
    T -->|no target · --sink| MON[sink.monitor]
    T -->|--app| CS1[("afd_sink<br/>shaped like the stream")]
    T -->|--system · afd run| CS2[("afd_sink<br/>7.1, nothing mixed in")]
    CS1 --> CSM[afd_sink.monitor]
    CS2 --> CSM
    CS1 -. listen .-> SPK[speakers]
    CS2 -. listen .-> SPK
    MON --> REC[recorder]
    CSM --> REC
    REC --> M[(CAF master)]
    M --> P[trim · analyze · keep the program's channels · encode]
    P --> O[audio file + manifest]
```

- **monitor** (no target, or `--sink NAME`) records the monitor of an existing sink and changes
  nothing on the server. The file holds what that device gets: every application playing there,
  in the sink's own layout. If the server already mixed a surround program down to a stereo
  sink, the missing channels are gone before `afd` sees them. This is the mode for "record what
  I hear".
- **isolate** (`--app SEL`) creates a capture sink with the channel map of the stream it
  receives, moves the matching streams onto it and records that sink. Other applications are
  not in the file. Streams that start matching later are taken too unless `--no-follow` is
  given; `--wait SEC` waits for the first one. When several streams match, the sink is shaped
  like the widest.
- **system** (`--system`) makes the capture sink the default sink and moves every playback
  stream onto it. The program is not known when the sink is created, so the sink is 7.1: every
  channel of a program up to 7.1 lands on its own position and the rest stay silent.
- **exec** (`afd run -- CMD`) creates the same 7.1 sink, starts `CMD` so that it plays into it,
  and stops when `CMD` exits. Nothing else is captured, and the file is the program from its
  first sample to its last: `CMD` is started only once the recorder is running, and a moment
  of silence is recorded before it starts and after it exits, so that trimming finds both
  ends. The summary reports `CMD`'s exit status; `CMD` is stopped if `afd` is. `CMD` is pointed at the sink through `PULSE_SINK`
  and `PIPEWIRE_NODE`, which covers programs that use the PulseAudio protocol and programs
  that talk to PipeWire directly.

A stream narrower than the 7.1 sink must not be widened on its way in. PipeWire does that
conversion inside each stream, so `afd` switches upmixing off on every stream it captures that
has fewer channels than the sink, and switches it back on when the capture ends.

After a `system` or `run` capture `afd` looks at the streams it captured and keeps exactly the
channels they have: a stereo program gives a stereo file, a 5.1 program a 5.1 file. A channel
that would be left out but carries signal is kept — the file then has the full 7.1 layout and a
warning names the channel. Give `--layout` to decide the sink's layout yourself; then nothing
is left out.

While a program is rerouted it stays audible on your normal output (`listen`); `--no-listen`
turns that off, `--listen-sink NAME` chooses another output. When the capture ends — normally,
on an error, on `Ctrl-C` — every moved stream goes back to the sink it came from, the default
sink is restored and `afd`'s modules are unloaded, before post-processing starts.

## Surround and quality

`afd` exists to keep what was played, not to produce a pleasant stereo file.

- **Nothing is mixed on the way in.** A stereo program is never widened into synthetic centre,
  LFE or rear channels, and a 5.1 or 7.1 program is never folded down. Where that cannot be
  guaranteed, `afd` says so in a warning; the cases are listed under
  [Limitations](#limitations).
- **The recorder asks for exactly what the tap carries**: the same sample format, rate and
  channels, by name, so the server converts nothing. `--backend auto` uses ffmpeg's pulse
  input where the installed libpulse hands it exactly those channels (stereo and 5.1, and 7.1
  with libpulse 17), and `parec` or `pw-record`, which can name each channel, for every other
  layout. A backend that would get the channels remixed is never chosen, and refused when
  forced.
- **The file declares the true layout.** Channels are named, not just counted: 5.1 with rear
  channels (`5.1`) and 5.1 with side channels (`5.1(side)`) are different layouts and stay
  different.
- **The rate is never changed** for lossless codecs, or when a lossy codec supports the source
  rate. Opus writes 48 kHz; AAC, AC-3 and E-AC-3 use the nearest rate they support.
- **Bit depth is reduced only on request**, or when the codec cannot hold the captured depth.
  PipeWire carries audio as 32-bit float, so that is what is captured there. WAV and WavPack
  store it unchanged. FLAC and ALAC hold integers: by default they get 24 bits, with dither,
  which is more than a 16- or 24-bit program had to begin with.
- **Trimming is sample-accurate and never removes program samples.**
- **Warnings are not hidden.** Whatever may have degraded a capture — a stream the server
  resampled or remixed, a stream that is muted or not at full volume, overruns, a recording
  that fell behind real time, a signal at full scale, a rate conversion, a bit depth below the
  one asked for — is printed, returned in `--json` and written to the manifest.

The tap is behind the application: what `afd` records is what the application sent to the
server. A stream volume below 100 %, a muted stream, or loudness normalization in the player
are part of the recording.

## Output and manifest

The default output is FLAC. Post-processing options, for `record`, `run`, `start`, `toggle` and
`trim`:

Options are written in full and given once; only `--app`, `--tag` and `-v` can be repeated.

| Option | Effect |
| --- | --- |
| `--codec NAME` | `flac` (default), `wav`, `wavpack`, `alac`, `opus`, `aac`, `eac3`, `ac3`. |
| `--bits N` | `16`, `24` or `32`. Default: the most the codec keeps of the capture. |
| `--bitrate RATE` | Bitrate for a lossy codec. |
| `--no-trim` | Keep the silence before and after the program. |
| `--threshold DB` | Silence is every channel below this level (default −80 dBFS). |
| `--min-silence SEC` | Shorter dips are program, not silence, also at the start and the end (default 0.2). |
| `--pad SEC` | Silence kept before and after the program (default 0.05). |
| `--split` | One file per program section. |
| `--gap SEC` | Silence that separates two sections (default 2.0). |
| `--select LAYOUT` | Keep only this layout's channels, unmixed. They must be channels the recording has. |
| `--fold` | Leave out the channels that stayed silent. |
| `--downmix LAYOUT` | Mix down to this layout. The only option that mixes channels. |
| `--tag NAME=VALUE` | Write a tag, such as `title` or `artist`, into the file; repeatable. Not for AC-3 and E-AC-3, which cannot hold any; WAV and M4A keep only the names they know, and a dropped tag is reported. |
| `--no-manifest` | Do not write the JSON manifest. |

`--select`, `--fold` and `--downmix` exclude each other.

What each codec can hold. A combination outside this table is refused with a message that
names the lossless codecs that can hold the layout; nothing is ever remixed to make it fit.

| Codec | File | Lossless | Bit depth | Layouts | Rate |
| --- | --- | --- | --- | --- | --- |
| `flac` | `.flac` | yes | 16, 24; 32 where the ffmpeg build can write it | up to 8 channels, including 7.1 | unchanged |
| `wav` | `.wav` | yes | 16, 24, 32, or 32-bit float unchanged | any | unchanged |
| `wavpack` | `.wv` | yes | 16, 24, 32, or 32-bit float unchanged | any | unchanged |
| `alac` | `.m4a` | yes | 16, 24 | mono, stereo, 3.0, 4.0, 5.0, 5.1, 6.1(back), 7.1(wide) — not ordinary 7.1 | unchanged |
| `opus` | `.opus` | no | — | mono, stereo, 3.0, quad, 5.0, 5.1, 6.1, 7.1 | always 48 kHz |
| `aac` | `.m4a` | no | — | mono to 7.1 in the layouts AAC defines | nearest of 7.35–96 kHz |
| `eac3`, `ac3` | `.eac3`, `.ac3` | no | — | mono to 5.1 | 32, 44.1 or 48 kHz |

Where the file goes:

- `-o FILE` writes that file; a missing suffix is filled in from the codec. If it already
  exists, `afd` refuses before it captures anything.
- `-o DIRECTORY` (an existing directory, or a path ending in `/`) and no `-o` at all generate
  `<application>-<media>-<date>-<time><suffix>`, from the first captured stream. A generated
  name that is taken gets `-2`, `-3`, … appended. Nothing is ever overwritten.
- `--split` writes `<stem>-01<suffix>`, `<stem>-02<suffix>`, ….
- `afd trim FILE` without `-o` writes `<stem>-trimmed<suffix>` next to the input.

The recorder first writes a lossless **master**, `afd-master-<date>-<time>-<id>.caf`, into the
directory the output goes to. It is uncompressed: about 1.4 GB per hour for a stereo capture
and 5.5 GB per hour for the 7.1 sink of `--system` and `afd run`, at 48 kHz in 32-bit float.
It is deleted after the output was written, unless `--keep-master` is given. If anything goes
wrong after recording started — the encoder fails, the disk fills up, `afd` is killed — the
master stays, `afd` prints where, and `afd trim` turns it into a file. The output gets its name
only once it is complete and checked; a killed encoder leaves at most a hidden `.afd-*.part.*`
file beside it, which can be deleted:

```sh
afd trim afd-master-20260131-203000-1a2b3c.caf -o evening.flac
```

A master is readable at any moment, also after the recorder was killed. The master of a
`--system` or `afd run` capture has all eight channels of the sink; add `--fold`, or
`--select` with the program's layout, to leave out the ones that stayed silent.

The manifest is `<output>.json`; its schema is described in
[`docs/MANIFEST.md`](docs/MANIFEST.md). It records:

- `source` — the capture mode, the selectors, and every captured stream with its application,
  channel map, format and rate, plus the tap's warnings;
- `capture` — backend, format, rate, channels, start time, duration, why the recording stopped,
  the recorder's command line and its warnings;
- `trim` — where the program begins and ends in the master, to the sample;
- `analysis` — how the sound is distributed: for every channel its peak, RMS level, whether it
  is active and its share of the total energy; the effective layout (the channels that carry
  signal); channel pairs that carry the same signal; integrated loudness, loudness range and
  true peak; the program sections;
- `output` — codec, layout, rate, bit depth, sample count, size and SHA-256 of the file, what
  became of a channel selection, and every conversion that was made.

`afd analyze FILE` prints the same analysis for any file ffmpeg can read. `afd verify FILE…`
checks files against the size and SHA-256 in their manifests, for example after copying an
archive: it exits 1 when a file differs and 6 when a file or its manifest is missing.

```sh
afd record --app mpv -o film.flac               # the stream's own layout
afd record --system --split -o ~/Music/         # one file per section, generated names
afd run --codec wavpack -o game.wv -- ./game    # 7.1 sink, the channels the game has
afd record --sink alsa_output.hdmi --duration 60 --codec wav
afd trim take.caf --select 5.1 -o take.flac     # six channels of a wider recording
afd analyze take.flac --json
afd record --app mpv --tag title="Lecture 4" --tag artist="Dr. X" -o lecture.flac
afd verify ~/Music/*.flac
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
| `AFD_FOLD` | `--fold` | `1` = leave out silent channels. |
| `AFD_DOWNMIX` | `--downmix` | Layout to mix down to. |
| `AFD_TAG` | `--tag` | One tag to write, as `name=value`. |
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
| `AFD_FFMPEG`, `AFD_FFPROBE`, `AFD_PACTL`, `AFD_PAREC`, `AFD_PW_RECORD`, … | Executable to use for that tool: `AFD_` plus the tool's name in capitals, `-` written as `_`. |

## How it works

1. **Tap.** `afd` asks the server for its sinks and playback streams and opens a tap for the
   target. A monitor tap changes nothing. The other modes write every change into a journal in
   the runtime directory before making it, then create the capture sink, move streams, switch
   the default sink, switch off PipeWire's upmixing on the streams that need it, and loop the
   capture sink back to your output.
2. **Record.** The recorder captures the tap's source in the tap's own format, rate and
   channels into the CAF master. It stops on `Ctrl-C`, `afd stop`, `--duration`,
   `--stop-after-silence`, or when the source disappears.
3. **Restore.** The tap is closed: streams go back to the sink they came from, by name; the
   default sink is restored; upmixing is switched back on; only modules whose name and
   arguments are `afd`'s are unloaded. This happens before post-processing and on every way
   out.
4. **Post-process.** The master is trimmed, analyzed, reduced to the program's channels where
   the sink was wider, encoded, checked by decoding the result, and described in the manifest.

`afd start` runs the same four steps in a detached worker. `afd stop` asks the worker to
finish, waits for the file and prints its path. If the worker is gone — killed, crashed, the
machine suspended at the wrong moment — `afd stop` repairs the server from the journal and from
the modules that are still loaded, says `repaired`, and tells you where the master of the
unfinished capture is. `afd status` says `stale` until then, and the next `afd start` or
`afd toggle` repairs first as well.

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
  plays it: the capture sink is the output device mpv sees, so it plays every channel of the
  track. Do not pass audio through (`--audio-spdif`); see passthrough under
  [Limitations](#limitations). With its PipeWire output, mpv 0.41 stops 37 ms before the end
  of a file; `mpv --ao=pulse` plays to the last sample.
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
  receiver over HDMI or S/PDIF as an encoded bitstream is not PCM. Switch passthrough off in
  the player, so that it decodes to PCM channels, to capture them.
- **Stream volume is part of the recording.** The tap is behind the application's volume
  control. Set the application to 100 % and unmuted for a full-level capture; `afd` warns
  when a captured stream is not.
- **A monitor capture records the device**, not a program: everything that plays there, in the
  sink's layout, after the server's mixing.
- **PipeWire resamples whatever is not at the graph's rate**, before any sink. A 44.1 kHz
  program on a graph that runs at 48 kHz is recorded at 48 kHz, resampled by the server, and
  `afd` warns. Only a rate listed in PipeWire's `default.clock.allowed-rates` is carried
  unresampled.
- **A stream that starts already upmixed on the capture sink** (with `--system` or `afd run`,
  when PipeWire is configured to upmix) is recorded widened for its first 10–21 ms, until
  `afd` has switched that off. The synthesized channels then carry signal, so the file keeps
  the full 7.1 layout, with a warning. `--layout` with the program's own layout avoids it.
- **A mono program on the 7.1 sink** is played by PipeWire on both front channels and comes out
  as two identical channels. `--layout mono` records it as one.
- **A stream with channels the capture sink lacks** (height channels on the 7.1 sink, or a
  later stream wider than an `--app` sink) is mixed into the sink's channels by the server,
  with a warning. Give `--layout` with the wider layout.
- **PulseAudio itself is untested and remixes on its own.** It has no switch that keeps a
  stream from being mixed to its sink's channels, so `--system` and `afd run` do not use a 7.1
  sink there: without `--layout` the sink follows the default output (`--system`) or is stereo
  (`afd run`), and a surround program is folded. Give `--layout` to capture surround.
- **Real time.** A capture takes as long as the program, and a machine that cannot keep up
  loses samples; the recorder's warnings say when that happened.
- **One capture at a time.**
- **Linux only.**

## Troubleshooting

- **Something looks missing**: run `afd doctor`. It names the tool and the package to install.
- **`afd status` says `stale`**, or the default sink is still `afd_sink` after a crash: run
  `afd stop`. It repairs the server and prints `repaired`.
- **Exit code 75**: another `afd` is capturing, or two key presses overlapped. `afd status`
  tells which.
- **Exit code 6, no stream matched**: compare your selector with `afd devices`; for an
  application that has not started playing yet, add `--wait 30`.
- **`no program found`**: the recording holds nothing above the silence threshold. Check that
  the application plays to the sink you tapped, is not muted, and is not using bitstream
  passthrough. With `afd run`, the program has to play through PulseAudio or PipeWire; one
  that opens an ALSA hardware device directly cannot be redirected.
- **A surround program came out stereo**: in monitor mode the file has the sink's layout, and a
  stereo output device gets a stereo mix. Capture with `--app`, `--system` or `afd run`, and
  make sure the player itself is set to output surround.
- **The file has more channels than the program**: a channel that should have been left out
  carried signal; the warning names it and usually the reason. `--select LAYOUT` with
  `afd trim` on the kept master decides by hand, `--fold` leaves out whatever is silent.
- **No sound while capturing**: you passed `--no-listen`, or the output you listen on is not
  the default sink; name it with `--listen-sink`.
- **`refusing to overwrite`**: choose another `-o`, or a directory to get a generated name.
- **A background capture failed**: the notification and `afd stop` give the reason; the
  worker's log is `worker-*.log` in the runtime directory (`$XDG_RUNTIME_DIR/afd`).
- **A capture did not finish**: its `afd-master-….caf` is in the output directory.
  `afd trim` on it writes the file.
- **Warnings about resampling**: the server changed the audio before `afd` got it. The warning
  says which stream, and what would avoid it.

## Development

```sh
tests/run.sh                                 # hermetic suite: no audio server, no media files
python3 -m unittest discover -s tests -t .   # the same, without the wrapper
AFD_LIVE=1 tests/run.sh                      # plus the live tests
shellcheck install.sh bin/afd integrations/gnome.sh tests/run.sh
python3 tools/frontier.py --against main     # is this change an improvement? see docs/FRONTIER.md
```

The hermetic suite needs `ffmpeg` and no audio server: the server is replaced by mocks, and
every signal is synthesized with ffmpeg `lavfi`. The repository holds no media files. The
suite has to pass on Python 3.9 and on the current Python.

With `AFD_LIVE=1` the end-to-end tests in `tests/integration/` start a PipeWire graph of their
own — `pipewire`, `wireplumber` and `pipewire-pulse` in a private runtime directory, without
hardware and without a session bus — and run every capture mode against it through the real
command, so they cannot touch the audio of the desktop they run on. The live tests of the
individual packages run on your own server, on null sinks they load themselves.
`AFD_TEST_SCRATCH` names the directory for temporary files.

| Path | Contents |
| --- | --- |
| `afd/contracts.py`, `afd/formats.py` | Types, errors and exit codes shared by all packages; channel, layout and sample-format tables. |
| `afd/server/` | Sinks and streams, taps, the journal, restore and repair. |
| `afd/capture/` | Toolchain probe, the recorder backends, the CAF master. |
| `afd/post/` | Trim, analysis, channel selection, encoding, manifest. |
| `afd/cli.py`, `afd/runner.py` | Options, summaries, and the one place that runs a capture from tap to file. |
| `afd/session.py`, `afd/config.py` | Background captures (`start`, `stop`, `toggle`, `status`) and the configuration file. |
| `docs/` | Contract, architecture, limitations, manifest schema, the improvement loop. |
| `tools/frontier.py` | Measures a change against a revision: keep it when an axis improves and none gets worse. |
| `integrations/` | Hotkey snippets. |

## Releasing

The `release` workflow publishes to PyPI and GitHub Releases, as a dry run unless told otherwise.
See [docs/RELEASING.md](docs/RELEASING.md).

## Agent skill

In Claude Code on Linux, install `afd` as a plugin. It puts the `afd` command on Claude's path and
adds a skill that teaches Claude to use it:

```
/plugin marketplace add VeigaPunk/ds4cc-marketplace
/plugin install allience-frontier-dlp@ds4cc
```

`ffmpeg`, `ffprobe`, `pactl` and Python 3.9+ must be installed. The plugin has no hooks or servers,
sends nothing over the network, and writes recordings only where you ask. For `afd` in your own
shell or on a hotkey, use `./install.sh` as well.

The OMP/Agent Skills package for `afd` lives in [`skill/afd/SKILL.md`](skill/afd/SKILL.md).
Validate it from the checkout with `omp skill publish ./skill/afd --dry-run`.

## License

MIT © 2026 VeigaPunk
