# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""The conversion of a file that is not Matroska into .mkv, and its import into the app."""
import collections, contextlib, datetime, fcntl, fractions, json, os, re, select, shutil, struct, subprocess, threading, time, urllib.parse, uuid

from . import apps, checks, config, content, decide, ff, logs, matroska, mp4, proof, regrab, remux, runner, store, subtitles, ts, vault


# The conversion of a file that is not Matroska into <base>.mkv (docs/design.md, "Conversion"). Every stream is proven at packet
# level before the original goes, the app takes the new file before the original is deleted, and nothing is kept.
HELD = b".convert-held"   # the end of the hidden name the original holds while the app takes the new file, see convert()
COMMAND_WAIT = 600        # seconds convert() waits for the app's ManualImport of the new file
RELINK_WAIT = 60          # seconds relink() reads the app's record again after the import, until it names the file
ON_OTHERS = "ffmpeg's MP4 start, on the other tracks"   # the rule of a track that moves later for another track's start, see mp4_sync()
START_MAX = 10            # seconds an AVI stream may start late and get --sync. One later start gives no stream --sync, see avi_sync()
# The frame loss of split_sync() is mkvmerge issue 6320, https://codeberg.org/mbunkus/mkvtoolnix/issues/6320
LAST_GOP = ("HEVC/H.265/MPEG-H", "MPEG-1/2")   # mkvmerge's video codecs that lose frames at the end when another MP4 track ends first, see split_sync()


def convert_captions(path, streams, folder, size, shift=0.0):
    """({ffprobe stream index: {path, name, charset, cues}} of the SubRip file each CEA-608 caption stream becomes, why
    none can, or None). ffmpeg reads the c608 track and writes SubRip, one read of the file and no video decode. The
    608 decoder gives each cue its start and end. -copyts keeps the times the file presents. Each time then moves by
    shift seconds, start_shift() of the tracks the remux keeps, so each cue sits where mkvmerge puts the video.
    Without -copyts, ffmpeg moved the cues by its own start of the file. That start counts a caption track that starts
    less than 1 s before the video. The text keeps its line breaks and loses the markup SubRip players show as text: ASS
    override tags such as {\\an7}, the hard spaces \\h and the Monospace font. A stream that gives no cue, or a read
    that fails, keeps the original."""
    out = {}
    for s in streams:
        f = os.path.join(folder, f"cc{s['index']}.srt")
        r = checks.run_bounded(["ionice", "-c3", "nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-copyts", "-i", path, "-map", f"0:{s['index']}",
                         "-c:s", "srt", "-f", "srt", f], max(600, size / proof.PROOF_RATE), use="convert.convert_captions", capture_output=True, text=True, errors="replace")
        raw, clean = "", lambda line: " ".join(re.sub(r"\{\\[^}]*\}|</?font[^>]*>", "", line).replace("\\h", " ").split())
        if r.returncode == 0:
            with contextlib.suppress(OSError), open(f, encoding="utf-8", errors="replace") as fh:
                raw = remux.srt_moved(fh.read(), {"rate": "1/1", "offset": -shift})
        text = "\n".join(clean(line) for line in raw.split("\n") if not line.strip() or clean(line))   # a markup-only line never splits a cue
        cues = proof.srt_cues(text)
        if not cues:
            return None, (f"the CEA-608 captions of stream {s['index']} give no text" +
                          (f", ffmpeg exited {r.returncode}: {config.mask(r.stderr.strip())[-150:]}" if r.returncode else ""))
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(text)
        out[s["index"]] = {"path": f, "name": proof.CC_NAME, "charset": "UTF-8", "cues": len(cues)}
    return out, None


def avi_heads(path):
    """[{type, scale, rate, start, size}] of each stream header (strh) of the AVI path, in file order, or [] for a file
    that is not RIFF AVI. ffmpeg numbers the streams in this order and skips a "pads" header, so the k-th entry is
    ffprobe stream k. type is the fourcc, such as b"vids" or b"auds", scale and rate are dwScale and dwRate, start is
    dwStart and size dwSampleSize. The header lies before the movi list, in the first MiB."""
    with open(path, "rb") as f:
        data = f.read(1 << 20)
    out, pos = [], 12
    if data[:4] != b"RIFF" or data[8:12] != b"AVI ":
        return out
    while pos + 8 <= len(data) and data[pos:pos + 4] + data[pos + 8:pos + 12] != b"LISTmovi":
        tag, n = data[pos:pos + 4], int.from_bytes(data[pos + 4:pos + 8], "little")
        if tag == b"strh" and n >= 48 and pos + 56 <= len(data) and data[pos + 8:pos + 12] != b"pads":
            out.append(dict(zip(("type", "scale", "rate", "start", "size"), struct.unpack_from("<4s16xIII12xI", data, pos + 8))))
        pos += 12 if tag == b"LIST" else 8 + n + (n & 1)   # into a list, or past a chunk
    return out


def avi_plain_start(head):
    """The start in seconds, start * scale / rate, of an entry of avi_heads() that is a plain video header: type
    b"vids", size 0, and a scale and a rate that are not 0. ffmpeg starts such a stream there and times each frame by
    its place in the index. Any other entry gives None, and so does a start after an hour, which ffmpeg reads as 0.
    ffmpeg reads the start of other header shapes in other ways, so their callers take ffmpeg's first packet instead."""
    plain = head.get("type") == b"vids" and not head["size"] and head["scale"] and head["rate"]
    return head["start"] * head["scale"] / head["rate"] if plain and head["start"] * head["scale"] <= 3600 * head["rate"] else None


def avi_sync(path, j, streams):
    """[{stream, track, ms}] of each video and audio track of the AVI path that starts from 1 ms to START_MAX seconds
    after 0. An AVI stream header can hold dwStart, the time the stream starts after the file's start, in the stream's
    own units. ffmpeg honours it, and mkvmerge starts every track at 0, so convert_cmd() gives mkvmerge the start back
    with --sync. ffprobe's stream start time can say 0 then. A video with a plain header takes its start from the
    header, see avi_plain_start(). Its first packet comes late when the video opens with empty chunks, and mkvmerge
    shows that frame from the start and every later frame at its time, see proof.empty_lead(). Audio, and a video with
    any other header or none, take the time of the first packet as ffmpeg reads it. stream names the ffprobe stream as
    prove() does, track is the mkvmerge track id, ms the start in milliseconds. The k-th video or audio track of j is
    the k-th stream of its kind in streams. A subtitle gets none, because its first packet is its first cue. Another
    container gets none, because mkvmerge reads an MP4 edit list and TS times itself. A count that differs, or a read
    that fails, gives none for that kind, and prove() decides. One video or audio start after START_MAX gives none to
    any stream, so the remux starts every track at 0 as before 2.11.2, and prove() decides."""
    if (j.get("container") or {}).get("type") != "AVI":
        return []
    try:
        heads = avi_heads(path)
    except OSError:
        heads = []
    out = []
    for kind in ("video", "audio"):
        ids = [t.get("id") for t in j.get("tracks") or [] if t.get("type") == kind]
        kin = [s for s in proof.media_streams(streams) if s.get("codec_type") == kind]
        for n, s in enumerate(kin):
            t = avi_plain_start(heads[s["index"]]) if kind == "video" and s["index"] < len(heads) else None
            try:
                if t is None:
                    r = checks.run_bounded(["ffprobe", "-v", "error", "-select_streams", str(s["index"]), "-show_entries", "packet=pts_time,dts_time",
                                            "-read_intervals", "%+#1", "-of", "json", path], 120, use="convert.avi_sync", capture_output=True,
                                           text=True, errors="replace")
                    p = (ff.loads(r, "{}").get("packets") or [{}])[0] if r.returncode == 0 else {}
                    t = float(p.get("pts_time") or p.get("dts_time") or 0)   # AVI video with B-frames has a decode time only
            except (subprocess.TimeoutExpired, ValueError):
                continue
            if t > START_MAX:
                return []
            if t >= 0.001 and len(ids) == len(kin):
                out.append({"stream": f"{kind} {s['index']}", "track": ids[n], "ms": round(t * 1000)})
    return out


def mp4_sync(path, j, streams, skip=()):
    """[{stream, track, ms, rule}] of each track of the MP4 path that takes --sync for ffmpeg's start rule, see
    mp4.ffmpeg_lead(). AMG's reference for an MP4 is the timeline of ffmpeg-based players, and mkvmerge 102 presents
    the edit list as written. So convert_cmd() gives mkvmerge the rule's move of each video track with --sync, in whole
    ms, see proof.start_plan(). Its rule is "ffmpeg's MP4 start", and ms is below 0. mkvmerge starts the file at the
    earliest sample it keeps, see start_shift(), and drops a sample that --sync moves before that start. When a move
    would put a video sample there, as when the edit list hides the first keyframe, every track the remux keeps moves
    later by the largest move. That is the base, see start_base(). So the video with that move takes none, and each
    other track keeps its move against it. A track with no move of its own gets the rule ON_OTHERS. prove() checks the
    move of each track against the others. skip holds the ffprobe indexes of the tracks the remux leaves out, as for
    start_shift(). stream names the ffprobe stream as prove() does, and track is the mkvmerge track id. The k-th video
    track of j is the k-th video stream of streams. Each other track pairs with the stream whose id names its track_ID,
    and a stream with no track gets none. A count that differs, or a read that fails, gives none, and prove() decides."""
    if (j.get("container") or {}).get("type") != "MP4/QuickTime":
        return []
    ids = [t.get("id") for t in j.get("tracks") or [] if t.get("type") == "video"]
    ff = [s for s in proof.media_streams(streams) if s.get("codec_type") == "video"]
    try:
        r = mp4.samples(path)
    except OSError:
        return []
    tracks = {t["id"]: t for t in r["tracks"]}
    if r["error"] or len(ids) != len(ff):
        return []
    got = [(n, tracks.get(int(s.get("id") or "0", 16))) for n, s in enumerate(ff)]
    out = [{"stream": f"video {ff[n]['index']}", "track": ids[n], "ms": proof.start_plan(t["shift"]), "rule": "ffmpeg's MP4 start"}
           for n, t in got if t and proof.start_plan(t["shift"])]
    lo = round(-start_shift(path, streams, skip) * 1e9)   # the file start, on the edit list's line
    first = lambda t: min((x + t["shift"] for x, f in zip(t["time"], t["full"]) if f), default=lo)   # as mkvmerge times it
    if not any(t and proof.start_plan(t["shift"]) and first(t) + proof.start_plan(t["shift"]) * 1000000 < lo for _, t in got):
        return out
    base, own = -min(x["ms"] for x in out), {x["track"]: x["ms"] for x in out}
    video, number = {s["index"]: ids[n] for n, s in enumerate(ff)}, {(t.get("properties") or {}).get("number"): t.get("id") for t in j.get("tracks") or []}
    out = []
    for s in [s for s in proof.media_streams(streams) if s["index"] not in skip]:
        i = video[s["index"]] if s["index"] in video else number.get(int(s.get("id") or "0", 16))
        if i is not None and own.get(i, 0) + base:
            out.append({"stream": f"{s['codec_type']} {s['index']}", "track": i, "ms": own.get(i, 0) + base, "rule": "ffmpeg's MP4 start" if i in own else ON_OTHERS})
    return out


def start_base(sync):
    """The ms by which mp4_sync() moves the tracks with the rule ON_OTHERS later, or 0. A --timestamps line, the input
    of the other tracks of a split and the text the conversion times from the MP4 take it too, so they keep their place
    against those tracks."""
    return next((x["ms"] for x in sync if x.get("rule") == ON_OTHERS), 0)


def split_sync(path, j, streams, skip):
    """({mkvmerge track id: --sync ms} of each video track, the --sync ms of the other tracks) when the MP4 path holds a
    video track of a LAST_GOP codec, else None (docs/design.md, "Conversion"). convert_cmd() then reads each video track
    from its own input of path and the other tracks from one more. mkvmerge's MP4 reader flushes every track of its
    input when one track ends, and the HEVC and MPEG-1/2 packetizers flush only once. So when another track ends first,
    such as a subtitle track, the video loses frames at its end. HEVC loses every frame after its last keyframe, and
    that keyframe too when the other track ends before the GOP that leads up to it. MPEG-1/2 loses more. skip holds
    the ffprobe indexes of the tracks the remux leaves out, as for start_shift(). The k-th video track of j
    is the k-th video stream of streams. A count that differs gives None, and prove() decides. A start that
    start_shift() cannot tell gives None too."""
    if (j.get("container") or {}).get("type") != "MP4/QuickTime":
        return None
    video = [t.get("id") for t in j.get("tracks") or [] if t.get("type") == "video"]
    ff = [s["index"] for s in proof.media_streams(streams) if s.get("codec_type") == "video"]
    if not any(t.get("codec") in LAST_GOP for t in j.get("tracks") or [] if t.get("type") == "video") or len(video) != len(ff):
        return None
    every = {s["index"] for s in proof.media_streams(streams)}
    # mkvmerge starts each input at the earliest packet of the tracks it reads from it. One input moves every track by
    # g = start_shift(path, streams, skip), and an input that holds only some tracks moves them by s, start_shift() of
    # those tracks. So each of them gets --sync of (g - s) * 1000 ms, which is never below 0.
    shift = lambda own: start_shift(path, streams, (every - own) | set(skip), split=True)
    g, s = start_shift(path, streams, skip, split=True), [shift({i}) for i in ff] + [shift(every - set(ff))]
    if g is None or None in s:
        return None
    ms = [round((g - x) * 1000) for x in s]
    return dict(zip(video, ms)), ms[-1]


def sub_streams(j, streams):
    """(the ffprobe subtitle streams of streams, whether the k-th of them is the k-th subtitle track of the mkvmerge -J
    probe j). mkvmerge lists no track for a CEA-608 caption stream, so those streams are left out. The pairing holds
    only when the counts match."""
    subs = [s for s in proof.media_streams(streams) if s.get("codec_type") == "subtitle" and s.get("codec_name") not in proof.CAPTIONS]
    return subs, len(subs) == len([t for t in j.get("tracks") or [] if t.get("type") == "subtitles"])


def broken_tracks(path, j, streams):
    """{place: {stream, id, lang, cues}} of each MP4 timed-text track with a packet whose text is not valid UTF-8
    (docs/design.md, "Conversion"). MP4 timed text must be UTF-8, so every player shows such a track as
    garbage. convert() removes it and keeps its bytes beside the new file, see remux.broken_plan(). place is the track's
    place among the subtitles, s1 for the first, stream its ffprobe index, id its mkvmerge track id, lang its language
    tag and cues the packets of proof.timed_packets(). A failed read raises, and the proof decides."""
    subs, paired = sub_streams(j, streams)
    tracks = [t for t in j.get("tracks") or [] if t.get("type") == "subtitles"]
    tt = [s for s in subs if s.get("codec_name") in proof.TIMED_TEXT] if paired else []
    if not tt:
        return {}
    read, out = proof.timed_packets(path, [s["index"] for s in tt], streams), {}
    for s in tt:
        if not all(proof.utf8(t) for _, _, t in read[s["index"]]):
            t = tracks[subs.index(s)]
            out[f"s{subs.index(s) + 1}"] = {"stream": s["index"], "id": t.get("id"), "lang": decide.track_tag(t.get("properties") or {}),
                                            "cues": read[s["index"]]}
    return out


def vobsub_unsized(j, streams):
    """Why the MP4 that j describes cannot convert because of a VobSub track with no picture size, or None
    (docs/design.md, "Conversion"). mkvmerge writes the size of the track header into the VobSub header of the MKV.
    A width or a height of 0 gives such a size, as "size: 0x90", and ffmpeg then opens no decoder for the track, so
    ffprobe reads no stream of the new file. ffprobe gives such a track of the MP4 no width and no height. A track goes
    by its number among the subtitle tracks, see sub_streams(), so the reason names no number when the pairing fails.
    convert() refuses before the remux."""
    if (j.get("container") or {}).get("type") != "MP4/QuickTime":
        return None
    subs, paired = sub_streams(j, streams)
    bad = [str(n) for n, s in enumerate(subs, 1) if s.get("codec_name") == "dvd_subtitle" and not (s.get("width") and s.get("height"))]
    if not bad:
        return None
    many = len(bad) > 1
    if not paired:
        return (f"{len(bad) if many else 'a'} VobSub track{'s' * many} {'have' if many else 'has'} no picture size, and ffmpeg can't read such "
                "a track in an MKV")
    return (f"subtitle track{'s' * many} {' and '.join([', '.join(bad[:-1]), bad[-1]] if many else bad)} {'are' if many else 'is'} VobSub with no "
            f"picture size, and ffmpeg can't read such a track in an MKV")


# The plain name of an AVI audio format by its format tag, for the formats mkvmerge's AVI reader refuses
AVI_AUDIO = {0x06: "A-law", 0x07: "mu-law", 0x22: "TrueSpeech", 0x31: "GSM", 0x42: "G.723.1", 0x75: "Voxware", 0x270: "ATRAC3",
             0x28f: "G.722", 0x401: "Intel Music Coder", 0x402: "Indeo", 0xf1ac: "FLAC",
             **dict.fromkeys((0x02, 0x10, 0x11, 0x20, 0x45, 0x61, 0x62, 0x200), "ADPCM"), **dict.fromkeys((0x57, 0x58), "AMR"),
             **dict.fromkeys((0x0a, 0x160, 0x161, 0x162, 0x163), "WMA")}


def unread_audio(j):
    """[{track, codec, tag}] of each audio track of the AVI file that j describes whose format mkvmerge cannot read
    (docs/design.md, "Conversion"). mkvmerge -J names such a codec "unsupported (0x0161)", and a remux of the file
    exits 2. track is its number among the audio tracks, codec its name in AVI_AUDIO or None, and tag its format tag.
    convert() refuses before the remux."""
    if (j.get("container") or {}).get("type") != "AVI":
        return []
    audio = [t.get("codec") or "" for t in j.get("tracks") or [] if t.get("type") == "audio"]
    return [{"track": n, "codec": AVI_AUDIO.get(int(m[1], 16)), "tag": m[1]} for n, c in enumerate(audio, 1)
            if (m := re.fullmatch(r"unsupported \((0x[0-9a-f]+)\)", c))]


def cut_lead(t):
    """The indexes of the samples of the mp4.samples() track t that an edit cuts before its first shown sample, where
    the edit starts."""
    first = min((x for x, g in zip(t["time"], t["tag"]) if g != mp4.CUT), default=0)
    return [k for k, (x, g) in enumerate(zip(t["time"], t["tag"])) if g == mp4.CUT and x < first]


def start_shift(path, streams, skip, split=False):
    """The seconds mkvmerge moves each track of the MP4 path by: it starts the file at the earliest sample of the tracks
    it keeps, before 0 or after it, as an AAC priming edit puts the first audio samples before 0. Those are the media
    streams but the caption tracks and the ffprobe indexes in skip, the tracks the remux leaves out. A timed-text track
    counts with its first sample, which may hold no text. The times are the presentation times of the sample tables
    and the edit list as mkvmerge reads them, without ffmpeg's start rule, see mp4.track(). ffprobe names each stream's track_ID in its id. A read that fails moves
    nothing, and the proof decides. With split, as split_sync() asks, a start it cannot tell gives None. That is a
    read that fails, no sample of those tracks, or a sample before 0 that the edit list cuts and that is not AAC
    priming (docs/design.md, "Conversion")."""
    keep = [s for s in proof.media_streams(streams) if s.get("codec_name") not in proof.CAPTIONS and s["index"] not in skip]
    try:
        r = mp4.samples(path)
    except OSError:
        r = {"error": "no read"}
    tracks = {t["id"]: t for t in r.get("tracks") or []}
    got = [tracks.get(int(s.get("id") or "0", 16)) for s in keep] if not r["error"] else [None]
    if None in got:
        return None if split else 0
    # An AAC priming edit cuts audio samples that end at 0 s or before and start less than 1 s before it. mkvmerge and
    # ffmpeg time those on the edit's line. Any other sample an edit cuts before its start, mkvmerge keeps or times by
    # its own rules, so with split the start is not known. An empty edit moves a priming sample past 0, and mkvmerge
    # then drops it.
    priming = lambda t, k: t["kind"] == "audio" and -1e9 < t["time"][k] and t["time"][k] + t["dur"][k] < 1e6
    times = [t["time"][k] + t["shift"] for t in got for k in range(len(t["time"])) if t["full"][k]]   # as mkvmerge times them
    if split and keep and (not times or any(not priming(t, k) for t in got for k in cut_lead(t))):
        return None
    return -min(times, default=0) / 1e9


def plays_on(times):
    """Whether mkvmerge 102 plays an audio track on: a frame of times, in ns in file order, is not later than the frame
    before it. mkvmerge then times it one frame after that frame, and the new file plays the rest of the track late."""
    return any(b <= a for a, b in zip(times, times[1:]))


def kept_times(path, j, streams, skip, folder):
    """The mkvmerge options that keep the stored time of each audio frame of the MP4, TS or MPEG-PS path, and of each
    picture of the MPEG-PS path (docs/design.md, "Kept audio times" and "Kept video times"). The times come from
    mp4.samples() or ts.frames(), as the proof reads them. Each audio track that plays_on() marks gets a v4 timestamps
    file in folder, one line per frame with data in file order, and --timestamps gives it to mkvmerge. A line is the
    frame's time less the file start, the earliest time of the tracks the remux keeps, which mkvmerge moves to 0. For an MP4 that is
    start_shift(), with each video track as mkvmerge presents it, before ffmpeg's start rule. For a TS it is the
    earliest time of a kept PID. mkvmerge applies no --sync to a track with --timestamps, so each line of an MP4 adds
    start_base() of mp4_sync(). skip holds the ffprobe indexes of the tracks the remux leaves out. mkvmerge numbers
    each track of j by its track_ID or PID, as ffprobe's id does, and the AC-3 core of a TrueHD PID by that PID, see proof.ts_places(). A PCM track, a track with an empty frame
    or a time that is not known, a read that fails and a start that is not known get no file. mkvmerge times them,
    and prove() decides. An MPEG program stream has no reader. Its times come from the proof's read of the original,
    packet_hashes() with genpts, and its file start is the earliest time of a kept stream in that read. mkvmerge 102
    writes the audio of a program stream with no gaps. So an audio track gets a file when a frame of that read starts
    more than TIME_SLACK after the end of the frame before. ffmpeg's muxer moves a time that goes back to the time before
    it, so an audio track whose times go back in proof.packet_places(), which only demuxes, gets none. Two frames at one
    time keep their times in both reads, as a PES whose PTS is one frame low gives them, so such a track gets a file.
    mkvmerge 102 times the video of a program stream on an exact frame grid, and a stored clock can run a few ticks a
    second off that grid. So each video track gets a file too, with the times of the same read in display order, as
    mkvmerge gives the k-th line to the k-th picture it shows. Two pictures at one time in that read mark a time that
    ffmpeg's muxer moved, so such a track gets none. Each track pairs with its stream by track_stream(). Another
    container gets none."""
    if (j.get("container") or {}).get("type") == "MPEG program stream":
        keep = [s for s in proof.media_streams(streams) if s["index"] not in skip]
        timeout = max(600, os.path.getsize(path) / proof.PROOF_RATE)
        try:
            got = proof.packet_hashes(path, [s["index"] for s in keep], {}, [], folder, timeout, genpts=True)[0]
            demuxed = proof.packet_places(path, folder, timeout)
        except (RuntimeError, OSError, subprocess.TimeoutExpired):   # the proof's read fails too, and decides
            return []
        lo = min((v for t in got.values() for v in t["times"] if v is not None), default=None)
        args = []
        for x in j.get("tracks") or [] if lo is not None else ():
            t = got.get(s["index"]) if (s := track_stream(j, x, keep)) else None
            if not t or t["empty"] or None in t["times"]:
                continue
            ns = [round((v - lo) * 1e9) for v in t["times"]]
            d = (demuxed.get(s["index"]) or ((),))[0]
            if x.get("type") == "video" and len(set(ns)) == len(ns):
                args += remux.v4_file(folder, f"kept-{x['id']}.txt", x["id"], sorted(ns))   # the k-th line goes to the k-th picture shown
            # b >= a is False for a time that goes back, and for one that is not known (NaN)
            elif x.get("type") == "audio" and not (x.get("codec") or "").startswith("PCM") and len(d) == len(ns) \
                    and all(b >= a for a, b in zip(d, d[1:])) and any(b - e > proof.TIME_SLACK for e, b in zip(t["ends"], t["times"][1:])):
                args += remux.v4_file(folder, f"kept-{x['id']}.txt", x["id"], ns)
        return args
    mov = (j.get("container") or {}).get("type") == "MP4/QuickTime"
    if not mov and (j.get("container") or {}).get("type") != "MPEG transport stream":
        return []
    try:
        r = mp4.samples(path) if mov else ts.frames(path)
    except Exception:   # a reader that fails, as on a cut box header, see proof.mp4_places()
        return []
    if r["error"]:
        return []
    tracks = {t["id" if mov else "pid"]: t for t in r["tracks"]}
    read = lambda n, ac3: (t["core"] if ac3 and (t := tracks.get(n) or {}).get("core") else tracks.get(n))
    if mov:
        start = start_shift(path, streams, skip, split=True)
        lo = None if start is None else round(-start * 1e9)
    else:
        keep = [s for s in proof.media_streams(streams) if s["index"] not in skip]
        lo = min((x for s in keep if (t := read(int(s.get("id") or "0", 16), s.get("codec_name") == "ac3"))
                  for x, f in zip(t["time"], t["full"]) if f and x != matroska.NONE), default=None)
    late, args = start_base(mp4_sync(path, j, streams, skip)) * 1000000 if mov and lo is not None else 0, []
    for x in [x for x in j.get("tracks") or [] if x.get("type") == "audio"] if lo is not None else ():
        t = read((x.get("properties") or {}).get("number"), x.get("codec") == "AC-3")
        # A time that is not known, matroska.NONE, lies before every start. After an empty edit mkvmerge drops a cut
        # sample before the first shown one, see cut_lead(), so the lines would not pair with its frames. It keeps a cut
        # sample at the end.
        if not t or (x.get("codec") or "").startswith("PCM") or 0 in t["full"] or not plays_on(t["time"]) or min(t["time"]) < lo \
                or mov and any(mt == -1 for _, mt, _ in t["edits"] or ()) and cut_lead(t):
            continue
        args += remux.v4_file(folder, f"kept-{x['id']}.txt", x["id"], (v - lo + late for v in t["time"]))
    return args


def display_dims(path, j, streams):
    """{mkvmerge track id: "WxH"} of the --display-dimensions that keep the display shape of each video track of path,
    which j describes (docs/design.md, "Display shape"). Each track pairs with its stream by track_stream(). H is the
    picture height, and W the display width at that height in whole pixels, rounded half up. mkvmerge writes the shape
    of a bitstream at the picture height too, 853x480 for 720x480 at 16:9. So the copy holds proof.display_shape() of
    the stream within half a pixel, and a size that mkvmerge 102 writes anyway gives the same MKV.

    An MPEG-1 sequence header stores the shape as a pel aspect ratio, and mkvmerge 102 never reads it. It writes the
    picture size as the display size, and a program stream or a TS stores no shape of its own. So an MPEG-1 track of a
    program stream or a TS gets a size when its shape differs from the picture's by 1 pixel or more of display width,
    as proof.shape_fault() tells them apart. ffprobe reads the shape of an MP4 or QuickTime track from its pasp box,
    and mkvmerge 102 never reads pasp. It writes the width and height of the track's tkhd box, rounded half up to whole
    pixels, or the picture size when tkhd holds 0. ffmpeg writes tkhd at the picture size in a MOV. So an MP4 or MOV
    track gets a size when that tkhd shape differs from the stream's by 1 pixel or more. A non-square shape that an
    H.264, MPEG-2 or MPEG-4 part 2 bitstream states wins over tkhd, and the --display-dimensions win over both. They
    change no packet. A track whose tkhd shape matches pasp gets none, also when its bitstream states another shape.
    mkvmerge then writes the bitstream shape, and prove() refuses the copy, as for an MP4 with a pasp of 1:1 beside a
    VUI of 32:27. A file whose sample tables do not read gets none, and prove() decides. mkvmerge 102 keeps the shape
    of every other source, and prove() refuses a copy that loses it."""
    c = (j.get("container") or {}).get("type")
    if c == "MP4/QuickTime":
        try:
            r = mp4.samples(path)
        except Exception:   # a reader that fails, as on a cut box header, see proof.mp4_places()
            return {}
        # {track_ID: the tkhd size in whole pixels, its 16.16 value rounded half up as mkvmerge 102 does}. mkvmerge numbers
        # an MP4 track by its track_ID.
        made = {} if r["error"] else {t["id"]: [(v + 0x8000) >> 16 for v in t["display"]] for t in r["tracks"]}
    elif c not in ("MPEG program stream", "MPEG transport stream"):
        return {}
    out = {}
    for x in [x for x in j.get("tracks") or [] if x.get("type") == "video"]:
        if not (r := proof.display_shape(s) if (s := track_stream(j, x, streams)) else None):
            continue
        picture = fractions.Fraction(s["width"], s["height"])
        if c != "MP4/QuickTime":   # the shape that mkvmerge writes
            mkv = picture if s.get("codec_name") == "mpeg1video" else r
        elif (size := made.get((x.get("properties") or {}).get("number"))) is None:   # no tkhd read
            continue
        else:
            mkv = fractions.Fraction(*size) if all(size) else picture
        if abs(r - mkv) * s["height"] >= 1:
            out[x["id"]] = f"{int(r * s['height'] + fractions.Fraction(1, 2))}x{s['height']}"
    return out


def track_stream(j, x, streams):
    """The stream of streams, ffprobe's list, that holds the track x of j, mkvmerge -J of the same MP4, TS or MPEG
    program stream, or None. mkvmerge numbers a track of an MP4 or TS by its track_ID or PID, as ffprobe's id does, and
    the AC-3 core of a TrueHD PID by that PID too, see proof.ts_places(). So an AC-3 track pairs with the ac3 stream of
    its id. In a program stream mkvmerge names the stream id, and the substream id in private stream 1. ffprobe's id
    is that substream id, else 0x100 plus the stream id."""
    p = x.get("properties") or {}
    if (j.get("container") or {}).get("type") == "MPEG program stream":
        n = p["sub_stream_id"] if p.get("sub_stream_id") is not None else 0x100 | (p.get("stream_id") or 0)
    else:
        n = p.get("number")
    return next((s for s in streams if int(s.get("id") or "0", 16) == n and (s.get("codec_name") == "ac3") == (x.get("codec") == "AC-3")), None)


def convert_cmd(src, tmp, j, subs, streams=None, captions=(), drop=(), sync=(), split=None, times=(), dims=None):
    """The remux of src, its captions and its sidecars subs into tmp. mkvmerge keeps the track order and every track it
    reads but the subtitle track ids in drop, then adds each caption SubRip of convert_captions() as "English (CC)",
    then the sidecars. With drop, -s names the subtitle tracks that stay, or -S keeps none. A sidecar with new times
    goes in from its "mux" file. sync holds the AVI stream starts of avi_sync(), which mkvmerge gets as --sync. Since
    100.0 mkvmerge reads the name of an MP4 track, and gives the last one to each later track with none. So each track
    of an MP4 gets its name from j, or an empty one, with --track-name. Other containers get none, as mkvmerge trims
    the spaces at the ends of a --track-name value. A container mkvmerge cannot read (ASF) goes through ffmpeg -c copy
    -copyinkf instead, with streams, its ffprobe streams, and never a new encode. -copyinkf keeps the frames before the
    first keyframe, which the proof reads. The ffmpeg path takes no sidecar and no caption. split holds the --sync of
    split_sync(). Each video track of src then comes from its own input of src, and the other tracks of src from one
    more, which alone gives the chapters, the tags and the attachments. times holds the --timestamps options of the
    audio tracks of src: remux.planned_args() for a Matroska src, kept_times() for any other src. With split, they go
    to the input of the other tracks. For a Matroska src remux.KEEP_PACKETS keeps each packet, as a remux does. dims
    maps a video track id to the --display-dimensions of display_dims(). With split, they go to the input of that video
    track."""
    nice = ["ionice", "-c3", "nice", "-n", "19"]
    if streams is not None:   # no sidecar: they keep the base name, so the player still finds them beside the new file
        return nice + ["ffmpeg", "-nostdin", "-y", "-v", "error", "-i", src] + [a for s in proof.media_streams(streams) for a in ("-map", f"0:{s['index']}")] \
            + ["-c", "copy", "-copyinkf", "-f", "matroska", tmp]   # the frames before the first keyframe too
    ids = [t.get("id") for t in j.get("tracks") or [] if t.get("id") not in drop]
    extra = len(captions) + len(subs)
    own, rest_ms = split or ({}, 0)
    at, n0 = {v: k for k, v in enumerate(own)}, len(own)   # the input of each video track of split, and of the other tracks of src
    order = ["--track-order", ",".join([f"{at.get(i, n0)}:{i}" for i in ids] + [f"{n + n0}:0" for n in range(1, extra + 1)])] \
        if ids and None not in ids else []
    mp4 = (j.get("container") or {}).get("type") == "MP4/QuickTime"
    names = [a for t in j.get("tracks") or [] if mp4 and t.get("id") is not None and t["id"] not in drop
             for a in ("--track-name", f"{t['id']}:{(t.get('properties') or {}).get('track_name') or ''}")]
    kept = [str(t["id"]) for t in j.get("tracks") or [] if t.get("type") == "subtitles" and t.get("id") not in (None, *drop)]
    skip = (["-s", ",".join(kept)] if kept else ["-S"]) if drop else []   # mkvmerge 92 and 102 warn of each id of -s !N in an MP4
    keep = remux.KEEP_PACKETS if (j.get("container") or {}).get("type") == "Matroska" else ()
    argv = nice + ["mkvmerge", "-q", "--disable-lacing", *keep, "-o", tmp, *order]   # each frame its own block, with its own stored time
    shape = lambda keep: [a for i, d in (dims or {}).items() if i in keep for a in ("--display-dimensions", f"{i}:{d}")]
    if own:
        pick = lambda keep: [a for p in zip(names[::2], names[1::2]) if int(p[1].partition(":")[0]) in keep for a in p]   # their --track-name
        for v, ms in own.items():
            argv += [*pick({v}), *shape({v}), "--sync", f"{v}:{ms}", "-d", str(v), "-A", "-S", "-B", "-M", "--no-chapters", "--no-global-tags", src]
        rest = [i for i in ids if i not in own]
        argv += [*pick(set(rest)), *[a for i in rest if rest_ms for a in ("--sync", f"{i}:{rest_ms}")], *skip, *times, "-D", src]
    else:
        argv += [*names, *skip, *[a for x in sync for a in ("--sync", f"{x['track']}:{x['ms']}")], *times, *shape(ids), src]
    for c in captions:
        argv += ["--language", "0:en", "--track-name", f"0:{proof.CC_NAME}", "--sub-charset", "0:UTF-8", "--default-track-flag", "0:0",
                 "--forced-display-flag", "0:0", c["path"]]
    for s in subs:
        argv += ["--language", f"0:{s['lang']}", "--sub-charset", f"0:{s['charset']}", "--default-track-flag", "0:0"]
        argv += [a for f in s["flags"] for a in (f, "0:1")] + [s.get("mux") or s["path"]]
    return argv


def convert_subs(path, j, streams, subs, dur, apply, folder, info, known=(), broken=(), ready=None):
    """The subtitle match check of a conversion (docs/design.md, "Subtitle match"). It checks each sidecar in subs and
    each built-in text track, in a SUB_ROLES role and in the language of a main audio track, against the audio. A
    forced sidecar under forced_flag_events cues a minute is never checked, see subtitles.side_checked(). Returns (the
    sidecars to mux, [(mkvmerge track id, ffprobe stream index)] of the tracks to leave out). info gets the results in
    subcheck and what changed.

    A denser forced sidecar gets the verdict of subtitles.forced_sides(), as one beside a Matroska file does
    (docs/design.md, "Forced sidecars"). Of the built-in tracks, only those read here count as a full subtitle. The
    plain sidecars in subs count too. One whose words match and that holds FORCED_SHARE of such a subtitle is muxed
    with no forced flag, and info["sidecars_unforced"] names it. One under that share is muxed as before, with its flag and times. So is one beside a text track of its language
    that is not read, as one that does not pair, one that is broken, or one whose read fails. So is one whose words do
    not match, see subtitles.sub_held().

    A sidecar that does not match is not muxed. On apply it gets a name no player reads beside the file,
    <base>.<lang>.mismatch.srt.txt, see subtitles.side_plan(), and entry "to" names it. With every name taken it moves
    into originals_root() as a kept original. With KEEP_ORIGINALS_DAYS 0, or no place to keep it, it stays beside the
    file. A built-in track that does not match is
    left out of the remux, and convert() keeps the original. With no place to keep it the track stays in. A sidecar whose times need a fix is kept the same way, and its text with new times goes in
    the remux. A built-in track whose times need a fix gets them after the conversion, from the check of the new
    Matroska file, which reads the same windows and the words carried over, see process(). known holds the item's
    original languages for sub_hold(). A mismatch whose windows speak another language is unknown, see
    subtitles.sub_spoken(), as is one that another audio track of its language matches, see subtitles.sub_others(). A built-in track whose text the read keeps stays in the remux, see
    subtitles.tag_read(). broken holds the ffprobe indexes of the tracks of broken_tracks(), which the remux removes,
    so the check leaves them out. ready(verdicts) runs before the first move, see convert()."""
    if dur < config.SUB_MIN_SECONDS or not checks.lid_ready():
        return subs, []
    ts = decide.classify(j)
    audio = subtitles.sub_audio(ts)
    items, (text, paired) = {}, sub_streams(j, streams)
    ids = [t.get("id") for t in j.get("tracks") or [] if t.get("type") == "subtitles"]
    c = j.get("container") or {}   # mkvmerge gives no duration for an MP4, and the hearing needs one, so ffprobe's goes in
    timed = j if decide.duration(j) else dict(j, container=dict(c, properties=dict(c.get("properties") or {}, duration=round(dur * 1e9))))
    for s in subs:
        lang = subtitles.side_code(s)
        k = decide.lang_key(lang)
        if k in audio and subtitles.side_checked(s, decide.duration(timed)) and subtitles.spaced(lang):
            items[s["name"]] = (lang, audio[k], subtitles.item_cues(s, decide.duration(timed)))
    for n, t in enumerate(t for t in ts if t["kind"] == "s"):
        x = text[n] if paired else None
        k = decide.lang_key(t["lang"])
        if x and x["index"] not in broken and x.get("codec_name") in ("subrip", "ass", "ssa", "webvtt", "mov_text") and t["role"] in config.SUB_ROLES \
                and k in audio and subtitles.spaced(t["lang"]):
            r = checks.run_bounded(["ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", f"0:{x['index']}", "-c:s", "srt", "-f", "srt", "-"],
                            600, use="convert.convert_subs", capture_output=True, text=True, errors="replace")
            items[t["pos"]] = (t["lang"], audio[k], [(a / 1000, b / 1000, c) for a, b, c in (proof.srt_cues(r.stdout) if r.returncode == 0 else [])])
    if not items:
        return subs, []
    got = info["subcheck"] = subtitles.sub_judged(path, timed, items, ts, known)
    # The 0.9 rule takes the tracks read above, so it never reads the source as Matroska. A track the pairing or a broken
    # read kept out holds no lines, as one that ffmpeg did not read, so it holds a forced sidecar of its language.
    unread = {t["pos"]: (t["lang"], None, []) for n, t in enumerate(t for t in ts if t["kind"] == "s")
              if t["pos"] not in items and t["role"] in config.SUB_ROLES and (not paired or text[n]["index"] in broken)}
    full = subtitles.forced_sides(path, timed, {"tracks": [t for t in ts if t["kind"] != "s" or t["pos"] in items or t["pos"] in unread]}, got,
                                  {**unread, **items}, {s["name"]: s for s in subs})
    if ready:
        ready(got)
    keep, planned = [], []   # planned: the new names of the sidecars before, see subtitles.side_plan()
    for s in subs:
        r = got.get(s["name"]) or {}
        fix = (r.get("timing") or {}).get("fix")
        if r.get("verdict") == "mismatch" or (fix and apply):
            why = vault.keep_why(s["path"])
        if r.get("verdict") == "mismatch":   # rather no subtitle than a wrong one
            entry = {"name": s["name"], "why": r["why"]}
            info.setdefault("sidecars_unmatched", []).append(entry)
            try:
                if b := subtitles.side_plan(s, path, planned):   # a name no player reads beside the video, else the move
                    entry["to"] = os.path.basename(b["sidecar"])
                    planned.append(b["sidecar"])
                if why and (apply or config.CFG.keep_days): raise OSError(why)   # a dry run names the keep folder's block too
                if apply:
                    moved = subtitles.side_move(s, b, entry, "moved")
                    if b:
                        entry.update(to=moved["to"], renamed=True)
            except OSError as ex:
                entry["left"] = config.mask(str(ex))[:200]
            continue
        if fix and apply:
            try:
                if why: raise OSError(why)
                with open(s["path"], "rb") as f:
                    raw = f.read()
                try:
                    text_now = raw.decode(proof.PY_CHARSET[s["charset"]])
                except UnicodeDecodeError:   # the file changed since its charset was read
                    raise OSError(f"it does not decode as {s['charset']} now") from None
                mux = os.path.join(folder, f"retimed-{len(keep)}.srt")
                with open(mux, "w", encoding="utf-8") as f:
                    f.write(remux.srt_moved(text_now, fix))
                info.setdefault("sidecars_kept", []).append(vault.keep_original(s["path"]))
                s = dict(s, mux=mux, charset="UTF-8", retimed=fix)
                info.setdefault("sidecars_retimed", []).append(s["name"])
            except OSError as ex:
                info.setdefault("sidecars_not_retimed", []).append(config.mask(f"{s['name']}: {ex}")[:200])
        elif fix:
            info.setdefault("sidecars_would_retime", []).append(s["name"])
        if s["name"] in full:   # it holds the full dialogue, so no player shows it by itself
            s = dict(s, flags=[f for f in s["flags"] if f != proof.SIDECAR_FLAGS["forced"]])
            info.setdefault("sidecars_unforced", []).append(s["name"])
        keep.append(s)
    wrong = [(n, t["pos"]) for n, t in enumerate(t for t in ts if t["kind"] == "s") if (got.get(t["pos"]) or {}).get("verdict") == "mismatch"]
    # A track leaves the file only when its text lets it, see subtitles.tag_read(). Else it stays, and the
    # check of the new Matroska file turns its flags off.
    reads = {p: subtitles.tag_read(items[p][2], items[p][0]) for _, p in wrong}
    got.update({p: dict(got[p], text=read) for p, (_, read) in reads.items()})
    wrong = [(n, p) for n, p in wrong if reads[p][0]]
    # A track that leaves the file comes back only from the kept original, see convert(). Without one it stays, and
    # the check of the new Matroska file turns its flags off.
    why = wrong and vault.keep_why(path)
    if wrong:
        info["tracks_unmatched"] = [p for _, p in wrong]
        if why:
            info["tracks_kept_back"] = why
    return keep, [] if why else [(ids[n], text[n]["index"]) for n, _ in wrong]


def mismatch_texts(path, j, streams, drop, info, taken=()):
    """(drop, {place: entry of remux.broken_plan()}) for the tracks that convert_subs() leaves out of the remux, drop
    [(mkvmerge track id, ffprobe stream index)]. The text of each goes beside the new file, as a broken track's does,
    see broken_tracks(), so it outlives the kept original (docs/design.md, "Subtitle match"). The name ends in
    remux.MISMATCH_END. Only an MP4 timed-text track has its bytes read here, see proof.timed_packets(). Every other
    track, a track whose bytes do not read and a track whose names beside the video all hold files stay in the remux.
    The check of the new Matroska file then takes such a track out with its bytes, see remux.resub(), or turns its
    flags off. info["tracks_unmatched"] and info["mismatch_stayed"] name the places. A picture track never leaves for a
    mismatch, so none is here. taken are the paths the names of other plans hold, see remux.broken_plan()."""
    places = dict(zip(info.get("tracks_unmatched") or [], drop)) if drop else {}
    codec = {x["index"]: x.get("codec_name") for x in streams}
    tags = {t.get("id"): decide.track_tag(t.get("properties") or {}) for t in j.get("tracks") or []}
    texts = {p: {"stream": i, "id": t, "lang": tags.get(t, "und"), "data": None, "end": remux.MISMATCH_END}
             for p, (t, i) in places.items() if codec.get(i) in proof.TIMED_TEXT}
    remux.broken_plan(path, texts, taken)   # with no bytes, a name a file holds counts as taken
    texts = {p: e for p, e in texts.items() if not e["reused"]}
    try:
        cues = proof.timed_packets(path, [e["stream"] for e in texts.values()], streams) if texts else {}
    except (RuntimeError, OSError) as ex:   # the track stays, and the remux of the new file keeps its bytes
        info["mismatch_read"], texts = config.mask(str(ex))[:200], {}
    for e in texts.values():
        e["cues"] = cues[e["stream"]]
    if stayed := sorted(set(places) - set(texts), key=lambda p: int(p[1:])):
        info["mismatch_stayed"] = stayed
        info["tracks_unmatched"] = [p for p in info["tracks_unmatched"] if p not in stayed]
        if not info["tracks_unmatched"]:
            del info["tracks_unmatched"]
    return [x for x in drop if x not in {places[p] for p in stayed}], texts


def convert_skip(app, path, new, st, ids, outside=False, keep=False):
    """(code, why) a conversion of the file st describes cannot run, or None: a hard link, the size cap or low space as
    for a repack, see repack_block(), no item id to import the new name with, or the .mkv name taken by another file.
    Most conversions keep no original, so the keep check of a repack runs only with keep, as for one of --check. A file
    outside the library needs no item id, see convert(). It writes nothing."""
    code, why = remux.repack_block(path, st, keep=keep)
    if why:
        return {"hardlinked": "repack_hardlinked", "cap": "repack_too_big", "space": "repack_low_space", "keep": "repack_no_keep"}[code], why
    if new != path and not outside and not ((ids or {}).get("app_id") and (apps.ARR[app].film or (ids or {}).get("file_id"))):
        return "not_matroska", "no item id, so the app cannot take the new name"
    if new != path and os.path.lexists(new):
        return "repack_name_taken", f"the name {os.path.basename(new)} is taken"
    return None


def app_refuses(path, old, items, home):
    """Why the app's record does not allow a manual import of the new name, or None. The record must name this file,
    and the file must sit in the item's folder. A file outside it would be an import from a download, which the app
    moves and renames (ImportApprovedMovie with newDownload true)."""
    if not old.get("id") or not items:
        return "the app lists no file for the item"
    if old.get("path") != path:
        return f"the app lists {old.get('path')}, not this file"
    if not home or not path.startswith(home.rstrip("/") + "/"):
        return f"the file sits outside the item's folder {home}, so a manual import would move it"
    return None


def app_lists(app, owner, items):
    """({file id: path} the app lists for the items now, {item id: monitored})."""
    paths, of = apps.ARR[app].files(owner, items)
    return {f: p for f, p in paths.items() if f}, {i: m for i, (m, _) in of.items()}


def relink(app, owner, old, items, target, imports=None):
    """Make the app list the file at target for items, by a ManualImport with explicit ids, and read its record back.

    old is the app's record of the original. The import carries its quality, languages, release group and indexer flags,
    and on Sonarr its release type. For a file in the item's folder the app neither moves nor renames it (ManualImport
    with newDownload false), and it links the items to the new record. The record of the original then has no item: the
    item's next rescan or the app's daily housekeeping deletes it (CleanupOrphanedMovieFiles, CleanupOrphanedEpisodeFiles),
    and neither unmonitors anything, because no item points at it. Only an import from a download sets the scene name,
    so it and Radarr's edition go back with PUT moviefile/bulk or episodefile/bulk. The custom formats that the release
    name gave then stay, see scene_name(). The record is judged once it names the new file, read again every 2 s for
    RELINK_WAIT seconds at most. The app must list target and only target for every item, and the custom format score
    must not drop, else ok is false and info names it in refused. An item that lost its monitored flag gets it back. imports, a backfill's Imports(), sends the import with the other files of the item
    that wait. Returns (ok, info)."""
    f = {"path": target, "quality": old.get("quality"), "languages": old.get("languages") or [], "releaseGroup": old.get("releaseGroup") or "",
         "indexerFlags": old.get("indexerFlags") or 0}
    f.update(apps.ARR[app].import_item(owner, items, old))
    status = imports.run(app, owner, f) if imports else apps.ARR[app].command({"name": "ManualImport", "importMode": "auto", "files": [f]})
    end = time.monotonic() + RELINK_WAIT   # the app links the file inside the command, but a read is judged only once it shows
    while True:
        files, now = app_lists(app, owner, items)
        if status != "completed" or list(files.values()) == [target] or time.monotonic() >= end:
            break
        time.sleep(2)
    ok = status == "completed" and list(files.values()) == [target] and len(now) == len(items)
    info = {"import": status, "file_id": next(iter(files)) if ok else None, "listed": sorted(set(files.values()))}
    if ok:
        kind, keep = apps.ARR[app].file_kind, {k: v for k, v in (("sceneName", scene_name(old)), ("edition", old.get("edition"))) if v}
        try:
            got = (apps.arr_write(app, f"{kind}/bulk", "PUT", [dict(keep, id=info["file_id"])]) or [{}])[0] if keep else apps.arr(app, f"{kind}/{info['file_id']}")
            info.update(scene_name=got.get("sceneName"), score=[old.get("customFormatScore"), got.get("customFormatScore")])
        except Exception as ex:   # the file is linked, and the score below decides
            info["scene_name_error"] = config.mask(f"{type(ex).__name__}: {ex}")[:200]
            with contextlib.suppress(Exception):
                info["score"] = [old.get("customFormatScore"), apps.arr(app, f"{kind}/{info['file_id']}").get("customFormatScore")]
        was, now_score = (info.get("score") or [None, None])
        if isinstance(was, int) and (not isinstance(now_score, int) or now_score < was):
            ok, info["refused"] = False, f"the custom format score dropped from {was} to {now_score}"
    info["remonitored"] = back = sorted(i for i, m in items.items() if m and not now.get(i))
    if back:
        apps.ARR[app].remonitor(back)
    return ok, info


class Imports:
    """The ManualImports of a backfill's conversion workers. A worker whose item has no import running sends its file at
    once. The files of the item that reach the import meanwhile wait, and the first of them sends them all in one
    command. Sonarr runs one disk command at a time, so the files of a series cost one wait, not one each."""

    def __init__(self):
        self.mu, self.waiting = threading.Lock(), {}   # (app, owner) -> the files that wait, the one being sent first

    def run(self, app, owner, f):
        """Import the file f of item owner, alone or with others of the item. Returns the command's status."""
        me, key = {"file": f, "go": threading.Event()}, (app, owner)
        with self.mu:
            q = self.waiting.setdefault(key, [])
            q.append(me)
            if len(q) == 1:
                me["go"].set()
        me["go"].wait()
        if "status" in me:   # another worker sent it
            return me["status"]
        with self.mu:
            batch = q[:]
        try:
            status = apps.ARR[app].command({"name": "ManualImport", "importMode": "auto", "files": [b["file"] for b in batch]})
        except Exception as ex:   # every waiter gets an answer, so none waits forever
            status = config.mask(f"error: {type(ex).__name__}: {ex}")[:200]
        with self.mu:
            del q[:len(batch)]
            for b in batch[1:]:
                b["status"] = status
                b["go"].set()
            if q:
                q[0]["go"].set()   # it sends the files that came meanwhile
            else:
                del self.waiting[key]
        return status


class Refused(RuntimeError):
    """The app took the new file, but the hook refuses it: its custom format score dropped. convert_undo() puts the
    original back into the app first."""


SWAP_POLL = 600                 # seconds a swap tries for the exclusive lock without the gate, see swap_lock()
EXTRA_ROWS_WAIT = 120           # seconds settle_extras() waits for the app to delete the old record's extra rows


def pending_edit(key=None, entry=None):
    """Set or drop (entry None) one conversion in the store, and return all entries. An entry lives from before the
    swap until the app links the extras to the new file, so a kill leaves a record for pending_recover(). With no key
    it only reads."""
    if key is not None and entry is not None:
        store.put("convert", key, entry)
    elif key is not None:
        store.drop("convert", key)
    return store.items("convert")


def parse_refuses(app, items, names):
    """Why Sonarr would link one of names, the new file's name or an extra, to other episodes, or None.
    The second rescan of settle_extras() links each extra to the episodes its name parses as, and a later rescan reads
    the video's name the same way. So the new name and every extra that goes back must parse as the file's own
    episodes, or some of them, see other_episodes(). A name that does not parse, or parses as other episodes, refuses
    the conversion before anything is written, as scene or absolute numbering can. Radarr
    keeps one movie a folder, so it needs no parse."""
    for p in names:
        why = regrab.other_episodes(app, p, items, os.path.basename(p))
        if why:
            return config.mask(f"Sonarr reads a name as other episodes: {why}")[:300]
    return None


def scene_name(old):
    """The scene name relink() gives the new record of the file that old describes, or "". It is the scene name of old,
    else the name of its original download path, which only Radarr's API shows. The app scores custom formats on the
    scene name, else that path's name, else the file name (CustomFormatCalculationService). The apps' API drops a scene
    name with a space (SceneChecker.IsSceneTitle), so "Show.S01E02.720p.WEB-DL.x264 - GRP" goes back as
    "Show.S01E02.720p.WEB-DL.x264-GRP". Each other space becomes a dot."""
    name = old.get("sceneName") or os.path.splitext(os.path.basename(old.get("originalFilePath") or ""))[0]
    return re.sub(" +", ".", re.sub(" *- *(?=[^ ]+$)", "-", name.strip()))


def score_refuses(app, owner, old, new):
    """Why the new file would lose a custom format that scores, or None. The app scores a file on
    its scene name, else its original download path's name, else its file name (CustomFormatCalculationService). A
    ManualImport keeps no download path, and the bulk PUT keeps the name of scene_name() only when it reads as a
    release with a group (SceneChecker.IsSceneTitle). Many names do not. So the title may change to
    the new file name, and the file name always changes. A lost format that scores above 0, or a new one below 0,
    refuses the conversion before the remux, and the item's quality profile gives the scores.

    The app scores a stored file on the quality, languages and group of its record, which relink() carries. Of the
    specifications only Release Title reads a name, the title or the file name (ReleaseTitleSpecification). So the
    check matches each format's Release Title regexes on the old and the new names, as the app would, see
    title_match(). A format can be lost only when the record lists it now, and gained only when it does not. A listed
    format matched the real old title, which the old names here can miss. A regex
    Python cannot read leaves the call to the parse API, which matches the title alone with its extension cut. The
    parse is no guide for the rest, because it reads the quality from the title. A title with no quality takes one
    from its extension. .mp4 and .m4v give SDTV, and .mkv gives WEBDL-720p on Radarr and HDTV-720p on Sonarr."""
    orig = apps.ARR[app].original(owner, old) if old.get("id") else None
    before = old.get("sceneName") or os.path.basename(orig or "") or os.path.basename(old.get("path") or "")
    parse = lambda t: apps.arr(app, "parse?" + urllib.parse.urlencode({"title": t})) or {}
    after = scene_name(old)
    info = (parse(after).get(apps.ARR[app].parsed) or {}) if "." in after else {}
    if not info.get("releaseGroup") or ((info.get("quality") or {}).get("quality") or {}).get("name") in (None, "Unknown"):
        after = os.path.basename(new)   # the bulk PUT drops a scene name that does not read as a release with a group (IsSceneTitle)
    item = apps.arr(app, f"{apps.ARR[app].kind}/{owner}") or {}
    score = {f.get("format"): f.get("score") or 0 for f in (apps.arr(app, f"qualityprofile/{item.get('qualityProfileId')}") or {}).get("formatItems") or []}
    if not any(score.values()):
        return None
    has = None if old.get("customFormats") is None else {c.get("id") for c in old["customFormats"]}   # the record's formats now
    a = {c["id"]: c["name"] for c in parse(before).get("customFormats") or []}
    b = a if after == before else {c["id"]: c["name"] for c in parse(after).get("customFormats") or []}
    simple = (lambda t: re.sub(r"\s*[<>?*|]", "", t)) if apps.ARR[app].film else str   # SimplifyReleaseTitle(), Radarr only
    names = [(simple(before), os.path.basename(old.get("path") or "")), (simple(after), os.path.basename(new))]
    formats = {c.get("id"): c for c in apps.arr(app, "customformat") or []}
    lost, gained = [], []
    for i in (formats.keys() | a.keys() | b.keys()) - {None}:
        c = formats.get(i)
        was, now = (title_match(c, n) for n in names) if c else ("?", "?")
        if "?" in (was, now):
            was, now = i in a, i in b
        elif has is not None and i in has and any(s.get("implementation") == "ReleaseTitleSpecification" for s in c.get("specifications") or []):
            was = True   # the app matched it on the real old title, which Sonarr's API can hide, see original()
        name = f"{(c or {}).get('name') or a.get(i) or b.get(i)} ({score.get(i, 0):+d})"
        if was and not now and score.get(i, 0) > 0 and (has is None or i in has):
            lost.append(name)
        elif now and not was and score.get(i, 0) < 0 and (has is None or i not in has):
            gained.append(name)
    if lost or gained:   # the formats first and whole, the names last and cut
        return config.mask("the new name changes custom formats that score: " + ", ".join(
            [f"lost {', '.join(sorted(lost))}"] * bool(lost) + [f"gained {', '.join(sorted(gained))}"] * bool(gained))) \
            + config.mask(f", the name {before!r} becomes {after!r}")[:200]
    return None


def title_match(c, names):
    """Whether the Release Title specifications of the custom format c match, as the app groups them
    (SpecificationMatchesGroup.DidMatch). names holds the title and the file name, and a regex matches either, case
    insensitive (ReleaseTitleSpecification, RegexSpecificationBase). A format with no such specification gives False.
    A regex Python cannot use, or reads another way than .NET, gives "?". Python cannot compile a lookbehind of
    varying width. It reads x{,2} as up to two x, and .NET as text. .NET reads [a-z-[aeiou]] as the consonants, and
    Python as a set and a "]"."""
    specs = [(next((f.get("value") or "" for f in s.get("fields") or [] if f.get("name") == "value"), ""), bool(s.get("negate")), s.get("required"))
             for s in c.get("specifications") or [] if s.get("implementation") == "ReleaseTitleSpecification"]
    try:
        if any(re.search(r"\{,|-\[[^\]]*\]\]", v) for v, _, _ in specs):
            return "?"
        got = [(neg != any(v.strip() and re.search(v, n, re.I) for n in names), req) for v, neg, req in specs]
    except Exception:   # re.error, and OverflowError or RecursionError on a huge pattern
        return "?"
    return bool(got) and not any(r and not m for m, r in got) and any(m for m, _ in got)


def hide_extras(paths):
    """Move each extra into hide_dir beside it. The apps skip a hidden folder in a scan (DiskScanService,
    ExcludedSubFoldersRegex), and so does Plex. Returns [[hidden path, path], ...]. A name taken there raises before
    anything moves, and a failed move puts the moved ones back."""
    pairs = [[os.path.join(os.path.dirname(p), config.CFG.hide_dir, os.path.basename(p)), p] for p in paths if os.path.lexists(p)]
    taken = [h for h, _ in pairs if os.path.lexists(h)]
    if taken:
        raise RuntimeError(f"the hidden name {taken[0]} is taken")
    done = []
    try:
        for h, p in pairs:
            os.makedirs(os.path.dirname(h), exist_ok=True)
            os.rename(p, h)
            done.append([h, p])
    except BaseException:
        show_extras(done)
        raise
    return pairs


def show_extras(pairs):
    """Move hidden extras back to their names and remove an empty hide_dir. Returns why an extra did not go back: its
    name was taken meanwhile, and the hidden copy stays."""
    left = []
    for h, p in pairs:
        taken = f"{p} is taken, the extra stays at {h}"
        try:
            if os.path.lexists(p):
                left.append(taken)
            elif os.path.lexists(h):
                try:   # a link fails on a name taken since the check. A rename would replace that file.
                    os.link(h, p, follow_symlinks=False)
                except OSError as ex:
                    if ex.errno not in vault.LINK_REFUSED:
                        raise
                    os.rename(h, p)   # a file system with no hard links
                else:
                    os.remove(h)
        except FileExistsError:
            left.append(taken)
        except OSError as ex:
            left.append(config.mask(f"{p}: {ex}")[:200])
    for d in {os.path.dirname(h) for h, _ in pairs}:
        with contextlib.suppress(OSError):
            os.rmdir(d)
    return left


def app_now(app, owner, items, tries=3):
    """The path the app lists for each item of items, read up to tries times 5 seconds apart, or None when the app does
    not answer. A rollback rests on it, so it never deletes a file the app lists."""
    for k in range(tries):
        try:
            paths, of = apps.ARR[app].files(owner, items)
            return [paths.get(of.get(i, (None, None))[1]) for i in sorted(items)]
        except Exception:
            if k + 1 < tries:
                time.sleep(5)
    return None


def listed_id(app, owner, items):
    """The file id the app lists for the first of items now, or None when the app does not answer. It reads no file
    record, see files()."""
    with contextlib.suppress(Exception):
        return next((f for _, f in apps.ARR[app].files(owner, items, read=False)[1].values()), None)


def convert_undo(app, owner, old, items, path, new, held, hidden, lock, refused):
    """Undo a conversion that stopped after the new file was in place, by what the app lists now.
    Returns (result, info). "completed": the app lists the new file for every item and nothing refused it, so the
    conversion ends instead and the original goes. "restored": the app lists the original again, after a second
    ManualImport when needed, and the new file and the hidden extras went back. "stranded": the app did not answer or
    lists something else. Both files then stay under their names and the extras stay hidden, for a person. The
    original goes back to its name under the exclusive lock, and no app call holds the lock."""
    listed = app_now(app, owner, items)
    out = {"listed": listed}
    if listed and set(listed) == {new} and not refused:
        with contextlib.suppress(FileNotFoundError):
            os.remove(held)
        out["file_id"] = listed_id(app, owner, items)   # the new file's record, which the failed relink() did not read
        return "completed", out
    if lock is not None:
        swap_lock(lock)
    try:
        if os.path.lexists(held) and not os.path.lexists(path):
            os.rename(held, path)
    finally:
        if lock is not None:
            fcntl.flock(lock, fcntl.LOCK_UN)
    if listed is not None and set(listed) != {path} and os.path.exists(path):   # the original goes back into the app first
        _, out["import"] = relink(app, owner, old, items, path)
        listed = out["listed"] = app_now(app, owner, items)
    if listed and set(listed) == {path}:
        if "import" in out and not out["import"]["file_id"]:   # relink() gives no id when its command failed or the list did not settle
            out["import"]["file_id"] = listed_id(app, owner, items)
        if new != path:
            with contextlib.suppress(FileNotFoundError):
                os.remove(new)
        if "import" in out and hidden:   # the import dropped the old record, and Radarr recycles its extras later
            out["rows_left"] = old_rows_left(app, owner, {old.get("id")})
            if out["rows_left"]:
                return "stranded", out   # the extras stay hidden, and the pending entry keeps them for a person
        out["left"] = show_extras(hidden)
        if "import" in out and hidden:   # a rescan links them to the original's new record
            out["rescan"] = apps.ARR[app].rescan(owner)
        return "restored", out
    return "stranded", out


def busy_tmp(lock, tmp):
    """Raise Replan for a conversion under the shared lock that found its temp file there. Another job of the file
    writes it, or a killed job left it. The file lock goes, and the job waits until tmp is gone, SWAP_POLL seconds at
    most. The other job's swap removes it, so the job runs again under the exclusive lock after that swap. A temp file
    that a killed job left stays, and the run under the exclusive lock writes over it."""
    fcntl.flock(lock, fcntl.LOCK_UN)
    end = time.monotonic() + SWAP_POLL
    while os.path.lexists(tmp) and time.monotonic() < end:
        select.select([], [], [], 0.5)   # a real wait. The tests fake time.sleep.
        ff.check_stop()
    raise runner.Replan("another conversion of the file wrote its temp file")


def swap_lock(lock):
    """Trade the file lock for the exclusive one before a conversion's swap or its undo. For up to SWAP_POLL seconds
    it tries without the gate, so a hook job that waits at the gate never queues behind this swap while it waits for
    another worker's remux. The slots keep that bounded: a worker that waits here starts no
    remux. Then it waits at the gate, as an edit does."""
    fcntl.flock(lock, fcntl.LOCK_UN)
    end = time.monotonic() + SWAP_POLL
    while time.monotonic() < end:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            select.select([], [], [], 0.5)
            ff.check_stop()
    runner.gated(lock, fcntl.LOCK_EX)


def old_rows_left(app, owner, old_ids):
    """The count of extra rows the app still holds for the file records old_ids, after waiting up to EXTRA_ROWS_WAIT
    seconds for it to reach 0. Radarr recycles the extras of a deleted record in a background task that can run after
    the command ended (IHandleAsync), and deletes their rows last. So no hidden extra may come back while a row is
    left: the task would move it to the bin. Sonarr gives 0, because its handler ends inside the command, see
    Sonarr.extra_rows()."""
    end = time.monotonic() + EXTRA_ROWS_WAIT
    while True:
        left = sum(f in old_ids for _, f, _ in apps.ARR[app].extra_rows(owner) or ())
        if not left or time.monotonic() >= end:
            return left
        time.sleep(2)


def settle_extras(app, owner, keys):
    """Drop the old records of the conversions keys of one item without their extras, then link the extras to the new
    files. keys name pending entries, see pending_edit(). A rescan with the extras hidden drops each old record as missing
    from disk, and no extra goes to the recycle bin. The extras then go back, and a second rescan links them by their
    names (ExistingExtraFileService): Radarr to the movie's file, Sonarr by the episode each name parses as. Radarr then
    reads each extra back. Sonarr 4 has no API for that, see Sonarr.extra_rows(). An entry whose old record is still
    there keeps its extras hidden for the next run. Returns what happened, for the decision log."""
    entries = {k: e for k, e in pending_edit().items() if k in keys}
    a = apps.ARR[app]
    out = {"rescan": a.command(a.rescan_body(owner))}
    try:
        ids = {f.get("id") for f in apps.arr(app, f"{a.file_kind}?{a.owner_key}={int(owner)}") or []}
    except Exception as ex:
        return dict(out, error=config.mask(f"{type(ex).__name__}: {ex}")[:200], waiting=sorted(entries))
    stay = sorted(k for k, e in entries.items() if e.get("old_id") in ids)
    if out["rescan"] != "completed" or stay:
        return dict(out, waiting=stay or sorted(entries))
    try:
        rows_left = old_rows_left(app, owner, {e.get("old_id") for e in entries.values()})
    except Exception as ex:
        return dict(out, error=config.mask(f"{type(ex).__name__}: {ex}")[:200], waiting=sorted(entries))
    if rows_left:
        why = f"extras still hidden: the app kept {rows_left} extra rows of the old record {EXTRA_ROWS_WAIT} s after the rescan"
        for e in entries.values():
            convert_list(app, {"outcome": "extras_hidden", "result": why, "label": os.path.basename(e["path"]), "path": e["path"]})
        return dict(out, waiting=sorted(entries), rows_left=rows_left)
    out["left"] = [x for e in entries.values() for x in show_extras(e["extras"])]
    out["rescan2"] = a.command(a.rescan_body(owner))
    try:
        rows = a.extra_rows(owner)
    except Exception as ex:
        rows, out["read_error"] = None, config.mask(f"{type(ex).__name__}: {ex}")[:200]
    out["extras"] = sum(len(e["extras"]) for e in entries.values())
    if rows is not None or "read_error" in out:   # Sonarr gives None and no read-back
        rows, linked, other = None if rows is None else {r: f for r, f, _ in rows}, 0, []
        for e in entries.values():
            for _, p in e["extras"]:
                if rows is None:
                    break
                got = next((fid for rel, fid in rows.items() if rel and p.endswith("/" + rel)), None)
                if got == e.get("new_id"):
                    linked += 1
                else:
                    other.append(f"{p}: {'not linked' if got is None else f'linked to file {got}'}")
        out.update(linked=linked, not_linked=other)
    for k in entries:
        pending_edit(k)
    return out


def left_converted(app, path):
    """The keys of the pending conversions of app whose new file is path and whose extras still wait, see
    pending_edit(). A stop after the swap leaves them, see process.stop_line(), and the next run of the import settles
    them, see process.after_edit()."""
    return sorted(k for k, e in pending_edit().items() if e.get("app") == app and e.get("state") == "converted" and e.get("new") == path)


# Where a conversion stopped, per state of its pending entry, see convert()
STOPPED = {"swapping": ", before it hid the original", "held": ", after it hid the original", "stranded": ", and putting the original back failed"}


def pending_recover(app, settle_them):
    """The pending conversions of app that no running process owns, see pending_edit(). A converted one gets the
    settle() a kill cut short, when settle_them. Any other stopped between the swap and the import: its original may
    still hide under held_name(), and its extras in hide_dir. Those are printed and logged for a person, posted once per
    pending entry, and nothing moves. Such an entry goes, with one log line and no print or post, when the held name
    and every hidden extra are gone and one of the original and the new file is there. A later run or a person
    finished it in that case. With both files there, two files wait for a person. With neither, as on a share that is
    not mounted, the state is unknown. The entry stays in both cases. Returns the entries it reported. Only a --convert run settles, so the post names
    it as the check, and the worker's names the worker's start, see report.CHECKS. The worker's leaves out a converted
    one whose new file is the path of a queued import job. A stop cut that job, and its next run settles it, see
    left_converted().

    G5: the pid of an entry of another pid namespace, as of a container beside the host, means nothing here. So such
    an entry counts as owned while it is younger than JOB_MAX_AGE, and as stopped after that. A restart of a container
    or an LXC gives it a new namespace, so an older entry would otherwise stay hidden for ever."""
    here = pid_ns()

    def alive(e):
        if e.get("pid") == os.getpid():
            return True
        if e.get("pid_ns", here) == here:
            return job_alive_pid(e.get("pid"), e.get("start"))
        try:
            return time.time() - datetime.datetime.fromisoformat(e["time"]).timestamp() < config.JOB_MAX_AGE
        except (KeyError, TypeError, ValueError):
            return False
    queued = set() if settle_them else {json.loads(j).get("path") for j, in store.read("SELECT job FROM jobs WHERE name NOT LIKE 'deep-analysis-%'")}
    rest = {k: e for k, e in pending_edit().items() if e.get("app") == app and not alive(e) and not (e.get("state") == "converted" and e.get("new") in queued)}
    done = collections.defaultdict(list)
    for k, e in rest.items():
        if e.get("state") == "converted" and settle_them:
            done[e["owner"]].append(k)
    for owner, keys in sorted(done.items()):
        out = settle_extras(app, owner, keys)
        logs.log(dict(app=app, source="backfill", ids={"app_id": owner}, result="settle", settle=out, note="left by a stopped run"))
    def left_alone(e):   # the one file of a stopped entry when nothing else of it is on disk, else None. An entry with a name missing stays.
        if e.get("state") == "converted" or any(e.get(n) is None for n in ("held", "path", "new", "extras")) \
                or os.path.lexists(e["held"]) or any(os.path.lexists(h) for h, _ in e["extras"]):
            return None
        there = [p for p in {e["path"], e["new"]} if os.path.lexists(p)]
        return there[0] if len(there) == 1 else None
    alone = {k: left_alone(e) for k, e in rest.items() if k not in {x for v in done.values() for x in v}}
    for k, there in alone.items():
        if there:
            pending_edit(k)
            logs.log(dict(app=app, source="backfill", result="pending dropped", path=rest[k]["path"],
                          note=f"a conversion to MKV stopped partway{STOPPED.get(rest[k].get('state'), '')}, and nothing of it waits for a person "
                               f"now. Only {there} is there, with no hidden original and no hidden extras. A later run or a person finished it, "
                               "or the run stopped before its first move"))
    stranded = {k: rest[k] for k, there in alone.items() if not there}
    for k, e in stranded.items():
        note = (f"a conversion to MKV finished, and its {len(e.get('extras') or [])} extras wait in {config.CFG.hide_dir} for the next "
                "--convert run" if e.get("state") == "converted" else
                f"a conversion to MKV stopped partway{STOPPED.get(e.get('state'), '')}. The original may be hidden as {e.get('held')}, the "
                f"new file is {e.get('new')}, and {len(e.get('extras') or [])} extras may be hidden in {config.CFG.hide_dir}")
        print(f"STRANDED {e.get('path')}: {note}", flush=True)
        logs.log(dict(app=app, source="backfill", result="warning", path=e.get("path"), note=note))
        with contextlib.suppress(Exception):
            logs.alert_findings(dict(app=app, source="backfill" if settle_them else "worker", label=os.path.basename(e.get("path") or k),
                                     path=e.get("path") or k, findings=[{"kind": "repack", "state": e.get("state"), "note": note}]), k)   # one post per pending entry
    return stranded


def pid_ns():
    """The pid namespace of this process, as /proc/self/ns/pid names it, or None where it does not read."""
    with contextlib.suppress(OSError):
        return os.readlink("/proc/self/ns/pid")
    return None


def job_alive_pid(pid, start=None):
    """Whether a process with pid runs, and with start the same one: its start time in /proc, so a reused pid does not
    count."""
    try:
        os.kill(int(pid), 0)
    except PermissionError:
        pass
    except (OSError, ValueError, TypeError):
        return False
    return start is None or ff.started(int(pid)) == start


def held_name(path):
    """The name the original holds while the app takes the new file, in hide_dir beside it, as repack_tmp() explains."""
    name = os.fsencode(os.path.basename(path))[:255 - len(b"." + HELD)]
    return os.path.join(os.path.dirname(path), config.CFG.hide_dir, os.fsdecode(b"." + name + HELD))


def convert(app, path, j, st, apply, ids=None, lock=None, pool=None, force=None, sub=False, known=(), shared=False, source="backfill",
            outside=False, compare=None, original=None):
    """Remux a file that is not Matroska, and its sidecar subtitles, into <base>.mkv, under the caller's file lock
    (docs/design.md, "Conversion"). j is its mkvmerge -J probe, st its stat, ids the app's ids of the item. Returns (code,
    result, info, the file's path now). result is "repacked", "would repack: ...", "repack failed: ..." or "skipped, not
    matroska, ...", and code its outcome code, as repacked, would_repack, repack_failed or repack_hardlinked.

    A CEA-608 caption track, which mkvmerge drops, becomes a SubRip track first, see convert_captions(). The remux goes
    to repack_tmp() with no time limit and no new encode. An error fails it, and an mkvmerge warning alone does not.
    prove() then checks every stream at packet level, and the captions and the sidecars by their text. A sidecar whose
    charset is unknown, see proof.sidecar_text(), that mkvmerge reads otherwise than a player shows it, see
    proof.misread(), or whose cues are timed for another cut, stays beside the file as it is. info names it in
    sidecars_left. sidecars_unread maps the name of one with an unknown charset to True, and of one that mkvmerge misreads
    to why. A sidecar timed for another cut gives that reason first, and it gets no notice. A Blu-ray TrueHD
    core that mkvmerge does not read pairs with no stream of the new file, see proof.lone_cores(). On a name change
    the new file goes in place, and the original holds held_name() while relink() makes the app list the new file. Only
    then the original and the sidecars go. The extras the app tracks for the original's record wait in hide_dir from the
    swap until settle() runs, see Radarr.extras(). A pending entry holds the swap from its start, see pending_edit(). When anything fails
    after the new file is in place, convert_undo() decides by what the app lists: a file the app lists is never
    deleted. Nothing is kept once the new file is in place. SIGTERM waits for the swap to end.

    lock is the held file lock: shared in a backfill worker and in a job process of the hook, so several files convert
    at once, exclusive in the one-file worker and in a re-run. shared says the lock is held shared. Then a temp file
    that is there already raises Replan, see busy_tmp(), so a second conversion of one file never writes the first
    one's temp file. The app's record is read again before the swap. The swap then takes the lock exclusive, see
    swap_lock(), checks the original's inode, size and mtime once more, checks that the temp file is the one the proof
    read, see Swap.check(), and renames. The app's import holds no lock, and an undo takes it exclusive again. The lock
    comes back free once the remux started. pool is the worker's pool, see backfill_files(): the import holds no worker
    slot, and pool.imports sends it with the other files of the item that wait. Only the main thread sets a signal
    handler.

    force is None for a file no person listed with --force-convert. For a listed file it is the last proof refusal of
    the file in the decision log, as its result text, or "" when the log holds none, see logged_refusals(). A person
    checked it and accepts it. The file then converts when prove() refuses it for that same reason, and for no other.
    Each refusal of the proof counts, so a refused stream the log does not name keeps the original. info names every
    refusal in refusals, and the forced ones in forced, and the original is kept in originals_root() for keep_days, as a header repair keeps it. Another
    refusal is not forced, and info names the logged one in not_forced. A listed Sonarr file also skips
    parse_refuses() for its own new name, because the ManualImport names its episodes by id. info names the parse result
    in forced_name, and the original is kept too. Its extras still go back by a rescan, which links them by their parsed
    names, so each extra must still parse as the file's episodes. Every other check still runs.

    source is the source of the decision log, hook, deep_analysis or backfill. The converting line carries it.

    info names a sign that the original is damaged in damage, see DAMAGE. process() then re-grabs an import.

    sub runs the subtitle match check first, see convert_subs(): a sidecar that does not match the audio is moved aside,
    a built-in text track that does not match is left out of the remux, and a sidecar whose times need a fix is muxed
    with new times. A conversion that leaves a track out keeps the original, as a forced one does, and the track's text
    goes beside the new file, see mismatch_texts(). known holds the item's original languages, see sub_hold().

    A timed-text track with a packet that is not valid UTF-8 is broken, see broken_tracks(). The remux removes it, and
    the proof leaves it out. Its bytes go beside the new file, see remux.broken_plan(), after the proof and the swap's checks
    and before the rename, so a failed write keeps the original. A failure after that removes each new sidecar, unless
    the undo leaves the new file in place. A dry run writes none, and its result names each one. info["broken"] names
    each track by its place in the original, with its sidecar. The role of each track comes from original, the app's
    name for the item's original language, see decide.classify().

    A conversion of --check, source check, keeps the original too, see cli.check(), and so does its queued job, source
    check_job, see cli.check_queue(). The sidecars it muxed go to the kept
    originals with it. outside is a file of --check that no app lists. Its conversion asks the app nothing. The new name
    goes beside the original, and the original and its sidecars stay in place. A file whose new name is its own keeps
    the original as any conversion of --check does.

    info["planned"] is a digest of what the conversion writes. It holds its result, the broken tracks, the verdicts and
    fixes of its subtitle check, and each sidecar it muxes, by name, language, flags, size and mtime. A plan row holds
    it, see process.conversion(). compare(digest) runs before the first write of the conversion, in a dry run too. The
    write gate compares the digest with the row there, and raises gate.PlanRefused when they differ, see gate.opened()."""
    c = j.get("container") or {}
    unreadable = c.get("recognized") is False or c.get("supported") is False   # mkvmerge cannot read ASF or WMV
    container = c.get("type") or ("a container mkvmerge cannot read" if unreadable else "unknown")
    new, subs = os.path.splitext(path)[0] + ".mkv", [] if unreadable else proof.sidecar_subs(path, unknown=True)
    dur = decide.duration(j) or checks.ffprobe_duration(path) or 0
    over = lambda s: s["end"] > dur + max(decide.HEADER_OFF, decide.HEADER_SHARE * dur)
    cut = lambda s: over(s) or not s["ordered"]   # timed for another cut
    kept = lambda s: decide.kept_out(s["misread"]) or (None if s["charset"] else True)   # the key of its row of decide.KEPT_OUT, else None
    late = [s for s in subs if not s["charset"] or cut(s) or s["misread"]]
    subs = [s for s in subs if s not in late]
    audio = {t["lang"] for t in decide.classify(j) if t["kind"] == "a" and t["role"] == "main"}
    for s in subs:   # a sidecar whose text reads as another language than its name is muxed with the text's language
        base = s["lang"].split("-")[0]
        got = decide.sidecar_language(checks.langs()[0].get(base) or (base if len(base) == 3 else None), s["read"], audio)
        if got:
            s.update(lang=got[0], mismatch=got[2], flags=s["flags"] if got[1] else [f for f in s["flags"] if f != proof.SIDECAR_FLAGS["forced"]])
    info = {"container": container, "old_size": st.st_size, "tracks": checks.track_list(j),
            "sidecars": [{**{k: s[k] for k in ("name", "lang", "flags")}, "read": s["read"][0], **({"mismatch": s["mismatch"]} if "mismatch" in s else {})}
                         for s in subs], **({"old_path": path, "new_path": new} if new != path else {})}
    if late:   # it stays beside the file, where it keeps the base name the player looks for
        info["sidecars_left"] = [f"{s['name']}: " + (decide.KEPT_OUT[kept(s)][0] if kept(s)
                                 else "its cues are out of order" if not s["ordered"]
                                 else f"its last cue ends at {content.hms(s['end'])}, the file at {content.hms(dur)}" if over(s) else s["misread"])
                                 for s in late]
    if unread := {s["name"]: s["misread"] or True for s in late if not s["charset"] or not cut(s)}:   # the unreadable notice names them, see process.conversion()
        info["sidecars_unread"] = unread
    try:
        streams = proof.ff_streams(path)[1]
    except (RuntimeError, ValueError, subprocess.TimeoutExpired) as ex:   # why: the (code, text) of a skip
        streams, why = [], ("repack_unreadable", config.mask(f"ffprobe cannot read it: {ex}")[:200])
        info["error"] = config.mask(str(ex))
        if damage := proof.damage_of("ffprobe", str(ex)):
            info["damage"] = damage
    else:
        why = None
    caps = [] if unreadable else [s for s in proof.media_streams(streams) if s.get("codec_name") in proof.CAPTIONS]
    what = f"the container is {container}" + ((", a new .mkv beside it" if outside else ", renamed to .mkv") if new != path else "") \
        + (f", {len(subs)} sidecar subtitles" if subs else "") \
        + (f", {len(caps)} CEA-608 caption tracks as SubRip" if caps else "")
    check = source in ("check", "check_job") and not (outside and new != path)   # it keeps the original, see the swap below
    why, old, items, cc, drop = why or convert_skip(app, path, new, st, ids, outside, check), {}, {}, {}, []
    said = lambda code, text: (code, text) if text else None
    if not why and new != path and not outside:   # read-only: the app's record of the original, which the ManualImport copies
        old, items, home = apps.ARR[app].record(ids)
        why = said("repack_app_refused", app_refuses(path, old, items, home))
        if not why and not apps.ARR[app].film:   # the new name and the extras that go back must parse as this file's episodes
            muxed = {s["path"] for s in subs}
            extras = [x for x in apps.ARR[app].extras(ids["app_id"], old.get("id"), path, home, items) if x not in muxed]
            why = said("repack_parse_refused", parse_refuses(app, items, extras if force is not None else [new, *extras]))
            if not why and force is not None and (name := parse_refuses(app, items, [new])):   # the relink names the episodes by id
                info["forced_name"] = name
        why = why or said("repack_score_refused", score_refuses(app, ids["app_id"], old, new))
    if not why and (unsized := vobsub_unsized(j, streams)):   # before the remux and in a dry run too. A failed conversion posts its alert.
        return "repack_failed", f"repack failed: {unsized}", info, path
    if not why and (unread := unread_audio(j)):   # as above
        info["unread_audio"] = unread
        names = " and ".join(f"audio track {x['track']} is " + (f"{x['codec']} ({x['tag']})" if x["codec"] else f"in the format {x['tag']}") for x in unread)
        return "repack_failed", f"repack failed: {names}, which mkvmerge can't put into an MKV", info, path
    folder, broken = runner.work_dir("convert"), {}
    if not why and not unreadable and any(s.get("codec_name") in proof.TIMED_TEXT for s in streams):
        try:
            broken = broken_tracks(path, j, streams)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as ex:   # the proof reads the text and decides
            info["broken_read"] = config.mask(str(ex))[:200]
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise

    def ready(got):   # the conversion as a plan row holds it, before the first write of the run, see process.conversion()
        info["planned"] = mine = runner.digest([what, sorted(broken), {k: [r.get("verdict"), (r.get("timing") or {}).get("fix")] for k, r in (got or {}).items()},
                                                [[s["name"], s["lang"], s["flags"], *runner.file_key(os.stat(s["path"]))[1:]] for s in subs]])
        if compare:
            try:
                compare(mine)
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
    if not why and sub and not unreadable:
        try:
            subs, drop = convert_subs(path, j, streams, subs, dur, apply, folder, info, known,
                                      **({"broken": {e["stream"] for e in broken.values()}} if broken else {}), ready=ready)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
    if not why and "planned" not in info:   # no subtitle check heard the tracks
        ready(None)
    # The names a dry run gave the sidecars it leaves out count as taken, so no two plans name one file
    taken = [os.path.join(os.path.dirname(path), e["to"]) for e in info.get("sidecars_unmatched") or [] if e.get("to") and not e.get("renamed")]
    drop, texts = mismatch_texts(path, j, streams, drop, info, taken)
    skip = {e["stream"] for e in broken.values()} | {i for _, i in drop}   # the streams the remux leaves out
    beside = {**broken, **texts}   # the text of each track the remux leaves out, which goes beside the new file
    late = start_base(mp4_sync(path, j, streams, skip)) / 1000 if beside or caps else 0   # see mp4_sync()
    shift = start_shift(path, streams, skip) + late if beside else 0
    for e in beside.values():
        e["data"] = proof.timed_srt(e["cues"], shift)
    if texts:   # each kind has its own plan, so a taken name of one still names the files of the other
        why = why or said("repack_name_taken", remux.broken_plan(path, texts, taken))
        info["mismatch_text"] = {p: os.path.basename(e["sidecar"]) for p, e in texts.items() if e.get("sidecar")}
        what += "".join(f", take out subtitle track {p[1:]}, its text to {n}" for p, n in info["mismatch_text"].items())
    if broken:   # the decision log names each track by its place in the original, and a dry run names each sidecar too
        why = why or said("repack_name_taken", remux.broken_plan(path, broken))
        facts = {x["i"]: x for x in logs.track_log(decide.classify(j, original=min(decide.codes(original), default=None)))}   # the role and title of the alert's track name
        info["broken"] = {p: {"stream": e["stream"], "lang": e["lang"], "sidecar": e.get("sidecar"), "reused": e.get("reused"),
                              **{k: (facts.get(p) or {}).get(k) for k in ("role", "name", "sdh", "forced")}} for p, e in broken.items()}
        what += "".join(f", take out subtitle track {p[1:]}, its bytes to {os.path.basename(e['sidecar'])}" for p, e in broken.items() if e.get("sidecar"))
    if not why and caps:   # a read of the whole file, in a dry run too, so the dry run lists a caption track with no text
        try:
            cc, why = convert_captions(path, caps, folder, st.st_size, start_shift(path, streams, skip) + late)
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        why = said("repack_no_captions", why)
        info["captions"] = [{"stream": i, "cues": c["cues"]} for i, c in (cc or {}).items()]
    if why or not apply:
        shutil.rmtree(folder, ignore_errors=True)
        if why:
            return why[0], f"skipped, not matroska, {why[1]}: {what}", info, path
        return "would_repack", f"would repack: {what}", info, path
    tmp, held, state = remux.repack_tmp(path), held_name(path), "remux"
    # The sidecars of --check go to the kept originals, in the stamp folder of the original. One with new times is kept
    # already, see convert_subs().
    kept_too = {s["path"] for s in subs if "mux" not in s} if check and config.CFG.keep_days else set()
    key, entry, hidden = f"{app}:{os.getpid()}:{uuid.uuid4().hex[:8]}", None, []   # the pending entry and the hidden extras
    if shared:
        try:
            remux.new_tmp(tmp, st, excl=True)
        except FileExistsError:   # before the Swap, so this job never removes the other job's temp file
            shutil.rmtree(folder, ignore_errors=True)
            busy_tmp(lock, tmp)
        except OSError:
            pass   # the create below fails the same way, and the conversion fails with it
    sw = remux.Swap(path, st, tmp, info)
    try:
        sw.start()
        remux.new_tmp(tmp, st)
        if sync := [] if unreadable else avi_sync(path, j, streams) or mp4_sync(path, j, streams, skip):   # the decision log shows each move
            info["start_sync"] = sync
        if split := None if unreadable else split_sync(path, j, streams, skip):
            split[0].update({x["track"]: split[0][x["track"]] + x["ms"] for x in sync if x["track"] in split[0]})   # ffmpeg's MP4 start rule too
            split = split[0], split[1] + start_base(sync)
            info["split_sync"] = {"video": split[0], "other": split[1]}   # each video track from its own input
        gone = [t for t, _ in drop] + [e["id"] for e in broken.values()]
        if c.get("type") == "Matroska":   # a WebM, as convert_cmd() orders the tracks
            times, plans = remux.planned_args(path, j, [t.get("id") for t in j.get("tracks") or [] if t.get("id") not in gone], folder)
        else:
            times, plans = [] if unreadable else kept_times(path, j, streams, skip, folder), {}
            if times:   # the decision log names each track that keeps its stored times
                info["kept_times"] = [int(a.partition(":")[0]) for a in times[1::2]]
        if dims := {} if unreadable else display_dims(path, j, streams):   # the decision log names each display size
            info["display_dims"] = [f"{i}:{d}" for i, d in dims.items()]
        r = ff.run("convert.convert", convert_cmd(path, tmp, j, subs, streams if unreadable else None, list(cc.values()), gone, sync, split, times, dims),
                   capture_output=True, text=True, errors="replace", write=True)
        info["warnings"] = config.mask((r.stdout + r.stderr).strip())[-500:] or None
        # mkvmerge exits 1 on warnings alone. A warning can be harmless, such as zero bytes it skips at an audio end, so
        # the proof decides. An error of mkvmerge, and any message of ffmpeg, keep the original.
        if r.returncode not in (0, 1) or (unreadable and (r.returncode or info["warnings"])):
            raise RuntimeError(f"{'ffmpeg' if unreadable else 'mkvmerge'} exited {r.returncode}: {info['warnings']}")
        out = "" if unreadable else r.stdout + r.stderr   # a warning of invalid audio data, see audio_damage()
        if fault := remux.plan_fault(tmp, plans):
            raise RuntimeError(fault)
        sw.sync()
        new_j = checks.mkvmerge(tmp)
        if (new_j.get("container") or {}).get("type") != "Matroska":
            raise RuntimeError(f"the new file reads as {(new_j.get('container') or {}).get('type')}")
        moved = {int(x["stream"].split()[1]): x["ms"] for x in sync} if (j.get("container") or {}).get("type") == "MP4/QuickTime" else {}
        if cores := proof.lone_cores(j, streams):   # each must hold no frame, see prove()
            info["cores_left_out"] = sorted(cores)
        every = []   # each refusal of the proof, so a force must cover every one, see logged_refusals()
        refused, info["proof"] = proof.prove(path, tmp, subs, folder, cc, **({"dropped": skip} if skip else {}), **({"synced": moved} if moved else {}),
                                             **({"cores": cores} if cores else {}), refusals=every)
        fault = refused and ("; ".join(every) or refused[1])
        if fault:
            info["refusals"] = every
        seen = fault and config.mask(f"repack failed: {fault}")   # the refusal as logged_refusals() gives it, uncut
        if fault and force and seen != force:
            info["not_forced"] = f"the last refusal in the decision log differs: {force.partition(': ')[2]}"
        if fault and seen != force:
            if damage := proof.audio_damage(out, j, streams, dur, refused, info["proof"]):   # invalid data, and the same audio stream refused
                info["damage"] = damage
            # The alert of a refusal of another stream names the skip, see report.failed_repack(). A run that does not act on the damage posts it.
            if (not damage or damage["stream"] != refused[0]) and (skipped := proof.skipped_audio(out, j, streams, dur, refused, info["proof"])):
                info["skipped_audio"] = skipped
            raise RuntimeError(fault)
        if fault:
            info["forced"] = fault
        size = sw.own()
        extras = []
        if new != path and not outside:   # again, right before the swap and outside the exclusive lock: the app may have changed the file meanwhile
            old, items, home = apps.ARR[app].record(ids)
            why = app_refuses(path, old, items, home)
            if why:
                raise remux.SourceChanged(f"the app changed the file during the repack: {why}")
            muxed = {s["path"] for s in subs}   # they go with the original once the new file holds them
            extras = [x for x in apps.ARR[app].extras(ids["app_id"], old.get("id"), path, home, items) if x not in muxed]
            if os.path.lexists(held):
                raise RuntimeError(f"the hidden name {held} is taken")
        if lock is not None:   # the swap needs the lock exclusive. flock cannot upgrade in one step, see exclusive().
            swap_lock(lock)
            state = "locked"
        # A forced conversion, one that leaves a track out, and one of --check keep the original as a hard link. One move
        # puts it back. The original of a file outside the library stays at its own name.
        keep = info.get("forced") or info.get("forced_name") or drop or (check and config.CFG.keep_days)
        sw.check("the app replaced or renamed the original during the repack", keep and not (outside and new != path))
        sw.release()   # from here a stop waits for the swap and the job's end, as for mkvpropedit
        with runner.no_stop():
            for p, e in beside.items():   # after the proof and the swap's checks, and before the rename, so a failed write leaves the original
                remux.keep_broken(e, st)
                if p in broken:
                    info["broken"][p]["reused"] = e["reused"]
            if new == path:
                vault.kept_replaced(path)   # no keep_original() before this rename, unless forced
                os.replace(tmp, path)
                if lock is not None:   # process() takes it again at the gate. Kept, it would deadlock a worker waiting there.
                    fcntl.flock(lock, fcntl.LOCK_UN)
            elif outside:   # no app lists the file, so none takes the new name. It goes beside the original.
                os.link(tmp, new)   # fails when the name is taken meanwhile
                os.remove(tmp)
                if lock is not None:   # as above
                    fcntl.flock(lock, fcntl.LOCK_UN)
            else:
                entry = dict(app=app, owner=ids["app_id"], items=sorted(items), path=path, new=new, held=held, old_id=old.get("id"), pid=os.getpid(),
                             start=ff.started(os.getpid()), pid_ns=pid_ns(),
                             time=datetime.datetime.now().astimezone().isoformat(timespec="seconds"), state="swapping",
                             extras=[[os.path.join(os.path.dirname(x), config.CFG.hide_dir, os.path.basename(x)), x] for x in extras])
                pending_edit(key, entry)   # before the first move, so a kill from here leaves a record, see pending_recover()
                logs.log(dict(app=app, source=source, outcome="converting", result="converting", path=path, new_path=new, held=held, extras=len(extras)))
                hidden = hide_extras(extras)
                info["extras_hidden"] = len(hidden)
                os.link(tmp, new)   # fails when the name is taken meanwhile
                state = "placed"
                os.rename(path, held)   # while the temp file still holds the hidden folder, see new_tmp()
                state = "held"
                pending_edit(key, dict(entry, state="held"))
                os.remove(tmp)
                if lock is not None:   # the app's import holds no lock
                    fcntl.flock(lock, fcntl.LOCK_UN)
                if pool:   # and no worker slot, so another file's remux runs meanwhile
                    pool.slots.release()
                try:
                    ok, info["relink"] = relink(app, ids["app_id"], old, items, new, pool and pool.imports)
                finally:
                    if pool:
                        pool.slots.acquire()
                if info["relink"].get("refused"):
                    raise Refused(info["relink"]["refused"])
                if not ok:
                    raise RuntimeError(f"the app did not take the new file: import {info['relink']['import']}, it lists {info['relink']['listed']}")
                if hidden:   # settle() moves them back once the app dropped the old record
                    pending_edit(key, dict(entry, state="converted", new_id=info["relink"]["file_id"]))
                    info["pending"] = key
                else:
                    pending_edit(key)
            state = "done"
            for f in [] if outside else ([] if new == path else [held]) + [s["path"] for s in subs]:   # the sidecars are proven in the new file by their text
                try:
                    if f in kept_too:
                        info.setdefault("sidecars_kept", []).append(vault.keep_original(f, stamp_of=info.get("kept")))
                    os.remove(f)
                except OSError as ex:
                    info.setdefault("left", []).append(config.mask(f"{f}: {ex}")[:200])
    except BaseException as ex:
        if damage := proof.read_damage(ex, path, j):   # the proof's read of the original, see packet_hashes()
            info["damage"] = damage
        if lock is not None:   # no app call holds the lock. convert_undo() takes it again for the rename.
            fcntl.flock(lock, fcntl.LOCK_UN)
        undo = None
        if state in ("placed", "held"):
            try:
                undo, info["restored"] = convert_undo(app, ids["app_id"], old, items, path, new, held, hidden, lock, isinstance(ex, Refused))
            except Exception as again:
                undo, info["restored"] = "stranded", {"error": config.mask(f"{type(again).__name__}: {again}")[:200]}
            info["restored"]["result"] = undo
        elif hidden:   # nothing is in place: the old record still holds them
            info["extras_left"] = show_extras(hidden)
        if undo == "completed":   # the app took the new file after all, so the conversion ends
            info["relink"] = dict(info.get("relink") or {}, file_id=info["restored"].get("file_id"), listed=info["restored"]["listed"])
            if hidden:
                pending_edit(key, dict(entry, state="converted", new_id=info["restored"].get("file_id")))
                info["pending"] = key
            else:
                pending_edit(key)
            for f in [s["path"] for s in subs]:
                with contextlib.suppress(OSError):
                    if f in kept_too:
                        info.setdefault("sidecars_kept", []).append(vault.keep_original(f, stamp_of=info.get("kept")))
                    os.remove(f)
        elif undo == "stranded":
            pending_edit(key, dict(entry, state="stranded", error=config.mask(str(ex))[:200]))
        elif entry is not None:
            pending_edit(key)
        if undo != "completed":   # the original stays, at its name or the held name, so its kept link goes
            sw.unkeep(path, held)
        if undo not in ("completed", "stranded"):   # the original holds the broken tracks again, so their new sidecars go
            remux.drop_broken(list(beside.values()))
            for p, e in broken.items():
                info["broken"][p].update({"removed": True} if e.get("removed") else {})
        if sw.stop(ex):
            return "repack_failed", "repack failed: the run was stopped", info, path
        if undo == "completed":
            if info.get("kept"):
                vault.kept_write(new, info["kept"], info["file_key"])
            info.update(new_size=size, new_tracks=checks.track_list(new_j))
            return "repacked", "repacked", info, new
        info["error"] = config.mask(str(ex))   # uncut, for the alert, see report.tool_error()
        stranded = ", the original and the new file both stay for a person" if undo == "stranded" else ""
        return ("repack_source_changed" if isinstance(ex, remux.SourceChanged) else "repack_failed",
                config.mask(f"repack failed{', the original changed' if isinstance(ex, remux.SourceChanged) else ''}{stranded}: {ex}")[:500], info, path)
    finally:
        sw.close(folder)   # the temp file last, after the extras are back. A temp file hidden with them came back too.
    if info.get("kept"):
        vault.kept_write(new, info["kept"], info["file_key"])
        vault.prune_originals(vault.originals_root(path))
    info.update(new_size=size, new_tracks=checks.track_list(new_j))
    return "repacked", "repacked", info, new


def convert_list(app, rec):
    """Add a conversion that was refused or failed to <STATE_DIR>/convert-<app>.txt, the list to review by hand."""
    with contextlib.suppress(OSError), open(os.path.join(config.CFG.state_dir, f"convert-{app}.txt"), "a") as f:
        f.write(f'{rec.get("time") or datetime.datetime.now().astimezone().isoformat(timespec="seconds")}\t{rec["outcome"]}\t'
                f'{rec.get("label")}\t{rec["result"]}\t{rec["path"]}\n')
