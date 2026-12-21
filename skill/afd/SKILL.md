---
name: afd
description: >
  Capture exactly what a Linux application, sink, or the whole system plays on
  PipeWire/PulseAudio with its true channel layout (stereo, 5.1, 7.1), lossless
  master, sample-accurate silence trimming, JSON manifest, and per-channel
  analysis. Use when asked to record application audio, system output,
  game/film surround, a browser tab, Spotify, or a lecture, isolate one app's
  playback, capture a player's output until it exits, analyze channel
  distribution/loudness/silence, or trim, select, fold, or downmix an existing
  audio file on Linux with `afd`. Covers preflight, install, foreground and
  background captures, hotkey toggle, status, crash/stale recovery, and
  restoring PipeWire/PulseAudio routing.
license: MIT
metadata:
  version: "1.0.0"
  repository: https://github.com/VeigaPunk/allience-frontier-dlp
  keywords: "audio-capture, pipewire, pulseaudio, linux, flac, surround, recording, ffmpeg, manifest, analyze, trim"
---

# AFD — Allience Frontier DLP (Linux audio capture)

`afd` records what any Linux application plays on PipeWire (via `pipewire-pulse`) or
PulseAudio, keeping the real channel layout: stereo stays stereo, 5.1 stays 5.1, 7.1 stays
7.1. It records to a lossless CAF master with `ffmpeg`, trims silence sample-accurately,
writes an audio file plus a JSON manifest and per-channel analysis, and undoes every
audio-server change when the capture ends.

## When to use AFD

Use `afd` instead of raw `ffmpeg`/`parec`/`pactl` when you need to:

- Isolate one application's playback (`--app`) without other apps or notifications in the file.
- Capture everything (`--system`) or a single command's playback from first sample to last (`afd run`).
- Preserve true surround channels (no synthetic upmix, no stereo fold-down) and name the layout correctly.
- Get a trimmed file plus JSON manifest (source streams, trim points, per-channel analysis, loudness, checksums).
- Run a background capture (`start`/`stop`/`toggle`/`status`) or recover from a crash without leaving the audio server rerouted.

Do **not** use `afd` for:

- Microphone recording. `afd` records playback streams; calls capture the other side, not your mic.
- DRM-protected audio or decryption. It only records PCM the audio server is playing.
- Bitstream passthrough (AC-3/E-AC-3/DTS/TrueHD/Atmos over HDMI or S/PDIF). Disable passthrough in the player so it decodes to PCM.
- Simple untrimmed device monitoring when `afd` is unavailable: raw `ffmpeg -f pulse -i <sink>.monitor` works for that, but does not isolate apps, trim, analyze, or manage routing.

## Preflight and install

1. Check the CLI, then the environment:

```sh
command -v afd || ls ~/.local/bin/afd
afd --version
afd doctor            # exit 0 = ready; exit 5 = missing dependency or unreachable server
afd devices           # sinks and current playback streams with channel layouts
```

2. If `afd` is missing, install from the source repo (Python 3.9+, standard library only):

```sh
git clone https://github.com/VeigaPunk/allience-frontier-dlp
cd allience-frontier-dlp
./install.sh                      # installs ~/.local/bin/afd and ~/.local/lib/afd
# PREFIX=/usr/local ./install.sh  # system-wide copy
# ./bin/afd --help                # or run from the checkout without installing
```

Ensure `~/.local/bin` is on `PATH` when invoking `afd` by name. `./install.sh --uninstall`
removes installed files and leaves configuration in place; `--dry-run` shows what either would
change, and `./install.sh --check` exits 1 when the installed copy differs from the checkout.

3. Requirements reported by `afd doctor`:

- Required: `ffmpeg`, `ffprobe`, `pactl`, and a usable capture backend (`ffmpeg` built with the
  pulse input device, `parec`, or `pw-record`).
- Optional: `parec`/`pw-record` (layouts ffmpeg's pulse input cannot request by name),
  `pw-dump`/`pw-cli`/`pw-metadata` (PipeWire upmix and graph-rate inspection), `notify-send`
  (background notifications).
- Install hints: Arch `sudo pacman -S --needed ffmpeg libpulse`; Debian/Ubuntu
  `sudo apt install pulseaudio-utils ffmpeg`; Fedora `sudo dnf install pulseaudio-utils ffmpeg`.
  Optional packages: `pipewire` (Arch), `pipewire-bin` (Debian/Ubuntu), `pipewire-utils`
  (Fedora); `libnotify` (Fedora/Arch) or `libnotify-bin` (Debian/Ubuntu) for `notify-send`.
  `afd doctor` prints the exact missing tool and package.
- `afd doctor --json` returns `toolchain`, `server`, `tools`, `missing`, `optional`.
  `afd devices --json` returns `sinks` and `streams`; use stream `index`, `app_name`,
  `app_binary`, `media_name`, `sink_name`, `muted`, `volume_percent`, `corked`.

## Commands and capture modes

| Command | What it does |
| --- | --- |
| `afd record [TARGET] [OPTIONS] [-o OUT]` | Foreground capture. First `Ctrl-C` (or `SIGTERM`) finishes cleanly, restores routing, writes the file. A second `Ctrl-C` aborts: routing is restored and the lossless master is kept (exit 1, no file encoded). |
| `afd run [OPTIONS] [-o OUT] -- CMD [ARG...]` | Play `CMD` into the capture sink and record until it exits. Options go before `--`. `CMD` is started after the recorder is ready and receives `PULSE_SINK` and `PIPEWIRE_NODE` pointing at the capture sink; it is stopped if `afd` stops. `CMD`'s exit status is reported (`command status: N` / `command_exit_status`), not propagated: `afd` exits 0 when capture and post-processing succeed; exit 4 if `CMD` cannot start. |
| `afd start [TARGET] [OPTIONS] [-o OUT]` | Same options as `record`, running in a detached background worker. Prints `recording (pid N)` or `starting (pid N)`; `--json` returns `state`, `ready`, `pid`, `session_id`, `started_at`, `result_path`, `log_path`, `repaired`. Immediate start failures exit with that error code. |
| `afd stop` | Finish the active background capture, wait for the file, print its path(s); repairs stale leftovers. `repaired` prints and exits 0 for stale state; exit 3 when nothing is active; worker failures propagate their exit code; exit 75 when busy or a foreground capture runs. |
| `afd toggle [TARGET] [OPTIONS]` | Stop if a background capture is active, otherwise start (repairing stale state first). Bind this to a hotkey; configuration supplies target/output. Overlapping presses exit 75. |
| `afd status` | Print `active`, `inactive`, or `stale` (plus JSON fields with `--json`). Exit 0 only for `active`; `inactive` and `stale` exit 3. |
| `afd devices` | List sinks and playback streams with layouts and volume/mute state. |
| `afd doctor` | Check tools, capture backends, and the audio server; exit 5 if a required dependency is missing or the server is unreachable. |
| `afd analyze FILE [--threshold DB]` | Report channel distribution, loudness, silence, sections, and duplicate channels for any audio file ffmpeg can read. |
| `afd verify FILE...` | Check outputs against the size and SHA-256 in their manifests; exit 1 when one differs, 6 when a file or manifest is missing. `--json` returns `files` (`path`, `ok`, `problems`). |
| `afd trim FILE [-o OUT] [POST OPTIONS]` | Trim, select, fold, downmix, or re-encode an existing file (including a kept master). |

### Targets (choose one mode per capture)

- **No target** — monitor the default sink: records everything you hear, in the sink's layout; changes nothing on the server.
- **`--sink NAME`** — monitor that sink's monitor source; changes nothing on the server.
- **`--app SEL`** — isolate matching playback streams: creates a capture sink shaped like the matched stream(s), moves only matching streams onto it, records it, then restores them. Repeatable. `SEL` is a stream index (digits) or a case-insensitive regular expression searched in application name, binary name, and media name. Follows streams that start matching later unless `--no-follow`; `--wait SEC` waits for the first match. With several matches the sink is shaped like the widest.
- **`--system`** — take over the default sink, move every playback stream to the capture sink, record everything. Without `--layout`, the sink is 7.1 on PipeWire and `afd` keeps only the channels the captured streams actually use (stereo program → stereo file, 5.1 → 5.1); a dropped channel that carries signal keeps the full layout with a warning.
- **`afd run`** — always creates a dedicated capture sink (7.1 on PipeWire, stereo on PulseAudio unless `--layout` is given) and runs `CMD` into it only.

`--sink`, `--app`, and `--system` are mutually exclusive. A CLI target replaces any configured
target as a whole; `afd run` ignores configured targets.

## Options

### Capture options (`record`, `start`, `toggle`, and non-target ones for `run`)

| Option | Effect |
| --- | --- |
| `--layout LAYOUT` | Capture-sink layout: an ffmpeg layout name (`mono`, `stereo`, `2.1`, `3.0`, `3.1`, `4.0`, `quad`, `quad(side)`, `4.1`, `5.0`, `5.0(side)`, `5.1`, `5.1(side)`, `6.1`, `7.0`, `7.1`, `7.1(wide)`, `5.1.2`, `5.1.4`, `7.1.2`, `7.1.4`) or channels such as `FL+FR+LFE`. Default: match the program (7.1 for `--system`/`run` on PipeWire; see PulseAudio limits). Explicit `--layout` disables automatic channel selection for `--system`/`run`. |
| `--rate HZ` | Capture-sink sample rate. Default: the rate the server carries the program at. |
| `--no-listen` | Do not keep rerouted audio audible while capturing. |
| `--listen-sink NAME` | Keep rerouted audio audible on this sink (default: the default sink). |
| `--no-follow` | With `--app`: do not take streams that start matching later. |
| `--wait SEC` | With `--app`: wait this long for the first matching stream. |
| `--backend {auto,ffmpeg-pulse,parec,pw-record}` | Recorder backend. `auto` picks a backend that can request the exact channels and never remixes; forcing a backend that would remix is refused. |
| `--duration SEC` | Stop after this many seconds. |
| `--stop-after-silence SEC` | Stop once audio was heard and this much silence followed. If shorter than `--min-silence`, that silence stays in the file. |
| `--threshold DB` | Silence threshold in dBFS for stopping and trimming (default `-80`). |
| `-o OUT` / `--output OUT` | Output file, or a directory (existing directory or trailing `/`) for a generated name. An existing file is refused before capture (exit 2). Missing suffix is filled from the codec. |
| `--keep-master` | Keep the lossless CAF master after a successful capture (`master: ... (kept)` / `master_path`, `master_kept` in JSON). |

### Post-processing options (`record`, `run`, `start`, `toggle`, `trim`)

| Option | Effect |
| --- | --- |
| `--codec NAME` | `flac` (default), `wav`, `wavpack`, `alac`, `opus`, `aac`, `eac3`, `ac3`. |
| `--bits N` | `16`, `24`, or `32`. Default: the most the codec keeps of the capture. |
| `--bitrate RATE` | Bitrate for a lossy codec. |
| `--no-trim` | Keep leading and trailing silence. Cannot be combined with `--split`. |
| `--threshold DB` | Silence threshold in dBFS (default `-80`). |
| `--min-silence SEC` | Shorter dips are program, not silence, including at start/end (default `0.2`). |
| `--pad SEC` | Silence kept before and after the program (default `0.05`). |
| `--split` | One file per program section: `<stem>-01<suffix>`, `<stem>-02<suffix>`, … |
| `--gap SEC` | Silence separating two sections for `--split` (default `2.0`). |
| `--select LAYOUT` | Keep only this layout's channels, unmixed. The layout must be channels the recording has. If an omitted channel carries signal, `afd` keeps the full layout and warns. |
| `--fold` | Drop channels that stayed silent. |
| `--downmix LAYOUT` | Mix down to this layout; the only option that mixes channels. |
| `--tag NAME=VALUE` | Write a tag (`title`, `artist`, ...) into the file; repeatable. Refused for `ac3`/`eac3`; a tag the container drops gives a warning. |
| `--no-manifest` | Do not write the JSON manifest. |

`--select`, `--fold`, and `--downmix` are mutually exclusive. `--split` requires trimming.

### Codec capabilities

| Codec | Suffix | Lossless | Bit depth | Layouts | Rate |
| --- | --- | --- | --- | --- | --- |
| `flac` | `.flac` | yes | 16, 24 (32 where ffmpeg supports it) | up to 8 channels incl. 7.1 | unchanged |
| `wav` | `.wav` | yes | 16, 24, 32, or 32-bit float unchanged | any | unchanged |
| `wavpack` | `.wv` | yes | 16, 24, 32, or 32-bit float unchanged | any | unchanged |
| `alac` | `.m4a` | yes | 16, 24 | mono, stereo, 3.0, 4.0, 5.0, 5.1, 6.1(back), 7.1(wide) — not ordinary 7.1 | unchanged |
| `opus` | `.opus` | no | — | mono, stereo, 3.0, quad, 5.0, 5.1, 6.1, 7.1 | always 48 kHz |
| `aac` | `.m4a` | no | — | mono to 7.1 in AAC layouts | nearest of 7.35–96 kHz |
| `eac3`, `ac3` | `.eac3`, `.ac3` | no | — | mono to 5.1 | 32, 44.1, or 48 kHz |

A codec/layout combination outside the table is refused with a message naming lossless codecs
that can hold it; nothing is silently remixed to fit. Lossless codecs never change the rate.

### Global flags

`--json` (machine-readable output; place after the subcommand), `-q`/`--quiet` (suppress human
result output), `-v`/`--verbose` (diagnostics and tracebacks), `-h`/`--help`, `--version`.
Warnings go to stderr with `afd: warning:`, appear in JSON `warnings`, and are written to the
manifest.

## Output, master, and manifest

- **Default output**: FLAC in the current directory, named
  `<application>-<media>-<YYYYMMDD>-<HHMMSS><suffix>` from the first captured stream (or
  `afd-…` if no media name exists). A generated collision gets `-2`, `-3`, …; a user-specified
  `-o FILE` is never overwritten (exit 2).
- **Lossless master**: `afd-master-<YYYYMMDD>-<HHMMSS>-<id>.caf` is written next to the output.
  It is uncompressed 32-bit float on PipeWire (~1.4 GB/hour stereo, ~5.5 GB/hour for a 7.1
  sink at 48 kHz). Deleted after successful post-processing unless `--keep-master`. If
  post-processing fails, the capture is aborted, or the recorder is killed, the master stays;
  `afd` prints its path when it can, and a later `afd stop` reports an unfinished master after
  a hard kill. Recover with:
  ```sh
  afd trim afd-master-20260131-203000-1a2b3c.caf -o evening.flac
  ```
- **Manifest**: `<output>.json` (one per output with `--split`), unless `--no-manifest`. Schema
  `1` top-level keys:
  - `schema` — integer `1`.
  - `tool` — producer (`afd.post`) and ffmpeg version.
  - `source` — capture mode, sink, selectors, stream shapes/warnings, layout.
  - `capture` — backend, format, rate, channels, start time, duration, stop reason, recorder command, warnings.
  - `trim` — sample-exact program range and encoded range in the master.
  - `analysis` — per-channel peak/RMS/active/energy share, effective layout, duplicate channels, integrated loudness, loudness range, true peak, sections (of the unpadded program in the master layout, before select/fold/downmix).
  - `output` — codec, layout, rate, bit depth, sample count, size, SHA-256, selection result, conversions, warnings.
- **Capture `--json` summary keys**: `outputs`, `capture`, `source`, `restore`, `select`,
  `warnings`, `master_path`, `master_kept`, `command_exit_status`. Each output:
  `path`, `manifest_path`, `codec`, `layout`, `rate`, `bits`, `start_s`, `end_s`, `analysis`.
- **`afd analyze FILE --json` keys**: `duration_s`, `rate`, `layout`, `effective_layout`,
  `channels` (`name`, `peak_dbfs`, `rms_dbfs`, `active`, `energy_share`), `loudness`
  (`integrated_lufs`, `range_lu`, `true_peak_dbtp`), `leading_silence_s`,
  `trailing_silence_s`, `sections`, `duplicates`.
- **`afd trim`**: default output `<stem>-trimmed<suffix>` next to the input (FLAC by default);
  `-o OUT` writes the named file or refuses an existing one; `--json` returns
  `{"outputs": [...], "warnings": [...]}`.

## Configuration and background use

Config file: `${XDG_CONFIG_HOME:-~/.config}/afd/config` or `$AFD_CONFIG`. Plain `KEY=VALUE`
lines (never sourced); `#` comments, quotes stripped, leading `~/` expanded. Unknown or
malformed lines warn and are ignored. Precedence (low → high): built-in default < config file
< environment variable of the same name < CLI option.

Keys (config file or environment): `AFD_SINK`, `AFD_APP`, `AFD_SYSTEM`, `AFD_LAYOUT`,
`AFD_RATE`, `AFD_NO_LISTEN`, `AFD_LISTEN_SINK`, `AFD_NO_FOLLOW`, `AFD_WAIT`, `AFD_BACKEND`,
`AFD_DURATION`, `AFD_STOP_AFTER_SILENCE`, `AFD_THRESHOLD`, `AFD_NO_TRIM`, `AFD_MIN_SILENCE`,
`AFD_PAD`, `AFD_SPLIT`, `AFD_GAP`, `AFD_CODEC`, `AFD_BITS`, `AFD_BITRATE`, `AFD_SELECT`,
`AFD_FOLD`, `AFD_DOWNMIX`, `AFD_NO_MANIFEST`, `AFD_TAG`, `AFD_OUTPUT`, `AFD_KEEP_MASTER`, `AFD_NOTIFY`.
Booleans accept `1/0`, `yes/no`, `true/false`, `on/off`. `AFD_NOTIFY=0` disables desktop
notifications. `AFD_OUTPUT` also applies to `afd trim` when `-o` is omitted.

Environment only: `AFD_CONFIG` (alternate config file), `AFD_RUNTIME_DIR` (state directory,
default `$XDG_RUNTIME_DIR/afd`, mode 0700), `AFD_SINK_NAME` (capture sink name, default
`afd_sink`), and tool overrides `AFD_FFMPEG`, `AFD_FFPROBE`, `AFD_PACTL`, `AFD_PAREC`,
`AFD_PW_RECORD`, … (`AFD_` + tool name uppercase with `-` → `_`).

Typical hotkey configuration:

```sh
AFD_APP=firefox
AFD_OUTPUT=~/Recordings/
```

Then bind `afd toggle` to a key (ready-made snippets for Hyprland, Sway, i3, xbindkeys, GNOME,
and KDE live in the repo's `integrations/`). With `notify-send` installed, background captures
notify on start/save/failure. `afd start`/`stop` state, result JSON (`result-*.json`), and
worker logs (`worker-*.log`) live in `$XDG_RUNTIME_DIR/afd` (or `$AFD_RUNTIME_DIR`).

## Safe workflows

### Foreground application capture

```sh
afd doctor && afd devices
afd record --app firefox -o lecture.flac
# press Ctrl-C once when done; afd restores routing before writing the file
```

Ensure the target is unmuted at 100 % and not using bitstream passthrough. For a browser, each
playing tab is its own stream; a selector matching the browser takes all its streams — use a
stream index from `afd devices --json` or a regex on the media name to take only one.

### Capture a player's output from first sample to last

```sh
afd run -o film.flac -- mpv --ao=pulse film.mkv
afd run --codec wavpack -o game.wv -- ./game
```

Use `--` before the command; options belong before `--`. `mpv` with its PipeWire output may
stop 37 ms before the end of a file; `--ao=pulse` plays to the last sample. Do not pass
`--audio-spdif`. For VLC use the PulseAudio/PipeWire output module with S/PDIF off.

### System capture and background stop/restore

```sh
afd start --system -o ~/Recordings/   # returns at once; generated name
afd status                            # active (exit 0), inactive/stale (exit 3)
afd stop                              # finishes, prints path(s), restores the server
afd status                            # should now be inactive (exit 3)
```

- **Crash / stale recovery**: if `afd status` reports `stale`, or after a kill/crash the default
  sink is still `afd_sink`, run `afd stop`. It repairs the server from the journal and loaded
  modules, prints `repaired`, exits 0, and tells you on stderr where an unfinished capture's
  master is (`afd trim <master> -o OUT` turns it into a file). The next `afd start` or
  `afd toggle` also repairs stale state first (`repaired: true` in JSON).
- **One capture per user**: a kernel-released lock guards captures, so a crashed process never
  blocks the next capture. A foreground `record`/`run` is never touched by `start`, `stop`, or
  `toggle` — they exit 75 (busy).
- **Restoration guarantee**: before making any server change, `afd` journals it; on close or
  error it moves streams back to their original sinks, restores the default sink and PipeWire
  upmix settings, and unloads only `afd`'s own modules. This happens before post-processing and
  on every exit path.
- **Verify after actions**:
  1. Capture exit code is 0 (or handle the exit code table below).
  2. Output file exists and `<output>.json` exists unless `--no-manifest`.
  3. `afd analyze <output> --json` confirms `layout`, `effective_layout`, loudness, channel
     activity, and duplicates.
  4. After a background capture: `afd status` is `inactive` and `afd devices` shows the
     original default sink (not `afd_sink`).
  5. For `afd run`: inspect `command_exit_status` in JSON (or `command status:` in text);
     the child's nonzero status does not change `afd`'s exit code 0.

## Exit codes

| Code | Meaning |
| --- | --- |
| `0` | success (including `stop` repairing stale state, `status` active, `doctor` ready, `run` with a successful capture) |
| `1` | failure, or a capture stopped before it produced a file (including a second `Ctrl-C` abort) |
| `2` | usage error, including invalid options or layout, conflicting `--select`/`--fold`/`--downmix`, `--select` channels the input lacks, `--split` with `--no-trim`, missing `run` command, or an output file that already exists |
| `3` | not active: `stop` with nothing to stop, or `status` when `inactive` or `stale` |
| `4` | the recorder did not start or died; the `run` command could not be started |
| `5` | a required tool is missing or the audio server cannot be reached |
| `6` | no such sink, stream, or input file; no stream matched; a recording holds no program above threshold |
| `75` | busy: another `afd` is capturing or changing state (for example key repeat) |

## Pitfalls and limitations

- **Monitor mode records the device, not a program**: no target or `--sink` records everything
  playing there, after the server's mixing. If the server already folded a surround program
  down to a stereo sink, the missing channels are gone — use `--app`, `--system`, or `afd run`
  and configure the player for surround.
- **Stream volume and player processing are recorded**: mute, volume below 100 %, loudness
  normalization (e.g. Spotify), and equalization are part of the capture. Set 100 % and unmuted
  for the unaltered signal; `afd` warns when a captured stream is not.
- **PipeWire resamples off-graph rates**: a 44.1 kHz program on a 48 kHz graph is recorded
  resampled at 48 kHz and warned; only rates in `default.clock.allowed-rates` pass unresampled.
- **Upmix at stream start**: on `--system`/`afd run`, a stream that PipeWire upmixes may be
  recorded widened for its first 10–21 ms until upmix is switched off; the synthesized channels
  then keep the full 7.1 layout with a warning. Pass `--layout` with the program's layout to
  avoid it.
- **Mono on a 7.1 sink** plays on both front channels and becomes two identical channels;
  `--layout mono` records it as one. A stream wider than the capture sink (e.g. height channels)
  is mixed into the sink with a warning — pass the wider `--layout`.
- **PulseAudio itself is untested and remixes**: it cannot prevent stream-to-sink remixing, so
  `--system`/`afd run` do not use a 7.1 sink there (sink follows the default output or is
  stereo); pass `--layout` to capture surround.
- **Real time and overruns**: a capture lasts as long as the program; if the machine cannot
  keep up, samples are lost and recorder warnings say so (manifest and JSON `warnings`).
- **JACK apps are not playback streams**: `--app`/`--system` do not see them; monitor the sink
  they play into.
- **`afd run` redirection**: covers programs using the PulseAudio protocol or PipeWire
  (`PULSE_SINK`, `PIPEWIRE_NODE`); a program opening an ALSA hardware device directly cannot be
  redirected. Games/Wine/Proton: set the game to 5.1/7.1 and capture with `afd run` or
  `--system`.
- **`--select` gives way to signal**: if a channel outside the requested layout carries signal,
  the full master layout is kept and a warning is emitted; use `--fold` for silent channels or
  `--downmix` to actually mix.
- **Extra channels**: a file may keep the full sink layout when a supposedly silent channel
  carried signal; the warning names it. Trim the kept master with `--select`/`--fold` if needed.
- **Selector misses**: exit 6 with no stream matched — check `afd devices`; for an app that has
  not started playing, add `--wait 30`.
- **`no program found`**: every sample is below `--threshold`. Check the app plays to the
  tapped sink, is unmuted, is not paused, and is not using passthrough.
- **No sound while capturing**: `--no-listen` was passed, or the audible output is not the
  default sink; name it with `--listen-sink`.
- **Overwrite refusal**: `refusing to overwrite existing file` — choose another `-o` or a
  directory for a generated name.
- **Background failure diagnostics**: the notification and `afd stop` report the reason; read
  `worker-*.log` in `$XDG_RUNTIME_DIR/afd` (or `log_path` from `afd start --json`).
