# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""The write stage of a run, see process.write() and docs/design.md, "Write stage". Every check and decision runs on
the file as found, then the run writes it once. A planned remux carries the flag edits, else mkvpropedit makes them,
with two guards: a file with bytes past its Segment end takes the edits in a remux, and a layout that the edit broke
gets its repair in the same run. The flow tests fake the tools, see the env fixture. The files of the other tests are
made up."""
import copy
import fcntl
import json
import os
import shutil
import signal
import subprocess
import threading
import time
import types

import pytest

from test_arr_media_guard import (FLAG_PASS, HEADER_HP, IN_TIME, REAL_EXIT, REAL_FLOCK, REF, SHAPES, SHOW_EPS, SHOWN_SUBS, SILENCE, analyzes, as_sonarr,  # noqa: F401
                                  backfill_films, burn, check_listed, claimed, lid, tracks,
                                  convertible, decided, english_film, enqueue, env, films, finals, garbled_av, garbled_run, grabbed, hearing, hook,
                                  japanese_film, unlisted,
                                  japanese_burn, last_decided, late_english_film, layouts, lock_changes, log_lines, mk, mkvs, mp4_import, mp4_named_mkv,
                                  one_alert_film, pool, posted, queue_analysis, radarr_extras, real_convert, real_fork, real_wait, regrabs_counted,
                                  run_worker, silent, sub_probe, sub_time_film, talk, took_out, trace, traced, two_lines, upgrade, verdict,
                                  wrong_film)

D = hook.arr_decide
REAL_RESUB = hook.resub
REAL_FLAG_EDITS = hook.flag_edits
TRACKS_LATE = "Tracks sits after the first Cluster, and no SeekHead before it lists it"
LAYOUT = f"the header layout breaks the Matroska rules: {TRACKS_LATE}"
LAYOUT_HP = dict(HEADER_HP, issue=[f"{LAYOUT}"], first=False, edit_tail=0, edit_blocked=[], enclosed=None, tail=0)
JOINED = "the bytes past the Segment end start another Matroska file"


def header_issue(env, monkeypatch, result=("header_repaired", "header repaired"), after=None, repairable=True, **hp):
    """A file whose header has the layout issue LAYOUT_HP, with the fields hp, until a remux ran. The video check finds
    damage unless repairable, and records the issue it got. repack() records (apply, its edits) for each call. An
    applied one that works writes the new file under a new inode, as Swap's rename leaves it: one more byte, and the
    probe after, else the file's probe with the edits applied. result is what an applied repack() gives. Returns the
    calls."""
    calls = {"probes": 0, "checks": [], "repairs": [], "done": False}
    issue = dict(LAYOUT_HP, **hp)
    for i, t in enumerate(env["probe"]["tracks"]):   # mkvmerge -J numbers the tracks, and a remux maps the edits by them
        t["id"] = i

    def header_of(path, j=None):
        calls["probes"] += 1
        return None if calls["done"] else copy.deepcopy(issue)

    def video_check(path, again=False, j=None, hp=None):
        calls["checks"].append(hp and hp["issue"])
        h = dict(hp, repairable=repairable, blocked=[] if repairable else ["a blank gap"]) if hp and hp["issue"] else hp
        return None, [], {"fault": None, "header": h, "zeros": {"hits": []}}

    def repack(path, j, st, apply, hp=None, edits=()):
        calls["repairs"].append((apply, [list(e) for e in edits]))
        if hook.links(st) > 1:
            return "header_repair_skipped", "header repair skipped, hardlinked: " + "; ".join(hp["issue"]), {}
        if not apply:
            return "would_repair_header", "would repair header: " + "; ".join(hp["issue"]), {}
        if result[0] in hook.REPAIRED:
            calls["done"] = True
            env["files"][path] = copy.deepcopy(after) if after else hook.planned_state(j, edits)[0]
            with open(path + ".new", "wb") as f:   # a new size, as the new file of a remux has
                f.write(open(path, "rb").read() + b"r")
            os.chmod(path + ".new", os.stat(path).st_mode)
            os.replace(path + ".new", path)
            return (*result, {"old_size": st.st_size, "old_duration": hp["duration"], "end": hp["end"], "file_key": list(hook.file_key(os.stat(path)))})
        return (*result, {"old_size": st.st_size, "old_duration": hp["duration"], "end": hp["end"]})
    for name, fake in (("header_of", header_of), ("video_check", video_check), ("repack", repack)):
        monkeypatch.setattr(hook, name, fake)
    return calls


def rescans(env):
    return [w for w in env["writes"] if w[1] == "command"]


def test_a_layout_issue_and_the_flag_edits_take_one_remux(env, monkeypatch):
    """The import plans the header repair and decides on the file as found. One remux repairs the header and carries
    every flag edit, so mkvpropedit never runs. The record names the edits, and the app gets one rescan."""
    calls = header_issue(env, monkeypatch)
    hook.main([])
    rec = decided(env)
    edits = rec["edits"]
    assert edits and calls["repairs"] == [(True, edits)] and env["mkvpropedit"] == [], calls
    assert (rec["outcome"], rec["reasons"][0], rec["edits"], rec["replan_edits"]) == ("edited", "header_repaired", edits, 0), rec
    assert [r.get("outcome", r["result"]) for r in log_lines(env)][:2] == ["header_repaired", "edited"]   # no "editing" line, as no mkvpropedit ran
    assert D.unapplied(env["files"][env["path"]], edits) == [] and len(rescans(env)) == 1 and rec["header_repair"]["rescan"] == "sent"
    assert analyzes(env) == ["/library/metadata/7101/analyze"]


def test_the_plan_after_a_remux_keeps_the_tag_that_sonarrs_file_languages_back(env, monkeypatch, tmp_path):
    """A Sonarr import whose header repair carries the new tag of an und dub. The plan of the new file tags as the run
    did, with Sonarr's languages for the file, so no edit takes the tag back."""
    series = {"id": 5, "title": "Show J", "originalLanguage": {"name": "Japanese"}}
    as_sonarr(monkeypatch, env, series, SHOW_EPS[:1])
    record = {"id": 9, "seriesId": 5, "path": env["path"], "languages": [{"id": 3, "name": "Spanish"}, {"id": 8, "name": "Japanese"}]}
    monkeypatch.setattr(hook, "arr", lambda app, p: {"series/5": series, "episode?episodeFileId=9": SHOW_EPS[:1], "episodefile/9": record}[p])
    env["probe"] = tracks(("video", "und", None, 1, True, {}), ("audio", "und", None, 2, True, {"audio_channels": 2}),
                          ("audio", "und", None, 3, False, {"audio_channels": 2}))
    lid(env, monkeypatch, tmp_path, lambda argv: {"0": "spa", "1": "jpn"}[argv[3]])
    calls = header_issue(env, monkeypatch)
    hook.main([])
    rec = decided(env)
    assert ["track:=2", "es", "und", D.LANG_EDIT] in calls["repairs"][0][1] and (rec["outcome"], rec["replan_edits"]) == ("edited", 0), rec


def test_a_planned_remux_under_the_shared_lock_raises_no_replan(env, monkeypatch):
    """A job process checks under the shared lock and takes it exclusive for the write. A remux no longer runs the job
    again from the start."""
    calls = header_issue(env, monkeypatch)
    ops = []
    monkeypatch.setattr(hook.fcntl, "flock", lock_changes(ops))
    hook.run_job(enqueue(env, 0, env["path"]), [], shared=True)
    assert [r for r in log_lines(env) if r.get("result") == "warning"] == [] and len(calls["checks"]) == 1, log_lines(env)
    assert ops[:3] == ["shared", "unlock", "exclusive"] and calls["repairs"] == [(True, decided(env)["edits"])] and env["mkvpropedit"] == []


def test_a_failed_remux_runs_the_fallback_edit(env, monkeypatch):
    """The original stays, and mkvpropedit makes the edits of the plan. The header finding says why the repair failed.
    The run tries no second header repair."""
    calls = header_issue(env, monkeypatch, result=("header_repair_failed", "header repair failed: the size changed from 1000 to 2000 bytes"))
    monkeypatch.setattr(hook, "layout_of", lambda path: TRACKS_LATE)   # the layout stays broken, and no second repair runs
    hook.main([])
    rec = decided(env)
    assert rec["edits"] and calls["repairs"] == [(True, rec["edits"])] and len(env["mkvpropedit"]) == 1 and rec["outcome"] == "edited", rec
    assert rec["reasons"][0] == "header_repair_failed" and rec["findings"] == [{"kind": "header", "why": "the size changed from 1000 to 2000 bytes"}]
    assert rescans(env) == []


def test_a_failed_remux_of_a_file_with_a_tail_keeps_its_flags(env, monkeypatch):
    """mkvpropedit would put the bytes past the Segment end inside the Segment, so the flags stay. One alert, the edit
    finding, says why."""
    calls = header_issue(env, monkeypatch, result=("header_repair_failed", "header repair failed: the size changed"), edit_tail=700)
    hook.main([])
    rec = decided(env)
    assert len(calls["repairs"]) == 1 and env["mkvpropedit"] == [] and rec["outcome"] == "edit_failed", rec
    assert rec["result"] == "not edited, as a flag edit would put the 700 bytes past its end inside the Matroska Segment: " \
                            "header repair failed: the size changed", rec["result"]
    assert [f["kind"] for f in rec["findings"]] == ["edit"] and rec["header_repair"]["edit"] is True


TAIL = "a flag edit would put the 700 bytes past its end inside the Matroska Segment"
PAD = "the file holds 700 bytes past the end of its Matroska Segment"
PADDED = dict(issue=[PAD], edit_tail=700, rfc={"padding": ["700 bytes past the Segment end"]})   # the header stage of 700 bytes of padding


def test_a_tail_and_the_flag_edits_take_one_remux(env, monkeypatch):
    """Owner 2026-10-20: bytes past the Segment end are a header issue at any count. The import plans the header
    repair, and the flag edits ride it in place of mkvpropedit. The video check of the import looks for damage first."""
    calls = header_issue(env, monkeypatch, **PADDED, result=("tail_removed", "tail removed"))
    hook.main([])
    rec = decided(env)
    assert rec["edits"] and calls["repairs"] == [(True, rec["edits"])] and env["mkvpropedit"] == [], calls
    assert calls["checks"] == [[PAD]], calls
    assert (rec["outcome"], rec["reasons"][0], rec["header_repair"]["code"]) == ("edited", "tail_removed", "tail_removed"), rec
    assert rec["header_repair"]["issue"] == [PAD] and rec["rfc"] == PADDED["rfc"]


def test_damage_keeps_the_flags_of_a_file_with_a_tail(env, monkeypatch):
    """The video check finds damage, so no repair runs, and mkvpropedit would enclose the tail, so the run writes
    nothing."""
    calls = header_issue(env, monkeypatch, **PADDED, repairable=False)
    hook.main([])
    rec = decided(env)
    assert calls["repairs"] == [] and env["mkvpropedit"] == [] and rec["outcome"] == "edit_failed", rec
    assert rec["result"] == f"not edited, as {TAIL}: a blank gap", rec["result"]


def test_an_edit_blocked_tail_writes_nothing(env, monkeypatch):
    """Another Matroska file past the Segment end blocks the remux. The run writes nothing, keeps the flags and alerts."""
    calls = header_issue(env, monkeypatch, **dict(PADDED, edit_blocked=[JOINED]))
    hook.main([])
    rec = decided(env)
    assert calls["repairs"] == [] and env["mkvpropedit"] == [] and rec["outcome"] == "edit_failed", rec
    assert rec["result"] == f"not edited, as a flag edit would put the 700 bytes past its end inside the Matroska Segment: {JOINED}"
    assert [f["kind"] for f in rec["findings"]] == ["edit"] and rec["after"] == rec["before"]
    assert (rec["header_repair"]["code"], rec["header_repair"]["edit"]) == ("header_repair_skipped", True), rec["header_repair"]
    assert rec["alerts"][0].endswith("A change in place would break the layout of the file, and AMG could not rewrite the file instead. The file "
                                     "still opens, and its default tracks are the Portuguese audio (track 1) and the Portuguese subtitles "
                                     "(track 1). The original file was not changed."), rec["alerts"]
    assert hook.edit_unmade(env["path"]) and not hook.hook_edit_failed(env["path"])   # mkvpropedit never ran, so the refusal keeps its own mark


def read_only(path):
    """Make path a file that the run cannot write. Root may write a file of mode 0444, so a test of it skips as root."""
    if os.geteuid() == 0:
        pytest.skip("root may write a file of mode 0444, so the file is not read only")
    os.chmod(path, 0o444)


def test_a_read_only_file_gets_no_edits_in_the_remux(env, monkeypatch):
    """The remux still repairs the header, as before. The edits stay off the file, so its outcome stays read_only. The
    alert names them, and it says nothing of the original, because the remux replaced the file."""
    calls = header_issue(env, monkeypatch)
    read_only(env["path"])
    hook.main([])
    rec = decided(env)
    assert calls["repairs"] == [(True, [])] and env["mkvpropedit"] == [] and rec["outcome"] == "read_only", rec
    assert rec["reasons"][0] == "header_repaired" and rec["edits"] and rec["replan_edits"] == len(rec["edits"])
    assert rec["alerts"] == [READ_ONLY_EDITS.removesuffix(" The original file was not changed.")] and rec["alert_result"] == ["sent"], rec


READ_ONLY_EDITS = ("edit: Couldn't turn the default flag on for the English audio (track 2), and off for the Portuguese audio (track 1) and "
                   "the Portuguese subtitles (track 1). The file is read-only for AMG. The original file was not changed.")


def test_a_read_only_file_posts_the_edits_it_could_not_make_once(env):
    """Tester 2026-12-19: a file that the AMG user cannot write got none of its planned edits, and no alert said so. The
    import now posts one alert that names each edit. An import of the same file posts it no second time."""
    read_only(env["path"])
    hook.main([])
    hook.main([])
    env["files"][env["path"]]["tracks"][3]["properties"]["default_track"] = False   # the subtitles are off now, so the plan has one edit less
    hook.main([])
    first, second, third = [r for r in log_lines(env) if "schema" in r]
    assert (first["outcome"], first["alerts"], first["alert_result"]) == ("read_only", [READ_ONLY_EDITS], ["sent"]), first
    assert (second["outcome"], second["alert_result"], env["mkvpropedit"]) == ("read_only", ["already sent"], []), second
    assert (third["outcome"], len(third["edits"]), third["alert_result"]) == ("read_only", 2, ["sent"]), third
    assert [t for t, _ in posted(env)] == ["Track flag change failed"] * 2, posted(env)


def test_a_hard_linked_file_stays_silent(env):
    """Owner 2026-12-19: a hard-linked file keeps its flags with no alert, as before."""
    os.link(env["path"], env["path"] + ".download")
    hook.main([])
    rec = decided(env)
    assert (rec["outcome"], rec["findings"], posted(env), env["mkvpropedit"]) == ("hardlinked", [], [], []), rec


def sub_check_film(env, monkeypatch):
    """An English film whose subtitles match and play by default, so the flags need one edit, for a --sub-check backfill."""
    english_film(env, ("eng", True, {}))
    hearing(env, monkeypatch, {"s1": talk.cues(talk.RIGHT)})
    env["movies"]["movie"] = [dict(env["movies"]["movie/7"], id=7, movieFile={"id": 11, "path": env["path"]})]
    monkeypatch.setattr(hook.os, "nice", lambda n: None)


def test_a_read_only_file_asks_for_its_edits_until_an_apply_makes_them(env, monkeypatch, capsys):
    """Owner 2026-12-19: the saved result of a read-only file asks for its edits. So the next --sub-check --apply takes
    the file again, and once the file is writable it makes the edits, and the file then counts as done."""
    sub_check_film(env, monkeypatch)
    read_only(env["path"])
    hook.main(["--backfill", "radarr", "--sub-check", "--apply"])
    assert last_decided(env)["outcome"] == "read_only" and env["mkvpropedit"] == [] and not hook.sub_cached(env["path"]), last_decided(env)
    os.chmod(env["path"], 0o644)
    hook.main(["--backfill", "radarr", "--sub-check", "--apply"])
    assert last_decided(env)["outcome"] == "edited" and len(env["mkvpropedit"]) == 1 and hook.sub_cached(env["path"]), last_decided(env)
    capsys.readouterr()
    hook.main(["--backfill", "radarr", "--sub-check"])
    assert '"subtitles_cached": 1' in capsys.readouterr().out


def test_a_hard_linked_file_asks_for_no_edit(env, monkeypatch):
    """A hard link refuses every edit, so its saved result asks for nothing, as before."""
    sub_check_film(env, monkeypatch)
    os.link(env["path"], env["path"] + ".download")
    hook.main(["--backfill", "radarr", "--sub-check", "--apply"])
    assert last_decided(env)["outcome"] == "hardlinked" and hook.sub_cached(env["path"]), last_decided(env)


def test_a_read_only_file_posts_once_beside_the_deep_analysis_and_stays_pending(env, monkeypatch, settings):
    """The tester's case at SUBTITLES=deep: the import cannot write the file, and its deep analysis keeps the flags. The
    flag alert posts at the import and never again. The held subtitle alert posts once, from the deep analysis. The
    deep analysis saves a result that still asks for the edits, so a later --sub-check --apply takes the file."""
    one_alert_film(env, monkeypatch, settings, "left")
    env["probe"] = sub_probe(("eng", True, {}), audio=(("eng", True),))   # the subtitles play by default, so the import plans an edit
    read_only(env["path"])
    hook.main([])
    first, (deep,) = two_lines(env)
    assert first["outcome"] == "read_only" and dict(zip(first["alert_kinds"], first["alert_result"])) == {"subtiming": hook.HOLD_RESULT, "edit": "sent"}
    assert deep["flags_kept"] and deep["alert_kinds"] == ["subtiming"] and deep["alert_result"] == ["sent"], deep
    assert [t for t, _ in posted(env)] == ["Track flag change failed", "Subtitles out of sync"], posted(env)
    assert not hook.sub_cached(env["path"]) and not hook.sub_cached(env["path"], "deep")


def test_a_read_only_file_claims_no_subtitle_turned_off(env, monkeypatch):
    """The text of a forced subtitle reads as Romanian, so the plan turns its flags off. The file is read-only, so the
    language alert claims no flag change, and the flag alert names the edits the file did not get."""
    env["probe"] = copy.deepcopy(SHOWN_SUBS)
    monkeypatch.setattr(hook, "subtitle_read", lambda path, j, want: {"s1": ("rum", 1.0, "100% rum"), "s3": ("fre", 0.96, "96% fre")})
    read_only(env["path"])
    hook.main([])
    rec = decided(env)
    assert rec["outcome"] == "read_only" and rec["alert_kinds"] == ["sublang", "edit"] and env["mkvpropedit"] == [], rec
    assert rec["alerts"][0] == ("sublang: Subtitle track 1 is tagged English, but its text reads as Romanian. Nothing else confirms another "
                                "language, so the tag was kept."), rec["alerts"]
    assert rec["alerts"][1] == ("edit: Couldn't turn the default flag off for the English forced subtitles (track 1). Couldn't turn the forced "
                                "flag off for the English forced subtitles (track 1). Couldn't change the language of the subtitles (track 3) "
                                "from English to French. The file is read-only for AMG. The original file was not changed."), rec["alerts"]


def test_a_read_only_original_converts_and_its_copy_posts_the_edits(env, monkeypatch):
    """The conversion writes the new file with the mode of the read-only original, so the flag edit of the copy refuses.
    The alert names the edits, and it says nothing of the original, because the conversion replaced the file."""
    mp4, mkv = mp4_import(env, monkeypatch)
    read_only(mp4)
    hook.main([])
    rec = decided(env)
    assert (rec["outcome"], rec["reasons"][0], rec["path"], os.stat(mkv).st_mode & 0o777) == ("read_only", "repacked", mkv, 0o444), rec
    assert rec["alert_kinds"] == ["edit"] and rec["alert_result"] == ["sent"] and env["mkvpropedit"] == [], rec
    assert rec["alerts"] == ["edit: Couldn't turn the default flag off for the English subtitles (track 1). The file is read-only for AMG."]


def test_a_deep_analysis_that_keeps_the_flags_of_a_writable_file_asks_for_nothing(env, monkeypatch, settings):
    """The import makes no flag edit here, so the deep analysis keeps flags its decision would change. The file is
    writable, so its result asks for nothing, as before 2.27.1."""
    one_alert_film(env, monkeypatch, settings, "left")
    env["probe"] = sub_probe(("eng", True, {}), audio=(("eng", True),))
    monkeypatch.setattr(hook, "flag_edits", lambda ctx, d, unmatched: REAL_FLAG_EDITS(ctx, d, unmatched) if ctx.background else [])
    hook.main([])
    first, (deep,) = two_lines(env)
    assert (first["outcome"], deep["outcome"], env["mkvpropedit"]) == ("no_change", "no_change", []) and deep["flags_kept"], deep
    assert hook.sub_cached(env["path"], "deep")


def test_a_read_only_file_no_app_lists_asks_for_nothing(env, monkeypatch):
    """No app lists the file, so --sub-time keeps every flag and plans no edit for a later apply. Its result asks for
    nothing, though the file is read-only."""
    japanese_film(env, ("eng", True, {}))
    hearing(env, monkeypatch, {"s1": talk.cues(talk.RIGHT)})
    unlisted(env, monkeypatch)
    read_only(env["path"])
    hook.main(["--sub-time", env["path"], "--apply"])
    rec = decided(env)
    assert (rec["outcome"], env["mkvpropedit"]) == ("no_change", []) and rec["flags_kept"].startswith("no app lists the file"), rec
    assert hook.sub_cached(env["path"], "sub_time")


def unmatched_in_deep(env, monkeypatch, settings, level="deep"):
    """The English subtitles play by default. At SUBTITLES deep the import finds them in time, and the deep analysis
    finds that they do not match, so it plans to turn them off. At SUBTITLES fix the import finds that itself."""
    one_alert_film(env, monkeypatch, settings, "left")
    settings(subtitles=level)
    env["probe"] = sub_probe(("eng", True, {}), audio=(("eng", True),))
    other = {"verdict": "mismatch", "why": "the heard words match the cues at 10%, 12% at best", "windows": [], "timing": {"fix": None, "why": "x"}}
    monkeypatch.setattr(hook, "sub_verdicts", lambda path, j, items, starts=None, line=True, deep=False, streams=None: {
        k: dict(IN_TIME if line and level == "deep" else other, audio=0, starts=[]) for k in items if k == "s1"})


def failing_mkvpropedit(monkeypatch, outcome):
    """mkvpropedit leaves the file as it is. It fails for edit_failed, and it ends well for verify_failed."""
    real = hook.subprocess.run
    done = type("R", (), {"returncode": 2 if outcome == "edit_failed" else 0, "stdout": "", "stderr": "bad"})
    monkeypatch.setattr(hook.subprocess, "run", lambda argv, **kw: done() if argv[0] == "mkvpropedit" else real(argv, **kw))


def fail_edit(env, monkeypatch, how):
    """The flag edit of the run leaves the flags on: mkvpropedit fails or changes nothing, see failing_mkvpropedit(), or
    the file has a second hard link."""
    if how == "hardlinked":
        os.link(env["path"], env["path"] + ".download")
    else:
        failing_mkvpropedit(monkeypatch, how)


def stop_first_edit(monkeypatch):
    """A stop refuses the first flag edit before mkvpropedit runs, see edit()."""
    real, calls = hook.no_stop, []
    monkeypatch.setattr(hook, "no_stop", lambda: calls.append(1) or (real() if len(calls) > 1 else (_ for _ in ()).throw(hook.Stopped("the run was stopped"))))


def test_a_deep_analysis_posts_the_flag_edit_a_read_only_file_refused(env, monkeypatch, settings):
    """The import makes no flag edit. The deep analysis cannot write the file. Its flag alert posts, and its subtitle
    alert claims no flag change."""
    unmatched_in_deep(env, monkeypatch, settings)
    monkeypatch.setattr(hook, "flag_edits", lambda ctx, d, unmatched: REAL_FLAG_EDITS(ctx, d, unmatched) if ctx.background else [])
    read_only(env["path"])
    hook.main([])
    first, (deep,) = two_lines(env)
    assert (first["outcome"], first["alert_kinds"]) == ("no_change", []), first
    assert deep["outcome"] == "read_only" and deep["alert_kinds"] == ["submatch", "edit"] and deep["alert_result"] == ["sent", "sent"], deep
    assert deep["alerts"][1] == ("edit: Couldn't turn the default flag off for the English subtitles (track 1). The file is read-only for AMG. "
                                 "The original file was not changed."), deep["alerts"]
    assert "Turned off" not in deep["alerts"][0], deep["alerts"]


@pytest.mark.parametrize("outcome, why", [("edit_failed", "The program that changes the tracks stopped with an error."),
                                         ("verify_failed", "The edit ran, but the tracks did not change.")])
def test_a_deep_analysis_posts_its_flag_edit_that_failed(env, monkeypatch, settings, outcome, why):
    """Owner 2026-12-19: the import makes no flag edit, and the flag edit of the deep analysis fails. Its flag alert
    posts, as an import's does."""
    unmatched_in_deep(env, monkeypatch, settings)
    monkeypatch.setattr(hook, "flag_edits", lambda ctx, d, unmatched: REAL_FLAG_EDITS(ctx, d, unmatched) if ctx.background else [])
    failing_mkvpropedit(monkeypatch, outcome)
    hook.main([])
    first, (deep,) = two_lines(env)
    assert (first["outcome"], first["alert_kinds"]) == ("no_change", []), first
    assert deep["outcome"] == outcome and deep["alert_kinds"] == ["submatch", "edit"] and deep["alert_result"] == ["sent", "sent"], deep
    assert deep["alerts"][1].startswith(f"edit: Couldn't turn the default flag off for the English subtitles (track 1). {why}"), deep["alerts"]
    assert "Turned off" not in deep["alerts"][0], deep["alerts"]   # the file still shows the flags on


@pytest.mark.parametrize("how", ["edit_failed", "verify_failed", "hardlinked"])
def test_a_wrong_subtitles_alert_claims_no_flag_the_file_still_shows_on(env, monkeypatch, settings, how):
    """Owner 2026-12-19: at SUBTITLES fix the import plans to turn off subtitles that do not match. The flag edit fails,
    or a hard link refuses it, so the alert claims no flag turned off. A hard-linked file posts no flag alert."""
    unmatched_in_deep(env, monkeypatch, settings, "fix")
    fail_edit(env, monkeypatch, how)
    hook.main([])
    rec = decided(env)
    assert rec["outcome"] == how and rec["alert_kinds"] == ["submatch"] + ["edit"] * (how != "hardlinked"), rec
    assert rec["alerts"][0] == ("submatch: The English subtitles (track 1) don't match what's said in the audio. They're still in the file, "
                                "because KEEP_ORIGINALS_DAYS is 0, and a removal needs a copy of the original."), rec["alerts"]


@pytest.mark.parametrize("level", ["check", "fix"])
@pytest.mark.parametrize("how", ["edit_failed", "verify_failed", "hardlinked"])
def test_a_language_alert_claims_no_flag_the_file_still_shows_on(env, monkeypatch, settings, level, how):
    """Owner 2026-12-19: the text of a forced subtitle reads as Romanian, so the plan turns its flags off. The flag edit
    fails, or a hard link refuses it, so the language alert claims no flag turned off, at SUBTITLES check and fix."""
    settings(subtitles=level)
    env["probe"] = copy.deepcopy(SHOWN_SUBS)
    monkeypatch.setattr(hook, "subtitle_read", lambda path, j, want: {"s1": ("rum", 1.0, "100% rum"), "s3": ("fre", 0.96, "96% fre")})
    fail_edit(env, monkeypatch, how)
    hook.main([])
    rec = decided(env)
    assert rec["outcome"] == how and rec["alert_kinds"] == ["sublang"] + ["edit"] * (how != "hardlinked"), rec
    assert rec["alerts"][0] == ("sublang: Subtitle track 1 is tagged English, but its text reads as Romanian. Nothing else confirms another "
                                "language, so the tag was kept."), rec["alerts"]


@pytest.mark.parametrize("kind", ["sublang", "submatch"])
def test_a_failed_flag_edit_that_still_turned_the_flags_off_says_so(env, monkeypatch, settings, kind):
    """mkvpropedit exits 2 after it wrote the flags, see test_a_failed_mkvpropedit_still_records_the_flags_it_left. The
    file shows them off, so the language alert and the wrong subtitles alert say they were turned off."""
    if kind == "sublang":
        env["probe"] = copy.deepcopy(SHOWN_SUBS)
        monkeypatch.setattr(hook, "subtitle_read", lambda path, j, want: {"s1": ("rum", 1.0, "100% rum"), "s3": ("fre", 0.96, "96% fre")})
    else:
        unmatched_in_deep(env, monkeypatch, settings, "fix")
    real = hook.subprocess.run
    monkeypatch.setattr(hook.subprocess, "run", lambda argv, **kw: (real(argv, **kw), type("R", (), {"returncode": 2, "stdout": "", "stderr": "bad"})())[1]
                        if argv[0] == "mkvpropedit" else real(argv, **kw))
    hook.main([])
    rec = decided(env)
    said = "Turned off its default and forced flags." if kind == "sublang" else "Turned off their default and forced flags."
    assert rec["outcome"] == "edit_failed" and rec["alert_kinds"][0] == kind and rec["alerts"][0].endswith(said), rec["alerts"]


def test_an_alert_counts_a_flag_turned_off_only_when_the_file_shows_it_off():
    """shown_off() after a failed flag edit: a track counts with neither flag on, by its selector. A dry run plans the
    flags, and an edit that landed turned them off, so every track counts there."""
    rec = {"outcome": "edit_failed", "before": [], "after": [{"sel": "a", "default": 0, "forced": 1}, {"sel": "b", "default": 0, "forced": 0},
                                                             {"sel": "c", "default": 1, "forced": 0}]}
    sels = {"s1": "a", "s2": "b", "s3": "c", "s4": "gone"}
    assert hook.shown_off(types.SimpleNamespace(apply=True, rec=rec), sels) == {"s2"}
    assert hook.shown_off(types.SimpleNamespace(apply=False, rec=rec), sels) == set(sels)
    assert hook.shown_off(types.SimpleNamespace(apply=True, rec=dict(rec, outcome="edited")), sels) == set(sels)
    assert hook.shown_off(types.SimpleNamespace(apply=True, rec=dict(rec, outcome="read_only", after=None, before=rec["after"])), sels) == {"s2"}


@pytest.mark.parametrize("how", ["mkvpropedit", "stopped"])
def test_a_deep_analysis_after_a_failed_import_edit_asks_for_it(env, monkeypatch, settings, how):
    """Owner 2026-12-19: the import's flag edit fails, or a stop refuses it before mkvpropedit runs. The deep analysis
    keeps the flags, so its saved result still asks for the edit, and a later --sub-check --apply takes the file."""
    one_alert_film(env, monkeypatch, settings, "left")
    env["probe"] = sub_probe(("eng", True, {}), audio=(("eng", True),))   # the subtitles play by default, so the import plans an edit
    failing_mkvpropedit(monkeypatch, "edit_failed") if how == "mkvpropedit" else stop_first_edit(monkeypatch)
    hook.main([])
    first, (deep,) = two_lines(env)
    assert first["outcome"] == "edit_failed" and (deep["outcome"], deep.get("flags_unmade")) == ("no_change", True), (first, deep)
    assert not hook.sub_cached(env["path"]) and not hook.sub_cached(env["path"], "deep")


def test_a_refused_edit_stays_unmade_until_an_edited_line_or_two_weeks(env):
    """edit() refused the flag edit before mkvpropedit ran, so the edit stays unmade, see checks.edit_unmade(). An
    edited line of the path drops the mark, and so does its age past KEEP_DECISIONS. A failed mkvpropedit keeps its own
    mark, see test_an_editing_line_with_no_edited_line_is_a_failed_edit_for_two_weeks."""
    path = env["path"]
    rec = hook.refusal({"path": path, "before": []}, "not edited: the run was stopped")
    assert (rec["outcome"], rec["after"]) == ("edit_failed", []) and hook.edit_unmade(path) and not hook.hook_edit_failed(path)
    hook.log(dict(source="hook", path=path, result="edited"))
    assert not hook.edit_unmade(path)
    hook.store.put(hook.EDIT_REFUSED, path, True, time.time() - hook.store.KEEP_DECISIONS - 60)
    hook.decision(dict(app="radarr", source="hook", path="/m/x.mkv", result="no change", outcome="no_change"), time.time())
    assert not hook.edit_unmade(path)


def test_a_flag_edit_that_fails_at_the_import_and_again_in_the_deep_analysis_posts_once(env, monkeypatch, settings):
    """The flag edit of the import fails. Its deep analysis plans to turn the same subtitles off, and that edit fails the
    same way on the same file. The flag alert posts once, from the import, as the deep analysis names no edit that the
    saved result asks for already."""
    unmatched_in_deep(env, monkeypatch, settings)
    failing_mkvpropedit(monkeypatch, "edit_failed")
    hook.main([])
    first, (deep,) = two_lines(env)
    assert (first["outcome"], deep["outcome"]) == ("edit_failed", "edit_failed"), (first, deep)
    assert dict(zip(first["alert_kinds"], first["alert_result"]))["edit"] == "sent", first
    assert "edit" not in deep["alert_kinds"], deep
    assert [t for t, _ in posted(env)].count("Track flag change failed") == 1, posted(env)


def heard_tag_film(env, monkeypatch, settings):
    """SUBTITLES deep. The main audio is untagged and heard as English, and the subtitles are off, so the import's only
    edits are the language tags of the audio. Radarr lists the file, for a --sub-check backfill."""
    one_alert_film(env, monkeypatch, settings, "left")
    env["probe"] = sub_probe(("eng", False, {}), audio=(("und", True),))
    real = hook.lid_run
    monkeypatch.setattr(hook, "lid_run", lambda path, index, j, expect, timeout, *a, **kw: real(path, index, j, expect, timeout, *a, **kw)
                        if kw.get("words") or (a[2:3] and a[2]) else {"lang": "eng", "prob": 0.95, "why": None, "cached": False, "took": 1.0})
    env["movies"]["movie"] = [dict(env["movies"]["movie/7"], id=7, movieFile={"id": 11, "path": env["path"]})]
    monkeypatch.setattr(hook.os, "nice", lambda n: None)


@pytest.mark.parametrize("how", ["read_only", "edit_failed"])
def test_a_deep_analysis_keeps_asking_for_the_language_tag_the_import_could_not_write(env, monkeypatch, settings, capsys, how):
    """Review 2026-12-19: the import cannot write the language tag it heard, as the file is read-only or the edit
    fails. The deep analysis hears no language, so it plans no edit. Its saved result still asks for the tag. So once the
    file takes edits, a --sub-check --apply writes it."""
    heard_tag_film(env, monkeypatch, settings)
    run = hook.subprocess.run
    read_only(env["path"]) if how == "read_only" else failing_mkvpropedit(monkeypatch, how)
    hook.main([])
    first, (deep,) = two_lines(env)
    assert first["outcome"] == how and {e[-1] for e in first["edits"]} == {"language", "language-ietf"}, first
    assert (deep["outcome"], deep.get("flags_kept")) == ("no_change", None), deep
    assert hook.sub_unmade(env["path"]) == first["edits"] and not hook.sub_cached(env["path"]) and not hook.sub_cached(env["path"], "deep")
    os.chmod(env["path"], 0o644)
    monkeypatch.setattr(hook.subprocess, "run", run)
    capsys.readouterr()
    hook.main(["--backfill", "radarr", "--sub-check", "--apply"])
    assert last_decided(env)["outcome"] == "edited" and len(env["mkvpropedit"]) == 1 and "language=en" in env["mkvpropedit"][0], env["mkvpropedit"]
    assert hook.sub_unmade(env["path"]) == [] and hook.sub_cached(env["path"])


def test_a_failed_language_tag_names_the_tag_it_could_not_write(env, monkeypatch, settings):
    """Owner 2026-12-19: the edit of the heard language tag fails, and mkvpropedit wrote nothing. The alert names the
    tag, then the cause, and says the original was not changed. No default flag was to change, so it names no default
    track."""
    heard_tag_film(env, monkeypatch, settings)
    failing_mkvpropedit(monkeypatch, "edit_failed")
    hook.main([])
    first, _ = two_lines(env)
    said = dict(zip(first["alert_kinds"], first["alerts"]))
    assert first["outcome"] == "edit_failed" and dict(zip(first["alert_kinds"], first["alert_result"]))["edit"] == "sent", first
    assert said["edit"] == ("edit: Couldn't tag the audio (track 1) as English. The program that changes the tracks stopped with an error. "
                            "The original file was not changed."), said
    assert edit_posts(env) == ["Track change failed"], posted(env)


def test_a_failed_edit_that_landed_asks_for_nothing(env, monkeypatch, settings):
    """Review 2026-12-19: mkvpropedit exits 2 after it wrote the language tags. The file shows them, so the import names
    no edit it did not make, and neither its result nor the deep analysis's asks for one."""
    heard_tag_film(env, monkeypatch, settings)
    real = hook.subprocess.run
    monkeypatch.setattr(hook.subprocess, "run", lambda argv, **kw: (real(argv, **kw), type("R", (), {"returncode": 2, "stdout": "", "stderr": "bad"})())[1]
                        if argv[0] == "mkvpropedit" else real(argv, **kw))
    hook.main([])
    first, (deep,) = two_lines(env)
    assert first["outcome"] == "edit_failed" and "edit" not in first["alert_kinds"] and hook.sub_unmade(env["path"]) == [], first


def mkvpropedit_writes(monkeypatch, first=False, code=2):
    """mkvpropedit writes the file, all of its edits or with first only the first, then exits with code."""
    real = hook.subprocess.run
    monkeypatch.setattr(hook.subprocess, "run", lambda argv, **kw: (real(argv[:6] if first else argv, **kw),
                        type("R", (), {"returncode": code, "stdout": "", "stderr": "bad"})())[1] if argv[0] == "mkvpropedit" else real(argv, **kw))


@pytest.mark.parametrize("wrote, analyzes", [("all", 1), ("first", 1), ("same stat", 1), ("none", 0)])
def test_a_failed_edit_that_wrote_the_file_asks_plex_to_analyze_it(env, monkeypatch, wrote, analyzes):
    """mkvpropedit makes all its edits, or only the first, then exits 2. The file has new flags, so Plex analyzes it.
    With same stat, the write leaves the stat as it was, as on a file system that keeps whole seconds, and the probe
    after the edit shows the edits made. A failed edit that wrote nothing asks for no analyze."""
    if wrote == "none":
        failing_mkvpropedit(monkeypatch, "edit_failed")
    else:
        mkvpropedit_writes(monkeypatch, first=wrote == "first")
    if wrote == "same stat":
        real = hook.subprocess.run
        def run(argv, **kw):
            st = os.stat(argv[1]) if argv[0] == "mkvpropedit" else None
            r = real(argv, **kw)
            if st:
                os.utime(argv[1], ns=(st.st_atime_ns, st.st_mtime_ns))
            return r
        monkeypatch.setattr(hook.subprocess, "run", run)
    name, pending = hook.queue_job(hook.Event.from_env("radarr").job()), []
    assert hook.claim(name)
    hook.run_job(name, pending, claimed=True)
    rec = [r for r in log_lines(env) if "schema" in r][-1]
    assert (rec["outcome"], len(rec["edits"]) > 1, rec.get("edit_wrote"), len(pending)) == ("edit_failed", True, analyzes == 1 or None, analyzes), rec


def shown_subs(env, monkeypatch):
    """The text of the forced English subtitles reads as Romanian and of track 3 as French: four edits, the flags of s1
    first, see test_a_read_only_file_claims_no_subtitle_turned_off."""
    env["probe"] = copy.deepcopy(SHOWN_SUBS)
    monkeypatch.setattr(hook, "subtitle_read", lambda path, j, want: {"s1": ("rum", 1.0, "100% rum"), "s3": ("fre", 0.96, "96% fre")})


@pytest.mark.parametrize("first", [False, True], ids=["all", "first"])
def test_a_failed_edit_names_only_the_edits_it_did_not_make(env, monkeypatch, first):
    """Review 2026-12-19: mkvpropedit exits 2 after it wrote all its edits, or only the first. The alert names only the
    edits the file does not show, and none when it shows them all. The language alert says the flags were turned off
    when they were. mkvpropedit wrote the file, so no alert says the original was not changed."""
    shown_subs(env, monkeypatch)
    mkvpropedit_writes(monkeypatch, first)
    hook.main([])
    rec = decided(env)
    said = dict(zip(rec["alert_kinds"], rec["alerts"]))
    assert rec["outcome"] == "edit_failed" and rec["unmade"] == rec["edits"][1:] * first, rec
    assert said["sublang"].endswith("Turned off its default and forced flags.") != first, said
    assert said.get("edit") == ("edit: Couldn't turn the forced flag off for the English forced subtitles (track 1). Couldn't change the "
                                "language of the subtitles (track 3) from English to French. The program that changes the tracks stopped "
                                "with an error." if first else None), said


def test_a_partial_edit_says_it_made_only_some_of_the_changes(env, monkeypatch):
    """Review 2026-12-19: mkvpropedit makes only the first edit and exits 0, so the second probe shows the rest undone.
    The alert names the rest and never says the tracks did not change. The result keeps the text of 2.27.0, and the
    finding says that some edits were made."""
    shown_subs(env, monkeypatch)
    mkvpropedit_writes(monkeypatch, first=True, code=0)
    hook.main([])
    rec = decided(env)
    assert (rec["outcome"], rec["result"], rec["unmade"], rec["edit_wrote"]) == \
        ("verify_failed", "VERIFY FAILED, flags did not change", rec["edits"][1:], True), rec
    assert next(f for f in rec["findings"] if f["kind"] == "edit")["some"], rec["findings"]
    assert rec["alerts"][-1] == ("edit: Couldn't turn the forced flag off for the English forced subtitles (track 1). Couldn't change the "
                                 "language of the subtitles (track 3) from English to French. The edit ran, but it made only some of the "
                                 "changes."), rec["alerts"]


def test_a_partial_verify_failure_that_2_27_0_posted_posts_no_second_time(env, monkeypatch):
    """Re-review 2026-12-19: 2.27.0 posted a partial verify failure under the reason of "VERIFY FAILED, flags did not
    change". The same file runs again, with the same partial edit, and its alert posts no second time."""
    import hashlib
    shown_subs(env, monkeypatch)
    mkvpropedit_writes(monkeypatch, first=True, code=0)
    hook.main([])
    rec = decided(env)
    old = hashlib.sha1(json.dumps({"error": "VERIFY FAILED, flags did not change"}, sort_keys=True).encode()).hexdigest()
    hook.store.put("alert", hashlib.sha1(f"edit|{env['path']}|{rec['size']}".encode()).hexdigest(), old)   # the marker of 2.27.0
    env["http"].clear()
    env["probe"] = copy.deepcopy(SHOWN_SUBS)   # the file as it was, so the rerun makes the same partial edit
    hook.main([])
    again = [r for r in log_lines(env) if "schema" in r][-1]
    assert (again["outcome"], dict(zip(again["alert_kinds"], again["alert_result"]))["edit"]) == ("verify_failed", "already sent"), again
    assert edit_posts(env) == [], posted(env)


@pytest.mark.parametrize("code, outcome", [(0, "edited"), (2, "edit_failed")])
def test_a_deep_analysis_that_makes_the_import_s_edit_asks_for_it_no_more(env, monkeypatch, settings, code, outcome):
    """Review 2026-12-19: the import's flag edit fails with no write. The deep analysis plans the same edit, and its
    mkvpropedit makes it, then exits with code. Its result asks for no edit, and it posts no edit alert."""
    unmatched_in_deep(env, monkeypatch, settings, "fix")
    settings(subtitles="deep")
    real, runs = hook.subprocess.run, []
    def run(argv, **kw):
        if argv[0] != "mkvpropedit":
            return real(argv, **kw)
        runs.append(1)
        if len(runs) > 1:
            real(argv, **kw)
        return type("R", (), {"returncode": 2 if len(runs) == 1 else code, "stdout": "", "stderr": "bad"})()
    monkeypatch.setattr(hook.subprocess, "run", run)
    hook.main([])
    first, (deep,) = two_lines(env)
    assert (first["outcome"], deep["outcome"], deep["edits"]) == ("edit_failed", outcome, first["edits"]), (first, deep)
    assert "flags_unmade" not in deep and "edit" not in deep["alert_kinds"] and hook.sub_unmade(env["path"]) == [], deep


def test_a_failed_edit_that_2_27_0_posted_posts_no_second_time(env, monkeypatch):
    """Review 2026-12-19: the reason of a failed edit's marker holds the error alone, as in 2.27.0. So the alert of an
    edit that failed before the upgrade posts no second time. The reason of a read-only file adds its edits."""
    failing_mkvpropedit(monkeypatch, "edit_failed")
    hook.main([])
    rec = decided(env)
    f = next(x for x in rec["findings"] if x["kind"] == "edit")
    assert hook.reason(f, rec) == json.dumps({"error": f["error"]}, sort_keys=True), hook.reason(f, rec)   # the reason of 2.27.0
    read_only = dict(f, error="read-only, not edited")
    assert json.loads(hook.reason(read_only, rec)) == {"error": "read-only, not edited", "planned": f["planned"]}
    hook.main([])
    again = [r for r in log_lines(env) if "schema" in r][-1]
    assert dict(zip(again["alert_kinds"], again["alert_result"]))["edit"] == "already sent", again
    assert edit_posts(env) == ["Track flag change failed"], posted(env)


def commentary_film(env, monkeypatch, settings, deep_only=False):
    """The English subtitles play by default and do not match, and the second audio track is a commentary with no
    commentary flag. The import plans both flags. With deep_only, the import plans only the commentary flag, and only
    the deep analysis finds that the subtitles do not match."""
    unmatched_in_deep(env, monkeypatch, settings)
    if deep_only:
        monkeypatch.setattr(hook, "flag_edits", lambda ctx, d, unmatched: REAL_FLAG_EDITS(ctx, d, unmatched) if ctx.background else
                            [e for e in d["edits"] if e[-1] == "flag-commentary"])
    else:
        monkeypatch.setattr(hook, "sub_verdicts", lambda path, j, items, starts=None, line=True, deep=False, streams=None: {
            k: dict(IN_TIME, verdict="mismatch", why="the heard words match the cues at 10%, 12% at best", audio=0, starts=[]) for k in items if k == "s1"})
    env["probe"] = sub_probe(("eng", True, {}), audio=(("eng", True), ("eng", False)))
    env["probe"]["tracks"][2]["properties"]["track_name"] = "Director's Commentary"


def edit_posts(env):
    return [t for t, _ in posted(env) if t.startswith("Track")]


def test_a_read_only_file_posts_its_edits_once_over_imports_deep_analyses_and_checks(env, monkeypatch, settings):
    """Review 2026-12-19: the import of a read-only file plans two flags, and its deep analysis plans one of them. The
    deep analysis posts no flag alert, so the import's alert keeps its reason. A second import and a --check --apply of
    the file, still read-only, post it no second time."""
    commentary_film(env, monkeypatch, settings)
    read_only(env["path"])
    hook.main([])
    hook.main([])
    hook.main(["--check", env["path"], "--apply"])
    runs = [r for r in log_lines(env) if "schema" in r]
    first, deep = runs[0], runs[1]
    assert (first["outcome"], len(first["edits"]), deep["outcome"], deep["edits"]) == ("read_only", 2, "read_only", first["edits"][:1]), runs
    assert [(r["source"], dict(zip(r["alert_kinds"], r["alert_result"])).get("edit")) for r in runs] == [
        ("hook", "sent"), ("deep_analysis", None), ("hook", "already sent"), ("deep_analysis", None), ("check", "already sent"), ("check", None)]
    assert edit_posts(env) == ["Track flag change failed"], posted(env)


def test_a_deep_analysis_names_only_the_new_edits_a_read_only_file_refused(env, monkeypatch, settings):
    """The import refuses the commentary flag, and only the deep analysis finds that the subtitles do not match. Its flag
    alert names only their flag, under a marker of its own. So the next import and its deep analysis post neither."""
    commentary_film(env, monkeypatch, settings, deep_only=True)
    read_only(env["path"])
    hook.main([])
    hook.main([])
    first, deep, again, deep_again = [r for r in log_lines(env) if "schema" in r]
    assert [e[-1] for e in first["edits"]] == ["flag-commentary"] and deep["edits"] == [[deep["edits"][0][0], 0, 1]], (first, deep)
    edit = next(f for f in deep["findings"] if f["kind"] == "edit")
    assert (edit["planned"], edit["mark"]) == (deep["edits"], "edit_new"), edit
    assert deep["alerts"][-1] == ("edit: Couldn't turn the default flag off for the English subtitles (track 1). The file is read-only for "
                                  "AMG. The original file was not changed."), deep["alerts"]
    assert [dict(zip(r["alert_kinds"], r["alert_result"])).get("edit") for r in (first, deep, again, deep_again)] == \
        ["sent", "sent", "already sent", "already sent"]
    assert len(edit_posts(env)) == 2 and sorted(hook.sub_unmade(env["path"])) == sorted(first["edits"] + deep["edits"])


def test_a_hardlinked_file_is_neither_remuxed_nor_edited(env, monkeypatch):
    calls = header_issue(env, monkeypatch)
    os.link(env["path"], env["path"] + ".download")
    hook.main([])
    rec = decided(env)
    assert calls["repairs"] == [(True, decided(env)["edits"])] and env["mkvpropedit"] == [], calls
    assert (rec["outcome"], rec["reasons"][0]) == ("hardlinked", "header_repair_skipped"), rec


def test_a_dry_run_plans_the_remux_and_records_the_edits(env, monkeypatch):
    calls = header_issue(env, monkeypatch)
    rec = hook.process(hook.Ctx("radarr", env["path"], "Film A (1979)", "English", 120, mode="backfill", apply=False, post=False))
    assert calls["repairs"] == [(False, [])] and env["mkvpropedit"] == [], calls
    assert (rec["outcome"], rec["reasons"][0]) == ("dry_run", "would_repair_header") and rec["edits"], rec


LAVF = {"container": {"type": "Matroska", "properties": {"duration": 7200 * 10**9, "writing_application": "Lavf61.7.100"}},
        "tracks": [mk("video", "und", 1, True), mk("audio", "por", 2, True, audio_channels=2),
                   mk("subtitles", "eng", 3, False, codec_id="S_TEXT/UTF8"), mk("subtitles", "eng", 4, False, codec_id="S_TEXT/UTF8")]}
for _i, _t in enumerate(LAVF["tracks"]):
    _t["id"] = _i


def test_the_replan_after_a_remux_makes_what_it_still_asks(env, monkeypatch):
    """A Lavf file has no statistics tags, so both English subtitles read as full, and the first turns on. mkvmerge's
    tags then show it sparse, a forced track, so the plan of the new file turns the second one on instead. mkvpropedit
    turns the first off again and the second on in the same run, and the record counts both. The record names the
    change from the original, and the final flags are those of 2.18.3."""
    env["movies"]["movie/7"]["originalLanguage"] = {"name": "Portuguese"}
    env["probe"] = copy.deepcopy(LAVF)
    first = D.decide(env["probe"], "Portuguese")["edits"]
    after = hook.planned_state(env["probe"], first)[0]
    after["container"]["properties"]["writing_application"] = "mkvmerge v102.0"
    for t, n in zip(after["tracks"][2:], ("50", "1500")):   # 0.4 and 12.5 events a minute
        t["properties"]["tag_number_of_frames"] = n
    calls = header_issue(env, monkeypatch, after=after)
    hook.main([])
    rec = decided(env)
    assert first == [["track:=3", 1, 0]] and calls["repairs"] == [(True, first)], calls
    assert env["mkvpropedit"] == [["--edit", "track:=3", "--set", "flag-default=0", "--edit", "track:=4", "--set", "flag-default=1"]]
    assert (rec["outcome"], rec["replan_edits"], rec["edits"]) == ("edited", 2, [["track:=4", 1, 0]]), rec   # the change from the original
    assert [t["default"] for t in rec["before"]] == [True, False, False] and rec["undo"][2:] == ["--edit", "track:=4", "--set", "flag-default=0"], rec
    remuxed = [r for r in log_lines(env) if r.get("outcome") == "header_repaired"][0]   # its line names the undo of the edit it carried
    assert remuxed["undo"][2:] == ["--edit", "track:=3", "--set", "flag-default=0"], remuxed
    final = {t["properties"]["uid"]: t["properties"]["default_track"] for t in env["files"][env["path"]]["tracks"]}
    assert (final[3], final[4]) == (False, True) and rec["tracks"][-1]["role"] == "full", rec["tracks"]


def subtitle_run(env, monkeypatch, subs, cues, result=("subtitles_remuxed", "subtitles remuxed"), **hp):
    """An import of an English film with the subtitles subs, whose words the check hears as cues {place: cues}, and a
    header as header_issue() makes it with hp. resub() records (its fixes, drop, edits, the issue of its hp), and one
    that works writes the new file. Returns (the header calls, the resub calls, the decision line)."""
    english_film(env, *subs)
    hearing(env, monkeypatch, cues)
    calls, got = header_issue(env, monkeypatch, **hp), []

    def resub(path, j, st, apply, fixes, drop=(), ends=None, edits=(), hp=None, **k):
        got.append((sorted(fixes), list(drop), [list(e) for e in edits], hp and hp["issue"]))
        if result[0] == "subtitles_remuxed":
            env["files"][path] = new = hook.planned_state(j, edits)[0]
            new["tracks"] = [t for t in new["tracks"] if t["id"] not in drop]
            new["container"] = dict(new["container"], properties=dict(new["container"]["properties"]))
            new["container"]["properties"]["duration"] += 5 * 10**9   # a header repair takes the new duration, a subtitle remux alone keeps it
            calls["done"] = True
        return (*result, {"warnings": None})
    monkeypatch.setattr(hook, "resub", resub)
    hook.main([])
    return calls, got, decided(env)


def test_a_retime_and_the_flag_edits_take_one_subtitle_remux_with_the_header(env, monkeypatch):
    """A subtitle fix plans the subtitle remux. It repairs the layout issue and carries the flag edit in the same
    remux, so no header repair and no mkvpropedit run, and the app gets one rescan."""
    calls, got, rec = subtitle_run(env, monkeypatch, [("eng", True, {})], {"s1": talk.cues(talk.RIGHT, offset=1.2)})
    assert rec["file_duration"] == round(talk.DURATION) + 5   # the header repair wrote the duration of the streams
    assert got == [([2], [], rec["edits"], [LAYOUT])] and rec["edits"] and calls["repairs"] == [] and env["mkvpropedit"] == [], (got, calls)
    assert rec["reasons"][:2] == ["subtitle_retimed", "header_repaired"] and rec["outcome"] == "edited", rec
    assert rec["header_repair"]["rescan"] == rec["subremux"]["rescan"] == "sent" and len(rescans(env)) == 1


def test_a_retime_with_a_header_left_as_it_is_keeps_the_carried_edit(env, monkeypatch):
    """The video check blocks the header repair, so the subtitle remux carries the flag edit and leaves the header. The
    run reads the header of the new file again, and the replan still sees the carried edit by its selector."""
    calls, got, rec = subtitle_run(env, monkeypatch, [("eng", True, {})], {"s1": talk.cues(talk.RIGHT, offset=1.2)}, repairable=False)
    assert got == [([2], [], rec["edits"], None)] and rec["edits"] and env["mkvpropedit"] == [], (got, calls)
    assert rec["outcome"] == "edited" and rec["replan_edits"] == 0 and rec["undo"][2:4] == ["--edit", rec["edits"][0][0]], rec


def test_the_remux_carries_no_edit_of_a_track_it_removes(env, monkeypatch, settings):
    """The decision counts the track that does not match as unmatched, so it loses its flags. The remux takes it out,
    so its edit stays out of the remux, and the plan of the new file asks for nothing more."""
    settings(keep_days=7)
    calls, got, rec = subtitle_run(env, monkeypatch, [("eng", True, {}), ("eng", True, {"track_name": "SDH"})],
                                   {"s1": talk.cues(talk.RIGHT), "s2": talk.cues(talk.OTHER)}, issue=[])
    ((fixes, drop, edits, hp),) = got
    assert (drop, edits, hp, env["mkvpropedit"]) == ([3], [["track:=10", 0, 1]], None, []), got
    assert rec["file_duration"] == round(talk.DURATION), rec["file_duration"]
    assert rec["subremux"]["removed"] == ["s2"] and rec["replan_edits"] == 0 and rec["outcome"] == "edited", rec


def test_a_folded_header_repair_that_fails_posts_one_alert_and_edits(env, monkeypatch):
    """The subtitle remux failed, so the original stays, and mkvpropedit makes the edit. The subtitle alert names the
    failure, and no header alert repeats it. The layout the edit leaves broken still gets its repair."""
    monkeypatch.setattr(hook, "layout_of", lambda path: TRACKS_LATE)
    calls, got, rec = subtitle_run(env, monkeypatch, [("eng", True, {})], {"s1": talk.cues(talk.RIGHT, offset=1.2)},
                                   result=("subtitle_remux_failed", "subtitle remux failed: the proof refused it"))
    assert len(got) == 1 and calls["repairs"] == [(True, [])] and len(env["mkvpropedit"]) == 1 and rec["outcome"] == "edited", (got, calls)
    assert rec["header_repair"]["code"] == "header_repaired" and "header" not in [f["kind"] for f in rec["findings"]], rec["findings"]
    assert "evidence" in rec and rec["size"] == os.path.getsize(env["path"]), sorted(rec)   # the run probed the repaired file


def test_a_folded_header_repair_that_fails_posts_no_header_alert(env, monkeypatch):
    calls, got, rec = subtitle_run(env, monkeypatch, [("eng", True, {})], {"s1": talk.cues(talk.RIGHT, offset=1.2)},
                                   result=("subtitle_remux_failed", "subtitle remux failed: the proof refused it"))
    assert (rec["header_repair"]["code"], rec["header_repair"]["remux"], calls["repairs"]) == ("header_repair_failed", "subtitles", []), rec
    assert "header" not in [f["kind"] for f in rec["findings"]] and len(env["mkvpropedit"]) == 1, rec["findings"]


def test_a_failed_remux_keeps_the_flags_of_a_garbled_track_it_was_to_take_out(env, monkeypatch, settings, tmp_path, garbled_av):
    """The remux would take out the garbled Polish track, so the plan gave it no flag. It failed, so the track stays,
    and the fallback edit plans its flags as 2.18.3 did: a Polish film keeps its Polish subtitles on."""
    env["movies"]["movie/7"]["originalLanguage"] = {"name": "Polish"}
    garbled_run(env, monkeypatch, settings, tmp_path, garbled_av, [(10 + 3.0 * i, 12.5 + 3.0 * i, t) for i, t in enumerate(SHAPES["pol_lost"][0]())],
                "cp1250", "pol", film_lang="pol")
    monkeypatch.setattr(hook, "sub_verdicts", lambda *a, **k: {})
    real, seen, decide = os.replace, [], D.decide
    monkeypatch.setattr(os, "replace", lambda a, b, **kw: (_ for _ in ()).throw(OSError(5, "Input/output error"))
                        if str(a).endswith(".repack-tmp") and str(b) == env["path"] else real(a, b, **kw))
    monkeypatch.setattr(D, "decide", lambda *a, **k: seen.append(set(a[7]) if len(a) > 7 else set()) or decide(*a, **k))
    with pytest.raises(SystemExit):
        hook.main(["--sub-time", env["path"], "--apply"])
    rec = last_decided(env)
    assert {"s1"} in seen, seen   # the plan of the remux gave the track it takes out no flag
    assert rec["subremux"]["codes"] == ["subtitle_remux_failed"] and rec["garbled"]["s1"]["repair"] is False, rec["subremux"]
    assert not rec.get("edits") and hook.mkvmerge(env["path"])["tracks"][2]["properties"]["default_track"], rec.get("edits")


def test_edit_blocked_bytes_stop_the_subtitle_remux_too(env, monkeypatch):
    """The subtitle remux would drop another Matroska file past the Segment end, which the header check finds. The
    run writes nothing."""
    calls, got, rec = subtitle_run(env, monkeypatch, [("eng", True, {})], {"s1": talk.cues(talk.RIGHT, offset=1.2)},
                                   **dict(PADDED, edit_blocked=[JOINED]))
    assert got == [] and calls["repairs"] == [] and env["mkvpropedit"] == [] and rec["outcome"] == "edit_failed", rec
    assert rec["subremux"]["result"] == f"subtitle remux skipped, {JOINED}" and rec["subremux"]["codes"] == ["subtitle_remux_skipped"]


def test_a_remux_waits_for_the_exclusive_lock_with_no_flag_edit(env, monkeypatch):
    """The remux of a job process runs under the exclusive lock, also when the run has no flag edit."""
    calls, state = header_issue(env, monkeypatch), []
    env["probe"] = {"container": {"properties": {"duration": 7200 * 10**9}},   # English plays first, so no flag edit
                    "tracks": [mk("video", "und", 1, True), mk("audio", "eng", 2, True, audio_channels=6), mk("subtitles", "eng", 3, False)]}
    real = hook.repack
    monkeypatch.setattr(hook, "repack", lambda path, j, st, *a, **k: state.append(fcntl_state(path)) or real(path, j, st, *a, **k))
    hook.run_job(enqueue(env, 0, env["path"]), [], shared=True)
    assert state == ["exclusive"] and calls["repairs"] == [(True, [])] and "edits" not in decided(env), state


def fcntl_state(path):
    """Whether this process holds the file lock of the state folder exclusive, as a second exclusive try shows."""
    with open(os.path.join(hook.CFG.state_dir, "lock"), "w") as f:
        try:
            REAL_FLOCK(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return "exclusive"
        REAL_FLOCK(f, fcntl.LOCK_UN)
        return "shared"


def test_a_second_run_over_an_edited_file_posts_no_problem_twice(env, monkeypatch):
    """The marker of an alert keys on the size of the file at the post, after the edit grew it. A rerun finds the same
    problem at the same size and posts nothing."""
    monkeypatch.setattr(hook, "check_audio", lambda path, j, edits, runtime=0: (None, ["the audio is silent from 0:10 to 0:50"], []))
    real = hook.subprocess.run

    def run(argv, **kw):   # mkvpropedit writes the grown Tracks at the end
        out = real(argv, **kw)
        if argv[0] == "mkvpropedit":
            with open(argv[1], "ab") as f:
                f.write(b"t" * 100)
        return out
    monkeypatch.setattr(hook.subprocess, "run", run)
    posts = lambda: [b for m, u, b in env["http"] if m == "POST" and "discord" in u]
    hook.main([])
    assert len(env["mkvpropedit"]) == 1 and len(posts()) == 1
    hook.main([])
    assert len(env["mkvpropedit"]) == 1 and len(posts()) == 1, posts()


def test_no_rescan_without_a_remux(env, monkeypatch):
    hook.main([])
    assert len(env["mkvpropedit"]) == 1 and rescans(env) == [] and "replan_edits" not in decided(env)


# The tests below run the real tools on made-up files, see the layouts fixture.


def runs(monkeypatch):
    """The argv of each subprocess.run() call from now on."""
    seen, real = [], hook.subprocess.run
    monkeypatch.setattr(hook.subprocess, "run", lambda argv, *a, **k: seen.append(list(argv)) or real(argv, *a, **k))
    return seen


def writes(seen):
    """(mkvpropedit runs on the file, mkvmerge runs that write a file)."""
    return len([a for a in seen if a[0] == "mkvpropedit"]), len([a for a in seen if "mkvmerge" in a and "-o" in a])


def no_damage(monkeypatch):
    """The video check of a 30-second file runs no window, so it would block a repair. It finds no damage here."""
    monkeypatch.setattr(hook, "video_check", lambda path, again=False, j=None, hp=None: (
        None, [], {"header": dict(hp, repairable=True, blocked=[], windows_clean=True) if hp and hp["issue"] else hp}))


def made(layouts, tmp_path, name, tail=b""):
    """A copy of the layouts file name with tail after it, with its probe."""
    path = tmp_path / "Movie (2000)" / f"{name}.mkv"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(layouts[name].read_bytes() + tail)
    return str(path), hook.mkvmerge(str(path))


def no_room(src, dst):
    """src, ffmpeg's file, with the Void after its first SeekHead turned into a second SeekHead that holds it. That one
    lists the first Cluster, as RFC 9559 wants a Seek in each SeekHead and only Clusters in a second one. A grown
    SeekHead then has no room in front, so mkvpropedit moves Tracks past the Clusters and chains a second SeekHead."""
    b = bytearray(src.read_bytes())
    ds = D.segment_start(bytes(b[:64]))[0]
    sh = D.element(bytes(b), ds)
    v = D.element(bytes(b), sh[1] + sh[2])
    assert sh[0] == D.SEEKHEAD and v[0] == D.VOID, (sh, v)
    at, n = sh[1] + sh[2], v[1] + v[2] - sh[1] - sh[2]
    seek = bytes.fromhex("4dbb8e53ab841f43b67553ac84") + (bytes(b).find(D.CLUSTER.to_bytes(4, "big"), ds) - ds).to_bytes(4, "big")
    b[at:at + n] = D.SEEKHEAD.to_bytes(4, "big") + bytes([0x80 | n - 5]) + seek + bytes([D.VOID, 0x80 | n - 7 - len(seek)]) + bytes(n - 7 - len(seek))
    dst.write_bytes(b)
    return str(dst)


def edit_of(j, n=3, flag=1):
    """An edit of the forced flag of track n of j."""
    return [[f"track:={j['tracks'][n - 1]['properties']['uid']}", flag, 0, D.FORCED_FLAG]]


def test_a_flag_edit_of_a_file_with_room_runs_mkvpropedit_alone(layouts, tmp_path, settings, monkeypatch):
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    path, j = made(layouts, tmp_path, "src")
    seen = runs(monkeypatch)
    rec = hook.edit({"path": path}, j, edit_of(j), True)
    assert (rec["outcome"], writes(seen)) == ("edited", (1, 0)) and "header_repair" not in rec and "layout" not in rec, rec


def test_an_edit_that_breaks_the_layout_is_repaired_in_the_same_run(layouts, tmp_path, settings, monkeypatch):
    """mkvpropedit moves Tracks past the Clusters of a file with no room behind its front SeekHead. The header repair
    runs at once, after the signal block of mkvpropedit ended, and keeps the edit."""
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    (tmp_path / "Movie (2000)").mkdir()
    path = no_room(layouts["ffmpeg"], tmp_path / "Movie (2000)" / "chain.mkv")
    j = hook.mkvmerge(path)
    edits = edit_of(j, 5)   # the Spanish track, so the safety rule of the mute passes
    assert hook.layout_of(path) is None and hook.header_of(path, j)["issue"] == []
    no_damage(monkeypatch)
    real, blocked = hook.repack, []
    monkeypatch.setattr(hook, "repack", lambda *a, **k: blocked.append(signal.SIGTERM in signal.pthread_sigmask(signal.SIG_BLOCK, [])) or real(*a, **k))
    hook.mute_mark(path, hook.file_key(os.stat(path)))   # a burn-in job turned the subtitles off, and the repair keeps its mark
    hook.damage_mark(path, {"fault": "parts of the file cannot be read"}, hook.file_key(os.stat(path)))   # the repair keeps the video, and so the damage mark
    seen = runs(monkeypatch)
    rec = hook.edit({"path": path}, j, edits, True)
    assert (rec["outcome"], rec["header_repair"]["code"], writes(seen), blocked) == ("edited", "header_repaired", (1, 1), [False]), rec
    assert rec["header_repair"]["issue"] == [LAYOUT, hook.RFC_ISSUE + "Segment: 3 SeekHead elements, where RFC 9559 allows 2"] and "layout" not in rec
    assert hook.layout_of(path) is None and D.unapplied(hook.mkvmerge(path), edits) == [] and hook.muted(path) and hook.header_of(path)["rfc"] == {}
    assert [r.get("outcome", r["result"]) for r in log_lines(None)] == ["editing", "header_repaired"] and hook.damaged(path)


def test_a_layout_the_edit_broke_after_a_failed_repair_waits(layouts, tmp_path, settings, monkeypatch):
    """A header repair that failed earlier in the run blocks a second one. The next header check repairs the layout."""
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    (tmp_path / "Movie (2000)").mkdir()
    path = no_room(layouts["ffmpeg"], tmp_path / "Movie (2000)" / "chain.mkv")
    j = hook.mkvmerge(path)
    seen = runs(monkeypatch)
    rec = hook.edit({"path": path}, j, edit_of(j), True, hp={"issue": [], "tried": "header repair failed: x"})
    assert (rec["outcome"], writes(seen)) == ("edited", (1, 0)) and "header_repair" not in rec and hook.layout_of(path) == TRACKS_LATE, rec


def test_a_layout_repair_leaves_a_subtitle_past_the_end_to_the_header_check(env, monkeypatch):
    """The trim of a subtitle past the end needs the runtime of the item, which only the header check reads."""
    monkeypatch.setattr(hook, "layout_of", lambda path: "Tracks sits after the first Cluster")
    monkeypatch.setattr(hook, "header_of", lambda path, j=None: dict(HEADER_HP, issue=[LAYOUT], trim=[3], remove=[]))
    monkeypatch.setattr(hook, "repack", lambda *a, **k: pytest.fail("no repair"))
    j = env["probe"]
    rec = hook.edit({"path": env["path"]}, j, [[D.classify(j)[0]["sel"], 0, 1]], True, hp={"issue": []})
    assert rec["outcome"] == "edited" and rec["header_repair"]["code"] == "header_not_repaired", rec
    assert rec["header_repair"]["result"] == f"not repaired: a subtitle runs past the end, so the next header check repairs it. The issue: {LAYOUT}"


@pytest.mark.parametrize("name", ["ffmpeg", "src"])
def test_a_flag_edit_of_a_file_with_bytes_past_the_segment_end_is_one_remux(layouts, tmp_path, settings, monkeypatch, name):
    """mkvpropedit would put the 700 zero bytes inside the Segment of ffmpeg's file, which has no Void after Tracks.
    mkvmerge's file has one, and mkvpropedit can still grow Tracks into a Void elsewhere. Both take the edit in one
    header repair, which drops the bytes."""
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    path, j = made(layouts, tmp_path, name, bytes(700))
    no_damage(monkeypatch)
    seen = runs(monkeypatch)
    rec = hook.edit({"path": path}, j, edit_of(j), True)
    assert (rec["outcome"], rec["header_repair"]["code"], writes(seen)) == ("edited", "tail_removed", (0, 1)), rec
    hp = hook.header_of(path)
    assert (hp["issue"], hp["edit_tail"], hp["enclosed"], hook.segment_short(path)) == ([], 0, None, 0), hp
    assert D.unapplied(hook.mkvmerge(path), edit_of(j)) == [] and hook.layout_of(path) is None


def test_zeros_an_older_edit_enclosed_take_the_repair_with_the_edit(layouts, tmp_path, settings, monkeypatch):
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    path, j = made(layouts, tmp_path, "ffmpeg", bytes(700))
    subprocess.run(["mkvpropedit", "-q", path, *hook.propedit_args(edit_of(j, 4), 1)], check=True)
    j = hook.mkvmerge(path)
    assert hook.header_of(path, j)["enclosed"] == os.path.getsize(layouts["ffmpeg"])
    no_damage(monkeypatch)
    seen, walked = runs(monkeypatch), hook.matroska.frames(path)
    rec = hook.edit({"path": path}, j, edit_of(j), True)
    assert (rec["outcome"], rec["header_repair"]["code"], writes(seen)) == ("edited", "header_repaired", (0, 1)), rec
    assert walked["error"] is None and hook.matroska.frames(path) == hook.matroska.walk(path)   # the remux carries no walk
    hp = hook.header_of(path)
    assert (hp["issue"], hp["enclosed"]) == ([], None) and D.unapplied(hook.mkvmerge(path), edit_of(j) + edit_of(j, 4)) == []


def test_enclosed_zeros_with_damage_keep_the_flags(layouts, tmp_path, settings, monkeypatch):
    """Enclosed zeros are a header issue, so the video check looks for real damage first. Damage blocks the remux,
    and mkvpropedit would enclose more, so the run writes nothing."""
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    path, j = made(layouts, tmp_path, "ffmpeg", bytes(700))
    subprocess.run(["mkvpropedit", "-q", path, *hook.propedit_args(edit_of(j, 4), 1)], check=True)
    j, before = hook.mkvmerge(path), open(path, "rb").read()
    monkeypatch.setattr(hook, "video_check", lambda path, again=False, j=None, hp=None: (
        None, ["a blank gap"], {"header": dict(hp, repairable=False, blocked=["a blank gap"])}))
    seen = runs(monkeypatch)
    rec = hook.edit({"path": path}, j, edit_of(j), True)
    assert (rec["outcome"], writes(seen), open(path, "rb").read() == before) == ("edit_failed", (0, 0), True), rec
    assert rec["result"] == "not edited, as a flag edit would put a run of zero bytes inside the Matroska Segment: a blank gap"


def test_another_file_past_the_segment_end_keeps_the_flags(layouts, tmp_path, settings, monkeypatch):
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    path, j = made(layouts, tmp_path, "ffmpeg", layouts["src"].read_bytes()[:700])
    before = open(path, "rb").read()
    seen = runs(monkeypatch)
    rec = hook.edit({"path": path}, j, edit_of(j), True)
    assert (rec["outcome"], writes(seen)) == ("edit_failed", (0, 0)) and open(path, "rb").read() == before, rec
    assert rec["result"].endswith(JOINED), rec["result"]


@pytest.mark.parametrize("stage", [False, True])
def test_header_repair_off_edits_as_before(layouts, tmp_path, settings, monkeypatch, stage):
    """HEADER_REPAIR=false turns both guards off, also for a header stage the write stage hands on."""
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path), header_repair=False)
    path, j = made(layouts, tmp_path, "ffmpeg", bytes(700))
    seen = runs(monkeypatch)
    rec = hook.edit({"path": path}, j, edit_of(j), True, hp=hook.header_of(path, j) if stage else None)
    assert (rec["outcome"], writes(seen)) == ("edited", (1, 0)) and "header_repair" not in rec, rec



# The run after a repair inside edit(), and the guards that keep the write stage as safe as 2.18.3.


@pytest.mark.parametrize("fix", ["tail", "layout"])
def test_the_content_checks_run_after_a_repair_inside_the_flag_edit(env, monkeypatch, fix):
    """Fix 2 takes the edits of a file with a tail in one remux, and fix 1 repairs the layout that mkvpropedit broke.
    Either replaces the file. The run then probes the new file, so the metadata checks read it, and the decision line
    holds its size."""
    if fix == "tail":
        calls = header_issue(env, monkeypatch, **PADDED, result=("tail_removed", "tail removed"))
    else:   # the header check finds no issue, and the edit breaks the layout
        calls, fake = header_issue(env, monkeypatch), hook.header_of
        monkeypatch.setattr(hook, "header_of", lambda path, j=None: fake(path, j) if env["mkvpropedit"] else dict(fake(path, j), issue=[]))
        monkeypatch.setattr(hook, "layout_of", lambda path: None if calls["done"] else TRACKS_LATE)
    hook.mute_mark(env["path"], hook.file_key(os.stat(env["path"])))   # a burn-in job turned the subtitles off before, and the new file keeps its mark
    hook.main([])
    rec = decided(env)
    assert len(calls["repairs"]) == 1 and rec["outcome"] == "edited" and rec["header_repair"]["rescan"] == "sent", rec
    assert "evidence" in rec and rec["size"] == os.path.getsize(env["path"]) and hook.muted(env["path"]), sorted(rec)


def test_a_replan_that_takes_back_every_carried_edit_records_no_change(env, monkeypatch):
    """The Lavf file plans the first English track on. mkvmerge's tags show it forced and the second one full, which is
    already on, so mkvpropedit takes the carried edit back. The file holds the flags of the original, and the record
    says no change, as 2.18.3 did after its remux."""
    env["movies"]["movie/7"]["originalLanguage"] = {"name": "Portuguese"}
    env["probe"] = copy.deepcopy(LAVF)
    env["probe"]["tracks"][3]["properties"]["default_track"] = True
    first = D.decide(env["probe"], "Portuguese")["edits"]
    after = hook.planned_state(env["probe"], first)[0]
    after["container"]["properties"]["writing_application"] = "mkvmerge v102.0"
    for t, n in zip(after["tracks"][2:], ("50", "1500")):
        t["properties"]["tag_number_of_frames"] = n
    header_issue(env, monkeypatch, after=after)
    hook.main([])
    rec = decided(env)
    assert first == [["track:=3", 1, 0], ["track:=4", 0, 1]] and len(env["mkvpropedit"]) == 1, env["mkvpropedit"]
    assert (rec["outcome"], rec["result"], rec["replan_edits"], "edits" in rec) == ("no_change", "header repaired", 2, False), rec
    assert not hook.hook_edit_failed(env["path"])   # the take-back's mkvpropedit ended, so no editing mark stays


def test_flag_hearing_keeps_the_tracks_the_remux_takes_out_unmatched(monkeypatch):
    """flag_hearing() decides again as subtitle_checks() does: a garbled track the remux takes out gets no flag."""
    j = sub_probe(("eng", False, {}), ("pol", True, {}), audio=(("eng", True),))
    got = []
    real = D.decide
    monkeypatch.setattr(D, "decide", lambda *a, **k: got.append(set(a[7]) if len(a) > 7 else None) or real(*a, **k))
    ctx = types.SimpleNamespace(content_lang="eng", flag_hear={"a1"}, rec={}, d=real(j, "English"), sync={"s1": {"verdict": "match", "audio": 0}},
                                got={}, checked={}, j=j, shared=False, original="English", kids=False, release="", heard={}, spoken=None,
                                wrong={}, unmatched={"s1"}, strip={"s2": "pol"}, known=set(), said=set(), read={}, app_langs=set())
    hook.flag_hearing(ctx)
    assert ctx.rec["flag_matched"] == {"a1": "eng"} and got == [{"s1", "s2"}], (ctx.rec, got)


def test_flag_hearing_tags_again_with_the_apps_file_languages(monkeypatch):
    """flag_hearing() tags again as languages() did. An und dub heard as Spanish keeps the es that Sonarr's list backs,
    while a2 is heard for its Original language flag."""
    j = sub_probe(audio=(("und", True), ("jpn", False)))
    monkeypatch.setattr(hook, "hear", lambda path, j, d, original, only=None: ({p: "jpn" for p in only}, {}))
    ctx = types.SimpleNamespace(content_lang="jpn", flag_hear={"a2"}, rec={}, d=D.decide(j, "Japanese", heard={"a1": "spa"}), sync={}, got={"a1": "spa"},
                                checked={}, j=j, shared=False, original="Japanese", kids=False, release="", heard={"a1": "spa"}, spoken=None, wrong={},
                                unmatched=set(), strip={}, known={"jpn"}, said=set(), read={}, app_langs={"jpn", "spa"}, path="/x.mkv")
    hook.flag_hearing(ctx)
    assert ctx.checked == {"a2": "jpn"} and ctx.tags["set"] == {"a1": "spa"}, ctx.tags


def test_unedited_takes_back_both_language_tags():
    """A carried language edit sets the legacy tag and the BCP 47 tag. The probe without it holds the original's of
    both, and no BCP 47 tag where the original had none."""
    old = sub_probe(("und", False, {}), audio=(("eng", True),))
    edits = [[D.classify(old)[1]["sel"], "fre", "und", D.LANG_EDIT]]
    new = hook.planned_state(old, edits)[0]
    new["tracks"][2]["properties"]["language"] = "fre"
    back = hook.unedited(new, old, edits)["tracks"][2]["properties"]
    assert (back.get("language"), "language_ietf" in back) == ("und", False), back


def test_a_failed_tail_remux_inside_the_flag_edit_keeps_the_flags(env, monkeypatch):
    calls = header_issue(env, monkeypatch, **PADDED, result=("header_repair_failed", "header repair failed: mkvmerge exited 2"))
    hook.main([])
    rec = decided(env)
    assert len(calls["repairs"]) == 1 and env["mkvpropedit"] == [] and rec["outcome"] == "edit_failed", rec
    assert rec["result"] == f"not edited, as {TAIL}: header repair failed: mkvmerge exited 2" and rec["after"] == rec["before"], rec["result"]


def test_the_mute_rule_holds_the_edits_a_remux_carries(env, monkeypatch):
    """A burn-in job turned the English subtitles off. A plan that turns them on again breaks the safety rule, also when
    a remux would carry the edit. muted_plan() normally leaves such an edit out, so the test takes it away."""
    env["movies"]["movie/7"]["originalLanguage"] = {"name": "Portuguese"}
    env["probe"] = sub_probe(("eng", False, {}), audio=(("por", True),))
    calls = header_issue(env, monkeypatch)
    monkeypatch.setattr(hook, "muted_plan", lambda plan, muted=True: plan)
    hook.mute_mark(env["path"], hook.file_key(os.stat(env["path"])))
    with pytest.raises(hook.arr_subsync.Broken, match="rule muted broken"):
        hook.main([])
    assert calls["repairs"] == [] and env["mkvpropedit"] == []


def test_a_header_repair_before_the_checks_hands_the_edit_a_fresh_stage(env, monkeypatch):
    """The repair before the checks dropped the tail too. The flag edit reads the new file, so mkvpropedit runs, and no
    second remux."""
    calls = header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True, edit_tail=700)
    hook.main([])
    rec = decided(env)
    assert calls["repairs"] == [(True, [])] and len(env["mkvpropedit"]) == 1 and rec["outcome"] == "edited", calls


def test_a_failed_header_repair_before_the_checks_tries_no_second_one(env, monkeypatch):
    calls = header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True, result=("header_repair_failed", "header repair failed: x"))
    monkeypatch.setattr(hook, "layout_of", lambda path: TRACKS_LATE)
    hook.main([])
    rec = decided(env)
    assert calls["repairs"] == [(True, [])] and len(env["mkvpropedit"]) == 1 and rec["header_repair"]["code"] == "header_repair_failed", calls


def test_a_deep_analysis_checks_edit_blocked_before_its_remux(env, monkeypatch, settings):
    """A deep analysis reads no header stage. The write stage then probes the file itself, and another Matroska file past
    the Segment end stops the subtitle remux, which would drop it."""
    settings(subtitles="deep")
    got = sub_time_film(env, monkeypatch, [("eng", False, {}), ("fre", False, {})], {"s1": REF, "s2": talk.moved_to(REF, offset=2.0)})
    calls = header_issue(env, monkeypatch, **dict(PADDED, edit_blocked=[JOINED]))
    hook.deep_analysis(queue_analysis(env, env["path"]), [])
    rec = [r for r in log_lines(env) if r.get("source") == "deep_analysis" and "schema" in r][-1]
    assert got == [] and calls["probes"] and rec["subremux"]["codes"] == ["subtitle_remux_skipped"], (got, rec.get("subremux"))


def fresh_stop(monkeypatch, held=False):
    """A fresh STOP, set in place, because ff.on_stop() writes the same dict. held is a job that has written before."""
    for k, v in dict(held=held, asked=False, term=None, skipped=False, cut=0, kept=None).items():
        monkeypatch.setitem(hook.STOP, k, v)


def stop_in_layout_repair(layouts, tmp_path, settings, monkeypatch, sig, handler):
    """edit() on a file whose front SeekHead has no room, so mkvpropedit breaks the layout and fix 1 repairs it. sig
    arrives while the repair writes its temp file, with handler as the process's own handler of sig. Returns (the
    record, the path, the edits)."""
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    fresh_stop(monkeypatch)
    (tmp_path / "Movie (2000)").mkdir()
    path = no_room(layouts["ffmpeg"], tmp_path / "Movie (2000)" / "chain.mkv")
    j = hook.mkvmerge(path)
    no_damage(monkeypatch)
    real = hook.new_tmp
    monkeypatch.setattr(hook, "new_tmp", lambda tmp, st, excl=False: real(tmp, st, excl) or os.kill(os.getpid(), sig))
    old = signal.signal(sig, handler)
    try:
        return hook.edit({"path": path}, j, edit_of(j, 5), True), path, edit_of(j, 5)
    finally:
        signal.signal(sig, old)


def test_a_stop_during_the_layout_repair_lets_a_job_end_with_its_line(layouts, tmp_path, settings, monkeypatch):
    """A job process runs ff.on_stop(). SIGTERM during fix 1's remux removes its temp file and keeps the edit. The job
    then ends the step in flight and writes its decision line. The cut repair marks the job to go back."""
    rec, path, edits = stop_in_layout_repair(layouts, tmp_path, settings, monkeypatch, signal.SIGTERM, hook.ff.on_stop)
    assert (rec["outcome"], rec["header_repair"]["code"], hook.STOP) == \
        ("edited", "header_not_repaired", {"held": True, "asked": True, "term": None, "skipped": True, "cut": 0, "kept": None}), rec
    assert rec["header_repair"]["result"].startswith("not repaired: the run was stopped. ") and hook.layout_of(path) == TRACKS_LATE
    assert D.unapplied(hook.mkvmerge(path), edits) == [] and not os.path.exists(hook.repack_tmp(path))


def test_ctrl_c_during_the_layout_repair_of_a_lone_run_stops_its_next_write(layouts, tmp_path, settings, monkeypatch):
    """A run with Python's own Ctrl+C handler, as --check and the one-file worker, keeps the stop in STOP["kept"]. The
    checks after it let the run go on, so the decision line of the edit writes its store row and clears the editing
    mark, and a probe runs. Its next write raises the stop, see raise_term()."""
    rec, path, edits = stop_in_layout_repair(layouts, tmp_path, settings, monkeypatch, signal.SIGINT, signal.default_int_handler)
    assert (rec["outcome"], rec["header_repair"]["code"], hook.STOP["term"], hook.STOP["kept"]) == \
        ("edited", "header_not_repaired", None, signal.SIGINT), rec
    hook.decision(dict(rec, outside=True), time.time())
    assert hook.mkvmerge(path) and hook.store.get("editing", path) is None and len(hook.store.read("SELECT 1 FROM decisions")) == 1
    with pytest.raises(KeyboardInterrupt):
        hook.raise_term()


def test_ctrl_c_before_the_swap_of_a_layout_repair_stops_the_next_write_of_a_check(env, monkeypatch):
    """--check --apply with Python's own Ctrl+C handler. mkvpropedit breaks the layout, and Ctrl+C lands at the start of
    fix 1's repack(), before Swap sets ff.on_stop(). That KeyboardInterrupt records nothing, so relayout() keeps SIGINT.
    The run writes the line of the edit and returns, and its next write raises the stop, see raise_term()."""
    check_listed(env, monkeypatch)
    edited, armed, real_run, real_tracks = [], [], hook.subprocess.run, hook.track_list

    def run(argv, **kw):
        if argv[0] == "mkvpropedit":
            edited.append(argv[1])
        return real_run(argv, **kw)

    def video_check(path, again=False, j=None, hp=None):
        if hp and hp["issue"] == LAYOUT_HP["issue"]:   # fix 1's check, just before its repack()
            armed.append(1)
        return None, [], {"fault": None, "zeros": {"hits": []}, "header": dict(hp, repairable=True, blocked=[]) if hp and hp["issue"] else hp}

    def track_list(j):
        if len(armed) == 1:   # the first line of repack()
            armed.append(2)
            os.kill(os.getpid(), signal.SIGINT)   # Python's own handler raises here
        return real_tracks(j)
    monkeypatch.setattr(hook.subprocess, "run", run)
    monkeypatch.setattr(hook, "header_of", lambda path, j=None: dict(copy.deepcopy(LAYOUT_HP), expect=600.0, end=600.0) if path in edited else {})
    monkeypatch.setattr(hook, "layout_of", lambda path: path in edited)
    monkeypatch.setattr(hook, "video_check", video_check)
    monkeypatch.setattr(hook, "track_list", track_list)
    signal.signal(signal.SIGINT, signal.default_int_handler)
    hook.main(["--check", env["path"], "--apply"])
    rec = [r for r in log_lines(env) if r.get("outcome") == "edited"]
    assert len(armed) == 2 and rec[0]["header_repair"]["result"].startswith("not repaired: the run was stopped. ") and hook.STOP["kept"] == signal.SIGINT, rec
    with pytest.raises(KeyboardInterrupt):
        hook.raise_term()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_stop_during_the_layout_repair_reaches_the_backfill(layouts, tmp_path, settings, monkeypatch, sig):
    """A backfill's own handler takes SIGTERM and Ctrl+C, and the backfill ends after the file. The repair passes the
    stop on to it, so the first stop is never lost, and the run writes the line of its edit."""
    got = []
    rec, path, edits = stop_in_layout_repair(layouts, tmp_path, settings, monkeypatch, sig, lambda s, _: got.append(s))
    assert (rec["outcome"], rec["header_repair"]["code"], got, hook.STOP["term"]) == ("edited", "header_not_repaired", [sig], None), rec


def stop_in_backfill(env, monkeypatch, tmp_path, sig, at, argv=FLAG_PASS):
    """A one-worker backfill apply of two films, run with argv. sig reaches this process when the first remux of the
    first film calls at, the first step inside its Swap, as Ctrl+C or a stop of the unit does during the remux. With
    sig None the test sends its own stop. Asserts that the run ends after that film with its decision line, and that
    the stop raised nothing. The original stays, and no temp file or hidden folder is left. Returns the decision line
    and the calls of at."""
    run = hook.subprocess.run
    backfill_films(env, monkeypatch, tmp_path, 2)
    monkeypatch.setattr(hook.subprocess, "run", run)   # the env fixture's, which runs a conversion's ionice calls
    fresh_stop(monkeypatch)
    real, calls = getattr(hook, at), []

    def step(*a, **k):
        calls.append(a)
        out = real(*a, **k)
        if len(calls) == 1 and sig:
            os.kill(os.getpid(), sig)   # the handler runs here, inside the Swap
        return out
    monkeypatch.setattr(hook, at, step)
    before = open(env["path"], "rb").read()
    try:
        hook.main(["--backfill", "radarr", *argv, "--apply"])
    except BaseException as ex:   # a KeyboardInterrupt or SystemExit here prints a traceback in a terminal
        pytest.fail(f"the stop raised {ex!r}")
    lines = [r for r in log_lines(env) if "schema" in r]
    assert [r["path"] for r in lines] == [env["path"]], lines   # the second film never starts
    assert open(env["path"], "rb").read() == before and not os.path.exists(os.path.dirname(hook.repack_tmp(env["path"])))
    return lines[0], calls


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_during_the_header_repair_before_the_checks_ends_the_backfill_after_the_file(env, monkeypatch, tmp_path, sig):
    """Tester 2026-10-20: Ctrl+C while a header repair remuxed the file printed a KeyboardInterrupt traceback, and the
    file got no decision line. The repair now hands the stop to the backfill's handler. The issue stays. The run then
    skips the steps left, so the flag edit and its second remux of the file with bytes past its end never start."""
    repack = hook.repack
    header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True, expect=6898.0, edit_tail=700, edit_blocked=None)
    monkeypatch.setattr(hook, "repack", repack)
    rec, calls = stop_in_backfill(env, monkeypatch, tmp_path, sig, "new_tmp")
    hr, stopped = rec["header_repair"], f'not repaired: the run was stopped. The issue: {HEADER_HP["issue"][0]}'
    assert (hr["code"], hr["result"], hr["stopped"], len(calls), env["mkvpropedit"]) == ("header_not_repaired", stopped, True, 1, []), hr
    assert (rec["outcome"], rec["result"], rec["not_run"][0], "act" in rec["not_run"]) == \
        ("stopped", "not checked: the run was stopped", "languages", True), rec


@pytest.mark.parametrize("tail", [{}, {"edit_tail": 700, "edit_blocked": None}])
def test_a_stop_during_the_one_write_ends_the_backfill_after_the_file(env, monkeypatch, tmp_path, tail):
    """The header repair of the one write carries the flag edits. After a stop there, edit() makes no flag edit, as no
    write starts after a stop, see refuse(). A file with bytes past its Segment end gets no second remux for them."""
    repack = hook.repack
    header_issue(env, monkeypatch, expect=6898.0, **tail)
    monkeypatch.setattr(hook, "repack", repack)
    rec, calls = stop_in_backfill(env, monkeypatch, tmp_path, signal.SIGINT, "new_tmp")
    hr = rec["header_repair"]
    assert (hr["code"], hr["stopped"], len(calls)) == ("header_not_repaired", True, 1), hr
    assert hr["result"].startswith("not repaired: the run was stopped. ") and env["mkvpropedit"] == []
    assert rec["outcome"] == "edit_failed" and "the run was stopped" in rec["result"], rec["result"]


def test_a_stop_during_the_remux_of_a_flag_edit_ends_the_backfill_after_the_file(env, monkeypatch, tmp_path):
    """A flag edit of a file with bytes past its Segment end runs as a remux, see edit(). A stop there leaves the flags,
    and the line says why."""
    repack = hook.repack
    header_issue(env, monkeypatch, issue=[], edit_tail=700, edit_blocked=None, expect=6898.0)
    monkeypatch.setattr(hook, "repack", repack)
    rec, calls = stop_in_backfill(env, monkeypatch, tmp_path, signal.SIGINT, "new_tmp")
    assert (rec["outcome"], rec["header_repair"]["code"], len(calls), env["mkvpropedit"]) == ("edit_failed", "header_not_repaired", 1, []), rec
    assert ": not repaired: the run was stopped. " in rec["result"], rec["result"]


def test_a_stop_during_a_subtitle_remux_ends_the_backfill_after_the_file(env, monkeypatch, tmp_path):
    """--sub-check --apply retimes a late SubRip track in a remux. A stop there keeps the times, and the line says so."""
    resub = hook.resub
    late_english_film(env, monkeypatch)
    monkeypatch.setattr(hook, "resub", resub)
    rec, calls = stop_in_backfill(env, monkeypatch, tmp_path, signal.SIGINT, "ff_streams", ["--sub-check"])
    rm = rec["subremux"]
    assert (rm["result"], rm["done"], rm["stopped"], rm["codes"], len(calls)) == \
        ("subtitle remux failed: the run was stopped", False, True, ["subtitle_remux_failed"], 1), rm


def test_a_stop_during_a_conversion_ends_the_backfill_after_the_file(env, monkeypatch, tmp_path):
    """A .mkv that holds MP4 converts in a flag backfill. A stop during the remux keeps the original, and the line
    says why."""
    mp4_named_mkv(env)
    rec, calls = stop_in_backfill(env, monkeypatch, tmp_path, signal.SIGINT, "new_tmp")
    assert (rec["outcome"], rec["result"], rec["repack"]["stopped"], len(calls)) == ("repack_failed", "repack failed: the run was stopped", True, 1), rec


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_during_a_sub_time_remux_ends_the_run_after_the_file(env, monkeypatch, sig):
    """--sub-time --apply of two files. A stop during the first file's remux keeps its times and gives its decision
    line, as in a backfill. The second file never starts, and the exit code says a planned change did not happen."""
    sub_time_film(env, monkeypatch, [("eng", False, {}), ("fre", False, {})], {"s1": REF, "s2": talk.moved_to(REF, offset=2.0)})
    monkeypatch.setattr(hook, "resub", REAL_RESUB)
    fresh_stop(monkeypatch)
    other = env["path"][:-4] + " Other.mkv"
    shutil.copy(env["path"], other)
    env["movies"]["movie"].append(dict(env["movies"]["movie/7"], id=8, tmdbId=90002, movieFile={"id": 12, "path": other}))
    real, calls = hook.ff_streams, []
    monkeypatch.setattr(hook, "ff_streams", lambda *a, **k: [calls.append(a), real(*a, **k), len(calls) == 1 and os.kill(os.getpid(), sig)][1])
    before, got = open(env["path"], "rb").read(), None
    try:
        hook.main(["--sub-time", env["path"], other, "--apply"])
    except BaseException as ex:   # a KeyboardInterrupt here prints a traceback in a terminal
        got = ex
    assert isinstance(got, SystemExit) and got.code == hook.SUB_TIME_MISSED, repr(got)
    lines = [r for r in log_lines(env) if "schema" in r]
    assert [r["path"] for r in lines] == [env["path"]] and len(calls) == 1, lines   # the second file never starts
    rm = lines[0]["subremux"]
    assert (rm["result"], rm["done"], rm["stopped"]) == ("subtitle remux failed: the run was stopped", False, True), rm
    assert open(env["path"], "rb").read() == before and not os.path.exists(os.path.dirname(hook.repack_tmp(env["path"])))


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_between_two_sub_time_files_names_the_file_it_never_ran(env, monkeypatch, capsys, sig):
    """Reviewer 2026-10-20: a stop after the first file's work, outside any remux, ended --sub-time --apply with exit
    code 0, and nothing named the second path. The run now names it and exits SUB_TIME_MISSED."""
    sub_time_film(env, monkeypatch, [("eng", False, {}), ("fre", False, {})], {"s1": REF, "s2": talk.moved_to(REF, offset=2.0)})
    other = env["path"][:-4] + " Other.mkv"
    shutil.copy(env["path"], other)
    env["movies"]["movie"].append(dict(env["movies"]["movie/7"], id=8, tmdbId=90002, movieFile={"id": 12, "path": other}))
    real, got = hook.backfill_file, None
    monkeypatch.setattr(hook, "backfill_file", lambda *a, **k: [real(*a, **k), os.kill(os.getpid(), sig)][0])   # after the file's work
    try:
        hook.main(["--sub-time", env["path"], other, "--apply"])
    except BaseException as ex:   # a KeyboardInterrupt here prints a traceback in a terminal
        got = ex
    assert isinstance(got, SystemExit) and got.code == hook.SUB_TIME_MISSED, repr(got)
    lines = [r for r in log_lines(env) if "schema" in r]
    assert [(r["path"], r["subremux"]["done"]) for r in lines] == [(env["path"], True)], lines   # the first file's remux ran
    out = capsys.readouterr().out
    assert f"--sub-time --apply did not make every change:\n  {other}: not run, the run was stopped\n" in out, out


@pytest.mark.parametrize("asked", [False, True])
def test_a_time_limit_that_ends_a_remux_ends_the_job(tmp_path, asked):
    """The time limit ends the job. Swap.stop() reads OutOfTime as a stop: it raises it again, or with a stop asked
    the run reads as stopped. No limit runs inside a Swap, see Swap.__init__()."""
    path = tmp_path / "f.mkv"
    path.write_bytes(b"")
    hook.STOP.update(asked=asked)
    sw = hook.Swap(str(path), os.stat(path), str(path) + ".tmp", {})
    try:
        if asked:
            assert sw.stop(hook.arr_meta.OutOfTime("stopped after 300 seconds")) is True and hook.STOP["skipped"] and sw.info["stopped"]
        else:
            with pytest.raises(hook.arr_meta.OutOfTime):
                sw.stop(hook.arr_meta.OutOfTime("stopped after 300 seconds"))
    finally:
        sw.release()


def test_a_stop_during_a_remux_before_a_write_ends_the_job_at_once(mkvs, tmp_path, monkeypatch, settings):
    """A job process that has not written stops at once. The remux removes its temp file, and Swap.stop() raises the
    stop again, so the job goes back to the queue with no decision line. The original stays."""
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    fresh_stop(monkeypatch)
    path = tmp_path / "Movie (2000)" / "long.mkv"
    path.parent.mkdir()
    shutil.copy(mkvs / "long.mkv", path)
    before, j = path.read_bytes(), hook.mkvmerge(str(path))
    real = hook.new_tmp
    monkeypatch.setattr(hook, "new_tmp", lambda tmp, st, excl=False: real(tmp, st, excl) or os.kill(os.getpid(), signal.SIGTERM))
    old = signal.signal(signal.SIGTERM, hook.ff.on_stop)
    try:
        with pytest.raises(SystemExit) as got:
            hook.repack(str(path), j, os.stat(path), True, hook.header_of(str(path), j))
    finally:
        signal.signal(signal.SIGTERM, old)
    assert got.value.code == 128 + signal.SIGTERM and path.read_bytes() == before and os.listdir(path.parent) == ["long.mkv"]


def test_a_stop_during_a_remux_after_a_write_lets_a_job_end_with_its_line(mkvs, tmp_path, monkeypatch, settings):
    """A job process that has written, as by a conversion, ends the step in flight on SIGTERM and writes its line, see
    ff.on_stop(). The Swap of a header repair after that write still cuts its remux, and the job then ends with its
    decision line. The cut repair marks the job to go back to the queue, see job_process()."""
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path))
    fresh_stop(monkeypatch, held=True)
    path = tmp_path / "Movie (2000)" / "long.mkv"
    path.parent.mkdir()
    shutil.copy(mkvs / "long.mkv", path)
    before, j = path.read_bytes(), hook.mkvmerge(str(path))
    real = hook.new_tmp
    monkeypatch.setattr(hook, "new_tmp", lambda tmp, st, excl=False: real(tmp, st, excl) or os.kill(os.getpid(), signal.SIGTERM))
    old = signal.signal(signal.SIGTERM, hook.ff.on_stop)
    try:
        code, result, info = hook.repack(str(path), j, os.stat(path), True, hook.header_of(str(path), j))
    finally:
        signal.signal(signal.SIGTERM, old)
    assert (code, info["stopped"], hook.STOP) == ("header_not_repaired", True, {"held": True, "asked": True, "term": None, "skipped": True, "cut": 0, "kept": None}), result
    assert path.read_bytes() == before and os.listdir(path.parent) == ["long.mkv"]


def posts(env):
    """The Discord posts of the run."""
    return [b for m, u, b in env["http"] if m == "POST" and "discord.invalid" in u]


@pytest.mark.parametrize("case", ["conversion", "tail"])
def test_a_stop_in_a_backfill_posts_no_alert(env, monkeypatch, tmp_path, case):
    """Owner 2026-10-20: a stop is the owner's own act, so nothing posts for it. A stopped conversion posted "Conversion
    to MKV failed". A stopped header repair of a file with bytes past its Segment end made the flag edit refuse its
    remux and post "Track flag change failed". The decision line still names the stop."""
    if case == "conversion":
        mp4_named_mkv(env)
    else:
        repack = hook.repack
        header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True, expect=6898.0, edit_tail=700, edit_blocked=None)
        monkeypatch.setattr(hook, "repack", repack)
    rec, _ = stop_in_backfill(env, monkeypatch, tmp_path, signal.SIGINT, "new_tmp")
    assert posts(env) == [], rec.get("alert_result")
    assert "the run was stopped" in rec["result"] and set(rec.get("alert_result") or []) <= {"not posted, the run was stopped"}, rec


def test_a_stop_during_a_subtitle_remux_of_a_job_posts_no_alert(env, monkeypatch):
    """A job process that has written, as by a conversion, ends the step in flight on SIGTERM and writes its line. A
    stop that cut its subtitle remux posted the subtitle timing alert, which said the rewrite failed. Now nothing posts."""
    late_english_film(env, monkeypatch)
    monkeypatch.setattr(hook, "resub", REAL_RESUB)
    fresh_stop(monkeypatch, held=True)
    real, calls = hook.ff_streams, []
    monkeypatch.setattr(hook, "ff_streams", lambda *a, **k: [calls.append(a), real(*a, **k), len(calls) == 1 and os.kill(os.getpid(), signal.SIGTERM)][1])
    old = signal.signal(signal.SIGTERM, hook.ff.on_stop)
    try:
        hook.main([])
    finally:
        signal.signal(signal.SIGTERM, old)
    rec = decided(env)
    assert (posts(env), len(calls)) == ([], 1), rec.get("alert_result")
    assert (rec["subremux"]["result"], rec["not_run"]) == \
        ("subtitle remux failed: the run was stopped", ["after_edit", "content_checks", "quick_check", "alerts"]), rec


def test_a_remux_after_a_passed_stop_never_starts(env, monkeypatch, tmp_path):
    """Reviewer 2026-10-20 (R2): a stop during the header repair before the checks ended that remux, and the run then
    started the planned subtitle remux of the same file. The live container gives 60 seconds from docker stop to
    SIGKILL, and a remux has no time limit. Once a stop is asked, no write starts, see refuse(), and no step runs after
    the one in flight, see process.stop_line(). The line names the steps left out."""
    late_english_film(env, monkeypatch)
    monkeypatch.setattr(hook, "resub", REAL_RESUB)
    repack = hook.repack
    header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True, expect=6898.0)
    monkeypatch.setattr(hook, "repack", repack)
    real, read = hook.ff_streams, []
    monkeypatch.setattr(hook, "ff_streams", lambda *a, **k: read.append(a) or real(*a, **k))   # the first step of the subtitle remux
    rec, calls = stop_in_backfill(env, monkeypatch, tmp_path, signal.SIGINT, "new_tmp", ["--sub-check"])
    hr, rm = rec["header_repair"], rec.get("subremux")
    assert (hr["code"], hr["stopped"], len(calls)) == ("header_not_repaired", True, 1), hr
    assert ("subremux" in rec, read, "act" in rec.get("not_run", ())) == (False, [], True), rm


@pytest.mark.filterwarnings("ignore::pytest.PytestUnraisableExceptionWarning")   # Python prints the stop a finalizer drops
def test_a_stop_while_mkvmerge_fails_ends_the_backfill_after_the_file(env, monkeypatch, tmp_path):
    """Reviewer 2026-10-20 (R4): Ctrl+C kills mkvmerge too, and CPython can drop the raise of stopped() in a finalizer.
    The remux then failed with an Exception, and the file said "header repair failed". The backfill never set its stop,
    so the next write raised KeyboardInterrupt as a traceback. A stop that stopped() recorded now makes that failure
    the stop, and the run ends after the file with its line."""
    repack = hook.repack
    header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True, expect=6898.0)
    monkeypatch.setattr(hook, "repack", repack)

    class Dropped:   # the handler runs inside this finalizer, as in Popen.__del__ after the remux, and its raise is lost
        def __del__(self):
            os.kill(os.getpid(), signal.SIGINT)
    env["during_repack"] = Dropped
    env["repack_rc"] = 2   # mkvmerge died of the same Ctrl+C
    rec, calls = stop_in_backfill(env, monkeypatch, tmp_path, None, "new_tmp")
    hr = rec["header_repair"]
    assert (hr["code"], hr["stopped"], len(calls), env["mkvpropedit"]) == ("header_not_repaired", True, 1, []), hr
    assert hr["result"] == f'not repaired: the run was stopped. The issue: {HEADER_HP["issue"][0]}', hr["result"]


def test_a_re_grab_after_a_stop_never_starts(env, monkeypatch, settings):
    """A job process that has written, as by a conversion, ends the step in flight on SIGTERM and writes its line. A stop
    during its wrong-content check let the re-grab after it delete the file. Now the re-grab runs no second check,
    counts nothing against REGRAB_CAP and changes nothing. Nothing posts, and the line names the steps left out."""
    wrong_film(env, monkeypatch)
    settings(regrab={"audio", "video", "content"})
    fresh_stop(monkeypatch, held=True)
    real = hook.content_probe
    monkeypatch.setattr(hook, "content_probe", lambda *a, **k: [os.kill(os.getpid(), signal.SIGTERM), real(*a, **k)][1])
    old = signal.signal(signal.SIGTERM, hook.ff.on_stop)
    try:
        hook.main([])
    finally:
        signal.signal(signal.SIGTERM, old)
    rec = decided(env)
    assert (env["writes"], posts(env), hook.store.get("regrabs", "radarr")) == ([], [], None), env["writes"]
    assert (rec["outcome"], rec["regrab"], rec["not_run"]) == ("regrab_failed", "failed", ["quick_check", "alerts"]), rec
    assert rec["findings"][0]["action"]["step"] == "the second check" and rec["alert_result"] == [hook.STOPPED_RESULT], rec["findings"]


def test_a_conversion_in_a_thread_never_swaps_after_a_stop(convertible, tmp_path, monkeypatch):
    """A --convert apply converts in threads, and a stop never cuts a remux there. The swap after the remux then never
    starts. The original stays, and the result names the stop."""
    mp4 = real_convert(convertible, tmp_path, monkeypatch)
    before, stop, got = mp4.read_bytes(), threading.Event(), []
    fresh_stop(monkeypatch)
    monkeypatch.setattr(hook, "relink", lambda app, owner, old, items, target, imports=None:
                        (True, {"import": "completed", "file_id": 12, "listed": [target], "remonitored": []}))
    prove = hook.prove

    def proof(*a, **k):   # the stop comes during the proof, and the main thread's handler takes it
        os.kill(os.getpid(), signal.SIGTERM)
        for _ in range(500):
            if hook.STOP["asked"]:
                break
            real_wait(0.01)
        return prove(*a, **k)
    monkeypatch.setattr(hook, "prove", proof)
    with hook.stops(stop):
        t = threading.Thread(target=lambda: got.append(hook.convert("radarr", str(mp4), hook.mkvmerge(str(mp4)), os.stat(mp4), True,
                                                                    {"app_id": 7, "file_id": 11})))
        t.start()
        t.join()
    _, result, info, now = got[0]
    assert (result, info.get("stopped"), now, stop.is_set()) == ("repack failed: the run was stopped", True, str(mp4), True), result
    assert mp4.read_bytes() == before and not os.path.exists(hook.held_name(str(mp4))) and not (mp4.parent / "Movie (2020).mkv").exists()


def test_a_job_that_a_stop_kept_from_a_write_goes_back_to_the_queue(pool, monkeypatch):
    """Docket 66: docker stop gives a job process 60 seconds before SIGKILL, and a remux has no time limit. SIGTERM
    during mkvpropedit lets the edit end. The layout repair after it then never starts. The job writes its line, keeps
    its Plex analyze, exits soon, and goes back to the queue, so the next start repairs the file."""
    (path,) = films(pool, 1)
    run, edited = hook.subprocess.run, []

    def edit(argv, **kw):   # the stop reaches the coordinator while mkvpropedit writes
        if argv[0] == "mkvpropedit":
            trace("sigterm")
            os.kill(os.getppid(), signal.SIGTERM)
            real_wait(1.0)
            edited.append(argv)
        return run(argv, **kw)
    monkeypatch.setattr(hook.subprocess, "run", edit)
    monkeypatch.setattr(hook, "header_of", lambda p, j=None, edit=False: dict(LAYOUT_HP, expect=6898.0) if edited else None)
    monkeypatch.setattr(hook, "layout_of", lambda p: TRACKS_LATE)   # mkvpropedit moved Tracks past the Clusters
    monkeypatch.setattr(hook, "whole_plan", lambda rec: {"gap": None})   # an import queues its whole-file check
    no_damage(monkeypatch)
    real_tmp = hook.new_tmp
    monkeypatch.setattr(hook, "new_tmp", lambda tmp, st, excl=False: trace("tmp") or real_tmp(tmp, st, excl))
    name = enqueue(pool, 0, path, owner="1")
    coordinator = real_fork()
    if not coordinator:
        try:
            run_worker()
        finally:
            REAL_EXIT(0)
    assert os.waitstatus_to_exitcode(os.waitpid(coordinator, 0)[1]) == 0
    took = hook.time.perf_counter() - traced("sigterm")[0]["t"]
    hr = finals(pool, "header_repair")[path]
    assert (finals(pool)[path], hr["code"], hr.get("stopped"), traced("tmp")) == ("edited", "header_not_repaired", True, []), hr
    assert hook.queued() == [name] and not claimed(), hook.queued()   # back in the queue, with no crash counted
    assert hook.store.read("SELECT name FROM jobs") == [(name,)]   # its next run queues the jobs that follow an import
    assert [k["path"] for k in hook.store.get("plex", "pending")] == [path] and took < 30, took


def term(sig=signal.SIGTERM):
    """sig to the main thread. os.kill() signals the process, and while no_stop() blocks sig in the main thread, another
    thread of the test worker can take it and hand it on steps later, under load. The 2.17.0 round fixed that flake so."""
    signal.pthread_kill(threading.main_thread().ident, sig)


def job_run(name=None, held=False):
    """One run of a job as a job process runs it, see runner.job_process(): the job claimed, SIGTERM to ff.on_stop() and
    STOP fresh. held is a job that has written before, as by a conversion. With no name, it queues the job of the app's
    event first, as hook() does. Returns the name. requeue() then puts the job back, as finished() does."""
    name = name or hook.queue_job(hook.Event.from_env("radarr").job())
    assert hook.claim(name)
    hook.STOP.update(held=held, asked=False, term=None, skipped=False)
    old = signal.signal(signal.SIGTERM, hook.ff.on_stop)
    try:
        hook.run_job(name, [], claimed=True)
    finally:
        signal.signal(signal.SIGTERM, old)
    return name


def at_import(env):
    """SIGTERM while the app imports the converted file, inside the swap's no_stop(). ff.on_stop() runs when the swap ends."""
    real = env["on_write"]
    env["on_write"] = lambda a, p, method, body: (p == "command" and body["name"] == "ManualImport" and term()) \
        or real(a, p, method, body)
    return real


def titles(env):
    return [e["title"] for b in posts(env) for e in b["embeds"]]


def test_a_stop_after_an_import_conversion_lets_the_next_run_settle_its_extras(env, monkeypatch):
    """Reviewer 2026-10-20 (P8): SIGTERM during the import of the converted file let the swap end, and the job stopped
    before after_edit(). The two extras Radarr listed stayed hidden, and the next worker start posted "Stopped
    conversion". The job goes back, and its next run settles them, as after_edit() does. The worker start leaves the
    pending conversion of a queued job to that run. It still reports a converted entry of another path and a held entry
    of the job's path. The job's run settles neither."""
    mp4, mkv, extras, rows, recycled = radarr_extras(env, monkeypatch)
    real = at_import(env)
    name = job_run()
    folder, ((key, entry),) = os.path.dirname(mkv), hook.pending_edit().items()
    assert (decided(env)["outcome"], sorted(os.listdir(os.path.join(folder, hook.CFG.hide_dir))), entry["state"]) == ("stopped", extras, "converted")
    env["on_write"] = real
    hook.requeue(name)
    entry = dict(entry, pid=entry["pid"] + 1)   # the job process exited
    hook.pending_edit(key, entry)
    other, held = os.path.join(os.path.dirname(folder), "Film B (1981)", "Film B (1981).mkv"), os.path.join(folder, ".held")
    open(held, "w").close()   # the original of the held entry, so the worker start reports it
    others = {"radarr:8:other": dict(entry, owner=8, path=other[:-4] + ".mp4", new=other, old_id=21, extras=[]),
              "radarr:7:held": dict(entry, state="held", held=held, extras=[])}   # a kill cut this one before the import
    for k, e in others.items():
        hook.pending_edit(k, e)
    monkeypatch.setattr(hook, "job_alive_pid", lambda pid, start=None: False)
    assert (sorted(hook.pending_recover("radarr", False)), len(posts(env))) == (sorted(others), 2)   # the worker start
    job_run(name)
    rec = [r for r in log_lines(env) if "schema" in r][-1]
    assert (rec["path"], rec["settle"].get("linked"), sorted(hook.pending_edit())) == (mkv, 2, sorted(others)), rec.get("settle")
    assert set(extras) <= set(os.listdir(folder)) and hook.CFG.hide_dir not in os.listdir(folder) and len(posts(env)) == 2, os.listdir(folder)


def test_a_stop_after_an_import_conversion_still_posts_its_unreadable_notice(env, monkeypatch):
    """Reviewer 2026-10-20 (P1): the conversion of an import took out a broken subtitle track, then SIGTERM landed during
    the import of the new file. The notice that names the track never posted, and the next run finds nothing to take
    out. It now posts."""
    mp4, mkv = mp4_import(env, monkeypatch, sidecars=())
    took_out(monkeypatch, mkv)
    at_import(env)
    job_run()
    rec = decided(env)
    assert (rec["outcome"], rec["alert_kinds"], rec["alert_result"], titles(env)) == ("stopped", ["unreadable"], ["sent"], ["Unreadable subtitles"]), rec


def test_a_stop_after_a_restore_that_deleted_the_file_still_posts_it(env, monkeypatch):
    """Reviewer 2026-10-20 (P1): a manual import with broken audio, and its old file left the bin. The restore deletes
    the import, so the item has no file. SIGTERM during the delete lets the restore end. The run posted nothing, its
    line named no action, and the next run found the file gone. The alert of the delete now posts."""
    env["movies"]["movie/7"]["monitored"] = False
    old, rb = upgrade(env, monkeypatch, "Film A (1979) HDTV-720p.mkv", grab=False)
    silent(env, monkeypatch, env["path"])
    env["at_delete"] = lambda: os.remove(rb) or term()   # no_stop() holds it until the restore ends
    job_run()
    rec = decided(env)
    assert ([f["action"]["code"] for f in rec["findings"]], rec["alert_result"], titles(env)) == (["deleted"], ["sent"], ["Broken audio"]), rec


def test_a_stop_after_a_re_grab_still_posts_its_change(env, monkeypatch, settings):
    """Reviewer 2026-10-20 (P1, P6): with NOTIFICATION_POSTS all, SIGTERM during the delete of a re-grab of broken audio lets
    the re-grab end. Its change posted nothing, and the next run logs deleted_with_download, which posts nothing. The
    re-grab now posts its alert, once."""
    settings(notification_posts=hook.post_names("all"))
    env["ffmpeg_out"] = [SILENCE]
    grabbed(env, monkeypatch)
    env["on_write"] = lambda app, p, method, body: method == "DELETE" and term()
    job_run()
    rec = decided(env)
    assert ([f["action"]["code"] for f in rec["findings"]], rec["alert_result"], titles(env)) == (["regrabbed"], ["sent"], ["Broken audio, re-grabbed"]), rec


def test_a_stop_after_a_flag_edit_still_posts_its_change(env, monkeypatch, settings):
    """Reviewer 2026-10-20 (P6): with NOTIFICATION_POSTS all, SIGTERM during mkvpropedit lets the edit end. The change post
    of the edit never went out, and the next run finds nothing left to change. The change now posts. The line has no
    mark of the import's checks, as the checks after the edit did not run, see process.stop_line()."""
    settings(notification_posts=hook.post_names("all"))
    run = hook.subprocess.run
    monkeypatch.setattr(hook.subprocess, "run", lambda argv, **kw: [argv[0] == "mkvpropedit" and term(), run(argv, **kw)][1])
    job_run()
    rec = decided(env)
    assert (rec["outcome"], rec["not_run"][0], rec["change_result"], len(titles(env))) == ("edited", "after_edit", ["sent"], 1), rec
    assert titles(env)[0].endswith(" changed") and "import_checks" not in rec, titles(env)


def test_a_stopped_conversion_is_no_open_problem_of_the_nightly_audit(env, monkeypatch, tmp_path, capsys):
    """Reviewer 2026-10-20 (P3): a stopped conversion posts no alert, so the nightly audit counted it as an open problem
    whose alert never went out. A stop is the owner's own act, and the next run converts the file."""
    mp4_named_mkv(env)
    rec, _ = stop_in_backfill(env, monkeypatch, tmp_path, signal.SIGINT, "new_tmp")
    capsys.readouterr()
    hook.main(["--audit", "radarr", "--since", "24h"])
    out = capsys.readouterr().out
    assert rec["repack"]["stopped"] and "0 files with an open problem" in out and "the conversion to MKV failed" not in out, out


@pytest.mark.parametrize("kind", ["content", "restore"])
def test_a_stop_during_the_second_check_counts_no_re_grab(env, monkeypatch, settings, kind):
    """Reviewer 2026-10-20 (P4): in a job that has written, SIGTERM during the second check of a re-grab let
    count_regrab() count it, and no_stop() then refused the delete. The next run counted the same re-grab again. Now the
    stop counts nothing and posts nothing, and the next run counts it once."""
    if kind == "content":
        wrong_film(env, monkeypatch)
        settings(regrab={"audio", "video", "content"})
    else:
        old, rb = upgrade(env, monkeypatch, "Film A (1979) HDTV-720p.mkv", grab=False)
        silent(env, monkeypatch, env["path"])
    name = f"{kind}_probe" if kind == "content" else "audio_probe"
    real = getattr(hook, name)

    def probe(*a, **k):
        check = real(*a, **k)
        return lambda path, f, fresh=False: [fresh and term(), check(path, f, fresh=fresh)][1]
    monkeypatch.setattr(hook, name, probe)
    job = job_run(held=True)
    rec = decided(env)
    assert (hook.store.get("regrabs", "radarr"), titles(env)) == (None, []), rec
    (f,) = [f for f in rec["findings"] if f.get("action")]
    assert (f["action"]["step"], rec["alert_result"]) == ("the delete", [hook.STOPPED_RESULT]), rec
    monkeypatch.setattr(hook, name, real)
    hook.requeue(job)
    job_run(job)
    assert regrabs_counted("radarr") == 1


def test_a_stop_after_the_header_repair_before_the_checks_rescans_the_file_at_the_end_of_the_backfill(env, monkeypatch, tmp_path):
    """Reviewer 2026-10-20 (P8, P10): a stop right after the header repair before the checks ended the backfill's file
    before after_edit(). Its line keeps header_repaired, which queues the Plex analyze, but the app got no rescan of the
    new file. The backfill now sends that rescan at its end, as for any other file."""
    header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True, expect=6898.0)
    fake = hook.repack
    monkeypatch.setattr(hook, "repack", lambda *a, **k: [fake(*a, **k), term(signal.SIGINT)][0])
    run = hook.subprocess.run
    backfill_films(env, monkeypatch, tmp_path, 2)
    monkeypatch.setattr(hook.subprocess, "run", run)
    hook.main(["--backfill", "radarr", *FLAG_PASS, "--apply"])
    (rec,) = [r for r in log_lines(env) if "schema" in r]
    assert (rec["outcome"], rec["reasons"], rec["header_repair"]["rescan"], hook.changed(rec)) == ("stopped", ["header_repaired"], "after the run", True), rec
    assert [r["ids"] for r in log_lines(env) if r.get("result") == "rescan"] == [{"app_id": None}], log_lines(env)   # the item of the fixture has no id


def test_a_job_that_a_stop_cut_after_a_header_repair_rescans_in_its_next_run(env, monkeypatch):
    """Reviewer 2026-10-20 (P8): in a job that has written, as by a conversion, SIGTERM came during the header repair
    before the checks. The job stopped before after_edit(), so the app never got the rescan of the new file, and the
    next run had nothing to repair. The job keeps the rescan for its next run."""
    calls = header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True)
    fake = hook.repack
    monkeypatch.setattr(hook, "repack", lambda *a, **k: [fake(*a, **k), term()][0])
    job = job_run(held=True)
    first = decided(env)
    assert (first["outcome"], first["reasons"], rescans(env)) == ("stopped", ["header_repaired"], []), first
    hook.requeue(job)
    job_run(job)
    rec = [r for r in log_lines(env) if "schema" in r][-1]
    assert (calls["repairs"], [w[2]["name"] for w in rescans(env)], rec["rescan"]) == ([(True, [])], ["RescanMovie"], "sent"), rec


def test_a_time_limit_in_the_rescan_a_stopped_run_left_ends_the_job(env, monkeypatch):
    """The stopped run of the job repaired the header, and the file needs no flag edit. So the next run writes nothing,
    and the rescan that the stopped run left runs under the job's time limit. The limit runs out in that call, and the
    job ends with an error before the metadata checks."""
    env["probe"] = {"container": {"properties": {"duration": 7200 * 10**9}},   # English plays first, so no flag edit
                    "tracks": [mk("video", "und", 1, True), mk("audio", "eng", 2, True, audio_channels=6)]}
    header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True)
    fake = hook.repack
    monkeypatch.setattr(hook, "repack", lambda *a, **k: [fake(*a, **k), term()][0])
    job = job_run(held=True)
    hook.requeue(job)
    write, ends = hook.arr_write, []
    def late(app, p, method, body=None):
        if p == "command" and (body or {}).get("name") == "RescanMovie":
            ends.append(hook.DEADLINE.end)
            if hook.DEADLINE.end is not None:
                env["clock"][0] = hook.DEADLINE.end
                hook.DEADLINE.check()
        return write(app, p, method, body)
    monkeypatch.setattr(hook, "arr_write", late)
    job_run(job)
    rec = [r for r in log_lines(env) if "schema" in r][-1]
    assert (rec["outcome"], rec["result"]) == ("error", f"error: OutOfTime: stopped after {hook.BUDGET} seconds"), rec
    assert "tmdb" not in rec and len(ends) == 1 and ends[0] is not None, (rec, ends)


@pytest.mark.parametrize("where", ["rescan", "languages", "subtitle_checks", "flag_hearing", "deep_drop"])
def test_a_time_limit_after_the_header_repair_of_the_run_keeps_the_repair_on_the_line(env, monkeypatch, where):
    """The run repairs the header and needs no flag edit. The time limit runs out in its rescan, or at the start of a
    step before decision_fields() adds the reason code of the repair. The job ends with an error, and the line keeps
    the repair and its reason code, so Plex analyzes the new file."""
    env["probe"] = {"container": {"properties": {"duration": 7200 * 10**9}},   # English plays first, so no flag edit
                    "tracks": [mk("video", "und", 1, True), mk("audio", "eng", 2, True, audio_channels=6)]}
    calls = header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True)
    ends = []
    def late():
        ends.append(hook.DEADLINE.end)
        if hook.DEADLINE.end is not None:
            env["clock"][0] = hook.DEADLINE.end
            hook.DEADLINE.check()
    if where == "rescan":
        write = hook.arr_write
        def arr_write(app, p, method, body=None):
            if p == "command" and (body or {}).get("name") == "RescanMovie":
                late()
            return write(app, p, method, body)
        monkeypatch.setattr(hook, "arr_write", arr_write)
    else:
        steps = list(hook.STEPS)
        i = [s.__name__ for s in steps].index(where)
        real = steps[i]
        def step(ctx):
            late()
            return real(ctx)
        step.__name__ = where
        steps[i] = step
        monkeypatch.setattr(hook, "STEPS", tuple(steps))
    name, pending = hook.queue_job(hook.Event.from_env("radarr").job()), []
    assert hook.claim(name)
    hook.run_job(name, pending, claimed=True)
    rec = [r for r in log_lines(env) if "schema" in r][-1]
    assert (rec["outcome"], rec["result"]) == ("error", f"error: OutOfTime: stopped after {hook.BUDGET} seconds"), rec
    assert (rec["header_repair"]["code"], rec.get("reasons"), hook.changed(rec), len(pending)) == ("header_repaired", ["header_repaired"], True, 1), rec
    assert len(calls["repairs"]) == 1 and len(ends) == 1 and ends[0] is not None, (calls, ends)


@pytest.mark.parametrize("failed", [False, True])
def test_an_error_after_the_flag_edit_of_the_run_keeps_the_edit_on_the_line(env, monkeypatch, failed):
    """The run edits the flags, and an error ends it at the start of after_edit(). The line keeps the edit as
    edit_result, so Plex analyzes the file. The reason codes stay those of the writes that replaced the file, so they
    hold no "edited". With failed, mkvpropedit exits 2 after it wrote the file. The line keeps that it wrote, so Plex
    analyzes the file too."""
    if failed:
        mkvpropedit_writes(monkeypatch)
    steps = list(hook.STEPS)
    i = steps.index(hook.after_edit)
    def after_edit(ctx):
        raise RuntimeError("made-up error")
    after_edit.__name__ = "after_edit"
    steps[i] = after_edit
    monkeypatch.setattr(hook, "STEPS", tuple(steps))
    name, pending = hook.queue_job(hook.Event.from_env("radarr").job()), []
    assert hook.claim(name)
    hook.run_job(name, pending, claimed=True)
    rec = [r for r in log_lines(env) if "schema" in r][-1]
    assert (rec["outcome"], rec["result"], rec.get("edit_result"), rec.get("edit_wrote")) == \
        ("error", "error: RuntimeError: made-up error", None if failed else "edited", True if failed else None), rec
    assert (rec.get("reasons"), bool(rec["edits"]), hook.changed(rec), len(pending)) == (None, True, True, 1), rec


def test_a_time_limit_that_ends_the_video_check_gives_the_steps_after_it_a_new_limit(env, monkeypatch):
    """The time limit runs out in the video check of the header step. The check gives no verdict, and the run gets a
    new limit, so each step after it runs under one."""
    env["probe"] = {"container": {"properties": {"duration": 7200 * 10**9}},
                    "tracks": [mk("video", "und", 1, True), mk("audio", "eng", 2, True, audio_channels=6)]}
    real_vc = hook.video_check
    header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True)
    monkeypatch.setattr(hook, "video_check", real_vc)
    def check_video(*a, **k):
        env["clock"][0] = hook.DEADLINE.end
        hook.DEADLINE.check()
    monkeypatch.setattr(hook, "check_video", check_video)
    steps, seen = list(hook.STEPS), {}
    for i, s in enumerate(steps):
        def wrap(ctx, s=s):
            seen[s.__name__] = hook.DEADLINE.end is not None
            return s(ctx)
        wrap.__name__ = s.__name__
        steps[i] = wrap
    monkeypatch.setattr(hook, "STEPS", tuple(steps))
    job_run()
    rec = [r for r in log_lines(env) if "schema" in r][-1]
    after = [n for n in seen if list(seen).index(n) > list(seen).index("header") and n in ("languages", "subtitle_checks", "flag_hearing", "faults", "act")]
    assert after and all(seen[n] for n in after), seen
    assert rec["header_repair"]["result"].startswith("not repaired: the video check failed: OutOfTime"), rec["header_repair"]


def test_a_deep_analysis_that_a_stop_cut_keeps_its_held_alerts(env, monkeypatch, settings):
    """Reviewer 2026-10-20 (P7): a deep analysis that a stop cut still ran held_after(), which posts or drops the alerts
    the import held, and dropped its read of the subtitles. Its job goes back, and the next run did it all again. Now
    only the run that ends does it."""
    one_alert_film(env, monkeypatch, settings, "fixed")
    hook.run_job(enqueue(env, 0, env["path"]), [])
    name, real = hook.deep_name(env["path"]), hook.process
    monkeypatch.setattr(hook, "process", lambda ctx: [real(ctx), hook.STOP.update(asked=True, skipped=True)][0])   # the stop lands in the last step
    assert hook.claim(name)
    hook.deep_analysis(name, [], claimed=True)
    _, (deep,) = two_lines(env)
    assert ("held_result" in deep, posted(env), claimed(), bool(hook.store.get("deep-read", name))) == (False, [], [name], True), deep
    monkeypatch.setattr(hook, "process", real)
    hook.STOP.update(asked=False, skipped=False)
    hook.requeue(name)
    hook.deep_analysis(name, [])
    assert two_lines(env)[1][-1]["held_result"] == ["checked again"], two_lines(env)[1]


def test_a_remux_of_amg_s_own_re_keys_the_queued_and_claimed_jobs_of_the_file(env, monkeypatch, settings):
    """The deep analysis, the whole-file check and the burn-in job of the import hold the key of its file. A remux of
    AMG's own replaces the file, so carry_marks() gives the jobs that held the old key the key of the new file, and they
    do not drop. A job that a newer import queued for another file keeps its key. A remux that proved another file, as
    when an import replaced it after the remux, re-keys nothing."""
    settings(subtitles="deep")
    name, held, other = queue_analysis(env, env["path"]), hook.burn_name(env["path"]), hook.whole_name(env["path"])
    before = os.stat(env["path"])
    hook.store.write("INSERT INTO jobs (name, claimed, at, job) VALUES (?, 1, ?, ?)", held, 0.0,
                     json.dumps({"path": env["path"], "key": list(hook.file_key(before))}))   # the running burn-in job
    hook.store.write("INSERT INTO jobs (name, at, job) VALUES (?, ?, ?)", other, 0.0, json.dumps({"path": env["path"], "key": [1, 2, 3]}))
    with open(env["path"] + ".new", "wb") as f:
        f.write(open(env["path"], "rb").read() + b"r")
    os.replace(env["path"] + ".new", env["path"])
    now = list(hook.file_key(os.stat(env["path"])))
    assert hook.carry_marks(env["path"], before, [1, 2, 3]) is None   # the remux proved another file
    assert hook.job_of(name)["key"] == hook.job_of(held, True)["key"] == list(hook.file_key(before))
    assert hook.carry_marks(env["path"], before, now)
    assert hook.job_of(name)["key"] == hook.job_of(held, True)["key"] == now and hook.deep_replaced(hook.job_of(name)) is None
    assert hook.job_of(other)["key"] == [1, 2, 3]


def test_a_remux_of_amg_s_own_re_keys_a_job_whose_file_a_tool_wrote_in_place(env, settings):
    """A tool wrote the file in place after the import queued its deep analysis, so the job's key holds an older size
    and mtime. The file keeps its inode, so the job still runs. A remux of AMG's own then gives the job the key of the
    file it left, by the inode, so the job still runs after it."""
    settings(subtitles="deep")
    name = queue_analysis(env, env["path"])
    with open(env["path"], "ab") as f:
        f.write(b"t")
    before = os.stat(env["path"])
    assert hook.job_of(name)["key"] != list(hook.file_key(before)) and hook.deep_replaced(hook.job_of(name)) is None
    with open(env["path"] + ".new", "wb") as f:
        f.write(open(env["path"], "rb").read() + b"r")
    os.replace(env["path"] + ".new", env["path"])
    now = list(hook.file_key(os.stat(env["path"])))
    assert hook.carry_marks(env["path"], before, now) and hook.job_of(name)["key"] == now and hook.deep_replaced(hook.job_of(name)) is None


def test_a_burn_in_mute_re_keys_the_queued_deep_analysis_and_an_app_change_does_not(env, burn, monkeypatch, settings):
    """mkvpropedit edits the file in place and gives it a new mtime. The queued deep analysis then takes the key of the
    edited file, so it runs on the file AMG left. A file the app replaced during the edit is another file, so the job
    keeps its key and drops."""
    settings(subtitles="deep")
    name = japanese_burn(env, ("eng", True, {}))
    deep = queue_analysis(env, env["path"])
    burn["full"] = [verdict("full", True, "eng")]
    real, app = hook.subprocess.run, []

    def run(argv, **kw):   # mkvpropedit writes the file in place, or the app replaces it during the edit
        out, p = real(argv, **kw), argv[1] if argv[0] == "mkvpropedit" else None
        if p and app:
            with open(p + ".new", "wb") as f:
                f.write(open(p, "rb").read() + b"app")
            os.replace(p + ".new", p)
        elif p:
            os.utime(p, ns=(time.time_ns(), os.stat(p).st_mtime_ns + 1000))
        return out
    monkeypatch.setattr(hook.subprocess, "run", run)
    key = hook.job_of(deep)["key"]
    hook.background(name, [])
    assert hook.job_of(deep)["key"] == list(hook.file_key(os.stat(env["path"]))) != key
    assert hook.deep_replaced(hook.job_of(deep)) is None and hook.muted(env["path"])
    key = hook.job_of(deep)["key"]
    app.append(True)
    env["files"].pop(env["path"])   # the English subtitles are on again
    hook.background(japanese_burn(env, ("eng", True, {})), [])
    assert len(env["mkvpropedit"]) == 2
    assert hook.job_of(deep)["key"] == key != list(hook.file_key(os.stat(env["path"])))
    assert hook.deep_replaced(hook.job_of(deep))["outcome"] == "file_replaced"


@pytest.mark.parametrize("edits", [False, True, "repair"])
def test_a_file_the_app_removes_after_the_write_keeps_its_line(env, monkeypatch, edits):
    """The app removes the file right after the write, as an upgrade of the item does, also after a repair inside the
    edit. The run ends with its decision line, no change or edited, and the checks after the write skip the file, as in
    2.18.3."""
    if not edits:
        monkeypatch.setattr(hook, "needed", lambda j, e: [])
    if edits == "repair":
        header_issue(env, monkeypatch, **PADDED, result=("tail_removed", "tail removed"))
    real = hook.edit
    monkeypatch.setattr(hook, "edit", lambda rec, *a, **k: [real(rec, *a, **k), os.remove(rec["path"])][0])
    hook.main([])
    rec = decided(env)
    assert rec["outcome"] == ("edited" if edits else "no_change") and "evidence" not in rec, rec["result"]


def test_a_post_of_the_alerts_runs_with_no_limit_after_the_app_removed_the_file(env, monkeypatch):
    """The app removes the file after the write, so the metadata checks skip it and stop no limit. alerts() stops the
    job's limit itself, so a post near the end of the limit still posts, and the line keeps its finding."""
    monkeypatch.setattr(hook, "needed", lambda j, e: [])
    real_edit = hook.edit
    monkeypatch.setattr(hook, "edit", lambda rec, *a, **k: [real_edit(rec, *a, **k), os.remove(rec["path"])][0])
    monkeypatch.setattr(hook, "file_alerts", lambda *a, **k: [{"kind": "runtime", "listed": 62, "file": 30}])
    real, live = hook.http, []
    def http(url, method="GET", body=None, headers=None, timeout=15):
        if "discord.invalid" in url:
            live.append(hook.DEADLINE.end is not None)
            if hook.DEADLINE.end is not None:   # the limit runs out in the post
                env["clock"][0] = hook.DEADLINE.end
                hook.DEADLINE.check()
        return real(url, method, body, headers, timeout)
    monkeypatch.setattr(hook, "http", http)
    hook.main([])
    rec = decided(env)
    assert (rec["outcome"], [f["kind"] for f in rec["findings"]], rec["alert_result"], live) == ("no_change", ["runtime"], ["sent"], [False]), rec


def test_a_post_of_the_stop_line_runs_with_no_limit(env, monkeypatch, settings):
    """A job repairs the header, and a stop comes before its checks. stop_line() stops the job's limit, so its change
    post runs with no limit, and the line keeps the repair and the Plex analyze."""
    settings(notification_posts=hook.post_names("all"))
    header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True)
    fake = hook.repack
    monkeypatch.setattr(hook, "repack", lambda *a, **k: [fake(*a, **k), term()][0])
    real, live = hook.http, []
    def http(url, method="GET", body=None, headers=None, timeout=15):
        if "discord.invalid" in url:
            live.append(hook.DEADLINE.end is not None)
            if hook.DEADLINE.end is not None:
                env["clock"][0] = hook.DEADLINE.end
                hook.DEADLINE.check()
        return real(url, method, body, headers, timeout)
    monkeypatch.setattr(hook, "http", http)
    job_run(held=True)
    rec = [r for r in log_lines(env) if "schema" in r][-1]
    assert (rec["outcome"], rec["reasons"], hook.changed(rec), live) == ("stopped", ["header_repaired"], True, [False]), rec


@pytest.mark.parametrize("first", [False, True])
def test_a_file_the_app_replaces_after_the_write_gets_no_content_checks(env, monkeypatch, first):
    """Another file at the path is no file this run decided, so the checks after the write skip it, as in 2.18.3. A
    header repair before the checks is no repair of the flag edit, so it changes nothing there."""
    monkeypatch.setattr(hook, "needed", lambda j, e: [])
    if first:
        calls = header_issue(env, monkeypatch, issue=HEADER_HP["issue"], first=True)
    real = hook.edit

    def edit(rec, *a, **k):
        out, p = real(rec, *a, **k), rec["path"]
        with open(p + ".app", "wb") as f:
            f.write(open(p, "rb").read() + b"app")
        os.replace(p + ".app", p)
        return out
    monkeypatch.setattr(hook, "edit", edit)
    hook.main([])
    rec = decided(env)
    assert rec["outcome"] == "no_change" and "evidence" not in rec and rec["size"] == 1000 + first, rec
    assert not first or calls["repairs"] == [(True, [])]


def test_a_failed_take_back_stays_an_edit_failure(env, monkeypatch):
    """mkvpropedit fails to take back the carried edits, so the record keeps the failure, never a no change."""
    env["movies"]["movie/7"]["originalLanguage"] = {"name": "Portuguese"}
    env["probe"] = copy.deepcopy(LAVF)
    env["probe"]["tracks"][3]["properties"]["default_track"] = True
    first = D.decide(env["probe"], "Portuguese")["edits"]
    after = hook.planned_state(env["probe"], first)[0]
    after["container"]["properties"]["writing_application"] = "mkvmerge v102.0"
    for t, n in zip(after["tracks"][2:], ("50", "1500")):
        t["properties"]["tag_number_of_frames"] = n
    header_issue(env, monkeypatch, after=after)
    real = hook.subprocess.run
    monkeypatch.setattr(hook.subprocess, "run", lambda argv, **kw: type("R", (), {"returncode": 2, "stdout": "", "stderr": "Error: no write"})()
                        if argv[0] == "mkvpropedit" else real(argv, **kw))
    hook.main([])
    assert decided(env)["outcome"] == "edit_failed"


def test_re_keying_a_file_the_app_removed_changes_nothing(env, settings):
    settings(subtitles="deep")
    name, before = queue_analysis(env, env["path"]), os.stat(env["path"])
    os.remove(env["path"])
    assert hook.carry_marks(env["path"], before) is None and hook.job_of(name)["key"] == list(hook.file_key(before))
