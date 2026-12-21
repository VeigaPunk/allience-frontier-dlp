# Architecture

`afd` records what an application is playing: it taps a PipeWire (through `pipewire-pulse`) or
PulseAudio server, records the tap losslessly, restores the server, and turns the recording
into a trimmed file with the program's channel layout and a manifest.

Python 3.9+, standard library only. The audio work is done by external processes: `ffmpeg`,
`ffprobe` and `pactl` are required; `parec`, `pw-record`, `pw-dump`, `pw-cli`, `pw-metadata`
and `notify-send` are used when they are installed. The binding
description of the package interfaces is [`CONTRACT.md`](CONTRACT.md); this document explains
how the pieces fit and what the command-line layer adds. What `afd` cannot do is in
[`LIMITATIONS.md`](LIMITATIONS.md).

## Layers

```mermaid
flowchart TB
    CLI["afd.cli · afd.config"]
    SESSION["afd.session<br/>start · stop · toggle · status"]
    RUNNER["afd.runner<br/>tap → record → restore → post-process"]
    SERVER["afd.server<br/>discovery · tap · journal · repair"]
    CAPTURE["afd.capture<br/>probe · record"]
    POST["afd.post<br/>trim · analyze · encode"]
    SHARED[("afd.contracts · afd.formats")]

    CLI --> RUNNER
    CLI --> SESSION
    SESSION -->|detached worker| CLI
    RUNNER --> SERVER
    RUNNER --> CAPTURE
    RUNNER --> POST
    SESSION -->|state · repair| SERVER
    SERVER --> SHARED
    CAPTURE --> SHARED
    POST --> SHARED
```

`afd.server`, `afd.capture` and `afd.post` import `afd.contracts` and `afd.formats` and never
each other. They meet in the command-line layer, which imports them at the point of use, so
`afd --help`, option parsing and the configuration work without any of them.

`afd.contracts` holds every type that crosses a package boundary, the error classes with their
exit codes, and four lookups: `runtime_dir()`, `capture_sink_name()`, `process_start()` and
`tool()`.
`afd.formats` holds the PulseAudio ↔ ffmpeg channel tables, the layout table, the sample
formats, and `ffmpeg_pulse_is_faithful()`, which says whether ffmpeg's pulse input can record a
given layout unmixed and label it correctly.

## The three packages

**`afd.server`** talks to the server through `pactl` and is the only code that changes it.

- A monitor tap records `<sink>.monitor` and changes nothing.
- An `isolate` tap loads a null sink with the channel map of the widest matching stream and
  moves the matching streams onto it; a watcher on `pactl subscribe` takes streams that start
  matching later.
- A `system` or `exec` tap loads the sink before any program is known. On PipeWire it is 7.1.
  PipeWire converts channels inside each stream's own node, so the tap switches upmixing off
  (through `pw-dump` and `pw-cli`) on every captured stream narrower than the sink and
  journals that like every other change.
- The sink runs at the rate the server carries the program at. PipeWire resamples a stream to
  the graph's rate before it reaches any sink, so the sink follows the graph (read through
  `pw-metadata`) unless the stream's rate is one the graph may switch to.
- On PipeWire the tap is 32-bit float, the format of the graph. On PulseAudio it keeps the
  sink's or the stream's own format, and, because PulseAudio always remixes a stream to its
  sink, a `system` tap follows the default sink's layout and an `exec` tap is stereo.
- With `listen`, `module-loopback` plays the capture sink's monitor on the user's output.
- Every change is written to the journal before it is made. `Tap.close()` and `repair()` move
  streams back by sink name, restore the default sink, switch upmixing back on, and unload only
  modules whose name and arguments are afd's. `repair()` needs only the journal and the list
  of loaded modules.
- Whatever the tap could not prevent — a resampled stream, a stream with channels the sink
  lacks, a mono stream on a wide sink, a stream that started upmixed, a muted or attenuated
  stream — is collected in `Tap.warnings` until the tap is closed.

**`afd.capture`** records a source into the master.

- The master is a CAF file: uncompressed PCM in the captured format, without a size limit,
  with the channel layout in its header. afd writes the header itself and ffmpeg appends the
  samples, so the file is readable at every moment, also after the recorder was killed.
- Backends, in the order `auto` tries them: `ffmpeg-pulse` (ffmpeg's pulse input), `parec`,
  `pw-record`; the latter two pipe raw samples into ffmpeg. ffmpeg's pulse input cannot name
  channels: libpulse gives it a default map for the channel count, and the backend is used
  only when that map — asked from the installed libpulse — is exactly the requested channels.
  `parec` and `pw-record` request each channel by name and serve every other layout.
  `pw-record` is not used for packed 24-bit samples. A forced backend that would get the
  channels remixed is refused.
- The same ffmpeg process meters the signal, which gives the progress reports, the silence
  stop, and the warnings about discontinuities, a capture that falls behind real time, and a
  signal at or above full scale. The recorder's processes run in their own session and end
  with afd; only the stop event ends a recording.

**`afd.post`** turns a master, or any audio file, into the output.

- A master is read as the raw PCM behind its CAF header (`afd.post.pcm`), several times faster
  than through ffmpeg's CAF demuxer. Any other file is demuxed as usual.
- One survey of the file finds the program sections sample by sample; trimming cuts at sample
  indexes, never at container timestamps.
- `select` and `fold` extract channels in the master's order, `downmix` is the only mix. A
  selection gives way to the signal: one active channel outside it keeps the full layout.
- Each codec's limits (layouts, bit depths, rates) are checked before encoding; what a codec
  cannot hold is refused, not remixed. Lossless outputs are decoded again and compared with
  the source range sample for sample.
- The analysis — per-channel peak, RMS, activity and energy share, effective layout, duplicated
  channels, loudness, sections — skips channels the survey found digitally silent, is returned with each output and written into the manifest
  ([`MANIFEST.md`](MANIFEST.md)). Conversions are reported as `RuntimeWarning`s and in the
  manifest.

## One capture

```mermaid
sequenceDiagram
    participant R as afd.runner
    participant S as afd.server
    participant C as afd.capture
    participant P as afd.post
    R->>S: open_tap(TapRequest)
    S-->>R: Tap (source, spec, channels, sink_name, warnings)
    R->>C: record(CaptureRequest, stop)
    Note over R,C: afd run starts CMD once the recorder reports progress
    C-->>R: CaptureResult (master, duration, stop reason, warnings)
    R->>S: Tap.streams(), then Tap.close()
    S-->>R: RestoreReport
    R->>P: process(master, out, PostOptions, context)
    P-->>R: outputs, manifest written
```

`runner.run_capture` is the only code that runs this sequence. `afd record`, `afd run` and the
background worker all call it. The order is fixed by the contract; what the runner guarantees
around it:

- **Routing is restored on every way out.** `Tap.close()` runs in a `finally` block, before
  post-processing, after an exception in the recorder, and after a signal.
- **Signals** (`SIGINT`, `SIGTERM`, `SIGHUP`) depend on the phase. While the tap is still
  opening — waiting for a stream with `--wait`, for example — a signal ends the capture at
  once; nothing was recorded. While recording, the first signal sets the recorder's stop event:
  the capture finishes and the file is written. A second `SIGINT` aborts: the tap is still
  closed, the master is kept, nothing is encoded. While routing is being restored, signals are
  ignored.
- **The master is next to the output and survives everything but success.** It is recorded
  into the directory the output goes to, as `afd-master-<date>-<time>-<id>.caf`: an hour of
  the 7.1 sink is 5.5 GB, which belongs on the output's file system and not in the runtime
  directory, which most systems keep in memory. It is deleted only after `process` returned,
  unless `--keep-master` is given. Whenever a capture does not finish, the path of its master
  is reported together with the `afd trim` command that finishes it.
- **Nothing is overwritten.** A file named with `-o` that exists is refused before the tap is
  opened. A generated name that is taken gets a numeric suffix, because refusing it would
  strand a finished recording.
- **Contradictions are refused before recording**: `--select` with `--fold` or `--downmix`,
  `--fold` with `--downmix`, `--split` with `--no-trim`, and a `--select` naming a channel
  the tap does not have.
- **One capture per runtime directory.** The runner holds `cli-capture.lock` (a `flock`) from
  before `open_tap` until after `Tap.close()`; a second capture fails with `Busy` (exit 75)
  before it touches the server. The kernel releases the lock when its holder dies. It is not
  held during post-processing: a new capture may start while the previous one is encoded.
- **Warnings travel.** `Tap.warnings`, `CaptureResult.warnings`, `RestoreReport.warnings` and
  the `RuntimeWarning`s raised by post-processing are printed as plain lines, returned in the
  `--json` document, and — for the tap and the recorder — passed to post-processing in the
  manifest context. The tap's streams and warnings are read after `Tap.close()`, when they
  are complete.

### The program started by `afd run`

`afd run -- CMD` opens an `exec` tap and starts `CMD` with `PULSE_SINK` and `PIPEWIRE_NODE`
set to `Tap.sink_name`: the first routes a client of the PulseAudio protocol, the second one
that talks to PipeWire directly (mpv, SDL, the PipeWire ALSA plugin) and ignores the first.
`CMD` is started when the recorder first reports progress, which it does as soon as the first
captured frame is metered (or after five seconds without a report): what a program plays
before the recorder is attached to the sink would be lost. After that report, and again after
`CMD` exited, the runner lets `min_silence_s` plus a margin pass before it goes on. Trimming
only removes a silence of at least `min_silence_s`; a shorter lead-in or tail would stay in
the file as if it were program, and the tail also gives what `CMD` handed to the server just
before it exited time to arrive. When `CMD` exits, the stop event is set and its exit status goes into the
summary. `CMD` runs in its own session; when the capture ends first, its process group gets
`SIGTERM` and then `SIGKILL`, and the parent-death signal ends it if `afd` itself is killed.

### Which channels reach the file

In `isolate` mode the capture sink has the channel map of the stream it receives, and in
`monitor` mode the recording has the layout of the monitored sink. In `system` and `exec` mode
the sink is created before the program is known, so without `--layout` it is 7.1 with channel
mixing off, and `Tap.channels` — and with it the master — can hold more channels than the
program.

After such a capture the runner takes the channels of every stream the tap reports
(`Tap.streams()`, which includes streams that already ended), forms their union in the
master's channel order, and, when that is fewer channels than the master has, passes the
layout as `PostOptions.select`. A mono stream counts as `FL+FR`: that is where the server
plays it on a wide sink. Post-processing then keeps exactly those channels, unmixed; a channel
it would leave out that carries signal is kept, with a warning. Nothing is selected when the
user decided the channels (`--layout`, `--fold`, `--downmix`, or `--select` itself), when the
tap saw no stream, or when a stream's channels are unknown or not part of the master.

### What the manifest is told

`process` receives a `context` with two sections and copies them into the manifest:

| Section | Keys |
| --- | --- |
| `source` | `mode`, `sink`, `selectors`, `layout` (of the tap), `listen`, `follow`, `streams` (every captured `Stream` as an object), `warnings` (`Tap.warnings`) |
| `capture` | every field of `CaptureResult` (`master_path`, `backend`, `spec`, `channels`, `started_at`, `duration_s`, `stop_reason`, `command`, `warnings`) and `layout` |

`afd trim` passes `source.path`, the input file, and an empty `capture`.

## Background captures

`afd start` detaches a worker — `python -m afd _worker <id> -- <the record arguments>` in its
own session — that runs the same `run_capture`. `afd.session` keeps the state in the runtime
directory:

| File | Meaning |
| --- | --- |
| `session.lock` | `flock` held by `start`, `stop` and `toggle` for the length of one transition. Held by another: `Busy`, exit 75. |
| `session.json` | The running worker: session id, pid, the process start time, arguments, result and log paths. |
| `ready-<id>` | Written by the worker once its tap is open; holds the path of the master. |
| `result-<id>.json` | The capture summary (the `--json` document) plus status, exit code and message, written by the worker when it ends. |
| `worker-<id>.log` | The worker's output. |

A worker is identified by its pid **and** its start time from `/proc/<pid>/stat`, so a pid that
was reused is never mistaken for it, signalled, or waited for.

```mermaid
stateDiagram-v2
    [*] --> inactive
    inactive --> active: start · toggle
    active --> inactive: stop · toggle · the capture ends by itself
    active --> stale: the worker is killed
    stale --> inactive: stop, or the next start · toggle (repair)
```

- **`start`** refuses with `Busy` when a capture is running, repairs first when the state is
  stale, then spawns the worker and watches it for up to two seconds. A worker that fails at
  once — no such sink, a missing tool, an output that exists — makes `start` exit with that
  error and its exit code. Otherwise `start` reports `recording` when the tap is open, or
  `starting` when the worker is still waiting for its target (`--wait`).
- **`stop`** sends the worker `SIGTERM`, which is the clean stop of a capture, waits for the
  result file and prints the path of every file written. A worker that was still waiting for
  its target ends at once and `stop` reports that nothing was recorded. When the worker is
  gone without a result, `stop` calls `afd.server.repair()`, prints `repaired` and whatever
  the repair could not put right, and names the master the dead worker left behind. Without any session it reports `NotActive` (exit 3), or
  repairs when the server still holds leftovers.
- **`toggle`** is `stop` when a worker is alive and `start` otherwise, under one lock.
- **`status`** prints `active` (a worker or a foreground capture is running), `stale` (a
  session whose worker is gone, or leftovers on the server) or `inactive`, and exits 0 only
  for `active`.

`afd.server.repair()` unloads modules and moves streams, so the session layer never calls it
while the capture lock is held by a live process: `stop` and `start` answer `Busy` instead.

The worker announces how its capture ended — saved, or the reason it failed — through
`notify-send` when that is installed and `AFD_NOTIFY` is not `0`; `start` announces that
recording began and `stop` that it repaired. Notifications are a convenience and never affect
an exit code.

## Configuration

`afd.config` reads `${XDG_CONFIG_HOME:-~/.config}/afd/config`, or the file named by
`AFD_CONFIG`, as data: one `KEY=VALUE` per line, nothing is evaluated. Only the keys that are
defaults of command-line options are accepted; an unknown key or a malformed line is reported
and ignored. Variables of the same names in the environment override the file, and
command-line options override both. The defaults themselves are the dataclass defaults of
`TapRequest`, `CaptureRequest` and `PostOptions`; the command line repeats none of them.

Every `PostOptions` field has one entry in `cli.POST_FIELDS` naming its option and its
configuration key, and the options are built from that table.

## Exit codes

`contracts.Exit`. Every `AfdError` becomes one line on standard error and its exit code; any
other exception becomes one line and exit code 1, with a traceback only under `-v`.

| Code | Constant | Raised for |
| --- | --- | --- |
| 0 | `OK` | success |
| 1 | `FAILURE` | any other failure |
| 2 | `USAGE` | a bad option or value, contradictory options, an existing output file |
| 3 | `NOT_ACTIVE` | `stop` with nothing to stop; `status` other than `active` |
| 4 | `CAPTURE_FAILED` | the recorder did not start or died; the `run` command could not be started |
| 5 | `MISSING_DEP` | a required tool is missing or the server is unreachable |
| 6 | `NOT_FOUND` | no such sink, stream or input file |
| 75 | `BUSY` | another `afd` holds the session lock or the capture lock |

## Tests

`python3 -m unittest discover -s tests -t .` runs the hermetic suite; temporary files go under
`tests.scratch.scratch_root()`. Each package has its own tests against mock tools and
synthesized signals (`tests/server`, `tests/capture`, `tests/post`). The command-line tests
(`tests/cli/`) inject in-memory stand-ins for the three packages through `sys.modules` and
drive the real parser, runner and session code: option mapping, configuration precedence,
output naming, the order of a capture and the restore on every way out, signals in each
phase, the `run` program's lifecycle, channel selection, warnings, the session state machine
and its locks, exit codes and the `--json` documents.

`tests/integration/` holds the end-to-end tests for gates G2 to G6, run with `AFD_LIVE=1`.
They start a PipeWire graph of their own in a private runtime directory — no hardware, no
session bus — play one tone per channel with known silence around it, capture it through the
real `afd` command in every mode, and check the file (layout, each tone on its own channel,
the program sample for sample), the manifest, and the server's modules, sinks, default sink
and stream placement before and after, including after a killed worker and after `Ctrl-C` in
a terminal. The player's sink is never the graph's default sink, so a stream that is not put
back where it came from cannot pass for restored.
