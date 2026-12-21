# `afd.post` manifest and codec notes

`process()` writes UTF-8 JSON to `<output>.json` (for example, `take.flac.json`). The
serializer preserves the key order below, uses two-space indentation and emits no NaN or
Infinity values. Non-finite measurements become `null`; non-finite or otherwise unserializable
values supplied in `context` are rejected rather than producing invalid JSON. Schema version 1
is `contracts.MANIFEST_SCHEMA`.

## Top-level sections

| Key | Type | Meaning |
| --- | --- | --- |
| `schema` | integer | Manifest schema version, currently `1`. |
| `tool` | object | Producer identification. `name` is `afd.post`; `ffmpeg` is the full first line reported by `ffmpeg -version`. |
| `source` | any JSON value | `context["source"]`, passed through unchanged; `{}` when absent. |
| `capture` | any JSON value | `context["capture"]`, passed through unchanged; `{}` when absent. |
| `trim` | object | Sample-exact program and encoded ranges in the master. |
| `analysis` | object | Signal measurements of this output's **unpadded program range**, in the master's layout, before select, fold or downmix. |
| `output` | object | Encoded file identity, decoded format, size, digest and warnings. |

### `trim`

Sample offsets are zero-based frames in the first audio stream of the master; one frame contains
one sample per channel. Start offsets are inclusive and end offsets exclusive. Seconds are
derived from the master sample rate, never from a container's rounded timestamp.

| Key | Type | Unit / meaning |
| --- | --- | --- |
| `enabled` | boolean | Whether edge trimming was requested. |
| `threshold_db` | number | dBFS activity threshold. A frame is active when any channel has `abs(sample) >= 10**(threshold_db/20)`. |
| `min_silence_s` | number | Minimum seconds below threshold that makes leading/trailing silence trimmable. |
| `pad_s` | number | Requested seconds of original signal retained on each side; `0` when trimming is disabled. |
| `split` | boolean | Whether qualifying internal silence produced separate outputs. |
| `split_gap_s` | number | Minimum seconds of below-threshold signal separating sections. |
| `source_samples` | integer | Total decoded frames in the master. |
| `program_start_sample`, `program_end_sample` | integer | Unpadded program bounds in the master. |
| `program_start_s`, `program_end_s` | number | The same bounds in seconds. |
| `start_sample`, `end_sample` | integer | Actual padded range passed to the encoder, clamped to the file. |
| `start_s`, `end_s` | number | The encoded range in seconds. |
| `leading_padding_samples`, `trailing_padding_samples` | integer | Original frames retained before and after the program. |

The decoder applies `atrim=start_sample=…:end_sample=…` to decoded PCM and resets timestamps only
after that sample-index cut. It does not seek by a lossy packet timestamp. A leading or trailing
quiet run shorter than `min_silence_s` remains program. Internal silence shorter than
`split_gap_s` remains in its section. `trim=false` selects the entire file; it cannot be combined
with split. A file with no sample at or above threshold is refused with `TargetNotFound`.

### `analysis`

| Key | Type | Unit / meaning |
| --- | --- | --- |
| `duration_s` | number | Exact decoded frame count divided by `rate`. |
| `rate` | integer | Source frames per second. |
| `layout` | string | Declared FFmpeg channel layout of the master. |
| `effective_layout` | string | `formats.layout_name()` of active channels, retained in source order; empty when none are active. |
| `channels` | array | One object per source channel, in stream order. |
| `loudness` | object | EBU R128 measurements from FFmpeg's `ebur128=peak=true` filter. |
| `leading_silence_s`, `trailing_silence_s` | number | Qualifying below-threshold duration at each edge. |
| `sections` | array of `[start, end]` | Program section bounds in seconds, relative to this analyzed range; ends are exclusive. |
| `duplicates` | array of `[left, right]` | Channel-name pairs carrying the same signal, including a positive constant-gain copy. |
| `over_full_scale_samples` | integer | Count of finite per-channel samples with `abs(sample) > 1.0`, before integer encoding. |

Each channel object contains:

- `name`: FFmpeg position such as `FL`, `LFE` or `SR`.
- `peak_dbfs`: `20*log10(peak absolute sample)`, or `null` for digital zero.
- `rms_dbfs`: `10*log10(mean square)` for that channel, or `null` for digital zero.
- `active`: true exactly when peak is at or above `threshold_db`. Dither entirely below the
  threshold therefore contributes measured energy but is not an effective channel.
- `energy_share`: channel mean-square sum divided by the sum over all channels; zero when the
  whole range is digital silence.

`loudness.integrated_lufs`, `range_lu` and `true_peak_dbtp` are respectively integrated loudness
in LUFS, loudness range in LU and true peak in dBTP. Unavailable/non-finite values are `null`.
Duplicate detection requires nonsilent channels with identical zero patterns and a positive
least-squares gain. Residual energy must be at most `1e-9` of the candidate channel's energy;
integer PCM also allows one decoded quantization step per sample to account for independent
rounding of a gain copy. It does not label two silent channels, polarity inversions or merely
correlated material as duplicates.

### `output`

| Key | Type | Unit / meaning |
| --- | --- | --- |
| `path` | string | Audio output path. |
| `codec` | string | Requested codec: `flac`, `wav`, `wavpack`, `alac`, `opus`, `aac`, `eac3` or `ac3`. |
| `container` | string | FFmpeg muxer actually used: `flac`, `wav`, `wv`, `ipod`, `opus`, `eac3` or `ac3`. |
| `encoder` | string | FFmpeg encoder actually selected, such as `libopus` or `pcm_f32le`. |
| `layout` | string | Channel layout obtained by probing and decoding the finished file. |
| `rate` | integer | Decoded output frames per second. |
| `bits` | integer or `null` | Lossless output precision; `null` for lossy codecs. |
| `duration` | number | Decoded output duration in seconds, including any lossy codec padding. |
| `samples` | integer | Actual decoded output frames, counted after encoding. |
| `bytes` | integer | Encoded audio file size in bytes (not including this JSON file). |
| `sha256` | string | Lowercase hexadecimal SHA-256 of the encoded audio file. |
| `source_samples` | integer | Pre-encode frames in the padded trim range, before any lossy-codec rate conversion. |
| `source_rate` | integer | Master sample rate in Hz. |
| `select` | object or `null` | The channel selection that was asked for and what became of it; `null` when `PostOptions.select` was not set. See below. |
| `tags` | object | The tags that were asked for with `--tag`, by name. |
| `warnings` | array of strings | Where the file deviates from what was asked for, or signal was lost. Each is also raised as a Python `RuntimeWarning` prefixed with the output path. See below. |
| `notes` | array of strings | Choices made by default and other facts worth knowing that are neither a deviation nor a loss. Never raised as warnings. See below. |

A warning is one of:

- a sample-rate conversion forced by a lossy codec (`opus supports only fixed sample rates; resampled 44100 Hz to 48000 Hz`);
- a bit depth, asked for with `bits`, lower than the source's (`reduced 32-bit source to 16-bit integer with triangular high-pass dither`);
- samples over full scale that an integer codec clips, with their count;
- a downmix that exceeds full scale;
- a selection that was not applied, naming the channels that carried signal;
- a raw AC-3 or E-AC-3 file too short to be recognised by content (see the codec notes).

A note is one of:

- the default bit depth being lower than the source's, which is every float capture written
  as FLAC or ALAC (`32-bit float source stored as 24-bit integer, the default for flac, with
  triangular high-pass dither`);
- a few more samples of padding than `pad_s`, or an uncompressed ALAC file, where FFmpeg's ALAC
  encoder cannot write the requested length (see the codec notes).

`select` records a request to keep only one layout's channels of a wider master, for example
the 5.1(side) program inside a 7.1 capture:

| Key | Type | Meaning |
| --- | --- | --- |
| `requested` | string | The layout passed as `PostOptions.select`. Its channels must all exist in the master; otherwise `process()` refuses with a usage error and writes nothing. |
| `applied` | boolean | `true` when the output holds exactly the requested channels, in the master's order, unmixed. `false` when the output kept the master's full layout instead. |
| `blocked_by` | array of strings | Channels outside the selection that are `active` in `analysis` (peak at or above `threshold_db` in the program range). Any such channel makes `applied` false; the array is empty otherwise. |

Selection is extraction, never a mix: no sample of a kept channel changes and no dropped channel
leaks into another. It never discards signal either. A channel below the threshold everywhere in
the program (silence, dither-level noise) is dropped; one active channel outside the selection
keeps every channel of the master, and `warnings` names it. With `split`, each output decides
from its own program range, so one section with a stray rear effect stays wide while the others
are narrowed. `select` cannot be combined with `fold` or `downmix`; selecting the master's own
layout changes nothing and is recorded as applied.

Every output is read back before `process()` returns, and a file that fails the check is
removed. Lossless outputs are decoded and compared frame-for-frame with an independently generated PCM
reference at the stated output depth. The check also verifies channel positions, layout, rate
and exact duration. Dither uses FFmpeg bit-exact mode so this remains an equality check, not a
tolerance check. Lossy outputs are checked for layout, rate and plausible duration after codec
padding; their `samples` and `duration` describe the decoded file, not the source trim range.

## Inputs that cannot be processed

`analyze()` and `process()` raise `TargetNotFound` (exit code 6), naming the file, when the
path does not exist, is not a file, or holds no audio stream FFmpeg can decode: a text file, a
video without sound. A file whose audio stream is there but on which FFmpeg then fails raises
`CaptureFailed`; a master in which every sample is below the threshold raises `TargetNotFound`
with the threshold in the message.

## Codec and container capabilities

The implementation combines these format limits with runtime discovery of encoders, muxers and
the channel-layout API. FFmpeg 5.1 and later is told the output layout with `-ch_layout`. Older
versions are not given `-channel_layout`: there it also fixes the channel count, which makes
FFmpeg remix to its default layout for that count (quad becomes 4.0, 7.1(wide) becomes 7.1)
under the requested label, so the encoder takes the layout the filter chain ends in instead. A
missing encoder raises `MissingDependency`. An unsupported layout is never silently downmixed:
the error names lossless alternatives that can hold it. The table was checked against FFmpeg
n9.0.2, and the test suite also passes with 4.2.2, 4.4.1 and 6.0.1; runtime discovery remains
necessary on other builds. FFmpeg 5.1.1 reads the channel mask of a multichannel WAV as
unknown, so with it a master is taken to have FFmpeg's default layout for its channel count.

| Requested codec | Encoder / container / suffix | Channels and layouts | Precision and rate behavior | Ordering / size notes |
| --- | --- | --- | --- | --- |
| `flac` | `flac` / raw FLAC / `.flac` | 1–8 channels, including ordinary 7.1 | Lossless integer 16/24; 32 on builds with experimental FLAC 32 support, selected with `bits=32` and verified after encoding. Float32 defaults to 24 with high-pass triangular dither. | FFmpeg converts between native order and FLAC/Vorbis order; non-default back/wide masks use `WAVEFORMATEXTENSIBLE_CHANNEL_MASK`. Verification decodes back to native positions. |
| `wav` | `pcm_s16le`, `pcm_s24le`, `pcm_s32le` or `pcm_f32le` / WAV / `.wav` | PCM supports the known layouts up to FFmpeg's channel limit | Integer 16/24/32 or untouched float32. No rate conversion. | FFmpeg writes WAVE_FORMAT_EXTENSIBLE channel masks where needed. `-rf64 auto` promotes the 4 GiB RIFF limit to RF64. |
| `wavpack` | `wavpack` / raw WavPack / `.wv` | Multichannel, including 7.1 and larger known masks | Lossless integer 16/24/32 or untouched float32. No rate conversion. | WavPack's channel mask is decoded back to the declared FFmpeg layout and checked per position. |
| `alac` | `alac` / MP4 (`ipod`) / `.m4a` | Encoder accepts mono, stereo, 3.0, 4.0, 5.0, 5.1, 6.1(back), and **7.1(wide)**; ordinary back-plus-side 7.1 is refused | Lossless integer 16/24; float32 defaults to 24 with dither. This encoder silently truncates a 32 request to 24, so 32 is refused. No rate conversion. | ALAC carries its own channel configuration in the MP4 sample description. 7.1(wide) is not relabelled as ordinary 7.1. |
| `opus` | preferred `libopus`, fallback native `opus` / Ogg Opus / `.opus` | libopus: mapping family 0 (mono/stereo) and explicitly selected family 1 (3.0, quad, 5.0, 5.1, 6.1, 7.1); native fallback: mono/stereo only | Always encoded/decoded at 48 kHz. Any other source rate is explicitly warned and recorded. Native Opus requires experimental mode on builds that mark it experimental. | Explicit family 1 avoids libopus 5.0/6.1 FC/surround permutation. Mapping order is checked after decode; Ogg granule position trims encoder delay where supported. |
| `aac` | native `aac` / MP4 (`ipod`) / `.m4a` | mono, stereo, 2.1, 3.0, 3.0(back), 3.1, 4.0, quad, 4.1, 5.0, 5.1, 6.1(back), 7.0, 7.1 and 7.1(wide). Layouts that this encoder would relabel/reorder are refused up front. | Lossy float. Supported rates: 7350, 8000, 11025, 12000, 16000, 22050, 24000, 32000, 44100, 48000, 64000, 88200, 96000 Hz; otherwise nearest supported rate with a warning. | MP4 channel configuration/edit list and FFmpeg's AAC reorder are checked by decoding. |
| `ac3` | `ac3` / raw AC-3 / `.ac3` | Mono through 5.1 in the encoder's listed AC-3 layouts; no 6.1/7.1 | Lossy float at 32000, 44100 or 48000 Hz; nearest supported rate with a warning otherwise. | AC-3 has no back-versus-side surround mask: FFmpeg decodes ordinary 5.1 as 5.1(side). Raw frames can pad the ending; no silent remix substitutes for an unsupported layout. |
| `eac3` | `eac3` / raw E-AC-3 / `.eac3` | Mono through 5.1 in this FFmpeg encoder (no 7.1 extension) | Same rates and conversion rule as AC-3. | The same back/side decoder alias applies. Raw-frame padding is included in measured output `samples`. |

### Frames and blocks

The source decides in what pieces its audio arrives. FFmpeg demuxes a capture master (CAF) in
packets of at most 4096 bytes, which is 128 frames of 7.1 float, and a WAV in packets of 4096
frames; since FFmpeg 5.1 `afd` has a master read as the raw PCM behind its header instead, which
is several times faster and gives pieces of yet another size. A sample-accurate cut starts inside a packet, so the first piece after it has
some arbitrary short length, and so has the last. None of that reaches the output: the cut is
regrouped into frames of 4096 samples before anything else, so the same samples give the same
file whatever held them, dither included.

| Codec | Frame or block | What a short first or last piece does |
| --- | --- | --- |
| `wav` | none | Nothing; PCM has no frames. |
| `flac` | 4608 samples at 44.1 and 48 kHz (576 at 8 kHz, 8192 at 96 kHz, 16384 at 192 kHz): the largest standard FLAC block within 105 ms | The encoder takes a preset block size, and recent FFmpeg presets the length of the first frame it delivers: a real capture came out in 95-sample blocks. The size is now always given explicitly. A short last block is ordinary FLAC. |
| `wavpack` | half a second, halved until block × channels ≤ 150000 samples: 24000 for stereo and 5.1 at 48 kHz, 12000 for 7.1 | Same preset; below 128 samples the encoder refused (`invalid block size`). The size is now always given explicitly. A short last block is ordinary WavPack. |
| `alac` | 4096, fixed by the encoder | FFmpeg regroups. With more than two channels its encoder aborts on a final frame of one or two samples. A length that would end on fewer than eight samples gets that many more samples of trailing (else leading) padding from the master; when the master has none to give (`trim=false`, or a program that fills the file), the file is stored as uncompressed ALAC instead. Either is recorded in `notes`. |
| `aac` | 1024, fixed | FFmpeg regroups and pads the last frame; the MP4 edit list removes priming and padding, so the decoded length is exact. FFmpeg 6.0 and older keep the padding (whole frames) and decode nothing from a program of less than about a millisecond; such a file is refused with `CaptureFailed` and removed. |
| `opus` | 960 (20 ms), fixed | FFmpeg regroups and pads; pre-skip and the final granule position make the decoded length exact. |
| `ac3`, `eac3` | 1536, fixed | FFmpeg regroups and pads the last frame with silence, and the encoder delays the signal by 256 samples. A raw stream has no header to undo either, so the decoded file is up to 1535 samples longer and 256 samples late. A file of a single frame can be too little for FFmpeg to recognise the format by content; it is then verified with the format named and a warning says so. |

For lossless integer codecs, explicitly increasing `bits` zero-extends the source; it does not
invent precision. Reducing integer precision or converting float to a narrower integer depth
uses high-pass triangular dither and is reported: as a warning when `bits` asked for it, as a
note when it is the codec's default. WAV and WavPack preserve float32 by default,
including legal floating-point values above 1.0. Integer formats clip such values; the manifest
reports their count before encoding. Select and fold extract channels with `pan` without mixing;
select keeps a layout the caller names, fold keeps whichever channels are active. Downmix is
never implicit and uses FFmpeg's standard `aresample` matrix; a separate float-domain pass checks
for over-full-scale results before quantization.
