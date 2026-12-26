# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""The packet proof of a conversion and the damage checks of its original."""
import array, collections, concurrent.futures, contextlib, fractions, hashlib, heapq, itertools, json, os, re, shutil, subprocess, uuid

from . import checks, config, content, convert, decide, ff, matroska, mp4, runner, subsync, subtitles, ts


PROOF_RATE = 10e6         # bytes a second a proof read must reach at least, else it times out
SYNC = 0.05               # seconds a stream's start may move against the first video stream's
TS_WRAP = (1 << 33) / 90000   # seconds a TS PTS counts before it wraps
CLOSE_MOVE = 0.2          # seconds a remux moves audio frames later, at most, to close an overlap after a lace, see
                          # remux.planned_times() and times_fault(). The owner picked 0.2 s on 2026-10-21, and on
                          # 2026-10-24 to close only an overlap after a lace. Every other overlap keeps its stored times.
TIME_SLACK = 0.002        # seconds a packet's time may move against its stream's start when ffmpeg reads the original, see
                          # mkv_slack() for two Matroska files
LAG_SLACK = 1.0           # seconds a stream may sit behind the other streams of a new file, or 1 ms further than in the original, see lag_over()
END_LOSS = 3              # video packets the new file may lack at its end, a loss of up to 3 frames that is accepted
JUNK_MAX = 16             # audio packets the ends of a stream may lose as junk and cut frames, see ends_lost()
LEAD_LOSS = 0.1           # seconds of the original an audio stream may lose at its start, whatever the packets hold
JUNK_HEADERS = (b"RIFF",)  # a stray container header that an audio stream may hold as a packet of its own
JUNK_HEADER_MAX = 128     # bytes such a header packet holds at most
CHUNK_MAX = 0.6           # seconds from the start of an AVI MP3 stream that opens with junk to the first packet ffmpeg times by
                          # its bytes, at most, see prove(). That packet opens the second chunk. When ffmpeg reads a chunk in
                          # blocks of the header's sample size, it is the first packet that starts a block. The measured files
                          # have it at 0.518 and 0.526 s, or at 0.096 s in blocks of 384 bytes. The bound adds 0.072 s, three
                          # MP3 frames at 8 kHz.
JUNK_TIME_MAX = 0.2       # seconds of junk before the first frame of such a stream, its bytes over the header's bytes a
                          # second, at most, see prove(). The owner picked 0.2 s on 2026-11-25. The measured files have
                          # 0.1 s or less.
SIDECAR_FLAGS = {"forced": "--forced-display-flag", "hi": "--hearing-impaired-flag", "sdh": "--hearing-impaired-flag",
                 "cc": "--hearing-impaired-flag"}
# Where mkvmerge changes packets on purpose, per ffprobe format and codec, "*" for any format: (the bitstream filter for
# the original's packets, the one for the new file's), so both hash the same bytes. mkvmerge strips the ADTS header of
# AAC, drops the access unit delimiters and filler data of H.264, puts the HEVC parameter sets in front of each keyframe
# and drops its delimiters, and stores H.264 from a transport stream with length prefixes. Filler carries no picture.
# filter_units rewrites every unit it parses, so it runs on both sides. The parameter sets it takes out of HEVC
# packets stay in the codec private data of both files. mkvmerge keeps MPEG-4 packed B-frames packed, so MPEG-4 part 2
# needs no filter. From an MP4 or MOV, mkvmerge puts the codec header of MPEG-4 part 2 in front of packet 0, see
# header_units(). PCM has no frames, and mkvmerge cuts it into other packets, so both sides are cut again into packets
# of 4,096 samples ("pcm_*").
NO_AUD = {"h264": "filter_units=remove_types=9|12", "hevc": "filter_units=remove_types=32-35"}
PROOF_BSF = {("mpegts", "aac"): ("aac_adtstoasc", None),
             ("mpegts", "h264"): (NO_AUD["h264"], "h264_mp4toannexb," + NO_AUD["h264"]),
             ("*", "h264"): (NO_AUD["h264"], NO_AUD["h264"]), ("*", "hevc"): (NO_AUD["hevc"], NO_AUD["hevc"]),
             ("*", "pcm_*"): ("pcm_rechunk=n=4096", "pcm_rechunk=n=4096")}
TIMED_TEXT = ("mov_text",)   # timed text mkvmerge turns into SubRip. The proof compares the text.
CAPTIONS = ("eia_608",)      # CEA-608 caption tracks (c608), which mkvmerge drops. They become SubRip.
CC_NAME = "English (CC)"     # the name of the SubRip track a caption track becomes
# a sidecar charset as mkvmerge and Python name it, the codepages of decide.CODEPAGES too
PY_CHARSET = {"UTF-16": "utf-16", "UTF-8": "utf-8-sig", **{cp: cp for cp in decide.CODEPAGES}}


def sidecar_text(raw, named=None):
    """(charset, text) of the bytes raw of a sidecar, the charset as mkvmerge names it (docs/design.md, "Subtitle text").
    It is UTF-16 by its BOM, and UTF-8 when the bytes decode as UTF-8. Else the first codepage of decide.CODEPAGES
    whose decode reads as a language it writes wins, see decide.reads_as(). The codepages that write named, the
    language code of the sidecar's name, go first. When no decode reads, the first of those codepages whose decode is
    plausible wins, see decide.plausible(), as for a short text or a language with no word list. Serbian in Latin
    letters then takes cp1250, and in Cyrillic cp1251. Else the charset is unknown, and the result is (None, None).
    Each charset decodes the bytes strictly."""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        try:
            return "UTF-16", raw.decode("utf-16")
        except UnicodeDecodeError:
            return None, None
    try:
        return "UTF-8", raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        pass
    code = named and (named if len(named) == 3 else checks.langs()[0].get(named.split("-")[0]))   # the 639-2 code of en or pt-br
    own = [cp for cp in decide.CODEPAGES if code and decide.lang_key(code) in decide.writes(cp)]
    for cp in own + [cp for cp in decide.CODEPAGES if cp not in own]:
        try:
            text = raw.decode(cp)
        except UnicodeDecodeError:
            continue
        if decide.reads_as([c[2] for c in srt_cues(text)], cp):
            return cp, text
    for cp in own:
        try:
            text = raw.decode(cp)
        except UnicodeDecodeError:
            continue
        if decide.plausible(" ".join(c[2] for c in srt_cues(text))):
            return cp, text
    return None, None


def sidecar_subs(path, unknown=False):
    """The .srt files beside path whose name starts with its base name, as {path, name, named, lang, flags, charset,
    end, ordered, read}. The first part after the base name is the language when it reads as a code (Movie.en.srt,
    Movie.eng.srt), and named holds it, else None. Else the language is the one its text reads as, and und when it reads as none, as for Movie.srt
    and Movie.1.srt. forced, hi, sdh and cc set a flag (Movie.en.forced.srt, Movie.en.hi.srt). The charset is that of
    sidecar_text(). end is where its last cue ends, in seconds. ordered says each cue starts no earlier than the one
    before, else mkvmerge warns. read is text_language() of its first cues, and cues is srt_cues() of its text.
    misread is misread() of its text, and glued is glued_cue() of it. A sidecar whose charset is unknown comes only with
    unknown, with the charset None and no cues. So no check reads its text, and no fix writes it. Its misread is
    decide.ASS_TEXT when its bytes read as latin-1 open an SSA or ASS script, see decide.ass_text(), else None."""
    folder, base = os.path.split(os.path.splitext(os.path.abspath(path))[0])
    try:
        names = sorted(n for n in os.listdir(folder) if n.startswith(base + ".") and n.lower().endswith(".srt"))
    except OSError:
        return []
    out = []
    for n in names:
        tags = [t for t in n[len(base) + 1:-4].lower().split(".") if t]
        named = tags[0] if tags and tags[0] not in SIDECAR_FLAGS and re.fullmatch(r"[a-z]{2,3}(-[a-z0-9]{2,8})*", tags[0]) else None
        with open(os.path.join(folder, n), "rb") as f:
            raw = f.read()
        charset, text = sidecar_text(raw, named)
        if charset is None and not unknown:
            continue
        got = decide.srt_read(text or "")
        blocks = [[c[0], c[1], decide.srt_text(got[0], c, " ")] for c in got[2]]   # srt_blocks()
        cues, starts = clean_cues(blocks), [c[0] for c in blocks]
        read = decide.text_language(c[2] for c in cues)
        # The section lines of an SSA or ASS script are ASCII, so a latin-1 read finds them in any codepage. mkvmerge skips a
        # UTF-8 BOM before them, as before cp1252 text.
        latin = raw.removeprefix(b"\xef\xbb\xbf").decode("latin-1")
        why = misread(*got) if charset else decide.ASS_TEXT if decide.ass_text(decide.srt_lines(latin)[0]) else None
        out.append(dict(path=os.path.join(folder, n), name=n, named=named, lang=named or read[0] or "und", flags=sorted({SIDECAR_FLAGS[t] for t in tags if t in SIDECAR_FLAGS}),
                        charset=charset, end=max((c[1] for c in cues), default=0) / 1000, ordered=starts == sorted(starts), read=read, cues=cues,
                        misread=why, glued=glued_cue(got[0], got[2])))
    return out


def glued_cue(lines, cues):
    """The index of the first timing line of decide.srt_read() lines and cues that mkvmerge reads as text of a cue, with
    text of its own after it, else None. A player shows that text as a cue of its own at the times of that line. Its
    text ends at the next timing line of that cue. A number line before that next timing line, with only empty lines
    between, is the number of the next cue, so it is no text. ffmpeg reads the number as strtol() does. So " 3", "+3"
    and "-0" are numbers, and "3 " and "-3" are text. A timing line with no text gives a player no cue (measured on
    ffmpeg 7.1.5)."""
    for c in cues:
        timed = [i for i in c[3] if decide.SRT_TIME.match(lines[i])]
        for i, j in zip(timed, timed[1:] + [None]):
            text = [s for s in lines[i + 1:c[3].stop if j is None else j] if s]
            if j is not None and text and re.fullmatch(r"\s*(\+?\d+|-0+)", text[-1], re.ASCII):
                text.pop()
            if clean_text(" ".join(text)):
                return i
    return None


def misread(lines, ends, cues, stop):
    """Why mkvmerge 102 reads a SubRip text, decide.srt_read() of it, otherwise than a player shows it, or None
    (docs/design.md, "Conversion"). mkvmerge cannot identify the text, or it stops reading it. It reads a timing line
    as text of the cue before, where a player shows a cue of its own. Or it drops cues with text, see clean_text(),
    that end before their start, which a player shows up to the next cue. A conversion leaves such a sidecar beside the
    new file as it is. A cue that ends at its start counts as no cue: mkvmerge drops it, and no player shows it. A text
    that mkvmerge identifies as SSA or ASS gives decide.ASS_TEXT, see decide.ass_text()."""
    if stop is not None:
        if stop or decide.srt_probe(lines, ends):
            return f"mkvmerge stops reading it at line {stop + 1}"
        return decide.ASS_TEXT if decide.ass_text(lines) else "mkvmerge cannot identify it as SubRip"
    timed = next((i for c in cues for i in c[3] if decide.SRT_TIME.match(lines[i])), None)
    if timed is not None:
        return f"mkvmerge reads the timing line at line {timed + 1} as text"
    dropped = sum(c[1] < c[0] for c in cues if clean_text(decide.srt_text(lines, c)))
    return f"mkvmerge drops {dropped} of its cues" if dropped else None


def srt_blocks(text, sep=" "):
    """[[start ms, end ms, text]] of the cues of a SubRip text in file order, as mkvmerge reads them, see
    decide.srt_read(). The lines of each text are joined by sep. A cue with no text gives the text ""."""
    lines, _, cues, _ = decide.srt_read(text)
    return [[c[0], c[1], decide.srt_text(lines, c, sep)] for c in cues]


def srt_cues(text, shift=0):
    """[(start ms, end ms, text)] of a SubRip text, sorted, for the proof. The text drops its tags and folds its
    whitespace, and an empty cue drops, see srt_blocks() and clean_cues(). shift is added to every time, in ms."""
    return clean_cues(srt_blocks(text), shift)


def clean_cues(blocks, shift=0):
    """srt_cues() of the cues of srt_blocks()."""
    return sorted((a + shift, b + shift, clean_text(t)) for a, b, t in blocks if clean_text(t))


def clean_text(t):
    """The text of a cue with no tags and its whitespace folded, as srt_cues() compares it."""
    # A tag holds no space: "July</i><font>." is "July.". ffmpeg writes a run of spaces in timed text as ASS hard spaces
    # (\h) and line breaks as \N, some of them only on one side.
    return " ".join(re.sub(r"\\[hNn]", " ", re.sub(r"<[^>]*>|\{\\[^}]*\}", "", t)).split())


def zero_cues(a, b):
    """(the cues b with each zero-length cue of a put back, the start in seconds of each one put back). a and b are
    srt_cues() of the original and the new file. An MP4 timed-text sample may start and end at the same time, beside
    another cue at that start. The MP4 never shows it, and mkvmerge gives it a length. It passes when the new cue has
    the same start and text and ends at or before the next later start. Cues pair by start and text, because the sort
    can put the two cues of one start the other way round. cue_fault() then checks every other cue."""
    b, back = list(b), []
    for s, e, text in a:
        if s != e:
            continue
        later = next((c[0] for c in a if c[0] > s), None)
        if later is None:
            continue
        k = next((i for i, c in enumerate(b) if abs(c[0] - s) <= 2 and c[2] == text and c[0] != c[1] and c[1] <= later + 2), None)
        if k is not None:
            b[k] = (s, e, text)
            back.append(s / 1000)
    return sorted(b), back


def cue_fault(what, a, b, last_end=True):
    """Why the cue lists a and b of srt_cues() differ, or None. A time may move by 2 ms, the rounding of two timescales.
    last_end False lets the end of the last cue differ: mkvmerge ends the last MP4 timed-text sample early, where the
    MP4 lets it run to the end of the track."""
    if len(a) != len(b):
        return f"{what} holds {len(b)} cues in the new file, {len(a)} in the original"
    for n, (x, y) in enumerate(zip(a, b), 1):
        if x[2] != y[2]:
            return f"{what} differs at {content.hms(x[0] / 1000)}: {x[2][:60]!r} against {y[2][:60]!r}"
        if abs(x[0] - y[0]) > 2 or (abs(x[1] - y[1]) > 2 and (last_end or n < len(a))):
            return (f"{what} times the cue {x[2][:40]!r} {y[0] / 1000:.3f} to {y[1] / 1000:.3f} s in the new file, "
                    f"{x[0] / 1000:.3f} to {x[1] / 1000:.3f} s in the original")
    return None


def ff_streams(path):
    """(ffprobe's format name, its streams, the format duration in seconds) of path. Raises when ffprobe reads no stream."""
    r = checks.run_bounded(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", path], 120, use="proof.ff_streams",
                           capture_output=True, text=True, errors="replace")
    d = ff.loads(r, "{}") if r.returncode == 0 else {}
    if not d.get("streams"):
        raise RuntimeError(f"ffprobe read no stream: {config.mask(r.stderr.strip())[-200:]}")
    f = d.get("format") or {}
    return f.get("format_name") or "", d["streams"], float(f.get("duration") or 0)


def secs(t, unit=""):
    """A time of a packet in seconds as a refusal names it, with unit, or "no time" when the read gave none."""
    return "no time" if t is None else f"{t:.3f}{unit}"


def media_streams(streams):
    """The video, audio and subtitle streams a conversion carries: every one but a cover picture."""
    return [s for s in streams if s.get("codec_type") in ("video", "audio", "subtitle") and not (s.get("disposition") or {}).get("attached_pic")]


# A line of a subtitle stream's decoder, as ffmpeg 7 names it: "[sist#0:2/mov_text @ 0x..] [dec:mov_text @ 0x..] Error
# decoding subtitles: Invalid data found when processing input". Timed text that is not UTF-8 prints it, and its read
# exits 0, or 69 when most cues fail. The video and the audio still read, so packet_hashes() never counts it as damage.
SUB_DECODER = re.compile(r"\[sist#")


class ReadFailed(RuntimeError):
    """ffmpeg did not read the file at path cleanly, see packet_hashes()."""
    def __init__(self, path, text):
        super().__init__(text)
        self.path = path


def bad_lines(stderr):
    """The lines of the stderr of an ffmpeg read with -v error that show a failed read. ffmpeg decodes a few frames of
    each stream while it opens a file, and a decoder may complain there: "[mp3float @ ..] Header missing", "[h264 @ ..]
    decode_slice_header error". ffprobe says the same, and the packets still read. A line about a chapter names no packet,
    see decide.chapter(). Any other line is a failed read."""
    return [line for line in stderr.splitlines() if not decide.chapter(line) and (
            line.strip() and not re.match(r"\[(\w+) @ 0x[0-9a-f]+\]|\s+Last message repeated", line)
            or re.match(r"\[(matroska|mov|avi|mpegts|asf|mpeg|flv|webm|ipod|mp4|srt|framemd5|in#|out#|filter_units|aac_adtstoasc|"
                        r"h264_mp4toannexb|pcm_rechunk)\b", line))]


SPU_TICK = 1024 / 90000   # seconds of one unit of the delay of a VobSub control sequence


def spu_masked(b):
    """(the VobSub packet b with the delay of each control sequence set to 0, [those delays in SPU_TICK units]). A
    packet holds its size, the offset of its first control sequence, the image, then the sequences. Each one starts
    with its 2-byte delay, then the offset of the next one, its own for the last. The last one stops the cue. mkvmerge
    sets the stop delay from the block's duration, so a ratio or a cue moved before 0 changes it, see prove()."""
    b, at, seen, delays = bytearray(b), int.from_bytes(b[2:4], "big"), set(), []
    while at + 4 <= len(b) and at not in seen:
        seen.add(at)
        delays.append(int.from_bytes(b[at:at + 2], "big"))
        b[at:at + 2] = b"\0\0"
        at = int.from_bytes(b[at + 2:at + 4], "big")
    return bytes(b), delays


def packet_hashes(path, maps, bsf, texts, folder, timeout, raw=False, opts=(), nul=(), crlf=(), end_nul=(), spu=(), genpts=False, keep=()):
    """One read of path through ffmpeg with -c copy, -copyinkf and -copyts. No stream is decoded, only timed text becomes
    SubRip. -copyinkf keeps the frames before the first keyframe, which a copy drops by default in both files.
    With raw True the text streams are SubRip already and their packets are written as they are, because ffmpeg's
    SubRip decoder drops a cue whose text starts with a line break. raw may also hold the stream indexes to write so.
    maps lists ffprobe stream indexes. bsf maps a stream index to the bitstream filter its packets go through first.
    opts are input options, such as -ignore_editlist 1. genpts True reads path with -fflags +genpts. ffmpeg then gives
    a packet with no PTS the DTS of the next packet of its stream whose PTS differs from its DTS. That is the MPEG
    display rule for an I or P picture of an MPEG program stream that starts inside a PES, see prove(). nul lists the
    stream indexes of maps of ASS or SSA streams
    whose packets change as the text round trip of remux.ended_track() changes them, before their md5 counts. Each
    packet loses one NUL byte at its very end, if it holds one. HandBrake ends each ASS event so, and mkvmerge drops
    that byte. A packet of one byte keeps it. Its ReadOrder becomes its rank, see read_ranks(). The same read writes
    the packets of each such stream as they
    are, and their bytes must hash to ffmpeg's md5s. end_nul lists ASS, SSA or SubRip streams of maps whose packets
    only lose that NUL byte, as mkvmerge drops it from a track it copies, see remux.resub() and docs/design.md, "SubRip
    cues in a remux". spu lists VobSub streams of maps whose packets count as spu_masked() gives them, their delays in
    spu. crlf lists the stream indexes of maps whose packets count each CR LF as one LF before their md5 counts, in the
    same way, after the NUL cut of end_nul. mkvmerge may store a line break of a SubRip cue either way. keep lists text
    streams of maps whose packets the result holds as they are in data, for the text check of a time plan, see prove().
    Returns ({stream index: count (packets with data), empty (packets without), bytes, digest (sha256 over their md5s),
    start and end in seconds, times (the time of each packet with data, in file order), ends (its time plus its
    duration), md5s (their md5s, 16 bytes each) and sizes, for a stream of nul or end_nul nul_cut and read_order, the
    counts of packets that lost a NUL and took another ReadOrder, and for a stream of crlf
    raw_md5s, the md5s of its packets before the CR LF step, and for a stream of keep data}, {stream index in texts: its SubRip text}). A timeout
    raises, and an ffmpeg error raises ReadFailed. A read whose only errors come from a subtitle decoder raises RuntimeError, see
    SUB_DECODER."""
    out, argv = os.path.join(folder, uuid.uuid4().hex), ["ionice", "-c3", "nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-copyts", *opts,
                                                         *(("-fflags", "+genpts") if genpts else ()), "-i", path]
    srt = {i: os.path.join(folder, f"{uuid.uuid4().hex}.srt") for i in texts}
    if maps:
        argv += [a for i in maps for a in ("-map", f"0:{i}")] + ["-c", "copy", "-copyinkf"]   # frames before the first keyframe too
        argv += [a for k, i in enumerate(maps) if bsf.get(i) for a in (f"-bsf:{k}", bsf[i])] + ["-f", "framemd5", out]
    raw_of = {i: os.path.join(folder, f"{uuid.uuid4().hex}.bin") for i in (*nul, *end_nul, *spu, *crlf, *keep) if i in maps}   # those packets as they are
    for i, f in raw_of.items():
        argv += ["-map", f"0:{i}", "-c", "copy", "-copyinkf", "-f", "data", f]
    for i, f in srt.items():
        argv += ["-map", f"0:{i}", "-c:s", "copy" if raw is True or i in (raw or ()) else "srt", "-f", "srt", f]
    r = ff.run("proof.packet_hashes", argv, capture_output=True, text=True, errors="replace", timeout=timeout)
    bad = bad_lines(r.stderr)
    real = [line for line in bad if not SUB_DECODER.match(line)]
    if bad and not real:   # only the text of a subtitle failed to decode, which shows no damage, see DAMAGE
        streams = sorted({int(n) for line in bad for n in re.findall(r"sist#\d+:(\d+)", line)})
        raise RuntimeError(f"ffmpeg could not read the text of subtitle stream {', '.join(map(str, streams))} of {os.path.basename(path)}")
    if r.returncode or bad:
        raise ReadFailed(path, f"ffmpeg did not read {os.path.basename(path)} cleanly: {config.mask(chr(10).join(real) or r.stderr.strip())[-200:]}")
    tb, stats, data, at = {}, {}, {}, {}
    for i, f in raw_of.items():
        with open(f, "rb") as fh:
            data[i], at[i] = fh.read(), 0
    rank = read_ranks(out, maps, {i: b for i, b in data.items() if i in nul}) if nul and maps else {}
    with open(out) if maps else contextlib.nullcontext([]) as lines:
        for line in lines:
            if line.startswith("#tb "):
                k, frac = line[4:].split(":")
                tb[int(k)] = int(frac.split("/")[0]) / int(frac.split("/")[1])
            elif line[:1].isdigit():
                p = [x.strip() for x in line.split(",")]
                k, dts, pts, dur, size = int(p[0]), int(p[1]), int(p[2]), int(p[3]), int(p[4])
                pts = pts if abs(pts) < 1 << 62 else dts   # AVI video has a decode time only
                s = stats.setdefault(maps[k], {"count": 0, "empty": 0, "bytes": 0, "digest": hashlib.sha256(), "rest": hashlib.sha256(),
                                               "start": None, "end": None, "times": [], "ends": [], "md5s": bytearray(), "sizes": array.array("L"),
                                               **(dict(nul_cut=0, read_order=0) if maps[k] in data and maps[k] in (*nul, *end_nul) else {}),
                                               **({"raw_md5s": bytearray()} if maps[k] in data and maps[k] in crlf else {}),
                                               **({"spu": []} if maps[k] in data and maps[k] in spu else {}),
                                               **({"data": []} if maps[k] in data and maps[k] in keep else {})})
                if size and maps[k] in data:   # the packet as it is, then as the text round trip gives it
                    b, at[maps[k]] = data[maps[k]][at[maps[k]]:at[maps[k]] + size], at[maps[k]] + size
                    if hashlib.md5(b).hexdigest() != p[5]:
                        raise ReadFailed(path, f"the packets ffmpeg wrote of stream {maps[k]} differ from the ones it hashed")
                    c = b   # the packet as the rules below change it, in their order
                    if maps[k] in keep:
                        s["data"].append(b)
                    if maps[k] in spu:
                        c, delays = spu_masked(b)
                        p[5] = hashlib.md5(c).hexdigest()
                        s["spu"].append(delays)
                    if maps[k] in end_nul:
                        c = b[:-1] if size > 1 and b.endswith(b"\0") else b
                        s["nul_cut"] += len(c) < size
                        size, p[5] = len(c), hashlib.md5(c).hexdigest()
                    if maps[k] in nul:
                        c = b[:-1] if size > 1 and b.endswith(b"\0") else b
                        s["nul_cut"] += len(c) < size
                        if maps[k] in rank:
                            old, _, rest = c.partition(b",")
                            new = b"%d" % rank[maps[k]][int(old)]
                            c, s["read_order"] = new + b"," + rest, s["read_order"] + (new != old)
                        size, p[5] = len(c), hashlib.md5(c).hexdigest()
                    if maps[k] in crlf:   # after the end NUL cut of a SubRip stream
                        s["raw_md5s"] += bytes.fromhex(p[5])
                        lf = c.replace(b"\r\n", b"\n")
                        size, p[5] = len(lf), hashlib.md5(lf).hexdigest()
                if size:
                    s["but_last"], s["last"], s["last_pts"] = s["digest"].copy(), size, round(pts * tb[k], 3) if abs(pts) < 1 << 62 else None
                    if s["count"]:   # rest: every packet but the first, but_ends: every one but the first and the last
                        s["but_ends"] = s["rest"].copy(); s["rest"].update(p[5].encode())
                    else:
                        s["first"], s["first_pts"] = size, s["last_pts"]
                    s["count"] += 1; s["bytes"] += size; s["digest"].update(p[5].encode())
                    s["times"].append(pts * tb[k] if abs(pts) < 1 << 62 else None)
                    s["ends"].append((pts + dur) * tb[k] if abs(pts) < 1 << 62 else None)
                    s["md5s"] += bytes.fromhex(p[5]); s["sizes"].append(size)
                else:
                    s["empty"] += 1
                if abs(pts) < 1 << 62:   # AV_NOPTS_VALUE has no time
                    s["start"] = min(pts * tb[k], s["start"] if s["start"] is not None else float("inf"))
                    s["end"] = max(s["end"] or 0, (pts + dur) * tb[k])
    if any(at[i] != len(b) for i, b in data.items()):
        raise ReadFailed(path, "ffmpeg wrote more packet bytes of a stream than it hashed")
    for s in stats.values():
        s.update(digest=s["digest"].hexdigest(), start=round(s["start"] or 0, 3), end=round(s["end"] or 0, 3))
        s["but_last"] = s["but_last"].hexdigest() if "but_last" in s else None
        s["but_first"], s["but_ends"] = s.pop("rest").hexdigest(), s["but_ends"].hexdigest() if "but_ends" in s else None
    texts = {}
    for i, f in srt.items():
        with open(f, encoding="utf-8", errors="replace") as fh:
            texts[i] = fh.read()
    return stats, texts


def read_ranks(md5, maps, data):
    """{stream index: {ReadOrder: its rank}} of each ASS or SSA stream of data, {stream index: its packets as they
    are}, whose ReadOrders are unique integers. md5 is the framemd5 file of the read of maps that gives each packet's
    size. ReadOrder is the first field of each packet. mkvextract writes the events in ReadOrder order, and mkvmerge
    numbers the lines it reads from 0, so the text round trip of remux.ended_track() gives each event the rank of its
    ReadOrder. HandBrake may skip a ReadOrder, so its events then take new ones. A stream whose ReadOrders repeat, or
    hold anything but digits, gets no entry, and its packets must keep their ReadOrders."""
    sizes = {i: [] for i in data}
    with open(md5) as f:
        for line in f:
            if line[:1].isdigit():
                p = line.split(",")
                if maps[int(p[0])] in sizes and int(p[4]):
                    sizes[maps[int(p[0])]].append(int(p[4]))
    ranks = {}
    for i, n in sizes.items():
        ends = list(itertools.accumulate(n))
        heads = [data[i][e - k:e].partition(b",") for e, k in zip(ends, n)]
        orders = [int(h) for h, comma, _ in heads if comma and h.isdigit()]
        if len(orders) == len(heads) and len(set(orders)) == len(orders):
            ranks[i] = {x: r for r, x in enumerate(sorted(orders))}
    return ranks


def packet_text(srt, md5):
    """Why the SubRip file srt does not hold the packets that the framemd5 file md5 lists, byte for byte, or None.
    ffmpeg wrote both from one read of one stream, see remux.resub(). Each cue of srt is a number, a time line, the
    packet's bytes and a blank line. Each packet's bytes must hash to its md5, in file order, and no byte may be left."""
    with open(srt, "rb") as f:
        data = f.read()
    with open(md5) as f:
        packets = [(int(p[4]), p[5]) for p in (line.split(",") for line in f if line[:1].isdigit())]
    pos = 0
    for k, (size, digest) in enumerate(packets, 1):
        m = re.compile(rb"\d+\n[^\n]* --> [^\n]*\n").match(data, pos)
        if not m:
            return f"cue {k} has no time line"
        body, pos = data[m.end():m.end() + size], m.end() + size + 2
        if hashlib.md5(body).hexdigest() != digest.strip() or data[pos - 2:pos] != b"\n\n":
            return f"cue {k} differs from its packet"
    return f"{len(data) - pos} bytes follow the last packet" if pos != len(data) else None


def event_text(path, md5, raw, codec):
    """Why the file path, which mkvextract wrote of an ASS, SSA or WebVTT track, does not hold the bytes of each packet
    that one ffmpeg read wrote into the framemd5 file md5 and, as they are, into the file raw, or None, see
    remux.resub(). Each packet's bytes must hash to its md5, and no byte may be left. mkvextract writes each event
    again with its times, so the file must hold the text of every packet, byte for byte: the fields of an ASS or SSA
    event after its Layer, and the payload of a WebVTT cue. A line break counts as LF."""
    with open(md5) as f:
        sizes = [(int(p[4]), p[5].strip()) for p in (line.split(",") for line in f if line[:1].isdigit())]
    with open(raw, "rb") as f:
        data = f.read()
    packets, pos = [], 0
    for k, (size, digest) in enumerate(sizes, 1):
        packets.append(data[pos:pos + size])
        pos += size
        if hashlib.md5(packets[-1]).hexdigest() != digest:
            return f"packet {k} differs from its md5"
    if pos != len(data):
        return f"{len(data) - pos} bytes follow the last packet"
    with open(path, "rb") as f:
        text = f.read().replace(b"\r\n", b"\n")
    if codec == "S_TEXT/WEBVTT":
        want, have = [b.replace(b"\r\n", b"\n") for b in packets], []
        for block in re.split(rb"\n\n+", text):
            lines = block.strip(b"\n").split(b"\n")
            k = next((n for n, line in enumerate(lines[:2]) if b" --> " in line), None)
            have += [] if k is None else [b"\n".join(lines[k + 1:])]
    else:   # a packet is "ReadOrder,Layer,Style,...,Text", and a line "Dialogue: Layer,Start,End,Style,...,Text"
        want = [b.split(b",", 2)[-1].rstrip(b"\0") for b in packets]
        have = [line.split(b",", 3)[-1] for line in text.split(b"\n") if line.startswith(b"Dialogue:")]
    return None if sorted(want) == sorted(have) else "the extracted text does not hold the bytes of each packet"


def timed_packets(path, indexes, streams=None):
    """{stream index: [(start, end in seconds, the bytes of its text)]} of the MP4 timed-text streams indexes of path.
    streams is ff_streams()' list, read here when it is None. Its id names each stream's track_ID. The times are the sample tables' as the edit
    list presents them, see mp4.track(), and a sample the edit list cuts gives no entry. Each sample's bytes are read
    at its byte in the file, so no text is decoded. Each sample holds a 2-byte length, the text in that many bytes,
    then style boxes, which go, as mkvmerge drops them. A sample with no text gives no entry. A read that fails raises
    RuntimeError, and so does a sample shorter than its length."""
    name = os.path.basename(path)
    r = mp4.samples(path)
    if r["error"]:
        raise RuntimeError(f"the sample tables of {name} do not read: {r['error']}")
    streams = ff_streams(path)[1] if streams is None else streams
    tracks, ids, out = {t["id"]: t for t in r["tracks"]}, {s["index"]: int(s.get("id") or "0", 16) for s in streams}, {}
    with open(path, "rb") as f:
        for i in indexes:
            if (t := tracks.get(ids.get(i))) is None:
                raise RuntimeError(f"ffprobe names no track of the moov of {name} for stream {i}")
            out[i] = []
            for k in range(len(t["time"])):
                if t["tag"][k] == mp4.CUT or not t["size"][k]:
                    continue
                f.seek(t["place"][k])
                b = f.read(t["size"][k])
                n = int.from_bytes(b[:2], "big")
                if len(b) < 2 + n:
                    raise RuntimeError(f"a timed-text sample of stream {i} at {t['time'][k] / 1e9:.3f} s holds {len(b)} bytes, less than its text")
                if n:
                    out[i].append((t["time"][k] / 1e9, (t["time"][k] + t["dur"][k]) / 1e9, b[2:2 + n]))
    return out


def timed_srt(cues, shift=0.0):
    """The SubRip bytes of the cues of timed_packets(), each time moved by shift seconds and kept to the millisecond.
    The number lines, the time lines and the blank lines are ASCII. Each cue holds the bytes of its packet's text as
    they are, see remux.keep_broken()."""
    stamp = lambda t: (lambda v: b"%02d:%02d:%02d,%03d" % (v // 3600000, v // 60000 % 60, v // 1000 % 60, v % 1000))(max(0, round((t + shift) * 1000)))
    return b"".join(b"%d\n%s --> %s\n%s\n\n" % (k, stamp(a), stamp(e), t) for k, (a, e, t) in enumerate(cues, 1))


def utf8(b):
    """Whether the bytes b are valid UTF-8."""
    try:
        b.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def packet_places(path, folder, timeout, clean=False):
    """{stream index: (times, places, durations)} of path from one ffprobe read, each an array per packet with data,
    in file order: the time and the duration in seconds (NaN for none) and the file position (-1 for none). prove()
    reads a Matroska file with stored_places() instead, because ffmpeg estimates the times of the frames of a lace.
    Matroska stores no decode times, so ffmpeg guesses them from the display times. A frame stored far ahead of the frames it
    displays after breaks that guess. ffmpeg's muxer then logs "Non-monotonic DTS", which -v error hides, and moves a
    few packet times of packet_hashes(). The same muxer moves a time that a file stores lower than the time before it
    in the file. ffprobe only demuxes, so it reads the times the file stores. A packet with no display time takes its
    decode time: a VC-1 track in VfW mode stores decode times, and ffprobe reads no display time there. The lines are
    read as they come, into arrays, so a film of a million packets holds about 24 MB. A timeout or an ffprobe error
    raises. A decoder message of the stream probe may show, as in packet_hashes(), so only the exit code counts. With
    clean, any other line of stderr raises too, see bad_lines(). ffprobe reads past damage that mkvmerge drops, and it
    names the damage there. A packet with side data ends its line with one more field. stderr goes to a file in
    folder."""
    argv = ["ionice", "-c3", "nice", "-n", "19", "ffprobe", "-v", "error", "-show_entries",
            "packet=stream_index,pts_time,dts_time,duration_time,size,pos", "-of", "csv=p=0", path]
    out, nan = {}, float("nan")
    with open(os.path.join(folder, f"{uuid.uuid4().hex}.err"), "w+") as err:
        r = ff.popen("proof.packet_places", argv, stdout=subprocess.PIPE, stderr=err)
        try:
            for line in ff.Pipe(r, timeout).lines():   # raises TimeoutExpired after timeout seconds
                p = line.split(",")
                if len(p) >= 6 and p[4] not in ("0", "N/A"):
                    times, places, durations = out.get(int(p[0])) or out.setdefault(int(p[0]), (array.array("d"), array.array("q"), array.array("d")))
                    t = p[1] if p[1] != "N/A" else p[2]
                    times.append(nan if t == "N/A" else float(t))
                    places.append(-1 if p[5].strip() == "N/A" else int(p[5]))
                    durations.append(nan if p[3] == "N/A" else float(p[3]))
            code = r.wait()
        finally:   # ffprobe must not run on, or the system refused its stop, see ff.stop()
            r.stdout.close()
            ff.stop(r)
        ff.check_stop()   # a stop killed ffprobe, so the read is cut short
        err.seek(0)
        text = err.read()
        bad = bad_lines(text) if clean and not code else []
        if code or bad:
            raise RuntimeError(f"ffprobe did not read the packets of {os.path.basename(path)}: {config.mask((bad[0] if bad else text).strip())[-200:]}")
    return out


STORED = ("matroska", "mov", "mpegts")   # the ffprobe formats whose times a reader of AMG gives, see stored_places()


def stored_places(path, streams, fam="matroska", folder=None, timeout=600, whole_ok=False):
    """{stream index: (times, places, durations, info)} of path from the reader of its container, in the shape of
    packet_places(): the time and the duration in seconds of each frame with data (NaN when it is not known) and its
    byte, in file order (docs/design.md, "Time reads"). fam is ffprobe's format name: Matroska reads with
    matroska.frames(), MP4 and QuickTime ("mov") with mp4.samples(), MPEG-TS and M2TS with ts.frames(). info holds the
    tick of the file's times in ns (scale), the seconds of one frame or None (frame), [count, worst s, first s] of the
    blocks that start before the block before them ends (overlaps), or None, the stored time in seconds of each such
    block whose block before is a lace (lapped), the count of frames whose time is not known (unknown), whether the last
    frame in time order has no duration (unended), and exact, True when the container stores exact times that a
    Matroska copy rounds, see
    mkv_slack(). An MP4 also gives shift, see start_plan(). An empty Matroska frame is a block too, so a frame with data
    before it has an end. PCM has no frames. Both files cut it again into packets of
    4096 samples (PROOF_BSF), and ffmpeg's pcm_rechunk times each one at the stored time of its block plus its sample
    offset. So prove() keeps those times for PCM, and only the info counts. Raises RuntimeError when the read fails,
    or when it finds other tracks than ffprobe. With whole_ok, a Matroska walk that stopped after it read every
    Cluster whole counts, see matroska.frames()."""
    if fam.startswith("mov"):
        return mp4_places(path, streams, folder, timeout)
    if fam.startswith("mpegts"):
        return ts_places(path, streams)
    try:
        r = matroska.frames(path)
        if r["error"] and not (whole_ok and r.get("whole")):
            raise ValueError(r["error"])
    except (OSError, ValueError) as ex:
        raise RuntimeError(f"the block walk of {os.path.basename(path)} failed: {ex}") from ex
    kinds = {1: "video", 2: "audio", 17: "subtitle"}
    tracks = [t for t in r["tracks"] if t["type"] in kinds and t["codec"]]
    media = sorted(media_streams(streams), key=lambda s: s["index"])
    if [kinds[t["type"]] for t in tracks] != [s["codec_type"] for s in media]:
        raise RuntimeError(f"the block walk of {os.path.basename(path)} finds the tracks {[kinds[t['type']] for t in tracks]}, "
                           f"and ffprobe the streams {[s['codec_type'] for s in media]}")
    sec = lambda v: float("nan") if v == matroska.NONE else v / 1e9
    out = {}
    for s, t in zip(media, tracks):
        keep = [k for k, f in enumerate(t["full"]) if f]
        o = t["overlaps"]
        out[s["index"]] = (array.array("d", (sec(t["time"][k]) for k in keep)), array.array("q", (t["place"][k] for k in keep)),
                           array.array("d", (sec(t["dur"][k]) for k in keep)),
                           {"scale": r["scale"], "frame": t["frame"] and t["frame"] / 1e9, "overlaps": [o[0], o[1] / 1e9, o[2] / 1e9] if o[0] else None,
                            "lapped": [sec(v) for v in t["lapped"]],
                            "unknown": sum(t["tag"][k] == matroska.UNKNOWN for k in keep),
                            "unended": t["type"] == 17 and bool(keep) and (last := max(range(len(t["time"])), key=lambda k: (t["time"][k], k))) in keep
                            and t["dur"][last] == matroska.NONE})
    return out


def mp4_places(path, streams, folder, timeout):
    """stored_places() of the MP4 or QuickTime file path. ffprobe names each stream's track_ID in its id. Each packet
    of ffprobe's read pairs with the sample that starts at its byte, so ffmpeg's own edit-list choices (the samples
    it keeps before an edit, the one it cuts at the end) never move the pairing. A time is the sample's presentation
    time, see mp4.track(). A sample the edit list cuts keeps its time on the edit's line, and info counts it in cut."""
    name = os.path.basename(path)
    try:
        r = mp4.samples(path)
    except Exception as ex:   # a reader that fails, as on a cut box header
        r = {"error": str(ex)}
    if r["error"]:
        raise RuntimeError(f"the sample tables of {name} do not read: {r['error']}")
    tracks = {t["id"]: t for t in r["tracks"]}
    pos, out = packet_places(path, folder, timeout), {}
    for s in media_streams(streams):
        t = tracks.get(int(s.get("id") or "0", 16))
        if t is None:
            raise RuntimeError(f"ffprobe names track {s.get('id')} for stream {s['index']} of {name}, and the moov holds no such track")
        at = {p: k for k, p in enumerate(t["place"]) if t["full"][k]}
        places = (pos.get(s["index"]) or ((), array.array("q"), ()))[1] if not (s.get("codec_name") or "").startswith("pcm_") else ()   # see PCM above
        ks = [at.get(p) for p in places]
        if None in ks:
            raise RuntimeError(f"ffprobe reads a packet of stream {s['index']} of {name} at byte {places[ks.index(None)]}, where no sample starts")
        out[s["index"]] = (array.array("d", (t["time"][k] / 1e9 for k in ks)), array.array("q", places), array.array("d", (t["dur"][k] / 1e9 for k in ks)),
                           {"scale": 1e9 / t["timescale"], "frame": t["frame"] and t["frame"] / 1e9, "overlaps": None, "unknown": 0,
                            "unended": False, "exact": True, "cut": sum(t["tag"][k] == mp4.CUT for k in ks), "shift": t["shift"]})
    return out


def ts_places(path, streams):
    """stored_places() of the MPEG-TS or M2TS file path. ffprobe names each stream's PID in its id. The k-th frame with
    data of a PID pairs with the k-th packet of its stream, see ts.frames(). Every audio codec of the reader splits its
    PES into frames, TrueHD and LATM AAC too. PCM gets its entry, see PCM in stored_places(). A PID the reader names no
    codec gives no frames, and the proof refuses its count. The AC-3 stream of a Blu-ray TrueHD PID takes the frames of
    its core, see ts.CORE."""
    name = os.path.basename(path)
    try:
        r = ts.frames(path)
    except (OSError, ValueError) as ex:
        raise RuntimeError(f"the PES walk of {name} failed: {ex}") from ex
    if r["error"]:
        raise RuntimeError(f"the PES walk of {name} failed: {r['error']}")
    tracks, out = {t["pid"]: t for t in r["tracks"]}, {}
    sec = lambda v: float("nan") if v == matroska.NONE else v / 1e9
    for s in media_streams(streams):
        t = tracks.get(int(s.get("id") or "0", 16))
        if t is None:
            raise RuntimeError(f"ffprobe names PID {s.get('id')} for stream {s['index']} of {name}, and the PMT lists no such PID")
        t = t["core"] if s.get("codec_name") == "ac3" and t.get("core") else t
        keep = [k for k, f in enumerate(t["full"]) if f]
        out[s["index"]] = (array.array("d", (sec(t["time"][k]) for k in keep)), array.array("q", (t["place"][k] for k in keep)),
                           array.array("d", (sec(t["dur"][k]) for k in keep)),
                           {"scale": 1e9 / 90000, "frame": t["frame"] and t["frame"] / 1e9, "overlaps": None,
                            "unknown": sum(t["tag"][k] == matroska.UNKNOWN for k in keep), "unended": False, "exact": True})
    return out


def mkv_slack(scale_a, scale_b, kind, exact=False):
    """The seconds a frame time of a Matroska file may move in a Matroska copy, the one bound of the time check for two
    Matroska files (docs/design.md, "Frame times"). scale_a and scale_b are their TimestampScales in ns. A subtitle
    keeps its stored time, and only the new file rounds it: scale_b / 2. An audio or a video block of the original
    rounds its time to a tick, so the frames of a lace and the block after it can sit up to scale_a apart from the
    DefaultDuration spacing. A copy that laces in other places times a frame from another block of the original, and
    rounds again: scale_a + scale_b / 2. A time counts from the time of the stream's first frame or the video's, and a
    new file with a coarser scale rounds that time too. So both bounds get max(0, scale_b - scale_a) / 2 more, and the
    start check of prove() takes the same bound. All bounds get 1 us more for the grid of us().

    exact is True for an original of another container that stores exact times (MP4 ticks of its timescale, TS ticks
    of 90 kHz). mkvmerge moves such a file by its earliest time, which is not on the new file's grid, and rounds each
    moved time to a tick. A time and the time it counts from (the stream's first, or the video's) each round, so a
    move between them reaches scale_b. The check of a stream's start uses the same bound, see prove()."""
    if exact:
        return (scale_b + 1000) / 1e9
    return ((scale_b / 2 if kind == "subtitle" else scale_a + scale_b / 2) + max(0, scale_b - scale_a) / 2 + 1000) / 1e9


def lags(places):
    """{stream index: its worst lag in seconds} of the packet_places() of a file. A packet's lag is how far its time
    trails the latest time of the packets before it in the file. A player reads the file in order, so a packet that
    sits minutes late never plays at its time. B-frames give the video a lag of a few frames in any file. Each stream
    is in file order already, so the streams merge by position one packet at a time."""
    runs = [filter(lambda r: r[0] >= 0 and r[2] == r[2], zip(ps, itertools.repeat(i), times)) for i, (times, ps, *_) in places.items()]
    worst, top = {}, float("-inf")
    for _, i, t in heapq.merge(*runs):
        top = max(top, t)
        worst[i] = max(worst.get(i, 0.0), top - t)
    return worst


def lag_over(new, old=0.0):
    """Whether a stream sits too far behind the other streams of a new file. new and old are its worst lag in seconds,
    see lags(), in the new file and in the original. Both round to the ms, as the records keep them. The stream fails
    when new is over LAG_SLACK and over old by more than 1 ms. A new file with video stores whole ms. A TS or MP4
    original stores 90 kHz ticks, so the copy of its step back of 1.0004 s steps back 1.001 s. So a stream may sit up
    to LAG_SLACK behind, or 1 ms further behind than in the original. A sidecar has no original stream, so old is 0 and
    LAG_SLACK alone bounds it. prove(), remux.header_checks() and remux.planned_args() take this rule."""
    ms = lambda x: round(x * 1000)
    return ms(new) > max(ms(LAG_SLACK), ms(old) + 1)


def start_plan(shift):
    """The ms of mkvmerge's --sync that gives a track ffmpeg's MP4 start rule back, for a rule that moves it shift ns
    earlier, see mp4.ffmpeg_lead(). mkvmerge takes whole ms and drops a frame it would time before 0, so the move
    rounds toward 0, and the track lands up to 1 ms later than ffmpeg plays it, under one tick of the new file."""
    return -(shift // 1000000)


def lone_cores(j, streams):
    """The ffprobe indexes of the streams of checks.truehd_cores() that mkvmerge does not read. mkvmerge 102 writes the
    core as an AC-3 track of that PID only when it finds core frames. j is the mkvmerge -J probe of the file, which
    numbers each track of a TS by its PID."""
    if (j.get("container") or {}).get("type") != "MPEG transport stream":
        return set()
    read = {(t.get("properties") or {}).get("number") for t in j.get("tracks") or [] if t.get("codec") == "AC-3"}
    return {s["index"] for s in checks.truehd_cores(media_streams(streams)) if int(s["id"], 16) not in read}


def prove(src, tmp, subs, folder, captions=None, dropped=(), retimed=None, absolute=False, ended=None, timed=None, recoded=None, synced=None,
          cores=(), refusals=None):
    """(the refusal, or None; the proof per stream). The refusal is (stream, why): why the new file tmp is not a lossless
    copy of src with the sidecars subs, and the ffprobe index of the stream of src it refuses for its packet count or
    its packet data, else None. No stream is ever decoded. A refusal of one stream lets the proof of the others go on.
    The list refusals, when given, takes the why of every refusal in order, the refusal's own first. --force-convert
    must cover each of them, see convert.convert(). Only a refusal before the streams pair ends the proof at once.
    A row refused for its packets may name the cause for the alert, see riff_tail() and repeated_header(). The
    refusal stays.

    The k-th video, audio and subtitle stream of src pairs with the k-th of its kind in tmp, and each sidecar with one
    of the subtitle streams after them. A cover picture is no stream. A pair must keep its codec, its count of packets
    with data and a sha256 over the md5 of each packet, read with -c copy. Where mkvmerge changes packets on purpose, the
    original's packets go through the same bitstream filter first, PROOF_BSF. A packet with no data (an AVI drop frame)
    holds nothing, so it does not count. Timed text, and a sidecar, must keep every cue and its text, see srt_cues().
    A SubRip cue of a sidecar that ends at its start is no cue, see misread(). Each stream must start where it started
    against the first video stream, within SYNC, and the video and the audio must end within 1 s of where they ended.
    An audio stream of an MPEG program stream starts within TIME_SLACK, because ffmpeg reads the stored PTS of each of
    its frames. A track with kept times, see convert.kept_times(), keeps each frame's time against its first frame, so
    only the start check sees a file start that is off. In an MP4 or TS such a track has stored times in both files,
    and its start check allows one tick of the new file, see mkv_slack().
    Every packet must also keep its time against its stream's first packet, see times_fault(). Those checks run for every stream, whatever passed its data.
    Each video stream must also keep its display shape, see shape_fault(). That refusal counts on its own, so a force
    of another refusal of the stream does not cover it.
    ffmpeg reads an MPEG program stream original with -fflags +genpts, see packet_hashes(). Without it a picture that
    stores no PTS takes its DTS, one frame or more before mkvmerge and the decoders show it. The video of such a
    Matroska copy keeps its stored times, see convert.kept_times(). A sorted check cannot see two pictures that swap
    their times, so each picture of the original also pairs with its block of the copy in file order.

    Some differences pass. mkvmerge drops a cut last frame, the stream's last packet, when every
    other packet matches. The proof entry names it in dropped, with its time and size. An audio stream may also lose a
    cut first frame, alone or with its cut last frame. The entry names it in
    dropped_first, and the stream's start is then its second packet, which must keep its time within TIME_SLACK. In an
    AVI whose audio header has a sample size, that packet may also start at the time of its bytes, the fragment's time
    plus its size over the header's bytes a second, within TIME_SLACK. The entry names that time in byte_time. The first
    frame of an AVI video with a plain header that opens with empty chunks may show earlier, inside them, see
    empty_lead(). The entry names it in empty_lead, and every other frame keeps its time.
    mkvmerge may instead trim that fragment. A smaller first MP3 or MP2 packet passes when every other packet matches
    and the second packet keeps its time.
    The entry names both sizes in trimmed_first. The stream may also lose its cut last frame then, when the new packet
    0 is the tail of the old one after junk, see junk_head(). A head of zeros or a stray header is junk also when the
    stream keeps its packet count. A head of other bytes then keeps the rule of a trimmed frame. Junk that holds a false
    frame header makes ffmpeg split the first packets of the original at other places. The first 2 packets of the
    original then hold the junk and the first one or 2 packets of the new file, see lead_split(). The entry names both
    counts in trimmed_first.packets.
    mkvmerge plays the junk as a delay of its bytes. In an AVI whose audio header has a sample size, the stream may then
    start at the junk's size over the header's bytes a second, within TIME_SLACK, when that time is JUNK_TIME_MAX at
    most. The first packet after the head that ffmpeg times by its bytes must then come within CHUNK_MAX of the start
    and keep its time in the new file within TIME_SLACK. That packet opens the second chunk, or a block of the header's
    sample size when ffmpeg reads the chunk in such blocks. The entry names the start and that packet in byte_time.
    Junk that is the tail of a cut frame passes only so. Zeros and a header that fail that start keep the check of the
    first packet after the head against ffmpeg's time. The new file must then still hold the first packet that ffmpeg
    times by its bytes at its time, when there is one. Junk that lasts more than JUNK_TIME_MAX at that rate refuses,
    and the entry names its time in trimmed_first.junk_time. The new file may also hold one packet more, the sample an
    MP4's edit list cuts off. A read with -ignore_editlist must then match it, see edit_list_sample(), and the entry
    names it in edit_list. The time check leaves that one packet out. When src and
    tmp are both Matroska, the times and ends of every stream are the ones its blocks store or RFC 9559 defines, see
    stored_places() (docs/design.md, "Frame times"). ffmpeg's read moves a time that a file stores lower than the
    time before it in the file, and it estimates the times of the frames of a lace. A walk of the blocks reads
    neither. The frames pair in file order, and each time may move mkv_slack(), the rounding of the two files. A
    subtitle's stored time is measured against the video's start, or against 0 with absolute. ffmpeg moves a time
    that goes back 2 ms or less with no warning, see remux.moved_tracks(), and such a move refuses here. mkvmerge times
    the TrueHD frames of a copy again, 0.83 ms each, up to 1 ms off the times of the source. Both times are right. Each
    file rounds the same 1/1200 s frame grid to whole ms from its own start phase, so the two can differ by 1 ms, the
    bound mkv_slack() gives. A frame whose time the file does not define drops out of that check, and the entry counts
    it. When the walk and ffmpeg count other frames of a stream, the proof refuses. When the time check fails on a
    Matroska tmp of another container, the times of that stream as its blocks store them decide. The entry names it in
    times.reread.

    A few more packets may go at the ends when every other packet matches in order, see ends_lost(): up to END_LOSS
    video packets at the end, junk and cut frames at the ends of an audio stream, and an audio lead of at most
    LEAD_LOSS seconds, whatever it holds. The entry names them in dropped_start and dropped_end. The first kept packet
    after a lead must keep its time within TIME_SLACK. An HEVC or VC-1 packet 0 may also hold units of the codec header more, see header_units(), named in header_units. A zero-length timed-text cue may get a length, see zero_cues(), named in zero_length.  captions maps the stream index of
    a CEA-608 track to the SubRip file convert_captions() wrote. The track pairs with a subtitle stream after the kept
    ones, and its text must match.

    dropped holds the stream indexes of src that the remux left out on purpose, a subtitle that does not match the
    audio. cores holds the stream indexes of src of lone_cores(), which mkvmerge does not write. They pair with no
    stream of tmp, and the proof refuses one that holds a frame. retimed maps the k-th subtitle stream of src, from 0,
    to the fix of subsync.timing() that the remux applied: its packets must match, and its times are compared as the
    fix moves them, a time before 0 at 0. Each cue with a duration must keep its length as the fix moves its start and its end, within TIME_SLACK. A cue the fix
    moves before 0 runs from 0 to its moved end, and 1 ms when that end lies before 0, see remux.moved_tracks(). absolute
    holds each stream to its own start time too, within SYNC, for a remux that must move no stream. The other checks
    compare each start with the video's, so a remux that moved every stream would pass them. ended maps the k-th
    subtitle stream of src to the planned end of each of its packets, in seconds, from the flash fix: its packets and
    starts must match as before, and each end must be the planned one, moved by its fix when it is retimed too. timed
    maps the k-th subtitle stream of src to [(start, end, text)] of each of its packets in seconds, from a time plan of
    remux.time_plan(): its packets must match, each start and end must be the planned one within TIME_SLACK, and each
    packet of src must hold the text of its row, as subtitles.cue_text() reads it. So a row pairs with its own cue. A
    stream in ended or timed whose original holds a cue with no duration is refused: its end is not known, and the
    plan's end for it is made up. An ASS stream in ended or timed comes back through mkvextract and mkvmerge, which
    drop the NUL byte HandBrake puts at the very end of each event. So each packet of the original that ends in a NUL
    is compared without that one byte, see packet_hashes(), and the entry counts those packets in nul_cut. mkvmerge
    also numbers the events from 0 in ReadOrder order. So each packet of the original is compared with the rank of
    its ReadOrder in its place, when its stream's ReadOrders are unique integers, see read_ranks(). The entry counts
    the packets whose ReadOrder changed in read_order. The spaces at the end of an event stay, see
    remux.KEEP_PACKETS. mkvmerge drops that NUL byte from an ASS, SSA or SubRip track it
    copies too, so each packet of every other ASS, SSA or SubRip stream is compared without it, and nothing else, see
    docs/design.md, "SubRip cues in a remux". mkvmerge sets
    the delay of the stop command inside each packet of a VobSub stream in retimed from the cue's new length. So those
    packets are compared with their delays at 0, see spu_masked(), and each delay of the new file must be the old one
    over the rate, within one SPU_TICK. The stop delay of a cue the fix moved before 0 must be its length from 0 to the
    original's end moved by the fix. mkvmerge
    writes each line break of a SubRip packet as CRLF, and a source may store LF. So each packet of a SubRip stream is
    compared with each CR LF as one LF in both files, after that NUL cut, and the entry counts the packets whose line
    breaks changed in crlf. Any other difference of a byte still refuses. recoded maps the k-th subtitle
    stream of src, a SubRip track, to a function that gives the cues of the new text from srt_blocks() of the original's
    text, see remux.resub(). The proof compares text then: the new stream must hold those cues, and they must keep the
    original's count and times."""
    fa, sa, _ = ff_streams(src)
    fb, sb, _ = ff_streams(tmp)
    if fb.startswith("matroska") and (layout := checks.layout_of(tmp)):   # a player may not find the tracks, see checks.layout_fault()
        return (None, f"the header layout of the new file breaks the Matroska rules: {layout}"), []
    a, b, fam = [s for s in media_streams(sa) if s["index"] not in dropped and s["index"] not in cores], media_streams(sb), fa.split(",")[0]
    if unknown := next((s for s in (*a, *b) if not s.get("codec_name")), None):   # as ffprobe 7.1 reads a WebVTT track in Matroska
        side = "original" if unknown in a else "new file"
        return (None, f"ffprobe names no codec for stream {unknown['index']} of the {side}, so the proof cannot read it"), []
    by_sub = lambda m: {s["index"]: m[k] for k, s in enumerate(s for s in a if s["codec_type"] == "subtitle") if k in m}
    moved, lengthened, planned, recoded = by_sub(retimed or {}), by_sub(ended or {}), by_sub(timed or {}), by_sub(recoded or {})
    nul = [s["index"] for s in a if s["codec_name"] in ("ass", "ssa") and (s["index"] in lengthened or s["index"] in planned)]   # see packet_hashes()
    end_nul = [s["index"] for s in a if s["codec_name"] in ("ass", "ssa", "subrip") and s["index"] not in nul]
    spu = [s["index"] for s in a if s.get("codec_name") == "dvd_subtitle" and s["index"] in moved]
    crlf = [s["index"] for s in a if s["codec_name"] == "subrip"]
    pairs, proof = [], []
    captions = captions or {}
    for kind in ("video", "audio", "subtitle"):
        x, y = [s for s in a if s["codec_type"] == kind and s["index"] not in captions], [s for s in b if s["codec_type"] == kind]
        cc = [s for s in a if s["codec_type"] == kind and s["index"] in captions]   # after the kept tracks, as convert_cmd() orders them
        want = len(x) + len(cc) + (len(subs) if kind == "subtitle" else 0)
        if len(y) != want:
            return (None, f"the new file holds {len(y)} {kind} streams, not {want}"), proof
        pairs += [(s, t, None) for s, t in zip(x, y)] + [(s, t, captions[s["index"]]) for s, t in zip(cc, y[len(x):])]
        pairs += [(None, t, sc) for t, sc in zip(y[len(x) + len(cc):], subs)] if kind == "subtitle" else []
    for s, t, sc in pairs:
        if s and not sc and s["codec_name"] not in TIMED_TEXT and s["codec_name"] != t["codec_name"]:
            return (None, f"stream {s['index']} changed its codec from {s['codec_name']} to {t['codec_name']}"), proof
    packets = [(s, t) for s, t, sc in pairs if s and not sc and s["codec_name"] not in TIMED_TEXT and s["index"] not in recoded]
    text = [(s, t) for s, t, sc in pairs if s and not sc and (s["codec_name"] in TIMED_TEXT or s["index"] in recoded)]
    rule = lambda c: proof_bsf(fam, c)
    bsf = {s["index"]: rule(s["codec_name"]) for s, _ in packets if rule(s["codec_name"])}
    timeout = max(600, os.path.getsize(src) / PROOF_RATE)
    pool = concurrent.futures.ThreadPoolExecutor(4)   # every read at once: the proof then takes about as long as the remux
    try:
        read = lambda p, f, ss: pool.submit(stored_places, p, ss) if f.startswith("matroska") else \
            pool.submit(stored_places, p, ss, f, folder, timeout) if f.startswith(STORED) else pool.submit(packet_places, p, folder, timeout)
        pa_, pb_ = read(src, fa, sa), read(tmp, fb, sb)
        a_ = pool.submit(packet_hashes, src, [s["index"] for s, _ in packets], {i: f[0] for i, f in bsf.items() if f[0]},
                         [s["index"] for s, _ in text], folder, timeout, raw=set(recoded), **({"nul": nul} if nul else {}),
                         **({"end_nul": end_nul} if end_nul else {}), **({"spu": spu} if spu else {}),
                         **({"crlf": crlf} if crlf else {}), **({"genpts": True} if fam == "mpeg" else {}),
                         **({"keep": list(planned)} if planned else {}))
        b_ = pool.submit(packet_hashes, tmp, [t["index"] for _, t in packets], {t["index"]: bsf[s["index"]][1] for s, t in packets
                                                                                 if bsf.get(s["index"], ("", ""))[1]},
                         [t["index"] for _, t in text] + [t["index"] for s, t, sc in pairs if sc], folder, timeout, raw=True,
                         **({"crlf": [t["index"] for s, t in packets if s["index"] in crlf]} if crlf else {}),
                         **({"spu": [t["index"] for s, t in packets if s["index"] in spu]} if spu else {}))
        left = {a_, b_, pa_, pb_}
        while left:   # 0.5 s at a time, so a stop raises between two waits, and a failed read at once
            done, left = concurrent.futures.wait(left, 0.5, concurrent.futures.FIRST_EXCEPTION)
            for f in done:
                f.result()
            ff.check_stop()
        (ha, ta), (hb, tb), pa, pb = a_.result(), b_.result(), pa_.result(), pb_.result()
    except BaseException:   # a stop or a failed read: no ffmpeg of the proof reads on. The pool's threads reap them.
        for pid in ff.kill_children():
            ff.refused(pid)
        raise
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    whys, first = [], None   # every refusal in order, and the stream of a core that refused first
    for i in sorted(cores):   # see lone_cores()
        if n := len((pa.get(i) or ((),))[0]):
            pid = next(s.get("id") for s in sa if s["index"] == i)
            main = next(s["index"] for s in sa if s.get("codec_name") == "truehd" and s.get("id") == pid)
            whys.append(f"stream {i} holds {n} frames of the AC-3 core of TrueHD stream {main}, and mkvmerge left it out")
            first = i if first is None else first
    stored = fa.startswith(STORED) and fb.startswith(STORED)   # each time as the file stores or its spec defines it, see stored_places()
    codecs = ({s["index"]: s.get("codec_name") or "" for s in sa}, {s["index"]: s.get("codec_name") or "" for s in sb})
    base = min((ms for i, ms in (synced or {}).items() if i not in {s["index"] for s in sa if s.get("codec_type") == "video"}), default=0)
    for h, places, codec, f in ((ha, pa, codecs[0], fa), (hb, pb, codecs[1], fb)) if stored else ():
        lift, kept = 0.0, []   # seconds from ffmpeg's clock of a TS to the reader's, which take a PTS wrap apart
        for i, x in h.items():
            if (got := places.get(i)) is None or codec.get(i, "").startswith("pcm_"):   # see PCM in stored_places()
                kept.append(x)
                x["stored"], x["info"] = (True, got[3] if len(got) > 3 else {}) if got else (False, {})
                continue
            if len(got[0]) != len(x.get("times") or []):   # the reader and ffmpeg count other frames
                x["walked"] = len(got[0])
                kept.append(x)
                continue
            if f.startswith("mpegts") and (pair := next(((a, b) for a, b in zip(got[0], x["times"]) if a == a and b is not None), None)):
                lift = round((pair[0] - pair[1]) / TS_WRAP) * TS_WRAP
            x["times"] = [None if t != t else t for t in got[0]]
            x["ends"] = [None if t is None else t + (d if d == d else 0) for t, d in zip(x["times"], got[2])]   # no duration: at its time
            x["stored"], x["info"] = True, got[3] if len(got) > 3 else {}
            shift = x["info"].get("shift", 0) if h is ha else 0
            move = (synced or {}).get(i, 0) - base   # against the other tracks, see convert.mp4_sync()
            if h is ha and (shift or move):   # ffmpeg's MP4 start rule, see start_plan()
                if move != start_plan(shift):
                    x["sync_fault"] = (move, start_plan(shift))
                else:   # the exact move the conversion asked of mkvmerge
                    r = (shift + start_plan(shift) * 1000000) / 1e9
                    x["times"], x["ends"] = [None if t is None else t + r for t in x["times"]], [None if e is None else e + r for e in x["ends"]]
            known = [(t, e) for t, e in zip(x["times"], x["ends"]) if t is not None]   # start and end as the reader gives them
            if known:
                x["start"], x["end"] = min(t for t, _ in known), max(e for _, e in known)
        for x in kept if lift else ():   # a PCM stream keeps ffmpeg's times, and they move to the reader's clock
            x["times"], x["ends"] = [None if t is None else t + lift for t in x["times"]], [None if e is None else e + lift for e in x["ends"]]
            x["start"], x["end"] = x["start"] + lift, x["end"] + lift
    none = {"count": 0, "empty": 0, "digest": "", "start": 0, "end": 0}
    heads, leads = convert.avi_heads(src) if fam == "avi" else [], {}   # each stream's own header, and its first frame that moved
    for s, t in packets:   # an AVI video that opens with empty chunks, see empty_lead()
        x = ha.get(s["index"])
        if s["index"] < len(heads) and (gap := empty_lead(heads[s["index"]], x, hb.get(t["index"]))):
            k = x["times"].index(min(x["times"]))
            leads[s["index"]] = {"pts": round(x["times"][k], 3), "moved": round(-gap[0], 3), "empty": round(gap[1], 3)}
            x["times"][k] -= gap[0]   # the first frame where the new file shows it, so the time check holds every other frame
            x["start"] = round(x["start"] - gap[0], 3)   # and the starts of the other streams count from it, in ms as packet_hashes() gives them
    video = lambda h, side: min(((h.get(p[side]["index"]) or none)["start"] for p in packets if p[0]["codec_type"] == "video"), default=0)
    va, vb, fault, stream = video(ha, 0), video(hb, 1), (whys or [None])[0], first
    for s, t in packets:
        x, y, name = ha.get(s["index"]) or none, hb.get(t["index"]) or none, f"{s['codec_type']} {s['index']}"
        f = bsf.get(s["index"]) or (None, None)
        proof.append(dict(stream=name, codec=s["codec_name"], method="packets" + (f", original through {f[0]}" if f[0] else "")
                          + (f", new file through {f[1]}" if f[1] else ""),
                          count=x["count"], **({"empty": x["empty"]} if x["empty"] else {}), **{c: x[c] for c in ("nul_cut", "read_order") if x.get(c)},
                          hash=x["digest"][:16],
                          match=(x["count"], x["digest"]) == (y["count"], y["digest"]), start=[round(x["start"] - va, 3), round(y["start"] - vb, 3)],
                          **({"empty_lead": leads[s["index"]]} if s["index"] in leads else {})))
        if proof[-1]["match"] and (n := sum(x["raw_md5s"][k:k + 16] != y["raw_md5s"][k:k + 16] for k in range(0, len(x.get("raw_md5s") or b""), 16))):
            proof[-1]["crlf"] = n   # packets whose line breaks changed between LF and CRLF, and nothing else
        xt, yt, xs, why, ycut, bad = x.get("times") or [], y.get("times") or [], x["start"], None, slice(None), None   # bad: refused for its packets
        lead = None   # what the new file lost at the start, a cut first frame or a short lead, see ends_lost()
        both = x.get("stored") and y.get("stored")   # stored times in both files: one bound for every time and the start
        ia, ib = (x["info"], y["info"]) if both else ({}, {})
        slack = mkv_slack(ia.get("scale", 1e6), ib.get("scale", 1e6), s["codec_type"], ia.get("exact")) if both else None
        sync = slack if both else SYNC   # a start counts from the video's start, which the slack holds, see mkv_slack()
        # A program stream's audio frames keep their stored PTS in ffmpeg's read, so a copy keeps their start to the tick
        # too. That holds the file start of their kept times, see convert.kept_times().
        sync = min(sync, TIME_SLACK) if fam == "mpeg" and s["codec_type"] == "audio" else sync
        # mkvmerge times AVI audio whose header has a sample size by its bytes, at dwRate * dwSampleSize / dwScale bytes a
        # second. ffmpeg times the frames of a chunk from the time of the chunk, a frame each.
        h = heads[s["index"]] if s["index"] < len(heads) else {}
        byte_rate = h["rate"] * h["size"] / h["scale"] if h.get("type") == b"auds" and h["size"] and h["scale"] and h["rate"] else None
        if s["index"] in moved:   # the times the fix gives, see remux.moved_tracks()
            fx = moved[s["index"]]
            to = lambda t: max(0.0, (t - float(fx["offset"])) / float(fractions.Fraction(fx["rate"])))   # unrounded, see mkv_slack()
            xt, xs = [None if t is None else to(t) for t in xt], to(xs)
            proof[-1].update(retimed=fx, start=[round(xs - va, 3), proof[-1]["start"][1]])
        if s["index"] in planned:   # the times of the plan
            xt = [a for a, _, _ in planned[s["index"]]]
            xs = min(xt, default=xs)
            proof[-1]["start"][0] = round(xs - va, 3)
        if s["codec_type"] != "subtitle" and x["count"] == y["count"] + 1 and x.get("but_last") == y["digest"]:   # mkvmerge drops a cut last frame
            proof[-1].update(dropped={"pts": x.get("last_pts"), "size": x["last"]})
            xt = xt[:-1]
        elif s["codec_type"] == "audio" and x["count"] - y["count"] in (1, 2) and \
                x.get("but_first" if x["count"] == y["count"] + 1 else "but_ends") == y["digest"]:   # a cut first audio frame too
            proof[-1].update(dropped_first={"pts": x.get("first_pts"), "size": x["first"]})
            lead = "its cut first frame"   # mkvmerge drops it after an empty edit, and a --sync from its time is a frame off
            if x["count"] == y["count"] + 2:
                proof[-1].update(dropped={"pts": x.get("last_pts"), "size": x["last"]})
            xt = xt[1:len(xt) - (x["count"] - y["count"] - 1)]
            xs = xt[0] if xt and xt[0] is not None else xs   # the stream now starts at its second packet
            if byte_rate and (x.get("times") or [None])[0] is not None:   # the second packet at the time of its bytes
                at = x["times"][0] + x["first"] / byte_rate
                proof[-1]["byte_time"] = {"at": round(at, 3), "ffmpeg": round(xs, 3), "rate": round(byte_rate, 3)}
                xs = at if abs(us((y["start"] - vb) - (at - va))) <= us(TIME_SLACK) else xs
            proof[-1]["start"][0] = round(xs - va, 3)
        elif x["count"] + 1 == y["count"] and y.get("but_last") == x["digest"] and fam == "mov" and \
                edit_list_sample(src, s["index"], f[0], y, folder, timeout):   # the sample the MP4's edit list cuts off
            proof[-1].update(count=y["count"], edit_list={"pts": y.get("last_pts"), "size": y["last"]})
            ycut = slice(None, -1)
            yt = yt[ycut]
        elif x["count"] > y["count"] and (lost := ends_lost(src, x, y, s, f[0], timeout)):   # a few packets at the ends
            a, b, gone = lost
            proof[-1].update(**({"dropped_start": gone[:a]} if a else {}), **({"dropped_end": gone[a:]} if b else {}))
            lead = f"a lead of {a} packets" if a and gone[0]["kind"] == "lead" else None
            xt = xt[a:len(xt) - b]
            if a:   # the stream now starts at its first kept packet
                xs = xt[0] if xt and xt[0] is not None else xs
                proof[-1]["start"][0] = round(xs - va, 3)
        elif (s["codec_name"] in ("hevc", "vc1") or s["codec_name"] == "mpeg4" and fam == "mov") and x["count"] == y["count"] and \
                x["digest"] != y["digest"] and x.get("but_first") == y.get("but_first") and \
                (units := header_units(src, tmp, s["index"], t["index"], f, timeout, s["codec_name"])):
            proof[-1]["header_units"] = units   # mkvmerge copies units of the codec header into packet 0
        elif s["codec_name"] == "hevc" and x["count"] == y["count"] and x["digest"] != y["digest"] and \
                (dv := rpu_moves(src, tmp, s["index"], t["index"], timeout)):   # an old mkvmerge put each RPU in the next packet
            proof[-1]["rpu_moved"] = dv[1]
            why, bad = (f"stream {name} (hevc) holds its Dolby Vision RPUs in another way than mkvmerge moves them: {dv[0]}", s["index"]) \
                if dv[0] else (None, None)
        elif s["codec_name"] in ("mp3", "mp2") and y["count"] > 1 and x["digest"] != y["digest"] and (split := lead_split(x, y)) and \
                split[3] > split[4] and ((junk := junk_head(src, tmp, s["index"], t["index"], f, timeout, split[0], y["sizes"][:split[1]])) or
                                         split[:3] == (1, 1, 0)):
            kx, ky, d, hx, hy = split
            trim = split[:3] == (1, 1, 0) and junk not in ("zero", "header")   # a trimmed cut first frame, else junk before the first frame
            proof[-1].update(trimmed_first={"pts": x.get("first_pts"), "size": [hx, hy], **({"packets": [kx, ky]} if kx > 1 else {})})
            # on_bytes: the stream starts at the time of the junk's bytes. timed: ffmpeg times packet k by its bytes, and
            # held: the new file holds it at that time.
            on_bytes = timed = held = False
            if not trim:   # junk before the first frame, and a cut last frame mkvmerge drops when d is 1
                proof[-1]["trimmed_first"]["junk"] = junk
                if d:
                    proof[-1].update(dropped={"pts": x.get("last_pts"), "size": x["last"]})
                    xt = xt[:-1]
                if byte_rate and xt and xt[0] is not None:
                    # mkvmerge 102 plays the junk as a delay of its bytes, and each kept frame at the time of its bytes.
                    # ffmpeg times packet k by its bytes. Packet k is the first of the next chunk, or the first that starts
                    # a block when ffmpeg reads the chunk in blocks of the header's sample size. ffmpeg times the packets
                    # before packet k a frame apart, so their times leave the junk out. Packet k must come within
                    # CHUNK_MAX of the start and keep its time in the new file, so only the frames before it move. The
                    # search starts after the head, and packet k of the original is packet j of the new file.
                    at = xt[0] + (hx - hy) / byte_rate
                    proof[-1]["byte_time"] = {"at": round(at, 3), "ffmpeg": round(xs, 3), "rate": round(byte_rate, 3)}
                    k, n, last = kx, hx, min(len(xt), len(yt) + kx - ky)   # packet k and the bytes before it
                    while k < last and xt[k] is not None and xt[k] - xt[0] <= CHUNK_MAX and abs(us(xt[k] - xt[0] - n / byte_rate)) > us(TIME_SLACK):
                        n, k = n + x["sizes"][k], k + 1
                    j = k - kx + ky
                    timed = k < last and xt[k] is not None and xt[k] - xt[0] <= CHUNK_MAX
                    held = timed and yt[j] is not None and abs(us((yt[j] - vb) - (xt[k] - va))) <= us(TIME_SLACK)
                    # A header that counts bytes means one frame size, so a last packet under packet 0 of the new file is cut.
                    if on_bytes := held and (not d or x["last"] < y["first"]) and us((hx - hy) / byte_rate) <= us(JUNK_TIME_MAX) and \
                            abs(us((y["start"] - vb) - (at - va))) <= us(TIME_SLACK):
                        xs = at
                        proof[-1]["start"][0] = round(xs - va, 3)
                        proof[-1]["byte_time"]["chunk"] = {"packet": k, "pts": [round(xt[k] - va, 3), round(yt[j] - vb, 3)]}
            # The tail of a cut frame passes only at the time of its bytes. Zeros and a header keep the check of the first
            # packet after the head against ffmpeg's time. A new file that starts at ffmpeg's start can play every frame
            # from packet k on early by the time of the junk, and that packet still keeps its time. So packet k must also
            # keep its time when ffmpeg times it by its bytes. Junk over JUNK_TIME_MAX refuses with its time, which the
            # row holds in trimmed_first.junk_time. The refusal names the head that the new file lost.
            head = "a trimmed first frame" if trim else {"zero": f"{hx - hy} zero bytes", "header": f"a header of {hx - hy} bytes",
                                                        "cut": f"{hx - hy} bytes of a cut frame"}[junk] + " before its first frame"
            late = us((hx - hy) / byte_rate) if byte_rate and not trim else 0   # the junk at the header's rate
            if late > us(JUNK_TIME_MAX):   # the text rounds up to the ms, so it never shows the cap itself
                proof[-1]["trimmed_first"]["junk_time"] = late / 1e6
                why = f"the audio starts with {-(-late // 1000) / 1000:g} s of unreadable data, more than the {JUNK_TIME_MAX:g} s AMG converts"
            elif not trim and junk == "cut" and not on_bytes:
                why = f"stream {name} ({s['codec_name']}) lost {head}, and does not start at the time of those bytes"
            elif not on_bytes and None in (xt[kx:kx + 1] or [None]) + (yt[ky:ky + 1] or [None]):   # packet kx of the original, after its head
                why = f"stream {name} ({s['codec_name']}) lost {head}, and its {('second', 'third')[kx - 1]} packet has no time"
            elif not on_bytes and abs((xt[kx] - va) - (yt[ky] - vb)) > sync:
                why = (f"stream {name} ({s['codec_name']}) lost {head}, and its {('second', 'third')[kx - 1]} packet moved "
                       f"{((yt[ky] - vb) - (xt[kx] - va)) * 1000:+.0f} ms")
            elif timed and not held:
                why = (f"stream {name} ({s['codec_name']}) lost {head}, and its packet at {xt[k] - va:.3f} s " +
                       ("has no time in the new file" if yt[j] is None else f"moved {((yt[j] - vb) - (xt[k] - va)) * 1000:+.0f} ms"))
        elif x["count"] != y["count"]:
            why, bad = f"stream {name} ({s['codec_name']}) holds {y['count']} packets in the new file, {x['count']} in the original", s["index"]
            proof[-1]["new_count"] = y["count"]   # the alert of a failed conversion names the packets lost, see skipped_audio()
        elif x["digest"] != y["digest"]:
            why, bad = f"the packet data of stream {name} ({s['codec_name']}) differ", s["index"]
        # The cause of a packet refusal that the alert names in plain words, see report.failed_repack(). The refusal stays.
        xm, ym = x.get("md5s"), y.get("md5s")
        if bad is not None and fam == "avi" and xm and ym and x["count"] > y["count"] > 0 and xm[16:16 * y["count"]] == ym[16:] \
                and (tail := riff_tail(src, pa.get(s["index"]), x["count"] - y["count"])):   # every packet after packet 0 up to the lost ones
            proof[-1]["riff_tail"] = tail
        if bad is not None and fam == "mpeg" and s["codec_name"] in ("mpeg1video", "mpeg2video") and x["count"] - y["count"] in (0, 1) and \
                y["count"] and xm and ym and xm[16:16 * y["count"]] == ym[16:] and (rep := repeated_header(src, tmp, s["index"], t["index"], timeout)):
            proof[-1]["header_repeat"] = rep
        if not why and (walked := next((f"the {side}" for side, z in (("original", x), ("new file", y)) if "walked" in z), None)):
            z, f = (x, fa) if walked == "the original" else (y, fb)
            how = "block walk" if f.startswith("matroska") else "sample table" if f.startswith("mov") else "PES walk"
            why = f"the {how} of {walked} finds {z['walked']} frames of stream {name} ({s['codec_name']}), and ffmpeg {z['count']}"
        if not why and x.get("sync_fault"):
            why = (f"stream {name} moves {x['sync_fault'][0]:+d} ms in the conversion, and ffmpeg's start rule of the MP4 needs "
                   f"{x['sync_fault'][1]:+d} ms")
        moved_by = abs(us((xs - va) - (y["start"] - vb)))   # the start of every stream, the exceptions included
        if not why and (moved_by > us(SYNC) or not lead and moved_by > us(sync)):
            why = f"stream {name} starts {y['start'] - vb:+.3f} s from the video in the new file, {xs - va:+.3f} s in the original"
        if not why and lead and moved_by > us(slack or TIME_SLACK):   # mkvmerge can time the rest of an AVI's VBR MP3 early
            why = f"stream {name} lost {lead}, and its first kept packet moved {((y['start'] - vb) - (xs - va)) * 1000:+.0f} ms"
        if not why and absolute and abs(us(xs - y["start"])) > us(sync):
            why = f"stream {name} starts at {y['start']:.3f} s in the new file, {xs:.3f} s in the original"
        if not why and (s["index"] in lengthened or s["index"] in planned) and x.get("stored"):   # RFC 9559: a cue ends at the next block
            if x["info"].get("unended"):
                why = f"the last cue of stream {name} has no duration in the original and no block after it, so its end is not known"
        elif not why and (s["index"] in lengthened or s["index"] in planned) and \
                (n := sum(t is not None and e == t for t, e in zip(x.get("times") or [], x.get("ends") or []))):   # ffmpeg reads no BlockDuration so
            why = f"stream {name} holds {n} cue{'s' if n > 1 else ''} with no duration in the original, so {'their ends are' if n > 1 else 'its end is'} not known"
        if not why and s["index"] in lengthened:   # the flash fix: only the ends change, as planned
            fx = moved.get(s["index"])
            want = [max(0, subsync.moved(e * 1000, fx)) / 1000 if fx else e for e in lengthened[s["index"]]]
            cue = next((k for k, (e, g) in enumerate(zip(want, y.get("ends") or [])) if g is None or abs(us(e - g)) > us(TIME_SLACK)), None)
            if len(want) != len(y.get("ends") or []) or cue is not None:
                why = (f"stream {name} ends {len(y.get('ends') or [])} cues, and the plan {len(want)}" if cue is None else
                       f"stream {name} ends cue {cue + 1} at {secs(y['ends'][cue], ' s')}, and the plan at {want[cue]:.3f} s")
            proof[-1]["ended"] = len(want)
        if not why and s["index"] in moved and s["index"] not in lengthened:   # each cue's length as the fix moves its start and end
            fx = moved[s["index"]]
            to = lambda t: max(0, subsync.moved(t * 1000, fx)) / 1000
            cue = next((k for k, (a0, e0, a1, e1) in enumerate(zip(x.get("times") or [], x.get("ends") or [], y.get("times") or [], y.get("ends") or []))
                        if None not in (a0, e0) and e0 > a0 and (None in (a1, e1) or abs(us((e1 - a1) - (max(0.001, to(e0)) - to(a0)))) > us(TIME_SLACK))), None)
            if cue is not None:
                why = f"stream {name} ({s['codec_name']}) ends cue {cue + 1} at another time than the fix gives"
        if not why and s["index"] in spu:   # the stop delay of each cue, see spu_masked()
            fx, cue = moved[s["index"]], None
            rate = float(fractions.Fraction(fx["rate"]))
            for k, (old, new, t0, e0) in enumerate(zip(x.get("spu") or [], y.get("spu") or [], x.get("times") or [], x.get("ends") or [])):
                want = [d / rate for d in old]
                if None not in (t0, e0) and subsync.moved(t0 * 1000, fx) < 0:   # its new length, from 0 to its moved end
                    want[-1] = max(0.001, subsync.moved(e0 * 1000, fx) / 1000) / SPU_TICK
                if len(new) != len(want) or any(abs(d - w) > 1 for d, w in zip(new, want)):
                    cue = k
                    break
            if cue is not None or len(x.get("spu") or []) != len(y.get("spu") or []):
                why = f"stream {name} ({s['codec_name']}) stops cue {(cue or 0) + 1} at another time than the fix gives"
        if not why and s["index"] in planned:   # a time plan: each start and end as planned
            want, got = planned[s["index"]], list(zip(y.get("times") or [], y.get("ends") or []))
            codec = "S_TEXT/ASS" if s["codec_name"] in ("ass", "ssa") else "S_TEXT/UTF8"   # cue_text() reads SSA as ASS
            texts = [subtitles.cue_text(b, codec) for b in x.get("data") or []]   # the cues of src in file order
            said = next((k for k, (_, _, t) in enumerate(want) if k >= len(texts) or texts[k] != t), None)
            cue = next((k for k, ((a, e, _), (p, q)) in enumerate(zip(want, got)) if None in (p, q) or max(abs(us(a - p)), abs(us(e - q))) > us(TIME_SLACK)), None)
            if len(want) != len(got):
                why = f"stream {name} holds {len(got)} timed cues, and the plan {len(want)}"
            elif said is not None:   # the row of another cue, as a read in another order than the blocks gives it
                why = f"cue {said + 1} of stream {name} holds another text than the plan's cue {said + 1}"
            elif cue is not None:
                why = f"stream {name} times cue {cue + 1} {secs(got[cue][0])} to {secs(got[cue][1], ' s')}, and the plan {want[cue][0]:.3f} to {want[cue][1]:.3f} s"
            proof[-1]["timed"] = len(want)
        if not why and fam == "avi" and s["codec_type"] == "audio":
            proof[-1]["times"] = {"checked": False, "why": "AVI keeps no audio times"}
        elif not why:
            if both:   # stored times in both files: a muxer that moved a time past the rounding refuses
                why, proof[-1]["times"] = times_fault(name, s["codec_name"], xt, yt, sync if s["codec_type"] == "subtitle" and not absolute else slack,
                                                      ((0, 0) if absolute else (va, vb)) if s["codec_type"] == "subtitle" else None, paired=True,
                                                      length=ia.get("frame"), overlaps=ia.get("overlaps"), lapped=ia.get("lapped") or ())
            else:
                why, proof[-1]["times"] = times_fault(name, s["codec_name"], xt, yt)
            if why and fb.startswith("matroska") and not stored:   # ffmpeg's muxer may move a few times of its read, see packet_places()
                got = [None if v != v else v for v in (pb.get(t["index"]) or [[]])[0]]
                why, proof[-1]["times"]["reread"] = times_fault(name, s["codec_name"], xt, got[ycut])
            if not why and fam == "mpeg" and s["codec_type"] == "video" and fb.startswith("matroska"):   # each picture keeps its own time, see kept_times()
                got = [None if v != v else v for v in (pb.get(t["index"]) or [[]])[0]]
                why, proof[-1]["times"]["paired"] = times_fault(name, s["codec_name"], xt, got[ycut], paired=True)
        proof[-1]["match"] = not why
        if why and bad is not None:
            proof[-1]["refused"] = why   # refused for its packets: audio_damage() counts it when another stream failed first
        whys += [why] if why else []
        if why and not fault:
            fault, stream = why, bad
        if s["codec_type"] == "video":   # a player shows each picture at the display shape of its stream
            proof[-1]["shape"] = [aspect(display_shape(s)), aspect(display_shape(t))]
            if shaped := shape_fault(name, s["codec_name"], s, t):
                proof[-1]["match"] = False
                whys.append(shaped)
                fault = fault or shaped
    for s, t in text:
        what, cb = f"the {s['codec_name']} stream {s['index']}", srt_cues(tb[t["index"]], -round(vb * 1000))
        if s["index"] in recoded:   # the new text, with the original's times
            old = srt_blocks(ta[s["index"]])
            ca, was = clean_cues(recoded[s["index"]](old), -round(va * 1000)), clean_cues(old, -round(va * 1000))
            why = cue_fault(what, ca, cb) or cue_fault(f"the new text of {what}", [(a, b, "") for a, b, _ in was], [(a, b, "") for a, b, _ in ca])
            proof.append(dict(stream=f"s{s['index']}", codec=s["codec_name"], method="recoded text", count=len(ca), match=not why))
        else:
            ca = srt_cues(ta[s["index"]], -round(va * 1000))
            cb, zero = zero_cues(ca, cb)
            why = cue_fault(what, ca, cb, last_end=False)
            proof.append(dict(stream=f"s{s['index']}", codec=s["codec_name"], method="text", count=len(ca), match=not why,
                              **({"zero_length": zero} if zero else {})))
        whys += [why] if why else []
        fault = fault or why
    for s, t, sc in pairs:
        if sc:
            what = f"the captions of stream {s['index']}" if s else f"the sidecar {sc['name']}"
            with open(sc.get("mux") or sc["path"], "rb") as f:
                raw = f.read()
            try:
                side, why = raw.decode(PY_CHARSET[sc["charset"]]), None
            except UnicodeDecodeError:   # the file changed since its charset was read
                side, why = "", f"{what} does not decode as {sc['charset']} now"
            ca, stop = [c for c in srt_cues(side) if c[0] != c[1]], decide.srt_read(side)[3]   # a cue of length 0 is none, see misread()
            why = why or (stop is not None and f"mkvmerge stops reading {what} at line {stop + 1}") or cue_fault(what, ca, srt_cues(tb[t["index"]]))
            proof.append(dict(stream=f"{s['codec_type']} {s['index']}" if s else sc["name"], codec=s["codec_name"] if s else "subrip",
                              method="caption text" if s else "sidecar text", count=len(ca), match=not why))
            whys += [why] if why else []
            fault = fault or why
    la, lb = lags(pa), lags(pb)   # each stream sits in the file near its time, as in the original, see lags()
    for (s, t), row in zip(packets + text + [(s, t) for s, t, sc in pairs if sc], proof):   # the rows in the order they were added
        row["lag"] = [round(la.get(s["index"], 0.0), 3) if s else 0.0, round(lb.get(t["index"], 0.0), 3)]
        if lag_over(row["lag"][1], row["lag"][0]):
            row["match"] = False
            whys.append(f"stream {row['stream']} sits up to {row['lag'][1]:.3f} s behind the other streams in the new file, {row['lag'][0]:.3f} s in the original")
            fault = fault or whys[-1]
    # The video and the audio must end where they ended. A subtitle may run on, so the container duration does not count.
    end = lambda h, side, v0: max(((h.get(p[side]["index"]) or none)["end"] - v0 for p in packets if p[0]["codec_type"] in ("video", "audio")),
                                  default=0)
    ea, eb = end(ha, 0, va), end(hb, 1, vb)
    if abs(eb - ea) > decide.REPAIR_END:
        whys.append(f"the video and the audio end at {eb:.3f} s in the new file, {ea:.3f} s in the original")
        fault = fault or whys[-1]
    if refusals is not None:
        refusals.extend(whys)
    return ((stream, fault) if fault else None), proof


def display_shape(s):
    """The display shape of the ffprobe video stream s, its width times its sample aspect over its height, as a
    Fraction, or None for a stream with no width or height. ffprobe gives the sample aspect that the container states,
    else the one of the bitstream, as ffmpeg-based players show it. A stream with none, or with 0:1, has square pixels."""
    if not (s.get("width") and s.get("height")):
        return None
    n, _, d = (s.get("sample_aspect_ratio") or "").partition(":")
    sar = fractions.Fraction(int(n), int(d)) if n.isdigit() and d.isdigit() and int(n) and int(d) else 1
    return fractions.Fraction(s["width"] * sar, s["height"])


def aspect(r):
    """The display shape r of display_shape() as "W:H", or None."""
    return None if r is None else f"{r.numerator}:{r.denominator}"


def shown_size(s, r):
    """The size "WxH" in square pixels at which mpv shows the picture of the ffprobe stream s with the display shape r:
    it widens the picture when its pixels are wide, else it makes it taller, and it drops the fraction of a pixel."""
    w, h = s["width"], s["height"]
    return f"{int(h * r)}x{h}" if r * h > w else f"{w}x{int(w / r)}"


def shape_fault(name, codec, a, b):
    """Why the new file shows the video stream name at another display shape than the original, or None (docs/design.md,
    "Display shape"). a and b are the ffprobe streams of the original and the new file, see display_shape(). mkvmerge
    writes the display width of a bitstream's sample aspect in whole pixels. So the shapes match when the display
    widths at the original's picture height differ by less than 1 pixel. A stream with no size is not checked."""
    x, y = display_shape(a), display_shape(b)
    if x is None or y is None or abs(x - y) * a["height"] < 1:
        return None
    more = (y / x - 1) * 100
    return (f"the MKV would show the picture {abs(more):.1f}% {'wider' if more > 0 else 'narrower'} than the original, at {shown_size(b, y)} "
            f"where the original shows {shown_size(a, x)}. Detail: stream {name} ({codec}) has the display shape {aspect(y)} in the new file, "
            f"{aspect(x)} in the original")


def proof_bsf(fam, codec):
    """The PROOF_BSF pair of a stream of codec in a file of the ffprobe format fam, or None."""
    return PROOF_BSF.get((fam, codec)) or PROOF_BSF.get(("*", codec)) or PROOF_BSF.get(("*", codec.split("_")[0] + "_*"))


# The messages that show a conversion's original damaged, by the read that logs them: the remux (mkvmerge), the
# proof's read of the original (ffmpeg) and ffprobe's first read. Each gives one fault text, so that regrab()'s second
# check can compare it. A proof refusal alone (an edit list, the times, the cues, a packet count) stays a refusal, and
# the original stays. So does a warning alone, see invalid_audio(). ffprobe reads no stream in a file it cannot open
# either, so its message must name a data error.
DAMAGE = {"mkvmerge": (r"This audio track contains \d+ bytes? of invalid data which (?:were|was) skipped", "part of the audio cannot be read"),
          "ffmpeg": (r"NAL unit size|Invalid data found|partial file", "parts of the file cannot be read"),
          "ffprobe": (r"ffprobe read no stream: .*?(Invalid data found|moov atom not found|partial file)", "no track of the file can be read")}
SKIP_EDGE = 5   # seconds from either end of the file where an mkvmerge skip is end junk, such as zero bytes after the last frame


def damage_of(read, text):
    """{"read", "fault", "line"} when text, the output of that read of the original, holds its DAMAGE message, else
    None. line is the message from its start, without the path before it. The group of a DAMAGE pattern marks the start
    of a message that follows a path."""
    m = re.search(DAMAGE[read][0], text or "")
    return {"read": read, "fault": DAMAGE[read][1], "line": config.mask(text[m.start(m.lastindex or 0):].splitlines()[0])[:200]} if m else None


def invalid_audio(text, j, streams, dur):
    """{ffprobe index of an audio stream: the warning} for each mkvmerge warning in text that skipped invalid data in
    that audio track more than SKIP_EDGE seconds from either end of the file, dur seconds long. mkvmerge names the
    track by its id in j. The k-th audio track of j is the k-th audio stream of streams but lone_cores(), as prove()
    pairs them. An unknown dur counts nothing."""
    ids, lone = [t.get("id") for t in j.get("tracks") or [] if t.get("type") == "audio"], lone_cores(j, streams)
    ff = [s["index"] for s in media_streams(streams) if s.get("codec_type") == "audio" and s["index"] not in lone]
    out = {}
    for m in re.finditer(rf"track (\d+): ({DAMAGE['mkvmerge'][0]} before timestamp (\d+):(\d+):(\d+(?:\.\d+)?)[^\n]*)", text or ""):
        at, k = int(m[3]) * 3600 + int(m[4]) * 60 + float(m[5]), ids.index(int(m[1])) if int(m[1]) in ids else len(ff)
        if k < len(ff) and dur and SKIP_EDGE < at < dur - SKIP_EDGE:   # no known dur: no skip is away from the ends
            out.setdefault(ff[k], config.mask(m[2])[:200])
    return out


def audio_damage(text, j, streams, dur, fault, rows=()):
    """damage_of() for mkvmerge: its warning of invalid audio data counts only when the proof then refused that same
    audio stream for its packet count or its packet data, see invalid_audio(). The refusal is fault, see prove(), or
    the "refused" of that stream's row of rows when an earlier stream gave the fault."""
    whys = {f"audio {fault[0]}": fault[1], **{r["stream"]: r["refused"] for r in rows if r.get("refused")}}
    hit = next(((i, line) for i, line in sorted(invalid_audio(text, j, streams, dur).items()) if f"audio {i}" in whys), None)
    return hit and {"read": "mkvmerge", "fault": DAMAGE["mkvmerge"][1], "line": hit[1], "stream": hit[0], "refusal": whys[f"audio {hit[0]}"][:200]}


def skipped_audio(text, j, streams, dur, fault, rows):
    """The facts for the alert of a refusal fault that audio_damage() does not count, or None when invalid_audio()
    names no skip. "stream" and "at" are the audio stream and the time in seconds of the first skip. When fault is the
    packet count refusal of a stream with fewer packets in the new file, "packets" holds that stream's kind and its
    counts in the new file and in the original. They come from its row of rows, see prove(). The decision stays a
    refusal."""
    skips = {i: m for i, line in invalid_audio(text, j, streams, dur).items() if (m := re.search(r"before timestamp (\d+):(\d+):(\d+(?:\.\d+)?)", line))}
    if not skips:
        return None
    at, index = min((int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]), i) for i, m in skips.items())
    kind = next((s["codec_type"] for s in streams if s["index"] == fault[0]), None)
    row = next((r for r in rows if r["stream"] == f"{kind} {fault[0]}" and "new_count" in r), None)
    return {"stream": index, "at": at, **({"packets": [kind, row["new_count"], row["count"]]} if row and row["new_count"] < row["count"] else {})}


def source_read(damage, path, j):
    """The read of a conversion's original that showed damage, run again from scratch on path, as damage_of() it. It
    writes nothing: mkvmerge remuxes into /dev/null with the AVI --sync of convert.avi_sync(), and ffmpeg reads the
    packets of the streams with the proof's bitstream filters, see packet_hashes(). Each read only asks whether it
    shows damage, so neither takes the times of prove(), such as the MP4 move or -fflags +genpts. A subtitle decoder's
    error is no damage there either, see SUB_DECODER. j is the mkvmerge -J probe of path. mkvmerge must skip invalid
    data in the same audio stream away from the ends again. The proof's refusal stands from the conversion. Any other
    failure of the read is no damage. A damage with "kind" reads only the streams of that codec_type with ffmpeg, as the whole-file check
    confirms video damage, see runner.whole_act()."""
    read = damage["read"]
    try:
        fam, streams, _ = ff_streams(path)
        if read == "mkvmerge":
            r = ff.run("convert.convert", convert.convert_cmd(path, os.devnull, j, [], sync=convert.avi_sync(path, j, streams)), capture_output=True, text=True,
                               errors="replace")
            dur = decide.duration(j) or checks.ffprobe_duration(path) or 0
            line = invalid_audio(r.stdout + r.stderr, j, streams, dur).get(damage["stream"])
            return dict(damage, line=line) if line else None
        if read == "ffmpeg":
            media = [s for s in media_streams(streams) if s.get("codec_name") not in CAPTIONS and damage.get("kind", s["codec_type"]) == s["codec_type"]]
            text = [s["index"] for s in media if s["codec_name"] in TIMED_TEXT]
            maps = [s["index"] for s in media if s["index"] not in text]
            bsf = {s["index"]: f[0] for s in media if s["index"] in maps and (f := proof_bsf(fam.split(",")[0], s["codec_name"])) and f[0]}
            folder = runner.work_dir("damage")
            try:
                packet_hashes(path, maps, bsf, text, folder, max(600, os.path.getsize(path) / PROOF_RATE))
            finally:
                shutil.rmtree(folder, ignore_errors=True)
    except Exception as ex:
        return None if read == "mkvmerge" else damage_of(read, str(ex))
    return None


def read_damage(ex, path, j):
    """The damage that ex, a failed read of prove(), shows in the original at path, as damage_of() gives it, or None.
    prove() reads the original and the new file at once. The new file holds the broken packets of the original too, so
    either read can fail first. A DAMAGE message of the new file's read reads the original again from scratch, see
    source_read(), so the original alone decides. j is the mkvmerge -J probe of path."""
    if not isinstance(ex, ReadFailed) or not damage_of("ffmpeg", str(ex)):
        return None
    return damage_of("ffmpeg", str(ex)) if ex.path == path else source_read({"read": "ffmpeg"}, path, j)


def damage_probe(damage, j):
    """probe() of regrab() for a damaged source, see source_read(). It judges only the job's own file: another file of
    the download shows its damage in its own conversion, and joins the unit then."""
    def probe(path, f, fresh=False):
        if f is not None:
            return None, {"skipped": "only its own conversion reads it for damage"}
        config.DEADLINE.stop()   # a read of the whole file, as the remux, has no time limit
        d = source_read(damage, path, j)
        return d and d["fault"], {"damage": d}
    return probe


def us(t):
    """The time t in seconds as whole microseconds. A time is ticks times the time base, a float, so two times on the
    millisecond grid can differ by 2 ms and one float bit. TIME_SLACK compares on these."""
    return round(t * 1e6)


def times_fault(name, codec, xt, yt, slack=TIME_SLACK, zero=None, paired=False, length=None, overlaps=None, lapped=()):
    """(why the packet times of a stream moved in the new file, or None; the check for the proof entry). xt and yt are
    the times of the packets with data, in file order. The one packet an exception left out is already gone. Each list
    is sorted and taken against its own first time. Each pair may differ by slack, TIME_SLACK by default, in whole
    microseconds, see us(). zero, (a time of the original, one of the new file), takes the place of the first times.
    The lists are sorted because an AVI video stream has decode times only, and mkvmerge writes presentation times.
    With B-frames the order changes, and the set stays. mkvmerge makes three changes on purpose, and all pass. It
    starts the file at 0. It rounds each time to the millisecond of Matroska's timestamp scale. It writes presentation
    times for decode times. An AVI keeps no audio times at all. ffmpeg counts them from the bytes and the header's byte
    rate. mkvmerge counts them from the samples. The two drift apart over the length of a file. A player plays the
    audio on, as mkvmerge counts it. So prove() leaves AVI audio out of this check and keeps its start and its data.
    In a TS whose audio times go back 0.3 s at 2 minutes, mkvmerge makes the audio continuous. The new file then plays
    0.3 s late from there, and that fails here.

    paired is True for two files whose times come from stored_places(). Their packets matched in order, so each pair
    is the same frame, in file order. No list is sorted then. A pair with a time that is not known (None) drops out of
    the check. The entry counts it in unknown. slack is then mkv_slack().

    An audio frame of paired files may also move later than its defined time. That passes when the new file plays on
    in whole frames from the last frame that kept its time. Its new time is then that frame's new time plus one frame
    (length) for each frame between, within slack. Where a block of the original starts before the end of the lace
    before it, the remux plays the audio on so, see remux.planned_times(). A player then plays it closer to the
    picture. So the chain must hold such a block of the original after the frame that kept its time. lapped holds the
    stored times of those blocks. The move may reach CLOSE_MOVE at most. An earlier move refuses, so a gap of the
    original never closes. A later move that is not contiguous refuses, and so does a chain with no such block. So a
    slow drift never passes, and neither does a move past any other overlap. The check counts such frames in
    contiguous, with the worst move and the first time. The refusal says where the new file plays out of sync, see
    out_of_sync(). For paired files it also names the count of moved frames. It names overlaps too, see
    stored_places(). That is [count, worst s, first s] of the original's blocks that start before the block before
    them ends."""
    if len(xt) != len(yt) or (not paired and (None in xt or None in yt)):
        return (f"stream {name} ({codec}) has packets with no time", {"checked": False}) if len(xt) == len(yt) else \
            (f"stream {name} ({codec}) holds {len(yt)} timed packets in the new file, {len(xt)} in the original", {"checked": False})
    known = [k for k, (p, q) in enumerate(zip(xt, yt)) if p is not None and q is not None]
    a, b, slack = [us(xt[k]) for k in known], [us(yt[k]) for k in known], us(slack)
    if not paired:
        a, b = sorted(a), sorted(b)
    za, zb = (us(zero[0]), us(zero[1])) if zero else (min(a), min(b)) if a else (0, 0)
    moves = [abs((q - zb) - (p - za)) for p, q in zip(a, b)]
    worst = max(moves, default=0)
    check = {"worst_ms": round(worst / 1000, 1), **({"at": round((a[moves.index(worst)] - za) / 1e6, 3)} if worst > slack else {}),
             **({"unknown": len(xt) - len(known)} if len(known) < len(xt) else {})}
    if worst <= slack:
        return None, check
    # A frame may move slack. An audio frame of paired files may also move later when the new file plays on in whole
    # frames from the last frame that kept its time (the anchor), after a block in lapped, see "Overlapping blocks".
    out = [i for i, d in enumerate(moves) if d > slack]
    step, anchor, closed, moved = (length or 0) * 1e6 if paired else 0, None, [], set(out)   # us, kept as a float
    lap, cap, seen = {us(t) for t in lapped}, us(CLOSE_MOVE), False   # seen: a block of lapped since the anchor
    for i in range(len(a)) if step and lap else ():
        seen = i in moved and (seen or a[i] in lap)
        if anchor is not None and seen and moves[i] <= cap and b[i] - zb > a[i] - za and abs(b[i] - b[anchor] - (i - anchor) * step) <= slack:
            closed.append(i)
        elif i not in moved:
            anchor, seen = i, False
    if closed:
        check["contiguous"] = {"frames": len(closed), "worst_ms": round(max(moves[i] for i in closed) / 1000, 1),
                               "first": round((a[closed[0]] - za + zb) / 1e6, 3)}
        out = sorted(moved - set(closed))
    if not out:
        return None, check
    sec = lambda v: [x / 1e6 for x in v]
    same = {j for i in range(1, len(a)) if a[i] == a[i - 1] for j in (i - 1, i)} if name.startswith("audio") else set()   # the detail of audio
    why = out_of_sync(name, codec, sec(a), sec(b), out, sec(moves), same, sec((za, zb)))
    if paired:
        why += f". {len(out)} of {len(a)} frames moved"
        one = overlaps and overlaps[0] == 1
        why += (f". The original stores {overlaps[0]} block{'' if one else 's'} that start{'s' if one else ''} before the block before "
                f"{'it' if one else 'them'} ends, up to {overlaps[1] * 1000:.0f} ms, the first at {overlaps[2]:.3f} s") if overlaps else ""
    return why, check


# Per stream kind: how the new file plays it, and what it plays against, see out_of_sync()
SYNC_WORDS = {"audio": ("play the audio", "the video"), "video": ("show the video", "the audio"), "subtitle": ("show the subtitles", "the video")}


def out_of_sync(name, codec, a, b, out, moves, same, zero):
    """The refusal of times_fault(): when the new file would play stream name out of sync, then one technical line. a
    and b hold the sorted times of the original and the new file, out the packets that moved more than they may, moves
    how far each one moved, same the packets of an audio stream that share a time in the original, and zero the time
    in each file that the moves count from. The span takes its times from b. mkvmerge starts the new file at 0, so b holds the times a
    player shows. The span runs from the first moved packet to the last one, or to the end when the last packet moved
    too. Moved packets with in-sync packets between them name the number of places. A span inside one second is "at"
    that second. The detail names the first moved packet with a time of its own, else the first moved packet. Its time
    is where that packet belongs in the new file. It is the packet's time in the original, moved from zero there to
    zero in the new file."""
    (verb, other), ms = SYNC_WORDS[name.split()[0]], f"{max(moves[i] for i in out) * 1000:.0f} ms"
    first, last = (decide.clock(max(0, b[i])) for i in (out[0], out[-1]))
    start, places = "the start" if first == "0:00" else first, 1 + sum(j > i + 1 for i, j in zip(out, out[1:]))
    span = f"at {start}" if first == last else f"in {places} places between {start} and {last}" if places > 1 else \
        f"from {start} to the end" if out[-1] == len(b) - 1 else f"from {start} to {last}"
    k = next((i for i in out if i not in same), out[0])
    return f"the MKV would {verb} {ms} out of sync with {other}, {span}. Detail: {name} ({codec}) moved {ms}, first at {a[k] - zero[0] + zero[1]:.3f} s"


def edit_list_sample(src, index, bsf, y, folder, timeout):
    """Whether stream index of the MP4 src holds every packet y counted, the one after the last one ffmpeg reads
    included. The MP4's edit list ends the stream before its last sample, ffmpeg's read honours that, and mkvmerge
    keeps the sample. A second read of this stream with -ignore_editlist must then
    give the new file's count and digest. It reads the whole file again, in this case only."""
    z = packet_hashes(src, [index], {index: bsf} if bsf else {}, [], folder, timeout, opts=("-ignore_editlist", "1"))[0].get(index) or {}
    return (z.get("count"), z.get("digest")) == (y["count"], y["digest"])


def packet_data(path, index, bsf, n, timeout):
    """The data of the first n packets of stream index of path, read with -c copy through bsf, joined. The caller splits
    it by the sizes of its own read. It reads only the start of the file. A timeout or an ffmpeg error raises."""
    r = ff.run("proof.packet_data", ["ionice", "-c3", "nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", f"0:{index}", "-c", "copy",
                        "-copyinkf", *(["-bsf:0", bsf] if bsf else []), "-frames:0", str(n), "-f", "data", "pipe:1"], capture_output=True,
                       timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"ffmpeg did not read the first packets of {os.path.basename(path)}: "
                           f"{config.mask(r.stderr.decode(errors='replace').strip())[-200:]}")
    return r.stdout


def ends_lost(src, x, y, s, bsf, timeout):
    """(packets lost at the start, packets lost at the end, [{pts, size, kind}] of each) when the new file holds every
    other packet of stream s of src in order, else None. x and y are the packet_hashes() of the stream, bsf the
    original's filter. The one-packet cuts pass in prove() before this.

    A video stream may lose up to END_LOSS packets at its end, kind "lost". An audio stream may lose up to JUNK_MAX
    packets: junk at its start, zero packets at its end, and one cut frame next to the kept packets at each end. Junk
    is a packet of zero bytes, kind "zero", or a stray container header of JUNK_HEADERS, kind "header", which a read of
    those first packets shows. A cut frame is kind "cut". An audio stream may also lose a short lead, kind "lead",
    whatever its packets hold: the lost packets before the first kept one span at most LEAD_LOSS seconds, from the
    time of packet 0 to the time of the first kept packet. An AVI can start its MP3 stream so, with a silent frame,
    a few stray bytes and cut frames that mkvmerge drops. prove() holds the first kept packet of a lead to its time
    within TIME_SLACK. mkvmerge can drop the lead of an AVI MP3 stream whose header times each chunk as one frame
    (VBR) and play the rest early, and an AVI keeps no audio times for the time check. After the other kinds, prove()
    holds the stream's start within SYNC."""
    xm, ym, sizes, times = x.get("md5s"), y.get("md5s"), x.get("sizes"), x.get("times") or []
    video = s["codec_type"] == "video"
    if xm is None or ym is None or s["codec_type"] not in ("video", "audio"):
        return None
    n, m = len(xm) // 16, len(ym) // 16
    if not 0 < n - m <= (END_LOSS if video else JUNK_MAX):
        return None
    zero = lambda i: xm[16 * i:16 * i + 16] == hashlib.md5(bytes(sizes[i])).digest()
    entry = lambda i, kind: {"pts": round(times[i], 3) if i < len(times) and times[i] is not None else None, "size": sizes[i], "kind": kind}
    data = None
    for a in range(1 if video else n - m + 1):
        b = n - m - a
        if memoryview(xm)[16 * a:16 * (a + m)] != ym:
            continue
        if video:
            return 0, b, [entry(i, "lost") for i in range(n - b, n)]
        lead, tail = list(range(a)), list(range(n - b, n))
        if not all(zero(i) for i in tail[1:]):   # after the cut last frame, only zero packets
            continue
        heads = [i for i in lead[:-1] if not zero(i)]   # before the cut first frame, only junk
        junk = all(sizes[i] <= JUNK_HEADER_MAX for i in heads)
        if heads and junk and data is None:   # one read of the most packets any split can lose at the start
            data = packet_data(src, s["index"], bsf, n - m, timeout)
        start = lambda i: sum(sizes[:i])
        junk = junk and all(data[start(i):start(i) + sizes[i]].startswith(JUNK_HEADERS) for i in heads)
        short = a < len(times) and None not in (times[0], times[a]) and times[a] - times[0] <= LEAD_LOSS
        if not junk and not short:
            continue
        kind = lambda i, cut: "lead" if not junk and i < a else "zero" if zero(i) else "header" if i in heads else cut
        return a, b, [entry(i, kind(i, "cut")) for i in lead] + [entry(i, kind(i, "cut")) for i in tail]
    return None


def empty_lead(head, x, y):
    """(move, span) in seconds when an AVI video stream with a plain header opens with empty chunks and the new file
    shows its first frame earlier, inside them, else None. head is the stream's entry of convert.avi_heads(), x and y
    the packet_hashes() of the stream in the original and the new file. ffmpeg skips an empty chunk and times each
    frame by its place in the index, so the first frame comes span seconds after the stream's start in the header, see
    convert.avi_plain_start(). mkvmerge drops the empty chunks too, and shows the first frame from that start. move is
    how much earlier the first frame shows against the second, more than TIME_SLACK and at most span, within
    TIME_SLACK. Both lists are sorted, as in times_fault(), because an AVI video stream has decode times only. prove()
    then moves the first frame and the stream's start by move in the original, so the time check holds every other
    frame to its time, and the other streams start against the frames that kept their times. Any other header shape
    gives None, so its proof stays as before."""
    xt, yt, start = (x or {}).get("times") or [], (y or {}).get("times") or [], convert.avi_plain_start(head)
    if start is None or len(xt) < 2 or len(xt) != len(yt) or None in xt or None in yt:
        return None
    (a0, a1), (b0, b1) = heapq.nsmallest(2, xt), heapq.nsmallest(2, yt)
    move, span = (b1 - b0) - (a1 - a0), a0 - start
    return (move, span) if us(TIME_SLACK) < us(move) <= us(span) + us(TIME_SLACK) else None


def lead_split(x, y):
    """(kx, ky, d, the bytes of the first kx packets of x, the bytes of the first ky packets of y) when every packet of
    x after its first kx is the packet of y after its first ky in the same place, else None. x and y are the
    packet_hashes() of an MP3 or MP2 stream of the original and of the new file. d is 1 when x ends on one packet more,
    the cut last frame mkvmerge drops. A head of one packet in each file holds a trimmed first frame or junk before
    the first frame. Junk that holds bytes that read as a frame header makes ffmpeg end a packet where that false frame
    ends. The original then has a head of 2 packets, and the new file one or 2, see junk_head(). The measured files have
    these two shapes."""
    n, m = x["count"], y["count"]
    if n - m in (0, 1) and x.get("but_first" if n == m else "but_ends") == y.get("but_first"):
        return 1, 1, n - m, x["first"], y["first"]
    xm, ym = x.get("md5s"), y.get("md5s")
    for kx, ky, d in ((2, 2, 0), (2, 1, 0), (2, 2, 1), (2, 1, 1)):
        if xm is not None and ym is not None and n - d - kx == m - ky >= 1 and xm[16 * kx:16 * (n - d)] == ym[16 * ky:]:
            return kx, ky, d, sum(x["sizes"][:kx]), sum(y["sizes"][:ky])
    return None


def junk_head(src, tmp, i, k, bsf, timeout, n, sizes):
    """"zero", "header" or "cut" when the first packets of stream k of tmp, of the sizes sizes, joined, are the tail of
    the first n packets of stream i of src, joined, and the part before them is junk, else None. Each of those packets
    of tmp must start with a frame sync, because mkvmerge writes whole frames. Two packets of tmp that split their frames
    at another byte would pass the join, and a decoder would lose both frames. Junk is zeros, a stray header of
    JUNK_HEADERS of at most JUNK_HEADER_MAX bytes, or the tail of a cut frame. Such a tail is shorter than the new
    packet 0, a whole frame, and starts with no frame sync and no stray header. The first audio packet can hold such
    junk in any container, and mkvmerge keeps only the frames after it. The measured files are AVIs. prove() passes
    the tail of a cut frame only at the time of its bytes. When the stream keeps its packet count, prove() takes only
    zeros and a stray header as junk. n and the count of sizes come from lead_split()."""
    old, new = packet_data(src, i, bsf[0], n, timeout), packet_data(tmp, k, bsf[1], len(sizes), timeout)
    head, sync = old[:len(old) - len(new)], lambda b: re.match(rb"\xff[\xe0-\xff]", b)
    if not new or not head or not old.endswith(new) or not all(sync(new[sum(sizes[:j]):]) for j in range(len(sizes))):
        return None
    if head.startswith(JUNK_HEADERS):
        return "header" if len(head) <= JUNK_HEADER_MAX else None
    return "zero" if not head.strip(b"\0") else "cut" if len(head) < sizes[0] and not sync(head) else None


def riff_tail(path, places, n):
    """{bytes, packets} of the bytes after the RIFF chunks of the AVI path, else None. It gives them only when the n
    packets of a stream that the new file lacks are the packets that start there and at most one before them. places
    is the stream's packet_places() entry. The RIFF chunks are RIFF AVI, then each RIFF AVIX after it. A chunk of odd
    size ends with a pad byte. The walk stops at the first chunk of another kind. bytes counts the bytes after the last
    chunk, and packets counts the packets that start there. ffmpeg reads such bytes as packets, and mkvmerge stops at
    the end of the chunks. ffmpeg also fills a cut last frame up to its size with them, and mkvmerge drops that frame.
    So the cut frame is the one packet before them. prove() checks that the new file holds every packet of the
    original after packet 0 in order, up to the lost ones. Packet 0 may differ, because mkvmerge drops bytes before
    the first frame, such as zero bytes. A read that fails gives None, and the refusal keeps its words."""
    try:
        with open(path, "rb") as f:
            size, end = os.fstat(f.fileno()).st_size, 0
            while end + 12 <= size:
                f.seek(end)
                h = f.read(12)
                if h[:4] != b"RIFF" or h[8:12] != (b"AVIX" if end else b"AVI "):
                    break
                k = int.from_bytes(h[4:8], "little")
                end += 8 + k + (k & 1)
    except OSError:
        return None
    past = sum(p >= end for p in places[1]) if places and 0 < end < size else 0
    return {"bytes": size - end, "packets": past} if past and n - past in (0, 1) else None


SEQ_HEADER = b"\x00\x00\x01\xb3"   # the start code of an MPEG-1 or MPEG-2 video sequence header


def repeated_header(src, tmp, i, k, timeout):
    """The size in bytes of the sequence header that packet 0 of the MPEG-1 or MPEG-2 video stream i of src holds twice
    in a row, else None. Packet 0 of stream k of tmp must be that packet with one of the two left out, byte for byte.
    The two copies must be equal and hold a sequence header and its extension only. mkvmerge writes one of them.
    prove() reads one packet of each file for the alert of a refusal, and the refusal stays. A read that fails gives
    None, and the refusal keeps its words."""
    try:
        old, new = packet_data(src, i, None, 1, timeout), packet_data(tmp, k, None, 1, timeout)
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return None
    a = old.find(SEQ_HEADER)
    b = old.find(SEQ_HEADER, a + 4) if a >= 0 else -1
    units = {m[1] for m in re.finditer(rb"\x00\x00\x01(.)", old[a:b], re.S)} if b > a else {b"?"}
    return b - a if units <= {b"\xb3", b"\xb5"} and old[a:b] == old[b:2 * b - a] and new == old[:a] + old[b:] else None


def annexb_units(data):
    """The NAL units of an H.264 or HEVC packet in Annex B form, without their start codes."""
    return [u.rstrip(b"\0") for u in re.split(b"\0\0\1", data)[1:]] if data.startswith((b"\0\0\1", b"\0\0\0\1")) else []


def extradata(path, index, timeout):
    """The codec header of stream index of path, from ffprobe's dump of it, or b"" when ffprobe gives none."""
    r = ff.run("proof.extradata", ["ffprobe", "-v", "error", "-select_streams", str(index), "-show_entries", "stream=extradata", "-show_data", "-of", "json",
                        path], capture_output=True, text=True, errors="replace", timeout=timeout)
    dump = ((ff.loads(r, "{}").get("streams") or [{}])[0].get("extradata") or "") if r.returncode == 0 else ""
    return bytes.fromhex("".join("".join(line[10:49].split()) for line in dump.splitlines() if line.strip()))


def hvcc_units(path, index, timeout):
    """The NAL units in the HEVC codec header (hvcC) of stream index of path."""
    raw, units = extradata(path, index, timeout), []
    if len(raw) < 23 or raw[0] != 1:   # configurationVersion 1, see ISO/IEC 14496-15
        return units
    pos = 23
    for _ in range(raw[22]):   # numOfArrays: the NAL type, then numNalus units, each after its 2-byte length
        count, pos = int.from_bytes(raw[pos + 1:pos + 3], "big"), pos + 3
        for _ in range(count):
            size = int.from_bytes(raw[pos:pos + 2], "big")
            units.append(raw[pos + 2:pos + 2 + size])
            pos += 2 + size
    return units


RPU = 62   # the NAL type of a Dolby Vision RPU, the frame's metadata, in an HEVC stream


def hevc_packets(path, index, timeout):
    """Each packet with data of the HEVC stream index of path, in file order, as (its pts, its dts, whether it is a
    keyframe, [its NAL units]). The parameter sets and access unit delimiters (types 32 to 35) go, as the proof's filter
    takes them out. ffprobe gives the times, flags and sizes, and ffmpeg -c copy the bytes, which the length size of
    the codec header splits. Never filter_units: it writes Annex B, whose start code length follows a unit's place in
    its packet. It reads the stream as it goes, so a whole film never sits in memory. A failed read raises."""
    head = extradata(path, index, timeout)
    if len(head) < 23 or head[0] != 1:
        raise RuntimeError(f"stream {index} of {os.path.basename(path)} has no HEVC codec header")
    n = (head[21] & 3) + 1
    r = ff.run("proof.hevc_packets", ["ionice", "-c3", "nice", "-n", "19", "ffprobe", "-v", "error", "-select_streams", str(index), "-show_entries",
                        "packet=pts,dts,size,flags", "-of", "csv=p=0", path], capture_output=True, text=True, errors="replace", timeout=timeout)
    if r.returncode:
        raise RuntimeError(f"ffprobe did not read the packets of {os.path.basename(path)}: {config.mask(r.stderr.strip())[-200:]}")
    p = ff.popen("proof.hevc_packets.data", ["ionice", "-c3", "nice", "-n", "19", "ffmpeg", "-nostdin", "-v", "error", "-i", path, "-map", f"0:{index}", "-c", "copy",
                          "-copyinkf", "-f", "data", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    data_of = ff.Pipe(p, timeout)   # raises TimeoutExpired after timeout seconds
    try:
        for row in r.stdout.splitlines():
            pts, dts, size, flags = (row.split(",") + ["", "", "0", ""])[:4]
            if not size.isdigit() or not int(size):
                continue
            data, units, at = data_of.read(int(size)), [], 0
            if len(data) != int(size):
                raise RuntimeError(f"ffmpeg read fewer bytes of stream {index} of {os.path.basename(path)} than ffprobe")
            while at < len(data):
                size_of = int.from_bytes(data[at:at + n], "big")
                unit, at = data[at + n:at + n + size_of], at + n + size_of
                if not size_of or len(unit) != size_of:
                    raise RuntimeError(f"a packet of stream {index} of {os.path.basename(path)} holds a cut NAL unit")
                if not 32 <= (unit[0] >> 1) & 63 <= 35:
                    units.append(unit)
            yield pts, dts, "K" in flags, units
        if data_of.read(1):
            raise RuntimeError(f"ffmpeg read more bytes of stream {index} of {os.path.basename(path)} than ffprobe")
        p.wait()   # the read reached the end of the pipe, so ffmpeg ends on its own and no stop is due
    finally:   # ffmpeg must not run on, or the system refused its stop, see ff.stop()
        p.stdout.close()
        ff.stop(p)
        ff.check_stop()   # a stop killed ffmpeg, so the read is cut short


def rpu_fault(a, b):
    """(why the packets b of a new file are not the packets a of the original with each Dolby Vision RPU moved, or
    None; the RPUs that moved; the RPUs seen). a and b give hevc_packets() rows. mkvmerge reads an RPU at the start of
    packet k + 1, where an old mkvmerge put it, as the end of packet k, the frame it describes. So each new packet must
    be the old one as it was, or the old one without its leading RPU and with the leading RPU of the next old packet at
    its end. The times and keyframe flags of each packet stay, and the NAL units joined across the packets stay the
    same, byte for byte, so no RPU is lost or doubled. It walks both reads once and holds two packets of each."""
    a, moved, seen, k = iter(a), 0, 0, 0
    left, right = collections.deque(), collections.deque()   # the joined units of each file not yet compared
    old = next(a, None)
    for k, new in enumerate(b):
        if old is None:
            return f"the new file holds packet {k + 1}, and the original {k}", moved, seen
        nxt = next(a, None)
        seen += sum((u[0] >> 1) & 63 == RPU for u in old[3])
        if old[:3] != new[:3]:
            return f"packet {k + 1} changed its time or keyframe flag", moved, seen
        lead = old[3][:1] if old[3] and (old[3][0][0] >> 1) & 63 == RPU else []
        after = nxt[3][:1] if nxt and nxt[3] and (nxt[3][0][0] >> 1) & 63 == RPU else []
        if new[3] != old[3] and new[3] != old[3][len(lead):] + after:
            return f"packet {k + 1} holds other NAL units", moved, seen
        moved += new[3] != old[3] and bool(after)
        left.extend(old[3]); right.extend(new[3])
        while left and right:
            if left.popleft() != right.popleft():
                return f"the NAL units differ by packet {k + 1}", moved, seen
        old = nxt
    if old is not None or left or right:
        return f"the new file holds {k + 1} packets or fewer units than the original", moved, seen
    return None, moved, seen


def rpu_moves(src, tmp, i, k, timeout):
    """None when no Dolby Vision RPU (NAL 62) shows in stream i of src or stream k of tmp, else (why the new packets
    are not the old ones with the RPUs moved, or None; the RPUs that moved), see rpu_fault(). prove() asks only for an
    HEVC stream whose packet digests differ, so no other file pays for the read. A read that fails gives None too, and
    the packets refuse as they differ."""
    try:
        why, moved, seen = rpu_fault(hevc_packets(src, i, timeout), hevc_packets(tmp, k, timeout))
    except (RuntimeError, OSError, subprocess.TimeoutExpired):
        return None
    return (why, moved) if seen or moved else None


def header_units(src, tmp, i, k, bsf, timeout, codec):
    """The hex of each unit that packet 0 of stream k of tmp holds more than packet 0 of stream i of src, when each
    one is a unit of the original's codec header, byte for byte, and packet 0 of src is in the new packet 0 in order.
    Else None. mkvmerge copies the units of an HEVC header into packet 0, and bsf removes only the parameter sets. For
    VC-1 (codec "vc1") the units are the sequence header and the entry point of the header. mkvmerge puts the entry
    point of a header that ffmpeg padded with a byte in front of the frame of packet 0. For MPEG-4 part 2 (codec
    "mpeg4") from an MP4 or MOV, mkvmerge puts the whole codec header in front of packet 0, also when packet 0 holds
    it already. That passes when the new packet 0 is the header and then the original's packet 0, byte for byte, and
    the result holds the start of the header's hex. prove() reads one packet of each file, and only when every other
    packet matches."""
    if codec == "mpeg4":
        head = extradata(src, i, timeout)
        old, new = packet_data(src, i, None, 1, timeout), packet_data(tmp, k, None, 1, timeout)
        return [head.hex()[:64]] if head and old and new == head + old else None
    old = annexb_units(packet_data(src, i, bsf[0], 1, timeout))
    new = annexb_units(packet_data(tmp, k, bsf[1], 1, timeout))
    header = hvcc_units(src, i, timeout) if codec == "hevc" else [u for u in annexb_units(extradata(src, i, timeout)) if u[:1] in (b"\x0e", b"\x0f")]
    left, more = iter(old), []
    want = next(left, None)
    for u in new:
        if u == want:
            want = next(left, None)
        elif u in header:
            more.append(u.hex()[:64])
        else:
            return None
    return more if old and want is None and more else None
