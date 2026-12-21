#!/usr/bin/env python3
"""End-to-end tests for media_cleanup.py.

Run with: python3 -m unittest discover -s tests -v
"""

import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib

TOOL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "media_cleanup.py")


def build_jpeg(width, height, padding=2048, exif_date=None):
    out = bytearray(b"\xff\xd8")
    out += b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    if exif_date:
        payload = b"Exif\x00\x00" + build_exif(exif_date)
        out += b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload
    out += b"\xff\xdb" + struct.pack(">H", 67) + b"\x00" + bytes(range(64))
    out += b"\xff\xc0" + struct.pack(">H", 17) + b"\x08" + struct.pack(">HH", height, width)
    out += b"\x03" + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
    out += b"\xff\xda" + struct.pack(">H", 12) + b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00"
    out += b"\x12" * padding
    out += b"\xff\xd9"
    return bytes(out)


def build_exif(date_text):
    text = date_text.encode("ascii") + b"\x00"
    ifd0_offset = 8
    ifd0_size = 2 + 12 + 4
    exif_ifd_offset = ifd0_offset + ifd0_size
    exif_ifd_size = 2 + 12 + 4
    value_offset = exif_ifd_offset + exif_ifd_size
    tiff = bytearray(b"MM\x00*" + struct.pack(">I", ifd0_offset))
    tiff += struct.pack(">H", 1)
    tiff += struct.pack(">HHI", 0x8769, 4, 1) + struct.pack(">I", exif_ifd_offset)
    tiff += struct.pack(">I", 0)
    tiff += struct.pack(">H", 1)
    tiff += struct.pack(">HHI", 0x9003, 2, len(text)) + struct.pack(">I", value_offset)
    tiff += struct.pack(">I", 0)
    tiff += text
    return bytes(tiff)


def build_png(width, height):
    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x10\x20\x30" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def build_atom(tag, payload):
    return struct.pack(">I", len(payload) + 8) + tag + payload


def build_mp4(width, height, seconds=132, body=4096):
    mvhd = b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, 1000, seconds * 1000) + b"\x00" * 80
    tkhd = b"\x00\x00\x00\x07" + struct.pack(">IIIII", 0, 0, 1, 0, seconds * 1000)
    tkhd += b"\x00" * 8 + struct.pack(">hhhh", 0, 0, 0, 0) + b"\x00" * 36
    tkhd += struct.pack(">II", width << 16, height << 16)
    moov = build_atom(b"moov", build_atom(b"mvhd", mvhd) + build_atom(b"trak", build_atom(b"tkhd", tkhd)))
    return (
        build_atom(b"ftyp", b"isom\x00\x00\x02\x00isomiso2avc1mp41")
        + moov
        + build_atom(b"mdat", b"\x55" * body)
    )


def build_wav(seconds=2, rate=8000, channels=1, bits=8):
    byte_rate = rate * channels * bits // 8
    data = b"\x80" * (byte_rate * seconds)
    fmt = struct.pack("<HHIIHH", 1, channels, rate, byte_rate, channels * bits // 8, bits)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt
    body += b"data" + struct.pack("<I", len(data)) + data
    return b"RIFF" + struct.pack("<I", len(body)) + body


class MediaCleanupTestCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="media-cleanup-test-")
        self.root = os.path.join(self.tmp, "lib")
        self.out = os.path.join(self.tmp, "report")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, relative, content):
        path = os.path.join(self.root, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(content)
        return path

    def make_dir(self, relative):
        path = os.path.join(self.root, relative)
        os.makedirs(path, exist_ok=True)
        return path

    def run_tool(self, *arguments, **kwargs):
        expected = kwargs.pop("expect", 0)
        command = [sys.executable, TOOL] + list(arguments)
        if "--out" not in arguments:
            command += ["--out", self.out]
        environment = dict(os.environ)
        environment.pop("PYTHONPATH", None)
        completed = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=environment,
        )
        if completed.returncode != expected:
            self.fail(
                "exit code %d (expected %d)\nstdout:\n%s\nstderr:\n%s"
                % (completed.returncode, expected, completed.stdout, completed.stderr)
            )
        return completed

    def report(self):
        with open(os.path.join(self.out, "report.json"), "r", encoding="utf-8") as handle:
            return json.load(handle)

    def markdown(self):
        with open(os.path.join(self.out, "report.md"), "r", encoding="utf-8") as handle:
            return handle.read()

    def script(self, name="actions.sh"):
        with open(os.path.join(self.out, name), "r", encoding="utf-8") as handle:
            return handle.read()

    def build_standard_library(self):
        photo = build_jpeg(4032, 3024, padding=2048)
        self.write("Photos/2020/trip.jpg", photo)
        self.write("Photos/2020/trip - Copy.jpg", photo)
        self.write("Photos/2020/truncated.jpg", photo[:-300])
        self.write("Photos/2020/empty.jpg", b"")
        self.write("Photos/2020/zero.mp4", b"\x00" * 4096)
        self.write("Photos/2020/screen.png", build_png(64, 48))
        self.make_dir("Photos/EmptyFolder")
        self.make_dir("Photos/EmptyParent/EmptyChild")
        self.write("Video/movie.mp4", build_mp4(1920, 1080))
        self.write("Video/movie copy.mp4", build_mp4(1920, 1080))
        self.write("Video/movie-720p.mp4", build_mp4(1280, 720))
        self.write("Video/cutoff.mp4", build_mp4(1280, 720, body=4096)[:-3000])
        self.write("Audio/song.wav", build_wav())
        broken = bytearray(build_wav())
        broken[4:8] = struct.pack("<I", 999999)
        self.write("Audio/song-broken.wav", bytes(broken))


class DuplicateTests(MediaCleanupTestCase):
    def test_duplicate_groups_choose_the_clean_copy(self):
        self.build_standard_library()
        self.run_tool(self.root, "--scripts", "sh")
        report = self.report()
        duplicates = {group["keeper"]["path"]: group for group in report["duplicates"]}
        keeper = os.path.join(self.root, "Photos", "2020", "trip.jpg")
        self.assertIn(keeper, duplicates)
        group = duplicates[keeper]
        self.assertEqual(group["count"], 2)
        self.assertEqual(group["confidence"], "full")
        self.assertEqual(
            [os.path.basename(copy["path"]) for copy in group["copies"]], ["trip - Copy.jpg"]
        )
        reasons = " ".join(group["copies"][0]["reasons"])
        self.assertIn("filename looks like a copy", reasons)
        self.assertIn("byte identical", " ".join(group["notes"]))

    def test_hardlinks_are_not_reported_as_duplicates(self):
        content = build_jpeg(640, 480)
        first = self.write("Photos/a.jpg", content)
        second = os.path.join(self.root, "Photos", "b.jpg")
        try:
            os.link(first, second)
        except OSError:
            self.skipTest("hard links are not supported on this filesystem")
        self.run_tool(self.root)
        report = self.report()
        self.assertEqual(report["duplicates"], [])
        self.assertEqual(len(report["scan"]["hardlink_groups"]), 1)

    def test_differently_encoded_versions_suggest_the_better_master(self):
        self.write("Video/clip.mp4", build_mp4(1920, 1080))
        self.write("Video/clip-720p.mp4", build_mp4(1280, 720))
        self.run_tool(self.root)
        report = self.report()
        self.assertEqual(report["duplicates"], [])
        self.assertEqual(len(report["variants"]), 1)
        group = report["variants"][0]
        self.assertTrue(group["review_only"])
        self.assertTrue(group["keeper"]["path"].endswith("clip.mp4"))
        reasons = " ".join(group["keeper"]["reasons"])
        self.assertIn("highest resolution", reasons)
        self.assertIn("1920x1080", reasons)

    def test_fast_mode_marks_matches_as_review_only(self):
        content = build_jpeg(800, 600, padding=200000)
        self.write("Photos/one.jpg", content)
        self.write("Photos/one (1).jpg", content)
        self.run_tool(self.root, "--fast", "--scripts", "sh")
        report = self.report()
        self.assertEqual(report["duplicates"][0]["confidence"], "sample")
        self.assertTrue(report["duplicates"][0]["review_only"])
        self.assertEqual(report["removal_paths"], [])
        self.assertNotIn("quarantine/" + os.path.basename(report["duplicates"][0]["copies"][0]["path"]), self.script())

    def test_include_review_allows_sample_matches_to_be_acted_on(self):
        content = build_jpeg(800, 600, padding=200000)
        self.write("Photos/one.jpg", content)
        self.write("Photos/one (1).jpg", content)
        self.run_tool(self.root, "--fast", "--include-review", "--scripts", "sh")
        self.assertIn("one (1).jpg", self.script())


class IntegrityTests(MediaCleanupTestCase):
    def test_empty_files_and_folders_are_reported(self):
        self.write("Photos/empty.jpg", b"")
        self.make_dir("Photos/EmptyFolder")
        self.make_dir("Photos/EmptyParent/EmptyChild")
        self.write("Photos/real.jpg", build_jpeg(320, 240))
        self.run_tool(self.root)
        report = self.report()
        self.assertEqual(
            [os.path.basename(item["path"]) for item in report["empty_files"]], ["empty.jpg"]
        )
        folders = sorted(os.path.basename(item["path"]) for item in report["empty_dirs"])
        self.assertEqual(folders, ["EmptyChild", "EmptyFolder", "EmptyParent"])

    def test_corrupt_media_is_detected_with_reasons(self):
        self.build_standard_library()
        self.run_tool(self.root)
        report = self.report()
        codes = {}
        for item in report["corrupt"]:
            codes[os.path.basename(item["path"])] = set(issue["code"] for issue in item["issues"])
        self.assertIn("jpeg_missing_eoi", codes["truncated.jpg"])
        self.assertIn("zero_filled", codes["zero.mp4"])
        self.assertIn("riff_size_mismatch", codes["song-broken.wav"])
        self.assertIn("container_truncated", codes["cutoff.mp4"])
        for name in ("truncated.jpg", "zero.mp4", "song-broken.wav", "cutoff.mp4"):
            self.assertEqual(
                [item["severity"] for item in report["corrupt"] if item["path"].endswith(name)],
                ["high"],
                "%s should be a high confidence finding" % name,
            )

    def test_healthy_media_is_not_flagged(self):
        self.write("Photos/good.jpg", build_jpeg(1024, 768))
        self.write("Photos/good.png", build_png(32, 24))
        self.write("Video/good.mp4", build_mp4(1280, 720))
        self.write("Audio/good.wav", build_wav())
        self.run_tool(self.root)
        report = self.report()
        self.assertEqual(report["corrupt"], [])

    def test_signature_mismatch_is_reported_for_review(self):
        self.write("Photos/mislabeled.jpg", build_png(16, 16))
        self.run_tool(self.root, "--scripts", "sh")
        report = self.report()
        self.assertEqual(len(report["corrupt"]), 1)
        item = report["corrupt"][0]
        self.assertEqual(item["severity"], "medium")
        self.assertTrue(item["review_only"])
        self.assertNotIn(item["path"], report["removal_paths"])
        self.assertIn("mislabelled", " ".join(issue["detail"] for issue in item["issues"]))


class StructureTests(MediaCleanupTestCase):
    def test_moves_use_embedded_capture_date_and_explain_themselves(self):
        self.write("Photos/random/IMG_0001.jpg", build_jpeg(1600, 1200, exif_date="2019:07:14 10:22:31"))
        self.run_tool(self.root, "--structure", "{kind}/{year}/{month}")
        report = self.report()
        self.assertEqual(len(report["moves"]), 1)
        move = report["moves"][0]
        self.assertEqual(
            move["target"],
            os.path.join(self.root, "Images", "2019", "07", "IMG_0001.jpg"),
        )
        reasons = " ".join(move["reasons"])
        self.assertIn("capture date", reasons)
        self.assertIn("kind=Images", reasons)

    def test_folder_year_is_used_when_metadata_is_missing(self):
        self.write("Photos/2018/beach.jpg", build_jpeg(800, 600))
        self.run_tool(self.root)
        report = self.report()
        self.assertEqual(
            report["moves"][0]["target"],
            os.path.join(self.root, "Images", "2018", "beach.jpg"),
        )
        self.assertIn("folder name", " ".join(report["moves"][0]["reasons"]))

    def test_no_organize_disables_moves(self):
        self.write("Photos/2018/beach.jpg", build_jpeg(800, 600))
        self.run_tool(self.root, "--no-organize")
        self.assertEqual(self.report()["moves"], [])

    def test_existing_files_are_never_overwritten_by_the_plan(self):
        self.write("Photos/a.jpg", build_jpeg(800, 600))
        self.write("Images/2020/a.jpg", build_jpeg(400, 300))
        os.utime(os.path.join(self.root, "Images", "2020", "a.jpg"), (0, 0))
        self.run_tool(self.root)
        targets = [move["target"] for move in self.report()["moves"]]
        self.assertEqual(len(targets), len(set(targets)))
        source = os.path.join(self.root, "Photos", "a.jpg")
        target = [move["target"] for move in self.report()["moves"] if move["source"] == source][0]
        self.assertNotEqual(os.path.normcase(target), os.path.normcase(os.path.join(self.root, "Images", "2020", "a.jpg")))

    def test_folders_emptied_by_the_plan_are_suggested_for_removal(self):
        self.write("Photos/2017/only.jpg", build_jpeg(800, 600))
        self.run_tool(self.root)
        report = self.report()
        emptied = [os.path.basename(item["path"]) for item in report["empty_dirs_after_plan"]]
        self.assertIn("2017", emptied)


class ScriptTests(MediaCleanupTestCase):
    def setUp(self):
        super(ScriptTests, self).setUp()
        content = build_jpeg(1200, 800, padding=4096)
        self.write("Photos/2020/holiday 'quoted' $var.jpg", content)
        self.write("Photos/2020/holiday 'quoted' $var (1).jpg", content)
        self.write("Photos/2020/empty.jpg", b"")
        self.make_dir("Photos/Nowhere")

    def test_dry_run_changes_nothing(self):
        self.run_tool(self.root, "--scripts", "sh")
        script = os.path.join(self.out, "actions.sh")
        before = sorted(os.listdir(os.path.join(self.root, "Photos", "2020")))
        completed = subprocess.run(
            ["bash", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("[dry-run]", completed.stdout)
        self.assertEqual(sorted(os.listdir(os.path.join(self.root, "Photos", "2020"))), before)

    def test_execute_applies_the_plan_with_awkward_filenames(self):
        self.run_tool(self.root, "--scripts", "sh")
        script = os.path.join(self.out, "actions.sh")
        completed = subprocess.run(
            ["bash", script, "--execute"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertNotIn("ERROR", completed.stdout)
        quarantined = []
        for base, _dirs, files in os.walk(os.path.join(self.out, "quarantine")):
            quarantined.extend(files)
        self.assertIn("holiday 'quoted' $var (1).jpg", quarantined)
        self.assertIn("empty.jpg", quarantined)
        self.assertTrue(os.path.isfile(os.path.join(self.root, "Images", "2020", "holiday 'quoted' $var.jpg")))
        self.assertFalse(os.path.isdir(os.path.join(self.root, "Photos", "Nowhere")))

    @unittest.skipIf(shutil.which("bash") is None, "bash is not available")
    def test_generated_shell_script_is_syntactically_valid(self):
        self.run_tool(self.root, "--scripts", "sh")
        completed = subprocess.run(
            ["bash", "-n", os.path.join(self.out, "actions.sh")],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_powershell_script_quotes_paths_safely(self):
        self.run_tool(self.root, "--scripts", "ps1")
        script = self.script("actions.ps1")
        self.assertIn("-LiteralPath", script)
        self.assertIn("param(", script)
        self.assertIn("Move-FileSafe", script)
        self.assertIn("''quoted''", script)
        self.assertTrue(os.path.exists(os.path.join(self.out, "actions.cmd")))

    def test_delete_mode_uses_permanent_removal(self):
        self.run_tool(self.root, "--mode", "delete", "--scripts", "sh")
        script = self.script()
        self.assertIn("delete_file '", script)
        self.assertIn("rm -f --", script)
        self.assertNotIn("quarantine", script)


class ConfigurationTests(MediaCleanupTestCase):
    def test_config_file_is_merged_with_cli_flags(self):
        self.write("Photos/a.jpg", build_jpeg(800, 600))
        self.write("Photos/keep/b.jpg", build_jpeg(640, 480))
        config_path = os.path.join(self.tmp, "config.json")
        with open(config_path, "w", encoding="utf-8") as handle:
            json.dump(
                {
                    "exclude": ["keep/*"],
                    "structure": "{kind}/{ext}",
                    "skip_dirs": ["Nowhere"],
                },
                handle,
            )
        os.makedirs(os.path.join(self.root, "Photos", "Nowhere"), exist_ok=True)
        self.write("Photos/Nowhere/c.jpg", build_jpeg(100, 100))
        self.run_tool(self.root, "--config", config_path)
        report = self.report()
        scanned = [os.path.basename(item) for item in [move["source"] for move in report["moves"]]]
        self.assertEqual(scanned, ["a.jpg"])
        self.assertEqual(
            report["moves"][0]["target"], os.path.join(self.root, "Images", "jpg", "a.jpg")
        )
        self.assertEqual(report["options"]["structure"], "{kind}/{ext}")

    def test_unknown_config_keys_are_reported_as_warnings(self):
        self.write("Photos/a.jpg", build_jpeg(800, 600))
        config_path = os.path.join(self.tmp, "config.json")
        with open(config_path, "w", encoding="utf-8") as handle:
            json.dump({"nonsense": True}, handle)
        self.run_tool(self.root, "--config", config_path)
        self.assertTrue(any("nonsense" in warning for warning in self.report()["warnings"]))

    def test_min_size_filters_small_files(self):
        self.write("Photos/small.jpg", build_jpeg(64, 64, padding=10))
        self.write("Photos/large.jpg", build_jpeg(800, 600, padding=50000))
        self.run_tool(self.root, "--min-size", "10k")
        report = self.report()
        self.assertEqual(report["stats"]["files_scanned"], 1)

    def test_missing_root_fails_with_clear_exit_code(self):
        completed = self.run_tool(os.path.join(self.tmp, "absent"), expect=2)
        self.assertIn("root does not exist", completed.stderr)

    def test_report_artifacts_are_complete(self):
        self.build_standard_library()
        self.run_tool(self.root, "--scripts", "both")
        for name in ("report.json", "report.md", "findings.csv", "actions.sh", "actions.ps1", "actions.cmd"):
            self.assertTrue(
                os.path.isfile(os.path.join(self.out, name)), "%s was not written" % name
            )
        markdown = self.markdown()
        self.assertIn("## Duplicates", markdown)
        self.assertIn("How suggestions are scored", markdown)
        self.assertIn("Suggested to keep", markdown)
        csv_path = os.path.join(self.out, "findings.csv")
        with open(csv_path, "r", encoding="utf-8") as handle:
            header = handle.readline().strip().split(",")
        self.assertEqual(header[0:4], ["category", "id", "decision", "path"])
        report = self.report()
        self.assertEqual(report["stats"]["corrupt_high"], 4)
        self.assertGreater(report["reclaimable_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
