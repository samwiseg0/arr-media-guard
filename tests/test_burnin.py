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
"""Unit tests for burnin.py, the burned-in subtitle check.

The rules run on made-up boxes and lines with the stdlib alone. The tests on media make clips with ffmpeg: a plain
background, a tone while someone "speaks", and made-up subtitle lines burned in with the subtitles filter. A fake
Silero VAD hears the tone as speech. Their checks run in the venv of the language detection install that ARR_LID_DIR
names, where numpy, onnxruntime and PyAV are, see in_lid(). They skip without ffmpeg, that venv or the text models in
its models folder (or in ARR_LID_MODEL_DIR).

Run: pytest tests/test_burnin.py
"""
import fcntl
import hashlib
import io
import json
import math
import os
import shutil
import subprocess
import sys
import types

import pytest

import amg

FILES = os.path.join(os.path.dirname(__file__), "..")
sys.path.insert(0, FILES)
from arr_media_guard import burnin, lid  # noqa: E402

W, H = 640, 352


@pytest.fixture(autouse=True)
def priority(monkeypatch):
    """main() lowers the priority of its process. A test records the call and keeps its own priority."""
    calls = []
    monkeypatch.setattr(burnin.lid, "lower_priority", lambda threads: calls.append(threads))
    return calls


def box(cx, cy, w, h):
    """A line box of the detector, centred at cx, cy, as shares of a W x H frame."""
    return (int((cx - w / 2) * W), int((cy - h / 2) * H), int((cx + w / 2) * W), int((cy + h / 2) * H), 0.9)


def frames(kinds, sub_at, dur=1000.0):
    """Frames spread evenly over dur. sub_at(i, kind) says whether frame i has a subtitle line."""
    return [{"kind": k, "at": dur * (i + 0.5) / len(kinds), "sub": {"bottom": [1]} if sub_at(i, k) else {}} for i, k in enumerate(kinds)]


# --- the rules, stdlib only -------------------------------------------------------------------------------------------

def test_windows_sit_at_their_centres_and_merge_in_a_short_file():
    tens = [(k + 0.5) / 10 for k in range(10)]
    assert burnin.windows(3000, tens) == [[150 * (2 * k + 1) - 15, 150 * (2 * k + 1) + 15] for k in range(10)]
    assert burnin.windows(120, tens) == [[0.0, 120]]
    nineteen = burnin.windows(3000, tens + [k / 10 for k in range(1, 10)])
    assert len(nineteen) == 19 and [a for a, _ in nineteen] == [150 * k - 15 for k in range(1, 20)]


def test_spread_order_covers_the_range_at_every_prefix():
    assert burnin.spread(5) == [0, 4, 2, 1, 3] and burnin.spread(1) == [0] and sorted(burnin.spread(100)) == list(range(100))
    assert burnin.quantile_points([[0, 10], [20, 30]], 4, 0.5) == [2.75, 7.25, 22.75, 27.25]
    assert burnin.quantile_points([[0, 0.8]], 4, 0.5) == []   # a span under two pads holds no point


def test_the_label_needs_share_lift_and_spread():
    """full needs 0.40 of the speech frames, a lift of 0.10 over the silence frames, and 4 tenths of the file. partial
    needs 0.08 and 2 tenths, and the same lift. Each case misses one condition by one frame."""
    kinds = ["speech"] * 20 + ["silence"] * 20
    v = lambda sub_at: burnin.verdict(frames(kinds, sub_at), 1000.0)
    assert v(lambda i, k: k == "speech" and i % 5 < 2)["label"] == "full"   # 8 of 20, in 5 tenths
    assert v(lambda i, k: k == "speech" and i % 5 < 2 and i != 0)["label"] == "partial"   # 7 of 20 is under 0.40
    lifted = v(lambda i, k: (k == "speech" and i % 5 < 2) or (k == "silence" and i < 26))
    assert (lifted["lift"], lifted["label"]) == (0.1, "full")
    assert v(lambda i, k: (k == "speech" and i % 5 < 2) or (k == "silence" and i < 27))["label"] == "none"   # a lift of 0.05 makes neither
    assert v(lambda i, k: k == "speech" and i in (0, 15))["label"] == "partial"
    assert v(lambda i, k: k == "speech" and i in (0, 1))["label"] == "none"   # 2 of 20 bunched in one tenth
    assert v(lambda i, k: k == "speech" and i == 0)["label"] == "none"   # 1 of 20 is under 0.08
    # the spread counts tenths of the whole file: hits in 4 tenths make full, 3 do not
    spread = lambda tenths: burnin.verdict([{"kind": "speech", "at": t * 100 + 50, "sub": {"bottom": [1]}} for t in tenths], 1000.0)["label"]
    assert (spread([0, 3, 6, 9]), spread([0, 3, 6, 6])) == ("full", "partial")
    assert burnin.verdict([], 0)["label"] == "none"


def test_analyse_keeps_subtitle_lines_and_drops_overlays_and_crowds():
    """A clock in the same place in every frame is an overlay. A line in the top band counts as a top subtitle. Two
    centred lines between the bands make a frame credits. A line off centre, too thin or too short is no subtitle."""
    clock = box(0.5, 0.9, 0.2, 0.04)
    fs = [{"kind": "speech", "boxes": [clock]} for _ in range(8)]
    fs[0]["boxes"].append(box(0.5, 0.82, 0.5, 0.04))
    fs[1]["boxes"].append(box(0.5, 0.08, 0.45, 0.04))
    fs[2]["boxes"] += [box(0.5, 0.82, 0.4, 0.04), box(0.5, 0.4, 0.3, 0.04), box(0.5, 0.5, 0.3, 0.04)]
    fs[3]["boxes"].append(box(0.75, 0.82, 0.3, 0.04))
    fs[4]["boxes"].append(box(0.5, 0.82, 0.5, 0.01))
    fs[5]["boxes"] += [box(0.5, 0.82, 0.3, 0.04), box(0.5, 0.4, 0.3, 0.04)]
    fs[6]["boxes"].append(box(0.5, 0.82, 0.05, 0.04))   # a jersey number is too short for its height
    burnin.analyse(fs, W, H)
    assert [sorted(f["sub"]) for f in fs] == [["bottom"], ["top"], [], [], [], ["bottom"], [], []]
    assert fs[0]["sub"]["bottom"] == [box(0.5, 0.82, 0.5, 0.04)]   # the clock left out
    few = [{"kind": "speech", "boxes": [clock] if i < 2 else []} for i in range(9)]   # 2 of 9 frames is under 0.25
    assert [bool(f["sub"]) for f in burnin.analyse(few, W, H)] == [True, True] + [False] * 7
    assert not any(f["sub"] for f in burnin.analyse(few[:8], W, H))   # 2 of 8 is an overlay
    rows = [box(0.5, y, 0.3 + y / 10, 0.04) for y in (0.75, 0.81, 0.87, 0.93)]
    many = burnin.analyse([{"kind": "speech", "boxes": rows}, {"kind": "speech", "boxes": rows[:3]},
                           {"kind": "speech", "boxes": rows[1:] + [box(0.5, 0.05, 0.3, 0.04), box(0.5, 0.12, 0.35, 0.04)]}] + [{"kind": "speech", "boxes": []}] * 20, W, H)
    assert [sorted(f["sub"]) for f in many[:3]] == [[], ["bottom"], []]   # 4 lines in a band, and 5 centred lines, are credits


def test_the_class_of_a_keyframe():
    """Speech sits 0.3 s inside a span. Silence sits 0.8 s from speech, and from a window's edge in quick()."""
    spans = [[10.0, 20.0], [30.0, 40.0]]
    file = lambda k: burnin.kind_in_file(k, spans, [10.0, 30.0])
    assert [file(k) for k in (5.0, 9.3, 10.2, 10.3, 19.7, 19.8, 20.5, 20.8, 25.0, 29.2, 29.3, 41.0)] == [
        "silence", None, None, "speech", "speech", None, None, "silence", "silence", "silence", None, "silence"]
    win = lambda k: burnin.kind_in_windows(k, [[0.0, 22.0], [25.0, 45.0]], spans)
    assert [win(k) for k in (0.5, 0.8, 9.3, 10.3, 20.8, 21.1, 21.3, 23.0, 25.7, 25.9, 44.3, 46.0)] == [
        None, "silence", None, "speech", "silence", "silence", None, None, None, "silence", None, None]


def test_quick_sorts_by_the_speech_frames_and_the_share():
    b = lambda frames, share: {"speech_frames": frames, "speech_share": share}
    assert [burnin.sort(b(*x)) for x in ((9, 1.0), (10, 0.05), (10, 0.049), (40, 0.0))] == ["unsure", "flagged", "clean", "clean"]
    assert [burnin.sort(b(*x), hdr=True) for x in ((9, 1.0), (10, 0.05), (10, 0.049), (40, 0.0))] == ["unsure", "flagged", "unsure", "unsure"]


def test_method_b_drops_a_line_that_recurs():
    """Method B's overlay rule: a line within 0.015 in a quarter of all frames is an overlay."""
    logo, line = (0.9, 0.95, 0.4, 0.6), (0.85, 0.9, 0.3, 0.7)
    fs = [{"kind": "speech" if i < 8 else "silence", "at": 100.0 * i, "look": {"bot": [logo] + ([line] if i in (1, 4, 6) else []), "top": []}}
          for i in range(16)]
    v = burnin.method_b_verdict(fs, 1600)
    assert (v["speech_share"], v["silence_share"], v["spread"], v["label"]) == (0.375, 0.0, 3, "partial")
    fs[1]["look"]["bot"] = [(0.89, 0.95, 0.41, 0.61)]   # the logo moved under 0.015: still the logo
    assert burnin.method_b_verdict(fs, 1600)["speech_share"] == 0.25
    for f in fs[2:4]:
        f["look"]["bot"].append(line)   # the line in 4 of 16 frames is an overlay too
    assert burnin.method_b_verdict(fs, 1600)["speech_share"] == 0.0


class FakeOcr:
    """The recognizers' answers in the order they are asked."""
    def __init__(self, answers):
        self.answers, self.models = iter(answers), []

    def read(self, rgb, bx, model="ch"):
        self.models.append(model)
        return next(self.answers)


ENGLISH = ["Where are we going", "I want to know what you think", "There is nothing left for us there", "Come back to me now", "Why did you leave"]


@pytest.mark.parametrize("read, want", [
    ([(t, 0.9) for t in ENGLISH], (True, "eng", "latin", 5, 5)),
    ([("Dónde está el coche", 0.9), ("No sé qué hacer ahora", 0.9), ("Tengo que hablar con ella", 0.9), ("Es muy tarde para eso", 0.9),
      ("Vamos a casa por favor", 0.9)], (False, None, "latin", 5, 5)),
    ([("我们走吧", 0.9), ("你在哪里", 0.9), ("他们来了", 0.9)], (False, "chi", "cjk", 3, 3)),
    ([("我们走吧", 0.9), ("你在哪里", 0.9)], (None, None, None, 2, 2)),   # 2 CJK lines, under cjk_lines
    ([("我", 0.9)] * 3, (None, None, None, 3, 3)),   # a line of one letter is no CJK line. It gets the Korean read and counts as read.
    ([("か", 0.2), ("ab", 0.2), ("c", 0.1)], (False, None, "other", 3, 0)),
    ([("Где ты", 0.9), ("Я здесь", 0.9)], (None, None, "other", 2, 2)),
    ([(t, 0.9) for t in ("Kowalski and McNamara", "Brzezinski Vladivostok", "Przemyslaw Krzysztof Wojciechowski", "Why did Szczepanski",
                         "Grzegorz Lewandowski")],
     (None, None, "latin", 5, 5)),   # 3 of 13 words are English: neither English nor another language
    ([(t, 0.9) for t in ("Is het in orde met je moeder", "We zijn in de auto", "Ik weet het niet meer", "Is hij in het huis",
                         "We gaan naar huis toe")],
     (None, None, "latin", 5, 5)),   # 7 of 27 Dutch words are on the English list too, under 1.5 times the Dutch share
    ([("Hi", 0.9)], (None, None, "latin", 1, 1)),   # too few letters to tell
    ([], (None, None, None, 0, 0)),
])
def test_language_of_the_lines(read, want):
    """English reads as English. Spanish Latin text is not English and names no language. Han letters in 3 lines are
    Chinese. Lines that mostly do not read are in a script the recognizers lack. Cyrillic, few letters and a small English share
    name no language."""
    latin = lambda t: burnin.script_of(t)["latin"] > sum(burnin.script_of(t).values()) / 2
    # The Korean recognizer reads a line that the Chinese one fails or reads with under 2 letters, here as nothing.
    korean = lambda t, c: c < burnin.LIMITS["rec_conf"] or sum(burnin.script_of(t).values()) < 2
    # The English recognizer reads a Latin line again.
    ocr = FakeOcr([x for t, c in read for x in [(t, c)] * (2 if latin(t) else 1) + [("", 0.0)] * korean(t, c)])
    fs = [{"kind": "speech", "sub": {"bottom": [i]}, "rgb": None} for i in range(len(read))]
    got = burnin.language(ocr, fs)
    assert (got["english"], got["text_lang"], got["script"], got["lines"], got["lines_read"]) == want
    assert ocr.models.count("en") == sum(1 for t, _ in read if latin(t)) and ocr.models.count("kor") == sum(1 for t, c in read if korean(t, c))


def test_the_recognizers_read_at_most_ten_frames_spread_over_the_file():
    fs = [{"kind": "speech", "sub": {"bottom": [i]} if i % 2 else {}, "rgb": None} for i in range(60)] + [{"kind": "silence", "sub": {"bottom": [0]}}]
    seen = []
    ocr = type("O", (), {"read": lambda self, rgb, bx, model="ch": seen.append((bx, model)) or ("", 0.0)})()
    burnin.language(ocr, fs)
    assert seen == [(bx, m) for bx in [1, 7, 13, 19, 25, 31, 37, 43, 49, 55] for m in ("ch", "kor")]   # each line the Chinese one fails


class ModelOcr:
    """A stub recognizer: line bx reads as lines[bx][model], (text, conf), and as ("", 0.0) in a model it does not
    name. reads lists each (bx, model)."""
    def __init__(self, lines):
        self.lines, self.reads = lines, []

    def read(self, rgb, bx, model="ch"):
        self.reads.append((bx, model))
        return self.lines[bx].get(model, ("", 0.0))


def korean(lines):
    """language() of lines [{model: (text, conf)}] in one frame: (english, text_lang, script, lines, lines_read)."""
    got = burnin.language(ModelOcr(lines), [{"kind": "speech", "sub": {"bottom": list(range(len(lines)))}, "rgb": None}])
    return got["english"], got["text_lang"], got["script"], got["lines"], got["lines_read"]


KO = ["어디 가는 거야", "나도 잘 모르겠어", "지금 당장 여기서 나가", "그건 내 잘못이 아니야", "우리 다시 만날 수 있을까", "문 좀 닫아 줄래",
      "배고프지 않아", "그럼 이제 먹자", "아무도 내 말을 안 들어", "늦어서 미안해"]
KOR = [{"ch": ("", 0.0), "kor": (t, 0.9)} for t in KO]   # the Chinese recognizer reads nothing of a Hangul line
SIGN = {"ch": ("GOLIATHS", 0.87), "en": ("GOLIATHS", 0.8)}   # one clean Latin sign in the picture
FAILED = {"ch": ("", 0.0), "kor": ("aisasxwss", 0.76)}   # Thai or Arabic text: the Korean recognizer reads Latin letters
MISREAD = {"ch": ("", 0.0), "kor": ("그르그 구", 0.9)}   # a Hangul misread of a line in another script


@pytest.mark.parametrize("lines, want", [
    (KOR[:9] + [SIGN], (False, "kor", "cjk", 10, 10)),   # 9 Korean lines outvote the 8 letters of the sign
    (KOR[:4], (False, "kor", "cjk", 4, 4)),
    ([FAILED] * 10, (False, None, "other", 10, 0)),   # as before: a script the recognizers lack
    ([FAILED] * 10 + [SIGN], (None, None, "latin", 11, 1)),   # as before: too few Latin letters to tell
    ([MISREAD] * 2 + [FAILED] * 2, (False, None, "other", 4, 0)),   # half are Hangul, but under kor_lines
    ([MISREAD] * 4 + [FAILED] * 6, (False, None, "other", 10, 0)),   # 4 Hangul lines, under kor_share of 10
    ([MISREAD] * 3 + [FAILED] * 3, (False, "kor", "cjk", 6, 3)),   # 3 of 6 meet both bars
    ([{"ch": ("", 0.0), "kor": (KO[0], 0.59)}] * 3, (False, None, "other", 3, 0)),   # under rec_conf
    ([{"ch": ("", 0.0), "kor": (KO[0], 0.6)}] * 3, (False, "kor", "cjk", 3, 3)),   # at rec_conf
    ([{"ch": ("", 0.0), "kor": ("가나다 abcd", 0.9)}] * 3, (False, None, "other", 3, 0)),   # Hangul in under half of the characters
    ([{"ch": ("", 0.0), "kor": ("가나 ab", 0.9)}] * 3, (False, "kor", "cjk", 3, 3)),   # in half
    ([{"ch": ("", 0.0), "kor": ("가 나 a b", 0.9)}] * 3, (False, "kor", "cjk", 3, 3)),   # in half, as spaces do not count
    ([{"ch": ("", 0.0), "kor": ("5그*] 81고 715 그97 s", 0.673)}] * 3, (False, None, "other", 3, 0)),   # digits and brackets: a Hebrew misread
    ([{"ch": ("", 0.0), "kor": ("다다다다다", 0.82)}] * 3, (False, None, "other", 3, 0)),   # one syllable: a font without the glyphs
    ([{"ch": ("□□□□□", 0.9), "kor": ("다다다다다", 0.82)}] * 3, (None, None, None, 3, 3)),   # the Chinese read of the same boxes
    ([{"ch": ("", 0.0), "kor": ("다다", 0.9)}] * 3, (False, None, "other", 3, 0)),
    ([{"ch": ("", 0.0), "kor": ("다라", 0.9)}] * 3, (False, "kor", "cjk", 3, 3)),   # 2 syllables that differ
])
def test_the_korean_recognizer_names_korean_only_from_enough_korean_lines(lines, want):
    """The Korean recognizer reads each line that the Chinese one fails. Its Korean lines name Korean only when there
    are kor_lines of them and they are kor_share of the lines it read. Else the verdict stays as it was without it."""
    assert korean(lines) == want


def test_the_korean_recognizer_reads_the_lines_the_chinese_one_fails_or_reads_without_letters():
    """A line that the Chinese recognizer reads with 2 letters or more keeps its read. An English line that only the
    English recognizer reads gets the Korean read too, which gives Latin letters, so it stays an English line. A line
    that the Chinese recognizer reads as a mark or one letter gets the Korean read."""
    lines = [SIGN, {"ch": ("Where dld you", 0.5), "en": ("Where did you put the keys", 0.9), "kor": ("Where did you put the keys", 0.8)},
             {"ch": ("!", 0.9)}, {"ch": ("卫?", 0.8)}, {"ch": ("No", 0.9), "en": ("No", 0.9)}]
    ocr = ModelOcr(lines)
    got = burnin.language(ocr, [{"kind": "speech", "sub": {"bottom": list(range(5))}, "rgb": None}])
    assert ocr.reads == [(0, "ch"), (0, "en"), (1, "ch"), (1, "en"), (1, "kor"), (2, "ch"), (2, "kor"), (3, "ch"), (3, "kor"), (4, "ch"), (4, "en")]
    assert (got["script"], got["lines"], got["lines_read"]) == ("latin", 5, 5), got


def test_korean_lines_that_the_chinese_recognizer_reads_as_marks_name_korean():
    """The Chinese recognizer read two Korean lines as a dot and one as a Han letter and a mark, at rec_conf. The Korean
    lines outvote the Han letter, which named Chinese before."""
    lines = [{"ch": (".", 0.9), "kor": (KO[0], 0.9)}, {"ch": (".", 0.9), "kor": (KO[1], 0.9)}, {"ch": ("卫?", 0.8), "kor": (KO[2], 0.9)}]
    assert korean(lines) == (False, "kor", "cjk", 3, 3)


def test_a_clock_beside_korean_lines_leaves_the_share_as_it_is():
    """A Korean burn-in with a clock in the band, two clock lines for each Korean line. The Chinese recognizer reads
    the clock, and the Korean one reads it too, as a line with under 2 letters. The share counts only the lines that
    the Chinese recognizer fails, so the Korean lines name Korean."""
    clock = {"ch": ("12:30", 0.9), "kor": ("12:30", 0.9)}
    assert korean(KOR[:10] + [clock] * 20) == (False, "kor", "cjk", 30, 30)
    assert korean(KOR[:3] + [{"ch": ("0", 0.6)}] * 4) == (False, "kor", "cjk", 7, 7)   # a digit read at rec_conf


def test_a_korean_line_that_counts_as_read_counts_once():
    """The English recognizer read one Korean line at rec_conf. The Korean lines count as read, and that one once."""
    lines = KOR[:3] + [{"ch": ("OI", 0.3), "en": ("SS AIZ", 0.62), "kor": (KO[4], 0.9)}]
    assert korean(lines) == (False, "kor", "cjk", 4, 4)


def test_the_limits_of_the_cjk_rule():
    assert {k: burnin.LIMITS[k] for k in ("cjk_letters", "cjk_lines")} == {"cjk_letters": 2, "cjk_lines": 3}


ZH = [{"ch": (t, 0.9)} for t in ("你在哪里", "我们走吧", "他们来了")]   # Chinese lines
JA = [{"ch": (t, 0.9)} for t in ("どこへ行くの", "なにをするの", "だれがいるの")]   # Japanese lines of kana
NONE = {"ch": ("", 0.0)}   # a line that no recognizer reads


@pytest.mark.parametrize("lines, want", [
    ([{"ch": ("国", 0.9)}] + [NONE] * 9, (False, None, "other", 10, 1)),   # one Han sign: the lines do not read
    ([{"ch": ("102室84944", 0.9)}] + [NONE] * 2, (None, None, None, 3, 1)),   # a number plate
    ([{"ch": ("可B!可1", 0.9)}, {"ch": ("可B!叮1", 0.9)}] + [NONE] * 8, (None, None, "latin", 10, 2)),   # 2 CJK lines, a misread of another script
    (ZH[:2], (None, None, None, 2, 2)),
    (ZH + [NONE] * 7, (False, "chi", "cjk", 10, 3)),
    # 3 CJK lines. A line with one Han letter adds none, so the Latin letters win.
    ([{"ch": (t, 0.9)} for t in ("你好", "我们", "他们")] + [{"ch": ("国 AB", 0.9), "en": ("AB", 0.9)}] * 4, (None, None, "latin", 7, 7)),
    ([{"ch": (t, 0.59)} for t in ("你好", "我们", "他们")], (False, None, "other", 3, 0)),   # under rec_conf
    (JA, (False, "jpn", "cjk", 3, 3)),   # kana outvote Han
    (JA[:2], (None, None, None, 2, 2)),
    (JA + [{"ch": ("Hello", 0.9), "en": ("Hello", 0.9)}], (False, "jpn", "cjk", 4, 4)),   # kana outvote Latin
    ([{"ch": ("出口", 0.9)}] * 3 + [NONE] * 7, (None, None, None, 10, 3)),   # one sign of 2 Han letters in 3 frames
    ([{"ch": (t, 0.9)} for t in ("出口", "出口!", "出口1")] + [NONE] * 7, (None, None, None, 10, 3)),   # marks and digits are no letters
    ([{"ch": (t, 0.9)} for t in ("出口", "警察", "银行")] + [NONE] * 7, (False, "chi", "cjk", 10, 3)),   # 3 signs
])
def test_han_and_kana_letters_name_a_language_only_from_enough_cjk_lines(lines, want):
    """A CJK line is a line that the Chinese recognizer reads at rec_conf with cjk_letters Han or kana letters. Only CJK
    lines add those letters to the vote, and only when there are cjk_lines of them with different letters. One Han
    letter on a sign or a plate, two Han letters in a misread of another script, or one sign of 2 Han letters in many
    frames named Chinese before."""
    assert korean(lines) == want


@pytest.mark.parametrize("lines, want", [
    ([{"ch": (t, 0.9)} for t in ("お前は誰だ", "東京大学", "大阪駅前")], "jpn"),   # Han letters win, and one line holds kana
    ([{"ch": (t, 0.9)} for t in ("私の家", "東京大学", "大阪駅前")], "jpn"),   # one kana letter
    ([{"ch": (t, 0.9)} for t in ("小林の店今天開幕", "这个村子很安静", "我们走吧")], "jpn"),   # Chinese text that borrows a real の
    (KOR[:9] + [{"ch": (t, 0.9)} for t in ("私の家", "彼の車", "君の名前")], "kor"),   # Hangul letters win
    ([{"ch": (t, 0.9)} for t in ("東京大学", "大阪駅前", "京都大学")], "chi"),   # Japanese credits in kanji alone read as Chinese
    (ZH + [{"ch": ("の", 0.9)}], "chi"),   # a kana letter in a line that is no CJK line
])
def test_one_cjk_line_with_kana_names_japanese(lines, want):
    """The Chinese recognizer reads most kana of Japanese text as Han letters. When the Han letters win, one CJK line
    with a kana letter names Japanese. Chinese text that borrows a real の names Japanese too."""
    assert korean(lines)[1] == want


class TextOcr:
    """A stub recognizer: box bx reads as texts[bx], (text, conf). The English model reads en[bx] when en holds bx.
    reads lists each (bx, model)."""
    def __init__(self, texts, en=None):
        self.texts, self.en, self.reads = texts, en or {}, []

    def read(self, rgb, bx, model="ch"):
        self.reads.append((bx, model))
        return self.en.get(bx, self.texts[bx]) if model == "en" else self.texts[bx]


def scene(rows):
    """Frames from rows [(kind, time, {band: [(text, conf)]})], and a TextOcr. A line's box is its name, the time, band
    and place, as "100.0bottom1"."""
    texts, fs = {}, []
    for kind, at, bands in rows:
        sub = {}
        for band, lines in bands.items():
            for i, tc in enumerate(lines):
                texts[f"{at:.1f}{band}{i}"] = tc
                sub.setdefault(band, []).append(f"{at:.1f}{band}{i}")
        fs.append({"kind": kind, "at": at, "sub": sub, "rgb": None})
    return fs, TextOcr(texts)


def test_the_limits_of_the_scene_text_rule():
    """The study set these, see LIMITS."""
    assert {k: burnin.LIMITS[k] for k in ("scene_letters", "scene_gap", "scene_occasions")} == {
        "scene_letters": 4, "scene_gap": 20.0, "scene_occasions": 3}


def test_nameplates_on_3_occasions_drop_and_the_label_falls_from_full_to_none():
    """Two nameplates on 3 occasions each fill 16 of 40 speech frames, the bar of full. Their lines drop, no frame
    keeps a hit, and the label is none."""
    rows = [("speech", t, {"bottom": [("NADIA", 0.95)]}) for t in (100, 102, 104, 400, 402, 404, 700, 702, 704)]
    rows += [("speech", t, {"bottom": [("Marcus", 0.9)]}) for t in (250, 252, 254, 550, 552, 850, 852)]
    rows += [("speech", 5 + 20 * i, {}) for i in range(24)] + [("silence", 15 + 20 * i, {}) for i in range(40)]
    fs, ocr = scene(rows)
    assert burnin.verdict(fs, 1000.0)["label"] == "full"
    assert burnin.scene_text(ocr, fs) == {"nadia": 3, "marcus": 3}
    assert burnin.verdict(fs, 1000.0)["label"] == "none" and not any(f["sub"] for f in fs)


@pytest.mark.parametrize("times, texts, key", [
    ([0, 20.5, 41], [("Ines", 0.9)], "ines"),   # gaps just over 20 s make 3 occasions, and 4 letters are enough
    ([0, 100, 200], [("QUIZ NIGHT", 0.9), ("quiz-night!", 0.9), ("Quiz Night 2", 0.9)], "quiznight"),
    ([0, 100, 200], [("我们走吧", 0.9)], "我们走吧"),   # a CJK letter counts as one
    ([0, 100, 200], [("NADIA", 0.6)], "nadia"),   # a read at rec_conf is clear
])
def test_scene_text_drops(times, texts, key):
    """The key is the letters in lower case. Spaces, punctuation and digits go."""
    fs, ocr = scene([("speech", t, {"top": [texts[i % len(texts)]]}) for i, t in enumerate(times)])
    assert burnin.scene_text(ocr, fs) == {key: 3} and not any(f["sub"] for f in fs)


@pytest.mark.parametrize("times, text, conf", [
    ([100 + 0.4 * i for i in range(13)], "I will never let you go", 0.9),   # one real line in 13 frames inside 5 s
    ([100, 101, 500], "Where are you going", 0.9),   # a real line on 2 occasions
    ([0, 20, 40, 60], "Mama", 0.9),   # gaps of 20 s make one occasion
    ([0, 100, 200, 300, 400], "Yes!", 0.9),   # a key of 3 letters on 5 occasions
    ([0, 100, 200], "你好吗", 0.9),   # 3 CJK letters
    ([0, 100, 200, 300, 400], "QU1Z:N1GHT:", 0.55),   # a garbled read under rec_conf on 5 occasions
    ([100, 300, 101, 301, 102], "Where are you going", 0.9),   # 2 occasions in the order sample() takes frames
    ([15.0 * i for i in range(6)], "Mama", 0.9),   # the gap runs from frame to frame, so a 15 s chain is one occasion
    ([31.904, 51.904, 100.0], "Mama", 0.9),   # 51.904 - 31.904 is 20.000000000000004 in floats, still one occasion
])
def test_a_real_line_stays(times, text, conf):
    fs, ocr = scene([("speech", t, {"bottom": [(text, conf)]}) for t in times])
    assert burnin.scene_text(ocr, fs) == {} and all(f["sub"] for f in fs)


def test_a_silence_frame_makes_an_occasion_too():
    fs, ocr = scene([("speech", 100, {"bottom": [("NADIA", 0.9)]}), ("speech", 400, {"bottom": [("NADIA", 0.9)]}),
                     ("silence", 700, {"top": [("NADIA", 0.9)]})])
    assert burnin.scene_text(ocr, fs) == {"nadia": 3} and not any(f["sub"] for f in fs)


def test_the_key_of_a_latin_line_is_the_english_read():
    """The Chinese recognizer spells the nameplate three ways. The English recognizer reads it again the same way each
    time, so it is one key."""
    fs, ocr = scene([("speech", t, {"bottom": [(txt, 0.9)]}) for t, txt in ((0, "NADIA"), (100, "NAD1A"), (200, "NADlA"))])
    ocr.en = {bx: ("Nadia", 0.9) for bx in ocr.texts}
    assert burnin.scene_text(ocr, fs) == {"nadia": 3}


@pytest.mark.parametrize("ch, en, script", [
    ([("Hello 你好", 0.9), ("你好你好你好", 0.9), ("你好你好", 0.9)], ("Hello there my friend", 0.9), "cjk"),   # the Chinese read's letters count
    ([("Hello there", 0.9)], ("Hello there", 0.3), "latin"),   # at the Chinese read's conf
])
def test_the_script_comes_from_the_chinese_read(ch, en, script):
    """language() takes the script from the Chinese read of each line, and the text from the read that counts."""
    ocr = TextOcr(dict(enumerate(ch)), {0: en})
    assert burnin.language(ocr, [{"kind": "speech", "sub": {"bottom": list(range(len(ch)))}, "rgb": None}])["script"] == script


def test_a_frame_with_a_nameplate_and_a_subtitle_keeps_its_hit():
    """Only the nameplate's lines leave, in both bands. A band that analyse() found crowded stays out after the drop."""
    fs, ocr = scene([("speech", 0, {"bottom": [("NADIA", 0.9)]}), ("speech", 100, {"bottom": [("NADIA", 0.9), ("Then we eat now", 0.9)],
                                                                                "top": [("NADIA", 0.9)]}), ("speech", 200, {"top": [("NADIA", 0.9)]})])
    assert burnin.scene_text(ocr, fs) == {"nadia": 3}
    assert [f["sub"] for f in fs] == [{}, {"bottom": ["100.0bottom1"]}, {}]
    plate = [box(0.5, 0.9, 0.1 + i / 100, 0.04) for i in range(4)]   # it moves a little with each cut
    lines = [box(0.5, y, 0.3 + y / 10, 0.04) for y in (0.75, 0.8, 0.85)]
    fs = [{"kind": "speech", "at": 100.0 * i, "boxes": [plate[i]] + lines * (i == 3), "rgb": None} for i in range(4)]
    fs = burnin.analyse(fs + [{"kind": "silence", "at": 50.0 + i, "boxes": []} for i in range(20)], W, H)
    assert [len(f["sub"].get("bottom", [])) for f in fs[:4]] == [1, 1, 1, 0]   # 4 lines in a band are credits
    ocr = TextOcr({bx: ("NADIA", 0.9) for bx in plate} | {bx: ("A credit line", 0.9) for bx in lines})
    assert burnin.scene_text(ocr, fs) == {"nadia": 3} and not any(f["sub"] for f in fs)


def fake_models(tmp_path, monkeypatch):
    """MODELS pinned to small made-up files, served by a fake urlopen. Returns the served URLs."""
    blobs = {name: f"weights {name}".encode() for name in burnin.MODELS}
    monkeypatch.setattr(burnin, "MODELS", {n: (f"v/{n}.onnx", hashlib.sha256(b).hexdigest()) for n, b in blobs.items()})
    served = []

    def urlopen(url, timeout=None):
        served.append(url)
        return io.BytesIO(blobs[url.rsplit("/", 1)[1][:-5]])
    monkeypatch.setattr(burnin.urllib.request, "urlopen", urlopen)
    return blobs, served


def test_fetch_checks_each_sha256_and_ready_reports_a_missing_or_wrong_model(tmp_path, monkeypatch):
    blobs, served = fake_models(tmp_path, monkeypatch)
    d = str(tmp_path / "models")
    ok, why = burnin.ready(d)
    assert not ok and "det model does not read" in why
    assert burnin.fetch(d) == "downloaded" and len(served) == 4 and burnin.ready(d) == (True, "")
    assert burnin.fetch(d) == "present" and len(served) == 4   # no download, no network
    (tmp_path / "models" / "ocr" / "en.onnx").write_bytes(b"cut")
    ok, why = burnin.ready(d)
    assert not ok and "en.onnx has sha256" in why
    assert burnin.fetch(d) == "downloaded" and served[-1] == burnin.MODEL_URL + "v/en.onnx" and burnin.ready(d)[0]
    os.remove(tmp_path / "models" / "ocr" / "kor.onnx")   # an install upgraded from a release before the Korean model
    assert burnin.ready(d) == (False, "the kor model does not read: No such file or directory")
    assert burnin.fetch(d) == "downloaded" and served[-1] == burnin.MODEL_URL + "v/kor.onnx" and burnin.ready(d)[0]
    blobs["ch"] = b"changed upstream"
    os.remove(tmp_path / "models" / "ocr" / "ch.onnx")
    with pytest.raises(RuntimeError, match="the pin is"):
        burnin.fetch(d)
    assert sorted(os.listdir(tmp_path / "models" / "ocr")) == ["det.onnx", "en.onnx", "kor.onnx"]   # no half or wrong file left


def test_cli_prints_one_json_line(tmp_path, capsys, monkeypatch, priority):
    rc = burnin.main([str(tmp_path / "missing.mkv"), "0", "100", "--full", "--cache", str(tmp_path / "lid.sqlite")])
    assert rc == 1 and json.loads(capsys.readouterr().out)["error"] and priority == [1]   # one thread, nice 10
    got = []
    monkeypatch.setattr(burnin, "full", lambda *a: got.append(a) or {"yielded": True, "took": 0.0})
    assert burnin.main(["f.mkv", "1", "60", "--full", "--second", "--yield-gate", "g", "--model-dir", "m", "--cache", "c",
                        "--yield-job", "deep-analysis-burnin-x.json", "4", "2"]) == 0
    assert got == [("f.mkv", 1, 60.0, True, "g", None, "c", "m", ("deep-analysis-burnin-x.json", 4, 2))] and json.loads(capsys.readouterr().out)["yielded"]
    for argv in (["f.mkv", "0", "60"], ["f.mkv", "0", "60", "--quick", "--full"]):
        with pytest.raises(SystemExit):
            burnin.main(argv)


def test_the_lines_of_a_refused_stop_ride_in_the_answer(capsys, monkeypatch, priority):
    """A run by path has no log, so main() puts the lines of ff.refused() in its JSON answer, see lid.SAID."""
    monkeypatch.setattr(lid, "SAID", ["a line"])
    monkeypatch.setattr(burnin, "full", lambda *a: {"took": 0.0})
    assert burnin.main(["f.mkv", "1", "60", "--full"]) == 0 and json.loads(capsys.readouterr().out)["refused"] == ["a line"]


def test_the_cli_runs_by_path(tmp_path):
    """The hook runs burnin.py by its path, as it runs lid.py. --help needs the stdlib only."""
    r = subprocess.run([sys.executable, os.path.join(FILES, "arr_media_guard", "burnin.py"), "--help"], capture_output=True, text=True)
    assert r.returncode == 0 and "--fetch" in r.stdout, r.stderr


def test_the_image_fetches_the_models_with_burnin_py_alone(tmp_path):
    """docker/Dockerfile runs burnin.py --fetch before it copies the package, with only the files its COPY lines put
    there, so the fetch must import no other module of the package. A fake urlopen records each URL and serves bytes
    with the wrong sha256, so the run stops at the first model."""
    with open(os.path.join(FILES, "docker", "Dockerfile")) as f:
        lines = f.read().splitlines()
    run = next(i for i, line in enumerate(lines) if line.startswith("RUN ") and "burnin.py --fetch" in line)
    names = {os.path.basename(w) for line in lines[:run] if line.startswith("COPY ") for w in line.split()[1:-1] if w.startswith("arr_media_guard/")}
    assert names == {"__init__.py", "burnin.py", "ff.py", "lid.py"}, names
    pkg, stub, asked = tmp_path / "pkg" / "arr_media_guard", tmp_path / "stub", tmp_path / "asked"
    pkg.mkdir(parents=True)
    stub.mkdir()
    for name in names:
        shutil.copy(os.path.join(FILES, "arr_media_guard", name), pkg / name)
    (stub / "sitecustomize.py").write_text("import io, urllib.request\n"
                                           f"def urlopen(url, timeout=None):\n    open({str(asked)!r}, 'a').write(url + '\\n')\n"
                                           "    return io.BytesIO(b'not a model')\nurllib.request.urlopen = urlopen\n")
    r = subprocess.run([sys.executable, "-B", str(pkg / "burnin.py"), "--fetch", "--model-dir", str(tmp_path / "models")], capture_output=True,
                       text=True, env=dict(os.environ, PYTHONPATH=str(stub)))
    assert r.returncode == 1 and "the pin is" in r.stderr, r.stderr
    assert asked.read_text() == burnin.MODEL_URL + burnin.MODELS["det"][0] + "\n"


def test_full_yields_when_the_speech_read_yields(monkeypatch):
    """The speech read yields first, before any model loads."""
    monkeypatch.setattr(burnin.lid, "speech", lambda path, idx, cache, gate, queue, job: {"yielded": True, "cached": False})
    monkeypatch.setattr(burnin, "Ocr", None)
    monkeypatch.setattr(burnin, "Sampler", lambda path: FakeSampler())
    assert burnin.full("f.mkv", 0, 600, gate="g")["yielded"]


# --- the sampling and the checks with stdlib fakes, so CI runs them ----------------------------------------------------

class FakeSampler:
    """Sampler with no media: 5 frames a second, a keyframe every gop seconds. A picture is ("key" or "frame", its
    time). decode() gives None for the times in bad."""

    def __init__(self, gop=2, bad=(), hdr=False, cueless=False):
        self.gop, self.bad, self.size, self.closed, self.hdr, self.cueless = gop, set(bad), (W, H), False, hdr, cueless

    def no_cues(self, duration):
        return self.cueless

    def keyframe(self, t):
        k = math.floor(t / self.gop) * self.gop
        return float(k), ("key", float(k))

    def frame_at(self, t):
        i = math.ceil(round(t * 5, 6))
        i += i % (self.gop * 5) == 0   # the frame after a keyframe
        return i / 5, ("frame", i / 5)

    def decode(self, p, rgb):
        return None if p[1] in self.bad else p

    def close(self):
        self.closed = True


class FakeDetector:
    """Ocr with no model: a subtitle line on every picture whose time burned(t) names. Its text is said(t), by default
    an English line with a word of its own at each time. reads lists each read as (time, model)."""

    def __init__(self, burned, said=None):
        self.burned, self.reads = burned, []
        self.said = said or (lambda t: "We have to leave before the storm comes back " + "".join("abcdefghij"[int(d)] for d in f"{t * 5:.0f}"))

    def boxes(self, pic):
        return [box(0.5, 0.85, 0.3 + (pic[1] % 7) / 50, 0.04)] if self.burned(pic[1]) else []

    def read(self, pic, bx, model="ch"):
        self.reads.append((pic[1], model))
        return self.said(pic[1]), 0.9


def fake_full(monkeypatch, spans, burned=lambda t: False, sampler=None, said=None):
    """The fakes of full(). The sampler's det is the FakeDetector."""
    sm = sampler or FakeSampler()
    sm.det = FakeDetector(burned, said)
    monkeypatch.setattr(burnin, "Sampler", lambda path: sm)
    monkeypatch.setattr(burnin, "Ocr", lambda model_dir: sm.det)
    monkeypatch.setattr(burnin.lid, "speech", lambda path, idx, cache, gate=None, queue=None, job=None: {"spans": spans, "cached": True})
    return sm


def test_sample_takes_each_frame_once_and_stops_when_asked():
    sm, n = FakeSampler(gop=25), 20   # 10 candidates to a keyframe: 20 keyframes of each kind, under N
    kind = lambda k: "speech" if k < 500 else "silence"
    want = {"speech": [x * 2.5 for x in range(200)], "silence": [500 + x * 2.5 for x in range(200)]}
    got = burnin.sample(sm, want, kind, lambda sm, p, k: sm.decode(p, True))
    assert [f["kind"] for f in got] == ["speech"] * n + ["silence"] * n and len({f["at"] for f in got}) == 2 * n
    assert [f["at"] for f in got[:3]] == [0.0, 300.0, 150.0]   # the spread order covers the range from the first frames
    bad = FakeSampler(gop=25, bad={0.0, 300.0})   # a frame that does not decode is passed over
    assert {f["at"] for f in burnin.sample(bad, want, kind, lambda sm, p, k: sm.decode(p, True))} & {0.0, 300.0} == set()
    asked = []
    assert burnin.sample(sm, want, kind, lambda sm, p, k: p, stop=lambda: asked.append(1) or len(asked) == 2) is None
    assert len(asked) == 2   # asked after 10 frames and after 20
    other = burnin.sample(sm, want, kind, lambda sm, p, k: p, exact=True)
    assert all(p["look"][0] == "frame" and p["at"] % 25 for p in other) and not {f["at"] for f in got} & {f["at"] for f in other}
    assert len(other) == 2 * burnin.N   # frames between keyframes are many


SPANS = [[k * 8 + 1, k * 8 + 5] for k in range(150)]   # speech for 4 s of every 8, 1200 s


def test_full_with_fakes_labels_and_takes_other_frames_the_second_time(monkeypatch):
    """Lines on all speech make full. The second check takes frames between the keyframes. A keyframe that does not
    decode changes nothing about that: the two checks never share a frame."""
    sm = fake_full(monkeypatch, SPANS, burned=lambda t: any(a <= t <= b for a, b in SPANS), sampler=FakeSampler(gop=2, bad={2.0, 10.0}))
    seen, analyse = [], burnin.analyse
    monkeypatch.setattr(burnin, "analyse", lambda frames, W, H: seen.append({f["at"] for f in frames}) or analyse(frames, W, H))
    first, second = burnin.full("f.mkv", 0, 1200.0), burnin.full("f.mkv", 0, 1200.0, second=True)
    assert (first["label"], second["label"], first["english"], second["second"]) == ("full", "full", True, True), (first, second)
    assert first["speech_frames"] == second["speech_frames"] == burnin.N and not seen[0] & seen[1] and sm.closed
    assert {2.0, 10.0}.isdisjoint(seen[0])


def test_full_is_unsure_under_the_speech_floor_and_reads_the_silence_after_the_last_speech(monkeypatch):
    """Two short spans of speech hold under MIN_SPEECH_FRAMES keyframes: unsure. The silence after the last speech to
    the end of the file gives silence frames. A file with neither has nothing to read and is unsure too."""
    fake_full(monkeypatch, [[100.0, 104.0], [300.0, 306.0]], burned=lambda t: True)
    r = burnin.full("f.mkv", 0, 1200.0)
    assert (r["label"], r["speech_frames"], r["silence_frames"]) == ("unsure", 3, burnin.N), r
    fake_full(monkeypatch, [[0.0, 600.0]])
    assert burnin.full("f.mkv", 0, 1200.0)["silence_frames"] == burnin.N   # all of them after 600 s
    fake_full(monkeypatch, [])
    assert burnin.full("f.mkv", 0, 1.0)["label"] == "unsure"   # no candidate, no frame, no error


def test_full_fails_when_nothing_decodes_and_before_the_speech_read_without_video(monkeypatch):
    fake_full(monkeypatch, SPANS, sampler=FakeSampler(bad={float(x) for x in range(0, 1201)} | {x / 5 for x in range(6001)}))
    with pytest.raises(RuntimeError, match="no keyframe decoded"):
        burnin.full("f.mkv", 0, 1200.0)
    read = []
    monkeypatch.setattr(burnin.lid, "speech", lambda *a: read.append(a))

    def no_video(path):
        raise ValueError("the file has no video stream")
    monkeypatch.setattr(burnin, "Sampler", no_video)
    with pytest.raises(ValueError):
        burnin.full("f.mka", 0, 1200.0)
    assert not read


def test_full_yields_inside_the_sampling(monkeypatch):
    sm = fake_full(monkeypatch, SPANS)
    monkeypatch.setattr(burnin.lid, "waits", lambda gate, queue, job: (gate, queue, job) == ("g", "q", ("j", 4, 2)))
    assert burnin.full("f.mkv", 0, 1200.0, gate="g", queue="q", job=("j", 4, 2)) == {"yielded": True, "took": pytest.approx(0, abs=5)} and sm.closed
    assert burnin.full("f.mkv", 0, 1200.0)["label"] == "none"


def in_speech(t):
    return any(a <= t <= b for a, b in SPANS)


def test_full_drops_scene_text_in_each_pass_on_its_own_frames(monkeypatch):
    """A nameplate in every fourth stretch of speech makes partial. Each pass reads the lines of its own frames and drops
    it, so both are none. The result keeps the 5 keys with the most occasions."""
    sm = fake_full(monkeypatch, SPANS, burned=lambda t: in_speech(t) and t // 8 % 4 == 0, said=lambda t: "NADIA")
    monkeypatch.setattr(burnin, "scene_text", lambda ocr, frames, real=burnin.scene_text: real(ocr, frames))
    before = burnin.verdict
    labels = []
    monkeypatch.setattr(burnin, "verdict", lambda frames, dur: labels.append(before(frames, dur)["label"]) or before(frames, dur))
    first = burnin.full("f.mkv", 0, 1200.0)
    one = {t for t, _ in sm.det.reads}
    second = burnin.full("f.mkv", 0, 1200.0, second=True)
    two = {t for t, _ in sm.det.reads} - one
    assert labels == ["partial", "none"] * 2 and (first["label"], second["label"]) == ("none", "none"), (labels, first, second)
    assert list(first["scene_text"]) == list(second["scene_text"]) == ["nadia"] and first["scene_text"]["nadia"] >= 3
    assert one and two and all(t % 2 == 0 for t in one) and not any(t % 2 == 0 for t in two)   # keyframes, then frames between
    names = ["ALPHA", "BRAVO", "CHARLIE", "DELTA", "ECHOES", "FOXTROT", "GOLFER"]
    sm = fake_full(monkeypatch, SPANS, burned=in_speech, said=lambda t: names[int(t // 8) % 7])
    found = []
    monkeypatch.setattr(burnin, "scene_text", lambda ocr, frames, real=burnin.scene_text: found.append(real(ocr, frames)) or found[-1])
    r = burnin.full("f.mkv", 0, 1200.0)
    assert len(found[0]) == 7 and r["scene_text"] == dict(sorted(found[0].items(), key=lambda x: -x[1])[:5]), (found, r)


def test_the_rule_runs_under_the_speech_floor(monkeypatch):
    """Three short stretches of speech hold 3 speech frames, so the label is unsure. Their verdict is partial, so the
    rule still runs and the shares leave out the nameplate."""
    spans = [[100.0, 104.0], [300.0, 304.0], [500.0, 504.0]]
    fake_full(monkeypatch, spans, burned=lambda t: any(a <= t <= b for a, b in spans), said=lambda t: "NADIA")
    r = burnin.full("f.mkv", 0, 1200.0)
    assert (r["label"], r["speech_frames"], r["speech_share"], r["scene_text"]) == ("unsure", 3, 0.0, {"nadia": 3}), r


def test_full_reads_each_line_once_and_a_file_with_none_reads_only_for_the_language(monkeypatch):
    """The rule reads every line of a full file once, and language() takes those reads. A file with lines in speech
    and silence alike has no lift, so it is none. Its rule reads nothing, and language() reads 10 frames."""
    sm = fake_full(monkeypatch, SPANS, burned=in_speech)
    r = burnin.full("f.mkv", 0, 1200.0)
    assert (r["label"], r["english"], r["scene_text"], r["lines"]) == ("full", True, {}, burnin.LIMITS["rec_frames"]), r
    assert len(sm.det.reads) == len(set(sm.det.reads)) == 2 * burnin.N   # each speech line once in each recognizer
    sm = fake_full(monkeypatch, SPANS, burned=lambda t: t // 8 % 2 == 0)
    r = burnin.full("f.mkv", 0, 1200.0)
    assert (r["label"], r["scene_text"], r["lines"]) == ("none", {}, burnin.LIMITS["rec_frames"]) and r["silence_share"] > 0.4, r
    assert len(sm.det.reads) == 2 * burnin.LIMITS["rec_frames"]


def fake_quick(monkeypatch, speech, burned=lambda t: False, hdr=False, cueless=False):
    """quick() with no media and no model: hear_window() hears speech(t) a second at a time, and method B sees a line
    on every frame whose time burned(t) names. hdr says the video has a PQ or HLG transfer. Returns the windows heard."""
    heard = []

    def hear(path, idx, a, b, vad):
        heard.append((a, b))
        sp = [[float(t), float(t + 1)] for t in range(int(a), int(b)) if speech(t)]
        joined = []
        for x in sp:
            if joined and x[0] <= joined[-1][1]:
                joined[-1][1] = x[1]
            else:
                joined.append(x)
        return joined, burnin.gaps_of(joined, a, b)
    vad = type(sys)("faster_whisper.vad")
    vad.get_vad_model = lambda: None
    monkeypatch.setitem(sys.modules, "faster_whisper", type(sys)("faster_whisper"))
    monkeypatch.setitem(sys.modules, "faster_whisper.vad", vad)
    monkeypatch.setattr(burnin, "hear_window", hear)
    monkeypatch.setattr(burnin, "Sampler", lambda path: FakeSampler(gop=1, hdr=hdr, cueless=cueless))
    monkeypatch.setattr(burnin, "method_b_lines", lambda pic: {"bot": [(0.85, 0.9, 0.3, 0.6 + (pic[1] % 7) / 100)] if burned(pic[1]) else [], "top": []})
    return heard


def test_quick_with_fakes_sorts_adds_windows_and_is_unsure(monkeypatch):
    talk = lambda t: t % 8 in (1, 2, 3, 4)
    heard = fake_quick(monkeypatch, talk, burned=lambda t: talk(int(t)))
    q = burnin.quick("f.mkv", 0, 3000.0)
    assert (q["result"], q["windows"], q["speech_frames"]) == ("flagged", 10, burnin.N) and len(heard) == 10, q
    fake_quick(monkeypatch, talk)
    assert burnin.quick("f.mkv", 0, 3000.0)["result"] == "clean"
    between = lambda t: any(abs(t - 300 * k) < 10 for k in range(1, 10))   # speech only between the first windows
    heard = fake_quick(monkeypatch, between)
    q = burnin.quick("f.mkv", 0, 3000.0)
    assert (q["result"], q["windows"]) == ("clean", 19) and len(heard) == len(set(heard)) == 19, (q, heard)
    heard = fake_quick(monkeypatch, lambda t: t in (1500, 1501))
    q = burnin.quick("f.mkv", 0, 3000.0)
    assert (q["result"], q["windows"]) == ("unsure", 19) and len(heard) == 19, q
    heard = fake_quick(monkeypatch, talk)
    assert burnin.quick("f.mkv", 0, None) == dict(burnin.quick("f.mkv", 0, 0), took=pytest.approx(0, abs=5), cpu=pytest.approx(0, abs=5))
    q = burnin.quick("f.mkv", 0, 0)
    assert (q["result"], q["windows"], q["hdr"], q["no_cues"], heard) == ("unsure", 0, False, False, [])


def test_quick_is_unsure_at_once_on_a_matroska_file_without_cues(monkeypatch):
    """Each seek in a Matroska file with no cues reads the file up to the time. quick() hears no window then."""
    talk = lambda t: t % 8 in (1, 2, 3, 4)
    for cueless, want in ((True, ("unsure", True, 0, 0)), (False, ("flagged", False, 10, 10))):
        heard = fake_quick(monkeypatch, talk, burned=lambda t: talk(int(t)), cueless=cueless)
        q = burnin.quick("f.mkv", 0, 3000.0)
        assert (q["result"], q["no_cues"], q["windows"], len(heard)) == want, q


def test_quick_is_unsure_on_hdr_video_that_method_b_finds_clean(monkeypatch):
    """Method B misses white text on PQ and HLG video. Such a file that B finds clean is unsure, so full() decides. A
    file that B flags stays flagged."""
    talk = lambda t: t % 8 in (1, 2, 3, 4)
    for hdr, burned, want in ((True, lambda t: False, "unsure"), (False, lambda t: False, "clean"), (True, lambda t: talk(int(t)), "flagged")):
        fake_quick(monkeypatch, talk, burned=burned, hdr=hdr)
        q = burnin.quick("f.mkv", 0, 3000.0)
        assert (q["result"], q["hdr"], q["speech_frames"]) == (want, hdr, burnin.N), q


def test_the_detector_runs_one_thread_with_no_busy_wait(monkeypatch):
    """The ONNX sessions take one thread for a shared host, and the CPU provider."""
    made = []

    class Options:
        def __init__(self):
            self.entries = {}

        def add_session_config_entry(self, k, v):
            self.entries[k] = v

    class Session:
        def __init__(self, path, o, providers):
            made.append((os.path.basename(path), o.intra_op_num_threads, o.inter_op_num_threads, dict(o.entries), providers))

        def get_modelmeta(self):
            return type("M", (), {"custom_metadata_map": {"character": "a\nb"}})()
    ort = type(sys)("onnxruntime")
    ort.SessionOptions, ort.InferenceSession = Options, Session
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "numpy", sys.modules.get("numpy") or type(sys)("numpy"))
    burnin.Ocr("/m")
    assert [m[1:] for m in made] == [(1, 1, {"session.intra_op.allow_spinning": "0"}, ["CPUExecutionProvider"])] * 4
    assert [m[0] for m in made] == [os.path.basename(burnin.MODELS[k][0]) for k in ("det", "ch", "en", "kor")]


HEIGHTS = """
import json, sys
sys.path.insert(0, sys.argv[1])
import numpy as np
from arr_media_guard import burnin
ocr, seen = object.__new__(burnin.Ocr), {}
ocr.np, ocr.chars = np, dict.fromkeys(burnin.REC_HEIGHT, ["<blank>", "a", " "])
ocr.rec = {m: type("S", (), {"run": lambda self, out, feed, m=m: seen.update({m: feed["x"].shape[2]}) or [np.zeros((1, 4, 3), np.float32)]})()
           for m in burnin.REC_HEIGHT}
for m in burnin.REC_HEIGHT:
    ocr.read(np.zeros((360, 640, 3), np.uint8), (100, 300, 400, 330), m)
print(json.dumps(seen))
"""   # the line height that each recognizer gets, with stub sessions, in a Python that holds PyAV


def test_each_recognizer_reads_at_its_training_height():
    """The Korean recognizer gets 32 pixel lines, the height of its training. At 48 it counts more lines in other
    scripts as Korean and fewer Korean lines."""
    r = subprocess.run([pyav_python(), "-c", HEIGHTS, FILES], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-2000:]
    assert json.loads(r.stdout) == {"ch": 48, "en": 48, "kor": 32}


# --- media ------------------------------------------------------------------------------------------------------------

CYCLE, ON, OFF = 8, 1, 5   # someone speaks from 1 to 5 seconds of every 8


def lid_install():
    """(Python, model folder) of the language detection install that ARR_LID_DIR names. The text models are in its
    models folder, as in an install, or in ARR_LID_MODEL_DIR. The test skips without them."""
    lid_dir = os.environ.get("ARR_LID_DIR", "/opt/arr-media-guard-lid")
    py, models = os.path.join(lid_dir, "venv", "bin", "python"), os.environ.get("ARR_LID_MODEL_DIR", os.path.join(lid_dir, "models"))
    if shutil.which("ffmpeg") is None or not os.path.exists(py) or not burnin.ready(models)[0]:
        pytest.skip("needs ffmpeg, and a language detection install with the text models, see ARR_LID_DIR")
    return py, models


# The start of each check in_lid() runs. N is 12 keyframes per class, so a check takes seconds. A fake Silero VAD hears
# each loud frame of 512 samples as speech, and lid.speech() gives the spans of every CYCLE.
PRELUDE = f"""
import json, sys
sys.path.insert(0, sys.argv[1])
import numpy as np
from arr_media_guard import burnin, lid
MODELS, ARGS = sys.argv[2], sys.argv[3:]
burnin.N = 12
vad = type(sys)("faster_whisper.vad")
vad.get_vad_model = lambda: lambda a: (np.abs(a.reshape(-1, 512)).max(axis=1) > 0.1).astype(np.float32)
sys.modules["faster_whisper"], sys.modules["faster_whisper.vad"] = type(sys)("faster_whisper"), vad
lid.speech = lambda *a, **k: {{"spans": [[k * {CYCLE} + {ON}, k * {CYCLE} + {OFF}] for k in range(15)], "cached": True}}
run_full = lambda path, **kw: burnin.full(path, 0, 120.0, model_dir=MODELS, **kw)
out = lambda x: print(json.dumps(x))
"""


def in_lid(code, *args):
    """The JSON line that code prints last with out(). code runs after PRELUDE in the Python of lid_install(), with the
    model folder in MODELS and args in ARGS. The suite's Python has no numpy, so a check of the media runs there."""
    py, models = lid_install()
    r = subprocess.run([py, "-c", PRELUDE + code, FILES, models, *map(str, args)], capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:]
    return json.loads(r.stdout.splitlines()[-1])
LINES = ["Where did you put the keys", "I told you we would be late again", "No", "Come here and look at this",
         "Nobody ever listens to me in this house", "Fine", "We should have left an hour ago", "What is that noise",
         "It is only the wind", "Close the door before the cat gets out", "Are you hungry", "Then we eat now",
         "I never said that and you know it", "Wait", "Tell me what happened at the station"]


def srt(path, cycles):
    stamp = lambda s: f"00:{int(s) // 60:02d}:{int(s) % 60:02d},000"
    with open(path, "w") as f:
        for n, k in enumerate(cycles, 1):
            f.write(f"{n}\n{stamp(k * CYCLE + ON)} --> {stamp(k * CYCLE + OFF)}\n{LINES[k % len(LINES)]}\n\n")
    return path


def make(folder, name, secs=120, vf=None, speech=None, size="640x360", rate=5, ext="mkv", extra=()):
    """A clip of secs at rate frames a second with a keyframe each second. The audio holds a tone while someone
    speaks, by speech(t) as an ffmpeg expression, every CYCLE seconds by default. extra goes to the output."""
    out = os.path.join(folder, f"{name}.{ext}")
    if not os.path.exists(out):
        speech = speech or f"between(mod(t\\,{CYCLE})\\,{ON}\\,{OFF})"
        amg.ffmpeg(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", f"color=c=0x304050:size={size}:rate={rate}:duration={secs}",
                    "-f", "lavfi", "-i", f"aevalsrc=if({speech}\\,0.5*sin(2*PI*440*t)\\,0):s=16000:d={secs}",
                    *(["-vf", vf] if vf else []), "-c:v", "mpeg4", "-q:v", "2", "-g", str(rate), "-c:a", "flac" if ext == "mkv" else "aac",
                    *extra, "-shortest", out], check=True)
    return out


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    lid_install()
    d = str(tmp_path_factory.mktemp("burnin"))
    every = srt(os.path.join(d, "every.srt"), range(15))
    clock = "drawtext=fontfile=/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf:text='%{pts\\:hms}':fontsize=20:fontcolor=white:borderw=2:x=(w-tw)/2:y=h-th-24"
    if not os.path.exists("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"):
        clock = None
    return {"clean": make(d, "clean"),
            "full": make(d, "full", vf=f"subtitles={every}"),
            "top": make(d, "top",   # the subtitles filter reads the old SSA numbers, where 6 is the top centre
                         vf=f"subtitles={every}:force_style='Alignment=6'"),
            "partial": make(d, "partial", vf=f"subtitles={srt(os.path.join(d, 'part.srt'), [2, 3, 10, 11])}"),
            "clock": clock and make(d, "clock", vf=clock),
            "burst": make(d, "burst", speech="between(t\\,60\\,64)"),
            "mid": make(d, "mid", secs=1200, size="320x180", rate=1, speech="lt(abs(t-120*floor(t/120+0.5))\\,10)*gt(t\\,60)"),
            "offset": {ext: make(d, "offset", vf=f"subtitles={every}", ext=ext, extra=("-output_ts_offset", "100")) for ext in ("ts", "mp4", "mkv")},
            "dir": d}


@pytest.mark.parametrize("name, quick, label", [
    ("clean", "clean", "none"),
    ("full", "flagged", "full"),
    ("top", "flagged", "full"),
    ("partial", "flagged", "partial"),
    ("clock", "clean", "none"),
])
def test_the_checks_on_made_up_clips(clips, name, quick, label):
    """A clean clip is clean and none. Lines burned in while someone speaks are flagged and full, at the bottom or at
    the top. Lines in 4 of 15 stretches of speech are partial. A clock at the bottom of every frame is an overlay."""
    if not clips[name]:
        pytest.skip("no DejaVu font for the clock")
    q, r = in_lid("out([burnin.quick(ARGS[0], 0, 120.0), run_full(ARGS[0])])", clips[name])
    assert (q["result"], q["windows"], q["speech_frames"], q["silence_frames"], q["hdr"], q["no_cues"]) == (quick, 1, 12, 12, False, False), q
    assert (r["label"], r["speech_frames"], r["silence_frames"], r["second"], r["spans_cached"]) == (label, 12, 12, False, True), r
    if label == "full":
        assert (r["english"], r["text_lang"], r["script"]) == (True, "eng", "latin") and r["lines_read"] >= 5, r


@pytest.mark.parametrize("trc", ["smpte2084", "arib-std-b67"])
def test_quick_reads_the_transfer_of_pq_and_hlg_video(clips, trc):
    """The sampler reads the transfer from the video stream. A clean PQ or HLG clip is unsure. A burned one is
    flagged, because the lines of a made-up clip are bright enough for method B."""
    tag = f"setparams=color_trc={trc}"
    clean = make(clips["dir"], f"clean-{trc}", vf=tag)
    burned = make(clips["dir"], f"full-{trc}", vf=f"subtitles={os.path.join(clips['dir'], 'every.srt')},{tag}")
    got = in_lid("out([burnin.quick(path, 0, 120.0) for path in ARGS])", clean, burned)
    assert [(q["result"], q["hdr"], q["speech_frames"]) for q in got] == [("unsure", True, 12), ("flagged", True, 12)], got


def test_quick_finds_a_matroska_file_without_cues(clips, tmp_path):
    """ffmpeg writes no cues into a pipe. quick() finds that before it hears a window. A Matroska file with cues
    passes, and so do MP4 and TS files, which seek by other means."""
    path = str(tmp_path / "nocues.mkv")
    with open(path, "wb") as out:
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", clips["full"], "-c", "copy", "-f", "matroska", "-"], stdout=out, check=True)
    q, cues = in_lid("""
cues = []
for path in ARGS[1:]:
    sm = burnin.Sampler(path)
    cues.append(sm.no_cues(120.0))
    sm.close()
out([burnin.quick(ARGS[0], 0, 120.0), cues])""", path, clips["full"], clips["offset"]["mp4"], clips["offset"]["ts"])
    assert (q["result"], q["no_cues"], q["windows"], q["speech_frames"]) == ("unsure", True, 0, 0), q
    assert cues == [False] * 3


def test_quick_adds_the_windows_between_and_is_unsure_without_speech(clips):
    """In a 20-minute file whose speech lies only between the first 10 windows, the 9 windows between find it. A file
    with one burst of speech has under MIN_SPEECH_FRAMES speech keyframes after both rounds: it is unsure."""
    mid, q, rounds, none = in_lid("""
mid, rounds, sample = burnin.quick(ARGS[0], 0, 1200.0), [], burnin.sample
burnin.sample = lambda *a: rounds.append(1) or sample(*a)
q = burnin.quick(ARGS[1], 0, 120.0)
out([mid, q, len(rounds), burnin.quick(ARGS[1], 0, 0)["result"]])""", clips["mid"], clips["burst"])
    assert (mid["result"], mid["windows"]) == ("clean", 19) and mid["speech_frames"] == 12, mid
    assert q["result"] == "unsure" and q["speech_frames"] == 3 and rounds == 2, (q, rounds)
    assert none == "unsure"   # no duration, no windows


def test_the_recognizers_read_every_letter_and_the_spaces(tmp_path):
    """The detector's box holds a shrunk core of the line. The first and last letters and the tails of j and y sit
    outside it, so the crop grows the box first. The English recognizer's space reads as a space."""
    font = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
    if not os.path.exists(font):
        pytest.skip("no DejaVu font")
    lid_install()
    text, png = "In the middle of the year just until", str(tmp_path / "line.png")
    amg.ffmpeg(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=0x304050:size=960x544:d=1", "-vf",
                f"drawtext=fontfile={font}:text='{text}':fontsize=28:fontcolor=white:borderw=2:x=(w-tw)/2:y=h-60", "-frames:v", "1", png], check=True)
    got = in_lid("""
import av
with av.open(ARGS[0]) as c:
    rgb = next(c.decode(video=0)).to_ndarray(format="rgb24")
ocr = burnin.Ocr(MODELS)
boxes = ocr.boxes(rgb)
out([len(boxes)] + [ocr.read(rgb, boxes[0], m)[0] for m in ("en", "ch")])""", png)
    assert got == [1, text, text]


def test_the_second_pass_takes_frames_between_the_keyframes(clips):
    """The first pass takes keyframes, here one each second. The second pass takes frames that are no keyframe, so
    the two passes share no frame. It still finds N of each kind."""
    one, two, first, second = in_lid("""
seen, analyse = [], burnin.analyse
burnin.analyse = lambda frames, W, H: seen.append([f["at"] for f in frames]) or analyse(frames, W, H)
first, second = run_full(ARGS[0]), run_full(ARGS[0], second=True)
out([*seen, first, second])""", clips["full"])
    assert len(set(one)) == len(set(two)) == 24 and not set(one) & set(two), (one, two)
    assert all(t == int(t) for t in one) and not any(t == int(t) for t in two), (one, two)
    assert (first["label"], second["label"], second["second"]) == ("full", "full", True)


def test_full_yields_while_another_hearing_waits(clips, tmp_path):
    """A hearing that waits holds the gate file. The sampling asks after every 10 frames, stops, and answers yielded."""
    gate = str(tmp_path / "lid.turn.gate")
    with open(gate, "w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        r = in_lid("out(run_full(ARGS[0], gate=ARGS[1]))", clips["full"], gate)
    assert r["yielded"] and set(r) == {"yielded", "took"}


FAILS = """
try:
    out(burnin.full(ARGS[0], 0, 120.0, model_dir=ARGS[1]))
except Exception as ex:
    out(f"{type(ex).__name__}: {ex}")
"""   # the error that full() of a clip raises, with the models in ARGS[1]


def test_a_file_whose_keyframes_do_not_decode_fails_the_check(clips):
    got = in_lid("burnin.Sampler.decode = lambda self, p, rgb: None\n" + FAILS, clips["full"], lid_install()[1])
    assert got == "RuntimeError: no keyframe decoded", got


def test_a_missing_model_fails_the_check(clips, tmp_path):
    shutil.copytree(os.path.join(lid_install()[1], burnin.MODEL_SUB), tmp_path / burnin.MODEL_SUB)
    os.remove(tmp_path / burnin.MODEL_SUB / os.path.basename(burnin.MODELS["en"][0]))
    assert burnin.ready(str(tmp_path))[0] is False
    got = in_lid(FAILS, clips["full"], tmp_path)
    assert isinstance(got, str) and "en_PP-OCRv3_rec_infer.onnx" in got, got


KOREAN = ["어디 가는 거야 정말", "나도 잘 모르겠어", "지금 당장 여기서 나가", "그건 내 잘못이 아니야", "우리 다시 만날 수 있을까",
          "문 좀 닫아 줄래", "배고프지 않아", "그럼 이제 먹자", "아무도 내 말을 안 들어", "역에서 무슨 일이 있었는지 말해 봐",
          "늦어서 미안해", "괜찮아 걱정하지 마", "내일 아침에 다시 올게", "그 사람 이름이 뭐였지", "이제 그만 집에 가자"]
THAI = ["คุณจะไปไหน", "ฉันไม่รู้จริงๆ", "ออกไปจากที่นี่เดี๋ยวนี้", "มันไม่ใช่ความผิดของฉัน", "เราจะได้เจอกันอีกไหม", "ปิดประตูหน่อย",
        "หิวไหม", "งั้นกินกันเถอะ", "ไม่มีใครฟังฉันเลย", "บอกฉันว่าเกิดอะไรขึ้นที่สถานี", "พรุ่งนี้เช้าฉันจะกลับมา", "กลับบ้านกันเถอะ"]
ARABIC = ["إلى أين أنت ذاهب", "لا أعرف حقا", "اخرج من هنا الآن", "هذا ليس خطئي", "هل سنلتقي مرة أخرى", "أغلق الباب من فضلك",
          "هل أنت جائع", "إذن لنأكل الآن", "لا أحد يستمع إلي", "أخبرني ماذا حدث في المحطة", "سأعود صباح الغد", "لنذهب إلى البيت"]
HEBREW = ["לאן אתה הולך", "אני באמת לא יודע", "צא מכאן עכשיו", "זו לא אשמתי", "האם ניפגש שוב", "סגור את הדלת בבקשה",
          "אתה רעב", "אז בוא נאכל", "אף אחד לא מקשיב לי", "ספר לי מה קרה בתחנה", "אחזור מחר בבוקר", "בוא נלך הביתה"]
NOISE = ["||||| |||| ||||| |||", "~~~~ ~~~~ ~~~~ ~~~~", "o0o0o0o0o0o0o0", "/// \\\\\\ /// \\\\\\", ".:.:.:.:.:.:.:.:.", "= = = = = = = = ="]


def lines_clip(folder, name, texts, style="", post="", signs=()):
    """A clip whose speech in cycle k shows texts[k % len(texts)], burned in by libass with force_style style. signs
    are (cycle, text) of a line in the top band beside it. post is a filter after the subtitles."""
    stamp = lambda s: f"00:{int(s) // 60:02d}:{int(s) % 60:02d},000"
    path = os.path.join(folder, f"{name}.srt")
    cues = [(k, texts[k % len(texts)]) for k in range(15)] + [(k, "{\\an8}" + t) for k, t in signs]
    with open(path, "w", encoding="utf-8") as f:
        f.writelines(f"{n}\n{stamp(k * CYCLE + ON)} --> {stamp(k * CYCLE + OFF)}\n{t}\n\n" for n, (k, t) in enumerate(cues, 1))
    return make(folder, name, vf=f"subtitles={path}" + (f":force_style='{style}'" if style else "") + post)


PIXELS = ",scale=213:120,scale=640:360:flags=neighbor"   # an English line at this size defeats the Chinese recognizer
UNREAD = (False, None, "other")   # lines in a script the recognizers lack
# full() of a clip, then once more with the Korean reads taken away, as the check read before them
BOTH = """
got = run_full(ARGS[0])
read = burnin.Ocr.read
burnin.Ocr.read = lambda self, rgb, box, model="ch": ("", 0.0) if model == "kor" else read(self, rgb, box, model)
out([got, run_full(ARGS[0])])
"""


@pytest.mark.parametrize("name, texts, style, post, signs, want, before", [
    ("korean-sign", KOREAN, "", "", [(4, "GOLIATHS ARENA"), (11, "GOLIATHS ARENA")], (False, "kor", "cjk"), (None, None, "latin")),
    ("korean", KOREAN, "", "", (), (False, "kor", "cjk"), UNREAD),
    ("thai", THAI, "", "", (), None, None),
    ("arabic", ARABIC, "", "", (), None, None),
    ("hebrew", HEBREW, "", "", (), None, None),
    ("english-italic", ["Where did you put the keys", "I told you we would be late again", "Close the door before the cat gets out"],
     "Fontname=FreeSerif,Italic=1,Outline=2", PIXELS, (), None, None),
    ("english-outline", ["Where did you put the keys", "I told you we would be late again", "Close the door before the cat gets out"],
     "Outline=5", ",scale=160:90,scale=640:360:flags=neighbor", (), None, None),
    ("noise", NOISE, "", "", (), None, None),
])
def test_korean_lines_name_korean_and_other_lines_keep_their_verdict(tmp_path, name, texts, style, post, signs, want, before):
    """Made-up burn-ins, read with the Korean recognizer and with its reads taken away, as before it. Korean lines name
    Korean, also with a clean Latin sign that the Chinese recognizer reads, which named no language before. Thai,
    Arabic, Hebrew, English that the Chinese recognizer fails and noise boxes keep the verdict they had before. libass
    draws each script with a font that fontconfig finds for it."""
    lid_install()
    got, old = in_lid(BOTH, lines_clip(str(tmp_path), name, texts, style, post, signs))
    assert got["label"] == old["label"] and got["lines"] == old["lines"] >= 4, (got, old)
    if want:
        assert ((got["english"], got["text_lang"], got["script"]), (old["english"], old["text_lang"], old["script"])) == (want, before), (got, old)
        assert got["label"] == "full" and got["lines_read"] == got["lines"], got
    else:
        assert {k: got[k] for k in ("english", "text_lang", "script", "lines_read")} == {k: old[k] for k in ("english", "text_lang", "script", "lines_read")}, (got, old)
        assert got["text_lang"] != "kor", got


# Each line has its own count of letters, so no two widths match and the overlay rule keeps them. The Chinese
# recognizer keeps the kana の and drops most other kana.
JAPANESE = ["私の家", "あの人の名前", "これは僕の仕事だ", "東京の駅で何があったの", "君の言葉を信じていいのか", "本当の気持ちを言ってくれ",
            "彼女の写真をどこで見つけたの", "今日の夜は私の家に来て", "それは誰の責任でもない", "この町の外には何もない", "夢の中で母の声を聞いた",
            "あなたの話はもう聞きたくないの"]
KANJI = ["監督 山田", "脚本 佐藤花子", "音楽 鈴木一郎太", "撮影監督 高橋健二", "美術監督 田中誠一郎", "編集 伊藤明美 録音 渡辺大",
         "製作 東京映画社 配給 大阪劇場", "原作 中村真理子 企画 小林正樹", "主題歌 山本一郎 作詞 加藤恵美", "制作協力 京都動画 音響監督 吉田",
         "色彩設計 松本千尋 撮影 井上和彦 編集", "総作画監督 木村大輔 美術設定 林健太郎"]   # Japanese credits in kanji alone
SIMPLIFIED = ["别担心", "你饿了吗", "那我们吃饭吧", "现在马上离开这里", "我真的不知道怎么办", "这件事根本不是我的错", "我们以后还会再见面吗",
              "请你现在就把那扇门关上", "告诉我车站到底发生了什么", "对不起我今天早上又迟到了", "根本没有人愿意听我说这些话",
              "你到底要去哪里为什么不告诉我"]
TRADITIONAL = ["別擔心", "你餓了嗎", "那我們吃飯吧", "現在馬上離開這裡", "我真的不知道怎麼辦", "這件事根本不是我的錯", "我們以後還會再見面嗎",
               "請你現在就把那扇門關上", "告訴我車站到底發生了什麼", "對不起我今天早上又遲到了", "根本沒有人願意聽我說這些話",
               "你到底要去哪裡為什麼不告訴我"]
DIGITS = ["1 2 3", "10 20 30", "100 200 300", "1000 2000 3000", "4 8 15 16 23 42 108", "00 11 22 33 44 55 66", "3 14 15 92 65 35 89 79 32",
          "271 828 182 845 904 523 536", "12 34", "7 77 777 7777 77777", "98 76 54 32 10 98 76 54 32 10", "5 55 555"]   # lines read with no letters
PLATE = [(4, "102室84944"), (11, "102室84944")]   # a number plate in the top band, one Han letter among digits
# full() of a clip, and language() of its frames once more with cjk_letters and cjk_lines at 0: every line read at
# rec_conf adds its Han and kana letters.
CJK_BOTH = """
got = {}
language = burnin.language
burnin.language = lambda ocr, frames: got.update(ocr=ocr, frames=frames) or language(ocr, frames)
v = run_full(ARGS[0])
burnin.LIMITS.update(cjk_letters=0, cjk_lines=0)
out([v, language(got["ocr"], got["frames"])])
"""


@pytest.mark.parametrize("name, texts, signs, want, every", [
    ("japanese", JAPANESE, (), (False, "jpn", "cjk"), (False, "jpn", "cjk")),
    ("japanese-kanji", KANJI, (), (False, "chi", "cjk"), (False, "chi", "cjk")),
    ("simplified", SIMPLIFIED, (), (False, "chi", "cjk"), (False, "chi", "cjk")),
    ("traditional", TRADITIONAL, (), (False, "chi", "cjk"), (False, "chi", "cjk")),
    ("plate", DIGITS, PLATE, (None, None, None), (False, "chi", "cjk")),
    ("korean-plate", KOREAN, PLATE, (False, "kor", "cjk"), (False, "kor", "cjk")),
])
def test_han_and_kana_lines_name_their_language(tmp_path, name, texts, signs, want, every):
    """Made-up burn-ins in Simplified and Traditional Chinese name Chinese. The Chinese recognizer keeps the kana の,
    so Japanese text names Japanese. Japanese credits in kanji alone name Chinese. A number plate with one Han letter
    beside lines of digits names no language. It named Chinese in 2.26.0, as it does when every line counts. Beside
    Korean lines the plate names nothing either way."""
    lid_install()
    got, old = in_lid(CJK_BOTH, lines_clip(str(tmp_path), name, texts, "Fontsize=26", signs=signs))
    assert got["label"] == "full" and got["lines"] >= 4, got
    assert ((got["english"], got["text_lang"], got["script"]), (old["english"], old["text_lang"], old["script"])) == (want, every), (got, old)


@pytest.mark.parametrize("ext", ["ts", "mp4", "mkv"])
def test_a_file_that_starts_late_runs_on_its_own_clock(clips, ext):
    """A file whose times start at 100 s, as a TS recording or a remux that kept its times. The keyframe times run
    from the file's start, as the speech times do, so the checks see the burned lines."""
    start, q, r, key, frame = in_lid("""
import av
with av.open(ARGS[0]) as c:
    start = c.start_time / 1e6
q, r, sm = burnin.quick(ARGS[0], 0, 120.0), run_full(ARGS[0]), burnin.Sampler(ARGS[0])
key, frame = sm.keyframe(30.5)[0], sm.frame_at(30.5)[0]
sm.close()
out([start, q["result"], r, key, frame])""", clips["offset"][ext])
    assert start >= 99.9 and q == "flagged"
    assert (r["label"], r["speech_frames"]) == ("full", 12), r
    assert 29.9 < key < 31.2 and 30.5 <= frame < 31.2   # a TS seek lands on the next keyframe


def test_the_keyframe_read_skips_the_packets_before_a_keyframe(clips):
    """A TS file has no index, so a seek lands on any packet. keyframe() reads on to the next keyframe."""
    got = in_lid("""
sm = burnin.Sampler(ARGS[0])
got = [sm.keyframe(t)[0] for t in (2.5, 7.3, 13.9, 44.4)]
sm.close()
out(got)""", clips["offset"]["ts"])
    assert len({round(k % 1, 3) for k in got}) == 1 and all(t - 1 <= k <= t + 1.1 for k, t in zip(got, (2.5, 7.3, 13.9, 44.4))), got


def test_the_video_is_the_first_stream_that_is_no_cover(tmp_path):
    """Cover art comes as a video stream marked attached_pic, and it may come first. A file with no other video
    fails."""
    lid_install()
    audio = str(tmp_path / "audio.mka")
    amg.ffmpeg(["ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=5", audio], check=True)
    got = in_lid("""
import av
stream = lambda disposition, width: type("V", (), {"disposition": disposition, "codec_context": type("C", (), {"width": width, "height": 360, "color_trc": 1,
                                                                                                             "name": "h264"})()})()
cover, video = stream(av.stream.Disposition.attached_pic, 200), stream(av.stream.Disposition.default, 640)
box_ = type("Box", (), {"start_time": None, "close": lambda self: None})()
box_.streams = type("S", (), {"video": [cover, video]})()
real, av.open = av.open, lambda path, **kw: box_
sm = burnin.Sampler("cover.mp4")
got = [sm.v is video, sm.size, sm.start, sm.hdr]
box_.streams.video = [cover]
for path in ("cover.mp4", ARGS[0]):
    try:
        burnin.Sampler(path)
        got.append(None)
    except ValueError as ex:
        got.append(str(ex))
    av.open = real
out(got)""", audio)
    assert got == [True, [640, 352], 0.0, False, "the file has no video stream", "the file has no video stream"], got


def test_the_video_is_never_a_still_image_track_before_it(monkeypatch):
    """A cover picture can come as a video track of a still-image codec. The sampler takes the film after it, and a file
    of still images alone takes its first, see decide.main_video(). A fake av module, so it runs without PyAV."""
    stream = lambda name, pic=0: types.SimpleNamespace(disposition=pic, codec_context=types.SimpleNamespace(width=640, height=360, color_trc=1, name=name))
    cover, still, film = stream("png", 1), stream("mjpeg"), stream("h264")
    box_ = types.SimpleNamespace(start_time=None, close=lambda: None, streams=types.SimpleNamespace(video=[cover, still, film]))
    monkeypatch.setitem(sys.modules, "av", types.SimpleNamespace(open=lambda path, **kw: box_, stream=types.SimpleNamespace(
        Disposition=types.SimpleNamespace(attached_pic=1))))
    assert burnin.Sampler("film.mkv").v is film
    box_.streams.video = [cover, still]
    assert burnin.Sampler("film.mkv").v is still
    box_.streams.video = [film, types.SimpleNamespace(disposition=0, codec_context=None)]   # PyAV has no decoder for the second track
    assert burnin.Sampler("film.mkv").v is film


def test_a_seek_goes_by_the_films_own_index(monkeypatch):
    """A seek with no stream goes by the first video stream, so with a cover picture first it landed at 0. The sampler
    seeks by the film, with the time in the film's time base. A fake av module, so it runs without PyAV."""
    import fractions
    seeks = []
    cc = lambda name: types.SimpleNamespace(width=640, height=360, color_trc=1, name=name, flush_buffers=lambda: None)
    cover, film = (types.SimpleNamespace(disposition=0, time_base=fractions.Fraction(1, 1000), codec_context=cc(n)) for n in ("mjpeg", "h264"))
    box_ = types.SimpleNamespace(start_time=2_000_000, close=lambda: None, streams=types.SimpleNamespace(video=[cover, film]),
                                 seek=lambda *a, **k: seeks.append((a, k)), demux=lambda v: iter(()), decode=lambda v: iter(()))
    monkeypatch.setitem(sys.modules, "av", types.SimpleNamespace(open=lambda path, **kw: box_, stream=types.SimpleNamespace(
        Disposition=types.SimpleNamespace(attached_pic=1))))
    sm = burnin.Sampler("film.mkv")
    assert sm.keyframe(30) == (None, None) and sm.frame_at(60) == (None, None)
    assert seeks == [((32000,), {"backward": True, "any_frame": False, "stream": film}), ((62000,), {"backward": True, "any_frame": False, "stream": film})]


SAMPLES = """import json, sys
sys.path.insert(0, sys.argv[1])
from arr_media_guard import burnin
sm = burnin.Sampler(sys.argv[2])
try:
    print(json.dumps([sm.v.codec_context.name, [sm.keyframe(t)[0] for t in (30, 60, 90)], [round(sm.frame_at(t)[0]) for t in (30, 60, 90)]]))
finally:
    sm.close()
"""   # the sampler's film and its samples at 30, 60 and 90 s, in a Python that holds PyAV


def pyav_python():
    """This Python when it holds PyAV, else the venv of the language detection install that ARR_LID_DIR names, where
    the burn-in check runs. Skips with neither."""
    for py in (sys.executable, os.path.join(os.environ.get("ARR_LID_DIR", "/opt/arr-media-guard-lid"), "venv", "bin", "python")):
        if os.path.exists(py) and subprocess.run([py, "-c", "import av"], capture_output=True).returncode == 0:
            return py
    pytest.skip("needs PyAV here or in the venv of ARR_LID_DIR")


@pytest.mark.parametrize("cover", ["first", "second", "none"])
def test_the_samples_of_a_film_with_a_cover_track_land_where_asked(tmp_path, cover):
    """A real file of 2 minutes with a keyframe every 2 s, and a one-frame MJPEG cover before or after the film."""
    py = pyav_python()
    if not (shutil.which("ffmpeg") and shutil.which("mkvmerge")):
        pytest.skip("needs ffmpeg and mkvmerge")
    run = lambda *argv: subprocess.run(argv, check=True, capture_output=True)
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=24:duration=120", "-c:v", "libx264", "-preset", "ultrafast", "-g",
        "48", "-threads", "1", str(tmp_path / "film.mkv"))
    run("ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=120x180", "-frames:v", "1", "-c:v", "mjpeg", str(tmp_path / "cover.mkv"))
    parts = {"first": ["cover.mkv", "film.mkv"], "second": ["film.mkv", "cover.mkv"], "none": ["film.mkv"]}[cover]
    run("mkvmerge", "-q", "-o", str(tmp_path / "f.mkv"), *[str(tmp_path / p) for p in parts])
    got = json.loads(run(py, "-c", SAMPLES, FILES, str(tmp_path / "f.mkv")).stdout)
    assert got == ["h264", [30.0, 60.0, 90.0], [30, 60, 90]], got


TAGGED = """import sys
sys.path.insert(0, sys.argv[1])
from arr_media_guard import avwindow, burnin
sm = burnin.Sampler(sys.argv[2])
print(sm.v.codec_context.name)
sm.close()
sys.exit(avwindow.main(sys.argv[2], 0, 0.0, 1.0))
"""   # the sampler's film, then a window of 1 s, in a Python that holds PyAV


def test_a_tag_that_is_not_utf8_opens(tmp_path):
    """The software tag (ISFT) of a real AVI held the byte 0xc0, which is not UTF-8. PyAV raised UnicodeDecodeError when
    it opened the file, so the burn-in check ended in an error. The sampler and the window open it with the byte replaced."""
    py = pyav_python()
    if not shutil.which("ffmpeg"):
        pytest.skip("needs ffmpeg")
    path = tmp_path / "tag.avi"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=160x90:rate=24:duration=2", "-c:v", "mpeg4", str(path)], check=True)
    data = bytearray(path.read_bytes())
    data[data.find(b"ISFT") + 10] = 0xc0   # inside "Lavf..."
    path.write_bytes(data)
    r = subprocess.run([py, "-c", TAGGED, FILES, str(path)], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.split() == ["mpeg4"], r.stderr[-500:]


def test_method_b_needs_enough_strokes_with_dark_on_both_sides():
    """Bright strokes 2 pixels wide with dark pixels on both sides make a line, at 8 strokes a row or more. 7 strokes
    are too few. Strokes with a mid-grey edge on one side are no subtitle."""
    twelve, eight, seven, grey = in_lid("""
def frame(n, edge=None):
    Y = np.full((360, 480), 20, np.uint8)
    for i in range(n):
        x = 240 - 6 * n + 12 * i
        Y[300:313, x:x + 2] = 230
        if edge:
            Y[300:313, x + 2:x + 5] = edge
    return Y
out([burnin.method_b_lines(frame(n, edge)) for n, edge in ((12, None), (8, None), (7, None), (12, 145))])""")
    assert len(twelve["bot"]) == 1 and twelve["top"] == []
    assert len(eight["bot"]) == 1 and seven["bot"] == []
    assert grey["bot"] == []   # 145 is within 90 of the stroke's 230


def test_a_window_ends_where_its_audio_ends():
    """A window past the end of the audio holds less audio than asked. Its speech and its silence end where the
    audio ends, so no silence keyframe lands after it."""
    got = in_lid("""
vad = lambda a: (np.abs(a.reshape(-1, 512)).max(axis=1) > 0.1).astype(np.float32)
tone = lambda a, b: (np.sin(np.arange(int(a * 16000), int(b * 16000)) * 0.17) * 16000).astype(np.int16)
quiet = lambda a, b: np.zeros(int((b - a) * 16000), np.int16)
got = []
for pcm in (np.concatenate([tone(0, 6.016), quiet(6.016, 10)]), np.concatenate([quiet(0, 4), tone(4, 10)])):
    lid.extract = lambda path, idx, a, secs, pcm=pcm: pcm.tobytes()
    got.append(burnin.hear_window("f.mkv", 0, 100.0, 130.0, vad))
out(got)""")
    assert got[0] == [[[100.0, 106.016]], [[106.016, 110.0]]], got
    assert got[1] == [[[104.0, 110.0]], [[100.0, 104.0]]], got   # Silero frames end at 110.016
