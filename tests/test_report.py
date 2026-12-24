# arr-media-guard, a Sonarr and Radarr import hook that sets default tracks and catches broken files.
# Copyright (C) 2026 samwiseg0
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
"""The golden texts of report.py, the words of every decision output. Each template of a finding, an action, a
subtitle sentence and a dry-run remux has its text here, in each tense it has, and each target has its line. The other
test files assert codes and fields, so a reworded template changes this file only.

Run: pytest tests/test_report.py
"""
import ast
import contextlib
import dataclasses
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import types
import urllib.error
import urllib.request

import pytest

import amg

os.environ["ARR_MEDIA_GUARD_ENV"] = "/nonexistent/arr-media-guard.env"
h = amg.load("arr_media_guard_report")
h.CFG = dataclasses.replace(h.CFG, instance="host1", name="arr-media-guard")
HOOK = "https://discord.example/api/webhooks/1/t0ken-0123456789"   # a made-up webhook
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

SILENT = "the audio is silent at all 3 places checked"
RESTORED = {"name": "Radarr", "came": ["Film A (1979) HDTV-720p.mp4"], "linked": True, "own_copy": False, "others": 0, "stayed": None}
NOTHING_BACK = {"name": "Radarr", "came": [], "linked": True, "own_copy": True, "others": 0, "stayed": "the recycle bin copy changed since its check"}
LANGS = {"a1": "eng", "a2": "eng", "s1": "eng", "s2": "spa", "s3": "eng"}   # the language of each track place, see report.track_langs()
IMPORT = {"name": "Check", "value": "Import check", "inline": True}   # the inline field of an alert of an import
CHAPTER_LINE = "[matroska,webm @ 0x55d0c0a1b2c0] Chapter end time 2553676000000 before start 2553717000000"   # see decide.CHAPTER

# (finding, alert title, color, text in the done tense). LANGS names the track languages.
# Tracks before a failed flag edit, as runner.flags() gives them, see report.failed_edit()
EDIT_A1 = {"pos": "a1", "sel": "track:=2", "lang": "und", "title": "", "default": 1, "role": "main", "original": None, "forced": False}
EDIT_S1 = {"pos": "s1", "sel": "track:=4", "lang": "eng", "title": "", "default": 1, "role": "full", "original": None, "forced": True}
FINDINGS = [
    ({"kind": "language", "want": "English", "has": ["por"]}, "Wrong audio language", "amber", "The audio is Portuguese, but it should be English."),
    ({"kind": "language", "want": "English or Spanish", "has": ["por", "fre"]}, "Wrong audio language", "amber",
     "The audio is French and Portuguese, but it should be English or Spanish."),
    ({"kind": "runtime", "runs": "10:05", "listed": 62}, "Wrong runtime", "amber", "The file runs 10:05, but the listed runtime is 62 minutes."),
    ({"kind": "duration", "why": "The file says it runs 3:05:08, but the video and audio stop at 2:03:26. Players may show the wrong length."},
     "Wrong length in the file", "amber", "The file says it runs 3:05:08, but the video and audio stop at 2:03:26. Players may show the wrong "
     "length."),
    ({"kind": "episode", "imported": [["S04E15", "Boat Trip"]], "said": "the release's NFO", "title": "Splashy Trip/That's No Duck",
      "names": "S04E23 and S04E27"}, "Maybe the wrong episode", "amber",
     "Imported as S04E15 \"Boat Trip\". The release's NFO calls it \"Splashy Trip/That's No Duck\", which is S04E23 and S04E27."),
    ({"kind": "episode", "imported": [["S01E02", "Overnight"]], "said": "the release name", "title": "Anxious Times at Show Alpha",
      "names": "S01E03"}, "Maybe the wrong episode", "amber",
     "Imported as S01E02 \"Overnight\". The release name calls it \"Anxious Times at Show Alpha\", which is S01E03."),
    ({"kind": "episode", "imported": [["S01E05", None], ["S01E06", "Two"]], "said": "the file name", "title": "Three", "names": "S01E07"},
     "Maybe the wrong episode", "amber", "Imported as S01E05 and S01E06 \"Two\". The file name calls it \"Three\", which is S01E07."),
    ({"kind": "content", "signals": ["the audio is Portuguese, but it should be English",
     "the release name says 2017, but the listed year is 1979"], "scored": ["language", "year"], "points": 2}, "Wrong content", "amber",
     "The audio is Portuguese, but it should be English. The release name says 2017, but the listed year is 1979."),
    ({"kind": "audio", "doubts": ["the audio is silent at 1 of 3 places checked", "no audio plays at an earlier place checked"]},
     "Audio may be broken", "amber", "The audio is silent at 1 of 3 places checked. No audio plays at an earlier place checked."),
    ({"kind": "video", "doubts": ["no video at 2:30"]}, "Video may be broken", "amber", "No video at 2:30."),
    ({"kind": "audio", "certain": "the audio is silent at all 3 places checked", "action": {"code": "dry_run"}}, "Broken audio", "red",
     "The audio is silent at all 3 places checked."),
    ({"kind": "video", "certain": "the video is broken at 2 of 3 places checked: 2 playback errors at 6:10 and no video at 31:24",
     "action": {"code": "unconfirmed"}}, "Broken video, not confirmed", "amber",
     "The video is broken at 2 of 3 places checked: 2 playback errors at 6:10 and no video at 31:24."),
    ({"kind": "damage", "fault": "part of the audio cannot be read",
     "line": "This audio track contains 4096 bytes of invalid data which were skipped", "refusal": "the packet data of stream audio 1 (mp3) differ",
     "action": {"code": "capped", "cap": 10}}, "Damaged file", "red",
     "Converting the file to MKV showed that it's damaged, because part of the audio cannot be read. This "
     "audio track contains 4096 bytes of invalid data which were skipped. The new MKV did not match the "
     "original, because the packet data of stream audio 1 (mp3) differ."),
    ({"kind": "damage", "fault": "parts of the file cannot be read", "line": "Invalid data found when processing input", "refusal": None,
     "action": {"code": "would_regrab", "kind": "damage"}}, "Damaged file, re-grab is off", "red",
     "Converting the file to MKV showed that it's damaged, because parts of the file cannot be read. Invalid data found when processing input."),
    ({"kind": "repack", "container": "MP4/QuickTime", "why": "mkvmerge exited 2: x"}, "Conversion to MKV failed", "amber",
     "Couldn't convert the MP4/QuickTime file to MKV, so the original was kept. Mkvmerge exited 2: x."),
    ({"kind": "repack", "state": "converted", "note": "a conversion to MKV finished, and its 2 extras wait in .hide for the next --convert run"},
     "Stopped conversion", "amber", "A conversion to MKV finished, and its 2 extras wait in .hide for the next --convert run."),
    ({"kind": "repack", "state": "held",
     "note": "a conversion to MKV stopped partway, after it hid the original. The original may be hidden as /m/.F.avi.held, "
     "the new file is /m/F.mkv, and 0 extras may be hidden in .hide"}, "Stopped conversion", "amber",
     "A conversion to MKV stopped partway, after it hid the original. The original may be hidden as /m/.F.avi.held, "
     "the new file is /m/F.mkv, and 0 extras may be hidden in .hide."),
    ({"kind": "header", "why": "the size changed from 1000 to 2000 bytes"}, "File repair failed", "amber",
     "Couldn't repair the file. The size changed from 1000 to 2000 bytes. The original file was not changed."),
    ({"kind": "cut", "why": "the video and audio stop at 21:11, but the listed runtime is 25 minutes, and the subtitles run to 23:05"},
     "File may be cut short", "amber", "The video and audio stop at 21:11, but the listed runtime is 25 minutes, and the subtitles run to "
     "23:05. The file may be cut short, or the subtitles may belong to another version. Nothing was changed."),
    ({"kind": "subtitle", "issue": ["a subtitle event runs to 13:23:33, past the video and the audio at 1:54:33"], "tracks": [{"track": "s3",
     "codec": "S_HDMV/PGS", "end": 48213.4, "streams": 6873.9}]}, "Subtitles run past the end", "amber",
     "The English subtitles (track 3) keep going until 13:23:33, but the video and audio end at 1:54:33. "
     "They're in PGS format, which can't be trimmed automatically, so they were left as they are."),
    ({"kind": "sublang", "mismatch": ["subtitle track 1 is tagged English, but its text reads as Romanian"],
     "muted": ["s1 loses its default and forced flags, x"]}, "Subtitle language may be wrong", "amber",
     "Subtitle track 1 is tagged English, but its text reads as Romanian. Nothing else confirms another "
     "language, so the tag was kept. Turned off its default and forced flags."),
    ({"kind": "sublang", "mismatch": ["subtitle track 1 is tagged English, but its text reads as Romanian"], "muted": []},
     "Subtitle language may be wrong", "amber", "Subtitle track 1 is tagged English, but its text reads as Romanian. Nothing else confirms another "
     "language, so the tag was kept."),
    # A failed flag edit: each edit it did not make, the cause, the default tracks after an edit of a default flag, and
    # the closing sentence of a run that wrote nothing
    ({"kind": "edit", "error": "VERIFY FAILED, flags did not change", "unread": None, "on": ["a2 eng", "s1 eng"], "changed": True,
      "planned": [["track:=4", 0, 1]], "tracks": [EDIT_S1]}, "Track flag change failed", "amber",
     "Couldn't turn the default flag off for the English subtitles (track 1). The edit ran, but the tracks did not change. The file "
     "still opens, and its default tracks are the English audio (track 2) and the English subtitles (track 1)."),
    ({"kind": "edit", "error": "mkvpropedit failed: x", "unread": "RuntimeError: mkvmerge: could not open the file", "on": None, "changed": True,
      "planned": [["track:=2", "en", "und", "language"]], "tracks": [EDIT_A1]},
     "Track change failed", "amber", "Couldn't tag the audio (track 1) as English. The program that changes the tracks stopped with an "
     "error. The file no longer opens."),
    ({"kind": "edit", "error": "mkvpropedit failed: x", "unread": None, "on": None, "changed": False,
      "planned": [["track:=4", 0, 1, "flag-forced"]], "tracks": [EDIT_S1]}, "Track flag change failed", "amber",
     "Couldn't turn the forced flag off for the English subtitles (track 1). The program that changes the tracks stopped with an error. "
     "The original file was not changed."),
    ({"kind": "edit", "error": "VERIFY FAILED, flags did not change", "unread": None, "on": [], "changed": True,
      "planned": [["track:=2", 0, 1], ["track:=4", 0, 1, "flag-forced"]], "tracks": [EDIT_A1, EDIT_S1]}, "Track flag change failed", "amber",
     "Couldn't turn the default flag off for the audio (track 1). Couldn't turn the forced flag off for the English subtitles (track 1). "
     "The edit ran, but the tracks did not change. The file still opens, and no track plays by default."),
    ({"kind": "policy", "file": "/etc/arr-media-guard/policy.json", "error": "line 3: a comma is missing", "action": {"code": "no_policy",
     "file": "Film A.mkv"}}, "Policy file didn't load", "amber",
     "/etc/arr-media-guard/policy.json didn't load, so no tracks are changed until it's fixed. line 3: a comma is missing"),
    ({"kind": "submatch", "lines": [{"code": "removed", "track": "s1", "why": "the words differ", "by": "hook", "kept": "/k/Film.mkv"}]},
     "Wrong subtitles", "amber", "The English subtitles (track 1) don't match what's said in the audio. Removed them and kept the "
     "original file at /k/Film.mkv."),
    ({"kind": "subtiming", "lines": [{"code": "check_flash", "track": "s1", "median": 0.25}]},
     "Subtitles out of sync", "amber", "The English subtitles (track 1) flash by too fast to read. Half the lines show for 0.25 s or less. "
     "SUBTITLES is set to check, so they were left as they are."),
    ({"kind": "subtitle", "issue": ["a subtitle event runs to 26:01, past the video and the audio at 23:52"], "tracks": [{"track": "s2",
     "codec": "S_TEXT/ASCII", "end": 1561.0, "streams": 1432.0}]}, "Subtitles run past the end", "amber",
     "The Spanish subtitles (track 2) keep going until 26:01, but the video and audio end at 23:52. "
     "They're in a format that can't be trimmed automatically, so they were left as they are."),
    ({"kind": "burned_in", "lang": "eng", "english": True, "audio": "jpn", "tracks": ["s1"], "edit": "edited"}, "Burned-in subtitles", "amber",
     "The video has English subtitles burned in, and the audio is Japanese. Turned off the default and forced flags of the English subtitles "
     "(track 1)."),
    ({"kind": "burned_in", "lang": "eng", "english": True, "audio": "jpn", "tracks": ["s1", "s3"], "check": True}, "Burned-in subtitles", "amber",
     "The video has English subtitles burned in, and the audio is Japanese. BURNED_IN is set to check, so subtitle tracks 1 and 3 (English) stay "
     "on."),
    ({"kind": "burned_in", "lang": "eng", "english": True, "audio": "jpn", "tracks": ["s1"], "edit": "edit_failed"},
     "Burned-in subtitles", "amber", "The video has English subtitles burned in, and the audio is Japanese. Couldn't turn off the English subtitles "
     "(track 1). The original file was not changed."),
    ({"kind": "burned_in", "lang": "eng", "english": True, "audio": "jpn", "tracks": ["s1"], "edit": "read_only", "result": "read-only, not edited"}, "Burned-in subtitles", "amber",
     "The video has English subtitles burned in, and the audio is Japanese. Couldn't turn off the English subtitles (track 1), because the file "
     "is read-only for AMG. The original file was not changed."),
    ({"kind": "burned_in", "lang": "eng", "english": True, "audio": "jpn", "tracks": ["s1"], "not_mkv": True}, "Burned-in subtitles", "amber",
     "The video has English subtitles burned in, and the audio is Japanese. The file isn't MKV, so the English subtitles (track 1) stay on."),
    ({"kind": "burned_in", "lang": "eng", "english": True, "audio": "und"}, "Burned-in subtitles", "amber",
     "The video has English subtitles burned in, and the language of the audio is unknown, so nothing was changed."),
    ({"kind": "burned_in", "lang": None, "english": None, "audio": "jpn"}, "Burned-in subtitles", "amber",
     "The video has subtitles burned in, but their language couldn't be read. Nothing was changed."),
    ({"kind": "burned_in", "lang": "chi", "english": False, "audio": "jpn", "check": True}, "Burned-in subtitles", "amber",
     "The video has Chinese subtitles burned in. BURNED_IN is set to check, so the file was kept."),
    ({"kind": "burned_in", "lang": "chi", "english": False, "audio": "jpn", "action": {"code": "unconfirmed"}}, "Burned-in subtitles, not confirmed",
     "amber", "The video has Chinese subtitles burned in."),
    ({"kind": "burned_in", "lang": None, "english": False, "audio": "jpn", "action": {"code": "would_regrab", "kind": "burned_in"}},
     "Burned-in subtitles, re-grab is off", "red", "The video has subtitles in another language burned in."),
    ({"kind": "burned_in", "lang": "eng", "english": True, "audio": "jpn", "tracks": ["s1"], "edit": "edit_failed", "changed": True, "on": ["a1 jpn"]},
     "Burned-in subtitles", "amber", "The video has English subtitles burned in, and the audio is Japanese. Couldn't turn off the English subtitles "
     "(track 1). The file still opens, and its default tracks are the Japanese audio (track 1)."),
    ({"kind": "burned_in", "lang": "eng", "english": True, "audio": "jpn", "tracks": ["s1"], "edit": "hardlinked"}, "Burned-in subtitles", "amber",
     "The video has English subtitles burned in, and the audio is Japanese. Couldn't turn off the English subtitles (track 1), because the file "
     "has another hard link, such as the download client's copy. The original file was not changed."),
    ({"kind": "unreadable", "container": "MP4/QuickTime", "tracks": {"s3": {"stream": 4, "lang": "per", "sidecar": "/m/Film A (1979).per.broken-encoding.srt.txt",
     "reused": False, "role": "full", "name": "", "sdh": False, "forced": False}}}, "Unreadable subtitles", "amber",
     "Converted the MP4/QuickTime file to MKV. The Persian subtitles (track 3 of the original file) can't be read as text, so they were removed "
     "and saved beside the file as Film A (1979).per.broken-encoding.srt.txt."),
    ({"kind": "video", "doubts": ["a full read of the file found damaged data at 41:07"], "mark": "whole"}, "Video may be broken", "amber",
     "A full read of the file found damaged data at 41:07. AMG kept the file and did not re-grab it."),
    ({"kind": "unreadable", "kept": "/k/F.mkv", "tracks": {"Film A (1979).pl.srt": {"sidecar": "Film A (1979).pl.broken-encoding.srt.txt"},
                                                         "s10": {"lang": "pol", "role": "sdh", "sidecar": "Film A (1979).pol.10.broken-encoding.ass.txt"},
                                                         "s2": {"lang": "per", "sidecar": "Film A (1979).per.broken-encoding.srt.txt"}}},
     "Unreadable subtitles", "amber",
     "The Persian subtitles (track 2 of the original file) can't be read as text, so they were removed and saved beside the file as "
     "Film A (1979).per.broken-encoding.srt.txt. The Polish SDH subtitles (track 10 of the original file) can't be read as text, so they were "
     "removed and saved beside the file as Film A (1979).pol.10.broken-encoding.ass.txt. The subtitles in Film A (1979).pl.srt can't be read "
     "as text, so the file was renamed to Film A (1979).pl.broken-encoding.srt.txt. The original file is kept at /k/F.mkv."),
    ({"kind": "cover", "tracks": ["v1"], "name": "cover.jpg", "result": "subtitle remux failed: the attachment cover.jpg does not hold the image of track 0"},
     "Cover picture not moved", "amber", "The cover picture is stored as video track 1, so a player may show it in place of the video. AMG tried to "
     "store it as the file's cover art, but rewriting the file failed. The original file was not changed."),
    ({"kind": "cover", "tracks": ["v2"], "name": "cover.jpg", "result": "subtitle remux skipped, hardlinked: track 1: cover picture to the attachment cover.jpg"},
     "Cover picture not moved", "amber", "The cover picture is stored as video track 2, so a player may show it in place of the video. AMG tried to "
     "store it as the file's cover art, but the fix failed, because the file has another hard link, such as the download client's copy. The "
     "original file was not changed."),
    ({"kind": "cover", "tracks": ["v2"], "name": "poster.jpg", "same": ["poster.jpg"],
      "result": "subtitle remux failed: the attachment poster.jpg does not hold the image of track 1"},
     "Cover picture not moved", "amber", "The cover picture is stored as video track 2, so a player may show it in place of the video. The file "
     "holds the same picture as poster.jpg. AMG tried to remove the track, but rewriting the file failed. The original file was not changed."),
    # Each track the remux was to move, and an attachment that is no cover art by its name
    ({"kind": "cover", "tracks": ["v2", "v3"], "name": "cover.jpg", "result": "subtitle remux failed: the attachment cover.jpg does not hold the image of track 2"},
     "Cover picture not moved", "amber", "Cover pictures are stored as video tracks 2 and 3, so a player may show one in place of the video. AMG "
     "tried to move them out of the video tracks, but rewriting the file failed. The original file was not changed."),
    ({"kind": "cover", "tracks": ["v2", "v3"], "name": "cover.jpg", "same": ["cover.jpg", "poster.jpg"], "result": "subtitle remux failed: mkvmerge exited 2: x"},
     "Cover picture not moved", "amber", "Cover pictures are stored as video tracks 2 and 3, so a player may show one in place of the video. The "
     "file holds the same pictures as cover.jpg and poster.jpg. AMG tried to remove the tracks, but rewriting the file failed. The original file "
     "was not changed."),
    ({"kind": "cover", "tracks": ["v2"], "name": "cover2.jpg", "result": "subtitle remux failed: mkvmerge exited 2: x"},
     "Cover picture not moved", "amber", "The cover picture is stored as video track 2, so a player may show it in place of the video. AMG tried to "
     "store it as the attachment cover2.jpg, but rewriting the file failed. The original file was not changed."),
    ({"kind": "frame_rate", "off": 0.365}, "Variable frame rate", "amber",
     "The video has a variable frame rate. 36% of the frames checked stay on the screen longer or shorter than most frames. A player that "
     "follows the frame times plays it right. Nothing was changed."),
    ({"kind": "unreadable", "container": "MP4/QuickTime", "tracks": {"Film A (1979).srt": {"unread": True}}}, "Unreadable subtitles", "amber",
     "Converted the MP4/QuickTime file to MKV. The subtitles in Film A (1979).srt can't be read as text, because AMG can't tell their "
     "character set. The conversion to MKV left them out, and the file was left beside the video as it is."),
    ({"kind": "unreadable", "container": "AVI", "tracks": {"Film A (1979).es.srt": {"unread": "mkvmerge drops 2 of its cues"}}},
     "Subtitles left out of the MKV", "amber", "Converted the AVI file to MKV. The subtitles in Film A (1979).es.srt can't go into the MKV as they "
     "are, because the MKV would lose some of their lines or show them wrong. The conversion to MKV left them out, and the file was left beside "
     "the video as it is."),
    # Several sidecars left beside the file share the two sentences, and a sentence per reason names them. The decision
    # line keeps why mkvmerge misreads each one.
    ({"kind": "unreadable", "container": "AVI", "tracks": {"Film A (1979).1.srt": {"unread": "mkvmerge drops 2 of its cues"},
                                                         "Film A (1979).2.srt": {"unread": "mkvmerge reads the timing line at line 5 as text"}}},
     "Subtitles left out of the MKV", "amber", "Converted the AVI file to MKV. The subtitles in 2 files can't go into the MKV as they are. The "
     "conversion to MKV left them out, and the files were left beside the video as they are. The MKV would lose some of the lines of "
     "Film A (1979).1.srt and Film A (1979).2.srt or show them wrong."),
    ({"kind": "unreadable", "container": "AVI", "tracks": {"Film A (1979).es.srt": {"unread": "mkvmerge drops 2 of its cues"}, "Film A (1979).hr.srt": {"unread": True}}},
     "Unreadable subtitles", "amber", "Converted the AVI file to MKV. The subtitles in 2 files can't go into the MKV as they are. The conversion "
     "to MKV left them out, and the files were left beside the video as they are. The MKV would lose some of the lines of Film A (1979).es.srt "
     "or show them wrong. AMG can't tell the character set of Film A (1979).hr.srt."),
    ({"kind": "unreadable", "container": "AVI", "tracks": {"Film A (1979).hr.srt": {"unread": True}, "Film A (1979).sr.srt": {"unread": True}}},
     "Unreadable subtitles", "amber", "Converted the AVI file to MKV. The subtitles in 2 files can't go into the MKV as they are. The conversion "
     "to MKV left them out, and the files were left beside the video as they are. AMG can't tell the character set of Film A (1979).hr.srt and "
     "Film A (1979).sr.srt."),
    ({"kind": "unreadable", "container": "AVI", "tracks": {"Film A (1979).es.srt": {"unread": "mkvmerge drops 2 of its cues"}},
      "remux": {"kind": "unreadable", "tracks": {"s2": {"lang": "per", "sidecar": "Film A (1979).per.broken-encoding.srt.txt"}}}},
     "Unreadable subtitles", "amber", "Converted the AVI file to MKV. The subtitles in Film A (1979).es.srt can't go into the MKV as they are, "
     "because the MKV would lose some of their lines or show them wrong. The conversion to MKV left them out, and the file was left beside the "
     "video as it is. The Persian subtitles (track 2 of the converted file) can't be read as text, so they were removed and saved beside the "
     "file as Film A (1979).per.broken-encoding.srt.txt."),
    ({"kind": "audio", "doubts": ["the start of the audio failed to decode, with 470 errors"], "mark": "whole"}, "Audio may be broken", "amber",
     "The start of the audio failed to decode, with 470 errors. AMG kept the file and did not re-grab it."),
    ({"kind": "subtiming", "lines": [{"code": "check_flash", "track": "s1", "median": 0.25}, {"code": "not_retimed", "tracks": ["s2"], "block": None,
      "result": "subtitle remux failed: mkvmerge exited 2"}]}, "Rewrite failed", "amber", "The Spanish subtitles (track 2) need new times, but "
     "rewriting the file failed. The original file was not changed. The English subtitles (track 1) flash by too fast to read. Half the lines "
     "show for 0.25 s or less. SUBTITLES is set to check, so they were left as they are."),
    # A sidecar that mkvmerge stops reading names the line, as each such sidecar does among several.
    ({"kind": "unreadable", "container": "MP4/QuickTime", "tracks": {"Film A (1979).srt": {"unread": "mkvmerge stops reading it at line 10550"}}},
     "Subtitles left out of the MKV", "amber", "Converted the MP4/QuickTime file to MKV. The subtitles in Film A (1979).srt can't go into the MKV "
     "as they are, because mkvmerge stops reading the file at line 10550, so the MKV would lose every line after it. The conversion to MKV left "
     "them out, and the file was left beside the video as it is."),
    ({"kind": "unreadable", "container": "AVI", "tracks": {"Film A (1979).1.srt": {"unread": "mkvmerge drops 2 of its cues"},
                                                         "Film A (1979).2.srt": {"unread": "mkvmerge stops reading it at line 7"},
                                                         "Film A (1979).3.srt": {"unread": "mkvmerge stops reading it at line 12"}}},
     "Subtitles left out of the MKV", "amber", "Converted the AVI file to MKV. The subtitles in 3 files can't go into the MKV as they are. The "
     "conversion to MKV left them out, and the files were left beside the video as they are. For Film A (1979).2.srt, mkvmerge stops reading the "
     "file at line 7, so the MKV would lose every line after it. For Film A (1979).3.srt, mkvmerge stops reading the file at line 12, so the MKV "
     "would lose every line after it. The MKV would lose some of the lines of Film A (1979).1.srt or show them wrong."),
    # The cause of a refusal in plain words, in place of the refusal. Another refusal keeps its words.
    ({"kind": "repack", "container": "AVI", "why": "stream audio 1 (mp3) holds 9 packets in the new file, 11 in the original",
      "causes": [{"refusal": "stream audio 1 (mp3) holds 9 packets in the new file, 11 in the original", "stream": "audio 1",
                  "riff_tail": {"bytes": 356, "packets": 1}}]}, "Conversion to MKV failed", "amber",
     "Couldn't convert the AVI file to MKV, so the original was kept. The AVI file holds 356 bytes after its end, and players read them as audio. "
     "The MKV copy leaves them out."),
    ({"kind": "repack", "container": "MPEG program stream", "why": "x",
      "refusals": ["stream video 0 (mpeg1video) holds 9 packets in the new file, 10 in the original",
                   "stream audio 1 starts +0.000 s from the video in the new file, +0.067 s in the original"],
      "causes": [{"refusal": "stream video 0 (mpeg1video) holds 9 packets in the new file, 10 in the original", "stream": "video 0", "header_repeat": 12}]},
     "Conversion to MKV failed", "amber", "Couldn't convert the MPEG program stream file to MKV, so the original was kept. The MPEG file opens with "
     "its video settings written twice, and the MKV copy writes them once. AMG has no rule that proves such a copy matches. Stream audio 1 starts "
     "+0.000 s from the video in the new file, +0.067 s in the original."),
    ({"kind": "repack", "container": "AVI", "why": "the packet data of stream video 0 (mpeg4) differ",
      "causes": [{"refusal": "another refusal", "stream": "audio 1", "riff_tail": {"bytes": 356, "packets": 1}}]}, "Conversion to MKV failed", "amber",
     "Couldn't convert the AVI file to MKV, so the original was kept. The packet data of stream video 0 (mpeg4) differ."),
    # A read-only file: six edits of an untagged audio and subtitle track of an English series
    ({"kind": "edit", "error": "read-only, not edited", "unread": None, "on": None, "changed": False,
      "planned": [["track:=2", "en", "und", "language"], ["track:=2", "en", None, "language-ietf"], ["track:=2", 1, None, "flag-original"],
                  ["track:=3", "en", "und", "language"], ["track:=3", "en", None, "language-ietf"], ["track:=3", 1, None, "flag-original"]],
      "tracks": [{"pos": "a1", "sel": "track:=2", "lang": "und", "title": "", "default": 1, "role": "main", "original": None, "forced": False},
                 {"pos": "s1", "sel": "track:=3", "lang": "und", "title": "", "default": 0, "role": "full", "original": None, "forced": False}]},
     "Track change failed", "amber", "Couldn't mark the English audio (track 1) and the English subtitles (track 1) as the original "
     "language. Couldn't tag the audio (track 1) as English. Couldn't tag the subtitles (track 1) as English. The file is read-only for AMG. "
     "The original file was not changed."),
    # The run replaced the file in a remux first, so it says nothing of the original
    ({"kind": "edit", "error": "read-only, not edited", "unread": None, "on": None, "changed": True,
      "planned": [["track:=2", 0, 1], ["track:=4", 1, 0, "flag-forced"]],
      "tracks": [{"pos": "a1", "sel": "track:=2", "lang": "por", "title": "", "default": 1, "role": "main", "original": None, "forced": False},
                 {"pos": "s1", "sel": "track:=4", "lang": "eng", "title": "Signs", "default": 0, "role": "forced", "original": None, "forced": False}]},
     "Track flag change failed", "amber", "Couldn't turn the default flag off for the Portuguese audio (track 1). Couldn't turn the forced flag "
     "on for the English forced subtitles (track 1, \"Signs\"). The file is read-only for AMG."),
    # The two refusals of process.edit() before the write
    ({"kind": "edit", "error": "not edited, as a flag edit would put the 700 bytes past its end inside the Matroska Segment: a blank gap",
      "unread": None, "on": ["a1 eng"], "changed": False, "planned": [["track:=4", 0, 1]], "tracks": [EDIT_S1]}, "Track flag change failed", "amber",
     "Couldn't turn the default flag off for the English subtitles (track 1). A change in place would break the layout of the file, and "
     "AMG could not rewrite the file instead. The file still opens, and its default tracks are the English audio (track 1). The original "
     "file was not changed."),
    ({"kind": "edit", "error": "not edited: the run was stopped", "unread": None, "on": [], "changed": False,
      "planned": [["track:=2", 1, None, "flag-commentary"]], "tracks": [EDIT_A1]}, "Track flag change failed", "amber",
     "Couldn't turn the commentary flag on for the audio (track 1). The run was stopped before the change. The original file was not changed."),
    # A track taken out for bytes that are not UTF-8 names its broken characters. A garbled track keeps its words.
    ({"kind": "unreadable", "kept": "/k/F.mkv", "tracks": {"s3": {"lang": "eng", "sidecar": "/m/Film A (1979).eng.broken-encoding.srt.txt", "encoding": True},
                                                         "s5": {"lang": "pol", "sidecar": "/m/Film A (1979).pol.broken-encoding.srt.txt"}}},
     "Unreadable subtitles", "amber",
     "The English subtitles (track 3 of the original file) show broken characters, because some of their bytes aren't valid text. They were "
     "removed and saved beside the file as Film A (1979).eng.broken-encoding.srt.txt. The Polish subtitles (track 5 of the original file) can't "
     "be read as text, so they were removed and saved beside the file as Film A (1979).pol.broken-encoding.srt.txt. The original file is kept at "
     "/k/F.mkv."),
    ({"kind": "repack", "container": "AVI", "why": "audio track 1 is WMA (0x0161), which mkvmerge can't put into an MKV",
      "unread_audio": [{"track": 1, "codec": "WMA", "tag": "0x0161"}]}, "Conversion to MKV failed", "amber",
     "The AVI file has WMA audio (track 1), which mkvmerge can't put into an MKV, so the original was kept."),
    ({"kind": "repack", "container": "AVI", "why": "x", "unread_audio": [{"track": 1, "codec": "ADPCM", "tag": "0x0002"},
                                                                         {"track": 3, "codec": None, "tag": "0x5346"}]},
     "Conversion to MKV failed", "amber", "The AVI file has ADPCM audio (track 1) and audio in the format 0x5346 (track 3), which mkvmerge "
     "can't put into an MKV, so the original was kept."),
]

# (action, the end it gives the title of broken audio, its text). Each text ends with the restore, see restored().
ACTIONS = [
    ({"code": "regrabbed", "name": "Radarr", "kind": "audio", "n": 1}, ", re-grabbed",
     "Deleted the broken file and marked the grab as failed, so Radarr is searching for another copy."),
    ({"name": "Radarr", "came": ["Film A (1979) HDTV-720p.mp4"], "linked": True, "own_copy": False, "others": 0, "stayed": None,
     "code": "regrabbed", "kind": "audio", "n": 1}, ", old file restored",
     "Deleted the broken upgrade and marked the grab as failed, so Radarr is searching for another copy. "
     "Put back the old file from the recycle bin: Film A (1979) HDTV-720p.mp4. Radarr picked it up again."),
    ({"name": "Radarr", "came": ["Film A (1979) HDTV-720p.mp4"], "linked": True, "own_copy": False, "others": 0, "stayed": None,
     "code": "regrabbed", "kind": "audio", "n": 1, "failed_before": True}, ", old file restored",
     "Deleted the broken upgrade. Its download was already marked as failed, so Radarr is already "
     "searching for another copy. Put back the old file from the recycle bin: Film A (1979) HDTV-720p.mp4. Radarr picked it up again."),
    ({"code": "regrabbed", "name": "Radarr", "kind": "video", "n": 1, "failed_before": True}, ", re-grabbed",
     "Deleted the broken file. Its download was already marked as failed, so Radarr is already searching for another copy."),
    ({"code": "regrabbed", "name": "Sonarr", "kind": "audio", "n": 3, "came": ["Show - s01e01 - HDTV-720p.mkv"], "linked": True, "own_copy": False,
     "others": 1, "stayed": None}, ", old file restored",
     "Deleted 3 broken files from this download and marked the grab as failed, so Sonarr is searching for "
     "other copies. Put back the old file from the recycle bin: Show - s01e01 - HDTV-720p.mkv. Sonarr "
     "picked it up again. Also put back the old file of 1 more broken file from this download."),
    ({"code": "regrabbed", "name": "Sonarr", "kind": "content", "n": 2, "came": ["a.mkv", "b.mkv"], "linked": False, "own_copy": True, "others": 2,
     "stayed": None}, ", old file restored", "Deleted 2 files with the wrong content from this download and marked the grab as failed, so Sonarr "
     "is searching for other copies. Put back the old files from the kept copies: a.mkv, b.mkv. Sonarr "
     "didn't pick them up within 120 seconds. Also put back the old files of 2 more broken files from this download."),
    ({"name": "Radarr", "came": [], "linked": True, "own_copy": True, "others": 0, "stayed": "the recycle bin no longer holds it",
     "code": "regrabbed", "kind": "audio", "n": 1}, ", re-grabbed",
     "Deleted the broken file and marked the grab as failed, so Radarr is searching for another copy. The "
     "old file wasn't put back, because the recycle bin no longer holds it."),
    ({"name": "Radarr", "came": [], "linked": True, "own_copy": True, "others": 0, "stayed": "the recycle bin copy changed since its check",
     "code": "searched"}, ", re-grabbed", "Deleted the broken file and asked Radarr to search for another copy. It was a manual import, so "
     "there was no grab to mark as failed. The old file wasn't put back, because the recycle bin copy changed since its check."),
    ({"name": "Radarr", "came": [], "linked": True, "own_copy": True, "others": 0, "stayed": "the recycle bin copy changed since its check",
     "code": "deleted"}, "", "Deleted the broken file. Its item isn't monitored, so no search was started. The old file wasn't put "
     "back, because the recycle bin copy changed since its check."),
    ({"name": "Radarr", "came": ["Film A (1979) HDTV-720p.mp4"], "linked": True, "own_copy": False, "others": 0, "stayed": None,
     "code": "restored"}, ", old file restored",
     "Deleted the broken file. It was a manual import, so there was no grab to mark as failed, and Radarr "
     "won't search for another copy. Put back the old file from the recycle bin: Film A (1979) HDTV-720p.mp4. Radarr picked it up again."),
    ({"name": "Radarr", "came": [], "linked": True, "own_copy": True, "others": 0,
     "stayed": "its recycle bin copy or its path changed before the delete", "code": "no_grab"}, "",
     "Radarr has no record of grabbing it, so the file was kept. The old file wasn't put back, because its "
     "recycle bin copy or its path changed before the delete."),
    ({"code": "no_grab", "name": "Radarr"}, "", "Radarr has no record of grabbing it, so the file was kept."),
    ({"code": "would_regrab", "kind": "audio"}, ", re-grab is off", "Re-grabs for broken audio are off, so the file was kept."),
    ({"code": "unconfirmed"}, ", not confirmed", "A second check didn't find the same problem, so the file was kept."),
    ({"code": "capped", "cap": 10}, "", "The limit of 10 re-grabs a day was reached, so the file was kept."),
    ({"code": "failed", "step": "the delete", "error": "HTTPError: 500"}, "", "The re-grab failed during the delete. HTTPError: 500"),
    ({"code": "failed", "manual": True, "step": "reading which items are monitored", "error": "x" * 300}, "",
     ("The restore failed during reading which items are monitored. " + "x" * 300)[:300]),
    ({"code": "dry_run"}, "", "Dry run, so nothing was changed."),
    ({"code": "no_policy", "file": "Film A.mkv"}, "", "Skipped Film A.mkv."),
    ({"name": "Radarr", "came": [], "linked": True, "own_copy": True, "others": 1, "stayed": "the recycle bin copy changed since its check",
     "code": "restored"}, "", "Deleted the broken file. It was a manual import, so there was no grab to mark as failed, and Radarr won't search "
     "for another copy. Also put back the old file of 1 more broken file from this download. The old file wasn't put back, because the recycle "
     "bin copy changed since its check."),
    ({"code": "regrabbed", "name": "Radarr", "kind": "burned_in", "n": 1}, ", re-grabbed",
     "Deleted the file and marked the grab as failed, so Radarr is searching for another copy."),
    ({"name": "Radarr", "came": ["Film A (1979) HDTV-720p.mp4"], "linked": True, "own_copy": False, "others": 0, "stayed": None,
     "code": "restored", "kind": "burned_in"}, ", old file restored",
     "Deleted the file. It was a manual import, so there was no grab to mark as failed, and Radarr won't search for another copy. Put back the "
     "old file from the recycle bin: Film A (1979) HDTV-720p.mp4. Radarr picked it up again."),
    ({"code": "disagreed"}, ", not confirmed", "A second check on other frames disagreed, so nothing was changed."),
    ({"code": "unsure"}, ", not confirmed", "A second check on other frames couldn't tell, so nothing was changed."),
    ({"code": "once"}, "", "An earlier copy was already re-grabbed for this, so this copy was kept."),
    ({"code": "check", "kind": "audio"}, ", would re-grab", "An import would re-grab the file. This check never re-grabs, so it was kept."),
    # A re-grab names the indexer and the posted date of its grab record, see regrab.grab_facts(), each one it holds
    ({"code": "regrabbed", "name": "Sonarr", "kind": "video", "n": 1, "indexer": "nzbs.example.org", "posted": "2025-01-09"}, ", re-grabbed",
     "Deleted the broken file and marked the grab as failed, so Sonarr is searching for another copy. The download came from "
     "nzbs.example.org, posted on 2025-01-09."),
    ({"code": "regrabbed", "name": "Sonarr", "kind": "content", "n": 2, "indexer": "NZB"}, ", re-grabbed",
     "Deleted 2 files with the wrong content from this download and marked the grab as failed, so Sonarr is searching for other copies. "
     "The download came from NZB."),
    ({"name": "Radarr", "came": ["Film A (1979) HDTV-720p.mp4"], "linked": True, "own_copy": False, "others": 0, "stayed": None,
      "code": "regrabbed", "kind": "audio", "n": 1, "failed_before": True, "posted": "2014-10-22"}, ", old file restored",
     "Deleted the broken upgrade. Its download was already marked as failed, so Radarr is already searching for another copy. The download "
     "was posted on 2014-10-22. Put back the old file from the recycle bin: Film A (1979) HDTV-720p.mp4. Radarr picked it up again."),
]


HARDLINKED = ("--apply would leave the file as it is, because it has another hard link, such as the download client's copy. Run --apply again "
              "after the other link is gone, for example after the download client removes its copy.")
# (block of subtitles.remux_block(), what --apply would do)
BLOCKS = [
    ({"code": "remux"}, "--apply would remux the file."),
    ({"code": "hardlinked", "why": "hardlinked"}, HARDLINKED),
    ({"code": "cap", "why": "over the 30 GB repack cap"}, "--apply would skip the remux, because the file is over the 30 GB repack cap. Raise "
                                                         "REPACK_MAX_GB to remux it."),
    ({"code": "space", "folder": "/m/Film", "free": 1.04, "need": 8.0}, "--apply would skip the remux, because /m/Film has 1.0 GB free, and the "
                                                                       "remux needs 8.0 GB there. Free space in /m/Film."),
    ({"code": "keep_root", "root": "/m/.kept", "user": "uid 80 and gid 81"}, "--apply would skip the remux, because uid 80 and gid 81 cannot write "
                                                                            "to /m/.kept, where it keeps the original. Make /m/.kept writable for "
                                                                            "them. In Docker, PUID and PGID set them."),
    ({"code": "keep_create", "root": "/m/.kept", "user": "uid 80 and gid 81"}, "--apply would skip the remux, because uid 80 and gid 81 cannot "
                                                                              "create /m/.kept, where it keeps the original. Create /m/.kept, "
                                                                              "writable for uid 80 and gid 81. In Docker, PUID and PGID set them."),
    ({"code": "keep", "why": "/m is on another file system with 0.1 GB free"}, "--apply would skip the remux, because it cannot keep the "
                                                                               "original. /m is on another file system with 0.1 GB free."),
]

STAYS = {"code": "stays", "track": "s1", "why": "the words differ", "gone": False, "result": None, "kept_back": None, "flags_off": True}
# (sentence of a subtitle alert, its text when done, its text when planned)
SUB_LINES = [
    ({"code": "removed", "track": "s2", "why": "the words differ", "by": "run", "kept": "/k/F.mkv"},
     "The Spanish subtitles (track 2) don't match what's said in the audio. Removed them and kept the original file at /k/F.mkv.", None),
    ({"code": "stays", "track": "s1", "why": "the words differ", "gone": False, "result": None, "kept_back": None, "flags_off": True},
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, "
     "because the run could not remove them. Turned off their default and forced flags.",
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, "
     "because the run could not remove them. --apply would turn their default and forced flags off."),
    ({"code": "stays", "track": "s1", "why": "the words differ", "gone": False, "result": None, "kept_back": "check", "flags_off": False},
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, "
     "because SUBTITLES is set to check. Their flags were left as they are.", None),
    ({"code": "stays", "track": "s1", "why": "the words differ", "gone": False, "result": None, "kept_back": "keep_days", "flags_off": True},
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, "
     "because KEEP_ORIGINALS_DAYS is 0, and a removal needs a copy of the original. Turned off their default and forced flags.",
     "The English subtitles (track 1) don't match what's said in the audio. They would stay in the file, "
     "because a removal keeps the original, and KEEP_ORIGINALS_DAYS is 0. Set KEEP_ORIGINALS_DAYS above 0 "
     "to remove them. --apply would turn their default and forced flags off."),
    ({"code": "stays", "track": "s1", "why": "the words differ", "gone": True, "result": "subtitle remux failed: mkvmerge exited 2",
     "kept_back": None, "flags_off": True, "block": {"code": "remux"}, "hardlinked": False},
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, "
     "because rewriting the file failed. Turned off their default and forced flags.",
     "The English subtitles (track 1) don't match what's said in the audio. --apply would remove them."),
    ({"code": "stays", "track": "s1", "why": "the words differ", "gone": True,
     "result": "subtitle remux skipped, over the 30 GB repack cap: remove track 3", "kept_back": None, "flags_off": True, "block": {"code": "cap",
     "why": "over the 30 GB repack cap"}, "hardlinked": False},
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, "
     "because the file is over the 30 GB limit of REPACK_MAX_GB. Turned off their default and forced flags.",
     "The English subtitles (track 1) don't match what's said in the audio. --apply would skip the remux, "
     "because the file is over the 30 GB repack cap. Raise REPACK_MAX_GB to remux it. They would stay in "
     "the file. --apply would turn their default and forced flags off."),
    ({"code": "stays", "track": "s1", "why": "the words differ", "gone": True, "result": "subtitle remux skipped, hardlinked: remove track 3",
     "kept_back": None, "flags_off": True, "block": {"code": "hardlinked", "why": "hardlinked"}, "hardlinked": True},
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, "
     "because the file has another hard link, such as the download client's copy. Turned off their default and forced flags.",
     "The English subtitles (track 1) don't match what's said in the audio. --apply would leave the file "
     "as it is, because it has another hard link, such as the download client's copy. Run --apply again "
     "after the other link is gone, for example after the download client removes its copy."),
    ({"code": "sidecar", "name": "F.en.srt", "why": "the words differ", "kept": "/k/F.en.srt", "left": None},
     "The subtitles in F.en.srt don't match what's said in the audio. Moved the file to /k/F.en.srt.", None),
    ({"code": "sidecar", "name": "F.en.srt", "why": "the words differ", "kept": None, "left": None},
     "The subtitles in F.en.srt don't match what's said in the audio. The file was left beside the video, because this is a dry run.", None),
    ({"code": "converted_sidecar", "name": "F.fr.srt", "why": "the words differ", "kept": None, "left": "it does not read"},
     "The subtitles in F.fr.srt don't match what's said in the audio, so the conversion to MKV left them "
     "out. The file was left beside the video, because it does not read.", None),
    ({"code": "converted_track", "track": "s1", "why": "the words differ", "kept": "/k/F.mp4"},
     "Subtitle track 1 of the original file doesn't match what's said in the audio, so the conversion to "
     "MKV left it out. The original file is kept at /k/F.mp4.", None),
    ({"code": "sidecar_left", "name": "F.en.srt", "why": "a fix of +2.00 s", "left": "SUBTITLES is set to check", "action": "retime"},
     "The subtitles in F.en.srt are out of sync, but AMG didn't change them, because SUBTITLES is set to check.", None),
    ({"code": "off", "track": "s2", "ref": None, "why": "the cues are off", "offsets": [2.55, 5.28], "unfixed": None},
     "The Spanish subtitles (track 2) are out of sync by different amounts in different parts of the file: "
     "2.5 s and 5.3 s late. One shift can't fix that, so they were left as they are.", None),
    ({"code": "off", "track": "F.en.srt", "ref": "s1", "why": "the cues are off", "offsets": None, "unfixed": -2.04},
     "The subtitles in F.en.srt seem about 2.0 s early compared with the English subtitles (track 1), but "
     "no fix lined them up well enough, so they were left as they are.", None),
    ({"code": "off", "track": "s2", "ref": "F.en.srt", "why": "the cues are off"},
     "The Spanish subtitles (track 2) are out of sync compared with the subtitles in F.en.srt, but no fix "
     "lined them up well enough, so they were left as they are.", None),
    ({"code": "not_retimed", "tracks": ["s1", "s3"], "result": "subtitle remux skipped, low space: 1.0 GB free for 8.0 GB: track 2: +2.000 s",
     "block": {"code": "remux"}}, "Subtitle tracks 1 and 3 (English) need new times, but the fix failed, because only 1.0 GB is free "
     "for the 8.0 GB file. The original file was not changed.", "Subtitle tracks 1 and 3 (English) need new times. --apply would remux the file."),
    ({"code": "not_retimed", "tracks": ["s1"],
     "result": "subtitle remux failed, the original changed: the app replaced or renamed the original during the subtitle remux",
     "block": {"code": "remux"}}, "The English subtitles (track 1) need new times, but the fix failed, because the app replaced or "
     "renamed the file at the same time. The original file was not changed.",
     "The English subtitles (track 1) need new times. --apply would remux the file."),
    ({"code": "check_times", "track": "s1", "why": "a fix of +2.00 s", "fix": {"offset": 2.0, "rate": "1/1"}},
     "The English subtitles (track 1) are about 2.0 s late. SUBTITLES is set to check, so they were left as they are.", None),
    ({"code": "check_times", "track": "s2", "why": "a fix of -1.25 s and the ratio 25/24", "fix": {"offset": -1.25, "rate": "25/24"}},
     "The Spanish subtitles (track 2) are about 1.2 s early at the start and drift over time. SUBTITLES is "
     "set to check, so they were left as they are.", None),
    ({"code": "check_flash", "track": "s1", "median": 0.254},
     "The English subtitles (track 1) flash by too fast to read. Half the lines show for 0.25 s or less. "
     "SUBTITLES is set to check, so they were left as they are.", None),
    ({"code": "garbled", "tracks": ["s2"], "repair": True, "flags_off": True, "result": "subtitle remux failed: mkvmerge exited 2",
      "block": {"code": "remux"}, "hardlinked": False},
     "The Spanish subtitles (track 2) show garbled characters, but rewriting the file failed. The original file was not changed.",
     "The Spanish subtitles (track 2) show garbled characters. --apply would remux the file."),
    ({"code": "garbled", "tracks": ["s1", "s3"], "repair": True, "flags_off": False},
     "Subtitle tracks 1 and 3 (English) show garbled characters. SUBTITLES is set to check, so they were left as they are.", None),
    ({"code": "garbled", "tracks": ["s2"], "repair": False, "flags_off": True},
     "The Spanish subtitles (track 2) show garbled characters, but the right text couldn't be worked out for sure, so they were left as they "
     "are.", None),
    ({"code": "repaired", "tracks": ["s1", "s2"], "kept": "/k/F.mkv"},
     "The English subtitles (track 1) and the Spanish subtitles (track 2) showed garbled characters. Replaced them with the same subtitles "
     "in readable characters and kept the original file at /k/F.mkv.", None),
    ({"code": "removed", "track": "s3", "why": "a lift of 0.08", "by": "run", "kept": "/k/F.mkv", "layout": True},
     "The English subtitles (track 3) don't line up with the speech in the audio, so they may be from another episode or "
     "version. Removed them and kept the original file at /k/F.mkv.", None),
    ({**STAYS, "layout": True, "kept_back": "check", "flags_off": False},
     "The English subtitles (track 1) don't line up with the speech in the audio, so they may be from another episode or "
     "version. They're still in the file, because SUBTITLES is set to check. Their flags were left as they are.", None),
    ({"code": "sidecar", "name": "F.es.srt", "why": "a lift of 0.08", "kept": "/k/F.es.srt", "left": None, "layout": True},
     "The subtitles in F.es.srt don't line up with the speech in the audio, so they may be from another episode or "
     "version. Moved the file to /k/F.es.srt.", None),
    ({"code": "layout", "track": "s3"},
     "The English subtitles (track 3) don't line up with the speech in the audio, so they may be from another episode or "
     "version. They were left as they are.", None),
    ({"code": "layout", "track": "F.es.srt"},
     "The subtitles in F.es.srt don't line up with the speech in the audio, so they may be from another episode or "
     "version. They were left as they are.", None),
    ({"code": "live", "track": "s1", "lag": 8.0, "moved": 300, "cues": 400, "left": 100, "flags_off": True},
     "The English subtitles (track 1) run behind the speech by a different amount on each line, as live captions do. On average they "
     "are about 8.0 s late. Moved 300 of 400 lines to their speech. 100 lines could not be timed.",
     "The English subtitles (track 1) run behind the speech by a different amount on each line, as live captions do. On average they "
     "are about 8.0 s late. --apply would move 300 of 400 lines to their speech. 100 lines could not be timed."),
    ({"code": "live", "track": "s1", "lag": 8.0, "moved": 300, "cues": 400, "left": 100, "flags_off": True, "block": {"code": "remux"}},
     "The English subtitles (track 1) run behind the speech by a different amount on each line, as live captions do. On average they "
     "are about 8.0 s late. Moved 300 of 400 lines to their speech. 100 lines could not be timed.",
     "The English subtitles (track 1) run behind the speech by a different amount on each line, as live captions do. On average they "
     "are about 8.0 s late. --apply would move 300 of 400 lines to their speech. 100 lines could not be timed."),
    ({"code": "live", "track": "s1", "lag": 8.0, "moved": 300, "cues": 400, "left": 100, "flags_off": True, "block": {"code": "cap", "why": "over the 30 GB repack cap"}},
     "The English subtitles (track 1) run behind the speech by a different amount on each line, as live captions do. On average they "
     "are about 8.0 s late. Moved 300 of 400 lines to their speech. 100 lines could not be timed.",
     "The English subtitles (track 1) run behind the speech by a different amount on each line, as live captions do. On average they "
     "are about 8.0 s late. --apply would move 300 of 400 lines to their speech. 100 lines could not be timed. "
     "--apply would skip the remux, because the file is over the 30 GB repack cap. Raise REPACK_MAX_GB to remux it."),
    ({"code": "live", "track": "s1", "lag": 0.6, "moved": 0, "cues": 400, "left": 350, "flags_off": True},
     "The English subtitles (track 1) run behind the speech by a different amount on each line, as live captions do. On average they "
     "are about 0.6 s late. None of their lines could be matched to the speech, so they were left as they are.", None),
    ({"code": "live", "track": "s1", "lag": 8.0, "moved": 380, "cues": 400, "left": 10, "flags_off": False},
     "The English subtitles (track 1) run behind the speech by a different amount on each line, as live captions do. On average they "
     "are about 8.0 s late. SUBTITLES is set to check, so they were left as they are.", None),
    ({"code": "garbled_sidecar", "name": "F.pl.srt", "to": "F.pl.broken-encoding.srt.txt", "left": "SUBTITLES is set to check"},
     "The subtitles in F.pl.srt show garbled characters. AMG didn't rename the file, because SUBTITLES is set to check.", None),
    ({"code": "garbled", "tracks": ["s2"], "repair": False, "flags_off": True, "result": "subtitle remux failed: mkvmerge exited 2",
      "names": ["F.spa.broken-encoding.srt.txt"], "block": {"code": "remux"}, "hardlinked": False},
     "The Spanish subtitles (track 2) show garbled characters, but rewriting the file failed. The original file was not changed.",
     "The Spanish subtitles (track 2) show garbled characters, and the right text couldn't be worked out for sure. "
     "--apply would take them out of the file and keep their text beside the video as F.spa.broken-encoding.srt.txt."),
    ({"code": "garbled", "tracks": ["s2"], "repair": False, "flags_off": True, "kept_back": "keep_days"},
     "The Spanish subtitles (track 2) show garbled characters, and the right text couldn't be worked out for sure. They're still in the "
     "file, because KEEP_ORIGINALS_DAYS is 0, and a removal needs a copy of the original.", None),
    ({"code": "off", "track": "s2", "ref": None, "why": "the cues are off", "offsets": [2.05, 2.05, 10.05], "unfixed": None, "layout": True},
     "The Spanish subtitles (track 2) line up with the speech at different times in different parts of the file, between 2.0 s and "
     "10.1 s late. They may be from another version, so they were left as they are.", None),
    # A reference gives ten slices, so the alert names the least and the most off, of either sign.
    ({"code": "off", "track": "s2", "ref": "s1", "why": "the cues are off", "offsets": [-0.2, -0.3, -0.2, -0.2, -0.3, -0.2, -1.1, -1.0, -1.1, -1.1],
      "unfixed": None}, "The Spanish subtitles (track 2) are out of sync compared with the English subtitles (track 1) by different amounts in "
     "different parts of the file, between 0.2 s and 1.1 s early. One shift can't fix that, so they were left as they are.", None),
    ({"code": "off", "track": "s2", "ref": "s1", "why": "the cues are off", "offsets": [0.6, 0.1, 0.0, -0.1, -0.2, -0.3, -0.4, -0.5, -0.6, -0.4],
      "unfixed": None}, "The Spanish subtitles (track 2) are out of sync compared with the English subtitles (track 1) by different amounts in "
     "different parts of the file, between 0.6 s early and 0.6 s late. One shift can't fix that, so they were left as they are.", None),
    # A drift that no check confirmed names both ends of its line. A plain shift keeps one number.
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": None, "unfixed": -0.68, "unconfirmed": {"rate": "1001/1000", "offset": -0.68},
      "duration": 1380}, "The English subtitles (track 1) seem about 0.7 s early at the start and about 0.7 s late by the end, but no fix "
     "lined them up well enough, so they were left as they are.", None),
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": None, "unfixed": -0.85, "unconfirmed": {"rate": "1/1", "offset": -0.85},
      "duration": 1380}, "The English subtitles (track 1) seem about 0.8 s early, but no fix lined them up well enough, so they were left as "
     "they are.", None),
    # Moved parts that left lines at their edges say what moved and where lines are still off: from where to where, or
    # from where on when a stretch runs to the last line.
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": [1.0, 0.0, 0.0], "unfixed": None,
      "edges": [{"at": 846.0, "to": 870.5, "late": 1.0, "lines": 9}, {"at": 1001.5, "to": 1380.0, "late": -1.1, "lines": 3, "last": True}],
      "still": [], "moved": 59}, "The English subtitles (track 1) were out of sync in parts of the file. Moved 59 lines to their speech. 9 lines "
     "from 14:06 to 14:30 are still about 1.0 s late. 3 lines from 16:41 on are still about 1.1 s early.",
     "The English subtitles (track 1) were out of sync in parts of the file. --apply would move 59 lines to their speech. 9 lines from "
     "14:06 to 14:30 would still be about 1.0 s late. 3 lines from 16:41 on would still be about 1.1 s early."),
    # A stretch from the first line counts the lines before its first heard line too, so it runs "from the start".
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "moved": 0, "edges": [{"at": 40.0, "to": 400.0, "late": 1.0, "lines": 121, "first": True}],
      "still": []}, "The English subtitles (track 1) are out of sync in parts of the file. 121 lines from the start to 6:40 are about 1.0 s "
     "late. They were left as they are.", None),
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "moved": 3, "edges": [{"at": 40.0, "to": 1250.0, "late": 1.2, "lines": 400, "first": True,
                                                                                     "last": True}], "still": []},
     "The English subtitles (track 1) were out of sync in parts of the file. Moved 3 lines to their speech. 400 lines are still about 1.2 s late.",
     "The English subtitles (track 1) were out of sync in parts of the file. --apply would move 3 lines to their speech. 400 lines would still be "
     "about 1.2 s late."),
    # Places still off elsewhere: a few named, a row and a window under 20 s apart as one, more counted. Never "left as they are".
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": None, "unfixed": -1.1, "edges": [{"at": 131.0, "to": 160.0, "late": 1.0, "lines": 12}],
      "still": [[812.0, 1.1], [820.0, 1.1], [906.0, 1.1], [1500.0, -0.9]], "moved": 44},
     "The English subtitles (track 1) were out of sync in parts of the file. Moved 44 lines to their speech. 12 lines from 2:11 to 2:40 are still "
     "about 1.0 s late. Lines around 13:32 and 15:06 are still about 1.1 s late. Lines around 25:00 are still about 0.9 s early.",
     "The English subtitles (track 1) were out of sync in parts of the file. --apply would move 44 lines to their speech. 12 lines from 2:11 to 2:40 "
     "would still be about 1.0 s late. Lines around 13:32 and 15:06 would still be about 1.1 s late. Lines around 25:00 would still be about "
     "0.9 s early."),
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": [-1.1, 1.0], "unfixed": None, "edges": [],
      "still": [[300.0, 1.2], [400.0, 1.2], [500.0, 1.2], [600.0, 1.2]], "moved": 1},
     "The English subtitles (track 1) were out of sync in parts of the file. Moved 1 line to its speech. Lines in 4 places from 5:00 to "
     "10:00 are still about 1.2 s late.", "The English subtitles (track 1) were out of sync in parts of the file. --apply would move 1 line to "
     "its speech. Lines in 4 places from 5:00 to 10:00 would still be about 1.2 s late."),
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": None, "unfixed": 1.0, "edges": [], "still": [], "moved": 30, "unchecked": True},
     "The English subtitles (track 1) were out of sync in parts of the file. Moved 30 lines to their speech. The rest of the file could not be "
     "checked.", "The English subtitles (track 1) were out of sync in parts of the file. --apply would move 30 lines to their speech. The rest "
     "of the file could not be checked."),
    # A part within IN_SYNC of the speech reads "in sync", never "0.0 s".
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": [-1.0, 0.0, 0.04], "unfixed": None},
     "The English subtitles (track 1) are out of sync by different amounts in different parts of the file: 1.0 s early and in sync. One "
     "shift can't fix that, so they were left as they are.", None),
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": [-1.1, 0.0, 1.6], "unfixed": None},
     "The English subtitles (track 1) are out of sync by different amounts in different parts of the file: 1.1 s early, 1.6 s late and in "
     "sync. One shift can't fix that, so they were left as they are.", None),
    # A whole-track fix that left a stretch off says the fix, then where lines are still off.
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "moved": 0, "fix": {"rate": "1001/1000", "offset": -0.3}, "duration": 1380,
      "edges": [{"at": 380.0, "to": 395.0, "late": 0.9, "lines": 14}], "still": []},
     "The English subtitles (track 1) were about 0.3 s early at the start and about 1.1 s late by the end. Retimed them to match the speech. "
     "14 lines from 6:20 to 6:35 are still about 0.9 s late.",
     "The English subtitles (track 1) were about 0.3 s early at the start and about 1.1 s late by the end. --apply would retime them to match "
     "the speech. 14 lines from 6:20 to 6:35 would still be about 0.9 s late."),
    # Stretches heard off where nothing moved name where, and the lines were left as they are. One line is one line.
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "moved": 0, "edges": [{"at": 883.0, "to": 1060.0, "late": 1.1, "lines": 69}, {"at": 1200.2, "to": 1200.4, "late": -0.9, "lines": 1}],
      "still": [[300.0, -0.8]]},
     "The English subtitles (track 1) are out of sync in parts of the file. 69 lines from 14:43 to 17:40 are about 1.1 s late. 1 line at "
     "20:00 is about 0.9 s early. Lines around 5:00 are about 0.8 s early. They were left as they are.", None),
    # One stretch that holds every line is the whole subtitle off, never "in parts".
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "moved": 0, "edges": [{"at": 12.0, "to": 1300.0, "late": 7.0, "lines": 400, "first": True, "last": True}], "still": []},
     "The English subtitles (track 1) are about 7.0 s late. They were left as they are.", None),
    # Equal amounts are said once.
    ({"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": [-0.5, -0.5, 0.0, 1.0], "unfixed": None},
     "The English subtitles (track 1) are out of sync by different amounts in different parts of the file: 0.5 s early, 1.0 s late and in "
     "sync. One shift can't fix that, so they were left as they are.", None),
    # A slice in sync never reads "0.0 s", so the span runs up to its other end.
    ({"code": "off", "track": "s2", "ref": "s1", "why": "the cues are off", "offsets": [-0.04, -0.12, -0.08, -0.04, -0.09, -0.11, -1.04, -0.96, -0.96, -0.93],
      "unfixed": None}, "The Spanish subtitles (track 2) are out of sync compared with the English subtitles (track 1) by different amounts in "
     "different parts of the file, up to 1.0 s early. One shift can't fix that, so they were left as they are.", None),
    ({"code": "garbled_sidecar", "name": "F.pl.srt", "to": "F.pl.broken-encoding.srt.txt", "left": None},
     "The subtitles in F.pl.srt show garbled characters. --apply would rename the file to F.pl.broken-encoding.srt.txt.", None),
    ({"code": "cover", "tracks": ["v1"], "also": True},
     "The cover picture in video track 1 stays a video track too, so a player may show it in place of the video.", None),
    ({"code": "cover", "tracks": ["v2", "v4"], "also": True},
     "The cover pictures in video tracks 2 and 4 stay video tracks too, so a player may show one in place of the video.", None),
    # A SubRip track with bytes that are not UTF-8, see subtitles.garbled_tracks(): no repair is tried
    ({"code": "garbled", "tracks": ["s2"], "repair": False, "flags_off": True, "encoding": True, "result": "subtitle remux failed: mkvmerge exited 2",
      "names": ["F.spa.broken-encoding.srt.txt"], "block": {"code": "remux"}, "hardlinked": False},
     "The Spanish subtitles (track 2) show broken characters, because some of their bytes aren't valid text, but rewriting the file failed. "
     "The original file was not changed.",
     "The Spanish subtitles (track 2) show broken characters, because some of their bytes aren't valid text. --apply would take them out of "
     "the file and keep their text beside the video as F.spa.broken-encoding.srt.txt."),
    ({"code": "garbled", "tracks": ["s2"], "repair": False, "flags_off": True, "encoding": True, "result": "x", "names": ["F.spa.broken-encoding.srt.txt"],
      "block": {"code": "cap", "why": "over the 30 GB repack cap"}},
     "The Spanish subtitles (track 2) show broken characters, because some of their bytes aren't valid text, but rewriting the file failed. "
     "The original file was not changed.",
     "The Spanish subtitles (track 2) show broken characters, because some of their bytes aren't valid text. --apply would skip the remux, "
     "because the file is over the 30 GB repack cap. Raise REPACK_MAX_GB to remux it."),
    ({"code": "garbled", "tracks": ["s2"], "repair": False, "flags_off": True, "encoding": True, "kept_back": "keep_days"},
     "The Spanish subtitles (track 2) show broken characters, because some of their bytes aren't valid text. They're still in the file, "
     "because KEEP_ORIGINALS_DAYS is 0, and a removal needs a copy of the original.", None),
    ({"code": "garbled", "tracks": ["s2"], "repair": False, "flags_off": True, "encoding": True},
     "The Spanish subtitles (track 2) show broken characters, because some of their bytes aren't valid text, so they were left as they are.",
     None),
    # A removed track's text beside the video, and a track whose text does not read as its tag, see subtitles.tag_read()
    ({"code": "removed", "track": "s2", "why": "the words differ", "by": "run", "kept": "/k/F.mkv", "saved": "F.spa.mismatch.srt.txt"},
     "The Spanish subtitles (track 2) don't match what's said in the audio. Removed them and kept the original file at /k/F.mkv. Saved their "
     "text beside the file as F.spa.mismatch.srt.txt.", None),
    ({**STAYS, "kept_back": "text"},
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, because their text doesn't clearly "
     "read as English. Turned off their default and forced flags.",
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, because their text doesn't clearly "
     "read as English. --apply would turn their default and forced flags off."),
    ({**STAYS, "gone": True, "result": "would remux subtitles: remove track 3, its text to F.eng.mismatch.srt.txt", "block": {"code": "remux"},
      "hardlinked": False, "saved": "F.eng.mismatch.srt.txt"},
     "The English subtitles (track 1) don't match what's said in the audio. They're still in the file, because rewriting the file failed. "
     "Turned off their default and forced flags.",
     "The English subtitles (track 1) don't match what's said in the audio. --apply would remove them and save their text beside the file "
     "as F.eng.mismatch.srt.txt."),
    ({"code": "converted_track", "track": "s2", "why": "the words differ", "kept": "/k/F.mp4", "saved": "F.eng.mismatch.srt.txt"},
     "Subtitle track 2 of the original file doesn't match what's said in the audio, so the conversion to MKV left it out. The original file "
     "is kept at /k/F.mp4. Saved its text beside the file as F.eng.mismatch.srt.txt.", None),
    # A sidecar that does not match gets a name no player reads, see subtitles.side_rename()
    ({"code": "sidecar", "name": "F.es.srt", "why": "the words differ", "kept": None, "left": None, "to": "F.es.mismatch.srt.txt", "renamed": True},
     "The subtitles in F.es.srt don't match what's said in the audio. Renamed the file to F.es.mismatch.srt.txt.", None),
    ({"code": "sidecar", "name": "F.es.srt", "why": "the words differ", "kept": None, "left": None, "to": "F.es.mismatch.srt.txt", "renamed": False},
     "The subtitles in F.es.srt don't match what's said in the audio. --apply would rename the file to F.es.mismatch.srt.txt.", None),
    ({"code": "converted_sidecar", "name": "F.es.srt", "why": "the words differ", "kept": None, "left": None, "to": "F.es.mismatch.srt.txt", "renamed": True},
     "The subtitles in F.es.srt don't match what's said in the audio, so the conversion to MKV left them out. Renamed the file to "
     "F.es.mismatch.srt.txt.", None),
    # A forced sidecar that holds the whole dialogue loses the forced tag of its name, see subtitles.side_unforce()
    ({"code": "unforced", "name": "F.en.forced.srt", "renamed": True, "to": "F.en.srt"},
     "The subtitles in F.en.forced.srt hold the whole dialogue under a forced name, so players show them by themselves. Renamed the file to "
     "F.en.srt.", None),
    ({"code": "unforced", "name": "F.en.forced.srt", "renamed": False, "to": "F.en.forced.srt.txt", "taken": "F.en.srt"},
     "The subtitles in F.en.forced.srt hold the whole dialogue under a forced name, so players show them by themselves. --apply would rename "
     "the file to F.en.forced.srt.txt, because F.en.srt is taken.", None),
    # The plan of the reference did not take effect, so the reference is still off and the slices compare with the speech
    ({"code": "off", "track": "s2", "ref": "s1", "ref_off": True, "why": "the cues are off", "offsets": None, "unfixed": 4.9},
     "The Spanish subtitles (track 2) seem about 4.9 s late compared with the speech, but no fix lined them up well enough, so they were "
     "left as they are.", None),
    ({"code": "off", "track": "s2", "ref": "s1", "ref_off": True, "why": "the cues are off", "offsets": [-0.2, -0.3, -0.2, -0.2, -0.3, -0.2, -1.1,
      -1.0, -1.1, -1.1], "unfixed": None}, "The Spanish subtitles (track 2) are out of sync compared with the speech by different amounts in "
     "different parts of the file, between 0.2 s and 1.1 s early. One shift can't fix that, so they were left as they are.", None),
    # A remux that failed only on ffmpeg's line for an inverted chapter names it. Any other line keeps the plain words.
    ({"code": "not_retimed", "tracks": ["s1"], "block": {"code": "remux"},
      "result": f"subtitle remux failed: ffmpeg exited 0: {CHAPTER_LINE}"},
     "The English subtitles (track 1) need new times, but rewriting the file failed. A chapter in the file ends before it starts. The original "
     "file was not changed.",
     "The English subtitles (track 1) need new times. --apply would remux the file."),
    ({"code": "not_retimed", "tracks": ["s1"], "block": {"code": "remux"},
      "result": f"subtitle remux failed: ffmpeg exited 0: {CHAPTER_LINE}\n[matroska,webm @ 0x55d0c0a1b2c0] Read error"},
     "The English subtitles (track 1) need new times, but rewriting the file failed. The original file was not changed.",
     "The English subtitles (track 1) need new times. --apply would remux the file."),
    ({"code": "not_retimed", "tracks": ["s1"], "block": {"code": "remux"}, "result": f"subtitle remux failed: ffmpeg exited 1: {CHAPTER_LINE}"},
     "The English subtitles (track 1) need new times, but rewriting the file failed. The original file was not changed.",
     "The English subtitles (track 1) need new times. --apply would remux the file."),
    ({"code": "garbled", "tracks": ["s2"], "repair": True, "flags_off": True, "result": f"subtitle remux failed: ffmpeg exited 0: {CHAPTER_LINE}",
      "block": {"code": "remux"}, "hardlinked": False},
     "The Spanish subtitles (track 2) show garbled characters, but rewriting the file failed. A chapter in the file ends before it starts. The "
     "original file was not changed.",
     "The Spanish subtitles (track 2) show garbled characters. --apply would remux the file."),
]

def test_every_template_has_a_golden():
    assert {f["kind"] for f, *_ in FINDINGS} == set(h.FINDINGS)
    assert {a["code"] for a, *_ in ACTIONS} == set(h.ACTIONS)
    assert {b["code"] for b, _ in BLOCKS} == set(h.BLOCKS)
    assert {x["code"] for x, *_ in SUB_LINES} == set(h.SUB_LINES)


@pytest.mark.parametrize("f, title, color, text", FINDINGS)
def test_each_finding_has_its_title_color_and_text(f, title, color, text):
    assert h.title(f) == (title, color)
    assert h.texts(f, "done", LANGS)[0] == text


@pytest.mark.parametrize("error, why", [("VERIFY FAILED, flags did not change", "The edit ran, but it made only some of the changes."),
                                       ("mkvpropedit failed: x", "The program that changes the tracks stopped with an error.")])
def test_a_failed_edit_that_made_some_edits_words_its_cause(error, why):
    """A verify failure with some edits made keeps the error of 2.27.0, so its marker keeps its reason, and "some" of
    the finding words its cause. A failed mkvpropedit names its own cause."""
    f = {"kind": "edit", "error": error, "unread": None, "on": [], "changed": True, "some": True,
         "planned": [["track:=4", 0, 1, "flag-forced"]], "tracks": [EDIT_S1]}
    assert h.texts(f, "done", LANGS)[0] == f"Couldn't turn the forced flag off for the English subtitles (track 1). {why}"
    assert h.reason(f, {}) == h.reason(dict(f, some=False), {})


@pytest.mark.parametrize("a, end, text", ACTIONS)
def test_each_action_has_its_title_and_text(a, end, text):
    f = {"kind": "audio", "certain": SILENT, "action": a}
    assert h.title(f) == ("Broken audio" + end, "amber" if a["code"] in ("unconfirmed", "disagreed", "unsure", "once") else "red")
    assert h.texts(f, "done") == ("The audio is silent at all 3 places checked.", text)
    assert h.texts(f, "planned") == h.texts(f, "done")   # a re-grab runs only in an apply, so its words have one tense


@pytest.mark.parametrize("b, text", BLOCKS)
def test_each_dry_run_block_says_what_apply_would_do(b, text):
    assert h.block(b) == text


@pytest.mark.parametrize("x, done, planned", SUB_LINES)
def test_each_subtitle_sentence_in_each_tense(x, done, planned):
    assert h.unmarked(h.sub_line(x, "done", LANGS)) == done
    assert h.unmarked(h.sub_line(x, "planned", LANGS)) == (planned or done)


def test_the_first_name_after_the_time_limit_keeps_the_limit(monkeypatch):
    """The first name of a process reads mkvmerge's list with a bound of its own. A read after the job's time limit
    ran out still names the language, and the limit still stops the job at its next check."""
    monkeypatch.setattr(h, "LANGS", [])
    deadline = h.arr_meta.DEADLINE
    deadline.start(0.001)
    time.sleep(0.01)
    try:
        assert h.texts({"kind": "language", "want": "English", "has": ["fij"]}, "done", {})[0] == "The audio is Fijian, but it should be English."
        with pytest.raises(h.arr_meta.OutOfTime):
            deadline.check()
    finally:
        deadline.stop()


def test_a_language_has_its_english_name():
    """A code in ALIAS takes the name of its set. Any other code takes its name from the list of the mkvmerge on PATH,
    and a 639-1 code reads as its 639-2 code. A code with no name there stays as it is: mis, zxx, a local-use code and
    an unknown code."""
    assert [h.arr_decide.lang_name(c) for c in ("fre", "gle", "zho", "cmn", "fil", "nld", "per", "und", None, "xyz")] == \
        ["French", "Irish", "Chinese", "Chinese", "Tagalog", "Dutch", "Persian", "untagged", "untagged", "xyz"]
    assert [h.arr_decide.lang_name(c) for c in ("fij", "fj", "mya", "zsm", "haw", "el", "swa", "mis", "zxx", "qaa")] == \
        ["Fijian", "Fijian", "Burmese", "Standard Malay", "Hawaiian", "Greek", "Swahili", "mis", "zxx", "qaa"]   # from mkvmerge 102
    tags = [("fij", None), ("eng", "fj-FJ"), ("por", "pt-BR"), ("chi", "zh-Hant"), ("ger", "fr"), ("fij", "sm"), ("und", "haw")]
    assert [h.arr_decide.lang_name(h.arr_decide.track_tag({"language": a, "language_ietf": b})) for a, b in tags] == \
        ["Fijian", "Fijian", "Portuguese", "Chinese", "French", "Samoan", "Hawaiian"]   # a region or a script names no more
    rec = dict(decision(), tracks=[{"i": "s2", "lang": "ara"}, {"i": "s4", "lang": "fij"}], subremux={"done": True, "fixed": ["s4"]},
               subtime={"s4": {"verdict": "match", "timing": {"fix": {"rate": "1/1", "offset": 1.4}, "why": "x"}}})
    assert h.unmarked(h.retime_change(rec, {"moved": set()})[1]).startswith("The Fijian subtitles (track 4) were about 1.4 s late.")
    assert h.arr_decide.lang_names(["eng", "jpn", "jap"], "or") == "English or Japanese" and h.late_by([2.54, -1.25]) == "2.5 s late and 1.2 s early"
    assert h.late_by([0.52, 0.48, 1.0]) == "0.5 s and 1.0 s late" and h.late_by([-0.5, 0.5, -0.5]) == "0.5 s early and 0.5 s late"


def test_a_template_that_fails_costs_only_its_text():
    """A finding that lacks a fact gives a line that says so, and the decision line and the other alerts still go out."""
    assert h.texts({"kind": "language"}, "done") == ("no text: KeyError: 'has'", None)
    assert h.alert_line({"kind": "language"}, "done") == "language: no text: KeyError: 'has'"


def decision(**kw):
    return dict(dict(id="65ab6056ca69", app="radarr", source="hook", apply=True, label="Film A (1979)", path="/m/Film A (1979)/Film A.mkv",
                     outcome="edited", result="edited", reasons=["kids_dub"], edits=[["track:=2", 0, 1]], tmdb="found",
                     findings=[{"kind": "language", "want": "English", "has": ["por"]},
                               {"kind": "audio", "certain": SILENT, "action": {"code": "capped", "cap": 10}}],
                     alert_kinds=["language", "audio"], **{"class": "English original: audio switched"}), **kw)


def test_the_log_target_is_the_decision_line(monkeypatch):
    monkeypatch.setattr(h, "VERSION", "0123456789ab")
    rec = h.render(dict(decision(), took=1.5), "log")
    assert {k: rec[k] for k in ("schema", "version", "host", "outcome", "took")} == {"schema": h.SCHEMA, "version": "0123456789ab",
                                                                                      "host": h.HOST, "outcome": "edited", "took": 1.5}
    assert rec["alerts"] == ["language: The audio is Portuguese, but it should be English.",
                             "audio: The audio is silent at all 3 places checked. The limit of 10 re-grabs a day was reached, so the file was kept."]
    assert h.render({"app": "radarr", "result": "x"}, "log")["outcome"] == "other" and "alerts" not in h.render({}, "log")
    assert h.render(dict(decision(), findings=[]), "log")["alerts"] == []


def test_the_logfmt_target_keeps_every_key():
    """Loki reads these keys with the syslog tag NAME, so they stay."""
    assert h.render(decision(), "logfmt") == ('arr=radarr source=hook outcome=edited class="English original: audio switched" edits=1 reasons=kids_dub '
                                             'alerts=language,audio tmdb=found label="Film A (1979)" id=65ab6056ca69 job=""')
    assert h.render({}, "logfmt") == 'arr="" source="" outcome=other class="" edits=0 reasons="" alerts="" tmdb=not_asked label="" id="" job=""'


def test_a_job_error_names_its_error_and_its_job_in_the_logfmt_line():
    """hd 2026-10-01: a store failure before the job read its file logged an error line with no app, label or path. The
    syslog line keeps its keys in their order, takes the job file as the label, and ends with the error."""
    rec = {"source": "hook", "job": "1790904088348071068-813305.json", "outcome": "error", "result": "error: OperationalError: disk I/O error"}
    assert h.render(rec, "logfmt") == ('arr="" source=hook outcome=error class="" edits=0 reasons="" alerts="" tmdb=not_asked '
                                       'label=1790904088348071068-813305.json id="" job=1790904088348071068-813305.json error="error: OperationalError: disk I/O error"')
    rec = dict(rec, path="/tv/Show/Season 1/Show - s01e01.mkv", result="error: " + "x" * 300)
    assert h.render(rec, "logfmt").endswith(f'label="Show - s01e01.mkv" id="" job=1790904088348071068-813305.json error="error: {"x" * 143}"')
    assert "error=" not in h.render(decision(), "logfmt")


def test_a_deep_analysis_line_names_the_job_of_its_import():
    """from= follows the old keys, before error, so a reader can match the line to the import that queued it."""
    rec = {"source": "deep_analysis", "job": "deep-analysis-0123456789abcdef.json", "from": "1790904088348071068-813305.json", "outcome": "error",
           "result": "error: OSError: x"}
    assert h.render(rec, "logfmt").endswith(' job=deep-analysis-0123456789abcdef.json from=1790904088348071068-813305.json error="error: OSError: x"')
    assert " from=" not in h.render(decision(), "logfmt")


def test_an_import_holds_only_the_subtitle_alerts_that_would_post(sent):
    """The deep analysis follows, so the import keeps each subtitle alert that would post in held, for that analysis.
    A subtitle fix that logs only stays log only, and every other alert posts at once."""
    late = {"kind": "subtiming", "lines": [{"code": "off", "track": "s1", "ref": None, "why": "x", "unfixed": 2.4}]}
    gone = {"kind": "submatch", "lines": [{"code": "removed", "track": "s3", "why": "x", "kept": "/k/F.mkv"}]}
    rec, held = decision(findings=[late, gone, DOUBT]), []
    assert h.alert_findings(rec, 7, held) == [h.HOLD_RESULT, "log only", "sent"] and [e["title"] for e in sent] == ["Audio may be broken"]
    assert [(x["kind"], x["size"], x["embed"]["title"]) for x in held] == [("subtiming", 7, "Subtitles out of sync")]
    assert h.alert_findings(rec, 7) == ["sent", "log only", "sent"]   # no deep analysis follows


def test_a_held_alert_counts_as_judged_only_when_each_subtitle_it_names_got_a_verdict():
    """A failed hearing says unknown, and a weak fit judges nothing. The speech layout judges a track no reference fits."""
    rec = {"subcheck": {"s1": {"verdict": "match"}, "s2": {"verdict": "unknown"}},
           "subtime": {"s3": {"verdict": "unknown", "layout": {"verdict": "fit"}}, "s4": {"verdict": "weak"}}}
    assert [h.judged(rec, k) for k in (["s1"], ["s1", "s2"], ["s3"], ["s4"], ["s5"], [])] == [True, False, True, False, False, False]
    rec = {"subremux": {"done": True, "timed": ["s1"], "removed": ["s3"], "stripped": {"s4": "F.nl.broken-encoding.srt.txt"}},
           "sidecars": [{"name": "F.en.srt", "action": "retime", "result": "retimed"}, {"name": "F.fr.srt", "result": "left"},
                        {"name": "F.de.srt", "result": "renamed"}, {"name": "F.es.srt", "action": "lengthen", "result": "retimed"},
                        {"name": "F.it.srt", "action": "move", "result": "moved"}]}
    assert h.remuxed(rec) == {"s1", "s3", "s4", "F.en.srt", "F.de.srt", "F.it.srt"}   # longer ends fix no timing
    assert h.remuxed({"subremux": {"done": False, "timed": ["s1"], "stripped": {"s4": "F.nl.broken-encoding.srt.txt"}}}) == set()


HELD_TIMES = {"kind": "subtiming", "size": 7, "embed": {"title": "Subtitles out of sync", "description": "x"}, "keys": ["s2", "s3", "s4"],
              "spans": {"s2": [[0.0, 600.0]], "s3": [[0.0, 600.0]], "s4": [[0.0, 600.0]]}}
JUDGED_OFF = {"subtime": {"s4": {"verdict": "fit"}}, "subjudge": {"s4": {"state": "off"}}}   # still off, and the run's own alert says so
STRIPPED = {"done": True, "fixed": ["s3"], "stripped": {"s2": "Film A.nl.broken-encoding.srt.txt"}}


@pytest.mark.parametrize("outcome, remux, more, held", [
    ("subtitles_remuxed", STRIPPED, JUDGED_OFF, "checked again"),   # 2026-10-27: s2 garbled and taken out, s3 retimed, s4 judged
    ("subtitles_remuxed", dict(STRIPPED, fixed=["s3", "s4"]), {}, "checked again"),   # a retime settles a track no verdict judged
    ("error", STRIPPED, {}, "sent"),   # s4 was neither changed nor judged before the error
    ("error", dict(STRIPPED, fixed=["s3", "s4"]), {}, "fixed before the error"),
    ("subtitles_remuxed", dict(STRIPPED, done=False), JUDGED_OFF, "sent"),   # the remux failed, so s2 and s3 stay as they were
    ("subtitles_remuxed", STRIPPED, {"subtime": {"s4": {"verdict": "fit"}}, "subjudge": {"s4": {"state": "unknown"}}}, "sent"),
])
def test_a_held_timing_alert_counts_each_track_the_run_retimed_or_took_out_as_settled(sent, outcome, remux, more, held):
    """A tester's deep analysis took out a garbled track, retimed three tracks whose remux had failed at the import, and
    judged one still off. The garbled track had no timing outcome, so the held alert posted "rewriting the file failed",
    which was false by then. A track the remux took out or retimed is settled for any outcome. A track that nothing
    settled keeps the held alert, as after an error before its change or a whole-file timing that judged nothing."""
    job = {"app": "radarr", "path": "/m/Film A (1979)/Film A.mkv", "held": [HELD_TIMES]}
    assert h.held_after(job, {"outcome": outcome, "subremux": remux, **more}) == [held]
    assert [e["title"] for e in sent] == (["Subtitles out of sync"] if held == "sent" else [])


def test_a_held_alert_that_names_no_subtitle_posts(sent):
    """A held alert with no keys names nothing a run could settle, so it posts, as before."""
    job = {"app": "radarr", "path": "/m/Film A (1979)/Film A.mkv", "held": [dict(HELD_TIMES, keys=[], spans={})]}
    assert h.held_after(job, {"outcome": "subtitles_remuxed", "subremux": STRIPPED}) == ["sent"] and len(sent) == 1


def test_a_held_alert_counts_a_sidecar_renamed_as_garbled_as_settled(sent):
    """The sidecar step renamed a garbled sidecar to a name no player reads, and its own notice posts. No word check judged
    it, and the held wrong-subtitles alert goes unposted."""
    held = {"kind": "submatch", "size": 7, "embed": {"title": "Wrong subtitles", "description": "x"}, "keys": ["Film A.nl.srt"]}
    job, side = {"app": "radarr", "path": "/m/Film A (1979)/Film A.mkv", "held": [held]}, {"name": "Film A.nl.srt", "action": "rename"}
    assert h.held_after(job, {"outcome": "no_change", "sidecars": [dict(side, result="renamed")]}) == ["checked again"] and sent == []
    assert h.held_after(job, {"outcome": "no_change", "sidecars": [dict(side, result="left")]}) == ["sent"] and len(sent) == 1


def test_a_conversion_a_held_alert_names_posts_once(sent, settings):
    """A sidecar that did not match the audio at the conversion to MKV stayed beside the file, and its held alert names
    the conversion. So the import posts no conversion change. When the deep analysis checks the sidecar again, the
    conversion posts as a change. When nothing checks it, the held alert posts and names the conversion itself."""
    settings(notification_posts=h.post_names("all"))
    side = {"kind": "submatch", "lines": [{"code": "converted_sidecar", "name": "Film A.en.srt", "why": "x", "kept": None,
                                          "left": "the folder is read-only"}]}
    rec, held = decision(outcome="no_change", result="no change", edits=[], findings=[side], container="MP4/QuickTime",
                         repack={"new_size": 9, "kept": "/k/Film A.mp4"}), []
    assert h.alert_findings(rec, 7, held) == [h.HOLD_RESULT] and sent == [] and rec["change_result"] == []
    job = {"app": "radarr", "path": rec["path"], "held": held}
    assert h.held_after(job, {"alert_kinds": [], "subcheck": {"Film A.en.srt": {"verdict": "match"}}}) == ["checked again, change sent"]
    assert [e["title"] for e in sent] == ["Converted to MKV"]
    sent.clear()
    assert h.held_after(job, {"outcome": "error"}) == ["sent"] and [e["title"] for e in sent] == ["Wrong subtitles"]
    assert "MKV" in sent[0]["description"] or "convert" in sent[0]["description"].lower(), sent[0]["description"]


def test_held_keys_name_each_track_by_its_place_after_the_import_remux():
    """The import removed track 1, so the track that was 2 is track 1 when the deep analysis reads the file."""
    rec = decision(subremux={"done": True, "removed": ["s1"], "tracks_before": [{"i": "s1", "lang": "fre"}, {"i": "s2", "lang": "eng"}]})
    f = {"kind": "submatch", "lines": [{"code": "removed", "track": "s1", "why": "x", "kept": "/k/F.mkv"}, dict(STAYS, track="s2")]}
    assert h.named(rec, f) == ["s1"]


MIXED = {"kind": "submatch", "lines": [{"code": "removed", "track": "s1", "why": "x", "by": "hook", "kept": "/k/Film A.mkv"},
                                       {"code": "sidecar", "name": "Film A.en.srt", "why": "x", "kept": None, "left": "the folder is read-only"}]}


@pytest.mark.parametrize("posts", ["issues", "all"])
def test_a_held_alert_that_goes_unposted_still_posts_the_fix_of_the_import_in_all_mode(sent, settings, posts):
    """The import removed a track and left a sidecar that does not match. Their one alert waits for the deep analysis,
    which checks again and posts in its place. all mode still posts the removal, as the change the import made. issues
    mode posts nothing. When nothing checks again, the whole alert posts, and it names the removal itself."""
    settings(notification_posts=h.post_names(posts))
    rec, held = decision(outcome="no_change", result="no change", edits=[], findings=[MIXED], subremux={
        "done": True, "removed": ["s1"], "kept": "/k/Film A.mkv", "tracks_before": [{"i": "s1", "lang": "fre"}]}), []
    assert h.alert_findings(rec, 7, held) == [h.HOLD_RESULT] and sent == []
    job = {"app": "radarr", "path": rec["path"], "held": held}
    assert held[0]["keys"] == ["Film A.en.srt"]   # the removed track is settled, so only the sidecar waits for a verdict
    checked = {"alert_kinds": [], "outcome": "no_change", "subcheck": {"Film A.en.srt": {"verdict": "match"}}}
    assert h.held_after(job, checked) == ["checked again" + (", change sent" if posts == "all" else "")]
    assert described(sent) == ([("Wrong subtitles", "The **French subtitles (track 1 of the original file)** don't match what's said in the audio. "
                                                     "Removed them and kept the original file at /k/Film A.mkv.")] if posts == "all" else []), described(sent)
    sent.clear()
    assert h.held_after(job, {"outcome": "file_replaced"}) == ["dropped with the file" + (", change sent" if posts == "all" else "")]
    assert len(sent) == (posts == "all"), described(sent)
    sent.clear()
    assert h.held_after(job, {"outcome": "error"}) == ["sent"] and len(sent) == 1 and "Removed them" in sent[0]["description"], described(sent)


def test_the_embed_target_is_one_embed_per_finding():
    language, audio = h.render(decision(), "embed")
    assert {k: v for k, v in language.items() if k != "timestamp"} == {
        "title": "Wrong audio language", "description": "The audio is **Portuguese**, but it should be English.", "color": h.COLORS["amber"],
        "fields": [IMPORT, {"name": "Film A (1979)", "value": "Film A.mkv", "inline": False}], "footer": {"text": "arr-media-guard on host1"}}
    assert (audio["title"], audio["color"], audio["description"]) == (
        "Broken audio", h.COLORS["red"], "The audio is silent at all 3 places checked.\nThe limit of 10 re-grabs a day was reached, so the file was "
                                         "kept.")


# The goldens whose alert goes to the decision log only, by their place in FINDINGS, ACTIONS and SUB_LINES: a problem the
# program fixed. That is an old file of a manual import put back that the app picked up, a removed subtitle, a moved
# sidecar, a track a conversion left out. Every other golden posts, a re-grab, a doubt and a failed restore too.
LOG_ONLY = {"findings": {27}, "actions": {9, 21}, "sub_lines": {0, 7, 10, 23, 24, 26, 62, 65, 66, 68, 69}}
SUB_MATCH = ("removed", "stays", "sidecar", "converted_sidecar", "converted_track", "garbled", "repaired", "garbled_sidecar", "unforced")   # the sentences of a submatch finding


def every_alert():
    """(group, place, finding) of each golden: each finding, broken audio with each action, each subtitle sentence alone."""
    return ([("findings", i, f) for i, (f, *_) in enumerate(FINDINGS)]
            + [("actions", i, {"kind": "audio", "certain": SILENT, "action": a}) for i, (a, *_) in enumerate(ACTIONS)]
            + [("sub_lines", i, {"kind": "submatch" if x["code"] in SUB_MATCH else "subtiming", "lines": [x]}) for i, (x, *_) in enumerate(SUB_LINES)])


def post_all(monkeypatch):
    """alert_findings() of each golden in a record of its own, with each post faked. A re-grab decides for the other
    findings of its record, so each golden needs its own. Returns (what each finding gave, the titles posted)."""
    sent = []
    monkeypatch.setattr(h, "post", lambda app, name, emb: sent.append(emb["title"]) or "sent")
    monkeypatch.setattr(h.store, "add", lambda *a: True)   # no marker from an earlier post
    tracks = [{"i": k, "lang": v} for k, v in LANGS.items()]
    return [h.alert_findings(dict(decision(), tracks=tracks, findings=[f]), 1)[0] for *_, f in every_alert()], sent


def test_a_fixed_problem_logs_only_and_every_other_alert_posts(monkeypatch):
    """The shared gate, report.posts(), decides for every alert kind, action and subtitle sentence. The decision line keeps
    every finding, and its alert_result says "log only" for each one that did not post."""
    got, sent = post_all(monkeypatch)
    want = ["log only" if i in LOG_ONLY[g] else "sent" for g, i, _ in every_alert()]
    assert got == want, [(g, i, h.title(f)[0], r) for (g, i, f), r, w in zip(every_alert(), got, want) if r != w]
    assert sent == [h.title(f)[0] for (g, i, f), r in zip(every_alert(), got) if r == "sent"]


def test_the_shared_gate_is_the_only_gate(monkeypatch):
    """Mutation check: with report.posts() open every alert posts, and with it shut none does. So no other check in the
    shared path holds an alert back or lets one through."""
    monkeypatch.setattr(h, "posts", lambda f, rec=None: True)
    got, sent = post_all(monkeypatch)
    assert got == ["sent"] * len(every_alert()) and len(sent) == len(got)
    monkeypatch.setattr(h, "posts", lambda f, rec=None: False)
    got, sent = post_all(monkeypatch)
    assert got == ["log only"] * len(every_alert()) and sent == []


LENGTH = {"kind": "duration", "why": "The file says it runs 26:01, but the video and audio stop at 23:52. The runtime check was skipped."}
REGRABBED = {"code": "regrabbed", "name": "Sonarr", "kind": "video", "n": 1}
DOUBT = {"kind": "audio", "doubts": ["the audio fails to play at 1 of 3 places checked"]}
LANGUAGE, RUNTIME, EPISODE, CONTENT = (FINDINGS[i][0] for i in (0, 2, 4, 7))


# A run that made every kind of change: a conversion, a file repair, a subtitle remux that retimed two tracks and
# removed the first, and a track edit. Made-up facts, as process.py records them. The remux took out s1, so the posts
# name s2 as track 1 and s3 as track 2, the places of the file after the run.
CHANGED = dict(
    outcome="edited", result="edited", container="MP4/QuickTime",
    repack={"new_size": 9, "kept": "/k/Film A.mp4"}, header_repair={"code": "tail_removed", "removed": {}},
    subremux={"done": True, "fixed": ["s2"], "timed": ["s3"], "ended": ["s2"], "removed": ["s1"], "kept": "/k/Film A.mkv",
              "tracks_before": [{"i": "s1", "lang": "fre"}, {"i": "s2", "lang": "eng"}, {"i": "s3", "lang": "spa"}]},
    subcheck={"s2": {"verdict": "match", "timing": {"fix": {"offset": 2.5, "rate": "1/1"}}}},
    whole={"s3": {"moves": {i: {"why": "curve"} for i in range(15)}}}, flash={"s2": {"lengthened": 40, "cues": 300, "median": 0.5}},
    edits=[["track:=1", 1, 0], ["track:=2", 0, 1], ["track:=3", 1, 0], ["track:=5", 0, 1, "flag-forced"], ["track:=1", "jpn", "und", "language"]],
    after=[{"sel": "track:=1", "pos": "a1", "lang": "jpn", "default": True}, {"sel": "track:=2", "pos": "a2", "lang": "eng", "default": False},
           {"sel": "track:=3", "pos": "s1", "lang": "eng", "default": True}, {"sel": "track:=5", "pos": "s2", "lang": "spa", "default": False}],
    findings=[{"kind": "submatch", "lines": [{"code": "removed", "track": "s1", "why": "x", "kept": "/k/Film A.mkv"}]}])
CHANGE_POSTS = [  # (title, color, description) of each post of CHANGED with NOTIFICATION_POSTS all
    ("Wrong subtitles", "amber", "The **French subtitles (track 1 of the original file)** don't match what's said in the audio. Removed them and "
     "kept the original file at /k/Film A.mkv."),
    ("Converted to MKV", "green", "Converted the MP4/QuickTime file to MKV.\nIts video and audio stayed the same.\nThe original file is kept "
     "at /k/Film A.mp4."),
    ("File repaired", "green", "Removed extra data from the end of the file. Its video, audio and subtitles stayed the same."),
    ("Subtitles retimed", "green", "The **English subtitles (track 1)** were **about 2.5 s late**.\nRetimed them to match the speech.\nThe "
     "**English subtitles (track 1)** flashed by too fast to read.\nMade 40 of their lines stay on screen longer.\nMoved **15 lines** of the "
     "**Spanish subtitles (track 2)** to their speech.\nThe original file is kept at /k/Film A.mkv."),
    ("Default tracks, forced flag and language tag changed", "green", "Turned the default flag on for the **Japanese audio (track 1)** and "
     "the **English subtitles (track 1)**, and off for the **English audio (track 2)**.\nTurned the forced flag off for the **Spanish "
     "subtitles (track 2)**.\nTagged the **audio (track 1)** as **Japanese**.")]
REGRAB = dict(CONTENT, action={"code": "regrabbed", "name": "Radarr", "kind": "content", "n": 1})


def changed(**kw):
    """alert_findings() of the record CHANGED with kw, and the record."""
    rec = decision(**dict(CHANGED, **kw))
    return h.alert_findings(rec, 1), rec


def described(sent):
    return [(e["title"], e["description"]) for e in sent]


@pytest.fixture
def sent(monkeypatch):
    """The embeds that post() would send. No marker of an earlier post stops one."""
    out = []
    monkeypatch.setattr(h, "post", lambda app, name, emb: out.append(emb) or "sent")
    monkeypatch.setattr(h.store, "add", lambda *a: True)
    return out


def test_notification_posts_issues_posts_nothing_for_a_change(sent):
    """The default, issues: a run that changed its file in every way and fixed its problems posts nothing."""
    assert h.CFG.notification_posts == h.post_names("issues")
    got, rec = changed()
    assert got == ["log only"] and sent == [] and "change_result" not in rec


def test_notification_posts_all_posts_one_per_change_and_nothing_for_no_change(sent, settings):
    """all: one post for each change, in the words of the issue posts. A fix that the issue gate logs only keeps its
    alert. A change no finding words posts in green. Every post names a track by its place in the file after the run.
    A clean check, a dry run and an issue alone post no change."""
    settings(notification_posts=h.post_names("all"))
    got, rec = changed()
    assert got == ["log only"] and rec["change_result"] == ["sent"] * len(CHANGE_POSTS)
    assert [(e["title"], e["color"], e["description"]) for e in sent] == [(t, h.COLORS[c], d) for t, c, d in CHANGE_POSTS]
    assert all(e["fields"] == [{"name": "Film A (1979)", "value": "Film A.mkv", "inline": False}] for e in sent)
    assert h.render(decision(**CHANGED), "log")["alerts"][0].startswith("submatch: The French subtitles (track 1) don't match")   # the log keeps the places the check saw
    sent.clear()
    clean = decision(outcome="no_change", result="no change", edits=[], findings=[DOUBT])
    assert h.alert_findings(clean, 1) == ["sent"] and clean["change_result"] == [] and [e["title"] for e in sent] == ["Audio may be broken"]
    sent.clear()
    dry = decision(**dict(CHANGED, apply=False, outcome="dry_run", result="dry run", repack={}, header_repair={"code": "would_repair_header"},
                          subremux=dict(CHANGED["subremux"], done=False, removed=[]), findings=[]))
    assert h.alert_findings(dry, 1) == [] and dry["change_result"] == [] and sent == []


def test_the_unreadable_subtitles_notice_names_each_track_and_its_file(sent, settings):
    """One notice for a conversion that took out broken tracks: each track by its number in the original file, as a
    player names it, with the file that holds its bytes, and the kept original. With NOTIFICATION_POSTS all it is the only
    post of the conversion."""
    settings(notification_posts=h.post_names("all"))
    side = lambda n: {"lang": "per", "sidecar": f"/m/Film A (1979).per.{n}.broken-encoding.srt.txt", "role": "forced" if n == 4 else "full", "name": "",
                      "sdh": False, "forced": n == 4}
    f = {"kind": "unreadable", "container": "MP4/QuickTime", "kept": "/k/Film A.mp4", "tracks": {"s4": side(4), "s2": side(2)}}
    got, rec = changed(findings=[f], header_repair={}, subremux={}, edits=[], whole={}, flash={}, subcheck={})
    assert got == ["sent"] and described(sent) == [("Unreadable subtitles", "Converted the MP4/QuickTime file to MKV.\n\n- The **Persian subtitles (track 2 "
        "of the original file)** can't be read as text, so they were removed and saved beside the file as **Film A (1979).per.2.broken-encoding.srt.txt**.\n"
        "- The **Persian forced subtitles (track 4 of the original file)** can't be read as text, so they were removed and saved beside the file as "
        "**Film A (1979).per.4.broken-encoding.srt.txt**.\n\nThe original file is kept at /k/Film A.mp4.")], described(sent)
    assert h.render(rec, "log")["alerts"] == ["unreadable: " + h.unmarked(h.texts(f, "done")[0])]


@pytest.fixture
def wired(monkeypatch, settings, tmp_path):
    """The titles that reach Discord through the real gate of logs.post(), and a call that reads the alert markers of a
    store of the test's own."""
    out = []
    settings(discord_webhook=HOOK, state_dir=str(tmp_path))
    monkeypatch.setattr(h, "QUIET_UNTIL", 0.0)
    monkeypatch.setattr(h, "http", lambda url, method="GET", body=None, headers=None, timeout=15: out.extend(e["title"] for e in body["embeds"]))
    return out, lambda: h.store.items("alert")


def test_a_list_of_names_posts_only_those_and_drops_the_left_out_sentences(wired, settings):
    """The tester's case: everything but the default and Original language flag sentences. The Tracks changed post that
    also holds a forced flag edit and a language tag edit keeps those two sentences, and its title names only them. A
    change whose name is left out is never built, so change_result has no entry for it."""
    sent, _ = wired
    edits = CHANGED["edits"] + [["track:=1", 1, None, "flag-original"]]
    settings(notification_posts=h.post_names("all") - {"default", "original"})
    got, rec = changed(edits=edits)
    assert got == ["log only"] and rec["change_result"] == ["sent"] * 5
    assert sent == [t for t, c, d in CHANGE_POSTS[:-1]] + ["Forced flag and language tag changed"]
    tracks = [e for e in h.render(rec, "changes") if e[1]["title"].endswith("changed")]
    assert [(n, e["description"]) for n, e in tracks] == [(("default", "forced", "original", "commentary", "tag"),
        "Turned the forced flag off for the **Spanish subtitles (track 2)**. Tagged the **audio (track 1)** as **Japanese**.")]
    sent.clear()
    settings(notification_posts=h.post_names("issues, retime, subremoved"))
    got, rec = changed(edits=edits)
    assert got == ["log only"] and rec["change_result"] == ["sent"] * 2 and sent == ["Wrong subtitles", "Subtitles retimed"]
    sent.clear()
    settings(notification_posts=h.post_names("issues, original"))
    got, rec = changed(edits=edits)
    assert rec["change_result"] == ["sent"] and sent == ["Original language flag changed"]
    sent.clear()
    settings(notification_posts=h.post_names("issues, default"))
    got, rec = changed(edits=[e for e in edits if h.decide.prop(e) == "flag-original"])
    assert rec["change_result"] == [] and sent == []   # no sentence left, so no post


def test_a_left_out_re_grab_posts_nothing_and_its_result_says_why(wired, settings):
    """A re-grab has its own name, regrab, and any post can be left out. The decision line's alert_result says why it
    did not post. A finding kind that is listed still posts, and a re-grab never rides on its kind."""
    sent, marks = wired
    settings(notification_posts=h.post_names("all") - {"regrab"})
    got, rec = changed(outcome="wrong_content", result="wrong content: x", edit_result="edited", findings=[REGRAB, LANGUAGE, *CHANGED["findings"]])
    assert got == ["left out by NOTIFICATION_POSTS", "log only", "log only"] and sent == [] and rec["change_result"] == [] and not marks()
    settings(notification_posts=h.post_names("regrab"))
    assert changed(findings=[REGRAB])[0] == ["sent"] and sent == ["Wrong content, re-grabbed"]
    assert [h.post("radarr", n, {"title": n}) for n in ("audit", ("default", "forced"))] == ["left out by NOTIFICATION_POSTS"] * 2 and len(sent) == 1
    assert changed(findings=[dict(REGRAB, action={"code": "would_regrab", "kind": "content"}), RUNTIME])[0] == ["left out by NOTIFICATION_POSTS"] * 2


@pytest.mark.parametrize("action, title", [({"code": "deleted"}, "Wrong content"), (dict(NOTHING_BACK, code="restored"), "Wrong content")])
def test_every_alert_whose_action_deleted_the_file_is_a_regrab(wired, settings, action, title):
    """Owner 2026-11-08: regrab covers every alert whose action deleted the file. That is also an item that is not
    monitored, so no search started, and a manual import whose old file did not come back. A manual import whose old
    file came back is the fix restored, which only all holds."""
    sent, _ = wired
    f, off = dict(REGRAB, action=action), "left out by NOTIFICATION_POSTS"
    for names, want in ((h.post_names("all") - {"regrab"}, off), (h.post_names("content"), off), (h.post_names("regrab"), "sent")):
        settings(notification_posts=names)
        assert changed(findings=[f])[0] == [want]
    assert h.post_name(f) == "regrab" and sent == [title]
    came = dict(REGRAB, action=dict(RESTORED, code="restored"))
    settings(notification_posts=h.post_names("regrab, convert"))   # a change name, so the change posts are built
    got, rec = changed(findings=[came])
    assert got == ["log only"] and len(sent) == 1 and rec["change_result"] == []   # restored is not listed
    settings(notification_posts=h.post_names("restored"))
    got, rec = changed(findings=[came])
    assert got == ["log only"] and rec["change_result"] == ["sent"] and sent[1:] == ["Wrong content, old file restored"]


def test_a_left_out_alert_writes_no_marker_so_the_next_one_posts_once_listed(wired, settings, monkeypatch):
    """logs.alert() checks the name before it claims the marker of the file, kind and size. A user who adds the name
    later sees the next alert of that file, and then once only."""
    sent, marks = wired
    settings(notification_posts=h.post_names("audio, scan"))
    with monkeypatch.context() as m:
        m.setattr(h.store, "add", lambda ns, key, value=None: pytest.fail("a left-out alert claimed a marker"))
        assert h.alert("radarr", "language", "language", "/m/Film A.mkv", 7, {"title": "Wrong audio language"}) == "left out by NOTIFICATION_POSTS"
    assert not marks() and sent == []
    settings(notification_posts=h.post_names("issues"))
    assert [h.alert("radarr", "language", "language", "/m/Film A.mkv", 7, {"title": "Wrong audio language"}) for _ in "ab"] == ["sent", "already sent"]
    assert len(marks()) == 1 and sent == ["Wrong audio language"]


def test_a_left_out_deep_kind_is_never_held_and_its_flags_post_as_a_change(wired, settings):
    """An import holds a subtitle alert for the deep analysis. A left-out one is never held, so nothing posts it later.
    It says nothing, so the Tracks changed post of the import names the forced flag it would have named."""
    sent, _ = wired
    f = {"kind": "submatch", "lines": [{"code": "stays", "track": "s2", "why": "x", "flags_off": True}]}
    for names, result, title in ((h.post_names("all"), h.HOLD_RESULT, "Default tracks and language tag changed"),
                                 (h.post_names("all") - {"submatch"}, "left out by NOTIFICATION_POSTS", CHANGE_POSTS[-1][0])):
        settings(notification_posts=names)
        held, rec = [], decision(**dict(CHANGED, findings=[f], repack={}, header_repair={}, subremux={}, whole={}, flash={}, subcheck={}))
        assert h.alert_findings(rec, 1, held) == [result] and len(held) == (result == h.HOLD_RESULT) and sent == [title], sent
        sent.clear()


SIDE = {"lang": "per", "sidecar": "/m/Film A (1979).per.2.broken-encoding.srt.txt", "role": "full", "name": "", "sdh": False, "forced": False}
# Per shape, the finding that names the conversion to MKV and its post name: an unreadable notice, a wrong sidecar the
# conversion left out (an alert), and a subtitle track the conversion left out (a fix).
CONVERTS = {"unreadable": ({"kind": "unreadable", "container": "MP4/QuickTime", "kept": "/k/Film A.mp4", "tracks": {"s2": SIDE}}, "unreadable"),
            "sidecar": ({"kind": "submatch", "lines": [{"code": "converted_sidecar", "name": "Film A (1979).fr.srt", "why": "x",
                                                        "left": "KEEP_ORIGINALS_DAYS is 0"}]}, "submatch"),
            "leftout": ({"kind": "submatch", "lines": [{"code": "converted_track", "track": "s3", "why": "x", "kept": "/k/Film A.mp4"}]}, "subleftout")}


@pytest.mark.parametrize("deep", [False, True])
@pytest.mark.parametrize("shape", list(CONVERTS))
def test_a_left_out_alert_or_fix_never_hides_the_conversion(wired, settings, shape, deep):
    """Review 2026-11-08 (must-fix): an alert or a fix that names the conversion to MKV says it, so no "Converted to
    MKV" post repeats it. A left-out one says nothing, so the conversion posts on its own, with a deep analysis after the
    import or none. With every name listed, the conversion posts once, in the alert or the fix."""
    sent, _ = wired
    f, name = CONVERTS[shape]
    for names, converted in ((h.post_names("all") - {name}, True), (h.post_names("convert"), True), (h.post_names("all"), False)):
        settings(notification_posts=names)
        held, rec = [] if deep else None, decision(**dict(CHANGED, findings=[f], header_repair={}, subremux={}, whole={}, flash={}, subcheck={}, edits=[]))
        h.alert_findings(rec, 1, held)
        assert ("Converted to MKV" in sent) == converted and len(sent) == (1 if converted or not (deep and shape == "sidecar") else 0), (names, sent)
        assert not h.said(rec)["converted"] == converted
        sent.clear()


def test_a_fix_post_says_the_conversion_only_by_the_sentences_it_keeps(settings):
    """Review 2026-11-08 (M42): a fix post that keeps its removed track and leaves out its track the conversion left out
    names no conversion, so "Converted to MKV" posts on its own."""
    fix = {"kind": "submatch", "lines": [{"code": "removed", "track": "s1", "why": "x", "kept": "/k/Film A.mkv"},
                                         {"code": "converted_track", "track": "s2", "why": "x", "kept": "/k/Film A.avi"}]}
    rec = decision(**dict(CHANGED, findings=[fix], header_repair={}, subremux={}, whole={}, flash={}, subcheck={}, edits=[]))
    for names, converted in (("all", True), ("issues, subremoved, convert", False)):
        settings(notification_posts=h.post_names(names))
        assert h.said(rec)["converted"] == converted, names


def test_the_deep_analysis_counts_only_a_wanted_alert_as_saying_a_flag(wired, settings):
    """runner.held_after(): a posted alert of the deep analysis that names a flag edit says it, so the held change of
    that flag posts nothing. A left-out alert says nothing, so the held change posts."""
    sent, _ = wired
    change = {"post": {"title": "Forced flag changed"}, "name": ["default", "forced"], "flags": ["s2"]}
    job = {"app": "radarr", "path": "/m/Film A.mkv", "held": [{"kind": "submatch", "size": 1, "embed": {"title": "Wrong subtitles"}, "keys": ["s3"],
                                                              "changes": [change]}]}
    rec = decision(findings=[{"kind": "sublang", "muted": ["s2 x"], "track": "s2"}], subremux={"done": True, "fixed": ["s3"]})
    settings(notification_posts=h.post_names("all"))
    assert h.held_after(job, rec) == ["checked again, change said by the deep analysis"] and sent == []
    settings(notification_posts=h.post_names("all") - {"sublang"})
    assert h.held_after(job, rec) == ["checked again, change sent"] and sent == ["Forced flag changed"]


def test_a_held_alert_keeps_only_the_wanted_changes_and_posts_them_by_their_names(wired, settings):
    """The change posts a held alert says itself follow the names too: the conversion by convert, and each flag sentence
    by default or forced. They post by those names when the held alert goes unposted, see logs.held_changes()."""
    sent, _ = wired
    lines = [{"code": "stays", "track": "s2", "why": "x", "flags_off": True}, CONVERTS["sidecar"][0]["lines"][0]]
    rec = lambda: decision(**dict(CHANGED, findings=[{"kind": "submatch", "lines": lines}], header_repair={}, subremux={}, whole={}, flash={},
                                  subcheck={}, edits=[["track:=5", 0, 1], ["track:=5", 0, 1, "flag-forced"]]))
    titles = lambda held: [c["post"]["title"] for c in held[0]["changes"]]
    for names, want in ((h.post_names("all"), ["Converted to MKV", "Default tracks and forced flag changed"]),
                        (h.post_names("all") - {"convert", "forced"}, ["Default tracks changed"]),
                        (h.post_names("all") - {"default"}, ["Converted to MKV", "Forced flag changed"])):
        settings(notification_posts=names)
        held = []
        assert h.alert_findings(rec(), 1, held) == [h.HOLD_RESULT] and titles(held) == want and sent == []
        assert h.held_changes("radarr", held, "checked again") == ["checked again, change " + ", ".join(["sent"] * len(want))] and sent == want
        sent.clear()


def test_a_held_change_saved_without_a_name_posts_when_any_change_name_is_listed(wired, settings):
    """A deep analysis job that 2.20.1 queued holds changes with no name. Each posts when NOTIFICATION_POSTS lists any
    name of config.CHANGES, and is left out when it lists none."""
    sent, _ = wired
    held = [{"kind": "submatch", "changes": [{"post": {"title": "Converted to MKV"}}]}]
    settings(notification_posts=h.post_names("issues, retime"))
    assert h.held_changes("radarr", held, "checked again") == ["checked again, change sent"] and sent == ["Converted to MKV"]
    settings(notification_posts=h.post_names("issues"))
    assert h.held_changes("radarr", held, "checked again") == ["checked again, change left out by NOTIFICATION_POSTS"] and len(sent) == 1


def test_a_held_alert_posts_by_its_kind(wired, settings):
    """post_held() posts a held subtitle alert by its kind, which is never regrab."""
    sent, _ = wired
    held = [{"kind": "submatch", "size": 1, "embed": {"title": "Wrong subtitles"}}, {"kind": "subtiming", "size": 1, "embed": {"title": "Subtitles out of sync"}}]
    settings(notification_posts=h.post_names("submatch"))
    assert h.post_held("radarr", "/m/Film A.mkv", held) == ["sent", "left out by NOTIFICATION_POSTS"] and sent == ["Wrong subtitles"]


def test_a_language_tag_sentence_keeps_its_bcp_47_edit_when_only_tag_is_listed(settings):
    """A LANG_IETF edit helps word the language tag sentence, so it has the name tag. With only tag listed, the
    sentence still names the language the track had before, from both old tags."""
    settings(notification_posts=h.post_names("tag"))
    rec = decision(edits=[["track:=2", "en", "eng", "language"], ["track:=2", "en", "ja", "language-ietf"]], findings=[],
                   after=[{"sel": "track:=2", "pos": "a1", "lang": "eng", "default": True}])
    assert [(n, t, h.markdown(x)) for n, t, x in h.changes(rec)] == [(tuple(dict.fromkeys(h.EDIT_NAMES.values())), "Language tag changed",
                                                                     "Changed the language of the **audio (track 1)** from Japanese to **English**.")]


@pytest.mark.parametrize("line, name", [({"code": "sidecar", "name": "Film A (1979).fr.srt", "why": "x", "kept": "/k/Film A (1979).fr.srt"}, "submoved"),
                                        ({"code": "converted_sidecar", "name": "Film A (1979).fr.srt", "why": "x", "to": "a.txt", "renamed": True}, "submoved"),
                                        ({"code": "removed", "track": "s1", "why": "x", "kept": "/k/Film A.mkv"}, "subremoved"),
                                        ({"code": "repaired", "tracks": ["s2"], "kept": "/k/Film A.mkv"}, "subrepaired")])
def test_each_subtitle_fix_posts_by_its_own_name(wired, settings, line, name):
    """A moved or renamed sidecar is submoved, a removed track subremoved and a repaired track subrepaired. A fix post
    goes out when NOTIFICATION_POSTS lists the name of its sentence, and only then."""
    sent, _ = wired
    for names in (h.post_names(name), h.post_names("all") - {name}):
        settings(notification_posts=names)
        got, rec = changed(findings=[{"kind": "submatch", "lines": [line]}], repack={}, header_repair={}, subremux={}, whole={}, flash={},
                           subcheck={}, edits=[])
        assert got == ["log only"] and ("Wrong subtitles" in sent) == (name in names), (names, sent)
        sent.clear()


def test_a_post_name_the_code_does_not_know_raises():
    """config.wanted() raises for a name that config.POSTS lacks, so a wrong name in the code fails in the first test
    that reaches it. A group name is no post name."""
    for bad in ("", "AUDIT", "issues", "all", "regrabs"):
        with pytest.raises(ValueError, match="^no post name "):
            h.post("radarr", bad, {"title": "x"})
    assert h.wanted("restored") is False and h.wanted(("restored", "language")) is True


def test_after_a_re_grab_only_the_re_grab_posts(sent, settings):
    """The re-grab deleted the file, so its other changes are gone too. The re-grab posts its alert, and no change posts."""
    settings(notification_posts=h.post_names("all"))
    got, rec = changed(outcome="wrong_content", result="wrong content: x", edit_result="edited", findings=[REGRAB, LANGUAGE, *CHANGED["findings"]])
    assert got == ["sent", "log only", "log only"] and [e["title"] for e in sent] == ["Wrong content, re-grabbed"] and rec["change_result"] == []
    sent.clear()
    got, rec = changed(findings=[dict(REGRAB, action={"code": "deleted"})])   # the issue alert says it, and no change posts
    assert got == ["sent"] and rec["change_result"] == [] and [e["title"] for e in sent] == ["Wrong content"]



def test_each_re_grab_posts_also_when_the_next_copy_has_the_same_path_and_size(monkeypatch, settings, tmp_path):
    """A re-grab deleted its file, so the next copy is a new download, and its re-grab posts too. Two copies of one post
    land at the same path with the same size. The re-grab marker keys on the app's file id, else on the decision id. A
    repeat of one file id posts once, and every other alert still posts once per file, kind and size."""
    settings(state_dir=str(tmp_path))
    monkeypatch.setattr(h, "post", lambda app, name, emb: "sent")
    got = lambda **kw: h.alert_findings(decision(**kw), 7)
    assert got(ids={"file_id": 10}, findings=[REGRAB]) == ["sent"]
    assert got(ids={"file_id": 11}, findings=[REGRAB]) == ["sent"]
    assert got(ids={"file_id": 11}, findings=[REGRAB]) == ["already sent"]
    assert got(findings=[REGRAB]) == ["sent"] and got(findings=[REGRAB]) == ["already sent"]   # no file id: the decision id
    assert got(id="b2", findings=[REGRAB]) == ["sent"]
    assert got(findings=[LANGUAGE]) == ["sent"] and got(id="b3", findings=[LANGUAGE]) == ["already sent"]


# A refused conversion of a made-up file, and the reason a later release refused the same file for
REFUSED = {"kind": "repack", "container": "MPEG program stream", "why": "the MKV would show the video 34 ms out of sync with the audio, in "
           "1598 places between the start and 22:01. Detail: video 0 (mpeg1video) moved 34 ms, first at 0.601 s"}
MOVED = dict(REFUSED, why="the MKV would play the audio 133 ms out of sync with the video, from 0:46 to the end. Detail: audio 1 (mp2) moved "
             "133 ms, first at 46.524 s")
OFF_S1 = {"kind": "subtiming", "lines": [{"code": "off", "track": "s1", "ref": None, "why": "the cues are off by 0.29 s late and 0.83 s late",
                                          "offsets": [0.29, 0.83], "unfixed": None}]}


@pytest.fixture
def posted(monkeypatch, settings, tmp_path):
    """The titles that a fake post() sent, with the result the test sets in result, and the alert markers in a store of
    the test's own."""
    settings(state_dir=str(tmp_path))
    out = types.SimpleNamespace(titles=[], result="sent")
    monkeypatch.setattr(h, "post", lambda app, name, emb: out.titles.append(emb["title"]) or out.result)
    return out


def rerun(f, held=None):
    """What alert_findings() gives for finding f of one file, kind and size."""
    return h.alert_findings(decision(findings=[f]), 7, held)


def test_a_rerun_posts_again_only_when_the_reason_changed(posted):
    """Owner 2026-11-26: a rerun that finds the same problem stays quiet. A rerun whose reason changed posts once more.
    The tester's case: a later release refused the same file again because the audio moved."""
    assert [rerun(REFUSED), rerun(REFUSED), rerun(MOVED), rerun(MOVED)] == [["sent"], ["already sent"], ["sent"], ["already sent"]]
    assert posted.titles == ["Conversion to MKV failed"] * 2


@pytest.mark.parametrize("again", [
    # the deep analysis of the same subtitles again: each offset moved a few hundredths of a second
    {"kind": "subtiming", "lines": [dict(OFF_S1["lines"][0], why="the cues are off by 0.24 s late and 0.78 s late", offsets=[0.24, 0.78])]},
    # the first run turned off the flags of the subtitles, so the rerun finds no track to turn off
    {"kind": "burned_in", "lang": "eng", "english": True, "audio": "kor"},
    # TMDB did not answer the rerun, so the app names the original language
    {"kind": "language", "want": "English", "has": ["por"], "aside": [], "listed": ["Radarr", "English"]},
    # the rerun had less time left, so the frames of the still track v3 were not read and it is no cover
    {"kind": "cover", "tracks": ["v2"], "name": "cover.jpg", "result": "subtitle remux failed: mkvmerge exited 2: x"}])
def test_a_rerun_whose_times_or_outcome_moved_finds_the_same_reason(posted, again):
    """The reason leaves out what AMG did, the times and scores of a subtitle sentence, the facts that depend on
    whether TMDB answered, and the tracks of a cover alert, see report.REASONS. The same problem of another subtitle is
    a new reason."""
    first = {"subtiming": OFF_S1, "burned_in": {"kind": "burned_in", "lang": "eng", "english": True, "audio": "kor", "tracks": ["s1"], "edit": "edited"},
             "language": {"kind": "language", "want": "English", "has": ["por"], "aside": [], "listed": ["TMDB", "English"]},
             "cover": {"kind": "cover", "tracks": ["v2", "v3"], "name": "cover.jpg", "result": "subtitle remux failed: mkvmerge exited 2: x"}}[again["kind"]]
    assert h.reason(first, decision()) == h.reason(again, decision()) and [rerun(first), rerun(again)] == [["sent"], ["already sent"]]
    if again["kind"] == "subtiming":
        assert rerun({"kind": "subtiming", "lines": [dict(OFF_S1["lines"][0], track="s2")]}) == ["sent"]


def test_a_reason_keeps_no_order_of_a_set(posted):
    """Each job process orders a set by its own hash seed, as the moves of a subtitle remux were. So a rerun whose
    sentences, tracks of a sentence or tracks of a subtitle finding come in another order finds the same reason."""
    lines = [{"code": "not_retimed", "tracks": ["s2", "s1"], "result": None}, dict(OFF_S1["lines"][0], track="s3")]
    first, again = {"kind": "subtiming", "lines": lines}, {"kind": "subtiming", "lines": [lines[1], dict(lines[0], tracks=["s1", "s2"])]}
    sub = lambda ps: {"kind": "subtitle", "issue": ["a subtitle event runs past the end"], "tracks": [{"track": p, "codec": "S_HDMV/PGS"} for p in ps]}
    assert h.reason(sub(["s1", "s2"]), decision()) == h.reason(sub(["s2", "s1"]), decision())
    assert h.reason(first, decision()) == h.reason(again, decision()) and [rerun(first), rerun(again)] == [["sent"], ["already sent"]]


@pytest.mark.parametrize("tmdb", ["tmdb_unavailable", "tmdb_token_rejected", "tmdb_token_missing"])
def test_a_content_rerun_whose_tmdb_read_failed_counts_any_marker(posted, tmdb):
    """A run whose TMDB read failed scores the language signal as unknown, and the runtime signal can score where
    TMDB's runtime put it in doubt. So its content finding has no reason, and the marker of a run with TMDB counts as
    sent. The marker keeps that reason. A first run with no TMDB posts, and the next run with TMDB takes its reason. A
    run with TMDB whose signals changed posts again."""
    failed = dict(CONTENT, signals=["it runs 80 minutes, but the listed runtime is 120 minutes"], scored=["runtime"], points=1)
    without = lambda: h.alert_findings(decision(findings=[failed], tmdb=tmdb), 7)
    assert h.reason(failed, decision(tmdb=tmdb)) is None and h.reason(failed, decision(tmdb="no_record")) is not None
    assert h.reason(LANGUAGE, decision(tmdb=tmdb)) == h.reason(LANGUAGE, decision())   # another kind keeps its reason
    assert [rerun(CONTENT), without(), rerun(CONTENT), rerun(failed)] == [["sent"], ["already sent"], ["already sent"], ["sent"]]
    h.store.drop("alert", hashlib.sha1(f"content|{decision()['path']}|7".encode()).hexdigest())
    assert [without(), rerun(CONTENT), rerun(CONTENT), rerun(failed)] == [["sent"], ["already sent"], ["already sent"], ["sent"]]
    assert posted.titles == ["Wrong content"] * 4


def test_a_marker_of_an_older_release_counts_as_the_same_reason_and_takes_the_new_one(posted):
    """A marker of 2.23.1 or older holds no reason, so a deploy posts no wave of old alerts. The marker takes the reason
    of the rerun, so a later change of reason posts."""
    h.store.add("alert", hashlib.sha1(b"repack|/m/Film A (1979)/Film A.mkv|7").hexdigest())   # as 2.23.1 claimed it
    assert [rerun(MOVED), rerun(MOVED), rerun(REFUSED)] == [["already sent"], ["already sent"], ["sent"]]


POST_FAILED = "failed: HTTPError: HTTP Error 500: Internal Server Error"
REFUSED_PATH = decision()["path"]   # the file of REFUSED in rerun()
MARK = hashlib.sha1(f"repack|{REFUSED_PATH}|7".encode()).hexdigest()   # the marker of REFUSED's file, kind and size


def test_a_failed_post_of_a_new_reason_drops_the_marker(posted, monkeypatch):
    """A failed post drops the marker, so the next run of the new reason tries again. A stop during the post does the
    same. The old reason may post once more after that."""
    assert rerun(REFUSED) == ["sent"]
    posted.result = POST_FAILED
    assert rerun(MOVED) == [POST_FAILED] and h.store.items("alert") == {}
    posted.result = "sent"
    assert [rerun(MOVED), rerun(MOVED)] == [["sent"], ["already sent"]]

    def stop(app, name, emb):
        raise KeyboardInterrupt
    monkeypatch.setattr(h, "post", stop)
    with pytest.raises(KeyboardInterrupt):
        rerun(REFUSED)
    assert h.store.items("alert") == {}


@pytest.fixture
def racing(posted, monkeypatch):
    """alert() of REFUSED's file, kind and size in threads, one per job process. start(name, why, result) starts the
    thread name with the reason why and waits until its post began. Its post gives result once end(name) lets it end.
    end() waits for the thread and gives what its alert() gave."""
    began, go, threads, out = {}, {}, {}, {}

    def post(app, name, emb):
        me = threading.current_thread().name
        if me not in go:   # a run of the test's own thread
            return "sent"
        began[me].set()
        go[me][0].wait(10)
        return go[me][1]
    monkeypatch.setattr(h, "post", post)

    def start(name, why, result):
        began[name], go[name] = threading.Event(), (threading.Event(), result)
        threads[name] = threading.Thread(target=lambda: out.update({name: h.alert("radarr", "repack", "repack", REFUSED_PATH, 7, {"title": "x"}, why)}),
                                         name=name)
        threads[name].start()
        assert began[name].wait(10)

    def end(name):
        go[name][0].set()
        threads[name].join(10)
        return out[name]
    return types.SimpleNamespace(start=start, end=end)


def test_two_failed_posts_of_new_reasons_leave_no_unsent_reason_marked(racing):
    """P1 claims a new marker with its reason, and P2 puts its own reason in while P1 posts. Both posts fail. A failed post
    drops the marker only while it holds the reason of its own process, so P1 leaves P2's reason, and P2 drops it. The
    next run of P1's reason posts."""
    racing.start("P1", "R2", POST_FAILED)
    racing.start("P2", "R3", POST_FAILED)
    assert [racing.end("P1"), racing.end("P2")] == [POST_FAILED] * 2 and h.store.items("alert") == {}
    assert h.alert("radarr", "repack", "repack", REFUSED_PATH, 7, {"title": "x"}, "R2") == "sent"


def test_a_failed_post_never_takes_out_a_reason_another_process_sent(racing):
    """The marker holds R1. P1 puts R2 in and posts. P2 puts R3 in, and its post is sent. P1's post fails, and R3 stays,
    so the next run of R3 is quiet."""
    h.store.add("alert", MARK, hashlib.sha1(b"R1").hexdigest())
    racing.start("P1", "R2", POST_FAILED)
    racing.start("P2", "R3", "sent")
    assert [racing.end("P2"), racing.end("P1")] == ["sent", POST_FAILED]
    assert h.store.items("alert") == {MARK: hashlib.sha1(b"R3").hexdigest()}
    assert h.alert("radarr", "repack", "repack", REFUSED_PATH, 7, {"title": "x"}, "R3") == "already sent"


def test_a_marker_that_a_failed_post_dropped_after_the_claim_is_new(posted, monkeypatch):
    """The claim lost to another process, whose post then failed and dropped its marker. The run claims the marker as new,
    and its own failed post drops it."""
    monkeypatch.setattr(h.store, "add", lambda *a: False)
    posted.result = "failed: Discord asked for no posts for 30 s"
    assert rerun(REFUSED) == [posted.result] and h.store.items("alert") == {}
    posted.result = "sent"
    assert rerun(REFUSED) == ["sent"] and list(h.store.items("alert").values()) == [hashlib.sha1(h.reason(REFUSED, decision()).encode()).hexdigest()]


CHAPTER_FAILED = f"subtitle remux failed: ffmpeg exited 0: {CHAPTER_LINE}"   # a rewrite that failed on an inverted chapter only
AVI_LOST = "stream audio 1 (mp3) holds 9 packets in the new file, 11 in the original"
PS_LOST = "stream video 0 (mpeg1video) holds 9 packets in the new file, 10 in the original"


@pytest.mark.parametrize("f, old, new", [
    ({"kind": "repack", "container": "AVI", "why": AVI_LOST,
      "causes": [{"refusal": AVI_LOST, "stream": "audio 1", "riff_tail": {"bytes": 356, "packets": 1}}]},
     f'{{"why": "{AVI_LOST}"}}',
     f'{{"causes": [{{"refusal": "{AVI_LOST}", "riff_tail": {{"bytes": 356, "packets": 1}}, "stream": "audio 1"}}], "why": "{AVI_LOST}"}}'),
    ({"kind": "repack", "container": "MPEG program stream", "why": PS_LOST, "causes": [{"refusal": PS_LOST, "stream": "video 0", "header_repeat": 12}]},
     f'{{"why": "{PS_LOST}"}}', f'{{"causes": [{{"header_repeat": 12, "refusal": "{PS_LOST}", "stream": "video 0"}}], "why": "{PS_LOST}"}}'),
    ({"kind": "subtiming", "lines": [{"code": "not_retimed", "tracks": ["s3", "s1"], "result": CHAPTER_FAILED}, dict(OFF_S1["lines"][0], track="s5")]},
     '[{"code": "not_retimed", "tracks": ["s1", "s3"]}, {"code": "off", "ref": null, "track": "s5"}]',
     '[{"cause": "chapter", "code": "not_retimed", "tracks": ["s1", "s3"]}, {"code": "off", "ref": null, "track": "s5"}]'),
    ({"kind": "submatch", "lines": [{"code": "garbled", "tracks": ["s2"], "repair": True, "flags_off": True, "result": CHAPTER_FAILED,
                                     "block": {"code": "remux"}}]},
     '[{"code": "garbled", "tracks": ["s2"]}]', '[{"cause": "chapter", "code": "garbled", "tracks": ["s2"]}]'),
    # no cause in the words: the reason of 2.26.2
    ({"kind": "repack", "container": "AVI", "why": AVI_LOST}, f'{{"why": "{AVI_LOST}"}}', None),
    ({"kind": "subtiming", "lines": [{"code": "not_retimed", "tracks": ["s1"], "result": f"{CHAPTER_FAILED}\n[matroska,webm @ 0x55d0c0a1b2c0] Read error"}]},
     '[{"code": "not_retimed", "tracks": ["s1"]}]', None),
    ({"kind": "submatch", "lines": [dict(STAYS, gone=True, result=CHAPTER_FAILED)]}, '[{"code": "stays", "track": "s1"}]', None)])
def test_an_alert_that_names_a_new_cause_posts_once_more(posted, f, old, new):
    """Owner 2026-12-06: a file whose alert now names the cause of a refused conversion or of a failed rewrite posts
    once more with those words. old is the reason that 2.26.2 gave the finding, so the marker of its alert holds it. A
    finding whose words name no cause keeps that reason, so it stays quiet. A stays sentence of the same failed rewrite
    names no chapter."""
    assert h.reason(f, decision()) == (new or old)
    h.store.add("alert", hashlib.sha1(f'{f["kind"]}|{REFUSED_PATH}|7'.encode()).hexdigest(), hashlib.sha1(old.encode()).hexdigest())
    assert [rerun(f), rerun(f)] == ([["sent"], ["already sent"]] if new else [["already sent"]] * 2)
    assert len(posted.titles) == (1 if new else 0)


def test_a_held_alert_posts_by_its_reason_and_one_of_an_older_release_by_its_marker(posted):
    """An import holds a timing alert with its reason. post_held() posts it once, and a deep analysis that finds the same
    reason stays quiet. An alert that 2.23.1 held has no reason, so any marker of its file, kind and size holds it."""
    held = []
    assert rerun(OFF_S1, held) == [h.HOLD_RESULT] and held[0]["why"] == h.reason(OFF_S1, decision())
    path = decision()["path"]
    assert h.post_held("radarr", path, held) == ["sent"] and h.post_held("radarr", path, held) == ["already sent"]
    assert list(h.store.items("alert").values()) == [hashlib.sha1(held[0]["why"].encode()).hexdigest()]
    assert rerun(OFF_S1) == ["already sent"]
    assert rerun({"kind": "subtiming", "lines": [dict(OFF_S1["lines"][0], track="s2")]}) == ["sent"]
    old = [{k: v for k, v in held[0].items() if k != "why"}]
    assert h.post_held("radarr", path, old) == ["already sent"] and h.post_held("radarr", path + ".2", old) == ["sent"]


REMUXED = {"removed": ["s1"], "done": True}   # the remux of a first run took subtitle 1 out, so subtitle 2 became subtitle 1


def off(track, ref=None):
    """A timing finding whose one sentence says the subtitle at place track is off, compared with ref."""
    return {"kind": "subtiming", "lines": [{"code": "off", "track": track, "ref": ref, "why": "the cues are off by 0.3 s late"}]}


PGS_LATE = {"codec": "S_HDMV/PGS", "end": 1500.0, "streams": 1440.0}   # a subtitle of another format that runs past the end


@pytest.mark.parametrize("first, again", [
    (off("s2", "s3"), off("s1", "s2")),
    ({"kind": "subtitle", "issue": "x", "tracks": [dict(PGS_LATE, track="s3")]}, {"kind": "subtitle", "issue": "x", "tracks": [dict(PGS_LATE, track="s2")]})])
def test_a_rerun_after_a_remux_names_each_subtitle_by_its_place_after_the_run(posted, first, again):
    """A subtitle sentence names a track by its place before the remux of its run. The reason names it by its place after
    the run, so the rerun over the file the remux left finds the same reason."""
    assert [h.alert_findings(decision(source="backfill", subremux=REMUXED, findings=[first]), 7), rerun(again)] == [["sent"], ["already sent"]]


def test_a_rerun_after_a_subtitle_fix_finds_the_same_reason(posted, monkeypatch):
    """Run 1 removed subtitle 1, which does not match, and the garbled subtitle 2 stayed. The rerun over the file run 1
    left finds the garbled subtitle 1 alone. The reason leaves out the fix and the cover picture that stayed a video
    track, so the rerun is quiet."""
    monkeypatch.setattr(h, "sub_fixes", lambda source: True)
    one = decision(source="backfill", subremux=dict(REMUXED, kept=None), garbled={"s2": {"repair": False, "tag": "eng"}})
    one["findings"] = h.sub_findings(one, {"s1": {"verdict": "mismatch", "why": "the text is Spanish"}}, [])
    two = decision(source="backfill", garbled={"s1": {"repair": False, "tag": "eng"}})
    two["findings"] = h.sub_findings(two, {}, [])
    assert [[x["code"] for x in f["lines"]] for f in one["findings"] + two["findings"]] == [["removed", "garbled"], ["garbled"]]
    one["findings"][0]["lines"].append({"code": "cover", "tracks": ["v1"], "also": True})
    assert [h.alert_findings(one, 7), h.alert_findings(two, 7)] == [["sent"], ["already sent"]]


def window(at, errors=0, stopped=None):
    """A video window of decide.video_verdict() at second at, with its playback errors. stopped names the cap that
    stopped it."""
    return {"at": at, "ran": stopped is None, "stopped": stopped, "errors": errors, "noisy": False, "empty": False, "cut": False, "read": 1,
            "late": False, "gap": 0}


def test_a_doubt_of_the_audio_or_video_check_posts_once(posted):
    """A doubt names what the load of the host did, as the cap that stopped a video window. An audio or video alert posts
    once per file, kind and size, as in 2.23.1. A certain fault that changed stays quiet too."""
    busy = h.decide.video_verdict([], [window(1800, 2, f"ran over {h.decide.VIDEO_TIMEOUT} s")])[1]
    idle = h.decide.video_verdict([], [window(1800, 5, f"read over {h.decide.VIDEO_MAX_READ >> 20} MiB")])[1]
    assert busy != idle and [rerun({"kind": "video", "doubts": busy}), rerun({"kind": "video", "doubts": idle})] == [["sent"], ["already sent"]]
    audio = [{"doubts": [f"the audio check could not run at {n} of 6 places"]} for n in (2, 3)]
    audio += [{"certain": c} for c in (SILENT, "the audio is silent at 2 of 3 places checked")]
    assert [rerun(dict(f, kind="audio")) for f in audio] == [["sent"]] + [["already sent"]] * 3


def test_a_video_fault_that_the_load_of_the_host_makes_certain_or_a_doubt_posts_once(posted):
    """A REGRAB setting that leaves video out keeps the file, so each run checks it again. On an idle host two windows
    decode in full with errors, so the fault is certain. On a busy host the time cap stops the window at 30:00, so one
    bad window is a doubt. The alert posts once per file, kind and size."""
    idle, busy = (h.decide.video_verdict([], [window(600, 3), w, window(3000)])
                  for w in (window(1800, 7), window(1800, 7, f"ran over {h.decide.VIDEO_TIMEOUT} s")))
    assert idle[0] and not busy[0] and busy[1]
    certain, doubt = {"kind": "video", "certain": idle[0], "action": {"code": "would_regrab", "kind": "video"}}, {"kind": "video", "doubts": busy[1]}
    assert [rerun(f) for f in (certain, doubt, certain)] == [["sent"], ["already sent"], ["already sent"]]


def test_an_unreadable_notice_names_its_tracks_only(posted, monkeypatch):
    """The entry of a track taken out holds its facts of the decision log, see logs.track_log(). Its frame count comes
    from a walk of its frames, which runs only when the job has time left. The reason names the place or the sidecar
    name of each entry, so the same original gives the same reason with and without the walk."""
    props = {"language": "eng", "track_name": "English", "tag_number_of_frames": "1200", "tag__statistics_writing_app": "other 1.0",
             "codec_id": "S_TEXT/UTF8", "default_track": False, "forced_track": False}
    j = lambda walk: {"container": {"type": "Matroska", "properties": {"writing_application": "mkvmerge v102", "duration": 3600 * 10**9}},
                      "tracks": [{"type": "video", "codec": "AVC", "properties": {}},
                                 {"type": "subtitles", "codec": "SubRip/SRT", "properties": dict(props, **walk)}]}
    monkeypatch.setattr(h.arr_decide, "POLICY", h.arr_decide.POLICY)
    h.arr_decide.set_policy(json.load(open(os.path.join(ROOT, "examples", "policy.json"))))
    on, off = (h.logs.track_log([t for t in h.arr_decide.classify(j(w)) if t["kind"] == "s"])[0] for w in ({"walk_frames": 40}, {}))
    assert on["ev"] != off["ev"]
    f = lambda e: h.unreadable_finding({"s1": dict(e, sidecar="Film A.s1.eng.garbled.srt"), "Film A.pl.srt": {"sidecar": "Film A.pl.garbled.srt.txt"}},
                                       mark="unreadable_subtitles")
    assert h.reason(f(on), decision()) == h.reason(f(off), decision()) == '{"tracks": ["Film A.pl.srt", "s1"]}'
    assert [rerun(f(on)), rerun(f(off))] == [["sent"], ["already sent"]]


@pytest.mark.parametrize("why", [
    "Command '['ffmpeg', '-i', '/m/Film A (1979)/Film A.avi', '-f', 'framemd5', '{state}/.convert-{folder}/{name}']' timed out after 600 seconds",
    "ffmpeg did not read Film A.mkv cleanly: [out#0/framemd5 @ 0x{at}] Error opening output {state}/.convert-{folder}/{name}.srt: No space left on device"])
def test_the_work_folder_and_ffmpeg_addresses_of_a_failed_conversion_are_no_reason(posted, why):
    """A conversion that fails on its work files names them, as a timeout names the ffmpeg command. The work folder and
    the names in it are new in each run, and so is the address in an ffmpeg log line. The reason leaves them out."""
    runs = [dict(state="/config", folder="k2j4_x9q", name="0f3e" * 8, at="55d5c3a1b2c0"), dict(state="/config", folder="abc12345", name="9b1a" * 8, at="7f00aa11bb22")]
    assert [rerun(dict(REFUSED, why=why.format(**r))) for r in runs] == [["sent"], ["already sent"]]
    assert rerun(dict(REFUSED, why=why.format(**runs[0]).replace("600", "900").replace("No space", "Out of space"))) == ["sent"]


LIVE = {"code": "live", "track": "s3", "lag": 4.0, "moved": 900, "cues": 1200, "left": 300, "flags_off": True}


@pytest.mark.parametrize("kw, want", [
    ({"subremux": dict(CHANGED["subremux"], fixed=[], ended=[]), "whole": {"s3": {"moves": {i: {"why": "live"} for i in range(900)}, "live": True}},
      "edits": [], "findings": [{"kind": "subtiming", "lines": [LIVE]}]}, ["Subtitles out of sync"]),
    ({"subremux": dict(CHANGED["subremux"], fixed=[], ended=[]), "whole": {"s3": {"moves": {i: {"why": "curve"} for i in range(59)}}}, "edits": [],
      "findings": [{"kind": "subtiming", "lines": [{"code": "off", "track": "s3", "ref": None, "why": "x", "offsets": None, "unfixed": 1.0,
                                                     "edges": [[823.5, 1.0, 9]], "still": [], "moved": 59}]}]}, ["Subtitles out of sync"]),
    ({"subremux": {}, "edits": [["track:=5", 0, 1], ["track:=5", 0, 1, "flag-forced"]],
      "findings": [{"kind": "submatch", "lines": [dict(STAYS, track="s2")]}]}, ["Wrong subtitles"]),
    ({"subremux": {}, "edits": [["track:=5", 0, 1], ["track:=1", 1, 0]],
      "findings": [{"kind": "sublang", "mismatch": ["subtitle track 2 is tagged Spanish, but its text reads as Romanian"],
                    "muted": ["s2 loses its default and forced flags, because x"]}]}, ["Subtitle language may be wrong", "Default tracks changed"]),
    ({"subremux": {}, "edits": [], "repack": CHANGED["repack"],
      "findings": [{"kind": "submatch", "lines": [{"code": "converted_track", "track": "s2", "why": "x", "kept": "/k/F.avi"}]}]}, ["Wrong subtitles"])])
def test_a_fix_an_alert_says_posts_once(sent, settings, kw, want):
    """A live caption alert says which lines moved, and so does an alert of moved parts with lines still off. A stays or
    a language alert says which flags went off, and a track a conversion left out names the conversion. Their change
    posts would say it twice."""
    settings(notification_posts=h.post_names("all"))
    changed(**dict(dict(repack={}, header_repair={}), **kw))
    assert [e["title"] for e in sent] == want, described(sent)


def test_a_partial_shift_says_how_many_lines_kept_their_times(sent, settings):
    """A fix of the speech layout that moves only the lines that agree with it, see subsync.layout_fix()."""
    settings(notification_posts=h.post_names("all"))
    rec = decision(edits=[], findings=[], subremux={"done": True, "fixed": ["s3"], "kept": "/k/F.mkv", "tracks_before": [{"i": "s3", "lang": "fre"}]},
                   subtime={"s3": {"verdict": "fit", "timing": {"fix": {"offset": 4.2, "rate": "1/1"}, "keep": [[0.0, 50.0, 6]], "kept": 6}}})
    assert [(t, h.markdown(x)) for _, t, x in h.changes(rec)] == [("Subtitles retimed", (
        "The **French subtitles (track 3)** were **about 4.2 s late**.\nRetimed them to match the speech.\nKept the times of 6 lines at the start "
        "or end.\nThe original file is kept at /k/F.mkv."))]


@pytest.mark.parametrize("edits, after, want", [
    ([["track:=2", "spa", "eng", "language"], ["track:=2", "spa", "en-US", "language-ietf"]], "spa",
     ("Language tag changed", "Changed the language of the **audio (track 1)** from English to **Spanish**.")),
    ([["track:=2", "en-US", "eng", "language"]], "eng", ("Language tag changed", "Wrote the language tag of the **English audio (track 1)** in its "
                                                                             "standard form.")),
    ([["track:=2", "es", "eng", "language"]], "spa", ("Language tag changed", "Changed the language of the **audio (track 1)** from English to **Spanish**.")),
    ([["track:=2", "ja", "eng", "language"], ["track:=2", "ja", "ja", "language-ietf"]], "jpn",
     ("Language tag changed", "Made the two language tags of the **Japanese audio (track 1)** agree.")),
    ([["track:=2", "en", "eng", "language"], ["track:=2", "en", "ja", "language-ietf"]], "eng",
     ("Language tag changed", "Changed the language of the **audio (track 1)** from Japanese to **English**.")),
    ([["track:=2", "en", "eng", "language"], ["track:=2", "en", "unk", "language-ietf"]], "eng",
     ("Language tag changed", "Tagged the **audio (track 1)** as **English**.")),
    ([["track:=2", 0, 1, "flag-forced"], ["track:=4", 0, 1, "flag-forced"]], "eng",
     ("Forced flags changed", "Turned the forced flag off for the **English audio (track 1)** and the **English subtitles (track 1)**.")),
    ([["track:=2", 1, None, "flag-original"]], "jpn",
     ("Original language flag changed", "Marked the **Japanese audio (track 1)** as the original language.")),
    ([["track:=2", 1, None, "flag-original"], ["track:=4", 0, 1, "flag-original"]], "eng",
     ("Original language flags changed", "Marked the **English audio (track 1)** as the original language. Marked the **English subtitles "
                                         "(track 1)** as not the original language."))])
def test_a_track_edit_says_each_kind_it_made_and_only_those(settings, edits, after, want):
    """A language tag edit alone is no change of the default tracks. The title follows the kinds of edit. A language tag
    edit names the language the track had before it, from its two old tags, see decide.track_tag(). So eng/ja had
    Japanese and eng/unk had none."""
    settings(notification_posts=h.post_names("all"))
    rec = decision(edits=edits, findings=[], after=[{"sel": "track:=2", "pos": "a1", "lang": after, "default": True},
                                                    {"sel": "track:=4", "pos": "s1", "lang": "eng", "default": False}])
    assert [(t, h.markdown(x)) for _, t, x in h.changes(rec)] == [want]


def test_a_repair_that_removes_and_trims_says_both(settings):
    settings(notification_posts=h.post_names("all"))
    rec = decision(edits=[], findings=[], header_repair={"code": "subtitle_removed", "removed": {"4": {}}, "trimmed": {"3": 4}})
    assert h.changes(rec) == [("repair", "File repaired", "Removed the subtitles that kept going past the end of the video and audio. Cut the subtitle "
                                                "lines that kept going past the end of the video and audio.")]


def test_a_cover_move_names_an_attachment_that_is_no_cover_art(settings):
    """Only an attachment named cover is the file's cover art. Picture B came first and took cover.jpg, so the two
    tracks of picture A went into cover2.jpg, and the post names that attachment."""
    settings(notification_posts=h.post_names("all"))
    rec = decision(edits=[], findings=[], subremux={"done": True, "covers": ["v2", "v3", "v4"], "copies": ["v4"]},
                   covers={"v2": {"name": "cover.jpg"}, "v3": {"name": "cover2.jpg"}, "v4": {"name": "cover2.jpg", "copy": True}})
    assert [(t, h.markdown(x)) for _, t, x in h.changes(rec)] == [
        ("File repaired", "Moved the cover picture out of **video track 2 of the original file** into the file's cover art.\nMoved the picture in "
                          "**video track 3 of the original file** into the attachment **cover2.jpg**.\nRemoved **video track 4 of the original "
                          "file**, which held the same picture as **cover2.jpg**.\nThe video and audio stayed the same.")]


def test_a_change_post_says_no_internal_word_and_gives_no_advice(sent, settings):
    """The change posts follow the voice of the issue posts. A broken fact costs only its own change: it posts nothing,
    its line in change_result says why, and the other changes still post. It never costs the decision line."""
    settings(notification_posts=h.post_names("all"))
    said = [h.unmarked(t + " " + x) for _, t, x in h.changes(decision(**CHANGED))] + [h.unmarked(t + " " + x) for t, x in h.REPAIRS.items()]
    assert not [(s, INTERNAL.findall(s)) for s in said if INTERNAL.search(s)] and not [s for s in said if INSTRUCTION.search(s)]
    got, rec = changed(whole={"s3": {"moves": {0: {}}}})
    assert rec["change_result"] == ["sent"] * 3 + ["no text: Subtitles retimed: KeyError: 'why'", "sent"]
    assert described(sent) == [(t, d) for t, c, d in CHANGE_POSTS if t != "Subtitles retimed"]
    sent.clear()
    got, rec = changed(findings=[{"kind": "submatch", "lines": [{"code": "removed", "track": "s1", "why": "x"}]}])   # no kept
    assert rec["change_result"][0] == "no text: KeyError: 'kept'" and "Wrong subtitles" not in [e["title"] for e in sent] and len(sent) == 4


def test_a_time_limit_that_runs_out_in_the_change_texts_ends_the_job(sent, settings, monkeypatch):
    """The time limit ends the job. It runs out while the change posts render, so alert_findings() raises it, and the
    job's handler records the end."""
    settings(notification_posts=h.post_names("all"))
    real = h.render
    def render(rec, target, tense=None):
        if target == "changes":
            h.arr_meta.DEADLINE.start(5)
            h.arr_meta.DEADLINE.out()
        return real(rec, target, tense)
    monkeypatch.setattr(h, "render", render)
    with pytest.raises(h.arr_meta.OutOfTime, match="^stopped after 5 seconds$"):
        changed()
    assert h.arr_meta.DEADLINE.end is None


def test_an_alert_whose_text_fails_posts_a_plain_sentence(sent):
    """Owner 2026-10-05: the problem still posts, with its title and its file, and the decision line keeps the error."""
    rec = decision(findings=[{"kind": "runtime", "listed": 62}])   # no runs
    assert h.alert_findings(rec, 1) == ["sent"]
    (e,) = sent
    assert (e["title"], e["description"], e["fields"]) == ("Wrong runtime", h.UNTOLD, [IMPORT, {"name": "Film A (1979)", "value": "Film A.mkv",
                                                                                                 "inline": False}])
    assert "AMG" in e["description"] and not re.search(r"\w+(Error|Exception)\b|no text", e["description"])
    assert h.render(rec, "log")["alerts"] == ["runtime: no text: KeyError: 'runs'"]


@pytest.mark.parametrize("tries, wait, want, calls_n, sleeps_n", [
    (3, 0.5, "sent", 4, 3), (4, 0.5, "failed: Discord asked for no posts for 0.5 s", 4, 3),
    (1, 3600, "failed: Discord asked for no posts for 3600 s", 1, 0)])
def test_a_post_waits_out_each_429_up_to_its_tries(monkeypatch, settings, tries, wait, want, calls_n, sleeps_n):
    """Several job processes may post at once, as for a season pack. Each 429 waits Discord's retry_after. A wait over
    POST_WAIT, or the last try, gives up, and the later posts of the process skip with no request until that time."""
    settings(discord_webhook=HOOK)
    calls, sleeps, clock = [], [], [100.0]
    def http(url, method="GET", body=None, headers=None, timeout=15):
        calls.append(url)
        if len(calls) <= tries:
            raise urllib.error.HTTPError(url, 429, "Too Many Requests", {}, io.BytesIO(json.dumps({"retry_after": wait}).encode()))
    monkeypatch.setattr(h, "http", http)
    monkeypatch.setattr(h, "QUIET_UNTIL", 0.0)
    monkeypatch.setattr(h.time, "sleep", sleeps.append)
    monkeypatch.setattr(h.time, "monotonic", lambda: clock[0])
    assert h.post("radarr", "language", {"title": "x"}) == want and len(calls) == calls_n and sleeps == [wait] * sleeps_n
    if want == "sent":
        return
    assert h.post("radarr", "language", {"title": "y"}) == f"skipped, Discord asked for no posts for {wait:.0f} s more" and len(calls) == calls_n
    clock[0] += wait
    assert h.post("radarr", "language", {"title": "z"}) == "sent" and len(calls) == calls_n + 1


def test_an_overrun_alert_after_a_strip_names_the_track_that_runs_over():
    """The remux took out the garbled French track s1, and the English PGS track that runs past the end moved up to s1.
    write_findings() maps it back past both a removal and a strip, so the alert names the English track by its place
    after the run."""
    rec = decision(edits=[], findings=[], header_repair={"code": "subtitle_overrun_unfixable"},
                   subremux={"done": True, "removed": [], "stripped": {"s1": "Film A.fre.srt"}, "kept": "/k/A.mkv",
                             "tracks_before": [{"i": "s1", "lang": "fre"}, {"i": "s2", "lang": "eng"}]})
    hp = {"issue": ["a subtitle runs past the end"], "unfixable": [{"track": "s1", "codec": "S_HDMV/PGS", "end": 7300.0, "streams": 6000.0}]}
    ctx = types.SimpleNamespace(rec=rec, d={}, hp=hp, vpre=None, damaged=None, unconverted=None, unreadable=None, tags=None, mode="sub_time",
                                ended=False)
    h.faults(ctx)
    h.write_findings(ctx)
    assert ctx.rest[0]["tracks"][0]["track"] == "s2"
    assert h.render(dict(rec, findings=ctx.rest), "embed")[0]["description"].startswith("The **English subtitles (track 1)** keep going until")


@pytest.mark.parametrize("answer, ok, line", [
    (204, True, "Discord took the test message: HTTP 204."),
    (urllib.error.HTTPError(HOOK, 404, "Not Found", {}, io.BytesIO(b'{"message": "Unknown Webhook", "code": 10015}')), False,
     "Discord refused the test message: HTTP 404 Not Found. Unknown Webhook (code 10015)."),
    (urllib.error.HTTPError(HOOK, 404, "Not Found", {}, io.BytesIO(b"Cannot POST /api/webhooks/1/t0ken-0123456789")), False,
     "Discord refused the test message: HTTP 404 Not Found."),
    (ValueError(f"unknown url type: {HOOK}"), False, "The test message failed: ValueError: unknown url type: <DISCORD_WEBHOOK>"),
    (ValueError(f"URL can't contain control characters. {'https://discord.example/api/webhooks/2/t0ken-x' + chr(10)!r}"), False,
     "The test message failed: ValueError: URL can't contain control characters. 'https://discord.example/api/webhooks/<hidden>'"),
    (None, False, "DISCORD_WEBHOOK is not set, so no test message was sent.")])
def test_the_discord_test_posts_one_message_and_prints_the_answer(monkeypatch, settings, capsys, answer, ok, line):
    """--test-discord posts one message and prints Discord's HTTP status. A refusal or an error prints the reason with the
    webhook masked and exits 1. A body that is not Discord's JSON may echo the path, so it is left out. With no webhook
    it posts nothing and exits 1."""
    settings(discord_webhook="" if answer is None else HOOK)
    calls = []

    def urlopen(req, timeout):
        calls.append(json.loads(req.data))
        if isinstance(answer, Exception):
            raise answer
        return contextlib.nullcontext(types.SimpleNamespace(status=answer))
    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    if ok:
        h.main(["--test-discord"])
        assert capsys.readouterr().out == line + "\n"
    else:
        with pytest.raises(SystemExit) as ex:
            h.main(["--test-discord"])
        assert str(ex.value) == line and ex.value.code != 0 and "t0ken" not in str(ex.value)
    assert calls == ([] if answer is None else [{"username": "arr-media-guard", "content": "Test message from arr-media-guard on host1.",
                                                 "allowed_mentions": {"parse": []}}])


@pytest.mark.parametrize("findings, want", [
    ([{"kind": "video", "certain": "x", "action": REGRABBED}, DOUBT], ["sent", "log only"]),
    ([{"kind": "video", "certain": "x", "action": dict(REGRABBED, code="deleted")}, DOUBT, LANGUAGE], ["sent", "log only", "log only"]),
    ([dict(CONTENT, action={"code": "regrabbed", "name": "Radarr", "kind": "content", "n": 1}), LANGUAGE, RUNTIME, LENGTH],
     ["sent", "log only", "log only", "log only"]),
    ([dict(CONTENT, action={"code": "would_regrab", "kind": "content"}, scored=["language", "runtime"]), LANGUAGE, RUNTIME, EPISODE, LENGTH, DOUBT],
     ["sent", "log only", "log only", "sent", "sent", "sent"]),
    ([dict(CONTENT, action={"code": "would_regrab", "kind": "content"}), EPISODE], ["sent", "sent"]),   # the episode signal scores 0 points
    ([dict(CONTENT, signals=["the release name says 2017, but the listed year is 1979", "it runs 10 minutes, but the listed runtime is 62 minutes"],
           scored=["year", "runtime"]), LANGUAGE], ["sent", "sent"]),                              # TMDB couldn't tell, the tracks found it
    ([CONTENT, LANGUAGE], ["sent", "log only"]),                                                   # a backfill finds it, nothing re-grabs
    ([{"kind": "audio", "certain": SILENT, "action": dict(ACTIONS[19][0])}, DOUBT], ["sent", "log only"]),   # no old file of its own came back
    ([{"kind": "audio", "certain": SILENT, "action": dict(ACTIONS[5][0])}], ["sent"]),            # the app didn't pick the old files up
    ([{"kind": "audio", "certain": SILENT, "action": dict(ACTIONS[9][0])}, DOUBT], ["log only", "log only"]),
])
def test_a_fix_that_worked_logs_every_finding_of_its_file(monkeypatch, findings, want):
    """One cause posts once. A re-grab posts, and every other finding of the file it deleted logs only. A restore of a
    manual import that worked logs only too. A restore that put back no old file of its own, or old files the app did not pick up, posts. A
    wrong-content alert names each signal that scored. A language or runtime finding logs only beside it when it names
    that signal. The episode signal scores no points, so the episode finding posts. A language finding that only the
    track decision found posts too."""
    monkeypatch.setattr(h, "post", lambda app, name, emb: "sent")
    monkeypatch.setattr(h.store, "add", lambda *a: True)
    assert h.alert_findings(decision(findings=findings), 1) == want


@pytest.mark.parametrize("code, others, want", [
    ("header_repaired", [], ["log only"]),                                                   # the repair fixed it
    ("header_repair_failed", [{"kind": "header", "why": "x"}], ["log only", "sent"]),        # "File repair failed" names the cause
    ("subtitle_file_may_be_cut", [{"kind": "cut", "why": "x"}], ["log only", "sent"]),
    ("subtitle_overrun_unfixable", [{"kind": "subtitle", "issue": [], "tracks": []}], ["log only", "sent"]),
    (None, [], ["sent"]),                                                                    # HEADER_REPAIR off: no repair ran
    ("header_not_repaired", [], ["sent"]),                                                   # a fault blocked the repair
])
def test_a_wrong_length_posts_once_and_only_when_no_repair_ran(monkeypatch, code, others, want):
    """One cause posts once. A wrong length in the file logs only when the repair fixed it, or when the alert of a failed
    repair, a cut file or a subtitle past the end already names its cause."""
    monkeypatch.setattr(h, "post", lambda app, name, emb: "sent")
    monkeypatch.setattr(h.store, "add", lambda *a: True)
    rec = decision(findings=[LENGTH, *others], **({"header_repair": {"code": code}} if code else {}))
    assert h.alert_findings(rec, 1) == want


def test_an_embed_bolds_the_names_and_escapes_their_markdown():
    """The embed bolds the episode titles and the track names. A markdown character in a name is escaped, so it never
    breaks the bold. The decision line and the CLI stay plain."""
    f = {"kind": "episode", "imported": [["S01E02", "Over*night_"]], "said": "the release name", "title": "Anxious ~Times~ at `Show` | Alpha\\",
         "names": "S01E03"}
    (e,) = h.render(decision(findings=[f]), "embed")
    assert e["description"] == ('Imported as S01E02 **"Over\\*night\\_"**. The release name calls it **"Anxious \\~Times\\~ at \\`Show\\` '
                                '\\| Alpha\\\\"**, which is S01E03.')
    assert h.render(decision(findings=[f]), "log")["alerts"] == ['episode: Imported as S01E02 "Over*night_". The release name calls it '
                                                                 '"Anxious ~Times~ at `Show` | Alpha\\", which is S01E03.']
    lines = [{"code": "check_times", "track": "s1", "why": "x", "fix": {"offset": 139.06, "rate": "1/1"}}, {"code": "removed", "track": "s2",
             "why": "x", "kept": "/k/F_1.mkv"}]
    (e,) = h.render(decision(findings=[{"kind": "subtiming", "lines": lines}], tracks=[{"i": "s1", "lang": "eng"}, {"i": "s2", "lang": "spa"}]), "embed")
    assert e["description"] == ("- The **English subtitles (track 1)** are **about 2 min 19 s late**. SUBTITLES is set to check, so they were left as "
                                "they are.\n- The **Spanish subtitles (track 2)** don't match what's said in the audio. Removed them and kept the "
                                "original file at /k/F\\_1.mkv.")   # one bullet a track, see report.markdown()


def track(i, role="full", name="", lang="eng", **kw):
    """A made-up track of the decision log, see logs.track_log()."""
    return dict(dict(i=i, lang=lang, tag=lang, conf=1.0, role=role, default=0, forced=role == "forced", sdh=role == "sdh", ev=12.0, ch=None,
                     codec="SubRip/SRT" if i[0] == "s" else "AC-3", name=name, heard=None), **kw)


LONG_TITLE = ("English commentary by the director and the producer of the film, recorded in 2004 for the anniversary edition "
              "[Dolby Digital +] (2.0)")   # 150 characters of a made-up title
# (track, its name). Each shape names a track as a player lists it, with its own title only when that adds something.
NAMES = [
    (track("s1"), "the English subtitles (track 1)"),
    (track("s3", "sdh", "English (SDH)"), "the English SDH subtitles (track 3)"),
    (track("s2", "forced", "Forced"), "the English forced subtitles (track 2)"),
    (track("s5", "forced", "Signs & Songs"), 'the English forced subtitles (track 5, "Signs & Songs")'),
    (track("s2", "forced", "Full"), 'the English forced subtitles (track 2, "Full")'),   # the title differs from the role AMG found
    (track("s4", "dub", "English Dubtitle"), "the English dub subtitles (track 4)"),
    (track("s1", "full", "PGS"), "the English subtitles (track 1)"),   # a title of the codec alone
    (track("s1", "full", "S_TEXT/UTF8"), "the English subtitles (track 1)"),
    (track("s6", "full", LONG_TITLE), 'the English subtitles (track 6, "English commentary by the director and…")'),
    (track("a4", "commentary", LONG_TITLE), "the English commentary audio (track 4)"),   # a commentary title never shows
    (track("a1", "main", "AC-3 5.1"), "the English audio (track 1)"),
    (track("a3", "description", "Described Video"), 'the English audio description (track 3, "Described Video")'),
    (track("a2", "main", "Español", lang="spa"), "the Spanish audio (track 2)"),
    (track("a2", "main", "Español"), 'the English audio (track 2, "Español")'),   # the title names another language
    (track("s7", "full", "**Big** [x](http://e.example) _u_ `c` |p| <@1> \x02x\x07"),
     'the English subtitles (track 7, "Big x u c p @1 x")'),   # markup, links and control characters go
    (track("s8", "full", 'Director "Cut"'), "the English subtitles (track 8, \"Director 'Cut'\")"),
    (track("s9", "sdh", "English", lang="und"), "the SDH subtitles (track 9, \"English\")"),
]


@pytest.mark.parametrize("x, want", NAMES)
def test_a_track_is_named_by_its_language_role_and_a_title_that_adds_something(x, want):
    """A tester asked for the track title, to match a track to the player's list. Owner 2026-10-06: the language and the
    role name a track, and its own title follows in quotes only when it adds something, cut at about 40 characters."""
    assert h.unmarked(h.track_name(x["i"], x["lang"], x["i"][1:], x)) == want
    assert len(h.shown_title(x) or "") <= h.TITLE_MAX + 1 and not re.search(r"[\x00-\x1f*_~`|\[\]<>]", h.shown_title(x) or "")


@pytest.mark.parametrize("title", ["English", "english", "ENG", "en", "SRT", "SubRip", "English [PGS]", "English (SRT)", "Forced", "SDH",
                                   "English (SDH)", "English - SDH", "Stereo", "AC-3 5.1", "Full", "Default", "English 2.0 AAC 128 kbps",
                                   "DTS-HD MA 7.1", "English CC", "Subtitles", "[English]", "S_TEXT/UTF8", ""])
def test_a_title_that_repeats_the_language_codec_role_or_flags_shows_nothing(title):
    """A title of the track's language, its codec, its role or its flags only, in any case or brackets, adds nothing. The
    role words count when the track has that role or flag."""
    role = "forced" if "forced" in title.lower() else "sdh" if re.search("sdh|cc", title, re.I) else "full"
    assert h.shown_title(track("s1", role, title)) is None


@pytest.mark.parametrize("title, want", [("https://e.example/x", None), ("www.e.example", None), ("<HTTPS://E.example>", None),
                                         ("Signs & Songs https://e.example/s?a=1", "Signs & Songs"), ("Songs (www.e.example)", "Songs"),
                                         ("English [https://e.example]", None), ("ht\u200btps://e.example Songs", "ht Songs")])
def test_a_title_drops_a_bare_url(title, want):
    """Discord makes a bare URL a link, and a release can plant one in a track title. The URL goes, and a title with
    nothing left shows nothing."""
    assert h.shown_title(track("s1", "full", title)) == want


def test_every_output_names_a_track_alike():
    """The issue alert, the change post, the decision log line and a failed flag edit name a track by its role and title.
    A track the remux removed is "track N of the original file", and a later one takes its number after the run."""
    before = [track("s1", "sdh", "English SDH"), track("s2", "full", "Signs & Songs"), track("s3", "forced")]
    rec = decision(tracks=before[1:], subremux={"done": True, "removed": ["s1"], "tracks_before": before, "result": "subtitles remuxed"},
                   findings=[{"kind": "submatch", "lines": [{"code": "removed", "track": "s1", "why": "x", "kept": "/k/F.mkv"},
                                                            {"code": "stays", "track": "s3", "why": "x", "gone": False, "result": None,
                                                             "kept_back": "check", "flags_off": False}]}])
    (e,) = h.render(rec, "embed")
    assert e["description"].startswith("- The **English SDH subtitles (track 1 of the original file)** don't match"), e["description"]
    assert "\n- The **English forced subtitles (track 2)** don't match" in e["description"], e["description"]
    log = h.render(rec, "log")["alerts"][0]
    assert "The English SDH subtitles (track 1) don't match" in log and "The English forced subtitles (track 3) don't match" in log, log
    after = [{"pos": "s1", "sel": "track:=1", "lang": "eng", "title": "Signs & Songs", "default": 1, "role": "forced", "forced": True}]
    edited = decision(after=after, edits=[["track:=1", 1, 0, "flag-default"]], findings=[], result="edited")
    assert h.unmarked(h.edit_change(edited, {"flags": set()})[1]) == \
        'Turned the default flag on for the English forced subtitles (track 1, "Signs & Songs").'
    failed = {"kind": "edit", "error": "VERIFY FAILED, flags did not change", "unread": None, "on": ["s1 eng"], "changed": True,
              "planned": [["track:=1", 1, 0]], "tracks": after}
    (e,) = h.render(dict(edited, findings=[failed]), "embed")
    assert e["description"].endswith('its default tracks are the **English forced subtitles (track 1, "Signs & Songs")**.'), e["description"]


@pytest.mark.parametrize("songs_on, want", [
    (False, "Turned the default flag off for the English subtitles (track 1)."),
    (True, 'Turned the default flag off for the English subtitles (track 1) and the English subtitles (track 3, "Songs").')],
    ids=["songs_off", "songs_on"])
def test_an_edit_post_never_calls_a_lyrics_track_forced(tmp_path, settings, monkeypatch, songs_on, want):
    """Owner 2026-10-20: a "Songs" subtitle in the original language holds the lyrics. It is never forced, so no post
    names it so. The edit post takes each track's role from the file after the edit and the item's original language."""
    if not (shutil.which("ffmpeg") and shutil.which("mkvmerge") and shutil.which("mkvpropedit")):
        pytest.skip("needs ffmpeg and mkvtoolnix")
    monkeypatch.setattr(h.arr_decide, "POLICY", h.arr_decide.POLICY)
    h.arr_decide.set_policy(json.load(open(os.path.join(ROOT, "examples", "policy.json"))))
    src, srt, path = tmp_path / "src.mka", tmp_path / "s.srt", tmp_path / "Film A (2000).mkv"
    amg.ffmpeg(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", "-c:a", "aac", str(src)], check=True)
    srt.write_text("1\n00:00:00,500 --> 00:00:01,500\nLa la la\n")
    subs = [a for k, name in enumerate(("English", "English SDH", "Songs", "Songs (SDH)"))
            for a in ("--language", "0:eng", "--track-name", f"0:{name}", "--default-track-flag", f"0:{int(k == 0 or (songs_on and k == 2))}", str(srt))]
    subprocess.run(["mkvmerge", "-q", "-o", str(path), "--language", "0:eng", "--default-track-flag", "0:1", str(src), *subs], check=True)
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    j = h.mkvmerge(str(path))
    rec = h.edit({"path": str(path), "label": "Film A (2000)", "original": "English"}, j, h.arr_decide.decide(j, "English")["edits"], True)
    assert rec["outcome"] == "edited" and h.unmarked(h.edit_change(rec, {"flags": set()})[1]) == want, rec


def test_tracks_with_a_role_or_a_title_keep_their_own_names():
    """Two plain English tracks share one name. A role or a title gives each track its own."""
    langs = h.Langs(s1="eng", s2="eng")
    langs.facts = {"s1": track("s1"), "s2": track("s2")}
    assert h.unmarked(h.subs_name(["s1", "s2"], langs)) == "subtitle tracks 1 and 2 (English)"
    langs.facts = {"s1": track("s1"), "s2": track("s2", "sdh")}
    assert h.unmarked(h.subs_name(["s1", "s2"], langs)) == "the English subtitles (track 1) and the English SDH subtitles (track 2)"


def test_an_embed_breaks_its_lines_only_at_the_sentence_ends_of_its_template():
    """A library record: the file name in an edit error holds "KS Rover Vs. Moped", and the label of another show holds
    markdown. The alert names the cause in plain words, and the decision line keeps the error. The embed breaks no line
    inside a fact, and escapes the markdown of the field too. The decision line keeps its plain text."""
    f = {"kind": "edit", "error": "mkvpropedit failed: Error: The file 'KS Rover Vs. Moped.mkv' is not a Matroska file.", "unread": None,
         "on": ["a1 eng"], "changed": True, "planned": [["track:=4", 0, 1]], "tracks": [EDIT_S1]}
    rec = decision(findings=[f], label="S*T*A*R Show S01E01", path="/tv/S_T_A_R.mkv")
    (e,) = h.render(rec, "embed")
    assert e["description"] == ("Couldn't turn the default flag off for the **English subtitles (track 1)**.\nThe program that changes the "
                                "tracks stopped with an error.\nThe file still opens, and its default tracks are the **English audio (track 1)**.")
    assert e["fields"] == [IMPORT, {"name": "Stopped at", "value": "Writing the file", "inline": True},
                           {"name": "S\\*T\\*A\\*R Show S01E01", "value": "S\\_T\\_A\\_R.mkv", "inline": False}]
    assert h.render(rec, "log")["alerts"] == ["edit: Couldn't turn the default flag off for the English subtitles (track 1). The program that "
                                              "changes the tracks stopped with an error. The file still opens, and its default tracks are the "
                                              "English audio (track 1)."]
    assert rec["findings"][0]["error"].endswith("is not a Matroska file.")   # the decision line keeps the error


# The step where the fix of each golden stopped, by its place in FINDINGS, ACTIONS and SUB_LINES, as the Stopped at field
# shows it. Every other golden tried no fix, or its fix worked, so it shows only the Check field.
STOPPED = {"findings": {14: "Converting to MKV", 15: "Replacing the file", 16: "Converting to MKV", 17: "Writing the file",
                        22: "Writing the file", 23: "Writing the file", 24: "Writing the file", 25: "Writing the file",
                        32: "Writing the file", 33: "Writing the file", 40: "Writing the file", 41: "Writing the file", 45: "Writing the file",
                        46: "Writing the file", 47: "Writing the file", 48: "Writing the file", 49: "Writing the file", 50: "Writing the file",
                        59: "Writing the file", 62: "Converting to MKV", 63: "Converting to MKV", 64: "Converting to MKV",
                        65: "Writing the file", 66: "Writing the file", 67: "Writing the file", 68: "Writing the file",
                        70: "Converting to MKV", 71: "Converting to MKV"},
           "actions": {5: "Replacing the file", 8: "Replacing the file", 10: "Replacing the file", 11: "Replacing the file",
                       15: "Replacing the file", 16: "Replacing the file", 19: "Replacing the file"},
           "sub_lines": {1: "Writing the file", 4: "Writing the file", 5: "Writing the file", 6: "Writing the file",
                         9: "Writing the file", 12: "Finding the shift", 13: "Testing the fix", 14: "Testing the fix",
                         15: "Writing the file", 16: "Writing the file", 20: "Writing the file", 22: "Testing the fix",
                         29: "Finding the shift", 30: "Finding the shift", 31: "Finding the shift", 32: "Finding the shift",
                         35: "Writing the file", 37: "Finding the shift", 38: "Finding the shift", 39: "Finding the shift",
                         40: "Testing the fix", 41: "Testing the fix", 42: "Finding the shift", 43: "Finding the shift",
                         44: "Finding the shift", 45: "Finding the shift", 46: "Finding the shift", 47: "Finding the shift",
                         48: "Finding the shift", 49: "Finding the shift", 50: "Finding the shift", 51: "Finding the shift",
                         52: "Finding the shift", 53: "Finding the shift", 54: "Finding the shift", 56: "Writing the file", 57: "Writing the file",
                         58: "Writing the file", 59: "Writing the file", 61: "Testing the fix", 64: "Writing the file", 71: "Testing the fix",
                         72: "Finding the shift", 73: "Writing the file", 74: "Writing the file", 75: "Writing the file",
                         76: "Writing the file"}}


def test_every_alert_code_has_its_step():
    """Each finding kind, action code and subtitle sentence code names its step, so a new alert kind cannot skip the
    Stopped at field. A step is a name of FIX_STEPS, None for no fix tried, or a function of the facts."""
    assert set(h.FINDING_STEPS) == set(h.FINDINGS) and set(h.ACTION_STEPS) == set(h.ACTIONS) and set(h.LINE_STEPS) == set(h.SUB_LINES)
    assert all(v is None or v in h.FIX_STEPS or callable(v) for m in (h.FINDING_STEPS, h.ACTION_STEPS, h.LINE_STEPS) for v in m.values())
    assert 4 <= len(h.FIX_STEPS) <= 7 and set(h.CHECKS) == {"hook", "deep_analysis", "recheck", "backfill", "check", "backfill_job", "check_job", "worker", "burn_in",
                                                          "whole_file"}


def test_each_alert_names_the_step_where_its_fix_stopped():
    """Owner 2026-10-05: "it would be nice if the notification would tell you in which stage did it fail". A doubt, a
    check that only reports, a fix a setting turned off, a fix that worked and a dry run name no step."""
    got = {(g, i): h.stopped_at(f, "done") for g, i, f in every_alert()}
    want = {(g, i): STOPPED[g].get(i) for g, i, _ in every_alert()}
    assert got == want, {k: (got[k], want[k]) for k in got if got[k] != want[k]}
    assert all(h.stopped_at(f, "planned") is None for *_, f in every_alert())


@pytest.mark.parametrize("lines, want", [
    ([dict(LIVE, hearing_stopped=True)], "Hearing the speech"),
    ([dict(LIVE, flags_off=False)], None),
    ([{"code": "off", "track": "s1", "why": "x", "unfixed": 2.0, "would": {"offset": 2.0, "rate": "1/1"}}], None),   # the layout fix alerts only
    ([{"code": "sidecar", "name": "F.en.srt", "why": "x", "kept": None, "left": "KEEP_ORIGINALS_DAYS is 0, so the original could not be kept"}],
     None),
    ([{"code": "sidecar_left", "name": "F.en.srt", "why": "x", "left": "[Errno 13] Permission denied", "action": "retime"}], "Writing the file"),
    ([{"code": "check_times", "track": "s1", "why": "x", "fix": {"offset": 2.0, "rate": "1/1"}},
      {"code": "not_retimed", "tracks": ["s2"], "result": "subtitle remux failed: mkvmerge exited 2", "block": None},
      {"code": "off", "track": "s3", "ref": None, "why": "x", "offsets": [1.0, 3.0], "unfixed": None}], "Finding the shift\nWriting the file"),
    # a moved part that left lines at its edge stopped at finding their shift
    ([{"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": None, "unfixed": -1.0, "edges": [[846.0, -1.0, 4]], "still": [], "moved": 30}],
     "Finding the shift"),
    # a whole-file timing that judged nothing stopped at the hearing
    ([{"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": None, "unfixed": -0.68, "unheard": True}], "Hearing the speech")])
def test_a_subtitle_alert_names_the_steps_of_its_sentences_in_job_order(lines, want):
    """Each subtitle counts at the furthest step its sentences name, so one track shows one step. Other subtitles may
    add theirs, one a line, in job order."""
    assert h.stopped_at({"kind": "subtiming", "lines": lines}, "done") == want


def test_the_stage_fields_say_no_internal_word_and_give_no_advice():
    """The field names and values are plain words. The steps face the instruction test too. The field name and the
    check names are nouns, as "Import check", where "Import" names the event and asks nothing of the viewer."""
    assert not [s for s in ("Check", "Stopped at", *h.CHECKS.values(), *h.FIX_STEPS) if INTERNAL.search(s)]
    assert not [s for s in h.FIX_STEPS if INSTRUCTION.search(s)]


# A deep analysis that found no shift to test, a failed rewrite, and a doubt
NO_FIT = {"kind": "subtiming", "lines": [{"code": "off", "track": "s1", "ref": None, "why": "x", "offsets": None, "unfixed": 2.8}]}
REWRITE = {"kind": "subtiming", "lines": [{"code": "not_retimed", "tracks": ["s1"], "block": None,
                                           "result": "subtitle remux failed: an event of the extracted text is not in the track"}]}


@pytest.mark.parametrize("source, finding, check, step", [
    ("hook", DOUBT, "Import check", None), ("deep_analysis", NO_FIT, "Deep analysis", "Testing the fix"),
    ("recheck", REWRITE, "Recheck", "Writing the file"), ("backfill", FINDINGS[16][0], "Command line run", "Converting to MKV"),
    (None, DOUBT, None, None)])
def test_an_alert_names_its_check_and_step_beside_each_other_above_the_item(source, finding, check, step):
    """The owner's design: two inline fields under the text and above the item, Check and Stopped at. An alert whose
    fix never ran shows only Check. A record with no source shows neither and still posts."""
    rec = decision(**({"source": source} if source else {}), findings=[finding])
    if not source:
        del rec["source"]
    (e,) = h.render(rec, "embed")
    item = {"name": "Film A (1979)", "value": "Film A.mkv", "inline": False}
    assert e["fields"] == [{"name": "Check", "value": check, "inline": True}] * bool(check) + \
        [{"name": "Stopped at", "value": step, "inline": True}] * bool(step) + [item]


OFF_LINE = {"code": "off", "track": "s3", "ref": "s1", "why": "x", "offsets": [1.0, 3.0], "unfixed": None}
FAILED = "subtitle remux failed: the packet data of stream subtitle 8 (subrip) differ"   # a proof refusal of the remux
SKIPPED = "subtitle remux skipped, hardlinked"
BLOCKED = "subtitle remux skipped, the bytes past the Segment end start another Matroska file"   # no remux ran


@pytest.mark.parametrize("result, apply, title, first", [
    (FAILED, True, "Rewrite failed", "need new times"), (SKIPPED, True, "Subtitles out of sync", "are out of sync"),
    (FAILED, False, "Subtitles out of sync", "are out of sync"), (BLOCKED, True, "Subtitles out of sync", "are out of sync"),
    ("subtitle remux failed, the original changed: x", True, "Subtitles out of sync", "are out of sync")])
def test_a_timing_alert_whose_rewrite_failed_says_so_in_its_title_and_first(result, apply, title, first):
    """A tester's apply found new times for two tracks, and the remux that wrote them failed its proof. Its alert was
    titled "Subtitles out of sync". A failed rewrite now gives the title "Rewrite failed", and its sentence comes first.
    A skip names its own reason under the old title, and a dry run plans the remux."""
    nr = {"code": "not_retimed", "tracks": ["s4", "s5"], "result": result, "block": None if apply else {"code": "remux"}}
    f = {"kind": "subtiming", "lines": [OFF_LINE, nr]}
    tracks = [track("s1"), track("s3", lang="spa"), track("s4"), track("s5")]
    (e,) = h.render(decision(apply=apply, findings=[f], tracks=tracks), "embed")
    assert e["title"] == title and first in e["description"].split("\n")[0], e
    assert sorted(e["description"].split("\n")) == sorted(h.render(decision(apply=apply, findings=[dict(f, lines=[nr, OFF_LINE])], tracks=tracks),
                                                                  "embed")[0]["description"].split("\n"))   # the same sentences
    (one,) = h.render(decision(findings=[dict(f, lines=[nr])], tracks=tracks), "embed")
    assert one["title"] == ("Rewrite failed" if result == FAILED else "Subtitles out of sync")
    if result in (FAILED, SKIPPED):
        assert one["description"] == ("**Subtitle tracks 4 and 5 (English)** need new times, but " + (
            "rewriting the file failed" if result == FAILED else "the fix failed, because the file has another hard link, such as the download client's copy")
            + ". The original file was not changed.")


@pytest.mark.parametrize("source, check", [("worker", "Worker start"), ("backfill", "Command line run")])
def test_a_stopped_conversion_names_the_check_that_found_it(source, check):
    """The worker reports a conversion a stopped run left when it starts, and a --convert run does too. No import found
    it. A conversion that finished waits only for the app to take the new file, so it stopped at that swap."""
    for state, step in (("held", "Converting to MKV"), ("converted", "Replacing the file")):
        (e,) = h.render(decision(source=source, findings=[dict(FINDINGS[16][0], state=state)]), "embed")
        assert [(f["name"], f["value"]) for f in e["fields"][:2]] == [("Check", check), ("Stopped at", step)]


DRIFT = {"rate": "1001/1000", "offset": -0.11}   # a DVD subtitle that drifts, about 1.3 s late by the end of a 23-minute episode


@pytest.mark.parametrize("fix, want", [
    ({"rate": "1001/1000", "offset": 0.02}, "are in sync at the start and about 1.4 s late by the end"),
    ({"rate": "1000/1001", "offset": 1.38}, "are about 1.4 s late at the start and in sync by the end"),
    ({"rate": "1000/1001", "offset": 1.33}, "are about 1.3 s late at the start and in sync by the end"),   # 0.049 s early by the end
    ({"rate": "1000/1001", "offset": 1.44}, "are about 1.4 s late at the start and about 0.1 s late by the end")])   # 0.061 s
def test_an_offset_under_a_twentieth_of_a_second_reads_in_sync(fix, want):
    """A copy reviewer: "about 0.0 s late at the start" says nothing. An offset under IN_SYNC reads "in sync" at the start
    and at the end, in the check alert, the layout alert and the change post."""
    line = {"code": "check_times", "track": "s1", "why": "x", "fix": fix, "duration": 1380}
    want_all = f"The English subtitles (track 1) {want}. SUBTITLES is set to check, so they were left as they are."
    assert h.unmarked(h.sub_line(line, "done", LANGS)) == want_all
    would = {"code": "off", "track": "s1", "ref": None, "why": "x", "unfixed": fix["offset"], "would": fix, "duration": 1380}
    said = h.unmarked(h.sub_line(would, "done", LANGS))
    assert "0.0 s" not in said and ("in sync" in said) == ("in sync" in want), said
    rec = dict(decision(), file_duration=1380, tracks=[{"i": "s1", "lang": "eng"}], subremux={"done": True, "fixed": ["s1"]},
               subtime={"s1": {"verdict": "match", "timing": {"fix": fix, "why": "x"}}})
    assert h.unmarked(h.retime_change(rec, {"moved": set()})[1]).startswith(f"The English subtitles (track 1) {want.replace('are', 'were', 1)}")


def test_a_drift_says_where_it_starts_and_where_it_ends():
    """A copy reviewer: "about 0.1 s early at the start and drifted over time" hid a drift of more than a second. The
    sentence names the offset at the end of the file too, from the fix and the length of the file."""
    assert h.at_end(DRIFT, 1380) == pytest.approx(1.27) and h.at_end({"rate": "1/1", "offset": 2.0}, 1380) is None
    line = {"code": "check_times", "track": "s1", "why": "x", "fix": DRIFT, "duration": 1380}
    assert h.unmarked(h.sub_line(line, "done", LANGS)) == ("The English subtitles (track 1) are about 0.1 s early at the start and about "
                                                           "1.3 s late by the end. SUBTITLES is set to check, so they were left as they are.")
    would = {"code": "off", "track": "s1", "ref": None, "why": "x", "unfixed": -0.11, "would": DRIFT, "duration": 1380}
    assert h.unmarked(h.sub_line(would, "done", LANGS)) == ("The English subtitles (track 1) seem about 0.1 s early against the speech at the "
                                                            "start and about 1.3 s late by the end. They were left as they are.")
    rec = dict(decision(), file_duration=1380, tracks=[{"i": "s1", "lang": "eng"}], subremux={"done": True, "fixed": ["s1"]},
               subtime={"s1": {"verdict": "match", "timing": {"fix": DRIFT, "why": "x"}}})
    assert h.unmarked(h.retime_change(rec, {"moved": set()})[1]) == ("The English subtitles (track 1) were about 0.1 s early at the start and "
                                                                    "about 1.3 s late by the end. Retimed them to match the speech.")


def test_an_alert_with_both_stage_fields_fits_the_embed_limit(monkeypatch):
    """The fields count toward Discord's limit. The cut takes the longest value, the item's, so the check and the step
    stay whole."""
    long = decision(source="deep_analysis", label="Film " + "A" * 300, path="/m/" + "F" * 3000 + ".mkv", findings=[REWRITE])
    size = lambda e: len(e["title"]) + len(e["description"]) + len(e["footer"]["text"]) + sum(len(f["name"]) + len(f["value"]) for f in e["fields"])
    for limit in (h.EMBED_MAX, 1500):
        monkeypatch.setattr(h, "EMBED_MAX", limit)
        (e,) = h.render(long, "embed")
        assert size(e) <= limit and e["fields"][:2] == [{"name": "Check", "value": "Deep analysis", "inline": True},
                                                        {"name": "Stopped at", "value": "Writing the file", "inline": True}]
        assert all(f["value"].endswith("…") for f in e["fields"][2:]), e["fields"]


def test_a_cut_description_ends_at_a_whole_line_with_an_ellipsis():
    """Arc's Jumper (2008) alert, 2026-11-05: 20 subtitle tracks out of sync ran past 2000 characters, and the cut fell
    inside a bold span. The cut keeps whole lines and says "…". One long line is cut at a word with its bold closed."""
    text = " ".join(f"The {h.bold(f'Track{n} subtitles (track {n})')} are out of sync by different amounts, "
                    f"{h.bold('between 4.9 s late and 7.1 s early')}. One shift can't fix that, so they were left as they are." for n in range(20))
    desc = h.embed("radarr", "Subtitles out of sync", text, "amber", [], footer="x")["description"]
    assert len(desc) <= 2000 and desc.endswith(".\n…") and all(x.count("**") % 2 == 0 for x in desc.splitlines()), desc
    line = h.clipped(h.markdown(h.bold("between 4.9 s late " * 20)), 50)
    assert len(line) <= 50 and line.endswith("late**…") and line.count("**") == 2, line
    assert not h.clipped(h.escaped("_" * 600), 100).endswith("\\…")   # a cut escape leaves no lone backslash


# A tester's alert of 2026-12-12: three subtitle tracks out of sync on a deep analysis. The tracks are made up.
SYNC_TRACKS = [track("s1", "sdh", "English SDH"), track("s5", "full", "Spanish (Latin American)", lang="spa"), track("s9", lang="dut"),
               track("s10", lang="nor")]
OUT_OF_SYNC = [{"code": "off", "track": "s10", "ref": "s1", "offsets": [-0.02, -38.0]}, {"code": "off", "track": "s5", "ref": "s1", "offsets": [0.1, -37.9]},
               {"code": "off", "track": "s9", "ref": "s1", "offsets": [0.0, -37.8]}]
VS = "compared with the {}English SDH subtitles (track 1){} by different amounts in different parts of the file"
SHIFT = "One shift can't fix that, so they were left as they are."


def test_an_alert_of_several_tracks_gives_each_track_a_bullet():
    """A tester asked for bullet points in long alerts, 2026-12-12. Owner 2026-12-19: when an alert names two tracks or
    sidecars or more, each one is a bullet with all its sentences. An alert of one keeps the text of 2.27.0, and the
    decision log stays plain."""
    rec = decision(source="deep_analysis", tracks=SYNC_TRACKS, findings=[{"kind": "subtiming", "lines": OUT_OF_SYNC}])
    vs = VS.format("**", "**")
    assert h.render(rec, "embed")[0]["description"] == (
        f"- The **Norwegian subtitles (track 10)** are out of sync {vs}, **up to 38.0 s early**. {SHIFT}\n"
        f'- The **Spanish subtitles (track 5, "Spanish (Latin American)")** are out of sync {vs}, **between 0.1 s late and 37.9 s early**. {SHIFT}\n'
        f"- The **Dutch subtitles (track 9)** are out of sync {vs}, **up to 37.8 s early**. {SHIFT}")
    vs = VS.format("", "")
    assert h.render(rec, "log")["alerts"] == [   # as 2.27.0
        f"subtiming: The Norwegian subtitles (track 10) are out of sync {vs}, up to 38.0 s early. {SHIFT} The Spanish subtitles (track 5, "
        f'"Spanish (Latin American)") are out of sync {vs}, between 0.1 s late and 37.9 s early. {SHIFT} The Dutch subtitles (track 9) are out '
        f"of sync {vs}, up to 37.8 s early. {SHIFT}"]
    one = lambda lines: h.render(dict(rec, findings=[{"kind": "subtiming", "lines": lines}]), "embed")[0]["description"]
    assert one(OUT_OF_SYNC[:1]) == f"The **Norwegian subtitles (track 10)** are out of sync {VS.format('**', '**')}, **up to 38.0 s early**. {SHIFT}"
    assert one([{"code": "check_flash", "track": "s9", "median": 0.25}]) == (   # as 2.27.0, one sentence a line
        "The **Dutch subtitles (track 9)** flash by too fast to read.\nHalf the lines show for 0.25 s or less.\nSUBTITLES is set to check, so they "
        "were left as they are.")


def test_a_cut_list_keeps_whole_bullets():
    """A list over 2000 characters keeps its whole bullets, and a line "…" ends it. A bullet that alone runs past the cut
    is cut at a word, with its bold span closed."""
    lines = [dict(OUT_OF_SYNC[0], track=f"s{n}") for n in range(2, 30)]
    (e,) = h.render(decision(tracks=[track(f"s{n}", lang="nor") for n in range(1, 30)], findings=[{"kind": "subtiming", "lines": lines}]), "embed")
    body = e["description"].split("\n")
    assert len(e["description"]) <= 2000 and len(body) > 3 and body[-1] == "…", e["description"]
    assert all(x.startswith("- The **Norwegian subtitles (track ") and x.endswith(SHIFT) and x.count("**") == 6 for x in body[:-1]), body
    cut = h.clipped(h.markdown(h.per_item([h.bold("early " * 400), "Two."])), 100)
    assert len(cut) <= 100 and cut.startswith("- **early ") and cut.endswith("early**…") and cut.count("**") == 2, cut


@pytest.mark.parametrize("title", ["- Signs", "* Songs", "+ Songs", "# Heading", "## Heading", "-# Small", "> Quote", "1. Intro", "12) Intro"])
def test_a_title_or_a_file_name_stays_inside_its_bullet(title):
    """A track title and a sidecar name come from the release. Each stays inside its bullet, so it never starts a list
    item, a heading or a quote. A line break in a name stays inside its bullet too."""
    lines = [{"code": "check_flash", "track": "s1", "median": 0.25}, {"code": "check_flash", "track": "s2", "median": 0.25},
             {"code": "sidecar", "name": f"{title}.srt", "why": "x", "kept": "/k"}, {"code": "sidecar", "name": f"x\n{title}.srt", "why": "x", "kept": "/k"}]
    rec = decision(tracks=[track("s1", name=title), track("s2", "sdh", name=f"x\n{title}")], findings=[{"kind": "submatch", "lines": lines}])
    desc = h.render(rec, "embed")[0]["description"]
    assert [x[:6] for x in desc.split("\n")] == ["- The "] * 4, desc
    assert desc.count(f"{title}.srt") == 2 and "(track 1, " in desc, desc


# (finding, its count of items) of each alert kind that can name two tracks or sidecars or more, see report.per_item()
TWO_ITEMS = [
    ({"kind": "submatch", "lines": [{"code": "removed", "track": "s1", "why": "x", "kept": "/k/F.mkv"}, {"code": "layout", "track": "s2"}]}, 2),
    ({"kind": "subtiming", "lines": OUT_OF_SYNC}, 3),
    ({"kind": "subtitle", "tracks": [{"track": "s1", "codec": "S_HDMV/PGS", "end": 7200.0, "streams": 6873.9},
                                     {"track": "s3", "codec": "S_TEXT/ASS", "end": 7300.0, "streams": 6873.9}]}, 2),
    ({"kind": "sublang", "mismatch": ["subtitle track 1 is tagged English, but its text reads as Romanian",
                                      "subtitle track 3 is tagged English, but its text reads as Dutch"], "muted": ["s1 x", "s3 x"]}, 2),
    ({"kind": "unreadable", "container": "AVI", "kept": "/k/F.avi", "tracks": {"s2": {"lang": "per", "sidecar": "F.per.broken-encoding.srt.txt"},
                                                                               "s3": {"lang": "pol", "sidecar": "F.pol.broken-encoding.srt.txt"}}}, 2),
    ({"kind": "unreadable", "container": "AVI", "tracks": {"F.es.srt": {"unread": "mkvmerge drops 2 of its cues"}, "F.hr.srt": {"unread": True},
                                                           "F.1.srt": {"unread": "mkvmerge stops reading F.1.srt at line 7"}}}, 3),
    ({"kind": "unreadable", "kept": "/k/F.mkv", "tracks": {"F.pl.srt": {"sidecar": "F.pl.broken-encoding.srt.txt"}, "s2": {"lang": "per", "sidecar": "x.txt"}},
      "repaired": [{"code": "repaired", "tracks": ["s1"], "kept": "/k/F.mkv"}]}, 3),
    ({"kind": "unreadable", "container": "AVI", "tracks": {"F.es.srt": {"unread": "mkvmerge drops 2 of its cues"}},
      "remux": {"kind": "unreadable", "tracks": {"s2": {"lang": "per", "sidecar": "x.txt"}}}}, 2),
    (next(f for f, t, *_ in FINDINGS if t == "Track change failed" and f["error"].startswith("read-only")), 3),   # see report.failed_edit()
    (next(f for f, *_ in FINDINGS if f["kind"] == "edit" and len(f.get("planned") or ()) == 2 and f["error"].startswith("VERIFY")), 2),
]


@pytest.mark.parametrize("f, n", TWO_ITEMS, ids=lambda x: x["kind"] if isinstance(x, dict) else str(x))
def test_every_alert_kind_of_several_items_lists_them_in_the_same_words(f, n):
    """Each item is a bullet. The words and their order stay those of 2.27.0, and the decision log has no bullets."""
    text = h.texts(f, "done", LANGS, marked=True)[0]
    md, before = h.markdown(text), h.markdown(text.replace(h.ITEM, ""))   # before: the layout of 2.27.0
    assert sum(x.startswith("- ") for x in md.split("\n")) == n, md
    assert md.replace("\n- ", " ").removeprefix("- ").split() == before.split(), md
    assert h.ITEM not in h.texts(f, "done", LANGS)[0] and h.ITEM not in h.alert_line(f, "done", LANGS)
    if f.get("container"):   # a blank line parts the list from the sentences around it
        assert md.startswith("Converted the AVI file to MKV.\n") and "\n\n- " in md and "  " not in h.unmarked(text), md
    if f.get("kept"):
        assert f"\n\nThe original file is kept at {f['kept']}." in md, md


def test_only_the_kinds_of_several_items_hold_items():
    """A golden of any other kind holds no item, so its embed keeps the layout of 2.27.0."""
    held = {f["kind"] for f, *_ in FINDINGS if h.ITEM in h.texts(f, "done", LANGS, marked=True)[0]}
    assert held <= {f["kind"] for f, _ in TWO_ITEMS} and all(h.texts(f, t, LANGS, marked=True)[0].count(h.ITEM) % 2 == 0
                                                         for f, *_ in FINDINGS for t in h.TENSES)


def test_a_change_post_names_no_check_and_no_step(sent, settings):
    """Change posts stay as they were: the item field alone."""
    settings(notification_posts=h.post_names("all"))
    changed()
    assert sent and all([f["name"] for f in e["fields"]] == ["Film A (1979)"] for e in sent)


SHOW_ALPHA = {"kind": "episode", "imported": [["S01E02", "Overnight"]], "said": "the release name", "title": "Anxious Times at Show Alpha",
              "names": "S01E03"}
ALPHA_FILE = "Show Alpha (2023) - s01e02 - Overnight - WEBDL-720p.mkv"
TV, MOVIES = "https://tv.media-host.test", "https://movies.media-host.test"   # made-up bases, an https proxy per app


def show_alpha(**kw):
    return decision(app="sonarr", label="Show Alpha (2023) S01E02", path=f"/media/{ALPHA_FILE}", ids={"slug": "show-alpha-2023"},
                    findings=[SHOW_ALPHA], **kw)


PLAIN_FIELD = [IMPORT, {"name": "Show Alpha (2023) S01E02", "value": ALPHA_FILE, "inline": False}]   # the fields with no link


@pytest.mark.parametrize("app, label, slug, finding, base, url", [
    ("sonarr", "Show Alpha (2023) S01E02", "show-alpha-2023", SHOW_ALPHA, TV, f"{TV}/series/show-alpha-2023"),
    ("radarr", "Film A (1979)", "90001", {"kind": "language", "want": "English", "has": ["por"]}, MOVIES + "/", f"{MOVIES}/movie/90001")])
def test_an_alert_links_the_item_to_its_page_in_the_app(settings, app, label, slug, finding, base, url):
    """The owner asked for a link to the item in its app. The field shows the item's name as a link above the file,
    with a blank name, because Discord shows no link in a field name. The decision line, the logfmt line and the CLI
    line stay plain."""
    settings(**{app: {"link": base}})
    rec = decision(app=app, label=label, path=f"/media/{ALPHA_FILE}", ids={"slug": slug}, findings=[finding])
    (e,) = h.render(rec, "embed")
    assert e["fields"] == [IMPORT, {"name": "​", "value": f"[{label}]({url})\n{ALPHA_FILE}", "inline": False}]
    plain = json.dumps(h.render(rec, "log")["alerts"]) + h.render(rec, "logfmt") + h.render(rec, "cli")
    assert "](" not in plain and "http" not in plain


def test_an_empty_link_setting_gives_no_link_whatever_the_app_url(settings):
    """Owner: the connection URL may not be the address a browser opens, as behind a reverse proxy or in Docker. So
    only <KEY>_LINK makes a link."""
    settings(sonarr={"url": TV, "link": ""})
    assert h.render(show_alpha(), "embed")[0]["fields"] == PLAIN_FIELD


@pytest.mark.parametrize("base, url", [
    ("http://admin:pa55-0123456789@sonarr.lan:8989/base/?apikey=k3y-0123456789#top", "http://sonarr.lan:8989/base/series/show-alpha-2023"),
    ("http://[FE80::1]:8989", "http://[fe80::1]:8989/series/show-alpha-2023"),
    ("https://TV.media-host.test/a b(1)", "https://tv.media-host.test/a%20b%281%29/series/show-alpha-2023"),
    ("sonarr.lan:8989", None), ("ftp://sonarr.lan/", None), ("http://[sonarr", None), ("http://admin@:8989", None),
    ("http://host:99999/", None), ("http://ho)st/", None), ("http://ho st/", None),
    ("http://admin:8989/pa55@sonarr.lan/", None), ("http://admin:pa#55@sonarr.lan/", None), ("http://admin:pa?55@sonarr.lan/", None)])
def test_a_link_keeps_only_a_clean_host_port_and_path(settings, base, url):
    """The link never holds a user, a password, a query or a fragment. A password with a "/", "#" or "?" moves the "@"
    out of the host part, and such a base gives no link. A host with other characters gives no link. A base that gives no
    link leaves the field as before, and the alert still renders."""
    settings(sonarr={"link": base})
    (e,) = h.render(show_alpha(), "embed")
    assert e["fields"] == ([IMPORT, {"name": "​", "value": f"[Show Alpha (2023) S01E02]({url})\n{ALPHA_FILE}", "inline": False}] if url
                           else PLAIN_FIELD)
    assert not [x for x in ("admin", "pa55", "k3y", "apikey", "top") if x in json.dumps(e)]


def test_an_item_with_no_slug_alerts_as_before(monkeypatch, settings):
    """An error record, or an item whose app lookup failed, has no slug. Its alert has no link and still posts."""
    settings(radarr={"link": MOVIES})
    sent = []
    monkeypatch.setattr(h, "post", lambda app, name, emb: sent.append(emb) or "sent")
    monkeypatch.setattr(h.store, "add", lambda *a: True)
    for ids in (None, {}, {"slug": None}, {"slug": ""}):
        rec = decision(**({} if ids is None else {"ids": ids}), findings=[{"kind": "language", "want": "English", "has": ["por"]}])
        assert h.alert_findings(rec, 1) == ["sent"]
        assert sent.pop()["fields"] == [IMPORT, {"name": "Film A (1979)", "value": "Film A.mkv", "inline": False}]


def test_a_title_with_markdown_and_brackets_keeps_its_link_whole(settings):
    """A ")" or "]" in a title never ends the link early. The slug is percent-encoded. A title with markdown, or whose
    brackets do not pair, shows as plain text with a link to the app after it, see
    test_a_title_keeps_its_link_only_where_discord_shows_it_as_written()."""
    settings(radarr={"link": MOVIES})
    label = "Who Moved Otto [Otter] (1988) :)"
    e = h.render(decision(label=label, path="/m/Otto_Otter.mkv", ids={"slug": "otto (1988) [x]/y"}), "embed")[0]
    assert e["fields"] == [IMPORT, {"name": "​", "value": f"[Who Moved Otto [Otter] (1988) :)]({MOVIES}/movie/"
                                                       "otto%20%281988%29%20%5Bx%5D%2Fy)\nOtto\\_Otter.mkv", "inline": False}]
    for label in ("Foo [ Bar (2001)", "Foo ] Bar [ (2001)", "Foo [[ Bar ] (2001)"):
        e = h.render(decision(label=label, path="/m/Foo.mkv", ids={"slug": "1"}), "embed")[0]
        assert e["fields"] == [IMPORT, {"name": "​", "value": f"{label} ([Radarr]({MOVIES}/movie/1))\nFoo.mkv", "inline": False}]
    assert h.markdown(f'Two. Lines. {h.link("Dr. Robo S01E01", "http://h/series/dr-robo", "sonarr")}: OK') == \
        "Two.\nLines.\n[Dr. Robo S01E01](http://h/series/dr-robo): OK"   # a link span never breaks at a full stop


LONG = "/mnt/media/tv/Kid Show (2001) {tvdb-1}/Specials/Kid Show (2001) - S00E11 - It's a Long Winter Holiday Special! [SDTV][WMA 2.0][DivX].avi"
TMP = f"{os.path.dirname(LONG)}/{h.CFG.hide_dir}/.{os.path.basename(LONG)}{h.REPACK_TMP.decode()}"
VORBIS = "track 1: Invalid Vorbis headers in AVI audio track"


@pytest.mark.parametrize("text, shown", [
    (f"mkvmerge exited 2: Error: '{LONG}' {VORBIS}.", f"mkvmerge exited 2: {VORBIS}"),
    (f"mkvmerge exited 2: Warning: '{LONG}' track 1: x.\nError: '{LONG}' {VORBIS}.", f"mkvmerge exited 2: {VORBIS}"),   # the warnings go
    (f"mkvmerge exited 2: {f"Error: '{LONG}' {VORBIS}."[-120:]}", f"mkvmerge exited 2: {VORBIS}"),   # an earlier cut took the start of the path
    (f"mkvmerge exited 2: Error: '{os.path.dirname(LONG)}/Kid Show.en.srt' track 0: x.", "mkvmerge exited 2: 'Kid Show.en.srt' track 0: x"),
    (f"mkvmerge exited 2: Error: The file '{TMP}' could not be opened for writing: open file error.",
     "mkvmerge exited 2: The file could not be opened for writing: open file error"),
    ('mkvmerge exited 2: {\n  "errors": [\n    "The file \'' + LONG + '\' could not be opened for reading: open file error.\\n"\n  ],\n  "warnings": []\n}',
     "mkvmerge exited 2: The file could not be opened for reading: open file error"),
    (f"mkvpropedit exited 2: Error: The file '{TMP}' is not a Matroska file or it could not be found.",
     "mkvpropedit exited 2: The file is not a Matroska file or it could not be found"),
    (f"mkvextract exited 2: Error: The file '{LONG}' could not be opened for reading: open file error.",
     "mkvextract exited 2: The file could not be opened for reading: open file error"),
    (f"ffmpeg exited 183: {LONG}: Invalid data found when processing input", "ffmpeg exited 183: Invalid data found when processing input"),
    (f"ffmpeg exited 1: Error opening input file {LONG}.\nError opening input files: Permission denied",
     "ffmpeg exited 1: Error opening input file. Error opening input files: Permission denied"),
    (str(subprocess.TimeoutExpired(["ionice", "-c3", "nice", "-n", "19", "ffmpeg", "-nostdin", "-i", LONG], 600)), "ffmpeg did not finish in time"),
    (f"[Errno 28] No space left on device: '{TMP}'", "[Errno 28] No space left on device"),
    ("the packet data of stream audio 1 (mp3) differ", "the packet data of stream audio 1 (mp3) differ"),
])
def test_a_tool_error_in_an_alert_gives_its_reason_without_the_path(text, shown):
    """The path of a library file filled the alert, so the reason after it was cut. The alert names the file already."""
    assert h.tool_error(text, LONG) == shown and h.tool_error(h.tool_error(text, LONG), LONG) == shown


def test_a_long_tool_error_is_cut_at_a_word():
    """An error past the limit ends with a whole word and "…", and the sentence gets no full stop after it."""
    got = h.tool_error("mkvmerge exited 2: " + "unsupported " * 60, LONG)
    assert got.endswith(" unsupported…") and len(got) <= h.ERROR_MAX and h.error_sentence(got) == f"M{got[1:]}" and h.error_sentence("x") == "X."


def test_an_edit_error_keeps_its_reason_after_a_long_path():
    """A library record: the path pushed the reason of mkvpropedit past the cut at 150 characters. The path becomes the
    file's name, cut as far as needed."""
    path = "/mnt/media/tv/Kid Show/Season 3/Kid Show - s03e51-e52 - Tower of the Glens + KS Rover Vs. Moped - WEBDL-1080p.mkv"
    got = h.short_error(f"mkvpropedit failed: Error: The file '{path}' is not a Matroska file or it could not be found.", path)
    assert got == ("mkvpropedit failed: Error: The file 'Kid Show - s03e51-e52 - Tower of the Glens + KS Rover Vs. Mope…' is not a Matroska "
                   "file or it could not be found.") and len(got) == 150
    assert h.short_error("mkvpropedit failed: x", path) == "mkvpropedit failed: x" and h.short_error("y" * 200, path) == "y" * 150


def test_a_tmdb_failure_shows_in_the_footer_of_a_language_alert_only():
    """The footer names TMDB only when its language check did not run, and only on the alerts that check bears on."""
    language, audio = h.render(decision(tmdb="tmdb_unavailable"), "embed")
    assert language["footer"]["text"] == "TMDB didn't answer, so its language check was skipped · arr-media-guard on host1"
    assert audio["footer"]["text"] == "arr-media-guard on host1"
    assert h.render(decision(tmdb="no_record"), "embed")[0]["footer"]["text"].startswith("TMDB has no record of this item, so")


def test_a_subtitle_alert_names_each_track_by_its_language_before_any_remux():
    """A removal moves the later tracks up one place. The sentences name the places the check saw, so the languages come
    from the tracks before the remux."""
    lines = [{"code": "removed", "track": "s1", "why": "x", "by": "hook", "kept": "/k/F.mkv"}]
    rec = decision(findings=[{"kind": "submatch", "lines": lines}], tracks=[{"i": "s1", "lang": "eng"}],
                   subremux={"tracks_before": [{"i": "s1", "lang": "spa"}, {"i": "s2", "lang": "eng"}]})
    assert h.render(rec, "embed")[0]["description"].startswith("The **Spanish subtitles (track 1)** don't match")
    assert h.render(dict(rec, subremux={}), "log")["alerts"][0].startswith("submatch: The English subtitles (track 1) don't match")


# A sentence that tells the viewer what to do. The alerts say what is wrong and what the program did.
INSTRUCTION = re.compile(r"(^|[.!?] )(Check|Fix|Set|Add|Replace|Raise|Rescan|Play|Import|Pick|Free|Make|Create|Run|Delete|Move)\b|\bby hand\b")
# The words a viewer never needs: the program's own names for its steps, and the file's internals
INTERNAL = re.compile(r"\b(hook|sweep|fitted line|header|container|events?|cues?|S_TEXT/\w+|SubRip|Matroska|[as]\d+|remux\w*|proof|points?|"
                      r"hunter|keep link)\b|--force", re.I)


def hunter_posts():
    """The titles and sentences of the subtitle hunter's posts, read from arr_subhunt.py: each text that replace() and
    restore() return, and each title and text that hunt() posts. A placeholder reads as {}, and a part of an f-string
    counts in its whole."""
    tree = ast.parse(open(os.path.join(ROOT, "arr_subhunt.py")).read())
    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    text = lambda n: "".join(x.value if isinstance(x, ast.Constant) else "{}" for x in n.values) if isinstance(n, ast.JoinedStr) else n.value
    words = lambda n: [text(x) for x in ast.walk(n) if isinstance(x, ast.JoinedStr) or isinstance(x, ast.Constant) and isinstance(x.value, str)]
    out = []
    for name in ("replace", "restore", "hunt"):
        for n in ast.walk(funcs[name]):
            if isinstance(n, ast.Return) and name != "hunt" or isinstance(n, (ast.Assign, ast.AugAssign)) and any(
                    getattr(t, "id", None) in ("text", "unsure", "err") for t in getattr(n, "targets", [getattr(n, "target", None)])):
                out += words(n.value)
            elif isinstance(n, ast.Call) and (getattr(n.func, "id", None) == "post" or getattr(n.func, "attr", None) == "embed"):
                out += words(n.args[0 if getattr(n.func, "id", None) == "post" else 1])
    return [x for x in dict.fromkeys(out) if " " in x and not any(x != y and x in y for y in out)]


def module_texts(name):
    """Every text with a space in it of the module file name, as a string or an f-string, with a placeholder read as {}.
    A part of an f-string counts too."""
    tree = ast.parse(open(os.path.join(ROOT, "arr_media_guard", name)).read())
    text = lambda n: "".join(x.value if isinstance(x, ast.Constant) else "{}" for x in n.values) if isinstance(n, ast.JoinedStr) else n.value
    return [t for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) or isinstance(n, ast.Constant) and isinstance(n.value, str)
            for t in [text(n)] if " " in t]


# The subtitle sentences that name why a subtitle remux did not run, see report.remux_why()
REWRITES = [x for x, *_ in SUB_LINES if x.get("result")]


def sidecar_left(tmp_path, settings, monkeypatch, errors):
    """The sidecar_left sentence of a sidecar whose new ends do not fit its text, once for each error that
    remux.set_ends() may raise, see subtitles.sidecar_fix(). Each entry keeps its error for the decision log."""
    video, side = tmp_path / "Film (2001).mkv", tmp_path / "Film (2001).en.srt"
    cues = [(10.0 + 2 * i, 10.1 + 2 * i, f"Line {i}") for i in range(30)]
    fmt = lambda t: f"00:00:{int(t):02d},{round(t * 1000) % 1000:03d}"
    side.write_text("".join(f"{i + 1}\n{fmt(a)} --> {fmt(b)}\n{t}\n\n" for i, (a, b, t) in enumerate(cues)))
    settings(keep_days=7, log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    monkeypatch.setattr(h, "originals_root", lambda p: str(tmp_path / ".kept"))
    sides = {s["name"]: s for s in h.sidecar_subs(str(video))}
    sync = {side.name: {"verdict": "match", "why": "", "timing": {"fix": None, "why": "in time"}}}
    out = []
    for error in errors:
        def refuse(*a, error=error):
            raise RuntimeError(error)
        monkeypatch.setattr(h, "set_ends", refuse)
        (e,) = h.sidecar_fix(sides, sync, True, "radarr", "sub_time", ends={side.name: h.flash_plan(cues)})
        assert (e["result"], e["error"]) == ("left", h.mask(error)[:300]) and side.read_text().startswith("1\n00:00:10,000"), e
        out.append(h.unmarked(h.sub_line({"code": "sidecar_left", "name": e["name"], "why": e["why"], "left": e["left"], "action": e["action"]},
                                         "done", LANGS)))
    return out


def test_no_alert_says_an_internal_word_or_tells_the_viewer_what_to_do(tmp_path, settings, monkeypatch):
    """Every Discord alert kind, title and text in the done tense, with every action and every subtitle sentence, says
    what is wrong in a viewer's words, and what the program did. So does every post of the subtitle hunter. A tool's
    error text passes through as it is, except the error of a subtitle remux: every text of remux.py and proof.py, as
    that error, reads "rewriting the file failed", and the decision log keeps it. So does every text of remux.py as the
    error of a sidecar whose new times do not fit its text."""
    hunter = hunter_posts()
    assert len(hunter) >= 20 and "Old file left by an earlier run" in hunter, hunter
    said = hunter + [" ".join([h.title(f)[0], *(x for x in h.texts(f, "done", LANGS) if x)]) for f, *_ in FINDINGS]
    said += [" ".join([h.title(dict(f, action=a))[0], h.texts(dict(f, action=a), "done")[1]]) for f in [{"kind": "audio", "certain": SILENT}]
             for a, *_ in ACTIONS]
    said += [h.unmarked(h.sub_line(x, "done", LANGS)) for x, *_ in SUB_LINES] + [h.unmarked(h.sub_line(x, "done")) for x, *_ in SUB_LINES]
    said += [h.unmarked(h.track_name(x["i"], x["lang"], x["i"][1:], x)) for x, _ in NAMES]   # the names of tracks, see track_name()
    errors = module_texts("remux.py") + module_texts("proof.py")
    assert len(errors) >= 100 and len(REWRITES) >= 5, (len(errors), len(REWRITES))
    rewrites = [h.unmarked(h.sub_line(dict(x, result=f"subtitle remux failed: {e}"), "done", LANGS)) for x in REWRITES for e in errors]
    plain = lambda s: re.search(r"(because|, but) rewriting the file failed\.", s) and "failed, because rewriting" not in s
    assert all(map(plain, rewrites)), [s for s in rewrites if not plain(s)][:3]
    sides = sidecar_left(tmp_path, settings, monkeypatch, module_texts("remux.py"))
    assert set(sides) == {"The subtitles in Film (2001).en.srt flash by too fast to read, but AMG didn't change them, because its new "
                          "ends do not fit its text."}, sorted(set(sides))[:3]
    said += rewrites + sides
    assert {f["kind"] for f, *_ in FINDINGS} == set(h.FINDINGS) and not [(s, INTERNAL.findall(s)) for s in said if INTERNAL.search(s)]
    assert not [s for s in said if INSTRUCTION.search(s)]


def test_the_sub_time_report_names_the_word_check():
    """The reason column of --sub-time keeps the word check's reason when the whole-file timing's replaced it, so the
    report shows why the times changed or stayed."""
    rows = {"s1": {"verdict": "match", "why": "the heard words match", "timing": {"fix": None, "why": "the whole-file timing moves 300 of 400 lines",
                                                                                 "word_check": "the cues are off by different amounts"}},
            "s2": {"verdict": "match", "why": "the heard words match", "timing": {"fix": None, "piecewise": True, "offsets": [0.0, 1.2],
                                                                                 "why": "the cues are off"}}}
    off = h.outcome("off", off=[{"at": 300.0, "to": 310.0, "lines": None, "late": 1.2, "clock": "window"}])   # see judge.outcomes()
    text = h.sub_time_report(dict(decision(result="no change"), subtime=rows, subjudge={"s2": off}), "done").splitlines()
    assert text[1].endswith("| the whole-file timing moves 300 of 400 lines; word check: the cues are off by different amounts"), text
    assert text[2].endswith("| times stay | the cues are off"), text


def test_the_cli_target_is_the_backfill_line():
    rec = decision(apply=False, result="dry run", before=[{"sel": "track:=2", "pos": "a1"}], edits=[["track:=2", 0, 1], ["track:=3", 1, 0, "flag-forced"]],
                   heard={"a1": {"lang": "eng"}, "a2": {"lang": None}}, notes=["a1 is the original"], findings=[{"kind": "language", "want": "English",
                                                                                                                  "has": ["por"]}])
    assert h.render(rec, "cli") == ("dry run      Film A (1979) | a1 1->0, track:=3 flag-forced 0->1 | heard a1 eng, a2 no answer | a1 is the "
                                    "original | ALERT language: The audio is Portuguese, but it should be English.")
    rec = {"result": "would repack: the container is MP4/QuickTime", "label": "Film B", "header_repair": {"result": "would repair header: x"},
           "subcheck": {"s1": {"verdict": "mismatch", "why": "the words differ", "windows": [{"overlap": 0.05}, {"overlap": 0.1}], "timing": None}},
           "flash": {"s2": {"lengthened": 3, "cues": 40}}, "sidecars": [{"name": "B.en.srt", "action": "move", "result": "dry run"}],
           "subremux": {"codes": ["would_remux_subtitles"], "result": "would remux subtitles: remove track 2"},
           "repack": {"forced": "the packets differ", "not_forced": "x", "forced_name": "S01E02"}, "apply": False}
    assert h.render(rec, "cli") == ("would repack: the container is MP4/QuickTime Film B | would repair header: x | subtitles s1 mismatch "
                                    "5%/10% (the words differ); s2 flashes, 3 of 40 ends lengthened; B.en.srt: move dry run | --apply would remux | "
                                    "forced, the proof refused: the packets differ | not forced: x | name forced: S01E02")
    assert "| would remux subtitles: remove track 2 |" in h.render(rec, "cli", "done")


def test_the_backfill_line_prints_each_forced_text_whole():
    """A force covers every refusal of the proof, so its text joins them all and runs past 150 characters. The line
    printed 150 and ended in a cut word."""
    forced = ("stream video 0 (mpeg1video) holds 2742 packets in the new file, 2743 in the original; "
              "stream audio 1 starts +0.000 s from the video in the new file, +0.067 s in the original")
    name = "Sonarr reads a name as other episodes: " + "; ".join(f"Show A S01E{k:02} - Part {k}.mkv reads as S00E{k:02}" for k in range(1, 6))
    rec = {"result": "repacked", "label": "Film A (1979)", "repack": {"forced": forced, "forced_name": name}}
    assert h.render(rec, "cli") == f"repacked     Film A (1979) | forced, the proof refused: {forced} | name forced: {name}"
    rec = {"result": "repack failed: x", "label": "Film A (1979)", "repack": {"not_forced": f"the last refusal in the decision log differs: {forced}"}}
    assert h.render(rec, "cli") == f"repack failed: x Film A (1979) | not forced: the last refusal in the decision log differs: {forced}"
    assert len(forced) > 150 and 150 < len(name) <= 300


def test_the_backfill_line_prints_the_whole_result_when_no_alert_says_it():
    """A skipped conversion, a dry run and a changed original post no alert, so their line is the only place that names
    the reason. The line cut it at 60 characters. A line with an alert keeps the cut, as the alert says the result again."""
    skip = "skipped, not matroska, the app refused: the record names another file: the container is MP4/QuickTime, renamed to .mkv"
    assert h.render({"result": skip, "label": "Film A (1979)", "repack": {}}, "cli") == f"{skip} Film A (1979)"
    refused = "repack failed: stream video 0 (h264) holds 1006 packets in the new file, 1000 in the original"
    rec = {"result": refused, "label": "Film A (1979)", "repack": {}, "findings": [{"kind": "repack", "container": "MP4", "why": refused[15:]}]}
    assert h.render(rec, "cli") == (f"{refused[:60]} Film A (1979) | ALERT repack: Couldn't convert the MP4 file to MKV, so the original was kept. "
                                    "Stream video 0 (h264) holds 1006 packets in the new file, 1000 in the original.")


@pytest.mark.parametrize("result, column", [
    ("would repair header: x", "would repair header: x"), ("header repaired", "header repaired"),
    ("header repair skipped, the file has another hard link: x", "header repair skipped, the file has another hard link: x"),
    ("subtitles trimmed", "header subtitles trimmed"), ("not repaired: y. The issue: x", "header not repaired: y. The issue: x"),
    ("not repaired: " + "y" * 300, "header not repaired: " + "y" * 286)])
def test_the_header_column_says_header_once_and_keeps_300_characters(result, column):
    rec = {"result": "no change", "label": "Film B", "header_repair": {"result": result}, "apply": False}
    assert h.render(rec, "cli") == f"no change    Film B | {column}"


def test_the_tense_comes_from_the_apply_flag_and_a_dry_run_says_what_apply_would_do(tmp_path):
    """A dry run renders planned, an apply done. The CLI line and the decision line of a dry run say the same."""
    line = dict(STAYS, kept_back="keep_days")
    rec = decision(apply=False, findings=[{"kind": "submatch", "lines": [line]}], alert_kinds=["submatch"], tracks=[{"i": "s1", "lang": "eng"}])
    planned = "submatch: " + SUB_LINES[3][2]
    assert h.render(rec, "log")["alerts"] == [planned] and h.render(rec, "cli").endswith(f" | ALERT {planned}")
    assert h.render(rec, "log", "done")["alerts"] == ["submatch: " + SUB_LINES[3][1]]
    assert h.render(dict(rec, apply=True), "log")["alerts"] == ["submatch: " + SUB_LINES[3][1]]
    assert h.tense_of({}) == "done"
    with pytest.raises(ValueError):
        h.render(rec, "log", "past")
    with pytest.raises(ValueError):
        h.render(rec, "html")


def test_the_report_column_of_a_remux_names_what_apply_would_do():
    rec = {"subremux": {"codes": ["would_remux_subtitles"], "result": "would remux subtitles: remove track 2"}}
    assert (h.remux_column(rec, "planned"), h.remux_column(rec, "done")) == ("--apply would remux", "would remux subtitles: remove track 2")
    rec["subremux"]["codes"] = ["subtitle_remux_skipped"]
    assert h.remux_column(rec, "planned") == "--apply would skip the remux" and h.remux_column({}, "planned") == ""


UNDO = re.compile(r"## Undo an edit\n.*?```\n(.*?)```", re.S)


def test_the_documented_undo_reverses_an_edit_from_the_editing_line(tmp_path, settings):
    """docs/monitoring.md, "Undo an edit", runs the undo command of a film's last editing line. The editing line goes to
    the log before mkvpropedit runs, and its command brings back every old flag."""
    if not (shutil.which("ffmpeg") and shutil.which("mkvmerge") and shutil.which("mkvpropedit")):
        pytest.skip("needs ffmpeg and mkvtoolnix")
    src, path, log = tmp_path / "src.mkv", tmp_path / "Film A (2000).mkv", tmp_path / "log.jsonl"
    amg.ffmpeg(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=2", "-f", "lavfi", "-i", "sine=frequency=880:duration=2",
                "-map", "0", "-map", "1", "-c:a", "aac", str(src)], check=True)
    subprocess.run(["mkvmerge", "-q", "-o", str(path), "--language", "0:eng", "--default-track-flag", "0:1", "--language", "1:spa",
                    "--default-track-flag", "1:0", str(src)], check=True)
    settings(log=str(log), state_dir=str(tmp_path))
    flags = lambda: [(t["properties"]["language"], t["properties"]["default_track"]) for t in h.mkvmerge(str(path))["tracks"]]
    j, before = h.mkvmerge(str(path)), flags()
    a1, a2 = (f'track:={t["properties"]["uid"]}' for t in j["tracks"])   # mkvpropedit selects a track by its UID
    rec = h.edit({"path": str(path), "label": "Film A (2000)"}, j, [[a1, 0, 1], [a2, 1, 0]], True)
    assert rec["outcome"] == "edited" and flags() == [("eng", False), ("spa", True)] and before == [("eng", True), ("spa", False)]
    (editing,) = [r for r in map(json.loads, log.read_text().splitlines()) if r.get("result") == "editing"]
    assert editing["undo"] == ["mkvpropedit", str(path), "--edit", a1, "--set", "flag-default=1", "--edit", a2, "--set", "flag-default=0"]
    procedure = UNDO.search(open(os.path.join(ROOT, "docs", "monitoring.md")).read()).group(1)
    script = procedure.split("<<'PY'\n", 1)[1].rsplit("PY\n", 1)[0].replace("/var/log/arr-media-guard.jsonl", str(log))
    subprocess.run([sys.executable, "-c", script], check=True)
    assert flags() == before


@pytest.mark.parametrize("audio, tmdb, app, text", [
    # The EO shape: Polish main audio, an English commentary, and TMDB's original English. The commentary never counts.
    ([("pol", ""), ("eng", "Commentary")], "eng", "radarr", "The audio is Polish, but it should be English. The English track is commentary. "
                                                           "TMDB lists English as the original language."),
    ([("pol", "")], "eng", "radarr", "The audio is Polish, but it should be English. TMDB lists English as the original language."),
    ([("pol", ""), ("eng", "Commentary"), ("eng", "Director's Commentary"), ("eng", "Audio Description")], None, "sonarr",
     "The audio is Polish, but it should be English. The English tracks are commentary. The English track is an audio description. "
     "Sonarr lists English as the original language."),
    # French is no wanted language, and TMDB's original French disagrees with the app, so the app is the source
    ([("pol", ""), ("fre", "Commentary")], "fre", "radarr", "The audio is Polish, but it should be English. "
                                                           "Radarr lists English as the original language."),
])
def test_a_wrong_audio_language_names_the_main_audio_and_the_source(audio, tmdb, app, text):
    """The language finding names the main audio only. An audio track in a wanted language that is no main track says
    why it does not count. The last sentence names where the original language comes from: TMDB when its original
    agrees, else the app, so the reader knows which metadata to fix."""
    j = {"streams": [{"codec_type": "audio", "channels": 2, "tags": {"language": lang, "title": title}, "disposition": {"default": int(not k)}}
                     for k, (lang, title) in enumerate(audio)]}
    d = {"tracks": h.arr_decide.classify(j), "wrong_language": True}
    meta = {"evidence": {"signals": [{"kind": "language", "verdict": "unknown"}]}, "expected": {"original": tmdb} if tmdb else None, "trusted": {}}
    (f,) = h.file_alerts(d, [], meta, "English", {}, app)
    assert f["has"] == ["pol"] and h.texts(f, "done", {})[0] == text, f
