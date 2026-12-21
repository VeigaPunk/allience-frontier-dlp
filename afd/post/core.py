"""Public trim, analysis and encoding entry points."""
from __future__ import annotations

import json
import math
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Mapping, Optional, Tuple

from afd import contracts, formats
from .encode import ask_ahead, default_suffix, encode, ffmpeg_version, file_digest, widen_range
from .scan import Scan, StreamInfo, probe, scan, survey


def analyze(path: Path, threshold_db: float = -80.0) -> contracts.Analysis:
    """Analyze the first audio stream without changing it.

    A channel is active when its sample peak is at least ``threshold_db``.
    Consequently dither and other noise wholly below that threshold do not make
    a channel effective; digital zero has no finite dBFS value and is reported
    as None. Program activity is evaluated per sample across every channel.
    """
    return scan(Path(path), threshold_db=threshold_db).analysis


def verify(path: Path) -> List[str]:
    """What differs between an output and its manifest; empty when the file is intact.

    `TargetNotFound` when either is missing.
    """
    path = Path(path)
    manifest = Path(str(path) + ".json")
    for wanted in (path, manifest):
        if not wanted.is_file():
            raise contracts.TargetNotFound("no such file: %s" % wanted)
    try:
        output = json.loads(manifest.read_text(encoding="utf-8"))["output"]
        size, digest = int(output["bytes"]), str(output["sha256"])
    except (OSError, ValueError, KeyError, TypeError):
        return ["%s is not a manifest afd wrote" % manifest]
    found = path.stat().st_size
    if found != size:
        return ["holds %d bytes, the manifest says %d" % (found, size)]
    if file_digest(path) != digest:
        return ["its SHA-256 is not the one in the manifest"]
    return []


def _analysis_json(scan_result: Scan) -> Dict[str, Any]:
    value = scan_result.analysis
    return {
        "duration_s": value.duration_s,
        "rate": value.rate,
        "layout": value.layout,
        "effective_layout": value.effective_layout,
        "channels": [
            {
                "name": channel.name,
                "peak_dbfs": channel.peak_dbfs,
                "rms_dbfs": channel.rms_dbfs,
                "active": channel.active,
                "energy_share": channel.energy_share,
            }
            for channel in value.channels
        ],
        "loudness": {
            "integrated_lufs": value.loudness.integrated_lufs,
            "range_lu": value.loudness.range_lu,
            "true_peak_dbtp": value.loudness.true_peak_dbtp,
        },
        "leading_silence_s": value.leading_silence_s,
        "trailing_silence_s": value.trailing_silence_s,
        "sections": [[start, end] for start, end in value.sections],
        "duplicates": [[left, right] for left, right in value.duplicates],
        "over_full_scale_samples": scan_result.over_full_scale,
    }


def _manifest(output_path: Path, result: Any, selected: Scan,
              source_samples: int, options: contracts.PostOptions,
              context: Mapping[str, Any], program_start: int, program_end: int,
              cut_start: int, cut_end: int,
              selection: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    rate = selected.info.rate
    return {
        "schema": contracts.MANIFEST_SCHEMA,
        "tool": {
            "name": "afd.post",
            "ffmpeg": ffmpeg_version(contracts.tool("ffmpeg")),
        },
        "source": context.get("source", {}),
        "capture": context.get("capture", {}),
        "trim": {
            "enabled": options.trim,
            "threshold_db": options.threshold_db,
            "min_silence_s": options.min_silence_s,
            "pad_s": options.pad_s if options.trim else 0.0,
            "split": options.split,
            "split_gap_s": options.split_gap_s,
            "source_samples": source_samples,
            "program_start_sample": program_start,
            "program_end_sample": program_end,
            "program_start_s": program_start / float(rate),
            "program_end_s": program_end / float(rate),
            "start_sample": cut_start,
            "end_sample": cut_end,
            "start_s": cut_start / float(rate),
            "end_s": cut_end / float(rate),
            "leading_padding_samples": program_start - cut_start,
            "trailing_padding_samples": cut_end - program_end,
        },
        "analysis": _analysis_json(selected),
        "output": {
            "path": str(output_path),
            "codec": result.codec,
            "container": result.container,
            "encoder": result.encoder,
            "layout": result.layout,
            "rate": result.rate,
            "bits": result.bits,
            "duration": result.duration_s,
            "samples": result.samples,
            "bytes": output_path.stat().st_size,
            "sha256": file_digest(output_path),
            "source_samples": result.source_samples,
            "source_rate": result.source_rate,
            "select": selection,
            "tags": dict(options.tags),
            "warnings": list(result.warnings),
            "notes": list(result.notes),
        },
    }


def _write_manifest(path: Path, value: Mapping[str, Any]) -> None:
    temporary = path.with_name(path.name + ".tmp")
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    except (TypeError, ValueError) as exc:
        raise contracts.UsageError("manifest context is not finite JSON data: %s" % exc) from exc
    with temporary.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
    os.replace(str(temporary), str(path))


def _validate_options(options: contracts.PostOptions) -> None:
    values = (options.threshold_db, options.min_silence_s, options.pad_s, options.split_gap_s)
    if not all(math.isfinite(value) for value in values):
        raise contracts.UsageError("post-processing thresholds and durations must be finite")
    if options.min_silence_s < 0 or options.pad_s < 0 or options.split_gap_s <= 0:
        raise contracts.UsageError("min_silence_s and pad_s must be nonnegative; split_gap_s must be positive")
    if options.split and not options.trim:
        raise contracts.UsageError("split requires trim; trim=False must keep the whole file")
    if options.fold and options.downmix:
        raise contracts.UsageError("fold and downmix are mutually exclusive")
    if options.select and (options.fold or options.downmix):
        raise contracts.UsageError("select cannot be combined with fold or downmix")
    for layout in (options.downmix, options.select):
        if layout:
            try:
                formats.layout_channels(layout)
            except ValueError as exc:
                raise contracts.UsageError(str(exc)) from exc


def _selection(options: contracts.PostOptions, info: StreamInfo) -> Optional[FrozenSet[str]]:
    """Channels `select` asks for; they must all exist in the master."""
    if not options.select:
        return None
    wanted = formats.layout_channels(options.select)
    missing = [name for name in wanted if name not in info.channels]
    if missing:
        raise contracts.UsageError(
            "cannot select %s from a %s master: it has no %s channel"
            % (options.select, info.layout, ", ".join(missing))
        )
    return frozenset(wanted)


def _channel_plan(
    options: contracts.PostOptions, info: StreamInfo,
    wanted: Optional[FrozenSet[str]], active: Tuple[str, ...],
) -> Tuple[Tuple[str, ...], Optional[Tuple[int, ...]], Tuple[str, ...], Optional[Dict[str, Any]]]:
    """Output channels, their positions in the master when some are left out,
    warnings, and the manifest record of a requested selection.

    Leaving channels out is extraction in the master's order, never a mix.
    `select` gives way to the signal: one active channel outside the selection
    keeps the whole master layout.
    """
    if options.downmix:
        return formats.layout_channels(options.downmix), None, (), None
    record = None  # type: Optional[Dict[str, Any]]
    notes = ()  # type: Tuple[str, ...]
    kept = frozenset(info.channels)
    if options.fold:
        kept = frozenset(active)
    elif wanted is not None:
        blocked = [name for name in active if name not in wanted]
        record = {
            "requested": options.select,
            "applied": not blocked,
            "blocked_by": blocked,
        }
        if blocked:
            notes = (
                "select=%s was not applied: %s %s signal, so the full %s layout is kept"
                % (options.select, ", ".join(blocked),
                   "carries" if len(blocked) == 1 else "carry", info.layout),
            )
        else:
            kept = wanted
    positions = tuple(
        position for position, name in enumerate(info.channels) if name in kept
    )
    if len(positions) == len(info.channels):
        return info.channels, None, notes, record
    return tuple(info.channels[position] for position in positions), positions, notes, record


def process(master: Path, out: Path, options: contracts.PostOptions,
            context: Mapping[str, Any]) -> List[contracts.Output]:
    """Trim and encode a master, returning one entry per written audio file.

    Analysis in each output describes its unpadded program range in the
    master's channel layout, before select/fold/downmix. The trim section
    records the padded sample range that was actually encoded.

    The master is surveyed once. Every output is then encoded and verified
    while its range is measured beside it; a failure on either side removes
    the audio files this call wrote, so none is left without its manifest.
    """
    master = Path(master)
    out = Path(out)
    _validate_options(options)
    info = probe(master)
    wanted = _selection(options, info)
    with ThreadPoolExecutor(max_workers=3) as pool:
        ask_ahead(pool)
        found = survey(
            master, threshold_db=options.threshold_db,
            min_silence_s=options.min_silence_s, split_gap_s=options.split_gap_s,
            info=info,
        )
    if not found.sections:
        raise contracts.TargetNotFound(
            "no program found: every sample in %s is below %.6g dBFS"
            % (master, options.threshold_db)
        )
    if not out.suffix:
        out = out.with_name(out.name + default_suffix(options.codec.lower()))
    if master.absolute() == out.absolute():
        raise contracts.UsageError("output path must not overwrite the input master")

    if not options.trim:
        program_ranges = ((0, found.frames),)
    elif options.split:
        program_ranges = found.sections
    else:
        program_ranges = ((found.trim_start, found.trim_end),)
    padding = int(round(options.pad_s * info.rate)) if options.trim else 0
    plans = []
    for index, (program_start, program_end) in enumerate(program_ranges, 1):
        active, over_full_scale = found.outline(program_start, program_end)
        if options.split:
            suffix = out.suffix or default_suffix(options.codec.lower())
            output_path = out.with_name("%s-%02d%s" % (out.stem, index, suffix))
        else:
            output_path = out
        channel_plan = _channel_plan(options, info, wanted, active)
        cut_start = max(0, program_start - padding)
        cut_end = min(found.frames, program_end + padding)
        remark = None
        if options.trim:
            cut_start, cut_end, remark = widen_range(
                options.codec, len(channel_plan[0]), cut_start, cut_end, found.frames,
            )
        plans.append((
            output_path, cut_start, cut_end, over_full_scale, channel_plan,
            (remark,) if remark else (),
        ))

    results = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        measuring = pool.submit(found.measure, program_ranges)
        try:
            for output_path, cut_start, cut_end, over_full_scale, plan, noted in plans:
                target_channels, positions, reported, _ = plan
                results.append(encode(
                    output_path, info, cut_start, cut_end,
                    target_channels, options, positions, bool(options.downmix),
                    over_full_scale, reported, noted,
                ))
            measured = measuring.result()
        except BaseException:
            measuring.exception()
            for output_path in [item[0] for item in plans[:len(results)]]:
                try:
                    output_path.unlink()
                except FileNotFoundError:
                    pass
            raise

    outputs = []
    for (program_start, program_end), plan, result, selected in zip(
            program_ranges, plans, results, measured):
        output_path, cut_start, cut_end, _, (_, _, _, selection), _ = plan
        manifest_path = Path(str(output_path) + ".json") if options.manifest else None
        if manifest_path is not None:
            value = _manifest(
                output_path, result, selected, found.frames, options, context,
                program_start, program_end, cut_start, cut_end, selection,
            )
            _write_manifest(manifest_path, value)
        outputs.append(contracts.Output(
            output_path, manifest_path, result.codec, result.layout, result.rate,
            result.bits, cut_start / float(info.rate),
            cut_end / float(info.rate), selected.analysis,
        ))
    return outputs
