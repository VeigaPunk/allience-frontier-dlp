# afd design contract

`afd` (Allience Frontier DLP) is the reverse of
[`aft`](https://github.com/VeigaPunk/allience-frontier-transcription). `aft` plays media into a
virtual microphone. `afd` records what is being played: it taps an audio output, captures it with
ffmpeg, trims the silence around the program and writes a lossless file that keeps the original
channel layout, plus a manifest describing how the sound is distributed across the channels.

Linux, PipeWire (through `pipewire-pulse`) or PulseAudio. Python 3.9+, standard library only.
External tools: `ffmpeg`, `ffprobe`, `pactl`; optional `parec`, `pw-record`, `pw-dump`, `pw-cli`,
`pw-metadata`, `notify-send`.

## Pipeline

```mermaid
flowchart LR
    APP[playing app] --> T{tap}
    T -->|monitor| MON[sink.monitor]
    T -->|isolate / system / exec| CS[("afd_sink<br/>shaped like the program")]
    CS --> CSM[afd_sink.monitor]
    CS -. listen .-> SPK[speakers]
    MON --> REC[recorder · ffmpeg]
    CSM --> REC
    REC --> M[(lossless master)]
    M --> P[trim · analyze · fold · encode]
    P --> O[audio file + manifest.json]
```

## Packages and entry points

Types live in `afd/contracts.py`; channel, layout and sample-format tables in `afd/formats.py`.
A package imports from those two modules only, never from a sibling package.

### `afd.server` — audio-server discovery and routing

```python
def list_sinks() -> List[Sink]
def list_streams() -> List[Stream]
def match_streams(streams: Sequence[Stream], selector: str) -> List[Stream]
def open_tap(request: TapRequest) -> Tap
def repair() -> RestoreReport
def state() -> str            # "active" | "inactive" | "stale"
```

- A selector made of digits is a stream index. Anything else is a case-insensitive regular
  expression searched in `app_name`, `app_binary` and `media_name`.
- `open_tap` raises `TargetNotFound` when the sink or stream does not exist, and
  `MissingDependency` when `pactl` or the server is unreachable.
- Every server change is journaled under `runtime_dir()` before it is made. `Tap.close()` and
  `repair()` put streams back on the sink they came from **by name**, restore the default sink,
  and unload only modules whose name **and** arguments are afd's. `repair()` needs no handle: it
  works from the journal and from the modules still loaded, so it cleans up after a crash.
- The capture sink is named `capture_sink_name()`.
- No server-side mixing of the captured program. In `isolate` mode the capture sink has the
  channel map of the stream it receives and the rate the server carries that stream at. In
  `system` and `exec` mode, where the program is not known when the sink is created, the sink
  is 7.1, so every channel of a program up to 7.1 lands on its own position and the rest stay
  silent; `Tap.streams()` then tells the caller which channels the program really has. PipeWire
  mixes inside each stream's own node, so afd switches upmixing off on every captured stream
  narrower than the sink, journaled and restored like every other change. A stereo program is
  never widened into synthetic centre, LFE or rear channels, a 5.1 or 7.1 program is never
  folded down. Where that cannot be guaranteed (PulseAudio remixes by itself; a stream wider
  than the sink; a stream that started upmixed on the sink), the tap says so in `Tap.warnings`.
- `Tap.streams()` reports every stream that played into the tapped sink, including streams
  that ended before it is called. `Tap.warnings` grows while the tap is open: read it after
  `close()`.

### `afd.capture` — recording

```python
def probe() -> Toolchain
def record(request: CaptureRequest, stop: threading.Event,
           on_progress: Optional[Callable[[Progress], None]] = None) -> CaptureResult
```

- `record` blocks until `stop` is set, `duration_s` elapses, `stop_after_silence_s` of silence
  follows audio, or the source disappears. It always finalizes the master before returning.
- The master is a CAF file (`.caf`): lossless, holding every captured sample in the captured
  format, declaring the true channel layout, without a size limit, and readable if the recorder
  is killed.
- `on_progress` is called as soon as the first captured frame is metered, then about once a
  second. A caller that starts the program itself (`afd run`) waits for that first call.
- The recorder asks the server for exactly `request.channels` by name and stores them in
  ffmpeg's native order, reported as `CaptureResult.channels`; `s24-32le` is captured as
  `s32le`, reported in `CaptureResult.spec`. A backend that cannot get those channels unmixed
  is not chosen by `auto` and is refused when forced.
- `CaptureFailed` when the recorder cannot start or dies; `MissingDependency` when no backend
  is usable.

### `afd.post` — trim, analyze, encode

```python
def analyze(path: Path, threshold_db: float = -80.0) -> Analysis
def process(master: Path, out: Path, options: PostOptions,
            context: Mapping[str, Any]) -> List[Output]
def verify(path: Path) -> List[str]
```

- `process` reads any file ffmpeg can read. `out` is the output path; a missing suffix is filled
  in from the codec. With `split`, files are numbered `<stem>-01<suffix>`, `-02`, …
- Trimming is sample-accurate and never removes program samples. The sample rate is never
  changed for lossless codecs, or when a lossy codec supports the source rate; Opus writes
  48 kHz, and AAC, AC-3 and E-AC-3 use the nearest rate they support. Every such conversion is
  recorded in the manifest and reported as a warning. Bit depth is reduced only on request or
  when the codec cannot hold it.
- `select` keeps exactly the named layout's channels, which must be a subset of the master's,
  and mixes nothing. A channel it would drop that carries signal is kept instead: the output
  then has the master's full layout and a warning says why. With `split`, each output decides
  from its own program range.
- When `process` fails it removes the audio files it wrote, so no file is left without a
  manifest.
- `tags` are written into the file. A container that cannot hold any refuses them; one that
  drops a tag gives a warning naming it.
- `verify` compares an output with the size and SHA-256 in its manifest and returns what
  differs. It raises `TargetNotFound` when the file or its manifest is missing.
- `analyze` and `process` raise `TargetNotFound` for a missing path or a file without a
  decodable audio stream.
- The manifest separates `output.warnings` (something deviates from what was asked, or signal
  is lost) from `output.notes` (what was done by default, such as the bit depth chosen).
- `context` carries the `source` and `capture` sections of the manifest; `process` adds `trim`,
  `analysis` and `output` and writes `<output>.json` (schema in docs/MANIFEST.md).

### CLI — `afd/cli.py`, `afd/session.py`, `afd/config.py`

```
afd record [TARGET] [OPTIONS] [-o OUT]      foreground; SIGINT/SIGTERM finishes cleanly
afd run [OPTIONS] [-o OUT] -- CMD [ARG…]    play CMD into the capture sink; stop when it exits
afd start [TARGET] [OPTIONS] [-o OUT]       same as record, in the background
afd stop                                    finish the background capture; repairs leftovers
afd toggle [TARGET] [OPTIONS]               stop if active, start otherwise
afd status [--json]                         active | inactive | stale
afd doctor                                  toolchain, audio server, what is missing
afd devices [--json]                        sinks and playback streams with their layouts
afd analyze FILE [--json]                   channel distribution, loudness, silence
afd verify FILE… [--json]                   check outputs against their manifests
afd trim FILE [-o OUT] [POST OPTIONS]       post-process an existing audio file

Options are spelled in full. Only --app, --tag and -v may be repeated; any other option given
twice is a usage error.

TARGET   --sink NAME   monitor that sink (default: the default sink)
         --app SEL     isolate the matching streams (repeatable)
         --system      capture everything by taking over the default sink
```

The order of work for a capture is fixed: `open_tap` → `record` → `Tap.close()` → `process`.
Routing is restored before post-processing starts and on every exit path. When the streams the
tap captured use fewer channels than the master holds, the CLI passes the widest of their
layouts as `PostOptions.select`, unless the user chose `--layout`, `--fold` or `--downmix`.

Exit codes are `contracts.Exit`. Configuration is `${XDG_CONFIG_HOME:-~/.config}/afd/config`,
plain `KEY=VALUE` read as data, overridden by `AFD_*` environment variables.

## Tests

- Standard library `unittest`, files named `test_*.py`, run with
  `python3 -m unittest discover -s tests -t .` from the repository root.
- Hermetic by default. Tests that need an audio server run only with `AFD_LIVE=1`.
- Live tests use null sinks only, set `AFD_SINK_NAME` and `AFD_RUNTIME_DIR` to values of their
  own, never move a stream they did not start, and unload every module they loaded. On the
  session's own audio server they never change the default sink or source; tests that must
  (`--system`) run on a private server they start themselves.
- Temporary files go under `tests.scratch.scratch_root(name)`.
- No media files in the repository. Tests synthesize their signals with ffmpeg `lavfi`.

## Acceptance gates

| Gate | Check |
| --- | --- |
| G1 | The hermetic suite passes on Python 3.9 and on the current Python. |
| G2 | One distinct tone per channel played into the capture sink comes back on that channel only (crosstalk below −60 dB) for stereo, 5.1 and 7.1. |
| G3 | A program with known silence before and after it comes out with its own length within ±10 ms (padding excluded) and no program sample missing. |
| G4 | A known signal captured to FLAC matches the reference sample for sample at the captured bit depth; the rate equals the source rate. |
| G5 | After a capture, and after a killed capture followed by `afd stop`, loaded modules, the default sink and every stream's sink equal the state before. |
| G6 | A stereo program captured with `--app`, `--system` or `run` yields a file whose effective layout is stereo. |
