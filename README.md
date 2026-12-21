# Media-Clean-Up

A self-contained command line tool for finding duplicates, empty files and folders, and corrupted media
in a collection that lives on one machine or across mounted network shares. It walks a folder tree
recursively, explains which copy of each duplicate it would keep, proposes a tidier directory layout, and
writes a native script that can carry the whole plan out.

The tool itself is a single Python file with no third-party dependencies, so the same command works on
Windows, Linux and macOS.

## Contents

- [Quick start](#quick-start)
- [What it reports](#what-it-reports)
- [How the keeper suggestion is scored](#how-the-keeper-suggestion-is-scored)
- [Network shares (SMB/CIFS, NFS, UNC)](#network-shares-smbcifs-nfs-unc)
- [The generated action scripts](#the-generated-action-scripts)
- [Options](#options)
- [Configuration file](#configuration-file)
- [Output files](#output-files)
- [Limits and safety notes](#limits-and-safety-notes)
- [Development](#development)

## Quick start

Requires Python 3.8 or newer. Nothing else is required; `ffprobe` is used automatically when it happens to
be installed, for deeper validation.

```bash
python3 media_cleanup.py /mnt/photos /mnt/video --out ./cleanup
```

Windows, including a UNC share:

```powershell
python media_cleanup.py "\\nas\media\photos" --out .\cleanup
```

The run is read-only. It writes reports into `--out` and prints a summary such as:

```
media_cleanup 1.0.0
Scanned 40213 files (312.4 GiB) in 2871 folders
Duplicates: 132 groups, 148 copies to remove, 21.3 GiB reclaimable
Empty: 6 files, 14 folders (+9 emptied by the plan)
Corrupt: 3 high confidence, 1 needing review
Planned moves into the suggested layout: 40205

Suggested keepers, with the reasons behind each choice:
  dup-0001 keep /mnt/photos/2020/trip.jpg (score 10)
       +5 clean filename without copy markers
       +5 media metadata read successfully, so the file is intact
      remove /mnt/photos/2020/trip - Copy.jpg (score -3)
```

Then read the report and, once you agree with it, apply the plan:

```bash
./cleanup/actions.sh              # dry run, prints every action
./cleanup/actions.sh --execute    # performs them
```

## What it reports

**Duplicate files.** Files are grouped by size, then by a sample hash of the first and last 64 KiB, then by
a full BLAKE2b hash of every byte. Only the last stage proves two files are identical, so only those are
eligible for the generated cleanup script. Hard links to the same inode are reported separately and never
treated as duplicates, because deleting one would not free any space.

**Probable versions of the same media.** Files whose names match once quality and release tags are stripped
(`holiday.mkv`, `holiday-720p.mp4`, `holiday (1).avi`) and whose runtimes are compatible are grouped as
different encodings of one item. Here the quality comparison is meaningful, so the report suggests the best
master, but the group is always marked **review only**: the scripts will not delete a different encoding of
something you might want, because that is a decision only you can make.

**Empty files and empty folders.** Zero-byte files, folders with no files at any depth, and folders that
would only become empty once the plan has run.

**Corrupted files.** Each class has its own structural check, using the file header rather than an
extension guess:

| Type | Checks |
|---|---|
| JPEG | start-of-image and end-of-image markers, frame header present, not all zero bytes |
| PNG | signature, `IEND` chunk, `IHDR` dimensions |
| GIF | signature, trailer byte |
| MP4/MOV/M4A/HEIC | box walk: sizes must fit the file, `moov` must exist, no truncated `mdat` |
| WAV/AVI/WebP | RIFF size field against the real file size |
| FLAC | stream marker, `STREAMINFO` block, sample rate and total samples |
| MP3 | frame sync, bitrate table, Xing/Info or CBR duration estimate |
| TIFF/RAW | TIFF header and dimension tags |
| PDF | `%%EOF` trailer |
| any | zero-filled body samples, mislabelled content (a PNG renamed to `.jpg`), files too small to be real |

Findings come in two severities. **High** means the file is definitively broken (no `moov`, RIFF size
mismatch, JPEG without an end marker, zero-filled content, `ffprobe` refusing to open it) and it goes into
the cleanup script. **Review** means something is suspicious but the file may still be fine (a renamed
file, a missing frame header); those stay in the report and out of the scripts unless you pass
`--include-review`.

**A suggested directory layout.** Every file that survives gets a proposed new location, rendered from a
template (`{kind}/{year}` by default). The year prefers the embedded capture date (EXIF, MP4 creation
time), then a year in the nearest folder name, then a year in the filename, and only then the file
modification time. Each move carries the reasoning, for example `year=2019 (year 2019 taken from the folder
name '2019')`.

## How the keeper suggestion is scored

Every candidate in a group is scored, and every point is written out with its justification, so you can
disagree with the reasoning instead of trusting a number.

| Signal | Weight | Reasoning |
|---|---|---|
| resolution | up to +40 | more pixels means the better master |
| runtime | up to +25 | a shorter runtime often means a cut-off copy |
| bitrate | up to +20 | higher bitrate at the same source means less compression |
| format | up to +15 | mkv/mp4/flac/png/tiff keep quality better than avi/wmv/mp3/gif |
| filename and depth | -8 to +5 | `copy`, `(1)`, `backup` names and deeply buried files are weaker keepers |
| age | up to +10 | the most recently written copy is usually the intended one |
| structural checks | -10 or -30 each | a file that fails validation should not be the one you keep |
| readable metadata | +5 | confirms the file parses and is intact |

Ties are broken by shorter path, then alphabetical path, so repeated runs always produce the same
recommendations.

## Network shares (SMB/CIFS, NFS, UNC)

The tool reads whatever path the operating system can read, so network storage works through a mount or a
UNC path rather than through credentials of its own. Nothing about scanning is different; only speed is.

Linux, SMB/CIFS:

```bash
sudo mount -t cifs //nas/media /mnt/nas -o username=me,uid=$(id -u),gid=$(id -g),vers=3.0
python3 media_cleanup.py /mnt/nas/photos --out ./cleanup
```

macOS, SMB:

```bash
open "smb://nas/media"        # mounts under /Volumes/media
python3 media_cleanup.py /Volumes/media/photos --out ./cleanup
```

Windows, UNC or a mapped drive:

```powershell
python media_cleanup.py "\\nas\media\photos" --out .\cleanup
```

Practical advice for shares:

- Hashing is the expensive part. Use `--jobs 4` to `--jobs 8` on a share that tolerates parallel reads;
  one worker is often faster on a single spinning disk or a saturated link.
- `--min-size 1M` skips the long tail of thumbnails and sidecar files.
- Generated scripts move files with normal filesystem operations, so a quarantine folder on the same share
  avoids copying data across the network.
- If a folder cannot be read, it is listed under errors in the report and never proposed for deletion.

## The generated action scripts

`actions.sh` (POSIX) and `actions.ps1` plus `actions.cmd` (Windows) replay every suggestion with absolute
paths. Both are dry runs until told otherwise:

```bash
./actions.sh              # prints what would happen
./actions.sh --execute    # does it
```

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\actions.ps1            # dry run
powershell -NoProfile -ExecutionPolicy Bypass -File .\actions.ps1 -Execute   # apply
.\actions.cmd -Execute                                                       # same, shorter
```

Safety properties:

- Nothing runs without `--execute` / `-Execute`, and every action is appended to `actions.log`.
- Duplicates, corrupt files and empty files leave the library by being **moved into
  `quarantine/<timestamp>/`**, keeping their relative path, so a wrong suggestion is undone by moving the
  file back. `--mode delete` generates permanent deletions instead, for when you are confident.
- Target names are never overwritten. If a destination exists, a `-2`, `-3` suffix is appended at run time
  and the collision is logged.
- Ordering is removals first, then moves into the new layout, then folder cleanup from the deepest folder
  upwards, so `rmdir` only ever removes folders that are genuinely empty.
- A missing source is reported as `skip (already gone)` and never treated as a failure, so a script can be
  re-run safely.
- Review-only findings (differently encoded versions, mislabelled files, `--fast` matches) never appear in
  the deletion part of a script unless you ask for them with `--include-review`.
- File names containing single quotes, `$`, spaces, brackets or non-ASCII characters are quoted correctly
  for each shell; names containing line breaks are detected and excluded from scripts (they stay in the
  report).

## Options

| Option | Default | Purpose |
|---|---|---|
| `PATH ...` | required | one or more folders to scan, recursively |
| `--out DIR` | `media-cleanup-report` | where reports and scripts are written |
| `--config FILE` | none | JSON configuration file, see below |
| `--exclude GLOB` | none | skip matching paths; repeatable, anchored at the root or anywhere inside it |
| `--skip-dir NAME` | system folders | ignore a folder name anywhere in the tree; repeatable |
| `--min-size SIZE` | `0` | ignore files below this size (`512k`, `1.5MiB`, `2G`) |
| `--follow-symlinks` | off | descend into symlinks and junctions, cycle-safe |
| `--fast` | off | stop after head/tail sampling; results become review-only |
| `--jobs N` | CPU count, max 8 | parallel hashing workers |
| `--structure TEMPLATE` | `{kind}/{year}` | layout template; placeholders `{kind}`, `{kind_lower}`, `{year}`, `{month}`, `{ext}`, `{root}`, `{stem}`, `{name}` |
| `--organize-dir DIR` | each scanned root | collect the new layout under one folder instead |
| `--no-organize` | off | report findings only, no layout suggestions |
| `--mode quarantine\|delete` | `quarantine` | how generated scripts remove files |
| `--scripts auto\|sh\|ps1\|both` | the current platform | which action scripts to generate |
| `--ffprobe auto\|always\|off` | `auto` | deeper validation when `ffprobe` is installed |
| `--include-review` | off | let scripts act on review-only findings |
| `--limit N` | `10` | how many suggestions to print |
| `--quiet` | off | print only the report path |

Exit codes: `0` success, `2` a usage or configuration problem (including a root that does not exist),
`130` interrupted.

## Configuration file

CLI flags win over the file; lists given on the command line are added to the ones in the file.

```json
{
  "exclude": ["*/thumbnails/*", "*.tmp", "*.part", "*/.stfolder/*"],
  "skip_dirs": ["@eaDir", "#recycle", "$RECYCLE.BIN"],
  "min_size": "512k",
  "structure": "{kind}/{year}/{month}",
  "mode": "quarantine",
  "organize": true,
  "include_review": false,
  "jobs": 4,
  "ffprobe": "auto"
}
```

Unknown keys are ignored and reported as warnings in `report.md`.

## Output files

| File | Contents |
|---|---|
| `report.md` | the human report: every group, every suggestion, and the reason for each point |
| `report.json` | the same data as a stable machine-readable document, including scan errors and the scoring table |
| `findings.csv` | one row per finding or move: `category,id,decision,path,target,size_bytes,hash,score,severity,review_only,reasons` |
| `actions.sh` / `actions.ps1` / `actions.cmd` | the native cleanup scripts |
| `quarantine/` | created by the scripts, not the report, when they run in quarantine mode |

## Limits and safety notes

- Duplicates are proven byte-for-byte. The tool deliberately does not guess that two photos that look alike
  are the same picture.
- Differently encoded versions are grouped by name and runtime, marked review only, and never deleted
  automatically. Renamed or re-cut copies can therefore be missed, and unrelated files sharing a name can
  be grouped; the report says so in each group.
- Corruption checks are structural, not decoders. They catch truncation, missing indexes, zero-filled files
  and wrong containers without needing `ffmpeg`. Run with `ffprobe` installed (or `--ffprobe always`) to
  let a real decoder have the final say.
- Folders that cannot be read are reported as errors and excluded from folder-removal suggestions.
- Symlinks are skipped by default. With `--follow-symlinks`, loops are detected by inode.
- On Windows, paths beyond the classic 260-character limit need either `LongPathsEnabled` in the registry or
  a `\\?\` prefix on the root.
- The tool never edits metadata or tags, and never writes inside the scanned tree other than through the
  scripts you choose to run.
- Nothing is deleted by `media_cleanup.py` itself. Destructive work happens only in the generated scripts,
  only when explicitly asked for.

## Development

```bash
python3 -m unittest discover -s tests -v
```

The tests build real (small) JPEG, PNG, MP4, WAV, FLAC-style and broken files in a temporary tree, then run
the CLI end to end, including executing the generated shell script against awkward file names.

## Roadmap

- Optional music metadata correction driven by an external mapping file (the reason this repository
  exists), so tags and folder names can be normalised alongside the duplicates.
- Optional perceptual comparison for near-identical images, gated behind an explicit flag.

## License

BSD 3-Clause, see [LICENSE](LICENSE).
