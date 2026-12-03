# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""Forced-named sidecars that hold the whole dialogue (docs/design.md, "Forced sidecars"). A sidecar whose name marks
it forced goes through the word check at forced_flag_events cues a minute or more. One whose words match the audio
loses the forced tag of its name. Beside a full text track of its language it must hold FORCED_SHARE of that track's
spoken lines, else it keeps its name and times. Any other keeps its name, its times and its forced tag, with no alert.
The flow tests fake the model, see the env fixture. Every file and every line is made up."""
import fractions
import os
import types

import pytest

from test_arr_media_guard import IN_TIME, REF, decided, env, hearing, hook, log_lines, sidecar_film, srt_text, sub_probe, sub_time_film, talk  # noqa: F401

RIGHT, OTHER = talk.cues(talk.RIGHT), talk.cues(talk.OTHER)
PART = [c for i, c in enumerate(RIGHT) if i % 3]   # two lines of three: a forced sidecar of a film whose speech is foreign for long stretches
MID = [c for c in RIGHT if 0.25 * talk.DURATION <= c[0] <= 0.75 * talk.DURATION]   # a forced sidecar of a film whose middle half is foreign
FORCED = hook.SIDECAR_FLAGS["forced"]


def forced_film(env, monkeypatch, tmp_path, track=None, **sides):
    """sidecar_film() with the sidecars sides, and with track an English SubRip track s1 that holds those cues."""
    sidecar_film(env, monkeypatch, tmp_path, **sides)
    if track:
        env["probe"] = sub_probe(("eng", False, {}), audio=(("eng", True),))
        hearing(env, monkeypatch, {"s1": track})


@pytest.mark.parametrize("name", [".en.forced.srt", ".forced.en.srt"])
def test_a_dense_forced_sidecar_whose_words_match_loses_the_forced_tag(env, monkeypatch, tmp_path, name):
    """Both name shapes become Film.en.srt. The bytes stay, the fix goes to the log only, and the result names it."""
    forced_film(env, monkeypatch, tmp_path, **{name.replace(".", "_"): RIGHT})
    hook.main([])
    rec = decided(env)
    side, plain = env["path"][:-4] + name, env["path"][:-4] + ".en.srt"
    n, p = os.path.basename(side), os.path.basename(plain)
    assert rec["subcheck"][n]["verdict"] == "match" and "forced" not in rec["subcheck"][n], rec["subcheck"]
    (e,) = rec["sidecars"]
    assert (e["action"], e["result"], e["unforce"]) == ("unforce", "renamed", {"to": p, "result": "renamed", "reused": False}), e
    assert e["why"].startswith("21.4 cues a minute, its words match the audio, and the file holds no full subtitle"), e["why"]
    assert not os.path.exists(side) and open(plain).read() == srt_text(RIGHT)
    assert [r["result"] for r in log_lines(env) if r.get("path") == side] == ["sidecar renamed"]
    (f,) = rec["findings"]
    assert f["lines"] == [{"code": "unforced", "name": n, "renamed": True, "to": p}] and not hook.posts(f, rec), f
    assert (rec["outcome"], rec["result"]) == ("sidecars_changed", f"sidecars changed: {n} renamed to {p}"), rec["result"]


HOLD = "but its name marks it forced, and a forced subtitle translates other speech, so only a match counts"


def test_a_dense_forced_sidecar_whose_words_do_not_match_keeps_its_name(env, monkeypatch, tmp_path):
    """A real forced subtitle translates foreign speech, so its words match the audio only where it holds English
    lines. Elsewhere the check cannot tell it from a wrong file. It keeps its name, times and forced tag, with no
    finding and no alert. Its mismatch turns into unknown at once, so no language read runs and the second English
    audio track gets no hearing."""
    forced_film(env, monkeypatch, tmp_path, _en_forced_srt=OTHER)
    env["probe"] = sub_probe(audio=(("eng", True), ("eng", False)))
    monkeypatch.setattr(hook, "lid_langs", lambda *a: pytest.fail("no language read for a forced sidecar"))
    hook.main([])
    rec = decided(env)
    side = env["path"][:-4] + ".en.forced.srt"
    r = rec["subcheck"][os.path.basename(side)]
    assert (r["verdict"], r["held"]) == ("unknown", True) and r["why"].endswith(HOLD) and "others" not in r and "forced" not in r, r
    assert [i for i, _, _ in env["words"]] == [0], env["words"]   # the first hearing alone
    assert "sidecars" not in rec and not rec.get("findings") and rec["outcome"] == "no_change" and open(side).read() == srt_text(OTHER), rec
    assert sorted(os.listdir(os.path.dirname(side))) == sorted([os.path.basename(env["path"]), os.path.basename(side)])


@pytest.mark.parametrize("cues, share", [(PART, 0.675), (RIGHT, 1.0)])
def test_a_forced_sidecar_beside_a_full_text_track_needs_the_share(env, monkeypatch, tmp_path, cues, share):
    """A forced sidecar that holds two of every three lines of the English track keeps its name and times, though its
    words match. A copy of the track counts as full, and AMG removes no duplicate, so it takes the plain name."""
    forced_film(env, monkeypatch, tmp_path, RIGHT, _en_forced_srt=cues)
    hook.main([])
    rec = decided(env)
    side, plain = env["path"][:-4] + ".en.forced.srt", env["path"][:-4] + ".en.srt"
    r = rec["subcheck"][os.path.basename(side)]
    assert r["forced"] == {"track": "s1", "share": share}, r
    if share < hook.FORCED_SHARE:
        assert (r["verdict"], r["held"]) == ("unknown", True) and r["why"].endswith(
            "but it holds 67% of the spoken lines of s1, a full text track of its language, under 90%, so it may be a forced subtitle and keeps its name and times"), r
        assert "sidecars" not in rec and open(side).read() == srt_text(cues) and not os.path.exists(plain)
    else:
        assert r["verdict"] == "match" and rec["sidecars"][0]["unforce"]["to"] == os.path.basename(plain) and open(plain).read() == srt_text(cues)


EDGES = [c for c in RIGHT if c[0] < 0.27 * talk.DURATION or c[0] > 0.73 * talk.DURATION]   # a film whose first and last parts are foreign


@pytest.mark.parametrize("cues, share", [(EDGES, 0.482), (RIGHT, 1.0)])
def test_a_forced_sidecar_beside_a_full_plain_sidecar_needs_the_share(env, monkeypatch, tmp_path, cues, share):
    """No text track, and a full Film.en.srt beside it. A real forced sidecar whose words match keeps its name and
    times, as beside a full text track. A copy of the plain sidecar passes, and the plain name with the same bytes is
    free."""
    forced_film(env, monkeypatch, tmp_path, _en_srt=RIGHT, _en_forced_srt=cues)
    hook.main([])
    rec = decided(env)
    side, plain = env["path"][:-4] + ".en.forced.srt", env["path"][:-4] + ".en.srt"
    r = rec["subcheck"][os.path.basename(side)]
    assert r["forced"] == {"track": os.path.basename(plain), "share": share}, r
    if share < hook.FORCED_SHARE:
        assert (r["verdict"], r["held"]) == ("unknown", True) and r["why"].endswith(
            f"but it holds 48% of the spoken lines of {os.path.basename(plain)}, a full sidecar of its language, under 90%, so it may be a forced subtitle "
            "and keeps its name and times"), r
        assert "sidecars" not in rec and not rec.get("findings") and open(side).read() == srt_text(cues) and open(plain).read() == srt_text(RIGHT), rec
        assert sorted(os.listdir(os.path.dirname(side))) == sorted(os.path.basename(x) for x in (env["path"], side, plain))
    else:
        assert r["verdict"] == "match" and rec["sidecars"][0]["unforce"]["to"] == os.path.basename(plain) and not os.path.exists(side), rec["sidecars"]


def sides_of(tmp_path, **files):
    """A video Film.mkv in the folder tmp_path/v with the sidecars files {name: cues}, as {name: sidecar_subs() entry}."""
    (tmp_path / "v").mkdir(parents=True, exist_ok=True)
    video = tmp_path / "v" / "Film.mkv"
    video.write_bytes(b"x")
    for n, cs in files.items():
        (tmp_path / "v" / n).write_text(srt_text(cs))
    return str(video), {s["name"]: s for s in hook.sidecar_subs(str(video))}


def test_the_share_and_the_density_bounds(tmp_path):
    """FORCED_SHARE lets a sidecar through at 0.9 of the track's spoken lines. Each side moves by its own fix first. The
    density bound counts the cues over the video's minutes, at forced_flag_events or more."""
    j = sub_probe(("eng", False, {}), audio=(("eng", True),))
    d = hook.arr_decide.decide(j, "English")
    match = {"verdict": "match", "why": "w", "timing": {"fix": None, "why": "in time"}}
    late = {"verdict": "match", "why": "w", "timing": {"fix": {"rate": "1/1", "offset": 5.0}, "why": "5 s late"}}
    shifted = talk.cues(talk.RIGHT, offset=5.0)
    for cues, r, full in ((RIGHT[40:], match, True), (RIGHT[41:], match, False), (shifted, late, True), (shifted[41:], late, False)):
        video, sides = sides_of(tmp_path, **{"Film.en.forced.srt": cues})
        results = {"Film.en.forced.srt": r, "s1": match}
        assert ("Film.en.forced.srt" in hook.forced_sides(video, j, d, results, {"s1": ("eng", 0, RIGHT)}, sides)) is full, results
        got = results["Film.en.forced.srt"]
        assert got["verdict"] == ("match" if full else "unknown") and bool(got["timing"]["fix"]) is (full and r is late), got
    s = {"flags": [FORCED], "cues": [(0, 1, "x")] * 40}
    assert [hook.dense_forced(s, 600), hook.dense_forced(dict(s, cues=s["cues"][1:]), 600), hook.dense_forced(dict(s, flags=[]), 600),
            hook.dense_forced(s, 0)] == [True, False, False, False]
    assert hook.side_checked(dict(s, flags=[]), 600) and not hook.side_checked(dict(s, cues=[]), 600)
    assert [hook.plain_name(n, "/v/Film.mkv") for n in ("Film.en.FORCED.srt", "Film.forced.en.sdh.srt", "Film.forced.srt")] == ["Film.en.srt", "Film.en.sdh.srt", "Film.srt"]
    _, sides = sides_of(tmp_path, **{"Film.en.srt": RIGHT, "Film.en.forced.srt": RIGHT})
    assert type(hook.item_cues(sides["Film.en.srt"], talk.DURATION)) is list and isinstance(hook.item_cues(sides["Film.en.forced.srt"], talk.DURATION), hook.Forced)


def test_the_spoken_lines_leave_out_sounds_speakers_and_songs():
    assert hook.spoken_words("- JOHN: Hello there, [door slams] friend.\n<i>♪ la la la ♪</i>") == {"hello", "there", "friend"}
    assert hook.spoken_words("MAN 2: Go now") == {"go", "now"} and hook.spoken_words("(sighs) Okay then") == {"okay", "then"}
    assert hook.spoken_words("♪ la la ♪\\NHello there") == {"hello", "there"}   # an ASS line break
    assert hook.spoken_words('<font color="#ffff00">Hello there</font>') == {"hello", "there"}   # the # of a colour is no song
    track = [(10.0, 12.0, "JOHN: Where is the garden?"), (20.0, 21.0, "[thunder]"), (30.0, 32.0, "Hello again, friend."), (40.0, 41.0, "Okay.")]
    assert hook.spoken_share(track, [(11.5, 13.0, "Where is the garden?")]) == 0.5   # 1.5 s off counts, the sound tag and one word never do
    assert hook.spoken_share(track, [(7.0, 8.5, "Where is the garden?")]) == 0.5 and hook.spoken_share(track, [(11.0, 12.0, "the garden")]) == 0.5
    assert hook.spoken_share(track, [(14.5, 16.0, "Where is the garden?")]) == 0.0 and hook.spoken_share(track[1:2], track) is None


def test_the_share_counts_the_full_text_track_that_reads_most(tmp_path):
    """Of two full text tracks the one with the most cues counts, and a track's own fix moves it first. A track whose
    cues do not read holds the sidecar. Only a match goes through the share."""
    match = {"verdict": "match", "why": "w", "timing": {"fix": None, "why": "in time"}}
    late = {"verdict": "match", "why": "w", "timing": {"fix": {"rate": "1/1", "offset": 5.0}, "why": "5 s late"}}
    shifted = talk.cues(talk.RIGHT, offset=5.0)
    one, two = sub_probe(("eng", False, {}), audio=(("eng", True),)), sub_probe(("eng", False, {}), ("eng", False, {}), audio=(("eng", True),))
    unread = sub_probe(("eng", False, {"tag_number_of_frames": "400"}), audio=(("eng", True),))
    for j, cues, r, items, track_fix, want in (
            (two, RIGHT[:300], match, {"s1": RIGHT[:300], "s2": RIGHT}, None, (False, 0.75)),
            (one, RIGHT, match, {"s1": shifted}, late["timing"]["fix"], (True, 1.0)),
            (unread, RIGHT, match, {"s1": []}, None, (False, None))):
        d = hook.arr_decide.decide(j, "English")
        video, sides = sides_of(tmp_path, **{"Film.en.forced.srt": cues})
        results = {"Film.en.forced.srt": r, "s1": dict(match, timing={"fix": track_fix, "why": "w"})}
        full = "Film.en.forced.srt" in hook.forced_sides(video, j, d, results, {p: ("eng", 0, cs) for p, cs in items.items()}, sides)
        got = results["Film.en.forced.srt"]
        assert (full, got["forced"]["share"]) == want and got["verdict"] == ("match" if full else "unknown"), got
        assert bool(got["timing"]["fix"]) is (r["timing"]["fix"] is not None and got["forced"]["share"] == 1.0), got
    # A track of another language never counts, nor does a result other than a match, and a track at the bound is full
    other = sub_probe(("fre", False, {}), audio=(("eng", True),))
    at_bound = dict(one, container=dict(one["container"], properties=dict(one["container"]["properties"], duration=int(1200e9))))   # 80 cues are 4 a minute
    for j, cues, r, items, want in ((other, RIGHT, match, {"s1": OTHER}, None), (one, shifted, dict(late, verdict="mismatch"), {"s1": RIGHT}, None),
                                    (one, RIGHT, dict(match, verdict="unknown"), {"s1": RIGHT}, None),
                                    (at_bound, RIGHT[:80], match, {"s1": RIGHT[:80]}, {"track": "s1", "share": 1.0})):
        video, sides = sides_of(tmp_path, **{"Film.en.forced.srt": cues})
        results = {"Film.en.forced.srt": r}
        assert ("Film.en.forced.srt" in hook.forced_sides(video, j, hook.arr_decide.decide(j, "English"), results,
                                                           {p: ("fre" if j is other else "eng", 0, cs) for p, cs in items.items()}, sides)) is (r is match)
        assert results["Film.en.forced.srt"].get("forced") == want and results["Film.en.forced.srt"]["why"] == "w", results


def test_the_share_counts_a_plain_sidecar_of_its_language(tmp_path):
    """A sidecar of the forced sidecar's language whose name does not mark it forced counts as a full subtitle at
    forced_flag_events cues a minute, moved by its own fix. One of another language, one under the bound, and another
    forced sidecar never count."""
    j = sub_probe(audio=(("eng", True),))
    d = hook.arr_decide.decide(j, "English")
    match = {"verdict": "match", "why": "w", "timing": {"fix": None, "why": "in time"}}
    late = dict(match, timing={"fix": {"rate": "1/1", "offset": 5.0}, "why": "5 s late"})
    for i, (cues, other, r, want) in enumerate((
            (EDGES, {"Film.en.srt": RIGHT}, match, {"track": "Film.en.srt", "share": 0.482}),
            (RIGHT, {"Film.en.sdh.srt": talk.cues(talk.RIGHT, offset=5.0)}, late, {"track": "Film.en.sdh.srt", "share": 1.0}),
            (EDGES, {"Film.fr.srt": RIGHT}, match, None), (EDGES, {"Film.en.srt": RIGHT[:70]}, match, None),   # 3.75 cues a minute
            (EDGES, {"Film.forced.en.srt": RIGHT}, match, None))):
        video, sides = sides_of(tmp_path / str(i), **{"Film.en.forced.srt": cues}, **other)
        results = {"Film.en.forced.srt": dict(match), **{n: r for n in other}}
        full = "Film.en.forced.srt" in hook.forced_sides(video, j, d, results, {}, sides)
        assert (results["Film.en.forced.srt"].get("forced"), full) == (want, want is None or want["share"] == 1.0), (i, results)
    # A plain sidecar with more cues than the full text track counts in its place.
    j = sub_probe(("eng", False, {}), audio=(("eng", True),))
    video, sides = sides_of(tmp_path / "track", **{"Film.en.forced.srt": RIGHT[:300], "Film.en.srt": RIGHT})
    results = {"Film.en.forced.srt": dict(match), "Film.en.srt": match}
    assert hook.forced_sides(video, j, hook.arr_decide.decide(j, "English"), results, {"s1": ("eng", 0, RIGHT[:300])}, sides) == {}
    assert results["Film.en.forced.srt"]["forced"] == {"track": "Film.en.srt", "share": 0.75}, results


def test_the_plain_name_taken_after_the_plan_stops_the_rename(tmp_path):
    video, sides = sides_of(tmp_path, **{"Film.en.forced.srt": RIGHT, "Film.en.srt": OTHER})
    s = sides["Film.en.forced.srt"]
    with pytest.raises(OSError, match="the name Film.en.srt is taken"):
        hook.side_rename(s, {"sidecar": str(tmp_path / "v" / "Film.en.srt"), "data": open(s["path"], "rb").read(), "video": video})
    assert (tmp_path / "v" / "Film.en.forced.srt").read_text() == srt_text(RIGHT)


@pytest.mark.parametrize("files, who, to, taken", [
    ({"Film.en.srt": RIGHT[:-1]}, "Film.en.forced.srt", "Film.en.forced.srt.txt", "Film.en.srt"),   # other bytes hold the plain name
    ({"Film.en.srt": RIGHT}, "Film.en.forced.srt", "Film.en.srt", None),   # the same bytes: the forced name goes, and nothing is lost
    ({"Film.en.srt": OTHER}, "Film.en.forced.srt", "Film.en.srt", None),   # the run moves that sidecar away, so its name is free
    ({"Film.forced.en.srt": RIGHT[:-1]}, "Film.forced.en.srt", "Film.en.forced.srt.txt", "Film.en.srt"),   # two full forced sidecars of one language
])
@pytest.mark.parametrize("apply", [False, True])
def test_a_full_forced_sidecar_whose_plain_name_is_taken(env, tmp_path, settings, files, who, to, taken, apply):
    """With the name without the forced tag held, the sidecar gets the name no player reads. A dry run plans the names
    an apply takes."""
    settings(keep_days=7)
    video, sides = sides_of(tmp_path, **{"Film.en.forced.srt": RIGHT}, **files)
    sync = {n: {"verdict": "mismatch" if cs is OTHER else "match", "why": "w"} for n, cs in files.items()}
    unforce = {"Film.en.forced.srt": "full", **{n: "full" for n in files if "forced" in n}}
    got = {e["name"]: e for e in hook.sidecar_fix(sides, sync, apply, "radarr", "sub_time", video=video, unforce=unforce)}
    u = got[who]["unforce"]
    assert (u["to"], u.get("taken"), u["result"]) == (to, taken, "renamed" if apply else "dry run"), got
    if apply:
        assert not (tmp_path / "v" / who).exists() and (tmp_path / "v" / to).read_text() == srt_text(({"Film.en.forced.srt": RIGHT} | files)[who])
    else:
        assert sorted(os.listdir(tmp_path / "v")) == sorted(["Film.mkv", "Film.en.forced.srt", *files])


def test_subtitles_check_leaves_a_full_forced_sidecar_and_says_why(env, tmp_path, settings):
    settings(subtitles="check")
    video, sides = sides_of(tmp_path, **{"Film.en.forced.srt": RIGHT})
    (e,) = hook.sidecar_fix(sides, {}, True, "radarr", "hook", video=video, unforce={"Film.en.forced.srt": "full"})
    assert (e["action"], e["result"], e["left"], e["unforce"]["to"]) == ("unforce", "left", "SUBTITLES is set to check", "Film.en.srt"), e
    assert (tmp_path / "v" / "Film.en.forced.srt").exists() and not (tmp_path / "v" / "Film.en.srt").exists()
    lines = [x["code"] for f in hook.sub_findings({"sidecars": [e], "source": "hook"}, {}, set()) for x in f["lines"]]
    assert lines == ["unforced"], lines   # one line says why it stayed


def test_the_alert_says_where_a_full_forced_sidecar_went():
    line = lambda t="done", **x: hook.unmarked(hook.sub_line(dict({"code": "unforced", "name": "Film.en.forced.srt", "renamed": False}, **x), t))
    head = "The subtitles in Film.en.forced.srt hold the whole dialogue under a forced name, so players show them by themselves."
    assert line(renamed=True, to="Film.en.srt") == f"{head} Renamed the file to Film.en.srt."
    assert line(renamed=True, to="Film.en.forced.srt.txt", taken="Film.en.srt") == f"{head} Renamed the file to Film.en.forced.srt.txt, because Film.en.srt is taken."
    assert line("planned", to="Film.en.srt") == f"{head} --apply would rename the file to Film.en.srt."
    assert line(to="Film.en.srt", left="SUBTITLES is set to check") == f"{head} AMG didn't rename the file, because SUBTITLES is set to check."
    left = {"code": "unforced", "name": "Film.en.forced.srt", "renamed": False, "left": "it changed since the check"}
    assert hook.posts({"kind": "submatch", "lines": [left]}) and hook.stopped_at({"kind": "submatch", "lines": [left]}, "done") == "Writing the file"


def test_a_full_forced_sidecar_that_gets_its_broken_name_gets_no_plain_name(env, tmp_path):
    video, sides = sides_of(tmp_path, **{"Film.en.forced.srt": RIGHT})
    s = sides["Film.en.forced.srt"]
    s.update(garbled={"why": "w", "codepage": "cp1252", "lang": "eng", "read": None, "cut": 0, "cues": 9, "repair": False},
             broken={"lang": "en", "data": open(s["path"], "rb").read(), "numbers": range(1, 100), "video": video})
    assert hook.broken_plan(video, {s["name"]: s["broken"]}) is None   # as garbled_sidecars() plans it
    (e,) = hook.sidecar_fix(sides, {}, False, "radarr", "backfill", video=video, unforce={"Film.en.forced.srt": "full"})
    assert (e["action"], e["result"], e["to"]) == ("rename", "dry run", "Film.en.broken-encoding.srt.txt") and "unforce" not in e, e


def test_a_retimed_forced_sidecar_whose_rename_fails_stays_pending(env, monkeypatch, tmp_path):
    """The new times are written and the rename fails, so the saved check asks for another run."""
    forced_film(env, monkeypatch, tmp_path, _en_forced_srt=talk.cues(talk.RIGHT, offset=5.0))
    got, real = [], hook.sub_cache
    monkeypatch.setattr(hook, "sub_cache", lambda *a, **k: (got.append(a[4]), real(*a, **k))[1])
    monkeypatch.setattr(hook, "side_rename", lambda s, b: (_ for _ in ()).throw(OSError("busy")))
    hook.main([])
    (e,) = decided(env)["sidecars"]
    assert (e["result"], e["unforce"]["result"], e["unforce"]["left"], got) == ("retimed", "left", "busy", [True]), (e, got)


@pytest.mark.parametrize("late", [False, True])
def test_a_dry_run_names_the_rename_of_a_full_forced_sidecar(env, monkeypatch, settings, late):
    """With no place to keep the original, the new times of a late one stay, and the dry run still names the rename."""
    settings(keep_days=7)
    monkeypatch.setattr(hook, "keepable", lambda path, st: "the keep folder is not writable")
    n = os.path.basename(env["path"])[:-4] + ".en.forced.srt"
    r = dict(IN_TIME, timing={"fix": {"rate": "1/1", "offset": 2.0}, "why": "2 s late"}) if late else IN_TIME
    sub_time_film(env, monkeypatch, [("eng", False, {})], {"s1": REF}, sync={"s1": IN_TIME, n: r}, sides={".en.forced.srt": talk.moved_to(REF, offset=2.0 if late else 0.0)})
    hook.main(["--sub-time", env["path"]])
    rec = decided(env)
    (e,) = rec["sidecars"]
    assert (e["action"], e["result"], e["unforce"], rec["result"]) == \
        ("retime" if late else "unforce", "left" if late else "dry run", {"to": n.replace(".forced", ""), "result": "dry run"}, "dry run"), (e, rec["result"])


STREAMS = [{"index": 0, "codec_type": "video", "codec_name": "h264"}, {"index": 1, "codec_type": "audio", "codec_name": "aac"},
           {"index": 2, "codec_type": "subtitle", "codec_name": "mov_text"}]
LATE = talk.cues(talk.RIGHT, offset=2.0)


def converted(env, monkeypatch, tmp_path, settings, cues, track=None, answer=None, unread=None, name="Film.en.forced.srt", secs=None, audio=(("eng", True),),
              plain=None):
    """(the sidecars to mux, info, the probe, the video) of convert_subs() on an MP4 beside the sidecar name of cues,
    through the real word check with the model faked. track is the cues of an English timed-text track, for which
    mkvmerge names no codec. unread says how the conversion misses it: "unpaired", a SubRip track that ffprobe does
    not list, "broken", or "failed", a read that fails. secs is the duration mkvmerge gives, where ffprobe's is
    talk.DURATION. audio are the audio tracks of sub_probe(). plain is the cues of a sidecar Film.en.srt beside it."""
    for d in ("v", "w"):
        (tmp_path / d).mkdir()
    video = tmp_path / "v" / "Film.mp4"
    video.write_bytes(b"x")
    (tmp_path / "v" / name).write_text(srt_text(cues))
    if plain:
        (tmp_path / "v" / "Film.en.srt").write_text(srt_text(plain))
    settings(keep_days=7)
    monkeypatch.setattr(hook, "originals_root", lambda p: str(tmp_path / ".kept"))
    hearing(env, monkeypatch, {"s1": track} if track else {}, answer=answer)   # a Matroska read of the source would get track
    monkeypatch.setattr(hook, "run_bounded", lambda argv, *a, **k: types.SimpleNamespace(returncode=1, stdout="", stderr="x") if unread == "failed" else
                        types.SimpleNamespace(returncode=0, stdout=srt_text(track), stderr=""))
    j = sub_probe(*([("eng", False, {} if unread == "unpaired" else {"codec_id": None})] if track else []), audio=audio)
    j["container"]["properties"]["duration"] = int((secs or talk.DURATION) * 1e9)
    info = {}
    keep, drop = hook.convert_subs(str(video), j, STREAMS if track and unread != "unpaired" else STREAMS[:2], hook.sidecar_subs(str(video)), talk.DURATION,
                                   True, str(tmp_path / "w"), info, **({"broken": {2}} if unread == "broken" else {}))
    assert drop == [], drop
    return keep, info, j, video


@pytest.mark.parametrize("cues, track, unforced, held", [
    (RIGHT, None, True, False),   # no full text track
    (RIGHT, RIGHT, True, False),
    (LATE, RIGHT, True, False),   # muxed with new times
    (PART, RIGHT, False, True),   # a real forced subtitle
    ([c for i, c in enumerate(LATE) if i % 3], RIGHT, False, True),   # a real forced subtitle keeps its times too
    (RIGHT[:70], RIGHT, False, False),   # 3.75 cues a minute, under the bound, so never checked
])
def test_a_conversion_mutes_the_forced_flag_of_a_full_forced_sidecar(env, monkeypatch, tmp_path, settings, cues, track, unforced, held):
    """A conversion decides as the check beside a Matroska file does. A dense forced sidecar whose words match and that
    holds the share of the source's own timed-text track goes into the MKV with no forced flag. A real forced
    sidecar, and one under the bound, go in with the flag and their times."""
    keep, info, j, video = converted(env, monkeypatch, tmp_path, settings, cues, track)
    (s,) = keep
    name = "Film.en.forced.srt"
    assert (FORCED not in s["flags"], info.get("sidecars_unforced") == [name]) == (unforced, unforced), (s, info)
    assert (FORCED in hook.convert_cmd(str(video), "/t.mkv", j, keep)) is not unforced
    r = (info.get("subcheck") or {}).get(name)
    assert (r is None) is (len(cues) == 70), info.get("subcheck")
    assert bool(r and r.get("held")) is held and (r or {}).get("verdict", "unknown") == ("unknown" if held or r is None else "match"), r
    assert bool(s.get("retimed")) is (cues is LATE) and "sidecars_unmatched" not in info, (s, info)
    assert (video.parent / name).read_text() == srt_text(cues)


@pytest.mark.parametrize("cues, unforced", [(EDGES, False), (RIGHT, True)])
def test_a_conversion_counts_a_full_plain_sidecar_for_the_share(env, monkeypatch, tmp_path, settings, cues, unforced):
    """No text track in the source, and a full Film.en.srt beside it. A real forced sidecar whose words match goes in
    with its flag, and a copy of the plain sidecar goes in with none."""
    keep, info, _, _ = converted(env, monkeypatch, tmp_path, settings, cues, plain=RIGHT)
    (s,) = [s for s in keep if s["name"] == "Film.en.forced.srt"]
    r = info["subcheck"]["Film.en.forced.srt"]
    assert (FORCED not in s["flags"], r["forced"]["track"], bool(r.get("held"))) == (unforced, "Film.en.srt", not unforced), (s, r)
    assert sorted(x["name"] for x in keep) == ["Film.en.forced.srt", "Film.en.srt"] and info.get("sidecars_unforced", []) == ["Film.en.forced.srt"] * unforced, info


@pytest.mark.parametrize("cues, answer", [(OTHER, None), (RIGHT, {"why": "no time left"})])
def test_a_conversion_muxes_a_dense_forced_sidecar_that_does_not_match_as_before(env, monkeypatch, tmp_path, settings, cues, answer):
    """A dense forced sidecar of other text, and one the check gives no verdict, go into the MKV as before, with their
    flag and times. The mismatch turns into unknown at once, so no language read runs and the second English audio
    track gets no hearing."""
    monkeypatch.setattr(hook, "lid_langs", lambda *a: pytest.fail("no language read for a forced sidecar"))
    keep, info, _, video = converted(env, monkeypatch, tmp_path, settings, cues, answer=answer, audio=(("eng", True), ("eng", False)))
    r = info["subcheck"]["Film.en.forced.srt"]
    assert [(s["flags"], s.get("retimed")) for s in keep] == [([FORCED], None)] and r["verdict"] == "unknown" and "others" not in r, info
    assert r["why"].endswith(HOLD) is (cues is OTHER) and [i for i, _, _ in env["words"]] == [0], (r, env["words"])
    assert "sidecars_unforced" not in info and "sidecars_unmatched" not in info and (video.parent / "Film.en.forced.srt").read_text() == srt_text(cues), info
    assert sorted(os.listdir(video.parent)) == ["Film.en.forced.srt", "Film.mp4"]


@pytest.mark.parametrize("unread", ["unpaired", "broken", "failed"])
def test_a_conversion_keeps_the_flag_beside_a_text_track_it_does_not_read(env, monkeypatch, tmp_path, settings, unread):
    """A text track that does not pair, see convert.sub_streams(), and a broken one hold no lines and no frame count. It
    may be full, so the sidecar goes in forced. A track whose read fails is an item with no cue, so no window is heard."""
    keep, info, _, _ = converted(env, monkeypatch, tmp_path, settings, PART, RIGHT, unread=unread)
    r = info["subcheck"]["Film.en.forced.srt"]
    assert [s["flags"] for s in keep] == [[FORCED]] and "sidecars_unforced" not in info, info
    if unread == "failed":
        assert (r["verdict"], r["why"]) == ("unknown", "a part of the file holds no cue") and "s1" in info["subcheck"], r
        return
    assert (r["verdict"], r["forced"]) == ("unknown", {"track": "s1", "share": None}) and "the lines of s1, a text track of its language, do not read" in r["why"], r
    assert "s1" not in info["subcheck"], info["subcheck"]


def test_a_conversion_keeps_a_real_forced_sidecar_away_from_the_windows(env, monkeypatch, tmp_path, settings):
    """The windows of the source's track sit where the sidecar holds no line, so its words do not match there."""
    keep, info, _, _ = converted(env, monkeypatch, tmp_path, settings, MID, RIGHT)
    r = info["subcheck"]["Film.en.forced.srt"]
    assert [s["flags"] for s in keep] == [[FORCED]] and "sidecars_unmatched" not in info and r["verdict"] == "unknown" and r["why"].endswith(HOLD), r
    assert info["subcheck"]["s1"]["verdict"] == "match"


def test_a_conversion_mutes_only_the_forced_flag(env, monkeypatch, tmp_path, settings):
    keep, info, _, _ = converted(env, monkeypatch, tmp_path, settings, RIGHT, name="Film.en.sdh.forced.srt")
    assert [s["flags"] for s in keep] == [[hook.SIDECAR_FLAGS["sdh"]]] and info["sidecars_unforced"] == ["Film.en.sdh.forced.srt"], info


def test_a_conversion_takes_the_bound_from_the_duration_it_hears(env, monkeypatch, tmp_path, settings):
    """mkvmerge's duration counts over ffprobe's, as for the hearing, so the check and forced_sides() agree on a
    sidecar near the bound. 80 cues are 4.3 a minute of ffprobe's 1,120 s and 3.7 of mkvmerge's 1,300 s."""
    keep, info, _, _ = converted(env, monkeypatch, tmp_path, settings, RIGHT[:80], secs=1300)
    assert [s["flags"] for s in keep] == [[FORCED]] and info == {}, info


def test_a_real_forced_sidecar_away_from_the_windows_keeps_its_name(env, monkeypatch, tmp_path):
    """Beside a full English track, the windows sit in the first and last parts of the film, where the sidecar holds no
    line. Its words do not match there, so it keeps its name."""
    forced_film(env, monkeypatch, tmp_path, RIGHT, _en_forced_srt=MID)
    hook.main([])
    rec = decided(env)
    side = env["path"][:-4] + ".en.forced.srt"
    r = rec["subcheck"][os.path.basename(side)]
    assert (r["verdict"], r["held"]) == ("unknown", True) and r["why"].endswith(HOLD) and rec["subcheck"]["s1"]["verdict"] == "match", rec["subcheck"]
    assert "sidecars" not in rec and open(side).read() == srt_text(MID)


def test_a_forced_sidecar_moves_no_window_of_the_other_subtitles(env, monkeypatch):
    """The windows and the later hearings follow the other items of the audio track, so the full track gets the
    result it gets alone. Alone, the forced sidecar picks the windows from its own cues."""
    j = sub_probe(("eng", False, {}), audio=(("eng", True),))
    hearing(env, monkeypatch, {})
    late = talk.cues(talk.RIGHT, offset=2.0)   # a fix of the full track asks for more hearings
    alone = hook.sub_verdicts("/m/Film.mkv", j, {"s1": ("eng", 0, late)})
    both = hook.sub_verdicts("/m/Film.mkv", j, {"s1": ("eng", 0, late), "f": ("eng", 0, hook.Forced(MID))})
    assert both["s1"] == alone["s1"] and alone["s1"]["timing"]["fix"], (alone["s1"], both["s1"])
    assert both["f"]["verdict"] == "mismatch", both["f"]   # sub_held() makes it unknown
    # A forced sidecar whose times drift asks for no middle window. When both have a small fix, the fix of the full
    # track picks the windows of the line, though the forced sidecar comes first. Neither moves a window of the track.
    drift = hook.Forced(talk.cues(talk.RIGHT, rate=fractions.Fraction(25, 24)))
    assert hook.sub_verdicts("/m/Film.mkv", j, {"s1": ("eng", 0, RIGHT), "f": ("eng", 0, drift)})["s1"] == hook.sub_verdicts("/m/Film.mkv", j, {"s1": ("eng", 0, RIGHT)})["s1"]
    small = talk.cues(talk.RIGHT, offset=1.2)
    alone = hook.sub_verdicts("/m/Film.mkv", j, {"s1": ("eng", 0, small)})
    both = hook.sub_verdicts("/m/Film.mkv", j, {"f": ("eng", 0, hook.Forced(talk.cues(talk.RIGHT, offset=0.8))), "s1": ("eng", 0, small)})
    assert both["s1"] == alone["s1"] and alone["s1"]["timing"]["line"], alone["s1"]["timing"]
    assert hook.sub_groups({"s1": ("eng", 0, late), "f": ("eng", 0, hook.Forced(PART))}) == {0: ("eng", late)}
    assert hook.sub_groups({"f": ("eng", 0, hook.Forced(PART))}) == {0: ("eng", PART)}


@pytest.mark.parametrize("frames, full, cues, held", [(None, False, [], True), (None, True, [], False), ("400", False, [], True),
                                                     (None, False, RIGHT[:40], False)])
def test_a_text_track_that_does_not_read_and_has_no_frame_count_holds_the_sidecar(tmp_path, frames, full, cues, held):
    """An import reads only the tracks the Cues index. A track that ffmpeg wrote carries no frame count either, so it may
    be full, and the sidecar keeps its forced name. A whole read that gives no line says the track is empty. A frame
    count makes it full. A read of 40 lines makes it sparse."""
    j = sub_probe(("eng", False, {"tag_number_of_frames": frames} if frames else {}), audio=(("eng", True),))
    video, sides = sides_of(tmp_path, **{"Film.en.forced.srt": PART})
    match = {"verdict": "match", "why": "w", "timing": {"fix": None, "why": "in time"}}
    results = {"Film.en.forced.srt": dict(match), "s1": dict(match)}
    out = hook.forced_sides(video, j, hook.arr_decide.decide(j, "English"), results, {"s1": ("eng", 0, cues)}, sides, full)
    if not held:
        assert list(out) == ["Film.en.forced.srt"] and "the file holds no full subtitle" in out["Film.en.forced.srt"], out
        return
    assert out == {}
    r = results["Film.en.forced.srt"]
    assert (r["verdict"], r["held"], r["forced"]) == ("unknown", True, {"track": "s1", "share": None}), r
    assert f"the lines of s1, a {'full ' if frames else ''}text track of its language, do not read" in r["why"], r
