"""Public trim, analysis and encoding entry points."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
from typing import Any, Dict, List, Mapping

from afd import contracts, formats
from .encode import default_suffix, encode, ffmpeg_version, file_digest
from .scan import Scan, scan


def analyze(path: Path, threshold_db: float = -80.0) -> contracts.Analysis:
    """Analyze the first audio stream without changing it.

    A channel is active when its sample peak is at least ``threshold_db``.
    Consequently dither and other noise wholly below that threshold do not make
    a channel effective; digital zero has no finite dBFS value and is reported
    as None. Program activity is evaluated per sample across every channel.
    """
    return scan(Path(path), threshold_db=threshold_db).analysis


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
              original: Scan, options: contracts.PostOptions,
              context: Mapping[str, Any], program_start: int, program_end: int,
              cut_start: int, cut_end: int) -> Dict[str, Any]:
    rate = original.info.rate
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
            "source_samples": original.frames,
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
            "warnings": list(result.warnings),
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
    if options.downmix:
        try:
            formats.layout_channels(options.downmix)
        except ValueError as exc:
            raise contracts.UsageError(str(exc)) from exc


def process(master: Path, out: Path, options: contracts.PostOptions,
            context: Mapping[str, Any]) -> List[contracts.Output]:
    """Trim and encode a master, returning one entry per written audio file.

    Analysis in each output describes its unpadded program range in the
    master's channel layout, before fold/downmix. The trim section records the
    padded sample range that was actually encoded.
    """
    master = Path(master)
    out = Path(out)
    _validate_options(options)
    original = scan(
        master, threshold_db=options.threshold_db,
        min_silence_s=options.min_silence_s, split_gap_s=options.split_gap_s,
    )
    if not original.sections:
        raise contracts.TargetNotFound(
            "no program found: every sample in %s is below %.6g dBFS"
            % (master, options.threshold_db)
        )
    if not out.suffix:
        out = out.with_name(out.name + default_suffix(options.codec.lower()))
    if master.absolute() == out.absolute():
        raise contracts.UsageError("output path must not overwrite the input master")

    if not options.trim:
        program_ranges = ((0, original.frames),)
    elif options.split:
        program_ranges = original.sections
    else:
        program_ranges = ((original.trim_start, original.trim_end),)
    padding = int(round(options.pad_s * original.info.rate)) if options.trim else 0
    outputs = []
    for index, (program_start, program_end) in enumerate(program_ranges, 1):
        cut_start = max(0, program_start - padding)
        cut_end = min(original.frames, program_end + padding)
        if options.trim or options.split:
            selected = scan(
                master, threshold_db=options.threshold_db,
                min_silence_s=options.min_silence_s, split_gap_s=options.split_gap_s,
                start_sample=program_start, end_sample=program_end,
            )
        else:
            selected = original
        if options.fold:
            active = tuple(channel.name for channel in selected.analysis.channels if channel.active)
            active_set = set(active)
            fold_indices = tuple(
                position for position, name in enumerate(original.info.channels) if name in active_set
            )
            target_channels = active
        elif options.downmix:
            fold_indices = None
            target_channels = formats.layout_channels(options.downmix or "")
        else:
            fold_indices = None
            target_channels = original.info.channels
        if options.split:
            suffix = out.suffix or default_suffix(options.codec.lower())
            output_path = out.with_name("%s-%02d%s" % (out.stem, index, suffix))
        else:
            output_path = out
        result = encode(
            master, output_path, original.info, cut_start, cut_end,
            target_channels, options, fold_indices, bool(options.downmix),
            selected.over_full_scale,
        )
        manifest_path = Path(str(output_path) + ".json") if options.manifest else None
        if manifest_path is not None:
            value = _manifest(
                output_path, result, selected, original, options, context,
                program_start, program_end, cut_start, cut_end,
            )
            _write_manifest(manifest_path, value)
        outputs.append(contracts.Output(
            output_path, manifest_path, result.codec, result.layout, result.rate,
            result.bits, cut_start / float(original.info.rate),
            cut_end / float(original.info.rate), selected.analysis,
        ))
    return outputs
