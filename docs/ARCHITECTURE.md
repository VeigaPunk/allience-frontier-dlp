# Architecture

`afd` records what an application is playing: it taps a PipeWire (through `pipewire-pulse`) or
PulseAudio server, records the tap losslessly, restores the server, and turns the recording
into a trimmed file with the program's channel layout and a manifest.

Python 3.9+, standard library only. The audio work is done by external processes: `ffmpeg`,
`ffprobe` and `pactl` are required, `parec`, `pw-record` and `playerctl` optional. The binding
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
exit codes, and three lookups: `runtime_dir()`, `capture_sink_name()` and `tool()`.
`afd.formats` holds the PulseAudio ↔ ffmpeg channel tables, the layout table, the sample
formats, and `ffmpeg_pulse_is_faithful()`, which says whether ffmpeg's pulse input can record a
given layout unmixed and label it correctly.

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
- **Signals.** The first `SIGINT`, `SIGTERM` or `SIGHUP` sets the recorder's stop event; the
  capture finishes and the file is written. A second `SIGINT` aborts: the tap is still closed,
  the master is kept, nothing is encoded.
- **The master survives everything but success.** It is written into the runtime directory as
  `master-<id>.caf` and deleted only after `process` returned, unless `--keep-master` is given.
  Whenever a capture does not finish, the path of its master is reported.
- **Nothing is overwritten.** A file named with `-o` that exists is refused before the tap is
  opened. A generated name that is taken gets a numeric suffix, because refusing it would
  strand a finished recording.
- **One capture per runtime directory.** The runner holds `cli-capture.lock` (a `flock`) from
  before `open_tap` until after `Tap.close()`; a second capture fails with `Busy` (exit 75)
  before it touches the server. The kernel releases the lock when its holder dies. It is not
  held during post-processing: a new capture may start while the previous one is encoded.
- **Warnings travel.** `Tap.warnings`, `CaptureResult.warnings`, `RestoreReport.warnings` and
  the `RuntimeWarning`s raised by post-processing are printed as plain lines as they become
  known, returned in the `--json` document, and — for the tap and the recorder — passed to
  post-processing in the manifest context.

### The program started by `afd run`

`afd run -- CMD` opens an `exec` tap and starts `CMD` with `PULSE_SINK` set to
`Tap.sink_name`. `CMD` is started when the recorder first reports progress (or after five
seconds without a report): what a program plays before the recorder is attached to the sink
would be lost. When `CMD` exits, the stop event is set and its exit status goes into the
summary. `CMD` runs in its own session; when the capture ends first, its process group gets
`SIGTERM` and then `SIGKILL`, and the parent-death signal ends it if `afd` itself is killed.

### Which channels reach the file

In `isolate` mode the capture sink has the channel map of the stream it receives, and in
`monitor` mode the recording has the layout of the monitored sink. In `system` and `exec` mode
the sink is created before the program is known, so without `--layout` it is 7.1 with channel
mixing off, and `Tap.channels` — and with it the master — can hold more channels than the
program.

After such a capture the runner takes the channels of every stream the tap reports
(`Tap.streams()`), forms their union in the master's channel order, and, when that is fewer
channels than the master has, passes the layout as `PostOptions.select`. Post-processing then
keeps exactly those channels, unmixed; a channel it would drop that carries signal is kept,
with a warning. Nothing is selected when the user decided the channels (`--layout`, `--fold`,
`--downmix`, or `--select` itself), when the tap saw no stream, or when a stream's channels
are unknown or not part of the master.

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
| `ready-<id>` | Created by the worker once its tap is open. |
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
  result file and prints the path of every file written. When the worker is gone without a
  result it calls `afd.server.repair()` and prints `repaired`. Without any session it reports
  `NotActive` (exit 3), or repairs when the server still holds leftovers.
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

`python3 -m unittest discover -s tests -t .` runs the hermetic suite. The command-line tests
(`tests/cli/`) inject in-memory stand-ins for the three packages through `sys.modules` and
drive the real parser, runner and session code: option mapping, configuration precedence,
output naming, the order of a capture and the restore on every way out, signals, the `run`
program's lifecycle, channel selection, warnings, the session state machine and its locks,
exit codes and the `--json` documents.

`tests/integration/` holds the end-to-end tests for gates G2 to G6, run with `AFD_LIVE=1`.
They start a PipeWire graph of their own in a private runtime directory — no hardware, no
session bus — play one tone per channel with known silence around it, capture it through the
real `afd` command in every mode, and check the file (layout, each tone on its own channel,
the program sample for sample), the manifest, and the server's modules, sinks, default sink
and stream placement before and after, including after a killed worker. With
`AFD_LIVE_SERVER=session` they run on the caller's own server under the rules of the contract.
