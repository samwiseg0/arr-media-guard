# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""The conversion of an MPEG program stream (docs/design.md, "Kept audio times" and "MPEG-PS"). The proof reads the
original with -fflags +genpts. kept_times() keeps the stored times of an audio track whose PTS jump forward, and of
every video track. Every file is made up by ffmpeg."""
import os, shutil, subprocess

import pytest

from test_arr_media_guard import film_path, hook

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("mkvmerge"), reason="needs ffmpeg and mkvmerge")


def ps(path, jump=0.0, bf=2, rate="100k", back=0.0):
    """A program stream of 6 s at path: MPEG-1 video at 25 fps with bf B-frames at the bit rate rate, and MP2 at
    44.1 kHz. With B-frames at a low bit rate some I and P pictures start inside a PES, so they store no PTS. jump
    moves the audio from 3 s on by that many seconds, and back moves it from 4.5 s on that many seconds earlier.
    ffmpeg's encoder writes a DTS that steps back at one GOP join with its default GOP of 12, so the GOP is 15."""
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25:duration=6", "-f", "lavfi", "-i",
                    "sine=duration=6:sample_rate=44100", "-c:v", "mpeg1video", "-bf", str(bf), "-g", "15", "-sc_threshold", "1000000000",
                    "-b:v", rate, "-af", f"asetpts=PTS+gte(T\\,3)*{jump}/TB" + (f"-gte(T\\,4.5)*{back}/TB" if back else ""), "-c:a", "mp2", "-b:a", "64k", "-f", "mpeg", str(path)], check=True)
    return path


def restamp(path, sid, move):
    """Rewrite each PTS and DTS of the PES of stream id sid (0xe0 video, 0xc0 MP2) of the program stream path in its
    bytes: move(k, v) gives the new value of v, the k-th stored time of that stream in 90 kHz ticks."""
    b, k, i = bytearray(path.read_bytes()), 0, 0
    put = lambda v, mark: bytes([mark | ((v >> 29) & 0x0E) | 1, (v >> 22) & 0xFF, ((v >> 14) & 0xFE) | 1, (v >> 7) & 0xFF, ((v << 1) & 0xFE) | 1])
    while (i := b.find(bytes([0, 0, 1, sid]), i + 1)) >= 0:
        j = i + 6
        while b[j] == 0xFF:   # MPEG-1 stuffing
            j += 1
        j += 2 if (b[j] & 0xC0) == 0x40 else 0   # the STD buffer size
        for m in range({0x30: 2, 0x20: 1}.get(b[j] & 0xF0, 0)):
            x = b[j + 5 * m:j + 5 * m + 5]
            v = (((x[0] >> 1) & 7) << 30) | (x[1] << 22) | ((x[2] >> 1) << 15) | (x[3] << 7) | (x[4] >> 1)
            b[j + 5 * m:j + 5 * m + 5] = put(move(k, v), x[0] & 0xF0)
            k += 1
    path.write_bytes(bytes(b))
    return path


def pts(path, kind):
    """ffprobe's PTS of each packet of the first stream of kind ("v" or "a") of path, in 90 kHz ticks, None for none."""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", f"{kind}:0", "-show_entries", "packet=pts", "-of", "csv=p=0", str(path)],
                         capture_output=True, text=True, check=True).stdout.split()
    return [None if p == "N/A" else int(p) for p in out]


@pytest.fixture(autouse=True)
def state(tmp_path, settings):
    """The decision log and STATE_DIR are folders of the test, so no test writes to the host's."""
    (tmp_path / "state").mkdir()
    settings(log=str(tmp_path / "log.jsonl"), state_dir=str(tmp_path / "state"))


def convert(path):
    """(result, info) of the conversion of path, which sits in its own folder, so no app is asked."""
    _, result, info, _ = hook.convert("radarr", str(path), hook.mkvmerge(str(path)), os.stat(path), True, {"app_id": 7})
    return result, info


def test_a_picture_with_no_pts_keeps_its_display_time(tmp_path):
    """Some I and P pictures store no PTS. A plain ffmpeg read times each one at its DTS, 120 ms early here, and the
    proof refused the copy. With -fflags +genpts the read gives each one its display time, and the video's kept times
    give mkvmerge that time."""
    path = ps(film_path(tmp_path))
    assert pts(path, "v").count(None) > 10
    result, info = convert(path)
    assert result == "repacked" and info["kept_times"] == [0] and info["proof"][0]["times"]["worst_ms"] <= 1.0, (result, info.get("proof"))


@pytest.mark.parametrize("kept", [True, False])
def test_an_mp2_pts_jump_keeps_its_stored_times(tmp_path, monkeypatch, kept):
    """The MP2 PTS jumps 250 ms forward at 3 s. mkvmerge 102 closes the gap, so its copy plays the rest of the audio
    250 ms early, and the proof refuses it. kept_times() gives the track the times of the proof's read less the file
    start. Then every frame keeps its time, and the decision line names the track. The test holds the start to 1 ms."""
    path = ps(film_path(tmp_path), jump=0.25)
    a = pts(path, "a")
    assert round((max(y - x for x, y in zip(a, a[1:])) - 2351) / 90) == 250, a
    if not kept:
        monkeypatch.setattr(hook, "kept_times", lambda *a: [])
    result, info = convert(path)
    if not kept:
        assert result.startswith("repack failed: the MKV would play the audio 250 ms out of sync with the video"), result
        return
    row = info["proof"][1]
    assert result == "repacked" and info["kept_times"] == [0, 1] and row["times"]["worst_ms"] <= 1.0, (result, info.get("proof"))
    assert abs(row["start"][0] - row["start"][1]) <= 0.001, row


def test_a_demux_read_that_misses_the_track_gives_no_audio_file(tmp_path, monkeypatch):
    """The MP2 PTS jumps 250 ms forward at 3 s, and ffprobe's demux read gives no packet of the audio stream. Then no
    step back can show, so the audio track gets no file."""
    path = ps(film_path(tmp_path), jump=0.25)
    monkeypatch.setattr(hook, "packet_places", lambda *a, **k: {})
    got = hook.kept_times(str(path), hook.mkvmerge(str(path)), hook.ff_streams(str(path))[1], set(), str(tmp_path))
    assert got == ["--timestamps", f"0:{tmp_path / 'kept-0.txt'}"], got


def test_a_kept_times_file_one_frame_late_refuses(tmp_path, monkeypatch):
    """Each line of the audio's kept times moves one MP2 frame, 26 ms, later. Every frame keeps its time against the
    track's first frame, so only the start check sees the move. The proof holds the start of a track with kept times
    to TIME_SLACK, so it refuses. Without that hold the start check allows 50 ms, SYNC, and the copy converts."""
    path = ps(film_path(tmp_path), jump=0.25)
    real = hook.remux.v4_file
    monkeypatch.setattr(hook.remux, "v4_file", lambda folder, name, tid, ns: real(folder, name, tid, [v + 26122449 * (tid == 1) for v in ns]))
    result, info = convert(path)
    assert info["kept_times"] == [0, 1] and result.startswith("repack failed: ") and "audio" in result, (result, info.get("proof"))
    assert round((info["proof"][1]["start"][1] - info["proof"][1]["start"][0]) * 1000) == 26, info["proof"]


@pytest.mark.parametrize("bf, rate", [(2, "100k"), (0, "2M")])
def test_the_audio_of_a_program_stream_starts_within_time_slack(tmp_path, bf, rate):
    """ffmpeg reads the stored PTS of each audio frame, so a copy keeps the audio's start against the video's to the
    tick. The proof holds it to TIME_SLACK. A copy with the video one frame (40 ms) late, or the audio one MP2 frame
    (26 ms) late, refuses. Within SYNC, 50 ms, both converted. The source with bf 2 has pictures that store no PTS."""
    path = ps(film_path(tmp_path), bf=bf, rate=rate)
    good = tmp_path / "good.mkv"
    subprocess.run(["mkvmerge", "-q", "--disable-lacing", "-o", str(good), str(path)], check=True)
    assert hook.prove(str(path), str(good), [], str(tmp_path))[0] is None
    for tid, ms in ((0, 40), (1, 26)):
        moved = tmp_path / f"moved-{tid}.mkv"
        subprocess.run(["mkvmerge", "-q", "--disable-lacing", "-o", str(moved), "--sync", f"{tid}:{ms}", str(good)], check=True)
        refused, rows = hook.prove(str(path), str(moved), [], str(tmp_path))
        assert refused and refused[1].startswith("stream audio 1 starts "), (refused, rows)


@pytest.mark.parametrize("jump, back", [(-0.25, 0.0), (0.25, 0.1)])
def test_an_mp2_pts_step_back_gets_no_kept_times(tmp_path, jump, back):
    """The MP2 PTS steps back at 3 s, or jumps forward at 3 s and steps back 100 ms at 4.5 s. ffmpeg's muxer moves each
    time that goes back to the time before it, so its read differs from the stored times there. ffprobe only demuxes,
    and its read shows the step back. The audio track gets no file, and the proof refuses. The jump alone would give a
    file of the moved times."""
    path = ps(film_path(tmp_path), jump=jump, back=back)
    a = pts(path, "a")
    assert any(y < x for x, y in zip(a, a[1:])), a
    got = hook.kept_times(str(path), hook.mkvmerge(str(path)), hook.ff_streams(str(path))[1], set(), str(tmp_path))
    assert got == ["--timestamps", f"0:{tmp_path / 'kept-0.txt'}"], got
    result, _ = convert(path)
    assert result.startswith("repack failed: the MKV would play the audio"), result


def test_a_plain_program_stream_converts_as_before(tmp_path):
    """Every picture stores its PTS, and the audio holds no jump. So only the video track gets a file."""
    path = ps(film_path(tmp_path), bf=0, rate="2M")
    assert None not in pts(path, "v")
    j, streams = hook.mkvmerge(str(path)), hook.ff_streams(str(path))[1]
    assert hook.kept_times(str(path), j, streams, set(), str(tmp_path)) == ["--timestamps", f"0:{tmp_path / 'kept-0.txt'}"]
    result, info = convert(path)
    assert result == "repacked" and info["kept_times"] == [0] and all(r["times"]["worst_ms"] <= 1.0 for r in info["proof"]), (result, info.get("proof"))


def test_a_track_pairs_with_its_stream_by_id(tmp_path):
    """A VOB holds an MP2 track with a PTS jump, then an AC-3 track in private stream 1. ffprobe lists the streams in
    that order, and mkvmerge lists the AC-3 track first. The file goes to the MP2 track, mkvmerge's track 2, one line
    per frame, with the jump."""
    path = tmp_path / "a.vob"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=160x120:rate=25:duration=6", "-f", "lavfi", "-i",
                    "sine=duration=6:sample_rate=48000", "-filter_complex", "[1:a]asplit[a][b];[b]asetpts=PTS+gte(T\\,3)*0.25/TB[c]",
                    "-map", "0:v", "-map", "[c]", "-map", "[a]", "-c:v", "mpeg2video", "-c:a:0", "mp2", "-c:a:1", "ac3", "-f", "vob", str(path)],
                   check=True)
    j = hook.mkvmerge(str(path))
    assert [t["codec"] for t in j["tracks"]] == ["MPEG-1/2", "AC-3", "MP2"], j["tracks"]
    got = hook.kept_times(str(path), j, hook.ff_streams(str(path))[1], set(), str(tmp_path))
    assert got == ["--timestamps", f"0:{tmp_path / 'kept-0.txt'}", "--timestamps", f"2:{tmp_path / 'kept-2.txt'}"], got
    lines = [float(x) for x in (tmp_path / "kept-2.txt").read_text().splitlines()[1:]]
    assert len(lines) == len(pts(path, "a")) and round(max(y - x for x, y in zip(lines, lines[1:])) - 24) == 250, lines[:3]


def test_a_track_pairs_with_the_stream_of_its_id_and_codec():
    """A TrueHD PID of a TS and its AC-3 core share the PID, so the AC-3 track pairs with the ac3 stream of that PID.
    In a program stream a track in private stream 1 pairs by its substream id, any other by 0x100 plus its stream id."""
    ts = {"container": {"type": "MPEG transport stream"}}
    streams = [{"index": 1, "id": "0x1100", "codec_name": "truehd"}, {"index": 2, "id": "0x1100", "codec_name": "ac3"}]
    assert [hook.track_stream(ts, {"codec": c, "properties": {"number": 0x1100}}, streams)["index"] for c in ("TrueHD", "AC-3")] == [1, 2]
    mpeg = {"container": {"type": "MPEG program stream"}}
    streams = [{"index": 1, "id": "0x1c0", "codec_name": "mp2"}, {"index": 2, "id": "0x80", "codec_name": "ac3"}]
    assert hook.track_stream(mpeg, {"codec": "MP2", "properties": {"stream_id": 0xc0}}, streams)["index"] == 1
    assert hook.track_stream(mpeg, {"codec": "AC-3", "properties": {"stream_id": 0xbd, "sub_stream_id": 0x80}}, streams)["index"] == 2


def test_an_mp2_pes_one_frame_low_keeps_its_times(tmp_path):
    """The MP2 PTS jumps 250 ms forward at 3 s, and the first PES after 4.5 s stores a PTS one MP2 frame (2351 ticks)
    low. The PES before it holds 3 frame starts, and ffmpeg's parser gives the first frame of the low PES the time of
    the frame before it. So both reads give two frames at one time, and no time goes back. 2.23.1 gave the track no
    file, and the copy played the audio 250 ms early. Now the track keeps its stored times."""
    path, low = ps(film_path(tmp_path), jump=0.25), []

    def blip(k, v):
        if v > 4.5 * 90000 and not low:
            low.append(k)
            return v - 2351
        return v
    restamp(path, 0xc0, blip)
    a = pts(path, "a")
    assert low and 0 in [y - x for x, y in zip(a, a[1:]) if None not in (x, y)] and None not in a and a == sorted(a), a
    result, info = convert(path)
    assert result == "repacked" and info["kept_times"] == [0, 1] and info["proof"][1]["times"]["worst_ms"] <= 1.0, (result, info.get("proof"))


@pytest.mark.parametrize("kept", [True, False])
def test_a_video_clock_off_the_frame_grid_keeps_its_times(tmp_path, monkeypatch, kept):
    """Every stored video PTS and DTS runs 600 ppm slow from the first one, as a muxer clock off the frame grid.
    mkvmerge 102 times the video of a program stream on an exact frame grid, so its copy showed the video up to 3.6 ms
    early, and the proof refused it. The video's kept times give each picture its stored time."""
    path, first = ps(film_path(tmp_path)), []
    restamp(path, 0xe0, lambda k, v: first.append(v) or v)
    restamp(path, 0xe0, lambda k, v: v + round((v - first[0]) * 600e-6))
    if not kept:
        monkeypatch.setattr(hook, "kept_times", lambda *a: [])
    result, info = convert(path)
    if not kept:
        assert result.startswith("repack failed: the MKV would show the video 4 ms out of sync with the audio"), result
        return
    assert result == "repacked" and info["kept_times"] == [0] and info["proof"][0]["times"]["paired"]["worst_ms"] <= 1.0, (result, info.get("proof"))


def test_video_lines_in_file_order_refuse(tmp_path, monkeypatch):
    """The video's kept times reach mkvmerge in file order, so the P and B pictures swap their times in the copy. The
    sorted check of the stored block times sees the same set of times and passes. The proof pairs each picture of the
    original with its block in file order too, and refuses."""
    path = ps(film_path(tmp_path))
    times = hook.packet_hashes(str(path), [0], {}, [], str(tmp_path), 600, genpts=True)[0][0]["times"]
    shown = sorted(range(len(times)), key=times.__getitem__)   # the place in the file of each picture, in display order
    real = hook.remux.v4_file
    monkeypatch.setattr(hook.remux, "v4_file", lambda folder, name, tid, ns: real(folder, name, tid, [ns[shown.index(k)] for k in range(len(ns))]
                                                                                    if tid == 0 else ns))
    result, info = convert(path)
    row = info["proof"][0]["times"]
    assert result.startswith("repack failed: the MKV would show the video 80 ms out of sync with the audio") and row["reread"]["worst_ms"] <= 1.0 \
        and row["paired"]["worst_ms"] == 80.0, (result, info.get("proof"))


def test_two_pictures_at_one_time_get_no_kept_times(tmp_path):
    """Every stored video time after 3.5 s steps back 3 frames. ffmpeg's muxer moves each decode time that goes back to
    the time before it, and a display time under it to it too. So its read gives two pictures at one time, and the
    times differ from the stored ones there. The video track gets no file."""
    path = restamp(ps(film_path(tmp_path)), 0xe0, lambda k, v: v - 10800 if v > 3.5 * 90000 else v)
    times = hook.packet_hashes(str(path), [0], {}, [], str(tmp_path), 600, genpts=True)[0][0]["times"]
    assert len(set(times)) < len(times), times
    assert hook.kept_times(str(path), hook.mkvmerge(str(path)), hook.ff_streams(str(path))[1], set(), str(tmp_path)) == []


SEQ, GOP, END = b"\x00\x00\x01\xb3", b"\x00\x00\x01\xb8", b"\x00\x00\x01\xb7"   # MPEG-1 video start codes


def repeated(folder, shape):
    """A program stream of 8 s at film_path(folder): MPEG-1 video at 29.97 fps that opens with its 12-byte sequence header
    twice and ends with a packet of a sequence header and an end code, and MP2. mkvmerge writes one of the two headers
    and drops the last packet. shape "open" opens with an open GOP (broken_link) whose 2 B-frames show before the
    I-frame, and the audio starts at the I-frame. shape "other" gives the first copy another bit rate, so the two
    headers differ. setts gives the first I-frame its display time and the last I-frame its PTS, which a read of the
    raw video lacks. -f dvd adds a navigation stream 0."""
    es, mp2, raw, path = folder / "open.m1v", folder / "a.mp2", folder / "rep.m1v", film_path(folder)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=352x240:rate=30000/1001:duration=8", "-c:v", "mpeg1video",
                    "-b:v", "1M", "-g", "15", "-bf", "2", "-flags", "-cgop", "-f", "mpeg1video", str(es)], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100:duration=8", "-c:a", "mp2",
                    "-b:a", "192k", str(mp2)], check=True)
    data = es.read_bytes()
    k = [i for i in range(len(data)) if data.startswith(SEQ, i)][2 if shape == "open" else 0]
    g = data.find(GOP, k)
    seq, cut = data[k:g], bytearray(data[k:])
    if shape == "open":
        cut[g - k + 7] |= 0x20   # broken_link 1
    first = bytes(seq[:8]) + bytes([seq[8] ^ 1]) + bytes(seq[9:]) if shape == "other" else seq
    raw.write_bytes(first + bytes(cut).removesuffix(END) + seq + END)
    n = subprocess.run(["ffmpeg", "-v", "error", "-fflags", "+genpts", "-r", "30000/1001", "-i", str(raw), "-map", "0:v", "-c", "copy", "-f", "framemd5",
                        "-"], capture_output=True, text=True, check=True).stdout.count("\n0,")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-fflags", "+genpts", "-r", "30000/1001", "-i", str(raw), "-itsoffset",
                    "0.1001" if shape == "open" else "0.0334", "-i", str(mp2), "-map", "0:v", "-map", "1:a", "-c", "copy", "-bsf:v",
                    f"setts=pts=if(eq(N\\,0)\\,PTS+{3 if shape == 'open' else 1}\\,if(eq(N\\,{n - 3})\\,DTS+2\\,PTS))", "-f", "dvd", str(path)], check=True)
    return path


@pytest.mark.parametrize("shape", ["closed", "open", "other", "changed", "short", "unread"])
def test_a_video_header_written_twice_names_the_cause_in_the_alert(tmp_path, monkeypatch, shape):
    """mkvmerge writes one of two equal sequence headers in packet 0 and drops the last packet, so the proof refuses
    the copy for its packet count. The row names the bytes of the header in header_repeat, and the alert names the
    repeated header in place of the counts. The open GOP also moves the video start in ffmpeg's read of the copy, and
    that refusal keeps its words. Two headers that differ keep the refusal's words. So does a copy whose second video
    packet differs, and a copy that lacks its last two video packets, each faked in the read of the copy. A read of
    packet 0 that fails names no cause, and the refusal keeps its words and its fields."""
    path = repeated(tmp_path, shape if shape in ("open", "other") else "closed")
    real = hook.packet_hashes

    def hashes(src, *a, **k):
        got = real(src, *a, **k)
        if src != str(path):
            x = got[0][min(got[0])]
            if shape == "changed":
                x["md5s"][16:32] = bytes(16)
            else:
                del x["md5s"][-16:]
                x["count"] -= 1
        return got

    def unread(*a, **k):
        raise RuntimeError("ffmpeg did not read the first packets of rep.mkv")
    if shape in ("changed", "short"):
        monkeypatch.setattr(hook, "packet_hashes", hashes)
    if shape == "unread":
        monkeypatch.setattr(hook, "packet_data", unread)
    result, info = convert(path)
    plain = shape not in ("closed", "open")
    video = info["proof"][0]
    assert result.startswith("repack failed: stream video 1 (mpeg1video) holds ") and \
        video["new_count"] == video["count"] - (2 if shape == "short" else 1), (result, video)
    assert video.get("header_repeat") == (None if plain else 12), video
    refusals = info["refusals"]
    assert len(refusals) == (2 if shape == "open" else 1), refusals
    finding = {"container": "MPEG program stream", "why": result.partition(": ")[2], "causes": hook.repack_causes(info["proof"]),
               **({"refusals": refusals} if len(refusals) > 1 else {})}
    said = [f"{refusals[0][0].upper()}{refusals[0][1:]}." if plain else
            "The MPEG file opens with its video settings written twice, and the MKV copy writes them once. AMG has no rule that proves such a copy "
            "matches."]
    said += ["Stream audio 2 starts +0.000 s from the video in the new file, +0.067 s in the original."] if shape == "open" else []
    assert hook.unmarked(hook.FINDINGS["repack"][1](finding, "done")) == " ".join(
        ["Couldn't convert the MPEG program stream file to MKV, so the original was kept.", *said])


HEAD = SEQ + bytes(range(8)) + b"\x11" * 64   # a sequence header with an intra matrix, 76 bytes
EXT = b"\x00\x00\x01\xb5\x14\x8a\x00\x01\x00\x00"   # a sequence extension of MPEG-2
PIC = GOP + b"\x00\x08\x00\x40" + b"\x00\x00\x01\x00\x00\x0f\xff\xf8" + b"\x00\x00\x01\x01" + b"\x55" * 40   # a GOP header and a picture


@pytest.mark.parametrize("old, new, size", [
    (HEAD + HEAD + PIC, HEAD + PIC, 76),
    (HEAD + EXT + HEAD + EXT + PIC, HEAD + EXT + PIC, 86),
    (HEAD + HEAD[:-1] + b"\x12" + PIC, HEAD[:-1] + b"\x12" + PIC, None),   # two other headers
    (HEAD + HEAD[:-1] + b"\x12" + PIC, HEAD + PIC, None),
    (HEAD + HEAD + PIC, PIC, None),   # both left out
    (HEAD + HEAD + PIC, HEAD + PIC[:-1] + b"\x56", None),   # a picture byte changed
    (HEAD + PIC, HEAD + PIC, None),   # one header
    (HEAD + PIC + HEAD + PIC, HEAD + PIC, None),   # the second copy holds a picture too
    (PIC, PIC[8:], None),   # no header
    (HEAD + HEAD + PIC, HEAD + HEAD + PIC, None),   # the same packet
])
def test_repeated_header_takes_only_one_equal_header_left_out(monkeypatch, old, new, size):
    """repeated_header() reads packet 0 of each file. It gives the header's size only when the new packet is the old
    one with one of two equal copies of a sequence header, with its extension, left out byte for byte."""
    monkeypatch.setattr(hook, "packet_data", lambda path, index, bsf, n, timeout: {"src": old, "tmp": new}[path])
    assert hook.repeated_header("src", "tmp", 0, 0, 1) == size


@pytest.mark.parametrize("error", [RuntimeError("ffmpeg did not read the first packets"), OSError(5, "Input/output error"),
                                   subprocess.TimeoutExpired(["ffmpeg"], 1)])
def test_repeated_header_names_no_cause_when_a_read_fails(monkeypatch, error):
    """A read of packet 0 that raises gives None, so prove() keeps its refusal."""
    def fail(*a, **k):
        raise error
    monkeypatch.setattr(hook, "packet_data", fail)
    assert hook.repeated_header("src", "tmp", 0, 0, 1) is None
