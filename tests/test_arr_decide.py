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
"""Unit tests for decide.py, the flag decision rules. They run on TEST_POLICY, a fixed copy of the example policy, so
a change to a policy file never fails them.

Run: pytest tests/test_arr_decide.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from arr_media_guard import checks, decide, lid  # noqa: E402

TEST_POLICY = {"kids": {"genres": {"radarr": ["Family"], "sonarr": ["Children", "Family"]}, "profiles": ["Kids"],
                        "studios": ["Studio A"]},
               "audio": {"english": ["original"], "foreign": ["original", "english"], "foreign_kids": ["english", "original"]},
               "subtitles": {"english": ["forced"], "foreign": ["full", "sdh", "forced", "dub"]},
               "sparse_events": 1.5, "forced_flag_events": 4.0, "density_min_minutes": 15, "min_confidence": 0.7,
               "forced_clear": {"events": 10.0, "english_only_audio": True, "reference_ratio": 0.8}}


def test_the_decision_rules(monkeypatch):
    monkeypatch.setattr(decide, "POLICY", decide.POLICY)   # the live policy comes back after the test
    decide.set_policy(TEST_POLICY)

    def ff(*streams):   # ffprobe shape: (type, lang, title, channels, default, forced, commentary)
        return {"streams": [{"codec_type": c, "channels": ch, "tags": {"language": l, "title": ti},
                             "disposition": {"default": d, "forced": fo, "comment": co}} for c, l, ti, ch, d, fo, co in streams]}

    def mk(typ, lang, name, dflt, forced=False, uid=None, **kw):   # mkvmerge -J track
        return {"type": typ, "properties": dict(language=lang, track_name=name, default_track=dflt, forced_track=forced, uid=uid, **kw)}

    # English film, Portuguese default audio and a Portuguese default subtitle
    d = decide.decide(ff(("video", None, None, 0, 1, 0, 0), ("audio", "por", "Brazilian Portuguese", 6, 1, 0, 0), ("audio", "eng", "English", 6, 0, 0, 0),
                  ("subtitle", "por", "", 0, 1, 0, 0), ("subtitle", "eng", "SDH", 0, 0, 0, 0)), "English")
    assert d["edits"] == [["track:a1", 0, 1], ["track:a2", 1, 0], ["track:s1", 0, 1]] and not d["undecided"], d
    assert decide.plan_class(d) == "English original: audio switched, foreign subtitle off", decide.plan_class(d)
    # English film: a forced English subtitle stays default, by flag or by title. A full English one and a forced Portuguese one are cleared.
    d = decide.decide(ff(("audio", "eng", "", 6, 1, 0, 0), ("subtitle", "eng", "", 0, 1, 1, 0), ("subtitle", "eng", "", 0, 1, 0, 0),
                  ("subtitle", "por", "", 0, 1, 1, 0), ("subtitle", "eng", "English (Forced)", 0, 1, 0, 0)), "English")
    assert d["edits"] == [["track:s2", 0, 1], ["track:s3", 0, 1]] and "forced por" in d["notes"][0], d
    # English already plays first: the flags change only to leave exactly one default audio track, on the track that plays
    assert decide.decide(ff(("audio", "eng", "", 6, 1, 0, 0), ("audio", "rum", "", 6, 0, 0, 0)), "English")["edits"] == []
    d = decide.decide(ff(("audio", "eng", "", 6, 1, 0, 0), ("audio", "rum", "", 6, 1, 0, 0)), "English")
    assert d["edits"] == [["track:a2", 0, 1]] and d["rules"] == ["audio default flag fixed"], d
    assert decide.decide(ff(("audio", "eng", "", 6, 0, 0, 0), ("audio", "hin", "", 6, 0, 0, 0)), "English")["edits"] == [["track:a1", 1, 0]]
    assert [t["role"] for t in decide.classify(ff(("audio", "eng", "cmt", 2, 0, 0, 0), ("audio", "eng", "Director's Comm", 2, 0, 0, 0)))] == ["commentary"] * 2
    # a default in the right language stays, even a late track, and AC3 5.1 keeps its place before TrueHD 7.1
    assert decide.decide(ff(("audio", "eng", "French", 6, 0, 0, 0), ("audio", "por", "", 6, 0, 0, 0), ("audio", "eng", "English", 6, 1, 0, 0)), "English")["edits"] == []
    assert decide.decide(ff(("audio", "eng", "AC3 5.1", 6, 1, 0, 0), ("audio", "eng", "TrueHD 7.1", 8, 0, 0, 0)), "English")["edits"] == []
    # anime in mkvmerge shape with UIDs: jpn becomes the default audio, the full English subtitle beats signs and songs
    d = decide.decide({"tracks": [mk("video", "und", "", True), mk("audio", "eng", "English dub", True, uid=11, audio_channels=2),
                           mk("audio", "jpn", "", False, uid=12, audio_channels=2), mk("subtitles", "eng", "Signs & Songs", True, True, uid=13),
                           mk("subtitles", "eng", "Full", False, uid=14)]}, "Japanese")
    assert d["edits"] == [["track:=11", 0, 1], ["track:=12", 1, 0], ["track:=13", 0, 1], ["track:=14", 1, 0]], d
    assert d["path"] == "foreign original, original audio", d["path"]
    # foreign audio: a title-only "Forced" English subtitle and a commentary subtitle never beat the full one
    d = decide.decide(ff(("audio", "fre", "", 6, 1, 0, 0), ("subtitle", "eng", "English Forced", 0, 0, 0, 0), ("subtitle", "eng", "Commentary", 0, 0, 0, 0),
                  ("subtitle", "eng", "English", 0, 0, 0, 0)), "French")
    assert d["edits"] == [["track:s3", 1, 0]], d
    # foreign audio with no English subtitle: only a forced foreign subtitle loses its default flag
    d = decide.decide(ff(("audio", "jpn", "", 2, 1, 0, 0), ("subtitle", "por", "", 0, 1, 1, 0), ("subtitle", "spa", "", 0, 1, 0, 0)), "Japanese")
    assert d["edits"] == [["track:s1", 0, 1]], d
    # foreign title with an English dub titled English and a third language: the English rule. A bare eng tag abstains.
    d = decide.decide(ff(("audio", "spa", "", 2, 1, 0, 0), ("audio", "eng", "English", 2, 0, 0, 0), ("subtitle", "eng", "", 0, 1, 0, 0)), "Japanese")
    assert d["edits"] == [["track:a1", 0, 1], ["track:a2", 1, 0], ["track:s1", 0, 1]] and not d["wrong_language"], d
    assert d["edit_rules"] == ["audio switched", "audio switched", "English subtitle off"], d["edit_rules"]
    d = decide.decide(ff(("audio", "spa", "", 2, 1, 0, 0), ("audio", "eng", "", 2, 0, 0, 0), ("subtitle", "eng", "", 0, 1, 0, 0)), "Japanese")
    assert d["abstain"] == "original_missing_bare_tag", d
    # an untagged main track may be the original: undecided. An unknown original with an untagged track is undecided too.
    d = decide.decide(ff(("audio", "und", "", 2, 1, 0, 0), ("audio", "eng", "", 6, 0, 0, 0)), "Japanese")
    assert d["edits"] == [] and "untagged" in d["undecided"] and d["reasons"] == ["untagged_may_be_original"], d
    assert decide.decide(ff(("audio", "eng", "", 2, 1, 0, 0), ("audio", "und", "", 6, 0, 0, 0)), None)["undecided"]
    assert decide.codes(None) == decide.codes("") == decide.codes("und") == decide.codes("Unknown") == set()
    # Japanese series with only Portuguese and Spanish audio: nothing changes, wrong language
    d = decide.decide(ff(("audio", "por", "", 2, 1, 0, 0), ("audio", "spa", "", 2, 0, 0, 0), ("subtitle", "por", "", 0, 1, 0, 0)), "Japanese")
    assert d["edits"] == [] and d["wrong_language"] and not d["undecided"], d
    # untagged audio is never the wrong language
    d = decide.decide(ff(("audio", "und", "", 6, 1, 0, 0), ("audio", "por", "", 2, 0, 0, 0)), "English")
    assert d["edits"] == [] and not d["wrong_language"], d
    # commentary and audio description never become the default, the 6ch English track wins over the 2ch one
    d = decide.decide(ff(("audio", "eng", "Director's Commentary", 2, 1, 0, 0), ("audio", "eng", "", 2, 0, 0, 0), ("audio", "eng", "", 6, 0, 0, 0),
                  ("audio", "por", "", 6, 0, 0, 0)), "English")
    assert d["edits"] == [["track:a1", 0, 1], ["track:a3", 1, 0]] and "a3 (6ch) plays first" in d["notes"][0], d
    assert decide.decide(ff(("audio", "eng", "English AD", 2, 1, 0, 0), ("audio", "eng", "English", 2, 0, 0, 0)), "English")["edits"] == [
        ["track:a1", 0, 1], ["track:a2", 1, 0]]
    assert decide.classify(ff(("audio", "eng", "DVS", 2, 1, 0, 0)))[0]["role"] == "description"
    assert decide.classify(ff(("audio", "eng", "Adventure", 2, 1, 0, 0)))[0]["role"] == "main"
    # text that is not the dialogue is commentary: production notes, trivia, pop-up facts. Its words never match the speech.
    notes = ("Production Notes", "Info Text", "Infotext", "Trivia Track", "Fact Track", "Pop-up Facts", "Easter Eggs", "Notes")
    assert [(t["role"], t["extra"]) for t in decide.classify(ff(*[("subtitle", "eng", n, 0, 0, 0, 0) for n in notes]))] == [("commentary", True)] * len(notes)
    assert decide.classify(ff(("audio", "eng", "Trivia Track", 2, 0, 0, 0)))[0]["role"] == "commentary"
    # dialogue with "notes" or "track" in a longer title keeps its role
    dialogue = ("English (TL Notes)", "Full Subtitles + TL notes", "main track", "Soundtrack subtitle", "Sing-a-long", "for main audio",
                "Information", "Signs & Songs")
    assert [t["role"] for t in decide.classify(ff(*[("subtitle", "eng", n, 0, 0, 0, 0) for n in dialogue]))] == ["full"] * 7 + ["forced"]
    # each title as a subtitle and as an audio track. A word that only contains a notes word ("Trivial", "Lollipop",
    # "Artifact") keeps the role, and SDH or CC in the title wins over the notes words. A title that negates commentary
    # ("No Commentary") holds the dialogue.
    notes = ("Notes", "Notes:", "[Notes]", "notes.", "Production Note", "Production Notes", "Pop Up Video", "Pop-Up Video", "Popup", "Pop-Ups",
             "K-Pop Up Close", "Info Text", "Infotext", "Information Text", "Trivia", "Trivia (Forced)", "Fact Track", "Easter Eggs",
             "Easter Egg Guide", "Fun & Trivia", "Easter.Eggs.2023.1080p.WEB", "Pop.Up.S01E01.1080p", "The.Trivia.Hour.S02E03",
             "Text Commentary", "Commentary (no subtitles)", "Non-English Commentary", "Commentary (spoiler-free)")
    kept = {"sdh": ("Pop-on CC", "English CC (pop-up)", "SDH", "English SDH"), "forced": ("Songs & Signs", "Signs & Songs", "Signs", "Forced"),
            "full": ("TL Notes", "English (TL Notes)", "Notes (English)", "English Notes", "Notes - English", "Producer's Notes", "Director's Notes",
                     "Liner Notes", "Notes from the Underground", "Notes on a Scandal", "Lollipop Upgrade", "Info", "Information", "Trivial",
                     "Trivial.Matters.S01E01.720p", "Fun Facts", "Factoids", "Artifact Track", "Easter Parade", "Annotations", "Anmerkungen",
                     "Curiosidades", "Anecdotes", "Nerd Track", "English", "Japanese", "Tagalog", "Português (Brasil)", "Français", "Deutsch",
                     "中文", "Full", "No Commentary", "Commentary-free", "Commentary free", "Without Commentary", "w/o Commentary",
                     "Non-Commentary", "English - No Commentary", "English [No Commentary]")}
    want = {n: ("commentary", "commentary") for n in notes} | {n: (r, "main") for r, ns in kept.items() for n in ns}
    role = lambda kind, n: decide.classify(ff((kind, "eng", n, 2, 0, 0, 0)))[0]["role"]
    assert {n: (role("subtitle", n), role("audio", n)) for n in want} == want
    # English only as commentary (flag or title): the wrong language, nothing changes
    d = decide.decide(ff(("audio", "por", "", 6, 1, 0, 0), ("audio", "eng", "", 2, 0, 0, 1)), "English")
    assert d["edits"] == [] and d["wrong_language"], d
    # English audio titled "English - No Commentary" is the main audio, so it becomes the default
    d = decide.decide(ff(("audio", "por", "", 6, 1, 0, 0), ("audio", "eng", "English - No Commentary", 2, 0, 0, 0)), "English")
    assert d["edits"] == [["track:a1", 0, 1], ["track:a2", 1, 0]] and not d["wrong_language"], d
    # checks. A header of 10:05 on a file whose video and audio stop at 1:02:00.
    size = 4.6e9
    hdr = {"container": {"properties": {"duration": 605 * 10**9, "writing_application": "mkvmerge v92.0"}},
            "tracks": [{"type": "video", "properties": {"pixel_dimensions": "1920x1080", "tag_bps": "9400000"}},
                       {"type": "audio", "properties": {"tag_bps": "448000"}}]}
    assert decide.checks(hdr, size, 62, stored_end=3720) == [("duration", {"why": "The file says it runs 10:05, but the video and audio stop at "
                                                                                 "1:02:00. Players may show the wrong length."})]
    # The stored end decides alone, at 40 percent of it. The BPS tags make no length, and the ceiling no longer counts
    # (61 Mbit/s here).
    alerts = lambda end: [k for k, _ in decide.checks(hdr, size, 0, stored_end=end)]
    assert (alerts(1000), alerts(1010), alerts(440), alerts(430), alerts(605)) == ([], ["duration"], [], ["duration"], [])
    assert decide.checks({"container": {"properties": {"duration": 700 * 10**9}}, "tracks": []}, size, 0, stored_end=500) == []   # 40 percent exactly
    # With no stored end, or a read that found none, the 50 Mbit/s ceiling decides.
    assert [k for k, _ in decide.checks(hdr, size, 62)] == ["duration"] == alerts(0) and "61 Mbit/s" in decide.checks(hdr, size, 0)[0][1]["why"]
    film = {"container": {"properties": {"duration": 7200 * 10**9}}, "tracks": []}
    assert decide.checks(film, 7200 * 45e6 / 8, 120) == [] == decide.checks(film, 7200 * 45e6 / 8, 120, stored_end=0)
    # runtime. Sonarr alerts only on a short file.
    short = {"container": {"properties": {"duration": 605 * 10**9}}, "tracks": [{"type": "video", "properties": {"pixel_dimensions": "1920x1080"}}]}
    assert decide.checks(short, 0.5e9, 62) == [("runtime", {"runs": "10:05", "listed": 62})]
    assert decide.checks(short, 0.5e9, 9) == [] and decide.checks(short, 0.5e9, 11) == []
    double = {"container": {"properties": {"duration": 5400 * 10**9}}, "tracks": []}
    assert [k for k, _ in decide.checks(double, 2e9, 44)] == ["runtime"] and decide.checks(double, 2e9, 44, shorter_only=True) == []
    assert [k for k, _ in decide.checks(short, 0.5e9, 62, shorter_only=True)] == ["runtime"]
    assert decide.codes("Portuguese (Brazil)") == {"por", "pob"} and decide.codes("German") == {"ger", "deu"} and decide.codes("jpn") == {"jpn", "jap"}
    # mkvmerge records with statistics: 100 minutes, so 150 events are 1.5 a minute
    def rec(*tracks):
        return {"container": {"properties": {"duration": 6000 * 10**9, "writing_application": "mkvmerge v92.0"}},
                "tracks": [mk(typ, lang, name, dflt, forced, uid=uid, **kw) for typ, lang, name, dflt, forced, uid, kw in tracks]}
    # "English - Alien Only" stays on under English audio, and so does a sparse unflagged track
    d = decide.decide(rec(("audio", "eng", "", True, False, 1, {}), ("subtitles", "eng", "English - Alien Only", True, False, 2, {})), "English")
    assert d["edits"] == [], d
    d = decide.decide(rec(("audio", "eng", "", True, False, 1, {}), ("subtitles", "eng", "", True, False, 2, {"tag_number_of_frames": "40"})), "English")
    assert d["edits"] == [], d
    # a full English track goes off, so the forced English track comes on
    d = decide.decide(rec(("audio", "eng", "", True, False, 1, {}), ("subtitles", "eng", "", True, False, 2, {"tag_number_of_frames": "1500"}),
                   ("subtitles", "eng", "Forced", False, True, 3, {"tag_number_of_frames": "30"})), "English")
    assert d["edits"] == [["track:=2", 0, 1], ["track:=3", 1, 0]], d
    assert d["rules"] == ["English subtitle off", "forced English subtitle on"], d["rules"]
    # a dense track flagged forced is a full subtitle. With English the only audio language and TMDB listing English
    # alone, it goes off and loses the forced flag. With other spoken languages or TMDB unknown, the flag stays and the
    # decision abstains. Under 10 events a minute the flag is the only sign of what the release meant to show, so the
    # decision abstains too.
    dense_cc = rec(("audio", "eng", "English", True, False, 1, {}), ("subtitles", "eng", "CC", True, True, 2, {"tag_number_of_frames": "1500"}))
    d = decide.decide(dense_cc, "English", spoken=["eng"])
    assert d["edits"] == [["track:=2", 0, 1], ["track:=2", 0, 1, decide.FORCED_FLAG]] and "forced_flag_cleared_dense" in d["reasons"], d
    assert d["edit_rules"] == ["English subtitle off", "forced flag cleared"] and decide.invariants(d["tracks"], d["edits"], "english", {"eng"}) == [], d
    for spoken, code in ((None, "forced_flag_kept_tmdb_unknown"), (["eng", "por", "spa"], "forced_flag_kept_spoken")):
        d = decide.decide(dense_cc, "English", spoken=spoken)
        assert d["edits"] == [] and d["abstain"] == "dense_forced_flag_english_only" and code in d["reasons"], d
    # a foreign original that plays its English dub needs no TMDB answer
    assert decide.decide(dense_cc, "French")["edits"] == [["track:=2", 0, 1], ["track:=2", 0, 1, decide.FORCED_FLAG]]
    d = decide.decide(rec(("audio", "eng", "", True, False, 1, {}), ("subtitles", "eng", "", True, True, 2, {"tag_number_of_frames": "650"})), "English")
    assert d["edits"] == [] and "flagged forced but has 6.5 events a minute, English is the only" in d["undecided"], d
    # the same track in a Hindi dual-audio release goes off: the flag is for the Hindi audio
    d = decide.decide(rec(("audio", "hin", "", True, False, 1, {}), ("audio", "eng", "", False, False, 2, {}),
                   ("subtitles", "eng", "English_Full", True, True, 3, {"tag_number_of_frames": "1500"})), "English")
    assert d["edits"] == [["track:=1", 0, 1], ["track:=2", 1, 0], ["track:=3", 0, 1]] and not d["undecided"], d
    # a PGS track counts two frames per subtitle: 500 frames in 100 minutes is 2.5 events a minute, flagged forced, so it stays on
    d = decide.decide(rec(("audio", "eng", "", True, False, 1, {}),
                   ("subtitles", "eng", "", True, True, 2, {"tag_number_of_frames": "500", "codec_id": "S_HDMV/PGS"})), "English")
    assert d["edits"] == [], d
    # a forced flag on a dense track does not count, and the dub transcript comes last
    d = decide.decide(rec(("audio", "fre", "", True, False, 1, {}), ("subtitles", "eng", "English (dub)", False, False, 2, {"tag_number_of_frames": "1400"}),
                   ("subtitles", "eng", "English", False, True, 3, {"tag_number_of_frames": "1500"})), "French")
    assert d["edits"] == [["track:=3", 1, 0]], d
    # the title beats the tag: audio tagged eng and titled French is French. "UK Dub / Japanese Score" stays English.
    d = decide.decide(rec(("audio", "eng", "French", True, False, 1, {}), ("subtitles", "eng", "", False, False, 2, {"tag_number_of_frames": "1500"})), "French")
    assert d["edits"] == [["track:=2", 1, 0]], d
    assert d["tracks"][0]["conf"] == decide.TITLE_WINS and decide.classify(rec(("audio", "eng", "English", True, False, 1, {})))[0]["conf"] == decide.AGREE
    assert decide.title_language("UK Dub / Japanese Score") is None and decide.title_language("国语") == "chi"
    assert decide.title_language("English Subtitles", "s") == "eng" and decide.title_language("English Subtitles") is None
    # an audio title that names a dub names its language, so an English dub of a Japanese show is sure. The full English
    # subtitle then goes off, as beside a track titled English.
    assert decide.title_language("English Dub") == "eng" and decide.title_language("English Dubbed") == "eng"
    d = decide.decide(rec(("audio", "eng", "English Dub", True, False, 1, {}),
                          ("subtitles", "eng", "English Closed Captions", True, False, 2, {"tag_number_of_frames": "1500"})), "Japanese")
    assert (d["undecided"], d["edits"], d["tracks"][0]["conf"]) == (None, [["track:=2", 0, 1]], decide.AGREE), d
    # an und tag takes the language its title names ("English DTS 5.1"), and so does a subtitle. An und "English forced"
    # track that translates sign language stays on under English audio.
    assert decide.classify(rec(("audio", "und", "English DTS 5.1", True, False, 1, {})))[0]["lang"] == "eng"
    signs = rec(("audio", "eng", "", True, False, 1, {}), ("subtitles", "und", "English forced", True, True, 2, {"tag_number_of_frames": "100"}))
    assert decide.decide(signs, "English")["edits"] == [], decide.decide(signs, "English")
    # a track titled SDH that measures sparse contradicts itself. Under other audio, when the best English track is then a
    # forced one, the decision abstains.
    sparse_sdh = rec(("audio", "por", "", True, False, 1, {}), ("subtitles", "eng", "English (SRT)", False, True, 2, {"tag_number_of_frames": "30"}),
                ("subtitles", "eng", "English (SDH)", True, False, 3, {"tag_number_of_frames": "130"}))
    assert decide.decide(sparse_sdh, "Portuguese")["abstain"] == "sparse_full_title", decide.decide(sparse_sdh, "Portuguese")
    # the app says Spanish, and the only audio is tagged eng with no language in its title: undecided. A title that names
    # English, or a release name that does, lets the file decide.
    bare = rec(("audio", "eng", "", True, False, 1, {}), ("subtitles", "eng", "English", True, True, 2, {"tag_number_of_frames": "655"}))
    assert decide.decide(bare, "Spanish")["undecided"].startswith("the app says Spanish") and decide.decide(bare, "Spanish")["reasons"] == ["original_missing_bare_tag"]
    dub = rec(("audio", "eng", "", True, False, 1, {}), ("subtitles", "eng", "", True, False, 2, {"tag_number_of_frames": "1500"}))
    assert decide.decide(dub, "Spanish")["undecided"] and decide.decide(dub, "Spanish", release="Film.A.2009.ENGLiSH.1080p")["edits"] == [["track:=2", 0, 1]]
    titled = rec(("audio", "eng", "English", True, True, 1, {}), ("subtitles", "eng", "English", True, False, 2, {}))
    assert decide.decide(titled, "Japanese", kids=True)["edits"] == [["track:=2", 0, 1]]
    # kids rule: a Japanese kids film with an English dub plays the dub with subtitles off. Without the flag it plays Japanese.
    kid = rec(("audio", "jpn", "", True, False, 1, {}), ("audio", "eng", "", False, False, 2, {}),
              ("subtitles", "eng", "", True, False, 3, {"tag_number_of_frames": "1500"}))
    d = decide.decide(kid, "Japanese", kids=True)
    assert d["edits"] == [["track:=1", 0, 1], ["track:=2", 1, 0], ["track:=3", 0, 1]] and d["path"] == "foreign kids title, English dub", d
    assert decide.decide(kid, "Japanese")["edits"] == []
    assert decide.kids_title("radarr", ["Animation", "Action"]) is False and decide.kids_title("sonarr", ["Children"]) is True
    assert decide.kids_title("radarr", ["Drama"], "Kids") is True
    assert decide.kids_title("radarr", ["Fantasy", "Animation"], studio="Studio A") is True
    # invariants on hand-made bad states: two audio defaults after an audio move, commentary default, a full English subtitle on
    # under English audio, and an English original that plays Portuguese
    ts = decide.classify(rec(("audio", "por", "", True, False, 1, {}), ("audio", "eng", "", False, False, 2, {}),
                      ("audio", "eng", "Commentary", False, False, 3, {}), ("subtitles", "eng", "", False, False, 4, {"tag_number_of_frames": "1500"})))
    text = lambda broken: [t for _, t in broken]
    assert text(decide.invariants(ts, [["track:=1", 0, 1], ["track:=2", 1, 0], ["track:=3", 1, 0], ["track:=4", 1, 0]], "english", {"eng"})) == [
        "2 audio tracks would be default", "commentary track a3 would be default", "full English subtitle s1 would stay on under English audio"]
    assert decide.invariants(ts, [["track:=4", 1, 0]], "english", {"eng"}) == [
        ("inv_audio_not_policy_target", "the English original would play por audio, the policy wants original")]
    # the invariants follow the policy: with SDH allowed under English audio, an SDH track may stay on
    ts2 = decide.classify(rec(("audio", "eng", "", True, False, 1, {}), ("subtitles", "eng", "SDH", True, False, 2, {"tag_number_of_frames": "1500"})))
    assert [c for c, _ in decide.invariants(ts2, [], "english", {"eng"})] == ["inv_full_english_subtitle_on"]
    decide.set_policy(dict(TEST_POLICY, subtitles=dict(TEST_POLICY["subtitles"], english=["forced", "sdh"])))
    try:
        assert decide.invariants(ts2, [], "english", {"eng"}) == []
    finally:
        decide.set_policy(TEST_POLICY)
    assert decide.invariants(ts, [["track:=1", 0, 1], ["track:=2", 1, 0]], "english", {"eng"}) == []
    # audio verdicts. ffmpeg's output line says 48 kHz stereo, so 20 seconds decode 1,920,000 samples.
    ok = {"n": 1922128, "max": -4.0, "errors": 0, "window": 20, "ran": True, "cut": False, "rate": 48000, "ch": 2}
    quiet = dict(ok, max=-91.0); seek = dict(ok, errors=1); lossy = dict(ok, n=1500000, errors=3)
    empty = dict(ok, n=0, max=None); failed = dict(empty, ran=False, errors=2)
    none = {}
    assert decide.audio_verdict(none, 0, [ok, ok, ok]) == (None, [])
    assert decide.audio_verdict(none, 0, [seek, seek, seek]) == (None, [])   # an error at the seek, nothing lost
    assert decide.audio_verdict(none, 0, [quiet, quiet, quiet])[0] == "the audio is silent at all 3 places checked"
    assert decide.audio_verdict(none, 0, [quiet, ok, ok]) == (None, ["the audio is silent at 1 of 3 places checked"])
    assert decide.audio_verdict(none, 0, [lossy, lossy, lossy])[0] == "the audio fails to play at all 3 places checked"
    cut = dict(empty, cut=True, errors=1, at=6120)   # the late sample of a 120-minute film starts at 102 minutes
    assert decide.audio_verdict(none, 0, [ok, ok, cut], runtime=120)[0] == "the file is cut off before the last place checked"
    assert decide.audio_verdict(none, 0, [ok, ok, cut])[0] is None                  # no listed runtime, no cross-check
    assert decide.audio_verdict(none, 0, [ok, ok, cut], runtime=100)[0] is None     # the late sample starts past 95 percent of it
    tail = ["the file may end early, near the last place checked"]
    assert decide.audio_verdict(none, 0, [ok, ok, dict(ok, n=1899000, cut=True, errors=1)]) == (None, tail)
    assert decide.audio_verdict(none, 0, [ok, ok, dict(ok, n=1286000, cut=True, errors=1)])[0] is None   # 67 percent, still only a doubt
    assert decide.audio_verdict(none, 0, [ok, ok, empty]) == (None, ["no audio plays at the last place checked, maybe because the file says it runs longer than it does"])
    assert decide.audio_verdict(none, 0, [failed, failed, failed]) == (None, ["the audio check could not run at 3 of 3 places"])   # EACCES, bad map
    assert decide.audio_verdict(none, 0, [quiet, quiet, failed]) == (None, ["the audio check could not run at 1 of 3 places"])
    assert decide.audio_verdict(none, None, []) == ("the file has no audio track", [])
    assert decide.audio_verdict(none, 0, [ok, dict(ok, n=960000), ok]) == (None, ["part of the audio is missing, and only 50% of it plays where it was checked"])
    # a track the container calls 6 channels decodes 2: the ratio uses ffmpeg's 2, so seek errors lose nothing
    assert decide.audio_verdict({"tracks": [{"type": "audio", "properties": {"audio_channels": 6}}]}, 0, [seek, seek, seek]) == (None, [])
    tagged = {"container": {"properties": {"writing_application": "mkvmerge v92.0"}},
              "tracks": [{"type": "video", "properties": {"tag_duration": "01:30:00.000000000"}},
                         {"type": "audio", "properties": {"tag_duration": "01:00:00.000000000"}}]}
    assert decide.audio_verdict(tagged, 0, [ok, ok, ok]) == (None, ["the audio stops at 1:00:00, but the video runs to 1:30:00"])
    got = decide.parse_sample("[x] [info] n_samples: 0\n[aac] [error] bad\n[m] [error] File is broken, keyframes not correctly marked!\n"
                       "[info] Output #0, null, to 'pipe:':\n[info]   Stream #0:0: Audio: pcm_s16le, 48000 Hz, 5.1(side), s16, 4608 kb/s\n"
                       "[x] [info] n_samples: 20\n[x] [info] max_volume: -91.0 dB")
    assert got == {"n": 20, "max": -91.0, "errors": 1, "ran": True, "cut": False, "rate": 48000, "ch": 6}, got
    assert decide.parse_sample("[fatal] Stream map '' matches no streams.", 234)["ran"] is False
    chap = "[matroska,webm @ 0x6339] [error] Chapter end time 2553676000000 before start 2553717000000"   # an inverted chapter, as ffmpeg opens the file
    assert decide.parse_sample(f"{chap}\n[x] [info] n_samples: 20")["errors"] == 0 and decide.parse_sample(f"{chap} again\n")["errors"] == 1
    qt = "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x64b8] [error] Referenced QT chapter track not found"   # a chapter reference to a missing track
    assert decide.parse_sample(f"{qt}\n[x] [info] n_samples: 20")["errors"] == 0 and decide.parse_sample(f"{qt} again\n")["errors"] == 1
    assert [decide.channels(x) for x in ("mono", "stereo", "5.1(side)", "7.1", "2.1", "quad", "12 channels", "weird")] == [1, 2, 6, 8, 3, 4, 12, None]
    assert decide.codes("Latvian") == {"lav"} and decide.codes("Irish") == {"gle"} and decide.codes("Maltese") == {"mlt"}
    # a heard language that agrees makes a bare tag certain. One that disagrees wins at HEARD (a Spanish film tagged eng).
    assert decide.language("eng", None, "eng") == ("eng", decide.AGREE, "tag only, heard eng") and decide.language("jap", None, "jpn")[1] == decide.AGREE
    assert decide.language("eng", None, "spa")[:2] == ("spa", decide.HEARD) and decide.language("und", None, "eng")[:2] == ("eng", decide.HEARD)
    d = decide.decide(bare, "Spanish", heard={"a1": "spa"})
    assert d["edits"] == [] and not d["undecided"] and d["path"] == "foreign original, original audio" and "heard_language" in d["reasons"], d
    d = decide.decide(dub, "Spanish", heard={"a1": "eng"})   # heard English confirms the bare tag, so the English dub plays with subtitles off
    assert d["edits"] == [["track:=2", 0, 1]] and "heard_confirms" in d["reasons"] and d["tracks"][0]["conf"] == decide.AGREE, d
    assert decide.decide(bare, "Spanish", heard={"a2": "spa"})["abstain"] == "original_missing_bare_tag"   # a subtitle position is never heard
    assert decide.decide(ff(("audio", "und", "", 2, 1, 0, 0), ("audio", "eng", "", 6, 0, 0, 0)), "Japanese", heard={"a1": "jpn"})["edits"] == []
    # language tags: a tag changes on two agreeing signals only, and the heard language is one of them
    table = decide.language_table("English language name | ISO 639-3 code | ISO 639-2 code | ISO 639-1 code\n-----+-----\n"
                           "English | eng | eng | en\nSpanish | spa | spa | es\nFrench | fre | fre | fr\nItalian | ita | ita | it\n"
                           "Portuguese | por | por | pt\nHindi | hin | hin | hi\nKorean | kor | kor | ko\nChinese | chi | chi | zh\n"
                           "Japanese | jpn | jpn | ja\nYue Chinese | yue | |\nFilipino | fil | fil |\nUndetermined | und | und |")
    assert table[0]["en"] == "eng" and table[1]["fil"] == "fil" and "yue" not in table[0] and decide.ietf_form("ZH-hant-tw-x-a") == "zh-Hant-TW"
    tagged = lambda *ts: rec(*[(typ, lang, name, dflt, False, uid, {"language_ietf": ietf} if ietf else {}) for typ, lang, ietf, name, dflt, uid in ts])
    langs = tagged(("audio", "und", None, "English", True, 1), ("audio", "und", None, "Español", False, 2), ("audio", "und", None, "Português", False, 3),
                   ("audio", "und", None, "Commentary", False, 4))   # und tracks titled by language
    assert decide.retag(langs, table=table)["ask"] == {"a1", "a2", "a3"}   # und main tracks are heard first, the commentary never
    r = decide.retag(langs, {"a1": "eng", "a2": "spa", "a3": "por"}, {"eng"}, table)
    assert r["edits"] == [["track:=1", "en", "und", decide.LANG_EDIT], ["track:=1", "en", None, decide.LANG_IETF],   # the undo deletes the new BCP 47 tag
                          ["track:=2", "es", "und", decide.LANG_EDIT], ["track:=2", "es", None, decide.LANG_IETF],
                          ["track:=3", "pt", "und", decide.LANG_EDIT], ["track:=3", "pt", None, decide.LANG_IETF],
                          ["track:=4", 1, None, decide.COMMENTARY_FLAG]] and r["set"] == {"a1": "eng", "a2": "spa", "a3": "por"}, r   # its title reads as commentary
    assert r["rules"] == ["language tag set"] * 6 + ["commentary flag set"] and r["notes"][2] == "a3 und -> pt: heard por, a dub beside the eng original track", r
    spa_eng = tagged(("audio", "eng", "en", "", True, 1), ("subtitles", "eng", "en", "", False, 2))   # a Spanish film tagged eng
    assert decide.retag(spa_eng, {"a1": "spa"}, {"spa"}, table)["edits"] == [["track:=1", "es", "eng", decide.LANG_EDIT]]
    spoken_eng = decide.retag(spa_eng, {"a1": "spa"}, {"spa"}, table, spoken={"eng", "spa"})   # TMDB lists English as spoken, which never backs the tag
    assert spoken_eng["edits"] == [["track:=1", "es", "eng", decide.LANG_EDIT]] and spoken_eng["notes"] == ["a1 eng/en -> es: heard spa, and the item's original language"]
    assert decide.retag(spa_eng, {"a1": "fre"}, {"eng"}, table, spoken={"eng", "fre"})["edits"] == []   # French heard in an English film stays a note
    assert decide.retag(spa_eng, {"a1": "kor"}, {"eng"}, table)["edits"] == [] and decide.retag(spa_eng, {}, {"spa"}, table)["edits"] == []
    ja_title = tagged(("audio", "eng", "en", "Japanese", False, 1), ("audio", "eng", None, "English", True, 2))   # a Japanese film, both tracks tagged eng
    r = decide.retag(ja_title, {}, {"jpn"}, table)   # the title and the original agree, but nothing heard it: the tag stays until the heard language agrees
    assert r["edits"] == [] and r["ask"] == {"a1"} and r["notes"] == ['a1 keeps eng/en: eng (tagged eng); jpn (the title "Japanese"), no heard language'], r
    assert decide.retag(ja_title, {"a1": "jpn"}, {"jpn"}, table)["edits"] == [["track:=1", "ja", "eng", decide.LANG_EDIT]]
    assert decide.retag(ja_title, {"a1": "eng"}, {"jpn"}, table)["edits"] == []   # the muxer copied the title onto the English dub
    dub = tagged(("audio", "eng", "en-US", "Hindi", True, 1))   # a Hindi dub tagged English: heard and the title beat the tag and the item
    assert decide.retag(dub, {"a1": "hin"}, {"eng"}, table)["edits"] == [["track:=1", "hi", "eng", decide.LANG_EDIT], ["track:=1", "hi", "en-US", decide.LANG_IETF]]
    fre_und = tagged(("audio", "fre", "und", "", True, 1))   # the BCP 47 tag says und, TMDB says French
    assert decide.retag(fre_und, {}, {"fre"}, table)["edits"] == [] and decide.retag(fre_und, table=table)["ask"] == {"a1"}
    assert decide.retag(fre_und, {"a1": "fre"}, {"fre"}, table)["edits"] == [["track:=1", "fr", "fre", decide.LANG_EDIT], ["track:=1", "fr", "und", decide.LANG_IETF]]
    yue = tagged(("audio", "und", "yue", "", True, 1), ("audio", "und", "cmn-Hant", "", False, 2))   # a BCP 47 tag inside Chinese stays
    assert [e[1] for e in decide.retag(yue, {"a1": "chi", "a2": "chi"}, {"chi"}, table)["edits"]] == ["yue", "yue", "cmn-Hant", "cmn-Hant"]
    by_hand = tagged(("audio", "eng", "en", "", True, 1), ("subtitles", "eng", "en", "", True, 2))   # the PGS track tagged by hand
    assert decide.retag(by_hand, {}, {"eng"}, table)["edits"] == [] and decide.retag(by_hand, {}, {"eng"}, table)["notes"] == [] and not decide.retag(by_hand, table=table)["ask"]
    subs = tagged(("subtitles", "chi", "zh-Hant", "Traditional", False, 1), ("subtitles", "eng", "en-us", "", False, 2),
                  ("subtitles", "und", None, "English", False, 3), ("subtitles", "eng", "fr-CA", "French", False, 4), ("audio", "zxx", None, "", True, 5))
    r = decide.retag(subs, {}, {"eng"}, table)   # a subtitle is never heard, so it keeps its language, even when its two tags disagree
    assert r["edits"] == [["track:=2", "en-US", "eng", decide.LANG_EDIT], ["track:=2", "en-US", "en-us", decide.LANG_IETF]] and r["set"] == {} and not r["ask"], r
    assert r["rules"] == ["language tag form"] * 2 and r["notes"][-1].startswith("s4 keeps eng/fr-CA"), r
    # subtitle text: the read language is one more signal, and a read language with no second signal keeps the tag
    en = ["Where have you been? I called you three times."] * 10
    assert decide.text_language(en)[0] == "eng" and decide.text_language(en[:2])[0] is None
    st = tagged(("audio", "eng", None, "", True, 1), ("subtitles", "eng", None, "", True, 2), ("subtitles", "eng", None, "French", False, 3))
    r = decide.retag(st, table=table, read={"s1": "rum", "s2": "fre"})
    assert r["mismatch"] == ["subtitle track 1 is tagged English, but its text reads as Romanian"] and r["set"] == {"s2": "fre"} and decide.retag(st, table=table)["to_read"] == {"s2"}, r
    assert decide.sidecar_language("eng", ("rum", 1.0, ""), {"eng"})[:2] == ("rum", False) and decide.sidecar_language("eng", ("eng", 1.0, ""), {"eng"}) is None
    assert decide.retag(st, table=table, read={"s1": "rum"})["wrong"] == {"s1": "rum"}   # a lone wrong language loses the default it has
    signs = tagged(("audio", "eng", None, "", True, 1), ("subtitles", "eng", None, "Forced", True, 2))   # a forced English track stays on
    assert decide.decide(signs, "English", wrong={"s1": "rum"})["edits"] == [["track:=2", 0, 1]] and decide.decide(signs, "English")["edits"] == []
    und_sub = tagged(("audio", "eng", None, "", True, 1), ("subtitles", "und", None, "", False, 2))
    assert decide.retag(und_sub, table=table, read={"s1": "fre"})["set"] == {"s1": "fre"}   # an und tag claims nothing, so the read language sets it
    und = tagged(("audio", "und", None, "English", True, 1))
    assert decide.retag(und, {"a1": "spa"}, {"eng"}, table, spoken={"spa"})["edits"] == []   # a tie: the title and the original against heard and spoken
    assert decide.retag(tagged(("audio", "und", None, "", True, 1)), {"a1": "cze"}, {"eng"}, table, spoken={"cze"})["edits"][0][1] == "cze"   # spoken, und only
    d = decide.with_tags(decide.decide(langs, "English"), r := decide.retag(langs, {"a1": "eng"}, {"eng"}, table))
    assert d["edits"][-3:] == [["track:=1", "en", "und", decide.LANG_EDIT], ["track:=1", "en", None, decide.LANG_IETF],
                               ["track:=4", 1, None, decide.COMMENTARY_FLAG]] and decide.plan_class(d) == "English original: commentary flag set, language tag set", d
    assert decide.with_tags(dict(d, undecided="x", edits=[]), r)["edits"] == []
    after = tagged(("audio", "eng", "en", "English", True, 1))
    assert decide.unapplied(after, [["track:=1", "en", "und", decide.LANG_EDIT], ["track:=1", 1, 0]]) == [] and decide.unapplied(after, [["track:=1", "es", "und", decide.LANG_EDIT]])
    # the video verdict: seek noise before the first frame, damage after it, the null muxer, lost frames and a cut
    frames = lambda n, t0=0.0: "\n".join(f"[Parsed_showinfo_0 @ 0x1] [info] n: {i} pts: {i} pts_time:{t0 + i / 24:.6g} duration:1"
                                         for i in range(n))
    seek = "[h264 @ 0x2] [error] co located POCs unavailable\n[hevc @ 0x3] [error] PPS changed between slices.\n"
    w = decide.parse_window(seek + frames(120))
    assert (w["frames"], w["errors"], w["late"], w["empty"]) == (120, 0, False, False) and decide.bad_window(w) is None, w
    dmg = decide.parse_window(frames(120) + "\n[h264 @ 0x2] [error] error while decoding MB 4 12, bytestream 33215")
    assert dmg["errors"] == 1 and decide.bad_window(dmg) == "1 playback error"
    assert decide.bad_window(decide.parse_window(frames(120) + "\n[matroska,webm @ 0x3] [error] 0x00 at pos 12 (0xc) invalid as first byte of an EBML number"))
    assert decide.parse_window(frames(120) + "\n[vist#0:0/h264 @ 0x4] [dec:h264 @ 0x5] [warning] corrupt decoded frame")["errors"] == 1
    assert decide.parse_window(frames(120) + "\n[null @ 0x4] [error] Application provided invalid, non monotonically increasing dts to muxer")["errors"] == 0
    gap = decide.parse_window(frames(30) + "\n" + frames(30, 3.0))
    assert gap["gap"] > decide.GAP and decide.bad_window(gap).endswith("missing")
    late = decide.parse_window(frames(50, 612.4))   # the seek landed in zeros, and video came back 612 s on
    assert decide.bad_window(late) == "no video" and decide.bad_window(decide.parse_window(frames(120, 7.3))) is None   # a TS seek
    empty = decide.parse_window("[out#0/null @ 0x6] [warning] Output file is empty, nothing was encoded")
    assert empty["empty"] and not empty["noisy"] and decide.bad_window(empty) is None
    cut = decide.parse_window("[matroska,webm @ 0x3] [error] File ended prematurely")
    assert cut["cut"] and cut["ran"] and not cut["noisy"] and cut["errors"] == 0 and decide.bad_window(cut) is None
    scan = decide.parse_window("[matroska,webm @ 0x3] [error] Element at 0x80000000 ending at 0x500000000 exceeds containing master element\n"
                        + frames(120))   # a seek with no index read through the damage
    assert scan["errors"] == 1 and decide.bad_window(scan)
    at = lambda w, s, **k: dict(w, at=s, **k)
    ok = at(w, 300)
    assert decide.video_verdict([], [ok, ok, ok]) == (None, [])
    assert decide.video_verdict([], [at(dmg, 150), ok, ok]) == (None, ["1 playback error at 2:30"])
    assert decide.video_verdict([], [at(dmg, 150), ok, at(late, 2550)])[0] == (
        "the video is broken at 2 of 3 places checked: 1 playback error at 2:30 and no video at 42:30")
    assert decide.video_verdict([], [ok, ok, at(empty, 2550)]) == (None, ["no video at 42:30"])
    assert decide.video_verdict([0.3, 0.5], [])[0].startswith("the file has blank gaps at 2 of 256")
    assert decide.video_verdict([0.3], [ok, ok, ok]) == (None, ["the file has a blank gap at 30% of the file size"])   # no play time
    gap = lambda when: decide.video_verdict([0.3], [ok, ok, ok], when=[when])[1]   # owner 2026-10-16: as the whole-file check says it
    assert gap(164.164) == ["the file has a blank gap at 2:44"] and gap(None) == ["the file has a blank gap at 30% of the file size"]
    assert gap("start") == ["the file has a blank gap before the video starts"] and gap("end") == ["the file has a blank gap after the video and audio end"]
    assert decide.video_verdict([], [ok, ok, at(cut, 2550)]) == (None, ["no video at 42:30, where the file is cut off"])
    capped = at(decide.parse_window(frames(3), rc=1), 1502, stopped="read over 512 MiB")   # a killed window never counts as bad
    assert decide.video_verdict([], [capped, capped, ok]) == (None, [])   # the read cap alone is no doubt
    slow = dict(capped, stopped="ran over 60 s")
    assert decide.video_verdict([], [slow, ok, ok]) == (None, ["the video check at 25:02 ran over 60 s, so the file may have no usable index"])
    met = lambda w, **k: decide.video_verdict([], [at(dict(w, **k), 964), ok, ok])[1]   # a stopped window that met errors names them
    assert met(capped, errors=4) == ["the video check at 16:04 read over 512 MiB and met 4 playback errors on the way, so the file may have no usable index"]
    assert met(slow, errors=1) == ["the video check at 16:04 ran over 60 s and met 1 playback error on the way, so the file may have no usable index"]
    assert met(capped, frames=0, empty=True, noisy=True) == [
        "the video check at 16:04 read over 512 MiB and found no frame, with errors on the way, so the file may have no usable index"]
    assert decide.bad_window(dict(empty, noisy=True, cut=True)) == "no video"
    assert decide.parse_window("[mpeg4 @ 0x7] [error] low_delay flag set incorrectly, clearing it\n" + frames(120))["errors"] == 0
    # libavformat's line for a chapter that ends before it starts is noise from any demuxer, also from avwindow.py. Only
    # the whole line matches, so damage and another demuxer line still count.
    chap = "[matroska,webm @ 0x61bb] [error] Chapter end time 2553676000000 before start 2553717000000"
    for line in (chap, "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x1] [error] Chapter end time -9 before start -5", "[matroska,webm @ 0x0] [error] Chapter end time 5 before start 9"):
        assert decide.parse_window(f"{line}\n" + frames(120))["errors"] == 0 and decide.noise(line), line
    assert decide.parse_window(f"{chap}\n" + frames(120) + "\n[h264 @ 0x2] [error] error while decoding MB 4 12, bytestream 33215")["errors"] == 1
    for line in (f"{chap} at 1:02", f"x {chap}", "[matroska,webm @ 0x3] [error] Chapter end time unknown", chap.replace("Chapter", "Track")):
        assert decide.parse_window(frames(120) + f"\n{line}")["errors"] == 1 and not decide.noise(line), line
    # The mov demuxer's line for a chapter reference to a missing track is noise too, as ffmpeg and avwindow.py write it,
    # with or without its level tag. A decode error after it still counts, and so does any other text.
    qt = "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x58a7bbeb8300] [error] Referenced QT chapter track not found"
    for line in (qt, "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x0] [error] Referenced QT chapter track not found", qt.replace("[error] ", "")):
        assert decide.parse_window(f"{line}\n" + frames(120))["errors"] == 0 and decide.noise(line) and decide.chapter(line), line
    assert decide.parse_window(f"{qt}\n" + frames(120) + "\n[h264 @ 0x2] [error] error while decoding MB 4 12, bytestream 33215")["errors"] == 1
    for line in (f"{qt} at 1:02", f"x {qt}", qt.replace("QT chapter", "QT timecode"), qt.replace("not found", "not found 2")):
        assert decide.parse_window(frames(120) + f"\n{line}")["errors"] == 1 and not decide.noise(line), line
    assert decide.parse_window(f"{qt}\n" + frames(120))["frames"] == 120 and decide.parse_window(f"{qt}\n")["noisy"] is False
    unknown = decide.parse_window("[vist#0:0/none @ 0x8] [error] Decoding requested, but no decoder found for: none\n[fatal] Error opening output files", 234)
    assert unknown["nodecoder"] and not unknown["encrypted"] and decide.video_verdict([], [at(unknown, 263), at(unknown, 1316), ok])[0] is None
    enc = decide.parse_window("[matroska,webm @ 0x9] [error] mov FourCC not found encv.\n" + "[vist#0:0/none @ 0x8] [error] Decoding requested, but no "
                       "decoder found for: none\n[fatal] Error opening output files", 234)
    assert enc["encrypted"] and decide.video_verdict([], [at(enc, 263), at(enc, 1316), ok])[0].startswith("the video is encrypted")
    # the header check's parser: a Cluster at 1000 ms with a video block and a laced audio block of 3 frames, then Cues
    el = lambda i, data: i.to_bytes((i.bit_length() + 7) // 8, "big") + bytes([0x80 | len(data)]) + data
    block = lambda track, rel, lace=b"": bytes([0x80 | track]) + rel.to_bytes(2, "big") + (b"\x02" + lace if lace else b"\x00") + b"data"
    cluster = el(decide.CLUSTER, el(decide.TIMESTAMP, (1000).to_bytes(2, "big")) + el(decide.SIMPLEBLOCK, block(1, 0)) + el(decide.SIMPLEBLOCK, block(2, 40, b"\x02")))
    cues = el(decide.CUES, el(decide.CUEPOINT, el(decide.CUETIME, (1000).to_bytes(2, "big")) + el(decide.CUETRACKPOS, el(decide.CUETRACK, b"\x01"))))
    assert decide.stream_ends(b"\x1f\x43\xb6\x75junk" + cluster + cues, {1: 42, 2: 32}) == {1: 1042, 2: 1136}   # a Cluster id in data never counts
    assert decide.stream_ends(cluster[:-3], {1: 42, 2: 32}) == {1: 1042} and decide.stream_ends(b"no clusters here", {}) is None
    assert decide.last_cues(cues[decide.element(cues, 0)[1]:]) == {1: 1000}
    assert (decide.remove_track(24, 21), decide.remove_track(6, 3), decide.remove_track(6, 1), decide.remove_track(502, 1)) == (True, True, False, False)
    assert decide.subtitle_plan([], [15], {15: 10033}, 6737, 112) == ([], [15], None)   # a track timed for another cut
    assert decide.subtitle_plan([2], [], {2: 3471}, 1172, 20) == ([2], [], None)   # one runaway line
    assert decide.subtitle_plan([], [2], {2: 1391}, 1187, 24) == ([], [], "the video and audio stop at 19:47, but the listed runtime is 24 "
                                                                   "minutes, and the subtitles run to 23:11")   # a cut file
    assert decide.subtitle_plan([], [2], {2: 125}, 118, 2) == ([2], [], None)   # complete, many late lines ending near the end: a trim
    assert decide.subtitle_plan([2], [], {2: 900}, 700, 0)[2].endswith("no runtime is listed to tell whether the file is cut short")
    assert decide.subtitle_plan([], [2], {2: 3600}, 600, 12)[2].startswith("the video and audio stop at 10:00")   # a cut plus one runaway line
    srt = "1\n00:00:01,000 --> 00:00:02,500\nkept\n\n2\n00:01:50,000 --> 13:30:00,000\ncut\ntwo lines\n\n3\n00:02:10,000 --> 00:02:11,000\ngone\n"
    assert decide.trim_srt(srt, 120.023) == ("1\n00:00:01,000 --> 00:00:02,500\nkept\n\n2\n00:01:50,000 --> 00:02:00,023\ncut\ntwo lines\n",
                                      {"events": 3, "cut": 1, "dropped": 1})
    blank = "1\n00:00:01,000 --> 00:00:02,000\nfirst\n\nafter a blank\n\n2\n00:03:00,000 --> 00:03:01,000\ngone\n\nwith it\n"
    assert decide.trim_srt(blank, 120) == ("1\n00:00:01,000 --> 00:00:02,000\nfirst\n\nafter a blank\n", {"events": 2, "cut": 0, "dropped": 1})
    try:
        decide.trim_srt("no timing\n\n" + srt, 120)
        raise AssertionError("a first block with no timing line must raise")
    except ValueError:
        pass


def test_the_apps_file_languages_back_only_the_heard_language_of_an_und_track(monkeypatch):
    """Sonarr's languages for the file are one more signal for an und main audio track (docs/design.md, "Language
    tags"). The list names every language of the file, so it backs the heard language only, and never tags alone."""
    monkeypatch.setattr(decide, "POLICY", TEST_POLICY)
    table = decide.language_table("English language name | ISO 639-3 code | ISO 639-2 code | ISO 639-1 code\n-----+-----\n"
                                  "English | eng | eng | en\nSpanish | spa | spa | es\nJapanese | jpn | jpn | ja\nOriya | ori | ori | or\n")
    probe = lambda *ts: {"container": {"properties": {"duration": 1440 * 10**9}}, "tracks": [
        {"type": "audio", "codec": "AAC", "properties": {"language": lang, "track_name": title, "default_track": i == 1, "uid": i}}
        for i, (lang, title) in enumerate(ts, 1)]}
    listed = lambda *names: {"languages": [{"id": i, "name": n} for i, n in enumerate(names)]}

    def tags(j, heard, item):   # a Japanese series, as Sonarr and TMDB name it
        known, spoken, app_langs = checks.item_languages("Japanese", {"original": "jpn", "spoken": ["jpn"]}, item)
        return decide.retag(j, heard, known, table, spoken, original="jpn", app_langs=app_langs)
    dual, one = probe(("und", None), ("und", None)), probe(("und", None))   # a dub beside the original, and a dub alone
    r = tags(dual, {"a1": "spa", "a2": "jpn"}, listed("Japanese", "Spanish"))
    assert r["set"] == {"a1": "spa", "a2": "jpn"} and r["edits"][0] == ["track:=1", "es", "und", decide.LANG_EDIT], r
    assert r["notes"][:2] == ["a1 und -> es: heard spa, and the app lists it for the file", "a2 und -> ja: heard jpn, and the item's original language"], r
    assert tags(dual, {"a1": "spa", "a2": "jpn"}, None)["notes"][0] == "a1 und -> es: heard spa, a dub beside the jpn original track"   # no record
    assert tags(one, {"a1": "eng"}, listed("Japanese"))["notes"] == ["a1 keeps und: eng (heard eng)"]   # the list names another language
    assert tags(dual, {}, listed("Japanese", "Spanish"))["set"] == {}   # the list alone tags nothing
    for j, heard, item in ((one, {"a1": "eng"}, listed("Spanish")),   # the hearing contradicts the list
                           (probe(("und", "Spanish")), {"a1": "jpn"}, listed("Japanese", "Spanish")),   # the list backs no title
                           (probe(("eng", None)), {"a1": "spa"}, listed("Japanese", "Spanish")),   # a tagged track keeps its tag
                           (one, {"a1": "ori"}, listed("Original", "Unknown"))):   # Original is no Oriya
        assert tags(j, heard, item) == tags(j, heard, {}), (heard, item)
    assert checks.item_languages("Japanese", None, listed("Any", "Original", "Unknown"))[2] == set() and decide.codes("Romansh") == {"roh"}


def test_an_und_dub_beside_the_original_track_takes_its_heard_language(monkeypatch):
    """An und main audio track whose heard language is its only signal takes that language alone when another main
    audio track is in the item's original language after this run (docs/design.md, "Language tags"). That other track
    marks it as a dub. A commentary is no such track, and it takes no tag either."""
    monkeypatch.setattr(decide, "POLICY", TEST_POLICY)
    table = decide.language_table("English language name | ISO 639-3 code | ISO 639-2 code | ISO 639-1 code\n-----+-----\n"
                                  "English | eng | eng | en\nSpanish | spa | spa | es\nJapanese | jpn | jpn | ja\nFrench | fre | fre | fr\n")
    probe = lambda *ts: {"container": {"properties": {"duration": 1440 * 10**9}}, "tracks": [
        {"type": "audio", "codec": "AAC", "properties": {"language": lang, "track_name": title, "default_track": i == 1, "uid": i}}
        for i, (lang, title) in enumerate(ts, 1)]}
    tags = lambda j, heard, known=("jpn",): decide.retag(j, heard, known, table, {"jpn"})   # a Japanese series
    dub_note = "a1 und -> en: heard eng, a dub beside the jpn original track"
    both = probe(("und", None), ("und", None))   # an English dub and the Japanese original, both und
    r = tags(both, {"a1": "eng", "a2": "jpn"})
    assert r["set"] == {"a1": "eng", "a2": "jpn"} and r["edits"][:2] == [["track:=1", "en", "und", decide.LANG_EDIT], ["track:=1", "en", None, decide.LANG_IETF]], r
    assert r["notes"][:2] == [dub_note, "a2 und -> ja: heard jpn, and the item's original language"] and r["reasons"][0] == "language_tag_set", r
    assert tags(probe(("und", None), ("jpn", None)), {"a1": "eng"})["notes"] == [dub_note]   # the original track is tagged already
    assert decide.retag(probe(("und", None), ("jpn", None)), {"a1": "eng"}, ("jpn",), table, dubs=False)["set"] == {}   # dubs=False leaves the rule out
    r = tags(probe(("jpn", None), ("und", None), ("und", None)), {"a2": "eng", "a3": "spa"})   # two dubs beside one original
    assert r["set"] == {"a2": "eng", "a3": "spa"} and r["notes"] == ["a2 und -> en: heard eng, a dub beside the jpn original track",
                                                                     "a3 und -> es: heard spa, a dub beside the jpn original track"], r
    assert tags(both, {"a1": "jpn", "a2": "jpn"})["notes"][0] == "a1 und -> ja: heard jpn, and the item's original language"   # the two-signal rule first
    assert tags(both, {"a1": "eng", "a2": "spa"})["set"] == {}   # no track is in the original language
    for j, heard, known in ((probe(("und", None)), {"a1": "eng"}, ("jpn",)),   # one main audio track
                            (both, {"a1": "eng", "a2": "jpn"}, ()),   # the original language is unknown. a2 takes jpn by TMDB's spoken languages
                            (probe(("und", None), ("jpn", "Commentary")), {"a1": "eng"}, ("jpn",)),   # a commentary is no original track
                            (probe(("und", "French"), ("jpn", None)), {"a1": "eng"}, ("jpn",)),   # a title that names another language
                            (probe(("und", None), ("jpn", None)), {}, ("jpn",))):   # nothing heard
        assert "a1" not in tags(j, heard, known)["set"], (j, heard, known)
    tie = probe(("und", None), ("und", "English"))   # heard jpn and the title English tie on a2 when TMDB lists English as spoken
    assert decide.retag(tie, {"a1": "spa", "a2": "jpn"}, {"jpn"}, table, {"jpn", "eng"})["set"] == {}   # so a2 stays und, and a1 is no dub
    sub = lambda j, lang: dict(j, tracks=j["tracks"] + [{"type": "subtitles", "codec": "SubRip/SRT", "properties": {"language": lang, "uid": 9}}])
    assert tags(sub(probe(("und", None)), "jpn"), {"a1": "eng"})["set"] == {}   # a subtitle is no original track
    r = decide.retag(sub(probe(("jpn", None)), "und"), {}, {"jpn"}, table, read={"s1": "eng"})   # and an und subtitle is no dub
    assert r["notes"] == ["s1 und -> en: the text reads eng, and the und tag names no language"], r
    r = tags(probe(("kor", None), ("jpn", None), ("und", None)), {"a3": "eng"}, ("jpn", "kor"))   # the app and TMDB name two originals
    assert r["notes"] == ["a3 und -> en: heard eng, a dub beside the kor original track"], r   # the first original track names the dub
    r = tags(probe(("jpn", None), ("und", "Commentary")), {"a2": "eng"})   # a commentary is never heard, so it takes no tag
    assert r["set"] == {} and r["rules"] == ["commentary flag set"], r
    assert tags(probe(("jpn", None), ("eng", None)), {"a1": "jpn", "a2": "eng"})["edits"] == []   # a tagged track keeps its tag
    # The rule reads the heard language that lid.combine() gives, with the track's tag and the original language expected.
    s = lambda lang, prob: [{"lang": lang, "prob": prob}] * 3
    assert lid.combine(s("eng", 0.95), ["und", "jpn"])[0] == "eng" and lid.combine(s("eng", 0.7), ["und", "jpn"])[0] is None   # under MIN_PROB
    assert lid.combine(s("glg", 0.95), ["und", "spa"])[0] is None   # Galician speech beside a Spanish original is withheld (KIN)
    r = decide.retag(probe(("und", None), ("spa", None)), {}, {"spa"}, table)   # so the dub stays und
    assert r["set"] == {} and r["ask"] == {"a1"}, r


def test_srt_read_finds_the_cues_mkvmerge_writes():
    """decide.srt_read() of hostile SubRip shapes against the cues mkvmerge 102 wrote of each (2026-10-24). A cue that
    mkvmerge drops (no text, or an end at or before its start) is left out of both sides, as clean_cues() leaves it
    out. mkvmerge strips the spaces and tabs of each line of a cue and sorts the cues by start. stop is the line where
    mkvmerge stops."""
    t = lambda a, b: f"00:00:{a:02d},000 --> 00:00:{b:02d},000"
    tail, abc = f"\n\n2\n{t(3, 4)}\nb\n\n3\n{t(5, 6)}\nc\n", [(1000, 2000, "a"), (3000, 4000, "b"), (5000, 6000, "c")]
    shapes = [
        (f"1\n{t(1, 2)}\n" + tail, abc[1:], None),   # no text, then three line breaks
        (f"1\n{t(1, 2)}\n   \t" + tail, abc[1:], None),   # spaces only
        (f"1\n{t(1, 2)}\na\n" + tail, abc, None),   # three line breaks after a text
        (f"1\n{t(1, 2)}\na\n\n2\n{t(3, 4)}\n\n\n3\n{t(5, 6)}\n\n", abc[:1], None),   # two cues with no text at the end
        (f"1\n{t(1, 2)}\na\n\n  more" + tail, [(1000, 2000, "a\n\nmore"), *abc[1:]], None),   # a text after a blank line
        (f"1\n{t(1, 2)}\na\n2\n{t(3, 4)}\nb\n\n3\n{t(5, 6)}\nc\n", [(1000, 2000, f"a\n2\n{t(3, 4)}\nb"), abc[2]], None),   # no blank line
        (f"1\n{t(1, 2)}\na\n\n{t(3, 4)}\nb\n\n3\n{t(5, 6)}\nc\n", [(1000, 2000, f"a\n\n{t(3, 4)}\nb"), abc[2]], None),   # no number
        (f"1\n{t(1, 2)}\na\n\n 2 \n{t(3, 4)}\nb\n\n3\n{t(5, 6)}\nc\n", [(1000, 2000, f"a\n\n2\n{t(3, 4)}\nb"), abc[2]], None),   # " 2 "
        (f"1\n{t(1, 2)}\na\n\n2\n\n{t(3, 4)}\nb\n\n3\n{t(5, 6)}\nc\n", abc, None),   # a blank line after the number
        (f"1\n{t(1, 2)}\na\n\u00a0\n2\n{t(3, 4)}\nb\n\n3\n{t(5, 6)}\nc\n", [(1000, 2000, f"a\n\u00a0\n2\n{t(3, 4)}\nb"), abc[2]], None),   # a no-break space is text
        (f"1\n{t(1, 2)}\na\n\n2\nnot a time\nb\n\n3\n{t(5, 6)}\nc\n", abc[:1], 5),
        (f"x\n{t(1, 2)}\na" + tail, [], 0),
        ("\ufeff" + (f"1\n{t(1, 2)}\na" + tail).replace("\n", "\r\n"), abc, None),
        ((f"1\n{t(1, 2)}\na" + tail).replace("\n", "\r"), abc, None),   # CR line ends
        ((f"1\n{t(1, 2)}\na" + tail).replace("\n", "\r\r\n"), abc, None),   # CR CR LF is one line end
        (f"1\r\n{t(1, 2)}\r\na\r\n\r\n2\n{t(3, 4)}\nb\r\r3\r{t(5, 6)}\rc\n", [abc[0], (3000, 4000, f"b\n3\n{t(5, 6)}\nc")], None),
        (f"1\n00:00:01:000 -> 00:00:02.000 X1:1 X2:2 Y1:1 Y2:2\na" + tail, abc, None),
        (f"1\n0:0:1 - - > 0:00:02,25\na" + tail, [(1000, 2250, "a"), *abc[1:]], None),
        (f"1\n 00: 00: 01, 0006-->00:00:02,0004\na\n\n2\n00:00:03,0005 --> 00:00:04,0015\nb" + tail[tail.index("\n\n3"):],
         [(1001, 2000, "a"), (3001, 4002, "b"), abc[2]], None),   # ms round half up
        (f"1\n-00:00:01,000 --> 00:00:02,000\na" + tail, [(0, 3000, "a"), *abc[1:]], None),
        (f"1\n100:00:01,000 --> 100:00:02,000\na" + tail, [*abc[1:], (360001000, 360002000, "a")], None),
        (f"1\n{t(1, 1)}\na\n\n2\n{t(4, 3)}\nb\n\n3\n{t(5, 6)}\nc\n", abc[2:], None),   # length 0, ends before it starts
        (f"1\n{t(1, 2)}\n{t(3, 4)}\n42\na" + tail, [(1000, 2000, f"{t(3, 4)}\n42\na"), *abc[1:]], None),
        (f"1\n{t(1, 2)}\na\n\n2\0\n{t(3, 4)}\nb\n\n3\n{t(5, 6)}\nc\n", abc, None),   # a NUL at a line end
        (f"1\n-00:00:01,000 --> -00:00:03,000\na" + tail, [(0, 2000, "a"), *abc[1:]], None),   # the end moves, and it keeps no sign
        (f"1\n-00:-00:01,000 --> 00:00:02,000\na" + tail, abc, None),   # two minus signs cancel
        (f"1\n{t(1, 2)}\na\n\n2\n００:00:03,000 --> 00:00:04,000\nb\n\n3\n{t(5, 6)}\nc\n", abc[:1], 5),   # digits are ASCII
        (f"1\n00:00:01,0004 --> 00:00:02,1234567891\na" + tail, [(1000, 2123, "a"), *abc[1:]], None),   # 9 digits of the fraction
        # mkvmerge cannot identify these as SubRip, see srt_probe()
        (f"1234567890\n{t(1, 2)}\na" + tail, [], 0),   # a first number of 10 characters
        (f"1          \n{t(1, 2)}\na" + tail, [], 0),
        (f"1\n\n{t(1, 2)}\na" + tail, [], 0),   # a blank line before the first timing line
        ("\n\n\n", [], 0),
        ((f"1\n{t(1, 2)}\na" + tail).encode("utf-16-le").decode(), [], 0),   # UTF-16 with no BOM read as UTF-8
        (f"1\n{t(1, 2)}", [], 0),   # the file ends at the first timing line
        (f"1\r{t(1, 2)}\r", [], 0),
        (f"1\n{t(1, 2)}" + "x" * 80, [], None),   # a read of 100 characters ends inside the line
        (f"1\n{t(1, 2)}" + "x" * 71, [], None),   # a read of 100 characters ends at the file end
        (f"1\n{t(1, 2)}" + "x" * 70, [], 0),   # a read of 99 characters reaches the file end
        (f"1\n{t(1, 2)}\n", [], None),
        (f"1\0\n{t(1, 2)}\na" + tail, abc, None),   # the probe strips a NUL too
        (f"\0\n1\n{t(1, 2)}\na" + tail, abc, None),   # a line of NULs before the first number
        ("1\n00:00:01,000" + " " * 60 + "--> 00:00:02,000\na" + tail, abc, None),
        ("1\n00:00:01,000" + " " * 90 + "--> 00:00:02,000\na" + tail, [], 0),   # the timing line runs past 100 characters
        ("", [], None),
        ("\n", [], None),   # mkvmerge takes a file of 1 byte by its extension
    ]
    for text, want, stop in shapes:
        lines, ends, cues, end = decide.srt_read(text)
        got = sorted((a, b, "\n".join(x.strip(" \t") for x in decide.srt_text(lines, c).split("\n"))) for c in cues for a, b in [c[:2]]
                     if c[3] and b > a)
        assert (got, end, "".join(map(str.__add__, lines, ends))) == (sorted(want), stop, text), (text, got, end)


def songs_probe(*subs):
    """A mkvmerge -J probe of 100 minutes: one English audio track titled English, then English subtitles (title,
    default, forced flag, frames). UIDs count from 1. frames None leaves out mkvmerge's statistics tag."""
    ts = [{"type": "audio", "properties": {"language": "eng", "track_name": "English", "default_track": True, "uid": 1}}]
    ts += [{"type": "subtitles", "properties": dict(language="eng", track_name=title, default_track=dflt, forced_track=forced, uid=k,
                                                    **({} if frames is None else {"tag_number_of_frames": str(frames)}))}
           for k, (title, dflt, forced, frames) in enumerate(subs, 2)]
    return {"container": {"properties": {"duration": 6000 * 10**9, "writing_application": "mkvmerge v102.0"}}, "tracks": ts}


# A full English default, an SDH track and the song lyrics of an English film, with no statistics tags
REPORTED = (("English", True, False, None), ("English SDH", False, False, None), ("Songs", False, False, None), ("Songs (SDH)", False, False, None))


def test_a_songs_track_in_the_original_language_is_lyrics(monkeypatch):
    """Owner 2026-10-20: a subtitle whose title names songs and no other signs word, in the item's original language,
    holds the lyrics. A viewer of the original audio hears the songs, so the track is never forced and never becomes a
    default. In another language it translates the songs and stays forced."""
    monkeypatch.setattr(decide, "POLICY", decide.POLICY)
    decide.set_policy(TEST_POLICY)
    # in the reported file, the full English default goes off, and nothing turns on
    d = decide.decide(songs_probe(*REPORTED), "English")
    assert d["edits"] == [["track:=2", 0, 1]] and "forced_english_on" not in d["reasons"], d
    assert [t["role"] for t in d["tracks"]] == ["main", "full", "sdh", "lyrics", "sdh"]
    # a sparse lyrics track stays off too. Its density never gives it the forced role
    d = decide.decide(songs_probe(("English", True, False, 1500), ("Songs", False, False, 30)), "English")
    assert d["edits"] == [["track:=2", 0, 1]], d
    # a lyrics track the release flags forced keeps the flag and loses its default, sparse or dense
    for frames in (30, 900):
        d = decide.decide(songs_probe(("English", True, False, 1500), ("Songs", True, True, frames)), "English")
        assert d["edits"] == [["track:=2", 0, 1], ["track:=3", 0, 1]] and not d["undecided"], d
    # in an English dub of a Japanese film, the English "Songs" track translates the songs. It stays forced and turns on
    d = decide.decide(songs_probe(*REPORTED), "Japanese")
    assert d["edits"] == [["track:=2", 0, 1], ["track:=4", 1, 0]] and d["tracks"][3]["role"] == "forced", d
    # "Signs & Songs" names signs too, so it stays forced in an English film. So does "Songs" with no original language.
    signs = [("Signs & Songs",) + x[1:] if x[0] == "Songs" else x for x in REPORTED]
    for j, original in ((songs_probe(*signs), "English"), (songs_probe(*REPORTED), None)):
        d = decide.decide(j, original)
        assert d["edits"] == [["track:=2", 0, 1], ["track:=4", 1, 0]] and d["tracks"][3]["role"] == "forced", d
    # the Original language flag of a song track in the original language follows its read text, as before
    assert flags(tracks(("subtitles", "jpn", {"track_name": "Songs"})), read={"s1": "jpn"}) == {"track:=1": (1, None)}


TABLE = decide.language_table("English language name | ISO 639-3 code | ISO 639-2 code | ISO 639-1 code\n-----+-----\n"
                              "English | eng | eng | en\nJapanese | jpn | jpn | ja\nFrench | fre | fre | fr\nUndetermined | und | und |")


def tracks(*ts):
    """A mkvmerge -J probe of tracks (type, legacy tag, more properties), with UIDs 1, 2, 3 in order."""
    return {"tracks": [{"type": typ, "properties": dict(language=lang, uid=k, **more)} for k, (typ, lang, more) in enumerate(ts, 1)]}


def flags(j, heard=None, read=None, original="jpn", checked=None, notes=False):
    """The Original language flag edits retag() plans, {selector: (new, old)}, and with notes its notes on the flag."""
    r = decide.retag(j, heard, {original} if original else (), TABLE, read=read, original=original, checked=checked)
    got = {e[0]: (e[1], e[2]) for e in r["edits"] if decide.prop(e) == decide.ORIGINAL_FLAG}
    return (got, [n for n in r["notes"] if "original language flag" in n]) if notes else got


def test_a_cover_picture_track_is_no_part_of_the_film():
    """A still image is a cover picture, see decide.still(). mkvmerge names ffmpeg's GIF a QuickTime track of the FourCC
    "gif ". The film's height picks the bitrate ceiling of a file with no stored end, and the film's DURATION tag is the
    video end of the audio check."""
    film = {"type": "video", "codec": "AVC/H.264/MPEG-4p10", "properties": {"codec_id": "V_MPEG4/ISO/AVC", "pixel_dimensions": "1920x1080",
                                                                           "tag_bps": "9400000", "tag_duration": "01:30:00.000000000"}}
    gif = {"type": "video", "codec": "QuickTime", "properties": {"codec_id": "V_QUICKTIME", "codec_private_data": "0000005a67696620" + "00" * 82}}
    assert decide.still(gif) and decide.main_video([gif, film]) is film and not decide.still(dict(gif, properties={"codec_id": "V_QUICKTIME"}))
    audio = {"type": "audio", "properties": {"tag_bps": "448000", "tag_duration": "01:00:00.000000000"}}
    mkv = lambda *tracks: {"container": {"properties": {"duration": 3720 * 10**9, "writing_application": "mkvmerge v102.0"}}, "tracks": list(tracks)}
    one = {"type": "video", "codec": "MJPEG", "properties": {"codec_id": "V_MJPEG", "pixel_dimensions": "1000x2000", "tag_bps": "40000000",
                                                             "tag_number_of_bytes": "200000", "tag_duration": "00:00:00.040000000"}}
    lavf = {"container": {"properties": {"duration": 3600 * 10**9, "writing_application": "Lavf61.7.100"}}, "tracks": [one, film]}
    assert [k for k, _ in decide.checks(lavf, 3600 * 100e6 / 8, 0)] == ["duration"]   # 100 Mbit/s is over the ceiling of a 1080p film
    ok = {"n": 1922128, "max": -4.0, "errors": 0, "window": 20, "ran": True, "cut": False, "rate": 48000, "ch": 2}
    assert decide.audio_verdict(mkv(one, film, audio), 0, [ok, ok, ok]) == (None, ["the audio stops at 1:00:00, but the video runs to 1:30:00"])


def test_the_original_language_flag_marks_the_tracks_in_the_content_language(monkeypatch):
    """Matroska: FlagOriginal is set if the track is in the content's original language. Owner 2026-10-06: hear before
    flagging. An audio track needs its heard language, or a tag and title that agree. A subtitle needs its read text.
    A tag alone is never enough, and every other track keeps its flag."""
    monkeypatch.setattr(decide, "POLICY", decide.POLICY)
    decide.set_policy(TEST_POLICY)
    jpn = tracks(("audio", "jpn", {}))
    # a tag alone: no edit, and the note says why. The heard language decides, from the flag's own hearing or the tag rules'.
    assert flags(jpn, notes=True) == ({}, ["a1 jpn: the original language flag stays, because it was not heard"])
    assert flags(jpn, checked={"a1": "jpn"}) == {"track:=1": (1, None)} == flags(jpn, heard={"a1": "jpn"})
    assert flags(jpn, checked={"a1": "eng"}, notes=True) == ({}, ["a1 jpn: the original language flag stays, because heard eng, not jpn"])
    # a tag and a title that agree are as sure as a heard language, the bar of min_confidence
    assert flags(tracks(("audio", "jpn", {"track_name": "Japanese"}))) == {"track:=1": (1, None)}
    assert flags(tracks(("audio", "eng", {"track_name": "Japanese"}))) == {}   # they disagree
    # two audio tracks in the original language both get it. The English dub and subtitle stay, as their flag is right.
    j = tracks(("audio", "jpn", {}), ("audio", "jpn", {"track_name": "Stereo"}), ("audio", "eng", {}), ("subtitles", "eng", {}),
               ("subtitles", "jpn", {"forced_track": True, "track_name": "Signs"}))
    assert flags(j, checked={"a1": "jpn", "a2": "jpn", "s2": "jpn"}) == {"track:=1": (1, None), "track:=2": (1, None), "track:=5": (1, None)}
    # a subtitle needs its text read: a forced one too. A picture subtitle, or one whose text reads another language, keeps it.
    assert flags(j, checked={"a1": "jpn", "a2": "jpn"}, notes=True)[1][-1] == "s2 jpn: the original language flag stays, because its text was not read"
    assert flags(tracks(("subtitles", "jpn", {})), read={"s1": "eng"}) == {} and flags(tracks(("subtitles", "jpn", {})), read={"s1": "jpn"}) == {"track:=1": (1, None)}
    # a dub marked original loses the flag only when heard as the other language. A right flag stays.
    dub = tracks(("audio", "jpn", {"flag_original": True}), ("audio", "eng", {"flag_original": True}))
    assert flags(dub) == {} and flags(dub, checked={"a2": "eng"}) == {"track:=2": (0, 1)} and flags(dub, checked={"a2": "jpn"}) == {}
    # a commentary or an audio description keeps its flag, heard or not
    assert flags(tracks(("audio", "jpn", {"flag_commentary": True}), ("audio", "eng", {"track_name": "Commentary", "flag_original": True}),
                        ("audio", "jpn", {"flag_visual_impaired": True})), checked={"a1": "jpn", "a2": "eng", "a3": "jpn"}) == {}
    # a production notes track keeps its flag, and the dialogue track in the same language gets it
    assert flags(tracks(("subtitles", "eng", {}), ("subtitles", "eng", {"track_name": "Production Notes"})), read={"s1": "eng", "s2": "eng"},
                 original="eng") == {"track:=1": (1, None)}
    # an untagged track, a mul or zxx track, and a film with no TMDB answer keep theirs
    assert flags(tracks(("audio", "und", {}), ("subtitles", "und", {}), ("audio", "mul", {}), ("audio", "zxx", {})),
                 checked={"a1": "jpn", "s1": "jpn", "a2": "jpn", "a3": "jpn"}) == {}
    assert flags(tracks(("audio", "eng", {})), original=None, checked={"a1": "eng"}) == {}
    # an und track the tag rules tag in the same run gets its flag in that run too: heard jpn, and jpn is the original
    assert flags(tracks(("audio", "und", {})), heard={"a1": "jpn"}) == {"track:=1": (1, None)}
    # a BCP 47 tag alone reads as eng beside ja. The tag rules hear it, and their heard language decides it.
    ietf_only = tracks(("audio", "eng", {"language_ietf": "ja"}))
    assert flags(ietf_only) == {} and flags(ietf_only, heard={"a1": "jpn"}) == {"track:=1": (1, None)}
    # the tracks to hear and to read before the flag can change
    assert decide.flag_checks(j, "jpn") == ({"a1", "a2"}, {"s2"}) and decide.flag_checks(j, None) == (set(), set())
    assert decide.flag_checks(tracks(("audio", "jpn", {"track_name": "Japanese"})), "jpn") == (set(), set())   # tag and title agree
    assert decide.flag_checks(dub, "jpn") == ({"a2"}, set())   # only the wrong 1 can change
    # the content's language is TMDB's, when the app names none or the same one
    assert decide.content_language("Japanese", {"original": "jpn"}) == "jpn" and decide.content_language(None, {"original": "jpn"}) == "jpn"
    assert decide.content_language("English", {"original": "jpn"}) is None and decide.content_language("Japanese", None) is None
    assert decide.content_language("Japanese", {"original": None, "unmapped": ["xx"]}) is None
    # the edit verifies, and a missing flag reads as 0
    after = tracks(("audio", "jpn", {"flag_original": True}), ("audio", "eng", {}))
    assert decide.unapplied(after, [["track:=1", 1, None, decide.ORIGINAL_FLAG], ["track:=2", 0, 1, decide.ORIGINAL_FLAG]]) == []
    assert decide.unapplied(after, [["track:=2", 1, None, decide.ORIGINAL_FLAG]]) == [["track:=2", 1, None, decide.ORIGINAL_FLAG]]
    # the plan adds them with the default flags, and an audit reads their rule
    d = decide.with_tags(decide.decide(j, "Japanese"), decide.retag(j, {}, {"jpn"}, TABLE, original="jpn", checked={"a1": "jpn", "a2": "jpn", "s2": "jpn"}))
    assert d["edit_rules"][-3:] == ["original flag set"] * 3 and "original flag set" in decide.plan_class(d), d



# The 20 ISO 639-2/T codes and their /B twins
T_CODES = dict(x.split(":") for x in """sqi:alb hye:arm eus:baq mya:bur zho:chi ces:cze nld:dut fra:fre kat:geo deu:ger ell:gre isl:ice
    mkd:mac mri:mao msa:may fas:per ron:rum slk:slo bod:tib cym:wel""".split())
LIST = """English language name                 | ISO 639-3 code | ISO 639-2 code | ISO 639-1 code
---------------------------------------+----------------+----------------+---------------
Fijian                                 | fij            | fij            | fj
Standard Malay                         | zsm            |                |
Swahili (macrolanguage)                | swa            | swa            | sw
Burmese                                | bur            | bur            | my
Undetermined                           | und            | und            |
No linguistic content                  | zxx            | zxx            |
Reserved for local use                 | qaa-qtz        | qaa-qtz        |
Reserved for local use: qab            | qab            | qab            |
"""   # rows of the shape of `mkvmerge --list-languages`


def test_the_language_names_of_mkvmerges_list():
    """language_table() names each code of a row: 639-3, 639-2 and 639-1, and the T code of a B code. A name drops
    "(macrolanguage)". und, mul, mis, zxx and the local-use codes qaa to qtz name no language."""
    assert decide.language_table(LIST)[2] == {"fij": "Fijian", "fj": "Fijian", "zsm": "Standard Malay", "swa": "Swahili", "sw": "Swahili",
                                              "bur": "Burmese", "my": "Burmese", "mya": "Burmese"}
    names = decide.language_table("".join(f"Language {b} | {b} | {b} |\n" for b in T_CODES.values()))[2]
    assert {t: names.get(t) for t in T_CODES} == {t: f"Language {b}" for t, b in T_CODES.items()}


def test_each_terminology_code_counts_as_its_twin(monkeypatch):
    """decide.TWINS feeds ALIAS and lid.code(), so each T code counts as its B twin. Before, ALIAS held 17 of the 20
    pairs, so a track tagged mya, mri or bod that lid.py heard as bur, mao or tib got a tag edit to the B code."""
    from arr_media_guard import lid
    monkeypatch.setattr(decide, "POLICY", decide.POLICY)
    decide.set_policy(TEST_POLICY)
    for t, b in T_CODES.items():
        assert decide.codes(t) == decide.codes(b) and {t, b} <= decide.codes(b) and lid.code(t) == lid.code(b) == b, (t, b)
        assert decide.track_tag({"language": "und", "language_ietf": t}) == t and decide.track_tag({"language": t, "language_ietf": b}) == t
        r = decide.retag(tracks(("audio", t, {})), {"a1": b}, {b}, TABLE)
        assert r["edits"] == [] and r["reasons"] == [], (t, r)


def test_a_name_without_mkvmerge_is_the_code(monkeypatch, tmp_path):
    """With no mkvmerge on PATH, lang_name() gives the bare code and never raises. LANG_NAMES and ALIAS still name
    their codes."""
    monkeypatch.setattr(checks, "LANGS", [])
    monkeypatch.setenv("PATH", str(tmp_path))
    assert [decide.lang_name(c) for c in ("fij", "fj", "mya", "fre", "und", "nld")] == ["fij", "fij", "mya", "French", "untagged", "Dutch"]
    assert checks.LANGS == []


def test_a_terminology_code_takes_the_name_of_its_twin_and_changes_no_decision(monkeypatch):
    """A 639-2/T code takes the name of its /B twin: mya reads as bur does. Only lang_name() reads the names, so
    codes(), track_tag() and retag() give the same answers with and without them. The text of a mismatch note names
    the language, so only its count is compared."""
    monkeypatch.setattr(decide, "POLICY", decide.POLICY)
    decide.set_policy(TEST_POLICY)
    names = decide.language_table("".join(f"Language {b} | {b} | {b} |\n" for b in T_CODES.values()))[2]

    def answers():
        out = {}
        for t, b in T_CODES.items():
            j = tracks(("audio", t, {}), ("audio", "eng", {"language_ietf": t}), ("subtitles", t, {}), ("subtitles", "eng", {"language_ietf": t}))
            r = decide.retag(j, {"a1": b, "a2": "eng"}, {b}, TABLE, read={"s1": "eng", "s2": b}, original=b, checked={"a1": b})
            out[t] = (decide.codes(t), decide.track_tag({"language": t}), decide.track_tag({"language": "eng", "language_ietf": t}),
                      {k: v for k, v in r.items() if k != "mismatch"}, len(r["mismatch"]))
        return out
    monkeypatch.setattr(checks, "langs", lambda: (TABLE[0], TABLE[1], names))
    got = answers()
    assert [decide.lang_name(t) for t in ("mya", "bod", "mri")] == ["Language bur", "Language tib", "Language mao"]
    monkeypatch.setattr(checks, "langs", lambda: ({}, {}, {}))
    assert answers() == got and decide.lang_name("mya") == "mya"
