# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""The subtitle match check and the reads of the subtitle tracks."""
import contextlib, fractions, json, math, os, re, resource, statistics, subprocess, tempfile, time

from . import align, checks, config, content, decide, ff, judge, logs, matroska, proof, remux, report, runner, store, subsync, vault


def subtitle_ends(path, j, timeout, limit=None, lines=None):
    """{mkvmerge track id: where its last subtitle block ends} from one walk of the blocks of the Matroska file path, see
    matroska.frames(), or None when the walk stops before it reads every Cluster, or less than 10 s of timeout is left.
    A block ends at its time plus its BlockDuration or the DefaultDuration, else where the next block of its track
    starts, as RFC 9559 defines it, see matroska.rfc_ends(). The last block with no duration ends at its time. A block
    whose frame holds no data counts for nothing, as ffmpeg, mkvextract and mkvmerge drop it. lines gets {track id:
    [its blocks, the blocks that start at or after limit]}, one block a SubRip line. The k-th subtitle TrackEntry is mkvmerge's k-th
    subtitle track. A subtitle event with a bogus duration sets the Segment duration, and a remux keeps it."""
    ids = [t["id"] for t in j.get("tracks") or [] if t.get("type") == "subtitles"]
    if timeout < 10 or not ids:
        return None
    try:
        r = matroska.frames(path)
    except (OSError, ValueError):
        return None
    subs = [t for t in r["tracks"] if t["type"] == 17]
    if r["error"] and not r["whole"] or len(subs) != len(ids):   # a walk that read every Cluster whole counts, see matroska.frames()
        return None
    ends, count = {}, {}
    for i, t in zip(ids, subs):
        blocks = [(s, None if d == matroska.NONE else d) for s, d, full in zip(t["time"], t["dur"], t["full"]) if s != matroska.NONE and full]
        ends[i] = max((s if e is None else e for (s, _), e in zip(blocks, matroska.rfc_ends(blocks))), default=0) / 1e9
        count[i] = [len(blocks), sum(limit is not None and s / 1e9 >= limit for s, _ in blocks)]
    if lines is not None:
        lines.update(count)
    return {i: round(e, 3) for i, e in ends.items()}


def subtitle_read(path, j, want):
    """{track position: text_language() of its text} for the text subtitle tracks of a Matroska file at the positions in
    want (docs/design.md, "Subtitle text"). j is its mkvmerge -J probe. It stops at text_language()'s verdict or after
    TEXT_CUES blocks, see subtitle_blocks(). A track the read cannot take gets no entry, or a reason. A failure keeps
    what was read. The job's time limit passes."""
    return subtitle_blocks(path, j, want, config.TEXT_CODECS, config.TEXT_CUES, lambda blocks: decide.text_language(t for _, _, t in blocks if t is not None),
                           lambda why: (None, 0.0, why))


def tag_read(cues, lang):
    """(whether a track of cues [(start, end, text)] tagged lang may leave the file for a mismatch, the read as {"lang",
    "conf", "why"}) (docs/design.md, "Subtitle match"). The read is text_language() of the first TEXT_CUES cues, the
    blocks subtitle_read() reads of a track. The word check holds the cues already, so it reads no file. The fold of
    look-alike letters judges every cue, as the word check does, see decide.latin_lookalikes(). A track may
    leave when its text reads as its tag. text_language() never names a tag whose language is not in TEXT_LANGS, so
    such a track may leave when its text reads as no language. A text too short to judge gives no sign, and its track
    stays."""
    texts = decide.latin_lookalikes([t or "" for _, _, t in cues or ()])
    got = decide.text_count(t for t in texts[:config.TEXT_CUES] if t)
    key = decide.lang_key(lang)
    listed = key in decide.TEXT_KEYS
    ok = decide.lang_key(got[0]) == key if got[0] else not listed and not got[2].startswith("short")
    return ok, dict(zip(("lang", "conf", "why"), got))


def timed(blocks):
    """[(start, end, text)] of subtitle_blocks() in their order. A cue with no duration ends at the start of the next block
    in time order, as RFC 9559 defines the duration of a block with no BlockDuration. The last such cue has no known
    end, so it ends at its start here, and the list is a remux.Unended. A block with no start gives no cue, and nor
    does an empty frame, whose text is None, see cue_text(). An empty frame still ends the cue before it, see
    matroska.rfc_cues()."""
    cues = matroska.rfc_cues([b for b in blocks if b[0] is not None])
    out = [(s, s if e is None else round(e, 9), text) for s, e, text in cues]   # to the ns, as the file stores it
    return remux.Unended(out) if any(e is None for _, e, _ in cues) else out


class Cut(list):
    """The cues of a track whose read was cut short: it stopped at CUE_MAX or PICTURE_MAX blocks, or after READ_WALL
    seconds, or FULL_WALL for full_read(). So the track goes on past its last cue here. A window
    past that cue holds none of the track's cues and could pair its words only with cues far away by chance. So no check
    judges such a window, see before_cut(). A remux rewrites every cue of a track, and a plan of new times or text
    holds only the cues read. So a Cut track gets no plan of its own cues: no whole-file timing, flash or garbled fix,
    see sub_whole(), flash_check() and garbled_tracks(). A whole-track fix still moves every cue. Nor does it time another
    track, see sub_reference()."""


class Forced(list):
    """The cues of a dense forced sidecar, see dense_forced() and item_cues(). A real forced sidecar holds lines only
    where foreign speech plays. So its cues pick the windows of its audio track only when it is the track's only item,
    see sub_groups(). While another item shares the track, its results steer the later hearings in one case only. When
    no other item has a small fix, its own small fix picks the windows of the line, see sub_verdicts()."""


def cut_end(cues):
    """The end of the last cue of cues when its read was cut short, see Cut, else None."""
    return max(e for _, e, _ in cues) if isinstance(cues, Cut) else None


def before_cut(heard, cues):
    """The windows of heard, lid.py's, that end by cut_end() of cues. Every window when the read of cues was whole."""
    end = cut_end(cues)
    return heard if end is None else [w for w in heard if w["at"] + w.get("secs", subsync.WINDOW) <= end]


def subtitle_cues(path, j, want, full=False, bad=None, empty=None):
    """{track position: [(start, end, text)] in seconds, see timed()} of every cue of the text subtitle tracks at the
    positions in want, for the subtitle match check (docs/design.md, "Subtitle match"). SubRip, ASS, SSA and WebVTT
    tracks. A track whose Cues list CUE_MAX blocks or more gives a Cut, as the read stopped there, and so does a read
    that took READ_WALL seconds. A block that gives no cue still counts. With full, a track the Cues do not index comes
    from full_read(). A track the read cannot take gets no entry. The set bad gets the position of each SubRip track
    with a cue read that is not UTF-8. The dict empty gets the count of empty frames of each track the Cues index, see
    subtitle_blocks()."""
    capped = set()
    got = subtitle_blocks(path, j, want, config.SUB_CODECS, config.CUE_MAX, timed, lambda why: None, capped, bad, empty)
    got = {p: Cut(c) if p in capped else c for p, c in got.items() if c}
    if full and (lost := set(want) - set(got)):
        whole = full_read(path, j)
        got.update({p: c for p, c in whole["cues"].items() if p in lost and c})
        if bad is not None:
            bad.update(set(whole.get("not_utf8") or ()) & lost)
    return got


def sub_codecs(j):
    """{subtitle position: its codec id} of an mkvmerge -J probe."""
    return {f"s{n}": (t.get("properties") or {}).get("codec_id") for n, t in enumerate((t for t in j.get("tracks") or [] if t.get("type") == "subtitles"), 1)}


def cue_entries(f, numbers, cap):
    """(the file offset of the Segment data or None, decide.cue_blocks() of the track numbers) of the open
    Matroska file f, from its Cues. A second SeekHead may list the Cues, see checks.seeks()."""
    b = f.read(config.HEADER_READ); seg = decide.segment_start(b)
    if not seg:
        return None, {}
    ds, seek = seg[0], checks.seeks(f, b, seg[0])[0]
    for pos in seek.get(decide.CUES, [])[:1]:
        f.seek(ds + pos); e = decide.element(f.read(12), 0)
        if e and e[0] == decide.CUES and e[2] is not None and e[2] <= config.CUES_MAX:
            f.seek(ds + pos + e[1])
            return ds, decide.cue_blocks(f.read(e[2]), numbers, cap)
    return ds, {}


def cue_lengths(path, j, want, full=False):
    """{track position: [the CueDuration of each cue entry, in seconds, or None]} of the subtitle tracks at the
    positions in want, from the Cues alone, for the flash check. mkvmerge and ffmpeg write one per subtitle block. An
    entry with no CueDuration gives None, so the check reads the blocks. A track with no entry gets no list, but with
    full a track the Cues do not index gets the durations of full_read(). A failed read gives {}."""
    number = {f"s{n}": (t.get("properties") or {}).get("number") for n, t in enumerate((t for t in j.get("tracks") or [] if t.get("type") == "subtitles"), 1)}
    scale = ((j.get("container") or {}).get("properties") or {}).get("timestamp_scale") or 1000000
    try:
        with open(path, "rb", buffering=0) as f:
            got = cue_entries(f, {number[p] for p in want if number.get(p)}, config.CUE_MAX)[1]
    except OSError:
        return {}
    out = {p: [d * scale / 1e9 if d is not None else None for _, _, d in got[number[p]]] for p in want if got.get(number.get(p))}
    if full and any(not got.get(number.get(p)) for p in want):
        out.update({p: [e - s for s, e, _ in c] for p, c in full_read(path, j)["cues"].items() if p in want and not got.get(number.get(p))})
    return out


FULL = {}   # (path, size, mtime_ns) -> full_read() of that file, so a run reads a file whole at most once


def cue_less(path, j):
    """The positions of the subtitle tracks of path that no cue entry indexes. Old mkvmerge versions wrote none for
    subtitles. A file that does not read as Matroska names none."""
    number = {f"s{n}": (t.get("properties") or {}).get("number") for n, t in enumerate((t for t in j.get("tracks") or [] if t.get("type") == "subtitles"), 1)}
    try:
        with open(path, "rb", buffering=0) as f:
            ds, got = cue_entries(f, {n for n in number.values() if n}, 1)
    except OSError:
        return set()
    return {p for p, n in number.items() if n not in got} if ds is not None else set()


def full_read(path, j):
    """{"cues": {track position: [(start, end, text)] in seconds}, "tracks", "not_utf8", "took", "cpu", "why"} of the
    subtitle tracks of path that no cue entry indexes, from one walk of every Cluster, see matroska.frames()
    (docs/design.md, "Subtitle match"). A film takes about a minute, so only --sub-check and --sub-time ask for it, and
    an import never does. Each block of those tracks is read at its byte as subtitle_blocks() reads a block the Cues
    index, see read_block(). Its start and its duration come from the walk, and a cue with no duration ends as timed()
    ends it. An empty frame gives no cue, see cue_text(). A walk that stops at damage keeps the cues before it, each track a Cut, and why says where. A PGS track gives its display sets, see pgs_shows(), and a VobSub track its packets, each ending at its
    stop command. The result is kept for the file as it is, so a run reads a file whole once. A failure gives no cues
    and why. A track keeps CUE_MAX cues at most, PICTURE_MAX for pictures, and the reads of the blocks stop after
    FULL_WALL seconds. A track cut short either way gives a Cut, and a stop gives why too. not_utf8 lists the SubRip
    tracks whose bytes are not all UTF-8."""
    st = os.stat(path)
    key = (path, st.st_size, st.st_mtime_ns)
    if key in FULL:
        return FULL[key]
    out, lost = {"cues": {}, "tracks": [], "not_utf8": [], "took": 0.0, "cpu": 0.0, "why": None}, cue_less(path, j)
    take = {}
    for n, t in enumerate((t for t in j.get("tracks") or [] if t.get("type") == "subtitles"), 1):
        p = t.get("properties") or {}
        if f"s{n}" in lost and p.get("codec_id") in config.SUB_CODECS + config.PICTURE_CODECS and p.get("content_encoding_algorithms") in (None, "0") \
                and p.get("number"):
            take[f"s{n}"] = (p["number"], p["codec_id"], p.get("content_encoding_algorithms") == "0")
    if not take:
        return out
    t0, c0 = time.monotonic(), time.process_time()
    try:
        r = matroska.frames(path)
        walked = {t["number"]: t for t in r["tracks"]}
        until, late = t0 + config.FULL_WALL, False
        with open(path, "rb", buffering=0) as f:
            for p, (number, codec, packed) in take.items():
                t, blocks, bad, done = walked.get(number) or {"time": ()}, [], False, 0
                cap = config.PICTURE_MAX if codec in config.PICTURE_CODECS else config.CUE_MAX
                for k in range(len(t["time"])):   # a block that gives no cue still counts
                    config.DEADLINE.check()
                    if k >= cap or (late := late or time.monotonic() > until):
                        break
                    data, done = read_block(f, t["place"][k], number, codec, packed)[0], k + 1
                    if data is not None:
                        bad = bad or (codec == "S_TEXT/UTF8" and not proof.utf8(data))
                        blocks.append((t["time"][k] / 1e9, None if t["dur"][k] == matroska.NONE else t["dur"][k] / 1e9, cue_text(data, codec)))
                cues = pgs_shows(sorted(blocks, key=lambda x: x[0])) if codec == "S_HDMV/PGS" else \
                    ended(timed((a, spu_stop(x) or d, "") for a, d, x in blocks)) if codec == "S_VOBSUB" else timed(blocks)
                out["cues"][p] = Cut(cues) if done < len(t["time"]) or r["error"] else cues
                out["not_utf8"] += [p] if bad else []
        out.update(tracks=sorted(take), took=round(time.monotonic() - t0, 1), cpu=round(time.process_time() - c0, 1))
        if late or r["error"]:
            out["why"] = f"the read stopped after {config.FULL_WALL} s" if late else config.mask(f"the walk stopped: {r['error']}")[:200]
            out["why"] += ", so each track holds only the cues read"
    except (OSError, ValueError) as ex:
        out.update(cues={}, why=config.mask(f"the whole-file read failed: {type(ex).__name__}: {ex}")[:200])
    while len(FULL) >= 8:   # the files a backfill's workers read now, never the whole library
        FULL.pop(next(iter(FULL)))
    FULL[key] = out
    return out


def read_block(f, at, number, codec, packed):
    """matroska.block_data() of the block of track number of codec at byte at of the open file f, with packed as
    there. A PGS block gives its first bytes, as they say whether it shows or clears."""
    return matroska.block_data(f, at, number, codec == "S_HDMV/PGS", packed, config.TEXT_BLOCK)


def cue_text(data, codec):
    """The text of a cue of codec from its frame data: the bytes of a picture, the text of a SubRip or WebVTT cue, and
    the text of an ASS or SSA event. An ASS event holds 8 fields before its text. HandBrake ends each event with a NUL
    byte, and mkvextract drops it. So the text leaves it out, and a plan pairs with the extracted text, see
    remux.set_ends(). An empty frame of a text codec gives None. ffmpeg, mkvextract and mkvmerge drop it, so it gives
    no cue, see timed()."""
    if codec in config.PICTURE_CODECS:
        return data
    if not data:
        return None
    text = data.decode("utf-8", "replace")
    return text.split(",", 8)[-1].removesuffix("\0") if codec in ("S_TEXT/ASS", "S_TEXT/SSA") else text


def flash_check(path, j, sides, full=False, stop=None):
    """{subtitle position or sidecar name: flash_plan()} of the text tracks and .srt sidecars whose cues flash
    (docs/design.md, "Subtitle match"). Any language and any role, forced too. The Cues give the duration of each
    block, so only a track whose median entry lasts under subsync.FLASH is read in full, and only when the read
    gets a cue or an empty frame for each entry. A track whose read was cut short gets no plan, see Cut. A track with an entry that has no
    CueDuration is read too. With full, a track the Cues do not
    index comes from full_read(). stop() true before a read leaves that track and the rest unread. SubRip, ASS, SSA
    and WebVTT tracks. sides are sidecar_subs() entries, read in their file order."""
    codecs, out = sub_codecs(j), {}
    lens = cue_lengths(path, j, {p for p, c in codecs.items() if c in config.SUB_CODECS}, full)
    for p in sorted((p for p, ds in lens.items() if ds and (None in ds or statistics.median(ds) < subsync.FLASH)), key=lambda p: int(p[1:])):
        if stop and stop():
            break
        empty = {}
        cues = subtitle_cues(path, j, {p}, full, empty=empty).get(p) or []
        whole = len(cues) + empty.get(p, 0) == len(lens[p]) and not isinstance(cues, Cut)   # an empty frame has an entry and no cue
        plan = remux.flash_plan(cues, codecs[p] in ("S_TEXT/ASS", "S_TEXT/SSA")) if whole else None
        out.update({p: plan} if plan else {})
    for s in sides:
        plan = remux.flash_plan(side_cues(s))
        out.update({s["name"]: plan} if plan else {})
    return out


def side_cues(s):
    """[(start, end, text)] in seconds of the cues of a sidecar_subs() entry s in file order, see proof.srt_blocks(). A
    plan of new times pairs with the cues of the file in this order, see remux.set_ends(). A file that does not read,
    or does not decode as its charset now, gives []."""
    try:
        with open(s["path"], "rb") as f:
            return [(a / 1000, b / 1000, t) for a, b, t in proof.srt_blocks(f.read().decode(proof.PY_CHARSET[s["charset"]]))]
    except (OSError, UnicodeDecodeError):
        return []


def same_cues(a, b):
    """Whether two reads of a subtitle give the same cue starts, to the ms. A plan by the place of each line in start
    order then pairs with the cues of either read, see remux.time_plan()."""
    return sorted(round(c[0], 3) for c in a) == sorted(round(c[0], 3) for c in b)


def subtitle_blocks(path, j, want, codecs, cap, use, failed, capped=None, bad=None, empty=None):
    """{track position: use(its blocks)} for the tracks of codecs at the positions in want. mkvmerge and ffmpeg index
    every subtitle block in the Cues, so the read takes the Cues and then each block by its index entry, one small read
    each. It never reads a Cluster in full, so the cost does not grow with the file size. use gets an iterator of
    (start seconds, duration seconds or None, text) over at most cap blocks in file order, read one at a time while use
    asks, see decide.cue_blocks(). A picture track gives the frame's bytes for its text, and a PGS block only its first bytes, see picture_cues(). A
    track with a content encoding other than zlib, and a track the Cues do not index get no entry, or failed(why). A
    failure keeps what was read. The job's time limit passes. A track's read stops after READ_WALL seconds. The set
    capped gets the position of each track whose read stopped there, or whose Cues list cap blocks or more. The set bad
    gets the position of each SubRip track with a block read that is not UTF-8. The dict empty gets the count of empty
    frames read of each text track, which give no cue, see cue_text()."""
    tracks, n, out = {}, 0, {}
    for t in j.get("tracks") or []:
        p = t.get("properties") or {}
        if t.get("type") != "subtitles":
            continue
        n += 1
        if f"s{n}" in want and p.get("codec_id") in codecs and p.get("content_encoding_algorithms") in (None, "0") and p.get("number"):
            tracks[p["number"]] = (f"s{n}", p["codec_id"], p.get("content_encoding_algorithms") == "0", p.get("default_duration"))
    if not tracks:
        return out
    scale = ((j.get("container") or {}).get("properties") or {}).get("timestamp_scale") or 1000000   # ns a tick
    try:
        with open(path, "rb", buffering=0) as f:   # unbuffered, so each read takes only the bytes it asks for
            ds, cues = cue_entries(f, set(tracks), cap)
            clusters, late = {}, set()
            if ds is None:
                return out

            def blocks(number, codec, packed, dd):   # the cues of one track, read one block at a time while use() asks
                until = time.monotonic() + config.READ_WALL
                for i, (cp, rp, _) in enumerate(cues[number]):
                    config.DEADLINE.check()   # up to cap small reads, each a wait on a cold NFS file
                    if i and time.monotonic() > until:   # a slow share: the read stops here, see Cut
                        late.add(number)
                        return
                    if i % config.TEXT_AHEAD == 0:   # start the reads of the next blocks at once, so a cold NFS read waits about once a batch
                        for c, r, _ in cues[number][i:i + config.TEXT_AHEAD]:   # the Cluster header and its Timestamp, then the block
                            os.posix_fadvise(f.fileno(), ds + c, 48, os.POSIX_FADV_WILLNEED)
                            os.posix_fadvise(f.fileno(), ds + c + 5 + r, 1031, os.POSIX_FADV_WILLNEED)
                    if cp not in clusters:   # (data start, Timestamp). The Timestamp comes first, after ffmpeg's CRC-32.
                        f.seek(ds + cp); h = f.read(48); e = decide.element(h, 0)
                        kids = decide.children(h, e[1], len(h)) if e and e[0] == decide.CLUSTER else ()
                        ts = next((int.from_bytes(h[d:d + n], "big") for i, d, n in kids if i == decide.TIMESTAMP), None)
                        clusters[cp] = (e[1], ts) if e and e[0] == decide.CLUSTER else None
                    if clusters[cp] is None:
                        continue
                    data, times = read_block(f, ds + cp + clusters[cp][0] + rp, number, codec, packed)
                    if data is not None:
                        start = (clusters[cp][1] + times[0]) * scale / 1e9 if times and clusters[cp][1] is not None else None
                        if bad is not None and codec == "S_TEXT/UTF8" and not proof.utf8(data):
                            bad.add(tracks[number][0])
                        if (text := cue_text(data, codec)) is None and empty is not None:
                            empty[tracks[number][0]] = empty.get(tracks[number][0], 0) + 1
                        # a block with no BlockDuration lasts the DefaultDuration, else timed() ends it (RFC 9559)
                        yield start, times[1] * scale / 1e9 if times and times[1] is not None else dd / 1e9 if dd else None, text
            for number, (pos, codec, packed, dd) in tracks.items():
                out[pos] = use(blocks(number, codec, packed, dd)) if number in cues else failed("the Cues index none of its blocks")
                if capped is not None and (number in late or len(cues.get(number) or ()) >= cap):
                    capped.add(pos)
    except Exception as ex:   # the text is one signal among others, so a failed read never stops a job
        out.update({p: failed(config.mask(f"the read failed: {type(ex).__name__}: {ex}")[:200]) for p, *_ in tracks.values() if p not in out})
    return out


def pgs_shows(sets):
    """[(start, end, "")] of PGS display sets [(start, None, PCS bytes)] in time order. A set whose composition holds an
    object shows a cue, and the next set that is not a palette update ends it. A palette update only changes colours,
    as in a fade. A cue that no set ends has no known end, so it gives no cue, see ended()."""
    out, since = [], None
    for s, _, pcs in sets:   # a PCS: type 0x16, its size, then width, height, rate, number, state, palette update, palette, objects
        if s is None or len(pcs) < 14 or pcs[0] != 0x16 or (pcs[11] and pcs[13] and since is not None):
            continue
        if since is not None:
            out.append((since, s, ""))
        since = s if pcs[13] else None
    return out


def ended(cues):
    """The picture cues of timed() less the last one when its end is not known, see remux.Unended. A picture cue gives
    only its times, so a cue with no end gives nothing to fit. The block stays in the file, and a fix of the whole track
    moves it with every other block."""
    if not isinstance(cues, remux.Unended):
        return cues
    last = max(range(len(cues)), key=lambda k: (cues[k][0], k))   # the cue rfc_ends() leaves with no end
    return cues[:last] + cues[last + 1:]


def picture_cues(path, j, want, full=False):
    """{track position: [(start, end, "")] in seconds} of the PGS and VobSub tracks at the positions in want, for the
    reference timing of --sub-time (docs/design.md, "Subtitle match"). A PGS cue comes from its display sets, see
    pgs_shows(). A VobSub packet is one cue that ends at its stop command, see spu_stop(), else at its
    BlockDuration, else as a text cue ends, see timed(). A last cue with no known end gives no cue, see ended(). With
    full, a track the Cues do not index comes from full_read(). No picture cue lasts over subsync.SPAN seconds. A track
    the read cannot take gets no entry. A read cut short gives a Cut, as in subtitle_cues()."""
    vob, capped = {t for t, c in sub_codecs(j).items() if c == "S_VOBSUB"}, set()
    got = subtitle_blocks(path, j, want & vob, ("S_VOBSUB",), config.PICTURE_MAX,
                          lambda b: ended(timed((s, spu_stop(spu) or d, "") for s, d, spu in b)), lambda why: None, capped)
    got.update(subtitle_blocks(path, j, want - vob, ("S_HDMV/PGS",), config.PICTURE_MAX, lambda b: pgs_shows(sorted(b, key=lambda x: x[0] or 0)),
                               lambda why: None, capped))
    got = {p: Cut(c) if p in capped else c for p, c in got.items() if c}
    if full and set(want) - set(got):
        got.update({p: c for p, c in full_read(path, j)["cues"].items() if p in set(want) - set(got) and c})
    return {p: (Cut if isinstance(c, Cut) else list)((s, min(e, s + subsync.SPAN), t) for s, e, t in c) for p, c in got.items()}


def spu_stop(spu):
    """Seconds from the start of a VobSub packet to its stop command, or None. Each control sequence holds its time in
    units of 1024/90000 s, the offset of the next sequence, and commands of fixed sizes up to 0xff, as ffmpeg's dvdsub
    decoder reads them. 0x02 stops the display."""
    size = {0: 0, 1: 0, 2: 0, 3: 2, 4: 2, 5: 6, 6: 4}
    pos, seen = int.from_bytes(spu[2:4], "big"), set()
    while pos + 4 <= len(spu) and pos not in seen:
        seen.add(pos)
        date, nxt, k = int.from_bytes(spu[pos:pos + 2], "big"), int.from_bytes(spu[pos + 2:pos + 4], "big"), pos + 4
        while k < len(spu) and spu[k] in size:
            if spu[k] == 2:
                return date * 1024 / 90000
            k += 1 + size[spu[k]]
        pos = nxt
    return None


def lid_kept(path, index):
    """[(start, seconds)] of the audio the language check kept for path, see lid.kept_pcm(). [] when lid.py does not import."""
    try:
        from . import lid
    except ImportError:
        return []
    return lid.kept_pcm(os.path.join(config.CFG.state_dir, "lid.sqlite"), path, index)


SUB_SOURCES = ("hook", "deep_analysis", "recheck", "check", "backfill_job", "check_job")   # an import, the jobs of the background queue and --check follow SUBTITLES


def sub_on(source, sub_check=False):
    """The subtitle match check runs: on an import, in the deep analysis, in a recheck and with --check unless SUBTITLES
    is off, and in a backfill only with --sub-check or --sub-time, whatever SUBTITLES says."""
    return config.CFG.subtitles != "off" if source in SUB_SOURCES else sub_check


def sub_fixes(source):
    """Whether the subtitle check may change the file: remove a track, retime, lengthen cues, move a sidecar or turn a
    flag off. An import, the deep analysis, a recheck and --check do at SUBTITLES fix or deep. --sub-check and --sub-time
    do with --apply."""
    return source not in SUB_SOURCES or config.CFG.subtitles in ("fix", "deep")


def sub_audio(ts, edits=()):
    """{language key: the ffmpeg audio index of the main track the subtitle check hears for that language}. The track
    that plays wins when it speaks the language, else the first main track that does. ts is decide.classify()."""
    play, out = decide.default_audio(ts, edits), {}
    for i, t in enumerate(t for t in ts if t["kind"] == "a"):
        k = decide.lang_key(t["lang"])
        if t["role"] == "main" and t["lang"] not in decide.UNTAGGED and (k not in out or t is play):
            out[k] = i
    return out


def spaced(lang):
    """The language writes spaces between its words, so the check can compare them, see NO_SPACES."""
    return decide.lang_key(lang) not in {decide.lang_key(x) for x in config.NO_SPACES}


def sub_targets(j, d):
    """{subtitle position: (its language, the ffmpeg audio index it is compared with)} of the text tracks a viewer
    would use: SubRip, ASS, SSA or WebVTT, in a SUB_ROLES role, in the language of a main audio track. j is the mkvmerge
    -J probe of a Matroska file and d its decision."""
    codec, audio = sub_codecs(j), sub_audio(d["tracks"], d["edits"])
    return {t["pos"]: (t["lang"], audio[decide.lang_key(t["lang"])]) for t in d["tracks"] if t["kind"] == "s"
            and codec.get(t["pos"]) in config.SUB_CODECS and t["role"] in config.SUB_ROLES and decide.lang_key(t["lang"]) in audio and spaced(t["lang"])}


def sub_groups(items):
    """{ffmpeg audio index: (language, the cues that pick its windows, sorted)} of sub_verdicts() items. The items of one
    audio track share its windows and one hearing. The cues of all its items pick them, but Forced cues only when no
    other item shares the track."""
    out = {}
    for k, (lang, idx, cues) in items.items():
        out.setdefault(idx, (lang, []))[1].append(cues)
    return {idx: (lang, sorted(c for cs in ([x for x in g if not isinstance(x, Forced)] or g) for c in cs)) for idx, (lang, g) in out.items()}


def sub_verdicts(path, j, items, starts=None, line=True, deep=False, streams=None):
    """{key: result} of the subtitle match check (docs/design.md, "Subtitle match") for items {key: (language, ffmpeg
    audio index, [(start, end, text)] in seconds)}. The items of one audio track share its windows, picked from all
    their cues by subsync.windows(), and one hearing. When a window hears under subsync.MIN_WORDS words and
    the other does not, lid.py hears a longer window in the same part of the file, in the same process. Later
    hearings follow what the check asks for: windows where a far drift puts the speech when too few windows heard
    enough, then windows where a matched window's offset puts the speech of a late track that runs past the end, a
    longer window around a window with too few matched cues for a fix, and a middle window to confirm a ratio. Only the
    first hearing names a mismatch. A file whose windows hear enough pays for one hearing. result is subsync.check()
    with "audio", "starts" ([window starts, seconds] of each hearing) and the hearings' facts: "cached", "reused",
    "cpu", "took", "profile". starts {audio index: that list} forces the hearings of an earlier check, so a check after
    a conversion reads the words carried over. A missing install, too little time, a timeout or an error gives unknown
    and never fails the job. The job's time limit passes.

    With line, a fix that subsync.needs_line() names needs one more hearing: a window at a third and one at two
    thirds of the file, which must both sit on the fitted line, see subsync.on_line(). Else the times stay with the
    fix's offset in "unfixed", so they alert. With deep, an import that queues a deep analysis, the deep analysis judges
    the times with its whole-file timing, and the import holds the alert for it. Those windows never change the
    verdict. With line, a fix must also raise the share of the word check's matched cues in their spans, see
    subsync.timing(). --sub-time and the deep analysis pass line False, as the whole-file timing takes the place of a
    fix, see sub_whole().

    streams is where the video and the audio end, from the header probe of the caller. Without it, the hearing at a
    matched window's offset probes the header again, see checks.header_of()."""
    dur, out = decide.duration(j), {}
    left = config.DEADLINE.left()   # None when no time limit runs, as in a backfill
    budget, spent = (min(config.SUB_TIMEOUT, left - config.LID_RESERVE) if left else config.SUB_TIMEOUT), [0.0]
    for idx, (lang, cues) in sub_groups(items).items():
        keys, heard, runs = [k for k, x in items.items() if x[1] == idx], [], []
        lead = [k for k in keys if not isinstance(items[k][2], Forced)] or keys   # the items whose results steer the later hearings
        stop, plan = decide.STOPWORDS.get(lang, frozenset()), (starts or {}).get(idx)

        def listen(ws, secs=subsync.WINDOW, more=None, tag=None):   # one hearing, or why none
            if budget - spent[0] < 10:
                return f"no time left of the {max(budget, 0):.0f} seconds the check may take"
            t0 = time.monotonic()
            got = checks.lid_run(path, idx, j, (), budget - spent[0], words=(lang, ws, secs, more))
            spent[0] += time.monotonic() - t0 - got.get("waited", 0)
            if not got.get("windows"):
                return config.mask(str(got.get("why") or "no words"))[:200]
            heard.extend(got["windows"]); runs.append(dict(got, starts=[ws, secs] + ([more, tag] if tag else [])))   # a replay skips the line
            return None
        first = plan[0][0] if plan else subsync.windows(cues, dur, stop, lid_kept(path, idx))
        more = None if plan else subsync.windows(cues, dur, stop, secs=subsync.THIRD, taken=first) if first else None
        why = listen(first, more=more) if first else "a part of the file holds no cue"
        check = lambda: {k: subsync.check(before_cut(heard, items[k][2]), items[k][2], lang, dur, gain=line) for k in keys}   # see Cut
        res = {} if why else check()
        before, done = res, set()   # the verdicts of the first hearing, and the later hearings and windows made
        for p in (plan or [])[1:] if not why else ():
            if p[3:] != ["line"]:   # the windows on the line never join the fit, and the same fix picks them again below
                listen(*p[:3])
                res = check()
        for _ in range(5) if not (why or plan) else ():   # ext, drift, hint and ext leave a fifth for the middle window
            ts = [res[k].get("timing") or {} for k in lead]
            poor = {a for t in ts for a in t.get("few", ())}   # windows with too few cues whose first words matched
            seen = max((res[k]["windows"] for k in lead), key=len, default=[])   # the windows the check took
            halves = {w["at"] < dur / 2 for w in seen if w["words"] >= subsync.MIN_WORDS and w["at"] not in poor}
            ext = sorted(a for a in poor - done if any(w["at"] == a and w.get("secs", subsync.WINDOW) < subsync.THIRD for w in heard))
            if ext:
                # A window with too few cues whose first words matched: hear a window of THIRD seconds around it.
                done.update(ext)
                step = ([round(max(0.0, a - (subsync.THIRD - subsync.WINDOW) / 2), 1) for a in ext], subsync.THIRD, None)
            elif len(halves) < 2 and "drift" not in done:
                # A half of the file with no window that heard enough. A drift far from 1 moves the speech of the
                # densest cues away from a window at cue time, so hear where each far ratio puts it. A window whose
                # words matched says where the cues sit, see subsync.drift().
                done.add("drift")
                hint = max(((w["overlap"] * w["words"], w["at"] + subsync.WINDOW / 2, w["offset"]) for w in seen
                            if w["offset"] is not None), default=(0,))
                ws = [a for a in subsync.drift([s for s in first if (s < dur / 2) not in halves], hint[1:] if hint[0] >= 3 else None)
                      if all(abs(a - w["at"]) >= subsync.WINDOW / 2 for w in heard)]
                step = (ws, subsync.WINDOW, None)
            elif len(halves) < 2 and "hint" not in done and (hint := max(
                    ((w["overlap"] * w["words"], w["at"] + subsync.WINDOW / 2, w["offset"]) for w in seen
                     if w["words"] >= subsync.MIN_WORDS and w["overlap"] >= subsync.MATCH), default=None)) \
                    and hint[2] > 0 and max(c[1] for c in cues) > (end := streams or (checks.header_of(path, j) or {}).get("streams")
                                                                   or checks.audio_span(path, j, idx)):
                # A window that counts toward a match says where the cues sit, and the other half still has no window.
                # Subtitles of another cut can sit minutes late at ratio 1, where no far ratio puts a window. Such a
                # track runs past the end of the audio and the video. The header probe reads where they end in the
                # last clusters. The late track sets the header duration, and a file that ffmpeg wrote has no DURATION
                # tag, so audio_span() gives the header duration there. On such a file the probe reads every subtitle
                # event, see subtitle_ends(). So the caller passes the end it read, and the probe runs again here only
                # without it. A late track whose tail is in time ends before the video and the audio end. A fix through
                # this window would move that tail early, so that track gets no hearing here.
                # Hear where the offset puts the speech of that half's densest cues, at ratio 1 and at each far
                # ratio, before the audio ends. One such hearing at most.
                done.add("hint")
                ws = [a for a in subsync.drift([s for s in first if (s < dur / 2) not in halves], hint[1:], ((1,),) + subsync.FAR)
                      if a + subsync.WINDOW <= end and all(abs(a - w["at"]) >= subsync.WINDOW / 2 for w in heard)]
                step = (ws, subsync.WINDOW, None)
            elif (fix := next((t["confirm"] for t in ts if t.get("confirm")), None)) and "middle" not in done:
                # A ratio waits for a middle window near the centre between the others, see subsync.middle(). Its
                # densest cues lie at cue times, and the fix to confirm says where their speech is in the audio, many
                # seconds away for a 25 fps track. When it hears too little, as on a chant that Whisper drops, a window
                # of THIRD seconds elsewhere in that part is heard in the same process.
                done.add("middle")
                part = subsync.middle(fix, dur)
                mid = subsync.windows(cues, dur, stop, parts=part)
                alt = subsync.windows(cues, dur, stop, secs=subsync.THIRD, taken=mid, parts=part) if mid else []
                at, alt = ([round(max(0.0, subsync.moved(s * 1000, fix) / 1000), 1) for s in ws if s is not None] for ws in (mid, alt))
                step = (at, subsync.WINDOW, alt or None)
            else:
                break
            if not step[0] or listen(*step):
                break
            res = check()
        small = sorted((k for k, r in res.items() if line and not why and r["verdict"] == "match" and subsync.needs_line((r.get("timing") or {}).get("fix"), dur)),
                       key=lambda k: k not in lead)   # the windows follow the fix of a lead item first
        if small:   # a small or ratio fix: two more windows must sit on its line, see the docstring
            f0 = res[small[0]]["timing"]["fix"]
            taken = [float(fractions.Fraction(f0["rate"])) * w["at"] + f0["offset"] for w in heard]   # the windows heard so far, in cue time
            ws = subsync.windows(cues, dur, stop, taken=taken, parts=subsync.LINE_PARTS)
            alt = subsync.windows(cues, dur, stop, secs=subsync.THIRD, taken=taken + [s for s in ws if s is not None],
                                      parts=subsync.LINE_PARTS) if ws else []
            audio = lambda s: None if s is None else round(max(0.0, subsync.moved(s * 1000, f0) / 1000), 1)   # where the fix puts its speech
            ws, alt = [audio(s) for s in ws], [audio(s) for s in alt] or [None] * len(ws)
            missed = "no cue lies free at a third or at two thirds of the file" if len(ws) != len(subsync.LINE_PARTS) or None in ws else \
                listen(ws, more=alt, tag="line")
            for k in small:
                t = res[k]["timing"]
                if missed or not subsync.on_line(before_cut(heard, items[k][2]), items[k][2], lang, t["fix"], list(zip(ws, alt))):
                    # The times found off stay, so they alert. An import whose deep analysis follows holds the alert for it.
                    # Line windows never heard get "unheard", so the alert names the hearing as the step that stopped.
                    res[k] = dict(res[k], timing={"fix": None, "unconfirmed": t["fix"], "unfixed": t["fix"]["offset"], "line": ws,
                                                  **({"unheard": True} if missed else {}), "why": (
                        f'{t["why"]}, but {"the windows at a third and two thirds of the file do not sit on its line" if not missed else missed}, so '
                        + ("the deep analysis judges it" if deep else "the times stay"))})
                else:
                    res[k] = dict(res[k], timing=dict(t, line=ws, why=f'{t["why"]}, and the windows at a third and two thirds of the file sit on its line'))
        for k, r in res.items():   # only the first hearing's windows sit where the cues are dense, so only they name a mismatch
            if r["verdict"] == "mismatch" and before[k]["verdict"] != "mismatch":
                res[k] = dict(r, verdict="unknown", why=f'{r["why"]}, but only in windows heard after the first, which can sit where no cue is')
        facts = {"audio": idx, "starts": [r["starts"] for r in runs] or ([[first, subsync.WINDOW]] if first else []),
                 "cached": all(r.get("cached") for r in runs), "reused": sum(r.get("reused") or 0 for r in runs),
                 **{k: round(sum(r.get(k) or 0 for r in runs), 2) for k in ("cpu", "took", "waited") if any(k in r for r in runs)},
                 **({"profile": [r["profile"] for r in runs if r.get("profile")]} if any(r.get("profile") for r in runs) else {})}
        for k in keys:
            out[k] = dict(verdict="unknown", why=why, windows=[], timing=None, **facts) if why else dict(res[k], **facts)
    return out


def sub_hold(ts, known, lang):
    """Why a mismatch of a subtitle in lang cannot count, or None (docs/design.md, "Subtitle match"). A right subtitle
    can translate other speech than the audio it is compared with, such as the Japanese original beside an English
    dub. A dub script and a translation use other words, so such a track can read as a mismatch. known holds the
    item's original languages as 639-2 codes, from the app or TMDB. When the two name different languages, known is a
    checks.Split, and the mismatch never counts. When known names one language, the mismatch counts unless the
    original is another language than the subtitle, so an English original with a Spanish dub keeps the check. When
    no original is known, another main audio language in the file stands in for it. ts is decide.classify()."""
    key = decide.lang_key(lang)
    orig = {decide.lang_key(x): x for x in sorted(known or ()) if x and x not in decide.UNTAGGED}
    if isinstance(known, checks.Split):
        return f"the app and TMDB name different original languages, {' and '.join(sorted(orig.values()))}, and the subtitle may translate either"
    if orig:
        return None if key in orig else f"the original language is {', '.join(sorted(orig.values()))}, and the subtitle may translate it"
    other = sorted({t["lang"] for t in ts if t["kind"] == "a" and t["role"] == "main" and t["lang"] not in decide.UNTAGGED
                    and decide.lang_key(t["lang"]) != key})
    return f"no original language is known, and the file also carries {', '.join(other)} audio, which the subtitle may translate" \
        if other else None


def sub_held(res, items, ts, known):
    """res of sub_verdicts() with each mismatch that sub_hold() rules out turned into unknown, its why extended. So is
    the mismatch of a dense forced sidecar, an item with Forced cues. A real forced sidecar translates foreign speech.
    Its words match the audio only where it holds English lines, and forced_sides() holds such a match by the share.
    Elsewhere they do not match, and the word check cannot tell it from a wrong file. So a mismatch keeps its name, its
    times and its forced flag, with no alert. sub_spoken() and sub_others() take only a mismatch, so they spend no read
    and no hearing on it."""
    for k, r in res.items():
        why = r["verdict"] == "mismatch" and ("its name marks it forced, and a forced subtitle translates other speech, so only a match counts"
                                              if isinstance(items[k][2], Forced) else sub_hold(ts, known, items[k][0]))
        if why:
            r.update(verdict="unknown", why=f'{r["why"]}, but {why}', held=True)
    return res


def sub_judged(path, j, items, ts, known, starts=None, line=True, deep=False, streams=None):
    """The sub_verdicts() of items, then sub_held(), sub_spoken() and sub_others() on them. The check of a Matroska file
    and the check of a conversion both judge their items here. The arguments are those of the four."""
    res = sub_held(sub_verdicts(path, j, items, starts, line, deep, streams), items, ts, known)
    return sub_others(path, j, sub_spoken(path, j, res, items), items, ts)


def sub_spoken(path, j, res, items):
    """res of sub_held() after a read of the spoken language of the windows of each mismatch left (docs/design.md,
    "Subtitle match"). A right subtitle also translates speech in another language than its own, as in a film with
    scenes in Arabic. Whisper, told the subtitle's language, hears few of its words there, so such a window reads as a
    mismatch. One lid.py run names the language of each window that counted, see checks.lid_langs(), and each window
    logs it as "lang" and "prob". A window whose speech reads as another language does not count. With under two
    windows left, the mismatch turns into unknown, so the track stays with no change and no alert. So does a read that
    gives no answer, as with no time left, and a read a stop leaves out, see runner.stop_asked(). The items of one
    audio track share one read. The reads share the time of one check, SUB_TIMEOUT, within the job's time limit."""
    bad = [k for k, r in res.items() if r["verdict"] == "mismatch"]
    left, t0 = config.DEADLINE.left(), time.monotonic()
    budget = min(config.SUB_TIMEOUT, left - config.LID_RESERVE) if left else config.SUB_TIMEOUT
    for idx in sorted({items[k][1] for k in bad}):
        keys = [k for k in bad if items[k][1] == idx]
        counted = lambda k: [w for w in res[k].get("windows") or () if w["words"] >= subsync.MIN_WORDS]   # the windows the verdict took, see subsync.check()
        wins = sorted({(w["at"], w.get("secs", subsync.WINDOW)) for k in keys for w in counted(k)})
        if not wins:   # a verdict no window gave, as a test fakes it
            continue
        room = budget - (time.monotonic() - t0)
        got = {"why": "the run was stopped"} if runner.stop_asked() else checks.lid_langs(path, idx, j, wins, room) if room >= 10 else \
            {"why": f"no time left of the {max(budget, 0):.0f} seconds the check may take"}
        said = {(w["at"], w["secs"]): w for w in got.get("windows") or []}
        for k in keys:
            r, key = res[k], decide.lang_key(items[k][0])
            if not said:
                r.update(verdict="unknown", held=True, why=f'{r["why"]}, but the language of its windows could not be heard: '
                         f'{config.mask(str(got.get("why") or "no answer"))[:200]}')
                continue
            for w in counted(k):
                h = said.get((w["at"], w.get("secs", subsync.WINDOW))) or {}
                w.update(lang=h.get("lang"), prob=h.get("prob"))
            other = [w for w in counted(k) if w["lang"] and decide.lang_key(w["lang"]) != key]
            langs = ", ".join(sorted({w["lang"] for w in other}))
            if other and len(counted(k)) - len(other) < 2:
                r.update(verdict="unknown", held=True, why=f'{r["why"]}, but {len(other)} of its {len(counted(k))} windows speak {langs}, so under two windows count')
            elif other:
                r["why"] = f'{r["why"]}, with {len(other)} window{"s" * (len(other) > 1)} in {langs} left out'
    return res


def sub_others(path, j, res, items, ts):
    """res of sub_held() after one more hearing for each mismatch left (docs/design.md, "Subtitle match"). A right
    subtitle can follow another audio track of its language than the one the check heard: a commentary track, or a
    second main track. So each other audio track in that language hears the windows of the first hearing, with the
    same longer window for a window that hears too little. A window that sub_spoken() left out, as its speech reads as
    another language, stays out of that hearing and its check. One hearing serves every mismatch of the language. A match
    there turns the mismatch into unknown, so the track stays with no change and no alert. So does a hearing that
    gives no answer, as with no time left, and a hearing a stop leaves out, see runner.stop_asked(). "others" logs
    each hearing, with its cost as the first hearing logs it. The hearings share the time of one check, SUB_TIMEOUT,
    within the job's time limit. ts is decide.classify(), whose language of each track counts."""
    bad = {k for k, r in res.items() if r["verdict"] == "mismatch"}
    audio = [t for t in ts if t["kind"] == "a"]
    if not bad or len(audio) < 2:
        return res
    dur, left, t0, waited = decide.duration(j), config.DEADLINE.left(), time.monotonic(), 0.0
    budget = min(config.SUB_TIMEOUT, left - config.LID_RESERVE) if left else config.SUB_TIMEOUT
    for idx, (lang, cues) in sub_groups(items).items():
        keys = [k for k in sorted(bad) if items[k][1] == idx]
        first = keys and ((res[keys[0]].get("starts") or [[None]])[0][0])   # the windows of the first hearing
        if not first:
            continue
        more = subsync.windows(cues, dur, decide.STOPWORDS.get(lang, frozenset()), secs=subsync.THIRD, taken=first) or None
        out = {w["at"] for k in keys for w in res[k].get("windows") or () if w.get("lang") and decide.lang_key(w["lang"]) != decide.lang_key(lang)}
        part = [i for i, a in enumerate(first) if a not in out]   # more holds one longer window per window of first
        first, more = [first[i] for i in part], more and [more[i] if i < len(more) else None for i in part]
        if not first:
            continue
        for n, t in enumerate(audio):
            if not keys:
                break
            if n == idx or t["lang"] in decide.UNTAGGED or decide.lang_key(t["lang"]) != decide.lang_key(lang):
                continue
            room = budget - (time.monotonic() - t0 - waited)
            got = {"why": "the run was stopped"} if runner.stop_asked() else \
                checks.lid_run(path, n, j, (), room, words=(lang, first, subsync.WINDOW, more)) if room >= 10 else \
                {"why": f"no time left of the {max(budget, 0):.0f} seconds the check may take"}
            waited += got.get("waited", 0)
            for k in list(keys):
                r = res[k]
                heard = subsync.check(before_cut([w for w in got["windows"] if w["at"] not in out], items[k][2]), items[k][2], lang, dur, gain=False) \
                    if got.get("windows") else \
                    {"verdict": "unknown", "why": config.mask(str(got.get("why") or "no words"))[:200], "windows": []}
                r["others"] = [*r.get("others", ()), {"audio": n, **{x: heard[x] for x in ("verdict", "why", "windows")},
                                                      **{x: got[x] for x in ("took", "cpu", "cached", "waited") if x in got}}]   # what it cost
                if heard["verdict"] == "match":
                    r.update(verdict="unknown", why=f'{r["why"]}, but on {t["pos"]} {heard["why"]}', held=True)
                elif not got.get("windows"):
                    r.update(verdict="unknown", why=f'{r["why"]}, but {t["pos"]} is in its language too and could not be heard: {heard["why"]}', held=True)
                else:
                    continue
                keys.remove(k)
    return res


def side_code(s):
    """The 639-2 code of a sidecar's language: its name may give en, and the tracks give eng."""
    base = s["lang"].split("-")[0]
    return checks.langs()[0].get(base) or base


def dense_forced(s, dur):
    """Whether the name of the sidecar s marks it forced and it holds POLICY["forced_flag_events"] cues a minute or more
    of the video's dur seconds, the bound of a forced flag on a track, see decide.classify(). Many such sidecars hold
    the whole dialogue, and a player shows them by themselves under audio in their language. So the word check takes
    them, see forced_sides()."""
    return proof.SIDECAR_FLAGS["forced"] in s["flags"] and dur > 0 and len(s["cues"]) * 60 / dur >= decide.POLICY["forced_flag_events"]


def side_checked(s, dur):
    """Whether the word check takes the sidecar s beside a video of dur seconds: a name that does not mark it forced,
    or dense_forced()."""
    return proof.SIDECAR_FLAGS["forced"] not in s["flags"] or dense_forced(s, dur)


def item_cues(s, dur):
    """The cues of the sidecar s in seconds, for the items of sub_verdicts(). Those of a dense forced sidecar beside a
    video of dur seconds are Forced."""
    return (Forced if dense_forced(s, dur) else list)((a / 1000, b / 1000, t) for a, b, t in s["cues"])


def mkv_sidecars(path, d, dur):
    """{name: sidecar_subs() entry} of the .srt files beside a Matroska file of dur seconds that the check takes: in the
    language of a main audio track, and taken by side_checked(). A program such as Bazarr writes its downloads there."""
    audio = sub_audio(d["tracks"], d["edits"])
    return {s["name"]: s for s in proof.sidecar_subs(path) if decide.lang_key(side_code(s)) in audio and side_checked(s, dur) and spaced(side_code(s))}


FORCED_SHARE = 0.9   # the share of the spoken lines of a full text track that a dense forced sidecar holds at least to
                     # count as full, see forced_sides(). In the 2026-12 library study two real forced sidecars held 0.75
                     # and 0.85, so the margin under 0.9 is 0.05. A full transcript can hold less. One held 0.66 and
                     # keeps its forced name.
FORCED_PAD = 2.0     # seconds each line of the track reaches past its start and end when spoken_share() looks for its words
SPEAKER = re.compile(r"(?:^|(?<=[\s-]))[A-Z][A-Z .'\d]*:")   # a speaker label of a line, as "JOHN:" or "MAN 2:"


def spoken_words(text):
    """The content words of the spoken text of a cue, see subsync.words(): with no sound tags, no speaker labels and no
    line of song lyrics."""
    lines = [subsync.NOISE.sub(" ", x) for x in re.split(r"\n|\\N", text or "")]
    return set(subsync.words(SPEAKER.sub(" ", " ".join(x for x in lines if not subsync.MUSIC.search(x)))))


def spoken_share(track, side):
    """The share of the spoken lines of track that side holds, or None when track holds none. track and side are
    [(start, end, text)] in seconds on one clock. A spoken line holds two content words or more, see spoken_words().
    side holds it when the cues of side that overlap it, widened by FORCED_PAD at each end, hold half of its words or
    more."""
    near = [(a, b, spoken_words(t)) for a, b, t in side]
    n = hit = 0
    for a, b, t in track:
        w = spoken_words(t)
        if len(w) < 2:
            continue
        n += 1
        got = set().union(*(x for c, e, x in near if e >= a - FORCED_PAD and c <= b + FORCED_PAD))   # ponytail: n x m scan, 0.24 s CPU at 1,500 cues each, bisect the starts if a track of tens of thousands counts
        hit += len(w & got) * 2 >= len(w)
    return hit / n if n else None


def forced_sides(path, j, d, results, items, sides, full=False):
    """{name: why} of the dense forced sidecars of sides that hold the full dialogue (docs/design.md, "Forced
    sidecars"). results {key: result} holds the verdicts of the word check, and changes in place. A real forced
    sidecar can pass the bound of dense_forced() when foreign speech fills much of the video. So when the file holds a
    full subtitle of its language, the sidecar must hold FORCED_SHARE of that subtitle's spoken lines or more, see
    spoken_share(). A full subtitle is a SubRip, ASS, SSA or WebVTT track in a SUB_ROLES role, or a sidecar of sides
    whose name does not mark it forced, at forced_flag_events cues a minute or more. The one with the most cues
    counts. A track's cues come from items, sub_items(), else from a read with full as in subtitle_cues(). A track in
    items counts whatever its codec, so a conversion counts the MP4 timed text it read, see convert.convert_subs().
    Without full, a text track whose cues do not read and that has no frame count may be full, so with no other full
    subtitle it counts. With full every track is read whole, so a track with no cue is empty. Each side moves by its
    own fix first. Under that share, or when the track's cues do not read, the sidecar keeps its name and times. Its
    match becomes unknown, and its fix goes. A sidecar whose words match the audio and that the share lets through is
    full. "forced" in its result holds the share and the subtitle. Only a match counts, as sub_held() turns a mismatch
    into unknown."""
    dur, codecs, out, read = decide.duration(j), sub_codecs(j), {}, {}
    moved = lambda cues, fix: [(subsync.moved(a * 1000, fix) / 1000, subsync.moved(b * 1000, fix) / 1000, x) for a, b, x in cues] if fix else list(cues)
    for n, s in sides.items():
        r = results.get(n)
        fix = ((r or {}).get("timing") or {}).get("fix")
        if not r or r["verdict"] != "match" or not dense_forced(s, dur):
            continue
        lang = decide.lang_key(side_code(s))
        tracks = [t for t in d["tracks"] if t["kind"] == "s" and (t["pos"] in items or codecs.get(t["pos"]) in config.SUB_CODECS) and t["role"] in config.SUB_ROLES
                  and decide.lang_key(t["lang"]) == lang]
        for t in tracks:
            if t["pos"] not in read:
                read[t["pos"]] = items[t["pos"]][2] if t["pos"] in items else subtitle_cues(path, j, {t["pos"]}, full).get(t["pos"]) or []
        plain = [m for m, o in sides.items() if proof.SIDECAR_FLAGS["forced"] not in o["flags"] and decide.lang_key(side_code(o)) == lang]
        read.update({m: [(a / 1000, b / 1000, x) for a, b, x in sides[m]["cues"]] for m in plain})
        count = {t["pos"]: len(read[t["pos"]]) if read[t["pos"]] and not isinstance(read[t["pos"]], Cut)
                 else max(len(read[t["pos"]]), (t["events"] or 0) * dur / 60) for t in tracks}   # the read, else the frame count
        count.update({m: len(read[m]) for m in plain})
        blind = [t["pos"] for t in tracks if not (full or read[t["pos"]]) and t["events"] is None]   # no line read and no frame count, so it may be full
        full_tracks = [p for p, c in count.items() if c * 60 / dur >= decide.POLICY["forced_flag_events"]] or blind
        if full_tracks:
            p = max(full_tracks, key=count.get)
            mine = moved([(a / 1000, b / 1000, x) for a, b, x in s["cues"]], fix)
            share = spoken_share(moved(read[p], ((results.get(p) or {}).get("timing") or {}).get("fix")), mine) if read[p] else None
            r = results[n] = dict(r, forced={"track": p, "share": None if share is None else round(share, 3)})
            if share is None or share < FORCED_SHARE:
                kind = "sidecar" if p in plain else "text track"
                but = f"the lines of {p}, a {'' if p in blind else 'full '}{kind} of its language, do not read" if share is None else \
                    f"it holds {int(share * 100)}% of the spoken lines of {p}, a full {kind} of its language, under {FORCED_SHARE:.0%}"   # 89.8% says 89%
                results[n] = dict(r, verdict="unknown", held=True,
                                  why=f'{r["why"]}, but {but}, so it may be a forced subtitle and keeps its name and times',
                                  **({"timing": dict(r["timing"], fix=None, why=f'{r["timing"]["why"]}, but it may be a forced subtitle, so the times stay')} if fix else {}))
                continue
            basis = f"it holds {int(share * 100)}% of the spoken lines of {p}"
        else:
            basis = "the file holds no full subtitle of its language"
        out[n] = f'{len(s["cues"]) * 60 / dur:.1f} cues a minute, its words match the audio, and {basis}'
    return out


def sub_items(path, j, d, sides, full=False):
    """The sub_verdicts() items of a Matroska file: the tracks of sub_targets() with their cues read by
    subtitle_cues(), with full as there, and the sidecars sides of mkv_sidecars()."""
    targets, audio = sub_targets(j, d), sub_audio(d["tracks"], d["edits"])
    cues = subtitle_cues(path, j, set(targets), full) if targets else {}
    items = {p: (lang, idx, cues.get(p) or []) for p, (lang, idx) in targets.items()}
    items.update({n: (side_code(s), audio[decide.lang_key(side_code(s))], item_cues(s, decide.duration(j))) for n, s in sides.items()})
    return items


def sub_jobs(path, j, d, sides):
    """A file of the subtitle check's hearings for lid.jobs(), written into STATE_DIR, or None when nothing would be
    heard. A language check runs them with the model it loaded, see hear(). The caller removes the file."""
    items = sub_items(path, j, d, sides) if decide.duration(j) >= config.SUB_MIN_SECONDS else {}
    if not items:
        return None
    fd, name = tempfile.mkstemp(prefix="subjobs-", suffix=".json", dir=config.CFG.state_dir)
    with os.fdopen(fd, "w") as f:
        json.dump([{"index": idx, "lang": lang, "cues": cues, "duration": decide.duration(j)} for idx, (lang, cues) in sub_groups(items).items()], f)
    return name


def sub_match(path, j, d, starts=None, sides=None, known=(), items=None, full=False, line=True, deep=False, streams=None):
    """{subtitle position or sidecar name: sub_verdicts() result} for the tracks of sub_targets(), with their cues read
    by subtitle_cues(), and the sidecars sides of mkv_sidecars(). {} when nothing qualifies or the file runs under
    SUB_MIN_SECONDS. So a file with no such track or sidecar costs nothing. known holds the item's original languages,
    and a mismatch that sub_hold() rules out is unknown, as is one whose windows speak another language, see
    sub_spoken(), and one that another audio track of its language matches, see sub_others(). items is sub_items() when the caller read them already, and
    full reads a track the Cues do not index, see full_read(). streams is the stream end of the header probe, see
    sub_verdicts()."""
    sides = sides or {}
    if not (sub_targets(j, d) or sides) or decide.duration(j) < config.SUB_MIN_SECONDS or not checks.lid_ready():
        return {}
    items = items or sub_items(path, j, d, sides, full)
    return sub_judged(path, j, items, d["tracks"], known, starts, line, deep, streams)


def ref_sidecars(path, d, dur):
    """{name: sidecar_subs() entry} of the .srt files beside a Matroska file of dur seconds that the word check leaves
    out and the reference timing of --sub-time takes: not forced, and not in mkv_sidecars(). A forced sidecar here
    gets no word check, so it never counts as full and stays as it is (docs/design.md, "Forced sidecars")."""
    words = mkv_sidecars(path, d, dur)
    return {s["name"]: s for s in proof.sidecar_subs(path) if s["name"] not in words and proof.SIDECAR_FLAGS["forced"] not in s["flags"]}


def sub_reference(path, j, d, sync, items, others, full=False, stop=None, report=True, whole=None):
    """({subtitle position or sidecar name: subsync.reference() result, with its codec, language and role},
    {reference: "fixed" or "in time"}) of the reference timing (docs/design.md, "Subtitle match"). It takes the
    subtitles the word check does not read: a text or picture track in a SUB_ROLES role that sub_targets() leaves out,
    and the sidecars others of ref_sidecars(). A reference is a track or sidecar of sync, the word check, with a match
    whose times are in time or fixed. A track whose read was cut short is none, see Cut: its fit would rest on its
    first part alone. Its cues come from items, sub_items(), and move into audio time first: by its fix, or by its
    measured offset when it has none, the timing's for an in-time match. whole {key: timing of sub_whole()} is the
    whole-file timing, which judges a track in its place: a track it judged with no stretch off after its moves is a
    reference, its cues where the moves put them.

    full reads a track the Cues do not index from the whole file, see full_read(). Once stop() is true, the time
    limit less SUB_RESERVE in an import, no track is read or fit, and each one left is "deferred" to the deep
    analysis. The deep analysis passes deep_waits(), which stops it for an import instead. With no reference nothing is
    read, and report False gives ({}, {}) then."""
    refs, basis, dur = {}, {}, decide.duration(j)
    for k, r in sync.items():
        t, e = r.get("timing") or {}, (whole or {}).get(k)
        if e is not None:
            basis[k] = None if not e["judge"]["judged"] or e["judge"]["off"] else "fixed" if e["moves"] else "in time"
        else:
            basis[k] = "fixed" if t.get("fix") else "in time" if t.get("why") == "in time" else None
        if r["verdict"] == "match" and basis[k] and k in items and not isinstance(items[k][2], Cut):
            if e is not None:   # where the whole-file timing puts each line
                sc = sorted(items[k][2], key=lambda c: c[0])
                refs[k] = [(e["moves"][n]["start"], e["moves"][n]["end"], x) if n in e["moves"] else (a, b, x) for n, (a, b, x) in enumerate(sc)]
                continue
            # The reference in audio time: moved by its fix, else by its own measured offset, which may reach MIN_SHIFT
            # while it is in time. So the target is judged, and moved, against the audio.
            f = t.get("fix") or {"rate": "1/1", "offset": (t.get("offset") or 0.0) if basis[k] == "in time" else 0.0}
            refs[k] = [(subsync.moved(a * 1000, f) / 1000, subsync.moved(b * 1000, f) / 1000, x) for a, b, x in items[k][2]]
    if not (refs or report):
        return {}, {}
    codecs, targets = sub_codecs(j), sub_targets(j, d)
    tracks = {t["pos"]: t for t in d["tracks"] if t["kind"] == "s" and t["role"] in config.SUB_ROLES and t["pos"] not in targets
              and codecs.get(t["pos"]) in config.SUB_CODECS + config.PICTURE_CODECS}
    late = lambda: bool(stop and stop())   # once true it stays true: the deadline has passed, or deep_waits() raised
    none = lambda: "no track or sidecar of the file matched the audio in its words with its times right or fixed" if not refs else \
        f"the read got no cues: {full_read(path, j)['why'] or 'the whole-file read found none'}" if full else \
        "the Cues index none of its blocks, and an import never reads the whole file"
    out, later = {}, {"verdict": "deferred", "why": "the import had no time left to read or fit it, so the deep analysis times it", "timing": None}
    for p, t in sorted(tracks.items(), key=lambda x: int(x[0][1:])):   # one track at a time, each read and each fit after the stop test
        cues = None if not refs or late() else (subtitle_cues if codecs[p] in config.SUB_CODECS else picture_cues)(path, j, {p}, full).get(p)
        r = later if refs and late() else subsync.reference(cues, refs, dur) if cues else {"verdict": "unknown", "why": none(), "timing": None}
        out[p] = dict(r, codec=codecs[p], lang=t["lang"], role=t["role"])
    for n, s in others.items():
        role = "sdh" if {proof.SIDECAR_FLAGS["hi"], proof.SIDECAR_FLAGS["sdh"]} & set(s["flags"]) else "full"
        r = later if refs and late() else subsync.reference([(a / 1000, b / 1000) for a, b, _ in s["cues"]], refs, dur)
        out[n] = dict(r, codec="srt", lang=side_code(s), role=role)
    return out, {k: basis[k] for k in refs}


LAYOUT_READ = {}   # (path, size, mtime_ns, track position) -> the cues sub_layout() read of a track, see layout_cues()


def layout_cues(path, p):
    """The cues sub_layout() read of track position p of path as it is now, or None."""
    st = os.stat(path)
    return LAYOUT_READ.get((path, st.st_size, st.st_mtime_ns, p))


def sub_layout(path, j, d, timed_by, others, stop=None, deep=False):
    """({subtitle position or sidecar name: its sub_reference() result with "layout": subsync.layout()}, the facts of
    the speech read) of the speech layout check (docs/design.md, "Incorrect subtitle identification"). It takes a text
    track in a SUB_ROLES role and a sidecar of ref_sidecars() whose language no main audio track speaks, when the
    reference timing found no fit for it. A layout mismatch alerts and keeps the verdict, so nothing moves. With
    subsync.LAYOUT_ACTION "remove" it makes the verdict a mismatch, so the track leaves the file and the sidecar moves
    aside as after the word check. The decision log holds the lift of every judged track under "layout". A fit gets its
    times from subsync.layout_fix(), so a track off by one shift gets a fix, and a track at different offsets in
    different parts gets none and alerts. A fix may keep runs of lines at the file's ends where they are, see
    subsync.shifted(). Such a fix needs a plan of every cue, so a WebVTT track gets none and alerts. A cut read gets no
    fix at all, as the fix would move the lines past the read unseen. The cues read stay in LAYOUT_READ for the plan.
    A fix stands only when the speech onsets confirm it, see subsync.layout_onsets(). The onsets also judge an offset
    that gets no fix, and an offset they disagree with only logs. The onsets are read once for the file, in the parts
    of subsync.onset_parts(), and only when some track has a fix or such an offset. With subsync.LAYOUT_FIX "alert" a fix then only alerts: "would" holds it, and "unfixed" its
    offset. The spans of speech come from one read of the whole audio track that plays, see lid.speech(). A
    track whose read was cut short is judged up to its last cue read, as a file that ends there, see Cut. With stop()
    true before a read, nothing more is read, and the deep analysis checks the file later. With deep, the deep analysis,
    the speech read stops between two of its chunks when an import job waits, and Yielded rises."""
    audio, codecs = sub_audio(d["tracks"], d["edits"]), sub_codecs(j)
    apart = lambda lang: lang not in decide.UNTAGGED and decide.lang_key(lang) not in audio   # no main audio track speaks it
    open_ = lambda k: (timed_by.get(k) or {}).get("verdict", "unknown") in ("unknown", "weak")   # no reference fits it
    tracks = {t["pos"]: t for t in d["tracks"] if t["kind"] == "s" and t["role"] in config.SUB_ROLES and codecs.get(t["pos"]) in config.SUB_CODECS
              and apart(t["lang"]) and open_(t["pos"])}
    sides = {n: s for n, s in others.items() if apart(side_code(s)) and open_(n)}
    play = decide.default_audio(d["tracks"], d["edits"])
    if not audio or not (tracks or sides) or decide.duration(j) < subsync.LAYOUT_MIN or (stop and stop()):   # no verdict could come
        return {}, {}
    idx = [t for t in d["tracks"] if t["kind"] == "a"].index(play)
    got = checks.lid_speech(path, idx, j, config.SPEECH_TIMEOUT, (None, store.path()) if deep else None)
    if got.get("yielded"):
        raise Yielded("an import waits, during the speech read")
    facts = {"audio": idx, **{k: got[k] for k in ("cached", "took", "cpu") if k in got}}
    if not isinstance(got.get("spans"), list):
        return {}, dict(facts, why=config.mask(str(got.get("why") or "no spans"))[:200])
    cues = subtitle_cues(path, j, set(tracks), full=True) if tracks else {}
    LAYOUT_READ.clear()   # the plan of a partial shift takes these cues, so the remux never reads them again
    st = os.stat(path)
    LAYOUT_READ.update({(path, st.st_size, st.st_mtime_ns, p): c for p, c in cues.items()})
    todo = {p: (cues.get(p) or [], t["lang"], codecs[p], t["role"]) for p, t in tracks.items()}
    todo.update({n: ([(a / 1000, b / 1000, x) for a, b, x in s["cues"]], side_code(s), "srt",
                      "sdh" if {proof.SIDECAR_FLAGS["hi"], proof.SIDECAR_FLAGS["sdh"]} & set(s["flags"]) else "full") for n, s in sides.items()})
    out, heard, dur = {}, None, decide.duration(j)
    for k, (cs, lang, codec, role) in todo.items():
        end = cut_end(cs)   # no speech past a cut read counts, see Cut
        spans = got["spans"] if end is None else [(a, min(b, end)) for a, b in got["spans"] if a < end]
        upto = dur if end is None else min(dur, end)
        lay = subsync.layout(cs, spans, upto)
        timing = subsync.layout_fix(cs, spans, upto, lay)
        if (timing or {}).get("fix") or (timing or {}).get("unfixed") is not None:   # the second clock, read once for the file
            if heard is None and not (stop and stop()):
                facts["onsets"] = {"cpu": 0.0, "took": 0.0}
                heard = onsets(path, j, idx, subsync.onset_parts(dur), facts["onsets"])
            if heard is not None:
                timing = subsync.layout_onsets(cs, timing, heard, subsync.onset_parts(dur), dur, lay["rate"])
            elif timing.get("fix"):
                timing = {"fix": None, "why": f'{timing["why"]}, but the run had no time left to read the speech onsets, so the times stay'}
        if (timing or {}).get("fix") and end is not None:   # a fix would move the lines past the read too, unseen
            timing = {"fix": None, "unfixed": timing["fix"]["offset"], "why": f'{timing["why"]}, but the read of its lines stopped part way, so the times stay'}
        if (timing or {}).get("keep") and codec == "S_TEXT/WEBVTT":   # a partial shift needs every cue in a new plan
            timing = {"fix": None, "unfixed": timing["fix"]["offset"], "why": f'{timing["why"]}, but a WebVTT track is never rewritten, so the times stay'}
        if (timing or {}).get("fix") and subsync.LAYOUT_FIX != "write":   # the fix it would make alerts, see LAYOUT_FIX
            timing = dict(timing, fix=None, unfixed=timing["fix"]["offset"], would=dict(timing["fix"], **({"kept": timing["kept"]} if timing.get("kept") else {})),
                          why=f'{timing["why"]}, but a fix from the speech layout only alerts for now, so the times stay')
        r = timed_by.get(k) or {"verdict": "unknown", "why": "no track or sidecar of the file matched the audio in its words", "timing": None}
        drop = lay["verdict"] == "mismatch" and subsync.LAYOUT_ACTION == "remove"
        out[k] = dict(r, codec=codec, lang=lang, role=role, layout=lay, **({"verdict": "mismatch", "why": lay["why"]} if drop else {}),
                      **({"timing": timing} if timing else {}))
    return out, facts


class Yielded(Exception):
    """The deep analysis stopped between two steps, because an import waits. Its job stays queued, and the words heard so
    far stay cached, see deep_analysis()."""


def sweep_hear(path, idx, j, lang, starts, facts, deep, what):
    """The heard windows of starts, WINDOW seconds each, on audio idx, for whole_heard().
    One lid.py process hears them with the model loaded once, two windows a Whisper run, and caches each pair. Between
    two runs it yields when an import's hearing waits for the model, and then hears the rest with its next turn. With
    deep it raises Yielded when an import job waits in the queue. It adds its cost to facts. what names the windows in
    the reason of Yielded."""
    gate, heard, left = os.path.join(config.CFG.state_dir, "lid.turn.gate"), [], list(starts)
    while left:
        got = checks.lid_run(path, idx, j, (), config.SUB_TIMEOUT * (len(left) // 2 + 1), words=(lang, left, subsync.WINDOW, None, 2),
                             yield_to=(gate, store.path() if deep else None))
        heard += got.get("windows") or []
        facts.update(cpu=round(facts["cpu"] + (got.get("cpu") or 0), 1), took=round(facts["took"] + (got.get("took") or 0), 1),
                     runs=facts["runs"] + 1, cached=facts["cached"] + bool(got.get("cached")))
        if not got.get("windows"):
            facts["failed"].append(f'audio {idx}: {config.mask(str(got.get("why") or "no words"))[:120]}')
        if not got.get("yielded") or not got.get("windows"):
            break
        if deep and runner.import_waits():
            raise Yielded(f"an import waits, after {len(heard)} of {len(starts)} {what} windows")
        left = left[len(got["windows"]):]
    return heard


WHOLE_ONSET_PART = 600.0   # seconds of one onset read of whole_heard(), well inside ONSET_TIMEOUT. The deep analysis
                           # yields to a waiting import between two such reads.


def whole_heard(path, j, idx, lang, deep=False):
    """The evidence of the whole file for the timing engine: the heard windows and the speech onsets of ffmpeg audio
    track idx of path, heard in language lang (docs/design.md, "Subtitle match"). The windows lie on
    subsync.whole_grid(). The cache may hold some of them already, see lid.windows_get(), and subsync.whole_starts()
    leaves those out, so no window is heard twice. A window off the grid, such as one of the import's word check, never
    counts. sweep_hear() hears the rest, two a Whisper run, and caches each pair. A run that stopped part way goes on
    where it stopped, and a run after a whole hearing hears nothing. lid.speech() reads the spans of speech, and
    onsets() reads the onsets in parts of WHOLE_ONSET_PART seconds. With deep, an import job that waits stops each step,
    and Yielded rises.

    Returns {"windows": [{"at", "secs", "words"}] of the grid in time order, "heard": [[lo, hi]] of the audio they
    hold, "spans": [[lo, hi]] of speech or None when the read failed, "onsets": [(time, seconds of silence before it)],
    "facts"}. facts holds the new windows, the windows from the cache in "kept", the CPU and wall seconds of the
    hearing, why it failed in "failed", and why a cached window did not read in "cache". "speech" and "onsets" hold the
    same of the two reads, with "why" and "onset_why". A failure never raises."""
    dur, cache, bad = decide.duration(j), os.path.join(config.CFG.state_dir, "lid.sqlite"), []
    grid = {(a, subsync.WINDOW) for a in subsync.whole_grid(dur)}
    try:
        from . import lid
        held = lambda: lid.windows_get(cache, path, idx, lid.tag(lid.MODEL), lang, grid, bad)
    except ImportError:
        held = list
    have = held()
    starts = subsync.whole_starts(dur, have)
    facts = {"windows": len(starts), "kept": len(have), "cpu": 0.0, "took": 0.0, "failed": [], "runs": 0, "cached": 0}
    new = sweep_hear(path, idx, j, lang, starts, facts, deep, "whole") if starts else []
    ws = {(round(w["at"], 1), float(w["secs"])): w for w in have + new + (held() if starts else [])}   # with the pairs of a run that failed part way
    ws = [ws[k] for k in sorted(ws) if k in grid]
    got = checks.lid_speech(path, idx, j, config.SPEECH_TIMEOUT, (None, store.path()) if deep else None)
    if got.get("yielded"):
        raise Yielded("an import waits, during the speech read")
    spans = got["spans"] if isinstance(got.get("spans"), list) else None
    facts["speech"] = dict({k: got[k] for k in ("cached", "took", "cpu") if k in got},
                           **({} if spans is not None else {"why": config.mask(str(got.get("why") or "no spans"))[:200]}))
    times, facts["onsets"] = [], {"cpu": 0.0, "took": 0.0}
    for k in range(math.ceil(dur / WHOLE_ONSET_PART)):
        if deep and runner.import_waits():
            raise Yielded(f"an import waits, during the onset read at {content.hms(k * WHOLE_ONSET_PART)}")
        times += onsets(path, j, idx, [(k * WHOLE_ONSET_PART, min((k + 1) * WHOLE_ONSET_PART, dur))], facts["onsets"])
    if facts["onsets"].get("onset_why"):   # each part of a bad stream gives the same reason
        facts["onsets"]["onset_why"] = list(dict.fromkeys(facts["onsets"]["onset_why"]))
    if bad:
        facts["cache"] = bad
    return {"windows": ws, "heard": subsync.merged((w["at"], w["at"] + w["secs"]) for w in ws), "spans": spans, "onsets": sorted(times), "facts": facts}


def sub_whole(path, j, items, sync, deep=False):
    """({subtitle position or sidecar name: its timing}, {audio index: the facts of its hearing}) of the whole-file
    timing of --sub-time and the deep analysis (docs/design.md, "Subtitle match"). items are the sub_items() of the
    tracks and sidecars that matched, and sync the word check. whole_heard() hears each audio track once, in the
    language the word check heard it in, and align.run() times each subtitle on it in the subtitle's own language. A
    track whose read was cut short gets no timing, see Cut. With deep, an import that waits raises Yielded.

    The timing takes the word check's place, so its fix never moves a line: the timing in sync gets "fix" None, its own
    why, and the word check's why in "word_check". A track the timing does not judge, see align.judged(), keeps what
    the word check found, its fix as "unconfirmed", and "unheard". When the hearing stopped part way, no line moves and
    nothing is judged. Nothing queues a new run, so a later --sub-time or deep analysis goes on where it stopped.

    A timing is align.run()'s result, its lines in start order, and "anchors" the count of anchored lines. "before" holds the stretches off with no move, "lag" the median seconds the
    anchored lines sit late before any move, "lines" the subtitle's lines, "heard" the audio the windows hold, and
    "stopped" why the hearing stopped part way, when it did."""
    out, facts = {}, {}
    for idx, (lang, _) in sub_groups(items).items():
        keys = [k for k, x in items.items() if x[1] == idx and not isinstance(x[2], Cut)]   # see Cut
        if not keys:
            continue
        got = whole_heard(path, j, idx, lang, deep)
        facts[idx] = got["facts"]
        for k in keys:
            cues = items[k][2]
            sc = sorted(cues, key=lambda c: c[0])   # the engine takes the lines in start order, as remux.time_plan() pairs them
            r = align.run(sc, got["windows"], got["onsets"], items[k][0])
            at = r.pop("anchors")
            if got["facts"]["failed"]:   # a hearing that stopped part way judges nothing and moves nothing
                r.update(moves={}, judge={"judged": False, "anchors": len(at), "curve": [], "off": []}, stopped=got["facts"]["failed"])
            before = [] if r.get("stopped") else align.judged(sc, at, {})["off"]
            out[k] = e = dict(r, anchors=len(at), before=before, lines=len(cues),
                              lag=round(statistics.median(sc[i][0] - t - align.LEAD for i, t in at.items()), 2) if at else None, heard=got["heard"])
            t, n = (sync.get(k) or {}).get("timing") or {}, judge.lines_moved(e)
            if e["judge"]["judged"]:
                why = "in time" if not n and not e["judge"]["off"] else \
                    f'the whole-file timing moves {n} of {len(cues)} lines' + (" as live captions, each onto its own speech" if e["live"] else "") if n else \
                    f'the whole-file timing finds {sum(x["last"] - x["first"] + 1 for x in e["judge"]["off"])} lines off and moves none'
                sync[k] = dict(sync[k], timing={"fix": None, "why": why, **({"word_check": t["why"]} if t.get("why") else {})})
            else:
                why = (f'the whole-file hearing anchored {len(at)} lines, under {subsync.TIMING["judge anchors"]}, so it judges no times'
                       + (f', as the hearing stopped: {"; ".join(e["stopped"])}' if e.get("stopped") else ""))
                sync[k] = dict(sync[k], timing={**{x: v for x, v in t.items() if x != "fix"}, "fix": None, "unheard": True, "why": why,
                                                **({"unconfirmed": t["fix"]} if t.get("fix") else {}), **({"word_check": t["why"]} if t.get("why") else {})})
    return out, facts


ONSET_TIMEOUT = 300   # seconds the onset read of one part may take at nice 19
ONSETS = {}   # (path, size, mtime_ns, audio index, lo, hi) -> the onsets of one part, so a pass that Replan runs again reads none twice


def onsets(path, j, idx, parts, facts=None):
    """The speech onsets in parts [(lo, hi)] of ffmpeg audio track idx of path, sorted, as [(onset, seconds of silence
    before it)] in seconds of the file. An onset is where ffmpeg's silencedetect at -25 dB ends a silence of 0.3 s or
    more. A part that starts in a silence counts that silence from its own start. ff.clock() fills a late start and a
    gap with silence, so an onset after either one counts. The whole-file timing takes them as a
    second clock beside Whisper's word times, see align.vote() (docs/design.md, "Subtitle match"). It counts an onset
    that ends a silence of subsync.ONSET_QUIET or more. A track with a centre channel is heard there,
    where the dialogue is, and another track as the mono mix of ff.clock(), which -ac 1 gives too. silencedetect reads
    the part at the track's own sample rate. j is the mkvmerge -J probe, which gives the channel
    count. ffprobe names the layout of a track with 3 channels or more. Each part is one ffmpeg read at nice 19 and
    idle I/O. A silence that runs to the end of a part ends no speech there. facts gets the CPU and wall seconds, and
    why a read failed in "onset_why". A failure gives no onsets of that part and never raises. The onsets of each part
    read stay in ONSETS for the file as it is, so a second pass of the job reads no part again."""
    t0, c0, out, why = time.monotonic(), resource.getrusage(resource.RUSAGE_CHILDREN), [], []
    audio = [t for t in j.get("tracks") or [] if t.get("type") == "audio"]
    try:
        st = os.stat(path)
        key = lambda lo, hi: (path, st.st_size, st.st_mtime_ns, idx, lo, hi)
        out += [o for p in parts if key(*p) in ONSETS for o in ONSETS[key(*p)]]
        parts = [p for p in parts if key(*p) not in ONSETS]
        channels = (audio[idx].get("properties") or {}).get("audio_channels") or 0
        layout = ff.run("subtitles.onsets.layout", ["ffprobe", "-v", "error", "-select_streams", f"a:{idx}", "-show_entries", "stream=channel_layout", "-of",
                                 "csv=p=0", path], capture_output=True, text=True, errors="replace", timeout=60).stdout.strip() if channels > 2 and parts else ""
        centre = bool(layout) and "FC" in re.split(r"[+() ]", ffmpeg_layouts().get(layout, layout))
        for lo, hi in parts:
            r = ff.run("subtitles.onsets", ["ionice", "-c3", "nice", "-n", "19", "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-loglevel", "level+info", "-ss", f"{lo:.3f}", "-t",
                                f"{hi - lo:.3f}", "-i", path, "-map", f"0:a:{idx}", "-vn", "-sn", "-dn", "-af",
                                ("pan=mono|c0=FC," if centre else "") + ff.clock("silencedetect=noise=-25dB:d=0.3", rate=False),
                                "-f", "null", "/dev/null"], capture_output=True, text=True, errors="replace", timeout=ONSET_TIMEOUT)
            if r.returncode:
                why.append(f"ffmpeg exited {r.returncode} at {content.hms(lo)}: {config.mask(r.stderr.strip())[-120:]}")
                continue
            got = [(lo + float(x), float(d)) for x, d in re.findall(r"silence_end: (-?[\d.]+) \| silence_duration: ([\d.]+)", r.stderr)
                   if float(x) < hi - lo - 0.05]
            while len(ONSETS) >= 64:   # the parts of the files a backfill's workers read now
                ONSETS.pop(next(iter(ONSETS)))
            ONSETS[key(lo, hi)], out = got, out + got
    except (OSError, IndexError, ValueError, subprocess.SubprocessError) as ex:
        why.append(config.mask(f"the onset read failed: {type(ex).__name__}: {ex}")[:200])
    if facts is not None:
        c1 = resource.getrusage(resource.RUSAGE_CHILDREN)
        facts.update(cpu=round(facts["cpu"] + c1.ru_utime + c1.ru_stime - c0.ru_utime - c0.ru_stime, 1), took=round(facts["took"] + time.monotonic() - t0, 1),
                     **({"onset_why": facts.get("onset_why", []) + why} if why else {}))
    return sorted(out)


LAYOUTS = {}   # ffmpeg -layouts, see ffmpeg_layouts()


def ffmpeg_layouts():
    """{layout name: its channels joined by +} of ffmpeg -layouts, as "5.1(side)": "FL+FR+FC+LFE+SL+SR". ffprobe names a
    track's layout by these names. A process keeps the first read that gives them, and a failed read gives {}."""
    if not LAYOUTS:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            text = ff.run("subtitles.ffmpeg_layouts", ["ffmpeg", "-hide_banner", "-layouts"], capture_output=True, text=True, errors="replace", timeout=30).stdout
            LAYOUTS.update(re.findall(r"(?m)^(\S+)\s+([A-Z][A-Z0-9]*(?:\+[A-Z][A-Z0-9]*)+)\s*$", text or ""))
    return LAYOUTS


def side_stats(path):
    """{name: [size, mtime_ns]} of the .srt files beside path that start with its base name."""
    folder, base = os.path.split(os.path.splitext(os.path.abspath(path))[0])
    out = {}
    with contextlib.suppress(OSError):
        for n in os.listdir(folder):
            if n.startswith(base + ".") and n.lower().endswith(".srt"):
                with contextlib.suppress(OSError):
                    st = os.stat(os.path.join(folder, n))
                    out[n] = [st.st_size, st.st_mtime_ns]
    return out


# The checks a saved subtitle result records, each with its version (docs/development.md, "When a change can fix old
# files"). Raise a check's version with every change to it. fixes says which older saved results the change of a
# version can fix: {version: the findings of those results, see sub_found(), or None for every older result}. A list
# names a result when any one of its words is among the result's findings of that check. Those results are stale. The
# next --sub-check checks such a file again, and RECHECK_ON_UPDATE queues a recheck of it. A version with no entry, as
# for a change of speed or wording, keeps every older result. tests/test_arr_media_guard.py checks each entry against
# SUB_FINDINGS and the version.
SUB_CHECKS = {
    "subtitle_match": {"version": 7, "fixes": {2: ["off", "steps"]}},   # the word check of a subtitle in an audio
                                                       # language, and its fix. Version 2 reads a roll-up caption by its new
                                                       # line, and the deep analysis of 2.7.0 fitted a drift. Both can fix or
                                                       # clear times that version 1 left off or in steps. In version 3 the
                                                       # whole-file timing takes the place of its fix in --sub-time and the
                                                       # deep analysis, and block timing 5 rechecks those results. Alone,
                                                       # at an import or --sub-check, it fixes no more than version 2, so
                                                       # version 3 adds no entry. Version 4 words each window's offset as
                                                       # late or early, and adds no entry. Version 5 checks a dense forced
                                                       # sidecar. It adds no entry, so no old file gets a recheck for it.
                                                       # Version 6 posts no window of a track whose fit is in time and no
                                                       # unsure window, and words a refused plain shift as one offset. It
                                                       # moves no line, so it adds no entry. Version 7 holds a mismatch
                                                       # when the app and TMDB name different original languages. A
                                                       # recheck cannot bring back a track taken out, so it adds no entry.
    "reference_timing": {"version": 4, "fixes": {}},   # a subtitle timed against one whose words matched. Version 2 words
                                                       # each slice's offset as late or early, and adds no entry. Version 3
                                                       # takes a full forced sidecar as a reference, and adds no entry.
                                                       # Version 4 calls off a fit whose slices all sit off on one side,
                                                       # and words its alert anew. It moves no line, so it adds no entry.
    "foreign_timing": {"version": 1, "fixes": {}},     # Foreign subtitle timing and Incorrect subtitle identification. A
                                                       # version 2 that fixes the subtitles 1 left off adds 2: ["off"].
    "garbled_repair": {"version": 6, "fixes": {2: None}},   # Version 2 repairs only UTF-8 text, takes out a garbled ASS,
                                                       # SSA or WebVTT track, and repairs or renames a garbled .srt sidecar.
                                                       # Version 1 checked no sidecar and no ASS, SSA or WebVTT track. A
                                                       # result names no codec, so each older result gets one recheck.
                                                       # Version 3 takes out a SubRip track with bytes that are not UTF-8.
                                                       # It adds no entry, because a recheck reads each checked file whole
                                                       # again. A file checked before is found when it or its sidecars
                                                       # change, a run names it, or its result is pending. Version 4 judges
                                                       # each cue and keeps right CJK text. It only drops false verdicts, and
                                                       # a recheck cannot bring back a track taken out, so it adds no entry.
                                                       # Version 5 repairs GBK text too. A track it repairs was taken out
                                                       # before, unless a run kept it, so it adds no entry either.
                                                       # Version 6 words a SubRip track taken out for bytes that are not
                                                       # UTF-8 by its broken characters. A wording change adds no entry.
    "flash": {"version": 3, "fixes": {2: ["fix"], 3: ["fix"]}},    # lines that flash by too fast to read. Version 2
                                                       # writes the new ends of a HandBrake ASS track, whose events end in a
                                                       # NUL byte. Version 1 failed there, and its result says fix. Version 3
                                                       # reads the cues from the blocks, drops empty frames and repeated Cue
                                                       # entries, and ends a cue with no duration at the next block. Version 2
                                                       # made a plan of such a track that its remux could not write, and that
                                                       # result says fix too.
    "block_timing": {"version": 6, "fixes": {3: ["fix"], 4: ["live", "off"], 5: None, 6: ["off"]}},   # the timing of
                                                       # the lines of --sub-time and the deep analysis. Version 3 writes
                                                       # the plan of a HandBrake ASS track, as flash 2, so a result with
                                                       # fix gets a recheck. Version 4 reads a straight drift as a
                                                       # drift, never as live captions. Version 5 hears the whole file
                                                       # and times every line, see sub_whole(). It can fix a file that
                                                       # any older version checked, so each older result gets one
                                                       # recheck. A result does not say whether its file has a text
                                                       # subtitle in the audio's language, so a file with none gets its
                                                       # recheck too, and no whole-file hearing runs for it. Version 6
                                                       # moves a stretch the timing judge fits as one segment that
                                                       # passes the gate, and a line cut short keeps half its move. Both
                                                       # fix lines that version 5 left off, so a result with off gets a
                                                       # recheck.
}
SUB_FINDINGS = ("mismatch", "unknown", "fix", "off", "steps", "unfixable", "cut", "live", "unread")   # the words of sub_found()
SUB_RUNS = {"import": ("subtitle_match", "reference_timing", "flash")}   # the checks each run of process() makes
SUB_RUNS["sub_check"] = SUB_RUNS["import"] + ("foreign_timing", "garbled_repair")
SUB_RUNS["sub_time"] = SUB_RUNS["deep"] = SUB_RUNS["sub_check"] + ("block_timing",)


def sub_found(rec):
    """{check of SUB_CHECKS: its findings} of the run of rec, sorted words. Each subtitle gives the words of its result:
    mismatch (it does not belong to the audio), unknown (no verdict), fix (new times or a repair, made or not), off
    (times off by one amount that stay), steps (times off by different amounts in parts of the file), unfixable
    (garbled text with no repair), cut (its read stopped part way) and live (live captions). Foreign subtitle timing
    gives unread when the read of the speech failed, so it judged nothing. A clean check gives []. Off and steps come
    from the outcome of the timing judge, see judge.outcomes(): lines still off after the moves, and off by different
    amounts in different parts, see judge.steps()."""
    outs = rec.get("subjudge") or {}
    def words(k, verdict, t):
        return {w for w, on in (("mismatch", verdict == "mismatch"), ("unknown", verdict not in ("match", "fit", "mismatch")), ("fix", t.get("fix")),
                                ("off", k in outs and judge.still_off(outs[k])), ("steps", k in outs and judge.steps(outs[k]))) if on}
    timed = (rec.get("subtime") or {}).items()
    out = {"subtitle_match": [words(k, r.get("verdict"), r.get("timing") or {}) for k, r in (rec.get("subcheck") or {}).items()],
           "reference_timing": [words(k, r.get("verdict"), r.get("timing") or {}) for k, r in timed if "layout" not in r],
           "foreign_timing": [words(k, r["layout"].get("verdict"), r.get("timing") or {}) for k, r in timed if "layout" in r]
           + ([{"unread"}] if "why" in (rec.get("speech") or {}) else []),
           "garbled_repair": [{"cut" if g.get("capped") else "fix" if g.get("repair") else "unfixable"} for g in (rec.get("garbled") or {}).values()]
           + [{"fix" if e["action"] == "repair" else "unfixable"} for e in rec.get("sidecars") or [] if e["action"] in ("repair", "rename")],
           "flash": [{"off" if f.get("report_only") else "fix"} for f in (rec.get("flash") or {}).values()],
           "block_timing": [{w for w, on in (("fix", judge.lines_moved(e)), ("live", e["live"])) if on} for e in (rec.get("whole") or {}).values()]
           + [{"off"} for o in outs.values() if judge.still_off(o) and any(x["clock"] in ("whole", "live") for x in o["off"])]}
    return {k: sorted(set().union(*v)) for k, v in out.items()}


def sub_cache(path, rec, mode, app, pending, unmade=()):
    """Save the subtitle check of the run of rec, of mode, for path as it is now, see lid.verdict_put(): the version
    and the findings of each check the run made (SUB_RUNS), the app and the sidecars. The rows are the saved results.
    A result that asks for nothing keeps a saved result of a run with more checks that still holds, see sub_cached().
    So the import check of a job a backfill queued keeps the deep analysis of a file it did not change. unmade holds
    the flag and language edits the file did not get, see sub_unmade()."""
    with contextlib.suppress(ImportError):
        from . import lid
        if not pending and any(sub_cached(path, r) for r in SUB_RUNS if set(SUB_RUNS[mode]) < set(SUB_RUNS[r])):
            return
        found = sub_found(rec)
        lid.verdict_put(os.path.join(config.CFG.state_dir, "lid.sqlite"), path,
                        {"checks": {c: {"version": SUB_CHECKS[c]["version"], "found": found[c]} for c in SUB_RUNS[mode]}, "app": app, "mode": mode,
                         "sidecars": side_stats(path), **({"unmade": list(unmade)} if unmade else {})}, pending)


def sub_unmade(path):
    """The edits that the saved result of path as it is now asks for, see sub_cache(): those a run planned and the file
    did not get. A result with them asks for an action, see process.after_edit(). It never raises."""
    try:
        from . import lid
    except ImportError:
        return []
    got = lid.verdict_get(os.path.join(config.CFG.state_dir, "lid.sqlite"), path)
    return (got[0].get("unmade") or []) if got and isinstance(got[0], dict) else []


def sub_fixed(result):
    """The checks of the saved result whose newer version can fix it, see SUB_CHECKS. Only the checks of the run that
    saved it count, see SUB_RUNS. A check that run makes now and the result lacks, as one added later, counts as
    version 0 with no findings, so only a fixes entry of None makes it stale. A result saved before 2.5.0 names no run,
    so it has none."""
    r = result if isinstance(result, dict) else {}
    have = r.get("checks") if isinstance(r.get("checks"), dict) else {}

    def stale(c):
        e = have.get(c) or {}
        return any(e.get("version", 0) < v <= SUB_CHECKS[c]["version"] and (found is None or set(found) & set(e.get("found") or []))
                   for v, found in SUB_CHECKS[c]["fixes"].items())
    return [c for c in SUB_RUNS.get(r.get("mode"), ()) if stale(c)]


def sub_cached(path, run="sub_check"):
    """The subtitle check of path as it is now is saved and asks for nothing more, so a backfill with --sub-check
    skips the file. A dry run's result that asks for an action does not count, so an apply after it still acts. A
    sidecar that came, went or changed since counts as a change, so a new download from a program such as Bazarr is checked.
    The result must come from a run that makes every check of run, --sub-check or the deep analysis, with none of them
    stale, see sub_fixed(). So for --sub-check a result of an import, or of 2.4.0 and older, does not count, and the
    file is checked once more. For the deep analysis only a result of --sub-time or of a deep analysis counts."""
    try:
        from . import lid
    except ImportError:
        return False
    got = lid.verdict_get(os.path.join(config.CFG.state_dir, "lid.sqlite"), path)
    r = got[0] if got and not got[1] and isinstance(got[0], dict) else {}
    return set(SUB_RUNS[run]) <= set(SUB_RUNS.get(r.get("mode"), ())) and not sub_fixed(r) and r.get("sidecars") == side_stats(path)


def sub_stale():
    """{app: {path: the run of its saved result}} of the files whose saved result a newer check can fix, see
    sub_fixed(). Only a result of the file as it is now counts, and only one an instance of this setup made. A recheck
    repeats the checks of that run, and none deeper, see process.Ctx. It never raises."""
    try:
        from . import lid
    except ImportError:
        return {}
    out = {}
    for path, size, mtime_ns, r in lid.verdicts(os.path.join(config.CFG.state_dir, "lid.sqlite")):
        if r.get("app") in config.CFG.apps and r.get("mode") in SUB_RUNS and sub_fixed(r):
            with contextlib.suppress(OSError):
                st = os.stat(path)
                if (st.st_size, st.st_mtime_ns) == (size, mtime_ns):
                    out.setdefault(r["app"], {})[path] = r["mode"]
    return out


def raw_srt(raw):
    """(BOM, codec, text) of the bytes raw of a SubRip sidecar, so a rewrite of its time lines keeps every other byte
    as it was. A file with a UTF-16 BOM decodes as UTF-16 in its byte order. Every other file decodes as latin-1, which
    reads each byte as one character and writes it back the same. The time lines are ASCII, so the charset of the text
    never matters, and a charset the detection reads wrong keeps its text. A sidecar whose charset is unknown never
    gets here, see proof.sidecar_subs(). Raises OSError when UTF-16 text does not decode."""
    for bom, code in ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"), (b"\xef\xbb\xbf", "latin-1"), (b"", "latin-1")):
        if raw.startswith(bom):
            try:
                return bom, code, raw[len(bom):].decode(code, "surrogatepass")
            except UnicodeDecodeError as ex:
                raise OSError(f"its text does not decode as {code}: {ex.reason}") from None


def sidecar_fix(sides, sync, apply, app, source, ends=None, timed=None, video=None, taken=(), unforce=None):
    """Act on the sidecars beside a Matroska file (docs/design.md, "Subtitle match"). A sidecar that does not match the
    audio gets a name no player reads beside the Matroska file video, <base>.<lang>.mismatch.srt.txt, see side_plan()
    and side_rename(). to names it, past the paths in taken, the names a dry run planned for tracks, and past the names
    of the sidecars before it. With every name taken, it moves into originals_root() as a kept original. The rename
    runs only where the move would, so with KEEP_ORIGINALS_DAYS 0 the sidecar stays. A sidecar whose times need a fix,
    or whose cues flash, with ends {name: flash_plan()}, is written again with new times, and its original is kept the
    same way. A sidecar whose
    lines move, with timed {name: time_plan()} of its cues in file order, is written with the times of its plan, which
    holds its fix and its flash ends. A move and a rewrite need a place to keep the original, so with
    KEEP_ORIGINALS_DAYS 0 the sidecar stays as it is. A rewrite changes only the time lines and keeps every other byte,
    see raw_srt(). A sidecar with a timing line that a player shows as a cue of its own and AMG reads as text, see
    proof.glued_cue(), gets no rewrite, in a dry run too. The rewrite would keep the old time of that cue. Each move and
    rewrite gets a log line. Returns one entry per sidecar with an action: {name, action: "move", "retime", "lengthen"
    or "repair", why, result: "moved", "retimed", "repaired", "left" or "dry run", kept or left}. A rewrite whose new
    times do not fit the text adds error, the error of remux.set_ends(), and left says so in plain words for the alert.
    A garbled sidecar, one that holds "garbled", gets the action repair when its verdict holds a repair, see
    side_repair(), else rename, see broken_side(). A repair takes the place of every other change but a move, as for a
    track, see process.subtitle_checks(). Its original is kept as for a rewrite. A repair that fails its proof renames
    the sidecar instead. A full forced sidecar, unforce {name: why} of forced_sides(), loses the forced tag of its name
    after every other change, see side_unforce(). Its entry holds "unforce", and its action is unforce when it has no
    other."""
    out, ends, timed, taken, unforce = [], ends or {}, timed or {}, list(taken), unforce or {}
    for n, s in sorted(sides.items()):
        r, plan, times = sync.get(n) or {}, ends.get(n), timed.get(n)
        fix, move = (r.get("timing") or {}).get("fix"), r.get("verdict") == "mismatch"   # the word check holds its own mismatch of garbled text
        g = None if move else s.get("garbled")
        if g and not g["repair"]:
            out.append(broken_side(s, apply, app, source))
            continue
        if not g and not move and not fix and not plan and not times and n not in unforce:
            continue
        e = {"name": n, "action": "repair" if g else "move" if move else "retime" if fix or times else "lengthen" if plan else "unforce",
             "why": g["why"] if g else r["why"] if move else "; ".join(x for x in (fix and r["timing"]["why"], plan and flash_why(plan),
                                                                                times and remux.blocks_moved(times, fix)) if x) or unforce[n],
             **({"garbled": {k: g[k] for k in ("codepage", "lang", "read", "cut", "cues")}} if g else {}), **({"later": True} if g and g.get("later") else {})}
        out.append(e)
        if (b := move and side_plan(s, video, taken)):   # its new name, else the move
            e["to"] = os.path.basename(b["sidecar"])
            taken.append(b["sidecar"])   # so the next sidecar of a dry run takes the next number, as in an apply
        if e["action"] == "unforce":   # the rename below is its only change
            continue
        if not g and not move and s["glued"] is not None:   # a rewrite keeps the time of the cue a player shows there
            e.update(result="left", left=f"AMG reads the subtitle at line {s['glued'] + 1} as part of the one before, so it would keep its old time")
            continue
        if not apply and config.CFG.keep_days:   # the keep check of the apply, so a dry run names the same block
            try:
                if why := vault.keepable(s["path"], os.stat(s["path"])):
                    raise OSError(why)
            except OSError as ex:
                e.update(result="left", **left_of(ex))
                continue
        if not apply or not sub_fixes(source):
            e.update(result="dry run") if not apply else e.update(result="left", left="SUBTITLES is set to check")
            continue
        tmp = remux.repack_tmp(s["path"])
        try:
            st = os.stat(s["path"])
            if why := vault.keep_why(s["path"], st):
                raise OSError(why)
            if move:
                moved = side_move(s, b, e, "kept")
                e.update(moved, result="renamed" if b else "moved", **({"reused": b["reused"]} if b else {}))
                logs.log(dict(app=app, source=source, path=s["path"], result=f"sidecar {e['result']}", **moved, why=e["why"]))
                continue
            if g:
                try:
                    data = side_repair(s)
                except RuntimeError as ex:   # the repair fails its proof, so the sidecar's bytes go beside the video as they are
                    b = dict(s["broken"])
                    if taken := remux.broken_plan(b["video"], {n: b}):
                        b["taken"] = taken
                    out[-1] = broken_side(dict(s, garbled=dict(g, repair=False, why=f'{g["why"]}, but {ex}'), broken=b), apply, app, source)
                    continue
            else:   # a new file over the name, so the kept hard link holds the old text
                with open(s["path"], "rb") as f:
                    bom, code, text = raw_srt(f.read())
                try:
                    text = remux.set_ends(text, False, times or plan) if times or plan else text
                except RuntimeError as ex:   # the alert says it plainly, and the decision log keeps the error
                    e["error"] = config.mask(str(ex))[:300]
                    raise OSError(str(ex) if decide.stop_line(str(ex)) else f"its new {'times' if times else 'ends'} do not fit its text") from None
                text = remux.srt_moved(text, fix) if fix and not times else text
                data = bom + text.encode(code, "surrogatepass")
            remux.new_tmp(tmp, st)
            with open(tmp, "wb") as f:
                f.write(data)
            remux.own_like(tmp, st)
            e["kept"], proven = vault.keep_original(s["path"], e), runner.file_key(os.stat(tmp))
            os.replace(tmp, s["path"])
            vault.kept_write(s["path"], e["kept"], proven)
            e["result"] = "repaired" if g else "retimed"
            logs.log(dict(app=app, source=source, path=s["path"], result=f"sidecar {e['result']}", kept=e["kept"], why=e["why"]))
        except OSError as ex:
            e.update(result="left", **left_of(ex))
        finally:
            remux.drop_tmp(tmp)
    # The names the run frees, so a full forced sidecar may take one, in a dry run as in an apply
    gone = {os.path.join(os.path.dirname(video or ""), e["name"]) for e in out if e["action"] in ("move", "rename") and e.get("result") in ("moved", "renamed", "dry run")}
    for e in out:
        if e["name"] in unforce and sides[e["name"]]["path"] not in gone:   # a garbled sidecar whose repair failed has its broken name
            e["unforce"] = side_unforce(sides[e["name"]], video, taken, gone, apply, app, source, unforce[e["name"]])
            if e["action"] == "unforce":
                e.update({k: v for k, v in e["unforce"].items() if k in ("result", "left", "error")})
    if kept := next((e["kept"] for e in out if e.get("kept")), None):   # the first entry may be a rename or one left
        vault.prune_originals(vault.originals_root(kept))
    return out


def plain_name(name, video):
    """The sidecar name of the video with no forced tag, the other tags in their order: Film.en.forced.srt and
    Film.forced.en.srt both give Film.en.srt."""
    base = os.path.splitext(os.path.basename(video))[0]
    return base + "".join(f".{x}" for x in name[len(base) + 1:-4].split(".") if x and x.lower() != "forced") + name[-4:]


def side_unforce(s, video, taken, gone, apply, app, source, why):
    """Rename the full forced sidecar s of forced_sides() to plain_name(), so no player shows it by itself. The bytes
    stay, see side_rename(), so it needs no kept original. A file of other bytes there, or a path in taken, the names
    the run planned, holds the name. A path in gone, a sidecar the run moves away, frees it. With the name held, the
    sidecar gets the name no player reads that remux.broken_plan() gives with FORCED_END and the tags of the plain name,
    as Film.en.forced.srt.txt.
    It never removes a sidecar that holds other bytes. Returns {"to": the new name, "taken": the plain name when it was
    held, "result": "renamed", "dry run" or "left", "left": why it stayed, "reused": the new name held the bytes}."""
    name = plain_name(s["name"], video)
    plain = os.path.join(os.path.dirname(video), name)
    try:
        with open(s["path"], "rb") as f:
            data = f.read()
    except OSError as ex:
        return {"result": "left", **left_of(ex)}
    b, out = {"sidecar": plain, "data": data, "video": video}, {}
    if plain in taken or (plain not in gone and os.path.lexists(plain) and not remux.holds(plain, data)):
        tags = name[len(os.path.splitext(os.path.basename(video))[0]) + 1:-4] or "und"   # the language and the other tags, as en or en.sdh
        b, out["taken"] = {"lang": tags, "data": data, "numbers": range(1, 100), "video": video, "end": remux.FORCED_END}, name
        if left := remux.broken_plan(video, {s["name"]: b}, taken):
            return dict(out, result="left", left=left)
    out["to"] = os.path.basename(b["sidecar"])
    taken.append(b["sidecar"])
    if not apply or not sub_fixes(source):
        return dict(out, result="dry run") if not apply else dict(out, result="left", left="SUBTITLES is set to check")
    try:
        side_rename(s, b)
    except (OSError, RuntimeError) as ex:
        return dict(out, result="left", **left_of(ex))
    logs.log(dict(app=app, source=source, path=s["path"], result="sidecar renamed", to=out["to"], why=why))
    return dict(out, result="renamed", reused=b["reused"])


def side_repair(s):
    """The bytes of the garbled sidecar s of garbled_sidecars() with the text of each cue read back, see
    remux.repair_text(). No cue may stay cut. A BOM and the line ending of each line stay. The new text must hold each
    cue of the old one at its times with the text of its repair, as prove() holds a repaired track. Raises OSError
    when the sidecar changed since the check, and RuntimeError when the repair fails its proof."""
    with open(s["path"], "rb") as f:
        raw = f.read()
    if raw != s["broken"]["data"]:
        raise OSError("it changed since the check")
    bom = raw[:3] if raw.startswith(b"\xef\xbb\xbf") else b""
    text = raw[len(bom):].decode("utf-8")
    new_text, new_cues = remux.repair_text({"codepage": s["garbled"]["codepage"], "lang": s["garbled"]["tag"]}, 0)
    new = new_text(text)   # srt_rewrite() keeps the line end of each line
    if proof.srt_blocks(new, "\n") != [list(c) for c in new_cues(proof.srt_blocks(text, "\n"))]:
        raise RuntimeError("the new file does not hold each cue at its times with its repaired text")
    return bom + new.encode()


def broken_side(s, apply, app, source):
    """Move the bytes of the garbled sidecar s of garbled_sidecars() to the name its plan gives, see side_rename(). It
    needs no kept original. A dry run and SUBTITLES check only name the new file. Returns the entry of sidecar_fix(),
    with action rename, the new name in to, and reused when a file held the bytes already. A failure gives its reason
    in left, see left_of()."""
    g, b = s["garbled"], s["broken"]
    e = {"name": s["name"], "action": "rename", "why": g["why"], "garbled": {k: g[k] for k in ("codepage", "lang", "read", "cut", "cues")},
         **({"to": os.path.basename(b["sidecar"])} if b.get("sidecar") else {})}
    if not b.get("sidecar"):
        return dict(e, result="left", left=b["taken"])
    if not apply or not sub_fixes(source):
        return dict(e, result="dry run") if not apply else dict(e, result="left", left="SUBTITLES is set to check")
    try:
        side_rename(s, b)
    except (OSError, RuntimeError) as ex:
        return dict(e, to=os.path.basename(b["sidecar"]), result="left", **left_of(ex))
    logs.log(dict(app=app, source=source, path=s["path"], result="sidecar renamed", to=os.path.basename(b["sidecar"]), why=e["why"]))
    return dict(e, to=os.path.basename(b["sidecar"]), result="renamed", reused=b["reused"])


def side_plan(s, video, taken=()):
    """The plan of remux.broken_plan() for the bytes of the sidecar s beside the Matroska file video, a sidecar that does
    not match the audio: <base>.<lang>.mismatch.srt.txt, numbered as a garbled sidecar's name, see side_rename(). lang
    is the language part of its name. None when every name holds a file of other bytes, and with KEEP_ORIGINALS_DAYS 0,
    where the sidecar stays, as a track's names are planned, see process.subtitle_checks(). A sidecar that does not
    read now, as one gone since the check, gets None too, so the move path says why it stayed. taken are the paths
    other plans of the run hold, see remux.broken_plan()."""
    if not config.CFG.keep_days:
        return None
    try:
        with open(s["path"], "rb") as f:
            data = f.read()
    except OSError:
        return None
    b = {"lang": s["named"] or "und", "data": data, "numbers": range(1, 100), "video": video, "end": remux.MISMATCH_END}
    return None if remux.broken_plan(video, {s["name"]: b}, taken) else b


def side_move(s, b, record, key):
    """Rename the sidecar s, which does not match the audio, to the name of its plan b, see side_plan(), so no player
    reads it. With b None it moves into originals_root() as a kept original, with record as its record. record[key]
    names the kept path before the sidecar's name goes, so a remove that fails still leaves the path in the record.
    Returns {"to": the new name} or {key: the kept path}. Raises OSError when it cannot, and the sidecar stays."""
    if not b:
        record[key] = vault.keep_original(s["path"], record)
        os.remove(s["path"])
        return {key: record[key]}
    try:
        side_rename(s, b)
    except RuntimeError as ex:   # a copy that does not read back, see remux.keep_broken()
        raise OSError(str(ex)) from None
    return {"to": os.path.basename(b["sidecar"])}


def side_rename(s, b):
    """Move the bytes of the sidecar s to the name of its plan b of remux.broken_plan(), so no player reads them. A hard
    link gives the new name the sidecar's own file, and the link must hold the bytes of b. On a share that refuses a hard
    link, remux.keep_broken() writes a copy, owned like the sidecar, and reads it back. The sidecar's name goes only
    while it names that file, unchanged since the plan, so a sidecar Bazarr writes meanwhile stays. So the bytes never
    change, and no file is written over. b["reused"] says a file held the bytes already. Raises OSError or RuntimeError
    when the rename cannot run, and the sidecar stays. A sidecar that changed since the plan stays, and the new name
    goes."""
    with open(s["path"], "rb") as f:
        st = os.fstat(f.fileno())
        if f.read() != b["data"]:
            raise OSError("it changed since the check")
    if os.path.lexists(b["sidecar"]) and not remux.holds(b["sidecar"], b["data"]):
        if "lang" not in b:   # the name without the forced tag, see side_unforce(), has no next one
            raise OSError(f"the name {os.path.basename(b['sidecar'])} is taken")
        if why := remux.broken_plan(b["video"], {s["name"]: b}):
            raise OSError(why)   # a track of this run took the name, so the plan takes the next one
    key = runner.file_key(st)
    b.update(reused=remux.holds(b["sidecar"], b["data"]), written=False)
    try:
        if not b["reused"]:
            try:
                os.link(s["path"], b["sidecar"])   # never writes over a file
            except FileExistsError:
                raise
            except OSError:   # a share with no hard links
                remux.keep_broken(b, st)
            else:
                b["written"], key = True, runner.file_key(os.stat(b["sidecar"]))
                if not remux.holds(b["sidecar"], b["data"]):
                    raise OSError("it changed since the check")
        # ponytail: a write between this stat and the unlink still goes. POSIX has no unlink of one inode only.
        if runner.file_key(os.stat(s["path"])) != key:
            raise OSError("it changed since the check")
        os.remove(s["path"])
    except BaseException:
        remux.drop_broken([b])
        raise


def left_of(ex):
    """{"left": why a sidecar change failed, in plain words for the alert}. An OSError that names its reason in this
    code's words has no errno, and its words stay. A stop of mkvmerge reads "mkvmerge stops reading them at line N",
    see decide.stop_line(). Every other error leaves "the new file couldn't be written". "error" keeps the error of
    both for the decision log."""
    if type(ex) is OSError and ex.errno is None and (n := decide.stop_line(str(ex))):
        return {"left": f"mkvmerge stops reading them at line {n}", "error": config.mask(str(ex))[:300]}
    if type(ex) is OSError and ex.errno is None:
        return {"left": config.mask(str(ex))[:200]}
    return {"left": "the new file couldn't be written", "error": config.mask(f"{type(ex).__name__}: {ex}")[:300]}


def flash_why(plan):
    """Why a flash_plan() lengthens the ends: the median cue and how many cues get a new end."""
    return (f"its median cue shows {statistics.median(o - s for s, _, o, _ in plan):.2f} s, so {sum(n != o for _, _, o, n in plan)} of "
            f"{len(plan)} cues get new ends")


def dialogue(text, codec):
    """The text of a cue of the text format codec as garbled_tracks() judges it: with no ASS override blocks, no drawing
    commands after a {\\p1} block, no WebVTT or HTML tags, and a space for each ASS line break. The other characters
    stay, as the no-break space of garbled "à", "Ã\\xa0". SubRip text stays as it is."""
    return text if codec == "S_TEXT/UTF8" else DIALOGUE_NOISE.sub(" ", ASS_DRAWING.sub("", text))


ASS_DRAWING = re.compile(r"\{[^}]*\\p[1-9][^}]*\}[^{]*")   # an ASS block that starts drawing mode, and the drawing commands after it
DIALOGUE_NOISE = re.compile(r"\{[^}]*\}|<[^>]*>|\\[hNn]")   # override blocks, tags and line breaks


def garbled_tracks(path, j, sides, full=False):
    """{subtitle position: decide.garbled() verdict} of the SubRip, ASS, SSA and WebVTT tracks of the Matroska file path
    whose text is garbled (docs/design.md, "Garbled subtitle repair"). The verdict judges the text of each cue, see
    dialogue(). Only a SubRip track is repaired. A repair reads the track back, see remux.repaired(). A
    sidecar of sides, the sidecar_subs() entries, may fill the cues the old muxer cut. It must be in the track's
    language, name and text alike. It must hold the track's cues at their times. Every other cue must equal the
    read-back. The verdict then names it in "sidecar", counts the cues it fills in "filled" and holds its cues in
    "side". "tag" is the track's language tag. The repair stops when more than decide.REPAIR_CUT of the cues stay cut,
    or when the new text fails decide.repair_fault(). With full, a track the Cues do not index comes from full_read(). A
    track the read cannot take gets no verdict. A track whose read was cut short, see Cut, is never repaired, and its
    verdict holds "capped", because the cues past the cut were never judged.

    A SubRip track with a byte that is not UTF-8 is broken whatever its text reads as, and it is never repaired. Every
    remux, a copy too, writes U+FFFD for such a byte, see remux.srt_track(). Its verdict holds "encoding", and with
    decide.garbled() giving none, codepage, lang and read are None and cut is 0."""
    tags = {f"s{n}": decide.track_tag(t.get("properties") or {})
            for n, t in enumerate((t for t in j.get("tracks") or [] if t.get("type") == "subtitles"), 1)}
    codecs = sub_codecs(j)
    want = {p for p, c in codecs.items() if c in config.SUB_CODECS}
    out, bad = {}, set()
    for p, cues in sorted(subtitle_cues(path, j, want, full, bad).items(), key=lambda x: int(x[0][1:])) if want else ():
        texts = [dialogue(t, codecs[p]) for _, _, t in cues]
        g = decide.garbled(texts, tags[p])
        if p in bad:
            why = f"{sum(chr(0xfffd) in t for t in texts)} of {len(texts)} cues hold bytes that are not UTF-8, which every remux writes as U+FFFD"
            g = dict(g or {"codepage": None, "lang": None, "read": None, "cut": 0, "cues": len(texts)}, repair=False, encoding=True,
                     why=f'{g["why"]}, but {why}' if g else why)
        if not g:
            continue
        if g["repair"] and codecs[p] != "S_TEXT/UTF8":   # the proof checks the new text of a SubRip track only
            g = dict(g, repair=False, why=f'{g["why"]}, but only a SubRip track is repaired')
        if isinstance(cues, Cut):
            g = dict(g, capped=True, **({"repair": False, "why": f'{g["why"]}, but only its first {len(cues)} cues were read'} if g["repair"] else {}))
        if g["repair"]:
            got, side = remux.repaired(texts, g["codepage"]), None
            for s in sides:
                if not decide.lang_key(side_code(s)) == decide.lang_key(tags[p]) == decide.lang_key(s["read"][0]):
                    continue
                blocks = remux.side_blocks(s)
                if len(blocks) != len(cues) or any(max(abs(a * 1000 - proof.us(c[0])), abs(b * 1000 - proof.us(c[1]))) > proof.us(proof.TIME_SLACK)
                                                   for (a, b, _), c in zip(blocks, cues)):   # whole microseconds, see proof.us()
                    continue
                fit = remux.repaired(texts, g["codepage"], [t for _, _, t in blocks])
                if fit and fit[1]:   # it fills a cut cue
                    got, side = fit, (s, blocks)
                    break
            new, filled, left = got
            why = (f"{left} of {len(cues)} cues were cut short" if left > decide.REPAIR_CUT * len(cues) else None) or decide.repair_fault(new, tags[p], g["codepage"])
            if why:
                g = dict(g, repair=False, why=f'{g["why"]}, but {why}')
            elif side:
                g = dict(g, sidecar=side[0]["name"], filled=len(filled), side=[list(b) for b in side[1]])
        out[p] = dict(g, tag=tags[p])
    return out


def garbled_sidecars(path):
    """{name: the sidecar_subs() entry} of the UTF-8 sidecars beside the video path whose text is garbled (docs/design.md,
    "Garbled subtitle repair"). Each entry holds its decide.garbled() verdict in "garbled", with its tag in "tag", and
    its bytes and the language part of its name in "broken". The verdict judges the text of each cue as the file holds
    it, as for a SubRip track. Its tag is its name's language. An untagged sidecar takes the language its UTF-8
    read-back reads as, else und. A verdict with a repair must pass the proof of a track's repair, see
    remux.repair_text(), with no cue cut. Else it says why and holds no repair. sidecar_fix() repairs the
    sidecar, see side_repair(), or renames it, see broken_side(). One to rename gets the name of remux.broken_plan() in
    "broken". A sidecar in another charset is not checked."""
    out = {}
    for s in proof.sidecar_subs(path):
        tag = side_code(s) if s["named"] else "und"
        if s["charset"] != "UTF-8":
            continue
        with open(s["path"], "rb") as f:
            data = f.read()
        blocks = proof.srt_blocks(data.decode("utf-8-sig"), "\n")   # as written: srt_cues() folds the no-break space of a garbled "à", "Ã\xa0"
        g = decide.garbled([t for _, _, t in blocks], tag)
        if g and tag in decide.UNTAGGED and g["codepage"] == "utf-8" and g["lang"]:   # an untagged sidecar takes the language of its read-back
            tag = g["lang"]
            g = decide.garbled([t for _, _, t in blocks], tag)
        if g:
            if g["repair"]:
                try:
                    remux.repair_text({"codepage": g["codepage"], "lang": tag}, 0)[1](blocks)
                except RuntimeError as ex:
                    g = dict(g, repair=False, why=f'{g["why"]}, but {ex}')
            out[s["name"]] = dict(s, garbled=dict(g, tag=tag), broken={"lang": s["named"] or "und", "data": data, "numbers": range(1, 100), "video": path})
    renames = {n: s["broken"] for n, s in out.items() if not s["garbled"]["repair"]}
    if renames and (taken := remux.broken_plan(path, renames)):
        for b in renames.values():
            b.setdefault("taken", taken)
    return out


def sub_findings(rec, sync, unmatched, starts=None, cut=()):
    """The findings of the subtitle match check, each a list of sentence codes and facts, see report.SUB_LINES: one
    submatch finding for the tracks and sidecars that do not match the audio, the full forced sidecars, see
    side_unforce(), and the tracks whose text is garbled, and
    one subtiming finding for the tracks whose times are off and stay. unmatched holds the tracks, by their place
    before any remux, that stayed in the file and lost their flags instead. A line of a subtitle that the speech layout
    check found off, or whose times it could not fix, says layout. Such a subtitle whose verdict stays, see
    subsync.LAYOUT_ACTION, gets a layout line, unless a remux that ran took it out as unreadable. A dry run also records what --apply would do with the file, see
    remux_block().

    The timing judge gives each subtitle of sync its outcome first, after the moves and the write, in rec["subjudge"],
    see judge.outcomes(). starts are {subtitle: its sorted cue starts}, which count the lines of a stretch still off.
    The timing sentences come from those outcomes alone, see judge.alert_lines(). cut holds the tracks of unmatched
    whose default or forced flag the run turns off. A line of another track of unmatched says nothing of its flags."""
    rp, rm, wrong, late = rec.get("repack") or {}, rec.get("subremux") or {}, [], []
    plan = {} if rec.get("apply", True) else remux_block(rec)
    flags_off, by = sub_fixes(rec.get("source")), "hook" if rec.get("source") in SUB_SOURCES else "run"
    if outs := judge.outcomes(rec, sync, starts or {}, flags_off):
        rec["subjudge"] = outs
    laid = lambda k: {"layout": True} if ((sync.get(k) or {}).get("layout") or {}).get("verdict") == "mismatch" else {}   # see sub_layout()
    saved = lambda p: {"saved": n} if (n := (rm.get("saved") or {}).get(p)) else {}   # the file of its text beside the video
    for p in rm.get("removed") or []:
        wrong.append({"code": "removed", "track": p, "why": sync[p]["why"], "by": by, "kept": rm.get("kept"), **laid(p), **saved(p)})
    for p in unmatched:
        gone = p in (rm.get("remove") or []) and not rm.get("removed")   # the remux was to remove it
        wrong.append({"code": "stays", "track": p, "why": sync[p]["why"], "gone": gone, "result": rm["result"] if gone else None,
                      # SUBTITLES check keeps every track, the text gate keeps it at any KEEP_ORIGINALS_DAYS, and only then does 0
                      "kept_back": rm.get("kept_back") if rm.get("kept_back") == "check" else (rm.get("kept_for") or {}).get(p) or rm.get("kept_back"),
                      "flags_off": flags_off and p in cut, **({"no_flags": True} if flags_off and p not in cut else {}), **plan, **laid(p),
                      **(saved(p) if gone else {})})
    for e in rec.get("sidecars") or []:
        if e["action"] in ("rename", "repair"):   # a renamed one goes to the unreadable finding below, and a repaired one to repaired
            wrong += [{"code": "repaired", "tracks": [e["name"]], "kept": e["kept"]}] if e["result"] == "repaired" else [] if e["result"] == "renamed" \
                else [{"code": "garbled_sidecar", "name": e["name"], "to": e.get("to"), "left": e.get("left"), **({"repair": True} if e["action"] == "repair" else {})}]
        elif e["action"] == "move":
            wrong.append({"code": "sidecar", "name": e["name"], "why": e["why"], "kept": e.get("kept"), "left": e.get("left"), **laid(e["name"]),
                          **({"to": e["to"], "renamed": e["result"] == "renamed"} if e.get("to") else {})})
        elif e["result"] == "left" and e["action"] != "unforce":
            late.append({"code": "sidecar_left", "name": e["name"], "why": e["why"], "left": e["left"], "action": e["action"]})
        if u := e.get("unforce"):   # a full forced sidecar, see side_unforce()
            wrong.append({"code": "unforced", "name": e["name"], "renamed": u["result"] == "renamed", **{k: u[k] for k in ("to", "taken", "left") if u.get(k)}})
    # A track a remux that ran took out as unreadable has its own notice, so no line says it was left, see
    # subsync.LAYOUT_ACTION. After a dry run or a remux that did not run, the track is still in the file.
    wrong += [{"code": "layout", "track": k} for k, r in sorted(sync.items())
              if laid(k) and r["verdict"] != "mismatch" and not (rm.get("done") and k in (rm.get("stripped") or {}))]
    # The tracks whose text is garbled, by their place before any remux. A track that cannot be repaired is taken out
    # with its bytes kept beside the video, or stays when a setting keeps it or its read was cut, see subtitle_checks().
    # The tracks taken out and the garbled sidecars renamed go to one unreadable finding, as a conversion's do. The
    # repairs of the run go into it too, below. A track taken out for bytes that are not UTF-8 holds "encoding", so the
    # finding names its broken characters.
    garbled, mine, out = rec.get("garbled") or {}, rm.get("recoded") or [], rm.get("stripped") or {}
    wrong += [{"code": "repaired", "tracks": mine, "kept": rm.get("kept")}] if mine and rm.get("done") else []
    facts = {x["i"]: x for x in rm.get("tracks_before") or []}
    gone = {p: dict(facts.get(p) or {"lang": garbled[p]["tag"]}, sidecar=n, **({"encoding": True} if (garbled.get(p) or {}).get("encoding") else {}))
            for p, n in out.items()} if rm.get("done") else {}
    gone.update({e["name"]: {"sidecar": e["to"]} for e in rec.get("sidecars") or [] if e["action"] == "rename" and e["result"] == "renamed"})
    unreadable = [report.unreadable_finding(gone, rm.get("kept") if out and rm.get("done") else None, mark="unreadable_subtitles")] if gone else []
    rest = sorted(p for p, g in garbled.items() if not g["repair"] and p not in out)
    kept_back = "check" if not flags_off else "keep_days" if not config.CFG.keep_days else None
    for ps, repair, more in ((mine, True, {"result": rm.get("result"), **plan}),
                             (sorted(p for p, g in garbled.items() if g["repair"] and p not in mine and p not in (rm.get("remove") or [])), True, {}),
                             (sorted(out), False, {"result": rm.get("result"), "names": [out[p] for p in sorted(out)], **plan}),
                             ([p for p in rest if not garbled[p].get("capped") and not garbled[p].get("held")], False, {"kept_back": kept_back} if kept_back else {}),
                             ([p for p in rest if garbled[p].get("held")], False, {"kept_back": "names"}),
                             ([p for p in rest if garbled[p].get("capped")], False, {})):
        if ps and not ("result" in more and rm.get("done")):   # one sentence for the tracks that share their outcome
            wrong.append({"code": "garbled", "tracks": sorted(ps, key=lambda p: int(p[1:])), "repair": repair, "flags_off": flags_off, **more,
                          **({"encoding": True} if all(garbled.get(p, {}).get("encoding") for p in ps) else {})})
    for e in rp.get("sidecars_unmatched", []):
        wrong.append({"code": "converted_sidecar", "name": e["name"], "why": e["why"], "kept": e.get("moved"), "left": e.get("left"),
                      **({"to": e["to"], "renamed": bool(e.get("renamed"))} if e.get("to") else {})})
    for p in [] if rp.get("tracks_kept_back") else rp.get("tracks_unmatched", []):   # a track that stayed: the new file's check says so
        wrong.append({"code": "converted_track", "track": p, "why": rp["subcheck"][p]["why"], "kept": rp.get("kept"),
                      **({"saved": n} if (n := (rp.get("mismatch_text") or {}).get(p)) else {})})
    late += judge.alert_lines(rec, sync, flags_off, plan)
    if unreadable and (mended := [x for x in wrong if x["code"] == "repaired"]):   # one notice per run, at issues and at all
        unreadable[0]["repaired"], wrong = mended, [x for x in wrong if x["code"] != "repaired"]
    out = ([{"kind": "submatch", "lines": wrong}] if wrong else []) + ([{"kind": "subtiming", "lines": late}] if late else [])
    judge.check_outcome(rec, out)
    return unreadable + out


def remux_block(rec):
    """What --apply would do with the file of a dry run's rec, as facts for report.block(). hardlinked says the file
    has another hard link. block is {"code", ...}, or None when the run planned no remux. code is remux, or the reason
    --apply would skip the subtitle remux, one of hardlinked, cap, space, keep_root, keep_create and keep. A skip asks
    repack_block() again for its reason. A folder that keeps no original names the uid and gid of this run, which PUID
    and PGID set in Docker. A file gone since the check gives {}."""
    path, codes = rec["path"], (rec.get("subremux") or {}).get("codes") or []
    try:
        st = os.stat(path)
        out = {"hardlinked": vault.links(st) > 1, "block": {"code": "remux"} if "would_remux_subtitles" in codes else None}
        if "subtitle_remux_skipped" not in codes:
            return out
        code, why = remux.repack_block(path, st)
        if code in ("hardlinked", "cap"):
            return dict(out, block={"code": code, "why": why})
        if code == "space":
            fs = os.statvfs(os.path.dirname(path))
            return dict(out, block={"code": code, "folder": os.path.dirname(path), "free": fs.f_bavail * fs.f_frsize / 1e9, "need": 2 * st.st_size / 1e9})
        root, folder, user = vault.originals_root(path), vault.keep_folder(path), f"uid {os.getuid()} and gid {os.getgid()}"
        if code == "keep" and not os.access(folder, os.W_OK):   # creating the folder is enough when it is below the root
            return dict(out, block={"code": "keep_root" if folder == root else "keep_create", "root": root, "user": user})
        if code == "keep":   # a keep folder on another file system with no room for a copy, or one that does not read
            return dict(out, block={"code": code, "why": vault.keepable(path, st) or why})
        return dict(out, block={"code": "remux"})   # no code: the cause is gone since the check
    except OSError:
        return {}


def renumber(m, gone):
    """m with each subtitle position key moved down past the removed positions gone, and the removed keys dropped.
    Other keys stay."""
    out = {}
    for k, v in (m or {}).items():
        if k.startswith("s") and k[1:].isdigit():
            if k in gone: continue
            k = f"s{int(k[1:]) - sum(int(g[1:]) < int(k[1:]) for g in gone)}"
        out[k] = v
    return out
