# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""--force-convert and a proof that refuses more than one stream (docs/design.md, "Conversion"), and the command a
--convert run prints for the checks of the files it converted. Made-up media: MP4 films of the env fixture, and two
4-second Matroska clips whose video and audio both differ."""
import copy
import os
import shlex

import pytest

import amg
from test_arr_media_guard import NOT_MATROSKA, REAL_PROVE, REAL_RUN, env, hook, log_lines, mp4_films, posted, queued_paths  # noqa: F401

VIDEO = "stream video 0 (h264) holds 1006 packets in the new file, 1000 in the original"
AUDIO = "the packet data of stream audio 1 (aac) differ"


def refusing(env, monkeypatch, *whys):
    """The proof refuses with whys from now on, the first one as its refusal, and every one in its list."""
    def prove(src, tmp, subs, folder, captions=None, refusals=None, **kw):
        if refusals is not None:
            refusals.extend(whys)
        return (0, whys[0]), []
    monkeypatch.setattr(hook, "prove", prove)


def last(env):
    """The last decision line."""
    return [r for r in log_lines(env) if r.get("outcome")][-1]


LONG = [f"stream audio {k} (aac) sits up to 0.{k}00 s behind the other streams in the new file, 0.000 s in the original, " + "x" * 200
        for k in range(1, 4)]   # three refusals whose text runs past the 500 characters of a result


@pytest.mark.parametrize("logged, now, converts", [
    ((VIDEO,), (VIDEO, AUDIO), False),          # an older version logged the first refusal alone
    ((VIDEO, AUDIO), (VIDEO, AUDIO), True),     # the log names both, and a person accepted both
    ((VIDEO, AUDIO), (VIDEO,), False),          # the proof now refuses another set
    ((VIDEO,), (VIDEO,), True),                 # one refusal, as before
    (LONG, LONG, True),                         # the log keeps every refusal past the cut of the result
    (LONG, LONG[:2] + [AUDIO], False)])         # a refusal past that cut differs
def test_a_force_converts_only_when_it_covers_every_refusal(env, monkeypatch, settings, tmp_path, capsys, logged, now, converts):
    """Owner 2026-11-25: a force matched only the first refusal, so a second refused stream converted unseen. The
    force now must name every refusal of the proof, in the decision log's words. The line of the run prints the forced
    text, or the logged text that differs, whole."""
    first, _ = mp4_films(env, monkeypatch, 2)
    settings(keep_days=7)
    monkeypatch.setattr(hook, "originals_root", lambda p: str(tmp_path / "kept"))
    refusing(env, monkeypatch, *logged)
    hook.main(["--backfill", "radarr", "--convert", "--apply", "--ids", "7"])
    rec = last(env)
    assert rec["outcome"] == "repack_failed" and rec["result"] == f"repack failed: {'; '.join(logged)}"[:500] and rec["repack"]["refusals"] == list(logged), rec
    refusing(env, monkeypatch, *now)
    capsys.readouterr()
    hook.main(["--backfill", "radarr", "--convert", "--apply", "--force-convert", first])
    rec, out = last(env), capsys.readouterr().out
    if converts:
        assert rec["outcome"] == "repacked" and rec["repack"]["forced"] == "; ".join(now) and not os.path.exists(first), rec
        assert f" | forced, the proof refused: {'; '.join(now)}\n" in out, out
    else:
        assert rec["outcome"] == "repack_failed" and os.path.exists(first) and "forced" not in rec["repack"], rec
        assert rec["repack"]["not_forced"] == f"the last refusal in the decision log differs: {'; '.join(logged)}", rec
        assert f" | not forced: {rec['repack']['not_forced']} | ALERT " in out, out


def test_the_alert_of_a_refused_conversion_names_every_refused_stream(env, monkeypatch, settings):
    """Each refused stream gets its sentence. One refusal keeps the alert of before."""
    mp4_films(env, monkeypatch, 1)
    refusing(env, monkeypatch, VIDEO, AUDIO)
    hook.main(["--backfill", "radarr", "--convert", "--apply", "--ids", "7"])
    (f,) = last(env)["findings"]
    text = hook.unmarked(hook.FINDINGS["repack"][1](f, "done"))
    assert text == ("Couldn't convert the MP4/QuickTime file to MKV, so the original was kept. Stream video 0 (h264) holds 1006 packets in the new file, "
                    "1000 in the original. The packet data of stream audio 1 (aac) differ."), text
    one = {"container": "MP4", "why": VIDEO}
    assert hook.unmarked(hook.FINDINGS["repack"][1](one, "done")) == f"Couldn't convert the MP4 file to MKV, so the original was kept. {VIDEO[0].upper()}{VIDEO[1:]}."


def test_the_alert_names_the_cause_of_a_refusal_in_its_place(env, monkeypatch):
    """A proof row that names the cause of its refusal goes into the finding with that refusal, and the alert says the
    cause in place of the refusal, see report.CAUSES. Every other refusal keeps its sentence."""
    mp4_films(env, monkeypatch, 1)
    rows = [{"stream": "video 0", "match": False, "refused": VIDEO, "header_repeat": 12}, {"stream": "audio 1", "match": False, "refused": AUDIO}]

    def prove(src, tmp, subs, folder, captions=None, refusals=None, **kw):
        refusals.extend((VIDEO, AUDIO))
        return (0, VIDEO), rows
    monkeypatch.setattr(hook, "prove", prove)
    hook.main(["--backfill", "radarr", "--convert", "--apply", "--ids", "7"])
    (f,) = last(env)["findings"]
    assert f["causes"] == [{"refusal": VIDEO, "stream": "video 0", "header_repeat": 12}], f
    assert hook.unmarked(hook.FINDINGS["repack"][1](f, "done")) == (
        "Couldn't convert the MP4/QuickTime file to MKV, so the original was kept. The MPEG file opens with its video settings written twice, and "
        "the MKV copy writes them once. AMG has no rule that proves such a copy matches. The packet data of stream audio 1 (aac) differ.")


@pytest.fixture(scope="module")
def two_off(tmp_path_factory):
    """a.mkv and b.mkv, 4 s each, H.264 and AAC, with other pictures and another tone in b. a.mp4 is a.mkv with a timed
    text track that says "Hello", and c.mkv is b.mkv with a SubRip track that says "Goodbye"."""
    d = tmp_path_factory.mktemp("two_off")
    (d / "hello.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nHello\n")
    (d / "goodbye.srt").write_text("1\n00:00:01,000 --> 00:00:02,000\nGoodbye\n")
    for name, video, tone, text in (("a", "testsrc2", 440, None), ("b", "smptebars", 660, None), ("a.mp4", "testsrc2", 440, "hello.srt"),
                                    ("c", "smptebars", 660, "goodbye.srt")):
        sub = ["-i", str(d / text), "-map", "2", "-c:s", "mov_text" if name.endswith(".mp4") else "srt"] if text else []
        amg.ffmpeg(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"{video}=size=320x180:rate=24:duration=4", "-f", "lavfi", "-i",
                    f"sine=frequency={tone}:duration=4:sample_rate=48000", *sub[:2], "-map", "0", "-map", "1", *sub[2:], "-c:v", "libx264",
                    "-preset", "ultrafast", "-g", "48", "-c:a", "aac", "-b:a", "128k", "-ac", "2", "-shortest",
                    str(d / (name if name.endswith(".mp4") else f"{name}.mkv"))], check=True)
    return d


def test_the_proof_goes_on_past_a_refused_stream(two_off, tmp_path):
    """The real proof refuses the video and goes on to the audio. Its refusal is the first of the list."""
    every = []
    refused, rows = REAL_PROVE(str(two_off / "a.mkv"), str(two_off / "b.mkv"), [], str(tmp_path), refusals=every)
    assert len(every) >= 2 and refused == (0, every[0]), (refused, every)
    assert any("video 0" in w for w in every) and any("audio 1" in w for w in every), every
    assert [r["match"] for r in rows] == [False, False], rows


def test_the_proof_names_a_text_refusal_after_a_packet_refusal(two_off, tmp_path):
    """A timed text track and a sidecar refuse by their cues. Each one joins the list after the video's refusal."""
    every = []
    REAL_PROVE(str(two_off / "a.mp4"), str(two_off / "c.mkv"), [], str(tmp_path), refusals=every)
    assert any("video 0" in w for w in every) and any("mov_text stream 2" in w for w in every), every
    every, side = [], {"name": "a.en.srt", "path": str(two_off / "hello.srt"), "charset": "UTF-8"}
    REAL_PROVE(str(two_off / "a.mkv"), str(two_off / "c.mkv"), [side], str(tmp_path), refusals=every)
    assert any("video 0" in w for w in every) and any("the sidecar a.en.srt" in w for w in every), every


def test_a_forced_run_the_app_did_not_take_keeps_every_refusal_for_the_next_force(env, monkeypatch, settings, tmp_path):
    """The line of a forced run keeps the refusals it overrode. Its text runs past 500 characters, and a second force
    still covers each one."""
    first, _ = mp4_films(env, monkeypatch, 2)
    settings(keep_days=7)
    monkeypatch.setattr(hook, "originals_root", lambda p: str(tmp_path / "kept"))
    refusing(env, monkeypatch, *LONG)
    hook.main(["--backfill", "radarr", "--convert", "--apply", "--ids", "7"])
    env["app_takes"] = False
    hook.main(["--backfill", "radarr", "--convert", "--apply", "--force-convert", first])
    rec = last(env)
    assert rec["outcome"] == "repack_failed" and rec["repack"]["forced"] == "; ".join(LONG), rec
    env["app_takes"] = True
    hook.main(["--backfill", "radarr", "--convert", "--apply", "--force-convert", first])
    rec = last(env)
    assert rec["outcome"] == "repacked" and rec["repack"]["forced"] == "; ".join(LONG), rec


HINT = "to run the checks of an import on the converted file"


def refusing_only(env, monkeypatch, *bad):
    """The proof refuses each original in bad with VIDEO, and passes every other one."""
    def prove(src, tmp, subs, folder, captions=None, refusals=None, **kw):
        if src not in bad:
            return copy.deepcopy(env["proof"])
        refusals.append(VIDEO)
        return (0, VIDEO), []
    monkeypatch.setattr(hook, "prove", prove)


def rename(env, old, new):
    """The copy old of mp4_films() takes the name new, on disk and in the fake Radarr."""
    os.replace(old, new)
    env["files"][new] = env["files"].pop(old)
    for m in [*env["movies"]["movie"], *(v for k, v in env["movies"].items() if k.startswith("movie/"))]:
        if (m.get("movieFile") or {}).get("path") == old:
            m["movieFile"]["path"] = new


def hint(out):
    """The words of the printed command as sh reads them, or None when the run printed none."""
    (line,) = [x for x in out.splitlines() if x.startswith(HINT)] or [None]
    if line is None:
        return None
    assert out.splitlines()[-1] == line and "summary: " in out.splitlines()[-2], out   # after the summary, the last line
    got = REAL_RUN(["sh", "-c", "printf '%s\\0' " + line.partition(": ")[2]], capture_output=True, text=True, check=True).stdout
    words = got.split("\0")[:-1]
    assert line.startswith(HINT + "s" * (len(words) > 6) + ": "), line   # "files" when the command names more than one path
    return words


@pytest.mark.parametrize("case", ["plain", "dry run", "every file refused"])
def test_a_convert_apply_prints_the_bare_backfill_of_each_file_it_converted(env, monkeypatch, capsys, case):
    """A --convert run ends after the app's import and the rescan. Its apply prints the bare backfill of the new files,
    which queues the checks of an import. Each path pastes into a shell as one word, with its space, double quote and $
    as they are. A file that refused is not named. A dry run and a run that converted no file print no command."""
    first, cut, other = mp4_films(env, monkeypatch, 3)
    odd = os.path.join(os.path.dirname(first), 'Film A (1979) "Cut" $HOME.mp4')
    rename(env, cut, odd)
    refusing_only(env, monkeypatch, other, *([first, odd] if case == "every file refused" else []))
    capsys.readouterr()
    hook.main(["--backfill", "radarr", "--convert", *([] if case == "dry run" else ["--apply"])])
    out = capsys.readouterr().out
    if case != "plain":
        assert hint(out) is None and HINT not in out, out
        return
    recs = {r["path"]: r for r in log_lines(env) if r.get("outcome")}
    assert recs[odd[:-4] + ".mkv"]["outcome"] == recs[first[:-4] + ".mkv"]["outcome"] == "repacked" and recs[other]["outcome"] == "repack_failed", recs
    assert hint(out) == ["arr-media-guard", "--backfill", "radarr", "--apply", "--paths", first[:-4] + ".mkv", odd[:-4] + ".mkv"], out


def test_the_command_names_a_forced_and_a_plain_conversion_of_one_run(env, monkeypatch, settings, tmp_path, capsys):
    """--force-convert names two files. The proof refuses the first as the decision log holds it, so it is forced. It
    passes the second, which has no logged refusal. The command names both new files."""
    first, second = mp4_films(env, monkeypatch, 2)
    settings(keep_days=7)
    monkeypatch.setattr(hook, "originals_root", lambda p: str(tmp_path / "kept"))
    refusing_only(env, monkeypatch, first)
    hook.main(["--backfill", "radarr", "--convert", "--apply", "--ids", "7"])
    capsys.readouterr()
    hook.main(["--backfill", "radarr", "--convert", "--apply", "--force-convert", first, second])
    out = capsys.readouterr().out
    recs = {r["path"]: r for r in log_lines(env) if r.get("outcome")}
    assert recs[first[:-4] + ".mkv"]["repack"]["forced"] == VIDEO and "forced" not in recs[second[:-4] + ".mkv"]["repack"], recs
    assert hint(out) == ["arr-media-guard", "--backfill", "radarr", "--apply", "--paths", first[:-4] + ".mkv", second[:-4] + ".mkv"], out


def test_the_printed_command_queues_one_backfill_job_per_converted_file(env, monkeypatch, capsys):
    """The command after the summary, split as sh splits it, runs as it is. It queues one backfill job for each new file,
    with the movie and the file record of the app's import."""
    first, cut = mp4_films(env, monkeypatch, 2)
    odd = os.path.join(os.path.dirname(first), "Film A (1979) it's $HOME.mp4")
    rename(env, cut, odd)
    refusing_only(env, monkeypatch)
    capsys.readouterr()
    hook.main(["--backfill", "radarr", "--convert", "--apply"])
    (line,) = [x for x in capsys.readouterr().out.splitlines() if x.startswith(HINT)]
    argv, new = shlex.split(line.partition(": ")[2]), [first[:-4] + ".mkv", odd[:-4] + ".mkv"]
    assert argv == ["arr-media-guard", "--backfill", "radarr", "--apply", "--paths", *new], line
    hook.main(argv[1:])
    assert "radarr: 2 files queued" in capsys.readouterr().out and queued_paths() == dict.fromkeys(new, "radarr")
    assert [(j["ids"]["app_id"], j["ids"]["file_id"]) for j in map(hook.job_of, map(hook.deep_name, new))] == [(7, 12), (8, 12)]


def test_a_backfill_that_converts_an_mkv_and_checks_it_prints_no_command(env, monkeypatch, capsys):
    """An .mkv that holds MP4 converts in every backfill. --sub-check goes on to the checks of the new file, so it prints
    no command."""
    env["probe"] = copy.deepcopy(NOT_MATROSKA["probe"])
    env["movies"]["movie"] = [dict(env["movies"]["movie/7"], id=7, movieFile={"id": 11, "path": env["path"]})]
    monkeypatch.setattr(hook.os, "nice", lambda n: None)
    capsys.readouterr()
    hook.main(["--backfill", "radarr", "--sub-check", "--apply"])
    out = capsys.readouterr().out
    assert "repacked" in [r for r in log_lines(env) if r.get("outcome")][-1]["reasons"], out
    assert HINT not in out and 'of the files in the summary: {"repacked": 1}' in out, out
