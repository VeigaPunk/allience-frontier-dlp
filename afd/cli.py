"""Command-line interface for Allience Frontier DLP."""
from __future__ import annotations

import argparse
import dataclasses
import json
import os
import shutil
import subprocess
import sys
import threading
import traceback
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

from . import __version__, formats
from .config import as_bool, load_config
from .contracts import (
    AfdError,
    Analysis,
    CaptureRequest,
    Exit,
    Output,
    PostOptions,
    TapRequest,
    TargetNotFound,
    UsageError,
    tool,
)
from .runner import (
    CODEC_SUFFIXES,
    UNTAGGED_CODECS,
    CaptureSummary,
    RunOptions,
    choose_output_path,
    one_line,
    output_dict,
    plain_warnings,
    run_capture,
)


def _once(action: Any) -> Any:
    """`action`, refusing an option that is given again: the earlier value would be lost silently."""
    class Once(action):
        given = False

        def __call__(self, parser, namespace, values, option_string=None):
            if self.option_strings and self.given:
                raise argparse.ArgumentError(self, "given more than once")
            self.given = True
            super().__call__(parser, namespace, values, option_string)

    return Once


class _Parser(argparse.ArgumentParser):
    """Options are spelled in full and, unless they are repeatable, given once. Parses once."""

    def __init__(self, **options: Any) -> None:
        super().__init__(allow_abbrev=False, **options)
        for name in (None, "store", "store_true", "store_false"):
            self.register("action", name, _once(self._registry_get("action", name)))

    def error(self, message: str) -> None:
        raise UsageError(message)


def _dataclass_defaults(cls: Any) -> Dict[str, Any]:
    values: Dict[str, Any] = {}
    for item in dataclasses.fields(cls):
        if item.default is not dataclasses.MISSING:
            values[item.name] = item.default
        elif item.default_factory is not dataclasses.MISSING:
            values[item.name] = item.default_factory()
    return values


_TAP_DEFAULTS = dataclasses.asdict(TapRequest())
_POST_DEFAULTS = dataclasses.asdict(PostOptions())
_CAPTURE_DEFAULTS = _dataclass_defaults(CaptureRequest)
_BACKENDS = ("auto", "ffmpeg-pulse", "parec", "pw-record")


def _float(value: str) -> float:
    try:
        return float(value)
    except ValueError:
        raise UsageError("expected a number, got %r" % value)


def _int(value: str) -> int:
    try:
        return int(value)
    except ValueError:
        raise UsageError("expected an integer, got %r" % value)


def _setting(
    args: argparse.Namespace,
    config: Mapping[str, str],
    name: str,
    key: str,
    default: Any,
    convert: Optional[Callable[[str], Any]] = None,
) -> Any:
    value = getattr(args, name, None)
    if value is not None:
        return value
    if key in config:
        raw = config[key]
        return convert(raw) if convert is not None else raw
    return default


def _boolean(key: str) -> Callable[[str], bool]:
    return lambda value: as_bool(value, key)


def _negative_setting(
    args: argparse.Namespace,
    config: Mapping[str, str],
    name: str,
    key: str,
    default: bool,
) -> bool:
    value = getattr(args, name, None)
    if value is not None:
        return value
    if key in config:
        return not as_bool(config[key], key)
    return default


def _nonnegative(value: float, name: str) -> float:
    if value < 0:
        raise UsageError("%s must not be negative" % name)
    return value


class _PostField(NamedTuple):
    """How one `PostOptions` field is spelled on the command line and in the configuration."""
    dest: str       # argparse destination
    key: str        # configuration key
    kind: str       # negated | flag | number | duration | integer | text | layout | tags


# Every PostOptions field has exactly one entry; `_post_options` builds the dataclass from it.
POST_FIELDS: Dict[str, _PostField] = {
    "trim": _PostField("trim", "AFD_NO_TRIM", "negated"),
    "threshold_db": _PostField("threshold", "AFD_THRESHOLD", "number"),
    "min_silence_s": _PostField("min_silence", "AFD_MIN_SILENCE", "duration"),
    "pad_s": _PostField("pad", "AFD_PAD", "duration"),
    "split": _PostField("split", "AFD_SPLIT", "flag"),
    "split_gap_s": _PostField("gap", "AFD_GAP", "duration"),
    "codec": _PostField("codec", "AFD_CODEC", "text"),
    "bits": _PostField("bits", "AFD_BITS", "integer"),
    "bitrate": _PostField("bitrate", "AFD_BITRATE", "text"),
    "select": _PostField("select", "AFD_SELECT", "layout"),
    "fold": _PostField("fold", "AFD_FOLD", "flag"),
    "downmix": _PostField("downmix", "AFD_DOWNMIX", "layout"),
    "manifest": _PostField("manifest", "AFD_NO_MANIFEST", "negated"),
    "tags": _PostField("tag", "AFD_TAG", "tags"),
}


def _layout(value: Optional[str]) -> Optional[str]:
    if value:
        try:
            formats.layout_channels(value)
        except ValueError as exc:
            raise UsageError(str(exc))
    return value or None


def _tags(values: Sequence[str]) -> Tuple[Tuple[str, str], ...]:
    """NAME=VALUE items; a name given again replaces the earlier one."""
    tags: Dict[str, str] = {}
    for item in values:
        name, separator, value = item.partition("=")
        name = name.strip().lower()
        if not separator or not name or not (name.isascii() and name.isprintable()):
            raise UsageError("a tag is NAME=VALUE, got %r" % item)
        tags[name] = value
    return tuple(tags.items())


def _post_value(args: argparse.Namespace, config: Mapping[str, str], field: _PostField, default: Any) -> Any:
    option = "--" + field.dest.replace("_", "-")
    if field.kind == "negated":
        return _negative_setting(args, config, field.dest, field.key, default)
    if field.kind == "flag":
        return bool(_setting(args, config, field.dest, field.key, default, _boolean(field.key)))
    if field.kind == "number":
        return _float(str(_setting(args, config, field.dest, field.key, default)))
    if field.kind == "duration":
        return _nonnegative(_float(str(_setting(args, config, field.dest, field.key, default))), option)
    if field.kind == "tags":
        return _tags(_setting(args, config, field.dest, field.key, default, lambda value: [value]))
    if field.kind == "integer":
        return _setting(args, config, field.dest, field.key, default, _int)
    value = _setting(args, config, field.dest, field.key, default)
    return _layout(value) if field.kind == "layout" else value


def _post_options(args: argparse.Namespace, config: Mapping[str, str]) -> PostOptions:
    options = PostOptions(**{
        name: _post_value(args, config, field, _POST_DEFAULTS[name])
        for name, field in POST_FIELDS.items()
    })
    if options.codec not in CODEC_SUFFIXES:
        raise UsageError("unknown codec: %s" % options.codec)
    if options.bits not in (None, 16, 24, 32):
        raise UsageError("--bits must be 16, 24 or 32")
    # Contradictions are refused here, before anything is captured, not after the recording.
    if options.fold and options.downmix:
        raise UsageError("--fold and --downmix are mutually exclusive")
    if options.select and (options.fold or options.downmix):
        raise UsageError("--select cannot be combined with --fold or --downmix")
    if options.split and not options.trim:
        raise UsageError("--split needs trimming; do not combine it with --no-trim")
    if options.tags and options.codec in UNTAGGED_CODECS:
        raise UsageError("a %s file cannot hold tags; leave out --tag or choose another codec" % options.codec)
    if options.split_gap_s <= 0:
        raise UsageError("--gap must be positive")
    return options


def _target_request(args: argparse.Namespace, config: Mapping[str, str]) -> TapRequest:
    command_target = any(getattr(args, name, None) is not None for name in ("sink", "app", "system"))
    if command_target:
        monitored = getattr(args, "sink", None)
        selectors = tuple(getattr(args, "app", None) or ())
        system = bool(getattr(args, "system", False))
    else:
        monitored = config.get("AFD_SINK")
        selectors = (config["AFD_APP"],) if config.get("AFD_APP") else ()
        system = as_bool(config["AFD_SYSTEM"], "AFD_SYSTEM") if "AFD_SYSTEM" in config else False
    if args.command == "run":
        # A configured default target (AFD_APP, AFD_SYSTEM, AFD_SINK) does not apply to `run`.
        mode, selectors = "exec", ()
    elif system:
        if selectors:
            raise UsageError("--system and --app are mutually exclusive")
        mode = "system"
    elif selectors:
        mode = "isolate"
    else:
        mode = "monitor"
    # TapRequest.sink is the sink to monitor, or in every other mode the sink that keeps the
    # rerouted audio audible.
    if mode == "monitor":
        if getattr(args, "listen_sink", None) is not None:
            raise UsageError("--listen-sink needs --app, --system or run: a monitor capture reroutes nothing")
        sink = monitored
    else:
        sink = _setting(args, config, "listen_sink", "AFD_LISTEN_SINK", None)
    layout = _layout(_setting(args, config, "layout", "AFD_LAYOUT", _TAP_DEFAULTS["layout"]))
    rate = _setting(args, config, "rate", "AFD_RATE", _TAP_DEFAULTS["rate"], _int)
    if rate is not None and rate <= 0:
        raise UsageError("--rate must be positive")
    wait = _nonnegative(_float(str(_setting(args, config, "wait", "AFD_WAIT", _TAP_DEFAULTS["wait_s"]))), "--wait")
    return TapRequest(
        mode=mode,
        sink=sink,
        selectors=selectors,
        layout=layout,
        rate=rate,
        listen=_negative_setting(args, config, "listen", "AFD_NO_LISTEN", _TAP_DEFAULTS["listen"]),
        follow=_negative_setting(args, config, "follow", "AFD_NO_FOLLOW", _TAP_DEFAULTS["follow"]),
        wait_s=wait,
    )


def _run_options(args: argparse.Namespace, config: Mapping[str, str]) -> RunOptions:
    tap = _target_request(args, config)
    post = _post_options(args, config)
    duration = _setting(args, config, "duration", "AFD_DURATION", _CAPTURE_DEFAULTS["duration_s"], _float)
    silence = _setting(args, config, "stop_after_silence", "AFD_STOP_AFTER_SILENCE", _CAPTURE_DEFAULTS["stop_after_silence_s"], _float)
    if duration is not None and duration <= 0:
        raise UsageError("--duration must be positive")
    if silence is not None and silence <= 0:
        raise UsageError("--stop-after-silence must be positive")
    threshold = _setting(args, config, "threshold", "AFD_THRESHOLD", _CAPTURE_DEFAULTS["silence_threshold_db"], _float)
    backend = str(_setting(args, config, "backend", "AFD_BACKEND", _CAPTURE_DEFAULTS["backend"]))
    if backend not in _BACKENDS:
        raise UsageError("unknown capture backend: %s" % backend)
    return RunOptions(
        tap=tap,
        backend=backend,
        duration_s=duration,
        stop_after_silence_s=silence,
        post=post,
        silence_threshold_db=threshold,
        output=_setting(args, config, "output", "AFD_OUTPUT", None),
        keep_master=bool(_setting(args, config, "keep_master", "AFD_KEEP_MASTER", False, _boolean("AFD_KEEP_MASTER"))),
    )


def _add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="machine-readable output")
    parser.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS, help="suppress human result output")
    parser.add_argument("-v", "--verbose", action="count", default=argparse.SUPPRESS, help="show diagnostics and tracebacks")


def _add_target(parser: argparse.ArgumentParser) -> None:
    target = parser.add_mutually_exclusive_group()
    target.add_argument("--sink", metavar="NAME", help="record the monitor of this sink (default: the default sink)")
    target.add_argument("--app", metavar="SEL", action="append",
                        help="isolate the matching playback streams: a stream index or a regular expression; repeatable")
    target.add_argument("--system", action="store_true", default=None,
                        help="capture everything by taking over the default sink")


def _add_capture_options(parser: argparse.ArgumentParser, targets: bool = True) -> None:
    if targets:
        _add_target(parser)
    parser.add_argument("--layout", help="capture-sink channel layout, e.g. 5.1 or FL+FR+LFE (default: match the program)")
    parser.add_argument("--rate", type=int, metavar="HZ", help="capture-sink sample rate (default: match the program)")
    parser.add_argument("--no-listen", dest="listen", action="store_false", default=None, help="do not keep rerouted audio audible")
    parser.add_argument("--listen-sink", metavar="NAME", help="sink that keeps rerouted audio audible (default: the default sink)")
    parser.add_argument("--listen", dest="listen", action="store_true", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--no-follow", dest="follow", action="store_false", default=None, help="do not take matching streams that start later")
    parser.add_argument("--follow", dest="follow", action="store_true", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--wait", type=float, metavar="SEC", help="wait this long for the first matching stream")
    parser.add_argument("--backend", choices=_BACKENDS, help="recorder to use (default: auto)")
    parser.add_argument("--duration", type=float, metavar="SEC", help="stop after this long")
    parser.add_argument("--stop-after-silence", type=float, metavar="SEC", help="stop once audio was heard and this much silence followed")


def _add_post_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--no-trim", dest="trim", action="store_false", default=None, help="keep leading and trailing silence")
    parser.add_argument("--trim", dest="trim", action="store_true", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--threshold", type=float, metavar="DB", help="silence threshold in dBFS")
    parser.add_argument("--min-silence", type=float, metavar="SEC", help="shorter dips count as program, not silence")
    parser.add_argument("--pad", type=float, metavar="SEC", help="silence kept before and after the program")
    parser.add_argument("--split", action="store_true", default=None, help="write one file per program section")
    parser.add_argument("--gap", type=float, metavar="SEC", help="silence that separates program sections")
    parser.add_argument("--codec", choices=tuple(CODEC_SUFFIXES), help="output codec (default: %s)" % _POST_DEFAULTS["codec"])
    parser.add_argument("--bits", type=int, choices=(16, 24, 32), help="output bit depth (default: the most the codec keeps of the capture)")
    parser.add_argument("--bitrate", help="bitrate for a lossy codec")
    parser.add_argument("--select", metavar="LAYOUT", help="keep only this layout's channels, unmixed")
    parser.add_argument("--fold", action="store_true", default=None, help="drop channels that stayed silent")
    parser.add_argument("--downmix", metavar="LAYOUT", help="mix down to this channel layout")
    parser.add_argument("--tag", metavar="NAME=VALUE", action="append", help="write this tag (title, artist, ...) into the file; repeatable")
    parser.add_argument("--no-manifest", dest="manifest", action="store_false", default=None, help="do not write the JSON manifest")
    parser.add_argument("--manifest", dest="manifest", action="store_true", default=None, help=argparse.SUPPRESS)


def _add_output(parser: argparse.ArgumentParser, master: bool = True) -> None:
    parser.add_argument("-o", "--output", metavar="OUT", help="output file or directory; an existing file is never overwritten")
    if master:
        parser.add_argument("--keep-master", action="store_true", default=None, help="keep the lossless master after a successful capture")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="afd",
        description="Record what a Linux audio output is playing, with the channels the program really has.",
    )
    parser.set_defaults(json=False, quiet=False, verbose=0)
    parser.add_argument("--version", action="version", version="afd %s" % __version__)
    _add_common(parser)
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")

    def capture_command(name: str, help_text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text, description=help_text)
        _add_common(sub)
        _add_capture_options(sub, targets=name != "run")
        _add_post_options(sub)
        _add_output(sub)
        return sub

    def plain_command(name: str, help_text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=help_text, description=help_text)
        _add_common(sub)
        return sub

    capture_command("record", "capture in the foreground; Ctrl-C finishes cleanly")
    run = capture_command("run", "play CMD into the capture sink and record until it exits")
    run.usage = "afd run [OPTIONS] [-o OUT] -- CMD [ARG ...]"
    run.add_argument("exec_command", nargs=argparse.REMAINDER, metavar="CMD", help=argparse.SUPPRESS)
    capture_command("start", "same as record, in the background")
    plain_command("stop", "finish the background capture; repair leftovers")
    capture_command("toggle", "stop if a background capture is active, start otherwise")
    plain_command("status", "active, inactive or stale")
    plain_command("devices", "list sinks and playback streams with their layouts")
    plain_command("doctor", "check the tools and the audio server")

    analyze = plain_command("analyze", "channel distribution, loudness and silence of a file")
    analyze.add_argument("file")
    analyze.add_argument("--threshold", type=float, metavar="DB", help="silence threshold in dBFS")

    verify = plain_command("verify", "check files against the size and checksum in their manifests")
    verify.add_argument("files", nargs="+", metavar="FILE")

    trim = plain_command("trim", "post-process an existing audio file")
    trim.add_argument("file")
    _add_post_options(trim)
    _add_output(trim, master=False)

    # Internal: the detached process behind `start`. Not listed in the help.
    worker = commands.add_parser("_worker")
    worker.add_argument("session_id")
    worker.add_argument("arguments", nargs=argparse.REMAINDER)
    return parser


def parse_args(
    argv: Optional[Sequence[str]] = None,
    environ: Optional[Mapping[str, str]] = None,
    warn: Optional[Callable[[str], None]] = None,
) -> argparse.Namespace:
    raw = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    if not raw:
        parser.print_usage(sys.stderr)
        raise UsageError("a command is required (see afd --help)")
    args = parser.parse_args(raw)
    emit = warn
    if emit is None:
        emit = lambda message: print("afd: %s" % message, file=sys.stderr)
    config = load_config(environ=environ, warn=emit)
    args.config = config
    args.forwarded = raw[raw.index(args.command) + 1:] if args.command in raw else []
    if args.command in ("record", "run", "start", "toggle"):
        args.run_options = _run_options(args, config)
    elif args.command == "trim":
        args.post_options = _post_options(args, config)
    elif args.command == "analyze":
        args.threshold_db = _float(str(_setting(args, config, "threshold", "AFD_THRESHOLD", _POST_DEFAULTS["threshold_db"])))
    return args


class _LiveStatus:
    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled
        self.dirty = False

    def __call__(self, progress: Any) -> None:
        if not self.enabled:
            return
        elapsed = int(progress.elapsed_s)
        line = " %02d:%02d:%02d | heard audio: %s | silent for %.1fs" % (
            elapsed // 3600,
            (elapsed // 60) % 60,
            elapsed % 60,
            "yes" if progress.heard_audio else "no",
            progress.silent_for_s,
        )
        print("\r\x1b[2K" + line, end="", file=sys.stderr, flush=True)
        self.dirty = True

    def close(self) -> None:
        if self.enabled and self.dirty:
            print(file=sys.stderr)
            self.dirty = False


def _warn(message: str) -> None:
    print("afd: warning: %s" % message, file=sys.stderr)


def _number(value: Optional[float], digits: int = 1) -> str:
    return "-" if value is None else ("%.*f" % (digits, value))


def _print_levels(analysis: Analysis, channels: Optional[Sequence[str]] = None) -> None:
    """Loudness and the per-channel table; `channels` limits the table to those names."""
    loudness = analysis.loudness
    print("loudness:       %s LUFS integrated, %s LU range, %s dBTP true peak" % (
        _number(loudness.integrated_lufs), _number(loudness.range_lu), _number(loudness.true_peak_dbtp)))
    for first, second in analysis.duplicates:
        print("duplicate:      %s and %s carry the same signal" % (first, second))
    print("channel         peak dBFS   RMS dBFS   active   energy")
    for channel in analysis.channels:
        if channels is not None and channel.name not in channels:
            continue
        print("%-15s %10s %10s   %-6s %6.1f%%" % (
            channel.name,
            _number(channel.peak_dbfs),
            _number(channel.rms_dbfs),
            "yes" if channel.active else "no",
            channel.energy_share * 100.0,
        ))


def _print_analysis(analysis: Analysis) -> None:
    print("duration:       %.3f s" % analysis.duration_s)
    print("sample rate:    %d Hz" % analysis.rate)
    print("layout:         %s declared, %s effective" % (
        analysis.layout, analysis.effective_layout or "none (silent)"))
    print("silence:        %.3f s leading, %.3f s trailing" % (analysis.leading_silence_s, analysis.trailing_silence_s))
    if len(analysis.sections) > 1:
        print("sections:       %s" % ", ".join("%.3f-%.3f s" % section for section in analysis.sections))
    _print_levels(analysis)


def _print_output(output: Output, source_duration_s: Optional[float], source: str, downmix: bool) -> None:
    """One written file. Its analysis is of the program in the source's layout, before any
    channel was dropped or mixed, so the table says which of those channels the file holds."""
    analysis = output.analysis
    print("file:           %s" % output.path)
    if output.manifest_path:
        print("manifest:       %s" % output.manifest_path)
    print("format:         %s%s, %s, %d Hz" % (
        output.codec, ", %d-bit" % output.bits if output.bits else "", output.layout, output.rate))
    length = "%.3f s" % (output.end_s - output.start_s)
    if source_duration_s is None:
        print("length:         %s, from %.3f s of the %s" % (length, output.start_s, source))
    else:
        print("length:         %s (trimmed: %.3f s before, %.3f s after)" % (
            length, output.start_s, max(0.0, source_duration_s - output.end_s)))
    held = [channel.name for channel in analysis.channels]
    try:
        kept = formats.layout_channels(output.layout)
    except ValueError:
        kept = tuple(held)
    if downmix:
        print("mixed down:     from %s; the levels below are from before the mix" % analysis.layout)
        _print_levels(analysis)
    elif set(kept) < set(held):
        print("left out:       %s (no signal)" % ", ".join(name for name in held if name not in kept))
        _print_levels(analysis, kept)
    else:
        _print_levels(analysis)


_STOP_REASONS = {
    "stop-event": "stopped",
    "duration": "the set duration elapsed",
    "silence": "silence followed the program",
    "source-gone": "the source disappeared",
}


def _print_summary(summary: CaptureSummary, args: argparse.Namespace) -> None:
    if args.json:
        print(json.dumps(summary.as_dict(), sort_keys=True, separators=(",", ":")))
        return
    if args.verbose:
        print("afd: recorder: %s" % " ".join(summary.capture.command), file=sys.stderr)
    if args.quiet:
        return
    capture = summary.capture
    reason = _STOP_REASONS.get(capture.stop_reason, capture.stop_reason)
    if summary.command_exit_status is not None and capture.stop_reason == "stop-event":
        reason = "the command exited"
    print("captured:       %.3f s of %s at %d Hz via %s; %s" % (
        capture.duration_s, summary.declared_layout, capture.spec.rate, capture.backend, reason))
    if summary.select and summary.mono_program:
        print("program:        %s (a mono program plays on both front channels; "
              "--layout mono records it as one)" % summary.select)
    elif summary.select:
        print("program:        %s (the channels the captured streams have)" % summary.select)
    for output in summary.outputs:
        _print_output(output, capture.duration_s, "capture", bool(args.run_options.post.downmix))
    if summary.master_kept:
        print("master:         %s (kept)" % summary.master_path)
    if summary.command_exit_status is not None:
        print("command status: %d" % summary.command_exit_status)


def _capture_from_args(
    args: argparse.Namespace,
    command: Optional[Sequence[str]] = None,
    stop: Optional[threading.Event] = None,
    on_open: Optional[Callable[[Path], None]] = None,
) -> CaptureSummary:
    live = _LiveStatus(not args.json and not args.quiet and sys.stderr.isatty())

    def warn(message: str) -> None:
        live.close()
        _warn(message)

    try:
        return run_capture(args.run_options, command=command, stop=stop, on_progress=live, on_open=on_open, warn=warn)
    finally:
        live.close()


def _input_file(args: argparse.Namespace) -> Path:
    source = Path(args.file).expanduser()
    if not source.is_file():
        raise TargetNotFound("audio file not found: %s" % source)
    return source


def _trim(args: argparse.Namespace) -> int:
    from . import post as post_package

    source = _input_file(args)
    options = args.post_options
    out = choose_output_path(
        args.output or args.config.get("AFD_OUTPUT"),
        (),
        0.0,
        options.codec,
        options.split,
        input_path=source,
    )
    noted: List[str] = []

    def note(message: str) -> None:
        if message and message not in noted:
            noted.append(message)
            _warn(message)

    with plain_warnings(note):
        outputs = post_package.process(source, out, options, {"source": {"path": str(source)}, "capture": {}})
    if args.json:
        print(json.dumps(
            {"outputs": [output_dict(item) for item in outputs], "warnings": noted},
            sort_keys=True, separators=(",", ":")))
    elif not args.quiet:
        for item in outputs:
            _print_output(item, None, "input", bool(options.downmix))
    return Exit.OK


def _analyze(args: argparse.Namespace) -> int:
    from . import post as post_package

    source = _input_file(args)
    with plain_warnings(_warn):
        analysis = post_package.analyze(source, threshold_db=args.threshold_db)
    if args.json:
        print(json.dumps(dataclasses.asdict(analysis), sort_keys=True, separators=(",", ":")))
    else:
        _print_analysis(analysis)
    return Exit.OK


def _verify(args: argparse.Namespace) -> int:
    from . import post as post_package

    status = Exit.OK
    report: List[Dict[str, Any]] = []
    for name in args.files:
        path = Path(name).expanduser()
        try:
            problems = post_package.verify(path)
        except TargetNotFound as exc:
            # The other files are still worth checking.
            problems = [str(exc)]
            status = Exit.NOT_FOUND
        if problems and status == Exit.OK:
            status = Exit.FAILURE
        report.append({"path": str(path), "ok": not problems, "problems": problems})
    if args.json:
        print(json.dumps({"files": report}, sort_keys=True, separators=(",", ":")))
        return status
    for entry in report:
        if entry["problems"]:
            print("afd: %s: %s" % (entry["path"], "; ".join(entry["problems"])), file=sys.stderr)
        elif not args.quiet:
            print("%s: OK" % entry["path"])
    return status


def _shape(channels: Sequence[str], channel_map: Sequence[str]) -> str:
    """Layout name, or the server's own position names when they have no ffmpeg name."""
    return formats.layout_name(channels) if channels else ",".join(channel_map) or "unknown"


def _table(rows: Sequence[Sequence[str]]) -> None:
    widths = [max(len(row[column]) for row in rows) for column in range(len(rows[0]) - 1)]
    for row in rows:
        cells = [cell.ljust(width) for cell, width in zip(row, widths)] + [row[-1]]
        print("  ".join(cells).rstrip())


def _devices(args: argparse.Namespace) -> int:
    from . import server

    sinks = server.list_sinks()
    streams = server.list_streams()
    if args.json:
        print(json.dumps({"sinks": [dataclasses.asdict(item) for item in sinks], "streams": [dataclasses.asdict(item) for item in streams]}, sort_keys=True, separators=(",", ":")))
        return Exit.OK
    print("Sinks (* = default)")
    rows = [("", "INDEX", "NAME", "LAYOUT", "RATE", "STATE", "DESCRIPTION")]
    for sink in sinks:
        rows.append(("*" if sink.is_default else "", str(sink.index), sink.name,
                     _shape(sink.channels, sink.channel_map), "%d Hz" % sink.spec.rate,
                     sink.state.lower(), sink.description))
    _table(rows)
    print()
    if not streams:
        print("No playback streams: nothing is playing through the audio server.")
        return Exit.OK
    print("Playback streams (--app takes an INDEX, or a regular expression on APPLICATION, BINARY or MEDIA)")
    rows = [("INDEX", "APPLICATION", "BINARY", "LAYOUT", "RATE", "VOLUME", "SINK", "MEDIA")]
    for stream in streams:
        if stream.muted:
            volume = "muted"
        elif stream.volume_percent is None:
            volume = "-"
        else:
            volume = "%.0f%%" % stream.volume_percent
        if stream.corked:
            volume += ", paused"
        rows.append((str(stream.index), stream.app_name or "-", stream.app_binary or "-",
                     _shape(stream.channels, stream.channel_map), "%d Hz" % stream.spec.rate,
                     volume, stream.sink_name, stream.media_name or "-"))
    _table(rows)
    return Exit.OK


_PULSE_UTILS = "pulseaudio-utils (Debian, Ubuntu, Fedora) or libpulse (Arch)"
_PIPEWIRE_TOOLS = "pipewire-bin (Debian, Ubuntu), pipewire-utils (Fedora) or pipewire (Arch)"

# name -> (package, what afd uses it for). The first three are required.
_TOOLS = (
    ("ffmpeg", "ffmpeg", "records, measures and encodes"),
    ("ffprobe", "ffmpeg", "reads the format of audio files"),
    ("pactl", _PULSE_UTILS, "talks to the audio server"),
    ("parec", _PULSE_UTILS, "capture backend for layouts ffmpeg's pulse input cannot request"),
    ("pw-record", _PIPEWIRE_TOOLS, "capture backend for layouts ffmpeg's pulse input cannot request"),
    ("pw-dump", _PIPEWIRE_TOOLS, "reads whether PipeWire upmixes a stream"),
    ("pw-cli", _PIPEWIRE_TOOLS, "switches PipeWire upmixing off for a captured stream"),
    ("pw-metadata", _PIPEWIRE_TOOLS, "reads the rates PipeWire runs at"),
    ("notify-send", "libnotify-bin (Debian, Ubuntu) or libnotify (Fedora, Arch)",
     "desktop notifications for background captures"),
)
_REQUIRED_TOOLS = ("ffmpeg", "ffprobe", "pactl")
_PIPEWIRE_ONLY_TOOLS = ("pw-record", "pw-dump", "pw-cli", "pw-metadata")


def _server_name() -> Optional[str]:
    """What the audio server calls itself, e.g. "PulseAudio (on PipeWire 1.2.7)"."""
    try:
        completed = subprocess.run(
            [tool("pactl"), "info"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, universal_newlines=True, timeout=10,
            env=dict(os.environ, LC_ALL="C"),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in completed.stdout.splitlines():
        if line.startswith("Server Name:"):
            return line.split(":", 1)[1].strip() or None
    return None


def _doctor(args: argparse.Namespace) -> int:
    report: Dict[str, Any] = {"toolchain": None, "server": None, "tools": {}, "missing": [], "optional": []}
    missing: List[Dict[str, Any]] = report["missing"]

    def require(name: str, package: str, error: Optional[str] = None) -> None:
        entry = {"tool": name, "package": package}
        if error:
            entry["error"] = error
        missing.append(entry)

    packages = {name: package for name, package, _ in _TOOLS}
    for name, _package, _purpose in _TOOLS:
        report["tools"][name] = shutil.which(tool(name))

    try:
        from . import capture

        toolchain = capture.probe()
        report["toolchain"] = dataclasses.asdict(toolchain)
        report["tools"]["ffmpeg"] = toolchain.ffmpeg
        if shutil.which(toolchain.ffprobe) is None:
            require("ffprobe", packages["ffprobe"])
        if not toolchain.backends:
            require("a capture backend", "an ffmpeg built with the pulse input device, or parec: "
                    + _PULSE_UTILS)
    except AfdError as exc:
        require("ffmpeg", packages["ffmpeg"], one_line(exc))

    try:
        from . import server

        sinks = server.list_sinks()
        default = [sink.name for sink in sinks if sink.is_default]
        report["server"] = {"ok": True, "name": _server_name(), "sinks": len(sinks),
                            "default_sink": default[0] if default else None}
    except AfdError as exc:
        report["server"] = {"ok": False, "error": one_line(exc)}
        if report["tools"]["pactl"] is None:
            require("pactl", packages["pactl"], one_line(exc))
        else:
            require("a running audio server", "PipeWire with pipewire-pulse, or PulseAudio", one_line(exc))

    server_info = report["server"]
    on_pipewire = "PipeWire" in str(server_info.get("name") or "")
    for name, package, purpose in _TOOLS:
        if name in _REQUIRED_TOOLS or report["tools"][name] is not None:
            continue
        if name in _PIPEWIRE_ONLY_TOOLS and server_info.get("ok") and not on_pipewire:
            continue
        report["optional"].append({"tool": name, "package": package, "purpose": purpose})

    if args.json:
        print(json.dumps(report, sort_keys=True, separators=(",", ":")))
        return Exit.MISSING_DEP if missing else Exit.OK

    toolchain = report["toolchain"]
    if toolchain:
        print("ffmpeg:         %s (%s)" % (toolchain["ffmpeg"], toolchain["ffmpeg_version"]))
        print("backends:       %s" % (", ".join(toolchain["backends"]) or "none"))
    if server_info.get("ok"):
        print("audio server:   %s; %d sink%s, default %s" % (
            server_info["name"] or "reachable", server_info["sinks"],
            "" if server_info["sinks"] == 1 else "s", server_info["default_sink"] or "none"))
    else:
        print("audio server:   not reachable: %s" % server_info["error"])
    found = [name for name, _package, _purpose in _TOOLS
             if name not in _REQUIRED_TOOLS and report["tools"][name] is not None]
    print("optional tools: %s" % (", ".join(found) or "none"))
    for entry in report["optional"]:
        print("not installed:  %s (%s); package: %s" % (entry["tool"], entry["purpose"], entry["package"]))
    for entry in missing:
        print("MISSING:        %s; install %s" % (entry["tool"], entry["package"]))
        if entry.get("error") and args.verbose:
            print("                %s" % entry["error"])
    print("afd is ready to capture." if not missing else "afd cannot capture until the above is installed.")
    return Exit.MISSING_DEP if missing else Exit.OK


def _execute_record_arguments(
    arguments: Sequence[str],
    on_open: Optional[Callable[[Path], None]] = None,
) -> Mapping[str, Any]:
    forwarded = list(arguments)
    if forwarded and forwarded[0] == "--":
        forwarded = forwarded[1:]
    args = parse_args(["record"] + forwarded)
    return _capture_from_args(args, on_open=on_open).as_dict()


def _dispatch(args: argparse.Namespace) -> int:
    if args.command in ("record", "run"):
        command = None
        if args.command == "run":
            command = list(args.exec_command)
            if command and command[0] == "--":
                command = command[1:]
            if not command:
                raise UsageError("run requires a command after --")
        summary = _capture_from_args(args, command=command)
        _print_summary(summary, args)
        return Exit.OK
    if args.command in ("start", "stop", "toggle", "status"):
        from . import session

        function = {"start": session.start, "stop": session.stop, "toggle": session.toggle, "status": session.status}[args.command]
        if args.command in ("start", "toggle"):
            return function(args.forwarded, json_output=args.json)
        return function(json_output=args.json)
    if args.command == "_worker":
        from . import session

        arguments = list(args.arguments)
        if arguments and arguments[0] == "--":
            arguments = arguments[1:]
        return session.worker(args.session_id, arguments, _execute_record_arguments)
    if args.command == "devices":
        return _devices(args)
    if args.command == "analyze":
        return _analyze(args)
    if args.command == "verify":
        return _verify(args)
    if args.command == "trim":
        return _trim(args)
    if args.command == "doctor":
        return _doctor(args)
    raise UsageError("a command is required (see afd --help)")


def main(argv: Optional[Sequence[str]] = None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    args: Optional[argparse.Namespace] = None
    try:
        args = parse_args(raw)
        return int(_dispatch(args))
    except AfdError as exc:
        print("afd: %s" % exc, file=sys.stderr)
        return int(exc.exit_code)
    except KeyboardInterrupt:
        print("afd: interrupted", file=sys.stderr)
        return int(Exit.FAILURE)
    except Exception as exc:
        if (args is not None and args.verbose) or (args is None and ("-v" in raw or "--verbose" in raw)):
            traceback.print_exc()
        else:
            print("afd: %s: %s" % (type(exc).__name__, exc), file=sys.stderr)
        return int(Exit.FAILURE)
