# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""The words of every decision. render() turns one decision record into one output. The outputs are the decision log
line, its logfmt summary for syslog, the Discord alerts and the CLI line. The tense is planned in a dry run and done in
an apply, so a dry run says what --apply would do.

The steps that find and act keep codes and facts only. A finding is {"kind": its code, **facts}, and its kind is the
alert kind. A finding the hook acted on holds the action, {"code": its code, **facts}. FINDINGS holds one template per
finding code, ACTIONS one per action code, and SUB_LINES one per sentence of a subtitle alert."""
import fractions, json, os, re, unicodedata

from . import apps, config, content, decide, judge, logs, regrab, remux, subsync

TENSES = ("planned", "done")
B, E = "\x02", "\x03"   # the ends of a bold span in the text of a template, see bold()
MARKDOWN = re.compile(r"([\\*_~`|])")   # the characters Discord reads as markdown, escaped in every embed
L, M, R = "\x05", "\x06", "\x07"   # the start, the middle and the end of a link span, see link()
# what keeps a text out of a link, see link(): markdown, a URL, and a backslash that escapes a bracket or ends the text
UNLINKED = re.compile(r"[*_~`|]|://|\\(?=[\[\]]|$)")
SPAN = re.compile(f"{L}([^{M}]*){M}([^{R}]*){R}|{MARKDOWN.pattern}")   # a link span, or one markdown character, see escaped()
# a bold span or a link span, which never breaks, or the space after a sentence
SENTENCE_END = re.compile(f"{B}[^{E}]*{E}|{L}[^{R}]*{R}|(?<=[.!?])[ \n]+(?=[A-Z\"{B}{L}])")
GLUE = "\x04"   # a space after a full stop inside a fact, as in the name "Robo Vs. Dr. Bolt". markdown() never breaks a line there.
ITEM = "\x01"   # the start and the end of the sentences of one item of an alert, see per_item()


def tense_of(rec):
    """The tense of rec: planned for a dry run, done for an apply and for a record with no apply field."""
    return "done" if rec.get("apply", True) else "planned"


def cap(s):
    i = int(s[:1] == B)
    return s[:i] + s[i:i + 1].upper() + s[i + 1:]


def bold(s):
    """s as a name or the key fact of an alert. The Discord embed bolds it, and every other output shows it plain."""
    return f"{B}{s}{E}"


def unmarked(text):
    """The text of a template for the decision log, the CLI and Loki: no bold and no bullets."""
    return text.replace(B, "").replace(E, "").replace(GLUE, " ").replace(ITEM, "")


def glued(v):
    """The facts v with each space after a full stop in their text glued, see GLUE. So an embed breaks its lines only at
    the sentence ends of the template."""
    if isinstance(v, str):
        return re.sub(r"(?<=[.!?]) ", GLUE, v)
    if isinstance(v, dict):
        return {k: glued(x) for k, x in v.items()}
    return [glued(x) for x in v] if isinstance(v, list) else v


def link(text, url, app):
    """text as a link to url in a Discord embed, see escaped(). No url gives text alone. Discord formats markdown in the
    text of a link and prints an escape there with its backslash. So a text with a character of UNLINKED, or whose
    brackets do not pair, shows as plain text with its escapes, and a link follows it: " (Sonarr)", the name of app as
    its post names it. Discord ends a link early at a lone bracket and shows no link whose text holds a URL. Only the text
    of an embed holds a link, so the decision log, the CLI and Loki stay plain."""
    if not url:
        return text
    if paired(text) and not UNLINKED.search(text):
        return f"{L}{text}{M}{url}{R}"
    return f"{text} ({L}{apps.ARR[app].name}{M}{url}{R})"


def paired(text):
    """Whether each "[" of text has its own "]" after it."""
    depth = 0
    for c in text:
        depth += (c == "[") - (c == "]")
        if depth < 0:
            return False
    return depth == 0


def escaped(text):
    """text with every Discord markdown character escaped, so a name never breaks the format. A link span of link()
    becomes [text](url), with its text and its URL as they are, as link() keeps markdown out of the text of a link."""
    return SPAN.sub(lambda m: "\\" + m[3] if m[3] else f"[{m[1]}]({m[2]})", text)


def per_item(xs):
    """The texts xs as one text. Each text holds the sentences of one item of an alert. An item is a track, a sidecar,
    or the tracks or sidecars that one sentence names together. markdown() shows each item as a bullet when there are
    two or more."""
    return " ".join(f"{ITEM}{x}{ITEM}" for x in xs)


def markdown(text):
    """The text of a template for a Discord embed, see logs.embed(). Every markdown character is escaped, and each bold
    span is in **. A text of two items or more, see per_item(), gets one bullet ("- ") an item, with all the sentences
    of the item on its line. Its other sentences get one a line. A blank line parts them from a list, because in
    markdown a line right after a list item continues that item. Any other text of more than two sentences gets one
    sentence a line."""
    split = lambda s: SENTENCE_END.sub(lambda m: m[0] if m[0][0] in (B, L) else "\n", s)
    parts = text.split(ITEM)   # the items are at the odd places
    if len(parts) < 5:
        lines = split("".join(parts))
        text = lines if lines.count("\n") > 1 else "".join(parts)
    else:
        rows = [(i % 2, "- " + p.replace("\n", " ") if i % 2 else split(p).strip()) for i, p in enumerate(parts)]
        rows = [r for r in rows if r[1]]
        text = rows[0][1] + "".join(("\n" if a == b else "\n\n") + s for (a, _), (b, s) in zip(rows, rows[1:]))
    return escaped(text).replace(B, "**").replace(E, "**").replace(GLUE, " ")


def clipped(text, n):
    """The markdown text of markdown() or escaped() in n characters at most. A longer text keeps its whole lines that
    fit and ends with a line "…". A first line that does not fit is cut at a word, with "…" after it and its open bold
    span closed."""
    if len(text) <= n:
        return text
    head = text[:max(0, n - 3)]   # room for a closing ** and the "…"
    if "\n" in head:
        return head.rsplit("\n", 1)[0] + "\n…"
    head = (head.rsplit(" ", 1)[0] if " " in head else head).rstrip(" ,;:\\")   # a cut escape leaves a lone backslash
    return head + "**" * (head.count("**") % 2) + "…"


ERROR_MAX = 400   # characters of an error text in an alert, see tool_error()
TOOLS = "mkvmerge|mkvextract|mkvpropedit|ffmpeg|ffprobe"


def tool_error(text, path, n=ERROR_MAX):
    """The error text of a run over the file path as an alert says it, in n characters at most, see clipped(). The
    alert names the file, so the path of the file and of its temp file go. That holds for a path whose start an earlier
    cut took too. A file beside it goes by its name. mkvmerge prints its one "Error:" line last, so the warnings before
    it go. Its -J gives the errors as JSON, and their text stays. A timeout names the tool in place of its whole
    command. The decision log keeps the text as it was."""
    if m := re.search(rf"Command '\[.*?'({TOOLS})'", text, re.S):
        return f"{m[1]} did not finish in time"
    text = re.sub(r"(exited -?\d+: ).*\nError: ", r"\1Error: ", text, flags=re.S)
    text = re.sub(r'\{\s*"errors": \[\s*"|(\\n)?"\s*\],\s*"warnings": \[.*', "", text, flags=re.S)
    for p in (remux.repack_tmp(path), path) if path else ():
        text = re.sub(rf"'?{re.escape(p)}'?(: )?", "", text)
        head, exited, rest = text.partition(m[0]) if (m := re.search(r"exited -?\d+: ", text)) else ("", "", text)
        k = next((k for k in range(min(len(p), len(rest)), 3, -1) if rest.startswith(p[-k:])), 0)
        text = head + exited + (rest[k:].lstrip("':") if k else rest)
    if path:
        text = re.sub(rf"{re.escape(os.path.dirname(path))}/(?=[^.])", "", text)
    text = re.sub(r" ([.,])(?= |$)", r"\1", " ".join(text.split()))
    return clipped(re.sub(r"(exited -?\d+: )Error: ", r"\1", text).rstrip(" .:"), n)


def error_sentence(x):
    """The error text x of tool_error() as a sentence."""
    return cap(x) + ("" if x.endswith("…") else ".")


def sentences(xs):
    """Phrases as sentences, each one capitalised and ended with a full stop."""
    return " ".join(f"{cap(x)}." for x in xs)


def and_list(xs):
    """Words as a person lists them, see content.and_join()."""
    return content.and_join(list(xs))


def amount(secs):
    """Seconds as a person says them: "1.7 s", "2 min 19 s"."""
    m, s = divmod(round(abs(secs)), 60)
    return f"{abs(secs):.1f} s" if abs(secs) < 60 else f"{m} min {s} s" if s else f"{m} min"


def late_by(offs):
    """The offsets of a subtitle from the audio, positive when it shows late: "2.5 s late", "1.2 s and 2.5 s late". An
    amount that reads the same as one before it is said once."""
    if all(o > 0 for o in offs) or all(o <= 0 for o in offs):
        return f'{and_list(dict.fromkeys(amount(o) for o in offs))} {"late" if offs[0] > 0 else "early"}'
    return and_list(dict.fromkeys(late_by([o]) for o in offs))


def line_count(n):
    """A count of subtitle lines as a person says it: "1 line", "14 lines"."""
    return f"{n} line" + ("" if n == 1 else "s")


def stretch_words(x):
    """Where the stretch x of judge.outcomes() lies, so its line count and its times name the same lines: "from 33:23 to
    41:08", "from the start to 41:08" when it starts at the subtitle's first line, "from 33:23 on" when it runs to its
    last line, or "at 6:20" when both ends read the same. A stretch that holds every line says no place, ""."""
    a, b = content.hms(x["at"]), content.hms(x["to"])
    if x.get("first"):
        return "" if x.get("last") else f"from the start to {b}"
    return f"from {a} on" if x.get("last") else f"at {a}" if a == b else f"from {a} to {b}"


def lang_word(code):
    """The language of a track as a player names it, "" for an untagged track."""
    return "" if code is None or code in decide.UNTAGGED else decide.lang_name(code)


class Langs(dict):
    """{place: language} of the tracks of a run, by their place before its remux, see track_langs(). gone holds the
    subtitle places the remux took out. facts holds the decision log entry of each of those places, see
    logs.track_log(), and now the entry of each place in the file as it is now, see track_name()."""
    gone = frozenset()
    facts = now = {}


def track_langs(rec, after=False):
    """{place: language} of the tracks of rec, by their place before any remux. The subtitle sentences name those places.
    With after, a post names each track by its place in the file after the run instead, see number()."""
    rm = rec.get("subremux") or {}
    before = rm.get("tracks_before") or rec.get("tracks") or []
    langs = Langs({x["i"]: x["lang"] for x in before})
    langs.facts = {x["i"]: x for x in before}
    langs.now = {x["pos"]: x for x in rec["after"]} if rec.get("after") else {x["i"]: x for x in rec.get("tracks") or []}
    if after and rm.get("done"):
        langs.gone = frozenset([*(rm.get("removed") or []), *(rm.get("stripped") or {})])
    return langs


def number(p, langs):
    """The number of the subtitle at place p before the remux: "2", or with the gone of langs its number in the file after
    the run. A track the remux took out is "2 of the original file"."""
    gone = getattr(langs, "gone", ())
    if p in gone:
        return f"{p[1:]} of the original file"
    return str(int(p[1:]) - sum(int(g[1:]) < int(p[1:]) for g in gone))


# The words of a track's role in its name, by kind, see track_name(). A full subtitle and a main audio track have none.
ROLE_NAMES = {"s": {"sdh": "SDH subtitles", "forced": "forced subtitles", "dub": "dub subtitles", "commentary": "commentary subtitles"},
              "a": {"commentary": "commentary audio", "description": "audio description"}}
TITLE_MAX = 40   # characters of a track title a name shows at most, cut at a word, see shown_title()
# Title words that name no more than a player shows anyway: a codec, the channels or a container word. Numbers and lone
# letters count too. A title of these, the track's language and its role and flags only adds nothing, see shown_title().
PLAIN_WORDS = frozenset("""srt subrip ass ssa pgs sup hdmv vobsub vob idx dvb dvbsub webvtt vtt utf tx text mov aac ac eac ec dd ddp dolby
    digital plus atmos dts hd ma truehd true flac pcm lpcm opus mp mpeg vorbis lossless stereo mono surround ch channel channels kbps
    subtitle subtitles subs sub track audio default""".split())
# The title words of each role, and of the SDH and forced flags
ROLE_WORDS = {"full": {"full", "complete", "dialogue", "dialog", "normal", "regular"}, "dub": {"dub", "dubbed", "dubtitle", "dubtitles"},
              "sdh": {"sdh", "cc", "hi", "hoh", "hearing", "impaired", "closed", "caption", "captions", "full"}, "forced": {"forced"},
              "main": {"main", "original"}, "description": {"description", "described", "descriptive", "ad", "dvs"}}
MARKUP = re.compile(r"[\\*_~`|\[\]<>#]")   # markdown and link characters, which a title shown in an embed drops
URL = re.compile(r"\(?\b(?:[a-z][a-z0-9+.-]*://|www\.)\S*", re.I)   # a bare URL in a title, which Discord would make a link


def lang_words(code):
    """The words a title may name the language of 639-2 code with, casefolded: its name, its codes, its words in
    decide.LANGWORDS and its two-letter code."""
    same = decide.codes(code)
    if not same:
        return set()
    try:
        from . import lid
        two = {k for k, v in lid.WHISPER.items() if v in same}
    except ImportError:
        two = set()
    return {decide.lang_name(code).casefold(), *same, *two, *(k for k, v in decide.LANGWORDS.items() if v in same),
            *(w for s in decide.ALIAS if s & same for w in s)}


def shown_title(x):
    """The title of the track of the decision log entry x as a name shows it, see track_name(), or None. A title that
    names only its language, its codec, its role or its flags adds nothing, in any case or brackets: "English [PGS]",
    "SDH", "AC-3 5.1". A commentary title never shows, because it may name people at length. Control, markdown and link
    characters go. A bare URL goes too, because Discord makes it a link. A title over TITLE_MAX characters is cut at a
    word with "…"."""
    if not x or x.get("role") == "commentary":
        return None
    text = "".join(" " if unicodedata.category(c) in ("Cc", "Cf") else c for c in x.get("name", x.get("title")) or "")
    text = " ".join(URL.sub(" ", MARKUP.sub(" ", text)).replace('"', "'").split())   # after MARKUP, whose spaces split a URL but never make one
    words = [w.strip("0123456789") for w in re.findall(r"[^\W_]+", text.casefold())]
    plain = PLAIN_WORDS | lang_words(x.get("lang")) | ROLE_WORDS.get(x.get("role"), set()) \
        | (ROLE_WORDS["sdh"] if x.get("sdh") else set()) | ({"forced"} if x.get("forced") else set())
    if all(len(w) < 2 or w in plain for w in words):   # a lone letter or digit, as of "S_TEXT/UTF8" or "DTS:X", says nothing
        return None
    if len(text) > TITLE_MAX:
        cut = text[:TITLE_MAX + 1].rsplit(" ", 1)[0] if " " in text[:TITLE_MAX + 1] else text[:TITLE_MAX]
        text = cut.rstrip(" ,;:-/&+'(") + "…"
    return text


def track_name(p, lang, n, x=None):
    """A track as a player lists it: "the English SDH subtitles (track 3)", "the English commentary audio (track 4)". p
    is its place, as a1 or s3, lang its language and n its number, see number(). x is its decision log entry, see
    logs.track_log(), whose role names it and whose title follows the number in quotes when it adds something, see
    shown_title(): "the English subtitles (track 5, "Signs & Songs")". With no x, the language and the kind name it."""
    word, kind = lang_word(lang), "s" if p[:1] == "s" else "a"
    what = ROLE_NAMES[kind].get((x or {}).get("role")) or ("subtitles" if kind == "s" else "audio")
    title = shown_title(x)
    return "the " + bold(f'{word + " " if word else ""}{what} (track {n}' + (f', "{title}"' if title else "") + ")")


def sub_name(p, langs):
    """A subtitle as a player shows it: "the English subtitles (track 2)", see track_name(). A sidecar goes by its file
    name."""
    if not re.fullmatch(r"s\d+", p):
        return f"the subtitles in {bold(p)}"
    return track_name(p, langs.get(p), number(p, langs), getattr(langs, "facts", {}).get(p))


def subs_name(ps, langs):
    """Subtitles as one subject: "subtitle tracks 1 and 2 (English)" for tracks of one language. Tracks with a role or a
    title to name get their own names, see track_name()."""
    words, facts = {lang_word(langs.get(p)) for p in ps}, getattr(langs, "facts", {})
    plain = lambda p: re.fullmatch(r"s\d+", p) and p not in getattr(langs, "gone", ()) and not shown_title(facts.get(p)) \
        and (facts.get(p) or {}).get("role") not in ROLE_NAMES["s"]
    if len(ps) > 1 and len(words) == 1 and all(map(plain, ps)):
        word = words.pop()
        return bold(f"subtitle tracks {and_list(number(p, langs) for p in ps)}" + (f" ({word})" if word else ""))
    return and_list(sub_name(p, langs) for p in ps)


def default_track(x, langs=None):
    """A default track after a failed flag edit, "a1 eng" (see process.after_edit()), as a player shows it, see
    track_name(). The now of langs names its role and title by its place in the file now."""
    pos, _, code = x.partition(" ")
    return track_name(pos, code, pos[1:], getattr(langs, "now", {}).get(pos))


def after(f):
    """The file after a failed flag edit: does it still open, and which tracks play by default now. The error of the
    probe stays in the decision line."""
    if f.get("unread"):
        return "The file no longer opens."
    if f.get("on") is None:
        return ""
    on = and_list(default_track(x, f.get("langs")) for x in f["on"])
    return f"The file still opens, and its default tracks are {on}." if on else "The file still opens, and no track plays by default."


# The plain words of the cause of a packet refusal, per fact of its proof row, see proof.prove(). x is the cause of
# repack_causes(). The refusal's own words stay in the decision line.
CAUSES = {
    "riff_tail": lambda x: f'The AVI file holds {x["riff_tail"]["bytes"]} bytes after its end, and players read them as '
                           f'{x["stream"].split()[0]}. The MKV copy leaves them out.',
    "header_repeat": lambda x: "The MPEG file opens with its video settings written twice, and the MKV copy writes them once. AMG has no rule "
                               "that proves such a copy matches.",
}


def repack_causes(rows, path=None):
    """[{refusal, stream, and the facts of CAUSES}] of each proof row of a failed conversion that names the cause of its
    refusal, see proof.prove(). The refusal reads as the finding of the file path has it, see tool_error(), so
    failed_repack() finds it."""
    return [{"refusal": tool_error(r["refused"], path), "stream": r["stream"], **{k: r[k] for k in CAUSES if k in r}}
            for r in rows or () if r.get("refused") and any(k in r for k in CAUSES)]


def failed_repack(f, t):
    if f.get("note"):   # a conversion that a stopped run left, see convert.pending_recover()
        return f'{cap(f["note"])}.'
    if f.get("unread_audio"):   # an AVI that no remux ran on, see convert.unread_audio()
        named = and_list(bold((f'{x["codec"]} audio' if x["codec"] else f'audio in the format {x["tag"]}') + f' (track {x["track"]})')
                         for x in f["unread_audio"])
        return f'The {f["container"]} file has {named}, which mkvmerge can\'t put into an MKV, so the original was kept.'
    head, s = f'Couldn\'t convert the {f["container"]} file to MKV, so the original was kept.', f.get("skipped")
    said = {x["refusal"]: CAUSES[k](x) for x in f.get("causes") or () for k in CAUSES if k in x}   # plain words in place of a refusal
    why = " ".join(said.get(r) or error_sentence(r) for r in f.get("refusals") or [f["why"]])   # every refused stream, see convert.convert()
    if not s:
        return f'{head} {why}'
    # mkvmerge skipped invalid audio data away from the ends, see proof.skipped_audio()
    near = f'The {f["container"]} file is damaged near {content.hms(s["at"])}'
    if s.get("packets"):
        kind, new, old = s["packets"]
        return f'{head} {near}, and the copy lost {old - new} of {old} {kind} packets. Only a different release fixes it.'
    return f'{head} {why} {near}. Only a different release fixes it.'


def unreadable_finding(tracks, kept=None, container=None, mark=None, remux=None):
    """The one notice of subtitle bytes AMG took out and kept beside the video, see remux.broken_plan(): tracks,
    {place or sidecar name: its entry, with "sidecar" and the facts of track_name()}, the kept original, and the
    container of a conversion. The entry of a sidecar that a conversion left out holds "unread" in place of "sidecar":
    True when its charset is unknown, else why mkvmerge misreads it, see proof.misread(). The run of a conversion posts
    one notice: remux holds the notice of its subtitle remux and its sidecars, see process.after_edit(). mark keys the
    marker, see logs.alert_findings()."""
    return {"kind": "unreadable", "tracks": tracks, **({"kept": kept} if kept else {}), **({"container": container} if container else {}),
            **({"mark": mark} if mark else {}), **({"remux": remux} if remux else {})}


def unreadable(f, t, of="original"):
    """The subtitle tracks a conversion to MKV removed because their text is not UTF-8, see convert.broken_tracks(), or
    a subtitle remux removed because their text is garbled, see subtitles.garbled_tracks(), and the file beside the
    video that holds the bytes of each. A track goes by its number in the original file. A track with "encoding" holds
    bytes that are not UTF-8, so it shows BROKEN_BYTES. A garbled sidecar goes by its
    name and the name it was renamed to, see subtitles.broken_side(). A sidecar with "unread" goes by its name, and it
    stayed beside the file as it is, see convert.convert(). The decision line names why mkvmerge misreads it. Several
    such sidecars share their two sentences, and then a sentence per reason names them. The repairs of the same run
    follow, see subtitles.sub_findings(). Only a conversion has a container. The remux of a conversion's notice follows
    it. It names a track by its number in the original file, from places, see process.conversion(), else in the
    converted file, as a sidecar the conversion added."""
    tracks, places = sorted((p for p in f["tracks"] if re.fullmatch(r"s\d+", p)), key=lambda p: int(p[1:])), f.get("places") or {}
    num = lambda p: f"{places[p][1:]} of the original file" if p in places else f"{p[1:]} of the {of} file"
    gone = lambda x: f"{BROKEN_BYTES}. They were removed" if x.get("encoding") else "can't be read as text, so they were removed"
    told = [per_item(f'{cap(track_name(p, f["tracks"][p]["lang"], num(p), f["tracks"][p]))} {gone(f["tracks"][p])} and saved beside the file as '
                     f'{bold(os.path.basename(f["tracks"][p]["sidecar"]))}.' for p in tracks)]
    line = decide.stop_line   # where mkvmerge stops reading the file, see decide.srt_read()
    stop = lambda why: f"mkvmerge stops reading the file at line {line(why)}, so the MKV would lose every line after it"
    left = lambda why: ((f"can't go into the MKV as they are, because {stop(why)}." if line(why) else decide.KEPT_OUT[decide.kept_out(why)][1])
                        + " The conversion to MKV left them out, and the file was left beside the video as it is.")
    rest = [(n, x) for n, x in sorted(f["tracks"].items()) if n not in tracks]
    unread = [(n, x["unread"]) for n, x in rest if x.get("unread")]
    if len(unread) > 1:
        told += [f"The subtitles in {len(unread)} files can't go into the MKV as they are. The conversion to MKV left them out, and the files were "
                 "left beside the video as they are."]
        told += [per_item(f"For {bold(n)}, {stop(why)}." for n, why in unread if line(why))]
        for key, (_, _, many) in decide.KEPT_OUT.items():
            names = [bold(n) for n, why in unread if decide.kept_out(why) == key and not line(why)]
            told += [per_item([many(and_list(names), len(names))])] if names else []
    else:
        told += [per_item(f'{cap(sub_name(n, {}))} {left(why)}' for n, why in unread)]
    told += [per_item(f'{cap(sub_name(n, {}))} can\'t be read as text, so the file was renamed to {bold(x["sidecar"])}.' for n, x in rest
                      if not x.get("unread"))]
    told += [per_item(sub_line(dict(x, kept=None) if x.get("kept") == f.get("kept") else x, t, f.get("langs")) for x in f.get("repaired") or [])]
    head = [f'Converted the {f["container"]} file to MKV.'] if f.get("container") else []
    after = [unreadable(dict(f["remux"], langs=f.get("langs")), t, "converted")] if f.get("remux") else []
    return " ".join(filter(None, head + told + ([f'The {of} file is kept at {f["kept"]}.'] if f.get("kept") else []) + after))   # an empty per_item() adds no space


def damage(f, t):
    """A damaged source: a conversion that showed it, the subtitle remux of an import (rewrite), see process.write(), or
    the whole-file check (mark "whole"), whose second read of the video failed too, see runner.whole_act()."""
    if f.get("rewrite"):
        return f'Rewriting the file to fix its subtitles showed that it\'s damaged, because {bold(f["fault"])}. {f["line"].rstrip(".")}.'
    if f.get("mark") == "whole":
        return f'{sentences(f["doubts"])} A second read of the video showed that it\'s damaged, because {bold(f["fault"])}. {f["line"].rstrip(".")}.'
    refused = f' The new MKV did not match the original, because {f["refusal"]}.' if f.get("refusal") else ""
    return f'Converting the file to MKV showed that it\'s damaged, because {bold(f["fault"])}. {f["line"].rstrip(".")}.{refused}'


# The subtitle formats a trim cannot cut, by their Matroska codec
CODEC_NAMES = {"S_TEXT/ASS": "ASS", "S_TEXT/SSA": "SSA", "S_HDMV/PGS": "PGS", "S_VOBSUB": "VobSub", "S_DVBSUB": "DVB", "S_TEXT/WEBVTT": "WebVTT"}


def overrun(f, t):
    """The subtitles of another format than SubRip that run past the end, see checks.header_probe(). A codec that
    CODEC_NAMES lacks is "a format"."""
    fmt = lambda c: f"{CODEC_NAMES[c]} format, which" if c in CODEC_NAMES else "a format that"
    return per_item(f'{cap(sub_name(x["track"], f["langs"]))} keep going until {bold(content.hms(x["end"]))}, but the video and audio end at '
                    f'{content.hms(x["streams"])}. They\'re in {fmt(x["codec"])} can\'t be trimmed automatically, so they were left as they '
                    "are." for x in f["tracks"])


def sublang(f, t):
    n, muted = len(f["mismatch"]), len(f["muted"])
    return (f'{per_item(f"{cap(x)}." for x in f["mismatch"])} Nothing else confirms another language, so the tag{"s were" if n > 1 else " was"} kept.'
            + ("" if not muted else f' Turned off {"their" if muted > 1 else "its"} default and forced flags.'))


def quote(title):
    """An episode title in quotes, in bold in the embed, see content.episode_why()."""
    return bold(f'"{title}"')


def burned(f, t):
    """The burned-in subtitles of finding f, see runner.burn_act(), and what the program did with the subtitle tracks.
    The action of a re-grab or of a second check that disagreed follows it, see ACTIONS."""
    lang = "English" if f["english"] else decide.lang_name(f["lang"]) if f["english"] is False and f.get("lang") else None
    what = f"{lang} subtitles" if lang else "subtitles in another language" if f["english"] is False else "subtitles"
    head = f"The video has {bold(what + ' burned in')}"
    if f["english"] is None:
        return f"{head}, but their language couldn't be read. Nothing was changed."
    if not f["english"]:
        return f"{head}." + (" BURNED_IN is set to check, so the file was kept." if f.get("check") else "")
    if not lang_word(f["audio"]):
        return f"{head}, and the language of the audio is unknown, so nothing was changed."
    head, tracks = f"{head}, and the audio is {lang_word(f['audio'])}.", subs_name(f.get("tracks") or [], f["langs"])
    edit = f.get("edit")
    if not f.get("tracks"):
        return head
    if f.get("check") or f.get("not_mkv"):
        return f'{head} {"BURNED_IN is set to check" if f.get("check") else "The file isn't MKV"}, so {tracks} stay on.'
    if edit == "edited":
        return f"{head} Turned off the default and forced flags of {tracks}."
    why = {"hardlinked": "the file has another hard link, such as the download client's copy", "read_only": "the file is read-only for AMG"}
    failed = f"{head} Couldn't turn off {tracks}" + (f", because {why[edit]}." if edit in why else ".")
    return f"{failed} {after(f)}".rstrip() if f.get("changed") else f"{failed} The original file was not changed."


def kept_whole(f):
    """The sentence after the doubts of a whole-file check alert, with a space before it, or "" for another alert."""
    return " AMG kept the file and did not re-grab it." if f.get("mark") == "whole" else ""


ASIDE = {"commentary": ("is commentary", "are commentary"), "description": ("is an audio description", "are audio descriptions")}


def wrong_language(f):
    """The text of a language finding of process.file_alerts(): the main audio and the wanted language, then why each
    other audio track in a wanted language does not count, then where the original language comes from."""
    out = [f'The audio is {bold(decide.lang_names(f["has"]) or "missing")}, but it should be {f["want"]}.']
    roles = {}
    for lang, role in f.get("aside") or ():
        roles[lang, role] = roles.get((lang, role), 0) + 1
    out += [f'The {decide.lang_name(lang)} track{"s" * (n > 1)} {ASIDE[role][n > 1]}.' for (lang, role), n in roles.items() if role in ASIDE]
    if f.get("listed"):
        out.append(f'{f["listed"][0]} lists {f["listed"][1]} as the original language.')
    return " ".join(out)


# The cause of a failed flag edit in plain words, by the start of its result, see process.edit(). The result stays in
# the decision line.
EDIT_ERRORS = {"read-only": "The file is read-only for AMG.",
               "VERIFY FAILED": "The edit ran, but the tracks did not change.",
               "mkvpropedit failed": "The program that changes the tracks stopped with an error.",
               "not edited, as": "A change in place would break the layout of the file, and AMG could not rewrite the file instead.",
               "not edited:": "The run was stopped before the change."}
# The cause of a verify failure whose second probe shows some of its edits made ("some" of the finding). Its error
# stays that of 2.27.0, so the reason of its marker stays too, see reason().
SOME_MADE = "The edit ran, but it made only some of the changes."
# Per finding code: the alert title and the text. A fault with an action takes its title from FAULT_TITLES instead.
FINDINGS = {
    "language": ("Wrong audio language", lambda f, t: wrong_language(f)),
    "runtime": ("Wrong runtime", lambda f, t: f'The file runs {bold(f["runs"])}, but the listed runtime is {bold(str(f["listed"]) + " minutes")}.'),
    "duration": ("Wrong length in the file", lambda f, t: f["why"]),
    "episode": ("Maybe the wrong episode", lambda f, t: f'{cap(content.episode_why(f["imported"], f["said"], f["title"], f["names"], quote))}.'),
    "content": ("Wrong content", lambda f, t: sentences(f["signals"])),
    "audio": ("Audio may be broken", lambda f, t: f'{cap(f["certain"])}.' if f.get("certain") else sentences(f["doubts"]) + kept_whole(f)),
    "video": ("Video may be broken", lambda f, t: f'{cap(f["certain"])}.' if f.get("certain") else sentences(f["doubts"]) + kept_whole(f)),
    "damage": ("Damaged file", damage),
    "repack": ("Conversion to MKV failed", failed_repack),
    "unreadable": ("Unreadable subtitles", unreadable),
    "header": ("File repair failed", lambda f, t: f'Couldn\'t repair the file. {error_sentence(f["why"])} The original file was not changed.'),
    "cut": ("File may be cut short", lambda f, t: f'{cap(f["why"])}. The file may be cut short, or the subtitles may belong to another version. '
                                                 "Nothing was changed."),
    "frame_rate": ("Variable frame rate", lambda f, t: f'The video has a {bold("variable frame rate")}. {f["off"]:.0%} of the frames checked '
                                                       "stay on the screen longer or shorter than most frames. A player that follows the "
                                                       "frame times plays it right. Nothing was changed."),
    "subtitle": ("Subtitles run past the end", overrun),
    "sublang": ("Subtitle language may be wrong", sublang),
    "edit": ("Track flag change failed", lambda f, t: failed_edit(f)),
    "policy": ("Policy file didn't load", lambda f, t: f'{bold(f["file"])} didn\'t load, so no tracks are changed until it\'s fixed. {f["error"]}'),
    "submatch": ("Wrong subtitles", lambda f, t: per_item(sub_line(x, t, f["langs"]) for x in f["lines"])),
    "subtiming": ("Subtitles out of sync", lambda f, t: per_item(sub_line(x, t, f["langs"])   # a failed rewrite first, see title()
                                                                 for x in sorted(f["lines"], key=lambda x: not failed_write(x, t)))),
    "burned_in": ("Burned-in subtitles", lambda f, t: burned(f, t)),
    "cover": ("Cover picture not moved", lambda f, t: cover_line(f)),
}
LEFT_OUT = "Subtitles left out of the MKV"   # the title of an unreadable notice whose sidecars AMG reads well, see title()
# The title of a certain fault the hook acted on. Its action code adds the end, see ACTIONS. Red, or amber when unconfirmed.
FAULT_TITLES = {"audio": "Broken audio", "content": "Wrong content", "video": "Broken video", "damage": "Damaged file", "burned_in": "Burned-in subtitles"}
# Per fault kind: the result of a faulty file, of a clean one, and the words for the files a re-grab deleted.
FAULTS = {"audio": ("broken audio", "audio checked", "broken files"), "content": ("wrong content", "content checked", "files with the wrong content"),
          "video": ("corrupt video", "video checked", "corrupt files"), "damage": ("damaged source", "source checked", "damaged files"),
          "burned_in": ("burned-in subtitles", "burned-in subtitles checked", "files with burned-in subtitles")}
# The result of a wrong-content verdict per outcome code, so the result says what happened, see process.content_checks().
VERDICTS = {"wrong_content": "wrong content", "would_regrab": "would re-grab", "wrong_content_unconfirmed": "wrong content unconfirmed",
            "regrab_capped": "re-grab capped", "regrab_no_grab": "no grab record", "regrab_failed": "re-grab failed"}


def removed(a, upgrade=True):
    """The file a re-grab deleted, as its alert names it: the broken file, or the broken upgrade when upgrade is True and
    the old file came back. A burn-in is no fault of the file's data, so its re-grab drops "broken"."""
    return f'the {"" if a.get("kind") == "burned_in" else "broken "}{"upgrade" if upgrade and a.get("came") else "file"}'


def source(a):
    """The sentence that names the indexer and the posted date of the download a re-grab deleted, see
    regrab.grab_facts(). Each re-grab of an item then reads apart from the one before. Empty when the grab record holds
    neither."""
    where, when = a.get("indexer"), a.get("posted")
    if where and when:
        return f" The download came from {bold(where)}, posted on {when}."
    if where:
        return f" The download came from {bold(where)}."
    return f" The download was posted on {when}." if when else ""


def regrabbed(a, t):
    what = removed(a)
    if a.get("failed_before"):
        text = f'Deleted {what}. Its download was already marked as failed, so {a["name"]} is already searching for another copy.'
    elif a["n"] == 1:
        text = f'Deleted {what} and marked the grab as failed, so {a["name"]} is searching for another copy.'
    else:
        text = (f'Deleted {a["n"]} {FAULTS[a["kind"]][2]} from this download and marked the grab as failed, so {a["name"]} is searching '
                "for other copies.")
    return text + source(a)


# The faults each REGRAB kind re-grabs, for the text of a kind REGRAB leaves out
REGRAB_WORDS = {"audio": "broken audio", "video": "broken video", "content": "wrong content", "damage": "damaged files",
                "burned_in": "burned-in subtitles"}
# Per action code: the end of a fault's alert title, and the text. Every text ends with the restore, see restored().
ACTIONS = {
    "regrabbed": (", re-grabbed", regrabbed),
    "searched": (", re-grabbed", lambda a, t: f'Deleted {removed(a, False)} and asked {a["name"]} to search for another copy. It was a manual '
                                              "import, so there was no grab to mark as failed."),
    "restored": (", old file restored", lambda a, t: f"Deleted {removed(a, False)}. It was a manual import, so there was no grab to mark as "
                                                     f'failed, and {a["name"]} won\'t search for another copy.'),
    "deleted": ("", lambda a, t: f"Deleted {removed(a, False)}. Its item isn't monitored, so no search was started."),
    "would_regrab": (", re-grab is off", lambda a, t: f'Re-grabs for {REGRAB_WORDS[a["kind"]]} are off, so the file was kept.'),
    "check": (", would re-grab", lambda a, t: "An import would re-grab the file. This check never re-grabs, so it was kept."),
    "unconfirmed": (", not confirmed", lambda a, t: "A second check didn't find the same problem, so the file was kept."),
    # A second pass of the burned-in subtitle check that read another verdict, or too little speech, see runner.burn_plan()
    "disagreed": (", not confirmed", lambda a, t: "A second check on other frames disagreed, so nothing was changed."),
    "unsure": (", not confirmed", lambda a, t: "A second check on other frames couldn't tell, so nothing was changed."),
    "once": ("", lambda a, t: "An earlier copy was already re-grabbed for this, so this copy was kept."),
    "capped": ("", lambda a, t: f'The limit of {a["cap"]} re-grabs a day was reached, so the file was kept.'),
    "no_grab": ("", lambda a, t: f'{a["name"]} has no record of grabbing it, so the file was kept.'),
    "failed": ("", lambda a, t: f'The {"restore" if a.get("manual") else "re-grab"} failed during {a["step"]}. {a["error"]}'[:300]),
    "dry_run": ("", lambda a, t: "Dry run, so nothing was changed."),
    "no_policy": ("", lambda a, t: f'Skipped {bold(a["file"])}.'),
}


def restored(a, text):
    """text with the restore of a re-grab after it, see regrab.restore_facts(): the job's own old file, then the other
    files of the download, then why the job's own old file stayed out."""
    came = a.get("came") or []
    if came:
        them = "it" if len(came) == 1 else "them"
        text += (f' Put back the old file{"s" if len(came) > 1 else ""} from '
                 f'{("the kept cop" + ("ies" if len(came) > 1 else "y")) if a["own_copy"] else "the recycle bin"}: {", ".join(map(bold, came))}. '
                 + (f'{a["name"]} picked {them} up again.' if a["linked"]
                    else f'{a["name"]} didn\'t pick {them} up within {regrab.RESTORE_WAIT} seconds.'))
    if a.get("others"):
        s = "s" if a["others"] > 1 else ""
        text += f' Also put back the old file{s} of {a["others"]} more broken file{s} from this download.'
    if a.get("stayed") and not came:
        text += f' The old file wasn\'t put back, because {a["stayed"]}.'
    return text


def action_code(a):
    """The code that ends a fault's alert title: restored when a re-grab or a restore put the job's own old file back,
    deleted when a restore put none back."""
    if a["code"] in ("regrabbed", "restored") and a.get("came"):
        return "restored"
    return "deleted" if a["code"] == "restored" else a["code"]


def title(f, t="done"):
    """(title, color) of the alert of finding f in tense t. An unreadable notice of sidecars that AMG reads well and
    mkvmerge misreads alone gets LEFT_OUT, see unreadable(). A timing finding with a sentence of a failed rewrite gets
    REWRITE_TITLE, see failed_write(), and that sentence comes first in its text."""
    a = f.get("action")
    if f["kind"] == "subtiming" and any(failed_write(x, t) for x in f.get("lines") or ()):
        return REWRITE_TITLE, "amber"
    if f["kind"] in FAULT_TITLES and a:
        return FAULT_TITLES[f["kind"]] + ACTIONS[action_code(a)][0], "amber" if a["code"] in ("unconfirmed", "disagreed", "unsure", "once") else "red"
    if f["kind"] == "repack" and f.get("note"):   # a conversion that a stopped run left
        return "Stopped conversion", "amber"
    if f["kind"] == "unreadable" and not f.get("remux") and all(isinstance(x.get("unread"), str) for x in f["tracks"].values()):
        return LEFT_OUT, "amber"
    if f["kind"] == "edit" and any(decide.prop(e) == decide.LANG_EDIT for e in f.get("planned") or ()):
        return "Track change failed", "amber"   # a language tag is no flag
    return FINDINGS[f["kind"]][0], "amber"


# The fixes, see fixed(). The action codes of a fault the program re-grabbed or whose old file it put back, and the
# sentence codes of a subtitle it removed or left out of a conversion. A fix goes to the decision log only, except a
# fix of REGRABS, see posts().
LOGGED_ACTIONS = ("regrabbed", "restored", "searched")
LOGGED_LINES = ("removed", "converted_track", "repaired")
# The action codes of a fix that still posts: the program deleted the file and the app searches for another copy. Unless
# the old file came back, the item has no file until the app finds one, and the search can find none.
REGRABS = ("regrabbed", "searched")
COVERS_LENGTH = ("header", "cut", "subtitle")   # the findings whose alert names the cause of a wrong length in the file
DELETED = LOGGED_ACTIONS + ("deleted",)   # the action codes of a fault whose file the program deleted
CONTENT_SIGNALS = ("language", "runtime")   # the findings that share their kind with a signal of the wrong-content evidence


# The post name of the fix that each sentence code of logged() says, see config.POSTS
FIX_NAMES = {"removed": "subremoved", "converted_track": "subleftout", "repaired": "subrepaired", "sidecar": "submoved", "converted_sidecar": "submoved",
             "unforced": "forced"}
# The post name of each sentence kind of "Tracks changed" by the property of its edit, see edit_change(). A LANG_IETF
# edit only helps word the language tag sentence.
EDIT_NAMES = {"flag-default": "default", decide.FORCED_FLAG: "forced", decide.ORIGINAL_FLAG: "original", decide.COMMENTARY_FLAG: "commentary",
              decide.LANG_EDIT: "tag", decide.LANG_IETF: "tag"}


def post_name(f):
    """The post name of the alert of finding f, see config.POSTS. It is regrab for an action of DELETED, which deleted
    the file, else the kind of f. A restore whose old file came back is a fix that posts as restored, see wanted_fix()."""
    return "regrab" if (f.get("action") or {}).get("code") in DELETED else f["kind"]


def wanted_fix(f):
    """(post name, finding) of the fix post of finding f with only the sentences whose fix NOTIFICATION_POSTS lists, see
    FIX_NAMES, or None when it lists none. A fix of an action is a restore. A name of several sentences is a tuple."""
    if f.get("action"):
        return ("restored", f) if config.wanted("restored") else None
    lines = [x for x in f.get("lines") or [] if config.wanted(FIX_NAMES[x["code"]])]
    return (tuple(dict.fromkeys(FIX_NAMES[x["code"]] for x in lines)), dict(f, lines=lines)) if lines else None


def wanted_edits(edits):
    """The edits whose sentence kind NOTIFICATION_POSTS lists, see EDIT_NAMES. An edit of another property stays."""
    return [e for e in edits if decide.prop(e) not in EDIT_NAMES or config.wanted(EDIT_NAMES[decide.prop(e)])]


def fixed(a):
    """Whether the action a fixed its fault, see LOGGED_ACTIONS. A re-grab or a search fixes it also when its own old
    file stayed out, because the app searches for another copy. A restore of a manual import fixes it only when its own
    old file came back. An old file that came back counts only when the app picked it up, see regrab.restore_facts()."""
    came = a.get("came") or []
    if a.get("code") not in LOGGED_ACTIONS or (a["code"] == "restored" and not came):
        return False
    return not came or bool(a.get("linked"))


def posts(f, rec=None):
    """Whether the alert of finding f of the record rec goes to Discord, see logs.alert_findings(). A problem the program
    left unresolved posts: a failed fix, a fix a setting turned off, a fix that cannot run, and a doubt. A problem it
    fixed goes to the decision log only, see fixed(). A re-grab posts all the same, see REGRABS. A subtitle finding
    posts when one of its sentences does. A moved sidecar counts as fixed.

    One cause posts once. When the program deleted the file, its other findings log only. A wrong-content finding names
    each signal that scored, see process.content_finding(). A language or runtime finding logs only beside it when it
    names that signal. The episode signal scores no points, so the episode finding posts. A wrong length in the file
    posts only when no repair fixed it and no alert of COVERS_LENGTH names its cause."""
    found = (rec or {}).get("findings") or []
    if f.get("action"):
        return f["action"].get("code") in REGRABS or not fixed(f["action"])
    if any((x.get("action") or {}).get("code") in DELETED for x in found):
        return False
    if f["kind"] in CONTENT_SIGNALS and any(x["kind"] == "content" and f["kind"] in x.get("scored", ()) for x in found):
        return False
    if f["kind"] == "duration":
        return ((rec or {}).get("header_repair") or {}).get("code") not in config.REPAIRED and not any(x["kind"] in COVERS_LENGTH for x in found)
    if "lines" in f:
        return not all(map(logged, f["lines"]))
    return True


# Per alert kind, the facts that name the cause of its problem, see reason(). A rerun over an unchanged file finds the
# same facts. The facts of what AMG did about the problem stay out. A burn-in's tracks are those it turns off, so its
# rerun finds none. A language finding keeps the main audio and the wanted language. Its "listed" names TMDB only when
# TMDB answered. A content finding of a run whose TMDB read failed has no facts, see reason(). An unreadable notice
# keeps the places and sidecar names of its tracks only, see reason(). The other facts of a track, as its frame count,
# come from reads that run only when the job has time left. A kind that is not listed has no facts, so its alert posts
# once per file, kind and size. Audio and video are not listed, because the load of the host decides whether their
# fault is certain or a doubt, as the cap that stops a video window. Cover is not listed, because a still track whose
# frames no read counted in the time left drops out of its tracks, see remux.cover_tracks(). Some facts are prose, as
# the "why" of a refused conversion or a failed header repair, and the "line" of a damaged file. A release that
# rewords such a text posts each of those files again on its next rerun. The cause of a refused conversion that the
# alert names is a fact too, see repack_causes(), and so is the cause of a failed rewrite that a subtitle sentence
# names, see CAUSE_LINES. A file whose alert gains a cause posts once more. A finding with no cause keeps its reason.
# The reason of a read-only edit finding adds its planned edits, so the same plan posts once, and a new plan posts again,
# see reason(). A failed edit keeps the error alone, as in 2.27.0, so an upgrade posts no failed edit again.
REASONS = {"language": ("want", "has"), "runtime": ("runs", "listed"), "duration": ("why",), "episode": ("imported", "said", "title", "names"),
           "content": ("signals",), "damage": ("fault", "line", "refusal", "doubts"),
           "repack": ("why", "refusals", "skipped", "note", "causes"), "unreadable": ("tracks",), "header": ("why",), "cut": ("why",),
           "subtitle": ("issue", "tracks"), "sublang": ("mismatch",), "edit": ("error",), "policy": ("error",),
           "burned_in": ("lang", "english", "audio")}
# The facts of a subtitle sentence that name its cause: its code and its subtitles. Its times and scores shift a little
# from run to run, as the offsets that a deep analysis finds after the import's.
LINE_REASON = ("code", "track", "tracks", "name", "ref")
# The codes of the subtitle sentences that name the cause of a failed rewrite, see fix_failed(). reason() adds that
# cause as "cause". A cover sentence names it too, and it stays out of the reason as what AMG did.
CAUSE_LINES = ("not_retimed", "garbled")
# A path in a work folder of runner.work_dir() and the address in an ffmpeg log line. Both are new in each run, and an
# error text can hold them, as a timeout that names the ffmpeg command of a proof. reason() leaves them out.
PER_RUN = re.compile(r"/\.[a-z]+-[a-z0-9_]{8}[^\s'\",:\\]*| @ 0x[0-9a-f]+")


def reason(f, rec):
    """The reason of the alert of finding f of rec, as JSON text, see logs.alert(): the facts of REASONS, or of
    LINE_REASON for each sentence of a subtitle finding, with the cause of CAUSE_LINES. A sentence of a fix, see
    logged(), and the cover sentence stay out, as what AMG did. A subtitle goes by its place in the file after the run,
    as tells() names it, so the rerun over the file a remux left finds the same reason. An unreadable notice names its
    tracks only, see REASONS. A content finding of a run whose TMDB read failed gives None. The language signal is then
    unknown, and the runtime signal can score where TMDB's runtime put it in doubt, so its signals differ from those of
    a run with TMDB. With None, any marker of the file counts as sent, see logs.alert(). Each job process orders a set
    by its own hash seed. So the sentences and each list of tracks go in the order of their JSON text, and every
    process gives one reason."""
    if f["kind"] == "content" and (rec or {}).get("tmdb") in TMDB_FAILED:
        return None
    langs = track_langs(rec, after=True)
    at = lambda p: f"s{number(p, langs)}" if isinstance(p, str) and re.fullmatch(r"s\d+", p) else p
    order = lambda xs: sorted(xs, key=lambda x: json.dumps(x, sort_keys=True))
    if "lines" in f:
        facts = order(dict({k: order(at(p) for p in x[k]) if k == "tracks" else at(x[k]) for k in LINE_REASON if k in x},
                           **({"cause": "chapter"} if x["code"] in CAUSE_LINES and chapter_failed(x.get("result")) else {}))
                      for x in f["lines"] if not logged(x) and x["code"] != "cover")
    else:
        facts = {k: f[k] for k in REASONS.get(f["kind"], ()) if k in f}
        if f["kind"] == "subtitle":
            facts["tracks"] = order(dict(x, track=at(x["track"])) for x in facts.get("tracks") or ())
        elif f["kind"] == "unreadable":
            facts["tracks"] = order(facts.get("tracks") or ())
        elif f["kind"] == "edit" and f["error"].startswith("read-only"):
            facts["planned"] = f["planned"]
    return PER_RUN.sub("", json.dumps(facts, sort_keys=True))


def logged(x):
    """Whether the subtitle sentence x says the program fixed its subtitle, see LOGGED_LINES. A moved or renamed sidecar
    counts, and so does a full forced sidecar renamed, see unforced()."""
    return x["code"] in LOGGED_LINES or (x["code"] in ("sidecar", "converted_sidecar", "unforced") and bool(x.get("kept") or x.get("renamed")))


def fixes(f):
    """Whether finding f holds a fix the program made: an action of fixed(), or a subtitle sentence of logged()."""
    return fixed(f["action"]) if f.get("action") else any(map(logged, f.get("lines") or []))


def texts(f, t, langs=None, marked=False):
    """(text, action text or None) of finding f. langs names the language of each track, see track_langs(). The texts
    are plain, or with their bold spans when marked, for the embed, see markdown(). A template that fails gives a line
    that says so, because an alert text must never cost the decision line or the post."""
    try:
        f = glued(f) if marked else f
        a = f.get("action")
        text, act = FINDINGS[f["kind"]][1](dict(f, langs={} if langs is None else langs), t), restored(a, ACTIONS[a["code"]][1](a, t)) if a else None
        return (text, act) if marked else (unmarked(text), act and unmarked(act))
    except Exception as ex:
        return config.mask(f"{NO_TEXT}{type(ex).__name__}: {ex}")[:200], None


NO_TEXT = "no text: "   # the start of the line of a text that failed, see texts() and changes()
# What the post of an alert whose text failed says, see alert_embed(). The decision line keeps the error in alerts.
UNTOLD = "AMG found a problem with this file but could not describe it. The details are in the decision log."


# What --apply would do with the subtitle remux a dry run planned, per code of subtitles.remux_block()
BLOCKS = {
    "remux": lambda b: "--apply would remux the file.",
    "hardlinked": lambda b: "--apply would leave the file as it is, because it has another hard link, such as the download client's copy. Run "
                            "--apply again after the other link is gone, for example after the download client removes its copy.",
    "cap": lambda b: f'--apply would skip the remux, because the file is {b["why"]}. Raise REPACK_MAX_GB to remux it.',
    "space": lambda b: f'--apply would skip the remux, because {b["folder"]} has {b["free"]:.1f} GB free, and the remux needs {b["need"]:.1f} GB '
                       f'there. Free space in {b["folder"]}.',
    "keep_root": lambda b: f'--apply would skip the remux, because {b["user"]} cannot write to {b["root"]}, where it keeps the original. Make '
                           f'{b["root"]} writable for them. In Docker, PUID and PGID set them.',
    "keep_create": lambda b: f'--apply would skip the remux, because {b["user"]} cannot create {b["root"]}, where it keeps the original. Create '
                             f'{b["root"]}, writable for {b["user"]}. In Docker, PUID and PGID set them.',
    "keep": lambda b: f'--apply would skip the remux, because it cannot keep the original. {cap(b["why"])}.',
}


def block(b):
    return BLOCKS[b["code"]](b)


# Why a track that does not match stays in the file, per kept_back code of process.subtitle_checks(). names is a
# track whose file of bytes has no free name, see subtitles.sub_findings(). text is a track whose text does not read as
# its tag, see subtitles.tag_read(), and lang is the language of its tag.
KEPT_BACK = {"check": "SUBTITLES is set to check",
             "keep_days": "KEEP_ORIGINALS_DAYS is 0, and a removal needs a copy of the original",
             "names": "other files hold the names for their text beside the video",
             "text": "their text doesn't clearly read as {lang}"}


REWRITE_FAILED = "rewriting the file failed"   # the words of a rewrite that failed, see remux_why()
REWRITE_TITLE = "Rewrite failed"   # the title of a timing alert whose remux ran and failed, see title()
REMUX_FAILED = "subtitle remux failed"   # the start of the result of a remux that ran and failed, see remux.resub()
DAMAGED_SKIP = "the file is damaged"   # why a file marked damaged skips the subtitle remux, see process.write() and runner.damaged()


def failed_write(x, t):
    """Whether the sentence x of a subtitle alert in tense t says that the remux ran and failed: a not_retimed sentence
    of an apply whose result starts with REMUX_FAILED and reads REWRITE_FAILED. A skip, as for a hard link, low space or
    bytes past the Segment end, ran no remux. remux_why() reads an unknown skip as REWRITE_FAILED too."""
    result = x.get("result") or ""
    return t != "planned" and x["code"] == "not_retimed" and result.startswith(REMUX_FAILED) and remux_why(result) == REWRITE_FAILED


def remux_why(result):
    """The plain reason of a subtitle remux that was skipped or failed, from its result, see remux.resub(). Any other
    result is a rewrite that failed, as a refusal of the proof. It reads REWRITE_FAILED, and the decision log keeps its
    error."""
    skip = (result or "").removeprefix("subtitle remux skipped, ")
    if skip.startswith("hardlinked"):
        return "the file has another hard link, such as the download client's copy"
    if m := re.match(r"over the (\d+) GB", skip):
        return f"the file is over the {m[1]} GB limit of REPACK_MAX_GB"
    if m := re.match(r"low space: ([\d.]+) GB free for ([\d.]+) GB", skip):
        return f"{bold(f'only {m[1]} GB is free')} for the {m[2]} GB file"
    if skip.startswith("the original cannot be kept"):
        return "no copy of the original could be kept"
    if skip.startswith("subtitle remux failed, the original changed"):
        return "the app replaced or renamed the file at the same time"
    if skip.startswith(DAMAGED_SKIP):
        return "the file is damaged"
    return REWRITE_FAILED


def cover_line(x, t=None):
    """The sentences of the cover pictures that a remux did not move out of the video tracks x["tracks"], see
    process.after_edit(). also: the sentence joins the alert of the subtitle fixes of the same remux, which says why it
    failed. same names the attachments that hold the same pictures, so the remux was to remove the tracks. name is the
    attachment of one track, and only an attachment named cover is the file's cover art."""
    one = len(x["tracks"]) == 1
    where = bold(f'video track{"" if one else "s"} {and_list(p[1:] for p in x["tracks"])}')
    if x.get("also"):
        return f"The cover picture in {where} stays a video track too, so a player may show it in place of the video." if one else \
            f"The cover pictures in {where} stay video tracks too, so a player may show one in place of the video."
    if x.get("same"):
        did = f'The file holds the same picture{"" if len(x["same"]) == 1 else "s"} as {and_list(bold(n) for n in x["same"])}. ' \
              f'AMG tried to remove the track{"" if one else "s"}'
    else:
        did = "AMG tried to move them out of the video tracks" if not one else f"AMG tried to store it as the attachment {bold(x['name'])}" \
            if os.path.splitext(x.get("name") or "cover")[0].lower() != "cover" else "AMG tried to store it as the file's cover art"
    head = f"The cover picture is stored as {where}, so a player may show it" if one else f"Cover pictures are stored as {where}, so a player may show one"
    return f"{head} in place of the video. {did}{fix_failed(x['result'])}. The original file was not changed."


def fix_failed(result):
    """The end of a sentence on a fix that a remux did not make: ", but the fix failed, because" and its reason, see
    remux_why(), or ", but rewriting the file failed". The cause of chapter_failed() follows as a sentence of its own."""
    why = remux_why(result)
    if why != REWRITE_FAILED:
        return f", but the fix failed, because {why}"
    return f", but {why}" + (". A chapter in the file ends before it starts" if chapter_failed(result) else "")


def chapter_failed(result):
    """Whether a remux failed only on ffmpeg's line for a chapter that ends before it starts, see decide.CHAPTER. ffmpeg
    then exited 0, and each line of the error is that line. proof.bad_lines() keeps the line, so the remux refuses."""
    head, _, err = (result or "").partition(": ffmpeg exited 0: ")
    lines = [x.strip() for x in err.splitlines() if x.strip()]
    return head == REMUX_FAILED and bool(lines) and all(map(decide.CHAPTER.fullmatch, lines))


def stays(x, t):
    """The end of the sentence of a track that does not match and stays in the file. A track whose flags the run did not
    edit, as it had neither flag on, gets no sentence on its flags (no_flags)."""
    planned = t == "planned"
    flags = ("--apply would turn their default and forced flags off." if planned else "Turned off their default and forced flags.") \
        if x["flags_off"] else "" if x.get("no_flags") else "Their flags were left as they are."
    if planned and x.get("hardlinked"):   # edit() and the remux both leave a hardlinked file as it is
        return block({"code": "hardlinked"})
    if planned and not x["gone"] and x.get("kept_back") == "keep_days":
        return ("They would stay in the file, because a removal keeps the original, and KEEP_ORIGINALS_DAYS is 0. Set "
                f"KEEP_ORIGINALS_DAYS above 0 to remove them. {flags}").rstrip()
    if planned and x["gone"] and x.get("block"):
        save = f' and save their text beside the file as {bold(x["saved"])}' if x.get("saved") else ""
        return f"--apply would remove them{save}." if x["block"]["code"] == "remux" else f'{block(x["block"])} They would stay in the file. {flags}'.rstrip()
    why = remux_why(x["result"]) if x["gone"] else KEPT_BACK.get(x.get("kept_back"), "the run could not remove them").format(
        lang=lang_word(x["langs"].get(x["track"])) or "their language")
    return f"They're still in the file, because {why}. {flags}".rstrip()


def where(x):
    """Where a sidecar that does not match went: a name no player reads (to), see subtitles.side_rename(), the kept
    originals, or nowhere, and why."""
    if x.get("renamed"):
        return f'Renamed the file to {bold(x["to"])}.'
    if x.get("to") and not x.get("left"):
        return f'--apply would rename the file to {bold(x["to"])}.'
    return f'Moved the file to {x["kept"]}.' if x.get("kept") else f'The file was left beside the video, because {x.get("left") or "this is a dry run"}.'


def about(offset):
    """An offset of a subtitle as a sentence says it: "about 1.3 s late" in bold, or "in sync" under subsync.IN_SYNC."""
    return "in sync" if abs(offset) < subsync.IN_SYNC else bold("about " + late_by([offset]))


def at_end(fix, duration):
    """Where a subtitle sits against the speech at the end of the file, by its fix, see subsync.fit(): a line shows at
    rate times the time of its speech, plus offset. None at ratio 1, or with no duration."""
    if fix["rate"] == "1/1" or not duration:
        return None
    return fix["offset"] + float(fractions.Fraction(fix["rate"]) - 1) * duration


def drift_words(fix, duration, drifts="drift"):
    """The end of a sentence on a fix with a ratio: " at the start and about 1.3 s late by the end", see about(), or with
    no duration " at the start and drift over time". A fix at ratio 1 gives ""."""
    if fix["rate"] == "1/1":
        return ""
    end = at_end(fix, duration)
    return f" at the start and {about(end)} by the end" if end is not None else f" at the start and {drifts} over time"


def off_line(x, t):
    """A subtitle whose times are off and stay: off by different amounts in parts of the file, or by an offset that no
    fix lines up, see subsync.fit(). The speech layout check finds such parts as another version would have them, see
    subsync.layout_fix(). A drift that no check confirmed says where its line starts and ends, see drift_words().

    "moved" words an outcome by its stretches, see judge.off_facts(). After a move it says what moved and where lines
    are still off: the stretches that count their lines, from where to where, then the other places, a few named, more
    counted. With nothing moved it says where lines are off, and that they were left as they are. One stretch that
    holds every line reads as the whole subtitle off, never "in parts". A rest of the file no evidence judged says so.
    An offset under subsync.IN_SYNC reads "in sync", so a span from one reads "up to" its other end. A reference whose
    own plan did not take effect ("ref_off") is still off in the file, so the sentence compares with the speech."""
    vs = " compared with the speech" if x.get("ref_off") else f' compared with {sub_name(x["ref"], x["langs"])}' if x.get("ref") else ""
    name = cap(sub_name(x["track"], x["langs"]))
    lo, hi = sorted((min(x["offsets"]), max(x["offsets"])), key=abs) if x.get("offsets") else (None, None)
    span = bold(f"up to {late_by([hi])}" if abs(lo) < subsync.IN_SYNC else f"between {late_by([lo, hi])}") if x.get("offsets") else None
    if "moved" in x:
        took, planned = bool(x["moved"] or x.get("fix")), t == "planned"
        be = lambda n: ("would still be" if planned else "is still" if n == 1 else "are still") if took else "is" if n == 1 else "are"
        edges = x["edges"]
        whole = not took and not x["still"] and len(edges) == 1 and edges[0].get("first") and edges[0].get("last")
        if x.get("fix"):
            head = [f'{name} were {about(x["fix"]["offset"])}{drift_words(x["fix"], x.get("duration"), "drifted")}.',
                    "--apply would retime them to match the speech." if planned else "Retimed them to match the speech."]
        elif whole:
            head, edges = [f'{name} are {about(edges[0]["late"])}.'], []
        else:
            head = [f'{name} {"were" if took else "are"} out of sync in parts of the file.']
        n = x["moved"]
        head += [f'{"--apply would move" if planned else "Moved"} {bold(line_count(n))} to {"its" if n == 1 else "their"} speech.'] if n else []
        left = [" ".join(filter(None, (cap(line_count(e["lines"])), stretch_words(e), be(e["lines"]), about(e["late"])))) + "." for e in edges]
        places = {}
        for at, off in sorted(x["still"]):   # two word-check windows under 20 s apart are one place
            ats = places.setdefault(about(off), [])
            ats += [at] if not ats or at - ats[-1] >= 20 else []
        left += [f'Lines {f"around {and_list(content.hms(a) for a in ats)}" if len(ats) <= 3 else f"in {len(ats)} places from {content.hms(ats[0])} to {content.hms(ats[-1])}"} '
                 f'{be(2)} {off}.' for off, ats in places.items()]
        rest = ["The rest of the file could not be checked."] if x.get("unchecked") else []
        return " ".join(head + left + rest + ([] if took else ["They were left as they are."]))
    if x.get("offsets") and x.get("layout"):
        return (f'{name} line up with the speech at different times in different parts of the file, {span}. '
                "They may be from another version, so they were left as they are.")
    if x.get("offsets"):
        if x.get("ref"):   # a reference gives ten slices, the word check three windows
            amounts = f", {span}"
        else:
            far = [o for o in x["offsets"] if abs(o) >= subsync.IN_SYNC]
            parts = ([late_by(far)] if all(o > 0 for o in far) or all(o < 0 for o in far) else list(dict.fromkeys(late_by([o]) for o in far))) * bool(far)
            amounts = f': {bold(and_list(parts + ["in sync"] * (len(far) < len(x["offsets"]))))}'
        return (f'{name} are out of sync{vs} by different amounts in different parts of the file{amounts}. One shift can\'t fix that, '
                "so they were left as they are.")
    if x.get("would"):   # a fix of the speech layout that only alerts, see subsync.LAYOUT_FIX
        but = f', except {x["would"]["kept"]} line{"s" if x["would"]["kept"] > 1 else ""} at the start or end' if x["would"].get("kept") else ""
        return (f'{name} seem {about(x["would"]["offset"])} against the speech{drift_words(x["would"], x.get("duration"))}{but}. '
                "They were left as they are.")
    drift = x.get("unconfirmed")   # a fix with a ratio that no check confirmed
    if drift and drift["rate"] != "1/1":
        seem = f' seem {about(drift["offset"])}{vs}{drift_words(drift, x.get("duration"))}'
    else:
        seem = f' seem {bold("about " + late_by([x["unfixed"]]))}{vs}' if x.get("unfixed") is not None else f" are out of sync{vs}"
    return f"{name}{seem}, but no fix lined them up well enough, so they were left as they are."


def check_times(x, t):
    """A subtitle whose times need a fix that SUBTITLES check leaves out."""
    fix = x.get("fix")
    off = (f'are {about(fix["offset"])}' + drift_words(fix, x.get("duration"))
           + (f', except {x["kept"]} line{"s" if x["kept"] > 1 else ""} at the start or end' if x.get("kept") else "")) if fix else "are out of sync"
    return f'{cap(sub_name(x["track"], x["langs"]))} {off}. SUBTITLES is set to check, so they were left as they are.'


def live_line(x, t):
    """A live-captioned subtitle that its per-line timing left out of sync, see align.per_line(): a setting kept it,
    or too many lines could not be timed. In a dry run, block says why --apply would skip the remux, see BLOCKS."""
    head = (f'{cap(sub_name(x["track"], x["langs"]))} run behind the speech by a different amount on each line, as live captions do. '
            f'On average they are {bold("about " + late_by([x["lag"]]))}.')
    if not x["flags_off"]:
        return f"{head} SUBTITLES is set to check, so they were left as they are."
    if not x["moved"]:
        return f"{head} None of their lines could be matched to the speech, so they were left as they are."
    did = f'--apply would move {x["moved"]} of {x["cues"]} lines' if t == "planned" else f'Moved {x["moved"]} of {x["cues"]} lines'
    skip = f' {block(x["block"])}' if t == "planned" and (x.get("block") or {}).get("code", "remux") != "remux" else ""
    return f'{head} {did} to their speech. {x["left"]} lines could not be timed.{skip}'


NO_MATCH = "don't match what's said in the audio"
GARBLED = "show garbled characters"
BROKEN_BYTES = "show broken characters, because some of their bytes aren't valid text"   # see subtitles.garbled_tracks(), "encoding"
NO_LAYOUT = "don't line up with the speech in the audio, so they may be from another episode or version"


def garbled(x, t):
    """Subtitle tracks whose text is garbled and stays as it is, see subtitles.garbled_tracks(): a repair that a dry
    run plans, that failed, or that SUBTITLES check leaves out, or no repair the check could prove. With names, a
    track that cannot be repaired and that a dry run plans to take out, or whose removal failed. With kept_back, a
    setting keeps such a track, see KEPT_BACK. With encoding, the tracks hold bytes that are not UTF-8, so they show
    broken characters and no repair is tried."""
    name = cap(subs_name(x["tracks"], x["langs"]))
    shows = BROKEN_BYTES if x.get("encoding") else GARBLED
    unsure = f"{name} {shows}." if x.get("encoding") else f"{name} {GARBLED}, and the right text couldn't be worked out for sure."
    if x.get("names") and t == "planned" and (x.get("block") or {}).get("code") == "remux":
        return f"{unsure} --apply would take them out of the file and keep their text beside the video as {and_list(x['names'])}."
    if x.get("kept_back"):
        return f"{unsure} They're still in the file, because {KEPT_BACK[x['kept_back']]}."
    if "result" in x:
        return f"{name} {shows}. {block(x['block'])}" if t == "planned" and x.get("block") else \
            f"{name} {shows}{fix_failed(x['result'])}. The original file was not changed."
    if x["repair"] and not x["flags_off"]:
        return f"{name} {GARBLED}. SUBTITLES is set to check, so they were left as they are."
    return f"{name} {shows}, so they were left as they are." if x.get("encoding") else \
        f"{name} {GARBLED}, but the right text couldn't be worked out for sure, so they were left as they are."


def unforced(x, t):
    """A sidecar whose name marks it forced and that holds the whole dialogue, see subtitles.side_unforce(): renamed to
    its name without the forced tag, or, with that name taken, to a name no player reads, or left as it was."""
    head = f'{cap(sub_name(x["name"], x["langs"]))} hold the whole dialogue under a forced name, so players show them by themselves.'
    held = f', because {bold(x["taken"])} is taken' if x.get("taken") else ""
    if x.get("renamed"):
        return f'{head} Renamed the file to {bold(x["to"])}{held}.'
    if x.get("to") and not x.get("left"):
        return f'{head} --apply would rename the file to {bold(x["to"])}{held}.'
    return f'{head} AMG didn\'t rename the file, because {x["left"]}.'


def no_match(x):
    """Why a subtitle does not belong to the audio: its words do not match, or with layout its lines do not show when
    people speak, see subtitles.sub_layout()."""
    return NO_LAYOUT if x.get("layout") else NO_MATCH


# How a sidecar that stays as it is needs new times, per action of subtitles.sidecar_fix()
SIDECAR_NEEDS = {"retime": "are out of sync", "lengthen": "flash by too fast to read"}
# Per sentence code of a subtitle alert, its text. subtitles.sub_findings() gives the codes and the facts, and sub_line() the track languages.
SUB_LINES = {
    "removed": lambda x, t: f'{cap(sub_name(x["track"], x["langs"]))} {no_match(x)}. Removed them and kept the original file at {x["kept"]}.'
                            + (f' Saved their text beside the file as {bold(x["saved"])}.' if x.get("saved") else ""),
    "stays": lambda x, t: f'{cap(sub_name(x["track"], x["langs"]))} {no_match(x)}. {stays(x, t)}',
    "sidecar": lambda x, t: f'{cap(sub_name(x["name"], x["langs"]))} {no_match(x)}. {where(x)}',
    "unforced": unforced,
    "layout": lambda x, t: f'{cap(sub_name(x["track"], x["langs"]))} {NO_LAYOUT}. They were left as they are.',
    "converted_sidecar": lambda x, t: f'{cap(sub_name(x["name"], x["langs"]))} {NO_MATCH}, so the conversion to MKV left them out. {where(x)}',
    "converted_track": lambda x, t: f'Subtitle track {x["track"][1:]} of the original file doesn\'t match what\'s said in the audio, so the '
                                    f'conversion to MKV left it out. The original file is kept at {x["kept"]}.'
                                    + (f' Saved its text beside the file as {bold(x["saved"])}.' if x.get("saved") else ""),
    "sidecar_left": lambda x, t: f'{cap(sub_name(x["name"], x["langs"]))} {SIDECAR_NEEDS.get(x.get("action"), "need new times")}, but AMG '
                                 f'didn\'t change them, because {x["left"]}.',
    "off": off_line,
    "not_retimed": lambda x, t: f'{cap(subs_name(x["tracks"], x["langs"]))} need new times'
                                + (f'. {block(x["block"])}' if t == "planned" else
                                   f'{fix_failed(x["result"])}. The original file was not changed.'),
    "check_times": check_times,
    "check_flash": lambda x, t: f'{cap(sub_name(x["track"], x["langs"]))} flash by too fast to read. Half the lines show for {x["median"]:.2f} s '
                                "or less. SUBTITLES is set to check, so they were left as they are.",
    "garbled": garbled,
    "repaired": lambda x, t: f'{cap(subs_name(x["tracks"], x["langs"]))} showed garbled characters. Replaced them with the same '
                             "subtitles in readable characters" + (f' and kept the original file at {x["kept"]}.' if x.get("kept") else "."),
    "garbled_sidecar": lambda x, t: f'{cap(sub_name(x["name"], x["langs"]))} {GARBLED}. '
                                    + (f'AMG didn\'t {"repair them" if x.get("repair") else "rename the file"}, because {x["left"]}.' if x.get("left")
                                       else "--apply would replace them with the same subtitles in readable characters." if x.get("repair")
                                       else f'--apply would rename the file to {bold(x["to"])}.'),
    "live": live_line,
    "cover": cover_line,
}


def sub_line(x, t, langs=None):
    """One sentence of a subtitle alert. langs names the language of each track, see track_langs()."""
    return SUB_LINES[x["code"]](dict(x, langs={} if langs is None else langs), t)


def alert_line(f, t, langs=None):
    """One alert of the decision log and the CLI: "kind: text action"."""
    text, act = texts(f, t, langs)
    return f'{f["kind"]}: {text}' + (f" {act}" if act else "")


# What a failed TMDB answer means for the language check, for the footer of the alerts it bears on
TMDB_SKIPPED = {"no_record": "TMDB has no record of this item", "tmdb_unavailable": "TMDB didn't answer", "tmdb_token_missing": "No TMDB key is set",
                "tmdb_token_rejected": "TMDB rejected the key"}
TMDB_FAILED = set(TMDB_SKIPPED) - {"no_record"}   # the codes of a TMDB read that failed, see content.tmdb_state()


def alert_embed(rec, f, t, stage=True):
    """The Discord embed of finding f of rec: the problem and what the hook did, one field with the title and the file,
    and the footer with the host. A language or content alert names a TMDB failure there, because TMDB's language check
    did not run. When the item has a page in its app, the field shows the item's name as a link to it, on its own line
    above the file. The field name is then blank, because Discord shows no link in a field name. With no link, the field
    name is the item's name, as before. A text that failed posts UNTOLD in place of the error. With stage, two inline
    fields above it name the check and the step where the fix stopped, see stage_fields()."""
    (text, act), (head, color) = texts(f, t, track_langs(rec, after=True), marked=True), title(f, t)
    text = UNTOLD if text.startswith(NO_TEXT) else text
    note = f'{TMDB_SKIPPED[rec["tmdb"]]}, so its language check was skipped' if f["kind"] in ("language", "content") \
        and rec.get("tmdb") in TMDB_SKIPPED else None
    return item_embed(rec, head, f"{text}\n{act}" if act else text, color, note, stage_fields(rec, f, t) if stage else [])


def item_embed(rec, head, text, color, note=None, more=()):
    """The embed of one post on the file of rec: the fields of more, then its field with the item and the file, see
    alert_embed(), and the footer with note and the host."""
    shown, file = link(rec["label"], logs.page(rec), rec["app"]), os.path.basename(rec["path"])
    item = (rec["label"], file) if shown == rec["label"] else ("\u200b", f"{shown}\n{file}")   # U+200B, a zero-width space
    return logs.embed(rec["app"], head, text, color, [*more, item], " · ".join(x for x in (note, f"{config.CFG.name} on {config.CFG.instance}") if x))


# The check that found the problem of an issue alert, by the source of its record. A scan and the audit post a summary
# of their own. worker is the worker's start, which reports a conversion a stopped run left, see convert.pending_recover().
CHECKS = {"hook": "Import check", "deep_analysis": "Deep analysis", "recheck": "Recheck", "backfill": "Command line run",
          "check": "Command line check", "backfill_job": "Backfill check", "check_job": "Queued command line check", "worker": "Worker start", "burn_in": "Burned-in subtitle check",
          "whole_file": "Whole-file check"}
# The steps where a fix can stop, in the order a job runs them, see stopped_at()
CONVERT, HEAR, SHIFT, TEST, WRITE, REPLACE = FIX_STEPS = ("Converting to MKV", "Hearing the speech", "Finding the shift", "Testing the fix",
                                                          "Writing the file", "Replacing the file")
# The step where the fix of a finding stopped, per finding kind. A finding with an action takes ACTION_STEPS, and a
# subtitle finding the steps of its sentences, see LINE_STEPS. None: the program tried no fix. A conversion that
# finished, whose extras wait for the app to take the new file, stopped at the swap of the file in the app.
FINDING_STEPS = {"language": None, "runtime": None, "duration": None, "episode": None, "content": None, "audio": None, "video": None,
                 "damage": None, "repack": lambda f: REPLACE if f.get("state") == "converted" else CONVERT, "unreadable": None, "header": WRITE, "cut": None, "frame_rate": None,
                 "subtitle": None, "sublang": None, "edit": WRITE, "policy": None, "submatch": None, "subtiming": None,
                 "burned_in": lambda f: WRITE if f.get("edit") in ("hardlinked", "read_only", "edit_failed", "verify_failed") else None,
                 "cover": WRITE}
# Per action code. A setting or the daily limit stops a re-grab before it starts, and so does a second check that did
# not find the fault again.
ACTION_STEPS = {"regrabbed": REPLACE, "searched": REPLACE, "restored": REPLACE, "deleted": REPLACE, "would_regrab": None, "check": None, "unconfirmed": None,
                "disagreed": None, "unsure": None, "once": None, "capped": None, "no_grab": REPLACE, "failed": REPLACE, "dry_run": None, "no_policy": None}
# The start of each reason for a sidecar left in place that a setting gives, see subtitles.sidecar_fix() and convert.convert_subs()
SETTING_LEFT = (KEPT_BACK["check"], "KEEP_ORIGINALS_DAYS is 0")
sidecar_step = lambda x: WRITE if x.get("left") and not x["left"].startswith(SETTING_LEFT) else None
# Per sentence code of a subtitle alert, its step, or a function of its facts that gives it. A fixed sentence, a check
# that only reports, and SUBTITLES check give None.
LINE_STEPS = {
    "removed": None, "converted_track": None, "repaired": None, "layout": None, "check_times": None, "check_flash": None,
    "stays": lambda x: WRITE if x.get("kept_back") == "names" else None if x.get("kept_back") else WRITE,   # as for "garbled"
    "sidecar": sidecar_step, "converted_sidecar": sidecar_step, "sidecar_left": sidecar_step, "garbled_sidecar": sidecar_step, "unforced": sidecar_step,
    "off": lambda x: SHIFT if x.get("offsets") or "moved" in x else None if x.get("would") else HEAR if x.get("unheard") else TEST,   # see off_line()
    "not_retimed": WRITE, "cover": WRITE,
    "garbled": lambda x: WRITE if x.get("kept_back") == "names" else None if x.get("kept_back") else WRITE if "result" in x
    else None if x["repair"] and not x["flags_off"] else TEST,
    "live": lambda x: None if not x["flags_off"] else HEAR if x.get("hearing_stopped") else SHIFT,
}


def stopped_at(f, t):
    """The steps of FIX_STEPS where the fix of finding f stopped, one a line, or None when the program tried no fix: a
    doubt, a check that only reports, a fix that a setting or a limit turned off, a fix that worked, and a dry run. A
    subtitle that sentences name at several steps counts at the furthest one, the last in FIX_STEPS."""
    a = f.get("action")
    if t == "planned" or (a and fixed(a)):
        return None
    step = lambda v, x: v(x) if callable(v) else v
    if a or "lines" not in f:
        got = [step(ACTION_STEPS[a["code"]], a) if a else step(FINDING_STEPS[f["kind"]], f)]
    else:
        far = {}   # {subtitle: the index in FIX_STEPS of its furthest step}
        for x in f["lines"]:
            s = None if logged(x) else step(LINE_STEPS[x["code"]], x)
            for k in line_keys(x) if s else ():
                far[k] = max(far.get(k, -1), FIX_STEPS.index(s))
        got = [FIX_STEPS[i] for i in far.values()]
    return "\n".join(s for s in FIX_STEPS if s in got) or None


def stage_fields(rec, f, t):
    """The two inline fields of an issue alert: Check, the check of CHECKS that posts it, and Stopped at, see
    stopped_at(). logs.embed() leaves out a field with no value. A step that fails gives none, because a field must
    never cost the post."""
    try:
        step = stopped_at(f, t)
    except Exception:
        step = None
    return [("Check", CHECKS.get(rec.get("source")), True), ("Stopped at", step, True)]


def fix_post(rec, f, t):
    """The change post of finding f of rec, a fix in its alert's words and color, see wanted_fix(). A text that failed
    gives its line, which posts nothing, see changes(). A change post names no check and no step."""
    text = texts(f, t, track_langs(rec, after=True))[0]
    return text if text.startswith(NO_TEXT) else alert_embed(rec, f, t, stage=False)


def kept(facts):
    """The sentence that names where a change kept the original file, with a space before it, or "" when it kept none."""
    return f' The original file is kept at {facts["kept"]}.' if facts.get("kept") else ""


def said(rec):
    """What the posted alerts of rec say of its changes already, so no change post says it again: "flags", the places
    after the run of the tracks whose default and forced flags an alert says were turned off, "moved", the places of the
    tracks whose moved lines an alert counts, live captions or parts moved to their speech, and "converted", whether a
    subtitle sentence or the unreadable subtitles alert names the conversion to MKV. A fix post says the conversion too,
    when it keeps a sentence that names it, see wanted_fix(). An alert or a fix whose name NOTIFICATION_POSTS leaves out
    says nothing, see post_name(), so the change posts say it."""
    langs, out = track_langs(rec, after=True), {"flags": set(), "moved": set(), "converted": False}
    for f in rec.get("findings") or []:
        if posts(f, rec):
            if config.wanted(post_name(f)):
                told = tells(f, langs)
                out["converted"] |= told["converted"]
                out["flags"] |= told["flags"]
                out["moved"] |= told["moved"]
        elif fixes(f) and (fix := wanted_fix(f)):
            out["converted"] |= tells(fix[1], langs)["converted"]
    return out


def tells(f, langs):
    """What the sentences of finding f say of the changes of its run, see said(). A track goes by its place in langs,
    after the run with track_langs(after=True), else before its remux."""
    lines = f.get("lines") or []
    return {"flags": {n.split(" ")[0] for n in f.get("muted") or []}   # see FINDINGS sublang
            | {f'{x["track"][0]}{number(x["track"], langs)}' for x in lines if x["code"] == "stays" and x.get("flags_off")}
            | (set(f.get("tracks") or ()) if f.get("edit") == "edited" else set()),   # see burned()
            "moved": {x["track"] for x in lines if x["code"] == "live" and x.get("moved") and x.get("flags_off") or x["code"] == "off" and "moved" in x},
            "converted": f["kind"] == "unreadable" and bool(f.get("container")) or any(x["code"] in ("converted_track", "converted_sidecar") for x in lines)}


def held_posts(rec, f, t):
    """The change posts of the run of rec that its held finding f says itself and whose names NOTIFICATION_POSTS lists,
    see logs.alert_findings(). Each is {"post": the embed, or the line of a text that failed, "name": its post name},
    and the flag edit adds "flags", the places of its tracks after the run. They are the fixes of its logged lines, see
    wanted_fix(), the conversion to MKV it names, and the flags it says were turned off. said() leaves them out of the
    change posts of rec, and logs.held_changes() posts them when the held alert goes unposted."""
    told, fixed, after = tells(f, track_langs(rec, after=True)), wanted_fix(dict(f, lines=[x for x in f.get("lines") or [] if logged(x)])), {
        x["sel"]: x for x in rec.get("after") or []}
    flags = [e for e in wanted_edits(rec.get("edits") or []) if decide.prop(e) in ("flag-default", decide.FORCED_FLAG) and not e[1]
             and (after.get(e[0]) or {}).get("pos") in told["flags"]]
    out = [{"post": fix_post(rec, fixed[1], t), "name": fixed[0]}] if fixed else []
    none = {"flags": set(), "moved": set(), "converted": False}
    for head, step, of, more in (("Converted to MKV", conversion_change, told["converted"] and config.wanted("convert") and rec, {"name": "convert"}),
                                 ("Tracks changed", edit_change, flags and dict(rec, edits=flags),
                                  {"name": ("default", "forced"), "flags": sorted(told["flags"])})):
        try:
            got = step(of, none) if of else None
        except Exception as ex:
            got = None, config.mask(f"{NO_TEXT}{head}: {type(ex).__name__}: {ex}")[:200]
        if got:
            out.append(dict(post=item_embed(rec, got[0], got[1], "green") if got[0] else got[1], **more))
    return out


def named(rec, f):
    """The subtitles that the sentences of finding f of rec name and that a fix of the run did not settle: a track by its
    place in the file after the run, as "s2", and a sidecar by its file name, see runner.judged()."""
    langs, out = track_langs(rec, after=True), set()
    for x in f.get("lines") or []:
        if not logged(x):
            out |= line_keys(x)
    return sorted(f"s{number(p, langs)}" if re.fullmatch(r"s\d+", p) else p for p in out)


def named_spans(rec, f):
    """{subtitle as named() names it: [[from, to] seconds of each stretch its timing outcome left off]} of the timing
    finding f of rec, see judge.outcomes(). A held timing alert keeps them, so the deep analysis drops it only after it
    heard those places again, see runner.times_judged()."""
    langs, outs, out = track_langs(rec, after=True), rec.get("subjudge") or {}, {}
    for x in f.get("lines") or []:
        if not logged(x):
            for p in line_keys(x):
                k = f"s{number(p, langs)}" if re.fullmatch(r"s\d+", p) else p
                out.setdefault(k, []).extend([s["at"], s["to"]] for s in (outs.get(p) or {}).get("off") or ())
    return {k: v for k, v in out.items() if v}


def line_keys(x):
    """The subtitles that the sentence x of a subtitle alert names: a track by its place, as "s2", or a sidecar by its
    file name."""
    return {x[k] for k in ("track", "name") if x.get(k)} | set(x.get("tracks") or []) | {w[0] for w in x.get("far") or []}


def conversion_change(rec, told):
    """A conversion to MKV that no alert names, see said()."""
    rp = rec.get("repack") or {}
    if rp.get("new_size") and not told["converted"]:
        return "Converted to MKV", f'Converted the {rec.get("container") or "original"} file to MKV. Its video and audio stayed the same.' + kept(rp)


# The words of a header repair that replaced the file, per its code, see remux.repack()
REPAIRS = {"header_repaired": "Repaired the file. Its video, audio and subtitles stayed the same.",
           "tail_removed": "Removed extra data from the end of the file. Its video, audio and subtitles stayed the same.",
           "subtitle_trimmed": "Cut the subtitle lines that kept going past the end of the video and audio.",
           "subtitle_removed": "Removed the subtitles that kept going past the end of the video and audio."}


def repair_change(rec, told):
    """A header repair: its removal and its trim, as one repair may do both, else the words of its code. A cover picture
    that the subtitle remux moved out of the video tracks adds its sentence."""
    hr, rm, out = rec.get("header_repair") or {}, rec.get("subremux") or {}, []
    if hr.get("code") in REPAIRS:
        both = [REPAIRS[c] for c, k in (("subtitle_removed", "removed"), ("subtitle_trimmed", "trimmed")) if hr.get(k)]
        out.append(" ".join(both or [REPAIRS[hr["code"]]]) + kept(hr))
    if rm.get("done") and rm.get("covers"):
        tracks = lambda ps: bold(f'video track{"s" if len(ps) > 1 else ""} {and_list(p[1:] for p in ps)} of the original file')
        moved, copies, names = [p for p in rm["covers"] if p not in (rm.get("copies") or [])], rm.get("copies") or [], rec.get("covers") or {}
        for p in moved:   # only an attachment named cover is the file's cover art
            name = names.get(p, {}).get("name") or ""
            out.append(f"Moved the cover picture out of {tracks([p])} into the file's cover art." if os.path.splitext(name)[0].lower() == "cover" else
                       f"Moved the picture in {tracks([p])} into the attachment {bold(name)}.")
        for name in dict.fromkeys(names.get(p, {}).get("name") for p in copies):   # one sentence for each picture
            out.append(f"Removed {tracks([p for p in copies if names.get(p, {}).get('name') == name])}, which held the same picture as {bold(name)}.")
        out.append("The video and audio stayed the same." + kept(rm))
    if out:
        return "File repaired", " ".join(out)


def retime_change(rec, told):
    """The subtitles whose times the run of rec changed, one sentence or two each: a shift of the whole track, lines
    moved to their speech, and ends made longer. A track counts when the remux ran, a sidecar when it was rewritten. A
    partial shift says how many lines kept their times. Moved lines that an alert counts already are left out, see said()."""
    rm, langs = rec.get("subremux") or {}, track_langs(rec, after=True)
    timing = {**(rec.get("subcheck") or {}), **(rec.get("subtime") or {})}
    sides = [e["name"] for e in rec.get("sidecars") or [] if e.get("result") == "retimed"]
    done = rm if rm.get("done") else {}
    shift, moved, ended = (list(done.get(k) or []) + sides for k in ("fixed", "timed", "ended"))
    shift, moved = ([k for k in ks if k not in told["moved"]] for ks in (shift, moved))   # the alert of the track says it
    out = []
    for k in dict.fromkeys(shift + moved + ended):
        name, line = cap(sub_name(k, langs)), []
        fit = ((timing.get(k) or {}).get("timing") or {}) if k in shift else {}
        fix, e = fit.get("fix"), (rec.get("whole") or {}).get(k) if k in moved else None   # see subtitles.sub_whole()
        f = (rec.get("flash") or {}).get(k) if k in ended else None
        if fix:
            drift = drift_words(fix, rec.get("file_duration"), "drifted")
            line.append(f'{name} were {about(fix["offset"])}{drift}. Retimed them to match the speech.')
            if fit.get("kept"):   # a partial shift, see subsync.layout_fix()
                line.append(f'Kept the times of {fit["kept"]} line{"s" if fit["kept"] > 1 else ""} at the start or end.')
        if e:
            n = judge.lines_moved(e)
            line.append(f'Moved {bold(line_count(n))} of {sub_name(k, langs)} to {"its" if n == 1 else "their"} speech.')
        if f and f.get("lengthened"):
            line.append(f'{name} flashed by too fast to read. Made {f["lengthened"]} of their lines stay on screen longer.')
        out += line or [f"Retimed {sub_name(k, langs)} to match the speech."]
    if out:
        return "Subtitles retimed", " ".join(out) + kept(done)


def edit_change(rec, told):
    """The track edit of rec, one sentence per kind: the default flags, the forced flags, the Original language flags,
    the commentary flags, and each language tag. The title names the kinds. A flag an alert says was turned off is left out, see said(). Each
    track goes by its place after the run, as the probe after the edit has it. A language tag edit names the language
    the track had before it, from both old tags, see decide.track_tag()."""
    if "edited" not in (rec.get("result"), rec.get("edit_result")):
        return None
    after = {t["sel"]: t for t in rec.get("after") or []}
    off = lambda e: decide.prop(e) in ("flag-default", decide.FORCED_FLAG) and not e[1] and after[e[0]]["pos"] in told["flags"]
    heads, out = edit_lines([e for e in rec.get("edits") or [] if not off(e)], after)
    if out:
        return f"{cap(and_list(heads))} changed", " ".join(out)


# The verb of each sentence of edit_lines(), as an edit that was made words it and as one that was not
VERBS = {"Turned": "turn", "Marked": "mark", "Wrote": "write", "Made": "make", "Changed": "change", "Tagged": "tag"}


def edit_lines(edits, after, done=True):
    """(the kinds, the sentences) of the track edits edits, see edit_change(). after is {selector: track} of the tracks
    as the edits leave them, see runner.flags(). With done False, each sentence says the edit was not made: "Couldn't
    tag the audio (track 1) as English.", see failed_edit()."""
    verb = (lambda w: w) if done else (lambda w: f"Couldn't {VERBS[w]}")
    name = lambda e, lang=True: track_name(after[e[0]]["pos"], after[e[0]]["lang"] if lang else "und", after[e[0]]["pos"][1:], after[e[0]])
    heads, out = [], []
    for prop, word, head in (("flag-default", "default", "default tracks"), (decide.FORCED_FLAG, "forced", "forced flag")):
        on, no = ([name(e) for e in edits if decide.prop(e) == prop and bool(e[1]) == v] for v in (True, False))
        parts = [f"on for {and_list(on)}"] * bool(on) + [f"off for {and_list(no)}"] * bool(no)
        if parts:
            heads.append(head + ("s" if head == "forced flag" and len(on + no) > 1 else ""))
            out.append(f'{verb("Turned")} the {word} flag {", and ".join(parts)}.')
    on, no = ([name(e) for e in edits if decide.prop(e) == decide.ORIGINAL_FLAG and e[1] == v] for v in (1, 0))
    out += [f'{verb("Marked")} {and_list(on)} as the original language.'] * bool(on) + \
        [f'{verb("Marked")} {and_list(no)} as not the original language.'] * bool(no)
    if on or no:
        heads.append("original language flag" + ("s" if len(on + no) > 1 else ""))
    if said := [name(e) for e in edits if decide.prop(e) == decide.COMMENTARY_FLAG]:
        out.append(f'{verb("Turned")} the commentary flag on for {and_list(said)}.')
        heads.append("commentary flag" + ("s" if len(said) > 1 else ""))
    tags = [e for e in edits if decide.prop(e) == decide.LANG_EDIT]
    # The old BCP 47 tag of each track with a LANG_IETF edit. Any other track had the BCP 47 tag of its legacy
    # language, so its legacy tag alone reads the same.
    ietf = {e[0]: e[2] for e in edits if decide.prop(e) == decide.LANG_IETF}
    for e in tags:
        legacy, now = lang_word(e[2]), lang_word(after[e[0]]["lang"])
        was = lang_word(decide.track_tag({"language": e[2], "language_ietf": ietf.get(e[0])}))   # the language before the edit
        out.append(f'{verb("Wrote")} the language tag of {name(e)} in its standard form.' if legacy == was == now else
                   f'{verb("Made")} the two language tags of {name(e)} agree.' if was == now else
                   f'{verb("Changed")} the language of {name(e, False)} from {was} to {bold(now)}.' if was else
                   f'{verb("Tagged")} {name(e, False)} as {bold(now)}.')
    if tags:
        heads.append("language tag" + ("s" if len(tags) > 1 else ""))
    return heads, out


def failed_edit(f):
    """The text of the edit finding, see process.after_edit(). It names each planned edit as not made, with each track
    by its place and the language the edit gives it, then the cause, see EDIT_ERRORS. "planned" holds the edits and
    "tracks" the tracks before them, see runner.flags(). The default tracks of a file that still opens follow when an
    edit was of a default flag, see after(). Only a run that wrote nothing says the original was not changed."""
    new = {e[0]: e[1] for e in f["planned"] if decide.prop(e) == decide.LANG_EDIT}
    tracks = {t["sel"]: dict(t, lang=new.get(t["sel"], t["lang"])) for t in f["tracks"]}
    why = SOME_MADE if f.get("some") and f["error"].startswith("VERIFY FAILED") else \
        next((v for k, v in EDIT_ERRORS.items() if f["error"].startswith(k)), cap(f["error"].rstrip(".")) + ".")
    now = after(f) if f.get("unread") or any(decide.prop(e) == "flag-default" for e in f["planned"]) else ""
    return " ".join(filter(None, [per_item(edit_lines(f["planned"], tracks, done=False)[1]), why, now]
                           + ([] if f.get("changed") else ["The original file was not changed."])))


def changes(rec):
    """(post name, title, text) of each change the run of rec made to its file that no finding of rec words: a
    conversion to MKV, a file repair, retimed subtitles and a track edit. A change whose name NOTIFICATION_POSTS leaves
    out is never built. A track edit keeps only the sentence kinds it lists, see wanted_edits(), and its name is the
    tuple of every kind. A dry run makes none. A change that a posted alert says already is left out, see said(). A
    text that fails gives (its name, None, a line that says so), so it posts nothing and the other changes still post."""
    told, out = said(rec), []
    for head, step, name in (("Converted to MKV", conversion_change, "convert"), ("File repaired", repair_change, "repair"),
                             ("Subtitles retimed", retime_change, "retime"), ("Tracks changed", edit_change, tuple(dict.fromkeys(EDIT_NAMES.values())))):
        if not config.wanted(name):
            continue
        try:
            got = step(dict(rec, edits=wanted_edits(rec.get("edits") or [])) if head == "Tracks changed" else rec, told)
        except Exception as ex:
            got = None, config.mask(f"{NO_TEXT}{head}: {type(ex).__name__}: {ex}")[:200]
        if got:
            out.append((name, *got))
    return out


def logfmt(pairs):
    """key=value pairs for Loki's logfmt parser. A value with a space or a quote is quoted. The app key is "arr", because
    Loki's app label already holds the syslog tag."""
    out = []
    for k, v in pairs:
        v = "" if v is None else str(v)
        out.append(f"{k}={json.dumps(v, ensure_ascii=False) if not v or re.search(r'[\s\"=]', v) else v}")
    return " ".join(out)


def render(rec, target, tense=None):
    """One output of the decision record rec, in tense, by default the tense of rec, see tense_of().

    log: the decision line, with the schema, the script and policy versions, the outcome code (other when rec has
    none), the seconds it took from rec["took"], and the text of each finding in alerts.
    logfmt: its one-line summary for syslog. Loki reads its keys, so they stay. A deep analysis line adds from, the job
    of the import that queued it. An error line ends with error, its result cut to 150 characters.
    embed: one Discord embed per finding.
    changes: (post name, Discord embed) of each fix and each change to the file whose name NOTIFICATION_POSTS lists,
    see wanted_fix() and changes(). A change whose text failed has the line that says so, in place of its embed.
    cli: the line of a backfill."""
    t = tense or tense_of(rec)
    if t not in TENSES:
        raise ValueError(f"no tense {t}")
    if target == "log":
        out = dict({k: v for k, v in rec.items() if k not in ("outcome", "took")}, schema=config.SCHEMA, version=config.VERSION,
                   policy=logs.policy_hash(), host=config.HOST, outcome=rec.get("outcome", "other"), took=rec.get("took"))
        if "findings" in rec:
            out["alerts"] = [alert_line(f, t, track_langs(rec)) for f in rec["findings"]]
        return out
    if target == "logfmt":   # an error adds its result, a line with no label names its file or its job, and job ties it to its queued line
        label = rec.get("label") or (os.path.basename(rec["path"]) if rec.get("path") else rec.get("job"))
        error = [("error", config.mask(rec.get("result") or "")[:150])] if rec.get("outcome") == "error" else []
        return config.mask(logfmt([("arr", rec.get("app")), ("source", rec.get("source")), ("outcome", rec.get("outcome", "other")),
                                   ("class", rec.get("class")), ("edits", len(rec.get("edits") or [])), ("reasons", ",".join(rec.get("reasons") or [])),
                                   ("alerts", ",".join(rec.get("alert_kinds") or [])), ("tmdb", rec.get("tmdb") or "not_asked"),
                                   ("label", label), ("id", rec.get("id")), ("job", rec.get("job"))]
                                  + ([("from", rec["from"])] if rec.get("from") else []) + error))
    if target == "embed":
        return [alert_embed(rec, f, t) for f in rec.get("findings") or []]
    if target == "changes":   # the fixes that the issue gate logs only keep their alert's words and color. A text that failed is its line.
        found = rec.get("findings") or []
        gone = any((f.get("action") or {}).get("code") in DELETED for f in found)   # the file is gone: only its re-grab posts
        fix = [wanted_fix(f) for f in found if fixes(f) and not posts(f, rec) and (f.get("action") or not gone)]
        return [(name, fix_post(rec, f, t)) for name, f in filter(None, fix)] + \
            ([] if gone else [(name, item_embed(rec, head, text, "green") if head else text) for name, head, text in changes(rec)])
    if target == "cli":
        return cli_line(rec, t)
    raise ValueError(f"no target {target}")


def edit_text(pos, edits):
    """A plan for a printed line: "a1 1->0, s1 flag-forced 1->0". pos maps a selector to the track position."""
    return ", ".join(f"{pos.get(e[0], e[0])} {e[3] + ' ' if len(e) > 3 else ''}{e[2]}->{e[1]}" for e in edits)


def remux_column(rec, t):
    """The subtitle remux of rec for a report column. A dry run says what --apply would do."""
    rm = rec.get("subremux") or {}
    if t == "done" or not rm.get("codes"):
        return rm.get("result") or ""
    return "--apply would remux" if "would_remux_subtitles" in rm["codes"] else "--apply would skip the remux"


def sub_text(rec, t):
    """The subtitle column of a backfill line: each checked track's verdict, overlaps and timing."""
    out = []
    for p, r in sorted((rec.get("subcheck") or {}).items()):
        laps = "/".join(f'{w["overlap"]:.0%}' for w in r.get("windows") or [])
        fix = (r.get("timing") or {}).get("fix")
        out.append(f'{p} {r["verdict"]}{" " + laps if laps else ""}' + (f' fix {fix["offset"]:+.2f} s {fix["rate"]}' if fix else "")
                   + ("" if r["verdict"] == "match" else f' ({r["why"]})')
                   + (f' (times stay: {(r.get("timing") or {}).get("why")})' if judge.still_off((rec.get("subjudge") or {}).get(p) or {"state": "unknown"}) else ""))
    out += [f'{k} flashes, {f["lengthened"]} of {f["cues"]} ends ' + ("need a fix, WebVTT: report only" if f.get("report_only") else "lengthened")
            for k, f in sorted((rec.get("flash") or {}).items())]
    out += [f'{k} garbled, {g["why"]}' + (f', {repair_how(g)}' if g.get("sidecar") else "") for k, g in sorted((rec.get("garbled") or {}).items())]
    out += [f'{e["name"]}: {e["action"]} {e["result"]}' for e in rec.get("sidecars") or []]
    out += [f'whole-file read of {", ".join(f["tracks"])} in {f["took"]} s' + (f', {f["why"]}' if f.get("why") else "") for f in [rec.get("full_read")] if f]
    r = remux_column(rec, t)[:150]
    return "; ".join(out) + (f" | {r}" if r else "")


def one_line(text):
    """text with each run of whitespace as one space, so a tool's error with a newline stays on its line, as the JSON
    error of mkvmerge for a file deleted during the run does, see checks.mkvmerge()."""
    return " ".join(text.split())


def cli_line(rec, t, head=None):
    """The line of a backfill for one file: the result, the label, the plan, then what the run heard, repaired, checked,
    forced and alerted. The result prints on one line, see one_line(). A line with an alert cuts the result at 60
    characters. head takes the place of the result and the label, see check_report()."""
    pos = {x["sel"]: x["pos"] for x in rec.get("before", [])}
    rp = rec.get("repack") or {}
    heard = ", ".join(f'{k} {v["lang"] or "no answer"}' for k, v in (rec.get("heard") or {}).items())
    hr = (rec.get("header_repair") or {}).get("result") or ""   # "header " leads only a result that does not name the header
    result = one_line(rec["result"])
    result = result[:60] if rec.get("findings") else result   # a failed conversion's ALERT repeats it to 200 characters, see process.conversion()
    return ((head or f'{result:<12} {rec.get("label")}') + (f" | {e}" if (e := edit_text(pos, rec.get("edits", []))) else "")
            + (" | heard " + heard if heard else "")
            + (" | " + ("" if "header" in hr.partition(":")[0] else "header ") + hr[:300] if hr else "")
            + (" | subtitles " + sub_text(rec, t) if rec.get("subcheck") or rec.get("flash") or rec.get("garbled") else "")
            + (" | forced, the proof refused: " + rp["forced"] if rp.get("forced") else "")
            + (" | not forced: " + rp["not_forced"] if rp.get("not_forced") else "")
            + (" | name forced: " + rp["forced_name"] if rp.get("forced_name") else "")
            + (" | " + "; ".join(rec["notes"]) if rec.get("notes") else "")
            + (" | ALERT " + "; ".join(alert_line(f, t, track_langs(rec)) for f in rec["findings"]) if rec.get("findings") else ""))


def check_report(rec, t):
    """The report of --check on one file: the label and the whole result on one line, then the rest of the line of a
    backfill, see cli_line(). The result of a converted file starts with "repacked". Then a conversion and where the original is, the
    checks that ran with a short result each, see check_ran(), and one line for each check the run left out, see
    cli.check()."""
    rp = rec.get("repack") or {}
    where = f' at {rp["new_path"]}' if rp.get("new_path") else ""
    kept = f', the original is kept at {rp["kept"]}' if rp.get("kept") else f', the original stays at {rp["old_path"]}' if rec.get("outside") and where else ""
    ran = check_ran(rec)
    return cli_line(rec, t, f'{rec.get("label")}: {"repacked, " if rp.get("new_size") else ""}{one_line(rec["result"])}') \
        + (f"\n  converted to Matroska{where}{kept}" if rp.get("new_size") else "") \
        + (f"\n  checked: {', '.join(ran)}" if ran else "") + "".join(f"\n  not checked: {x}" for x in rec.get("not_checked") or [])


def check_ran(rec):
    """The checks of an import that ran on the file of rec, each with a short result, as "audio clean" or "wrong
    content: language right, runtime right". The subtitle checks and the header repair have their own column in
    cli_line()."""
    found = lambda x: "a certain fault" if x.get("certain") else f'{len(x["doubts"])} doubt{"s" * (len(x["doubts"]) != 1)}' if x.get("doubts") else "clean"
    signals = (rec.get("evidence") or {}).get("signals") or []
    b = rec.get("burned_in") or {}
    return [f"{k} {found(rec[k])}" for k in ("audio", "video") if rec.get(k)] \
        + (["wrong content: " + ", ".join(f'{x["kind"]} {x["verdict"]}' for x in signals)] if signals else []) \
        + ([f'quick burned-in subtitle check {b["result"]}'] if b.get("result") not in (None, "skipped") else [])


def sub_time_report(rec, t):
    """The report of --sub-time on one file: its result, then one line per subtitle with its place or sidecar name,
    codec, language, role, method, verdict, offset and ratio, and action, then the whole-file timing of each subtitle
    and the segments it found off, its hearing, and the alerts."""
    rm, done = rec.get("subremux") or {}, {e["name"]: e for e in rec.get("sidecars") or []}
    pending = remux_column(rec, t)[:100]   # the action of a track the remux planned for
    tracks = {x["i"]: x for x in rm.get("tracks_before") or rec.get("tracks") or []}   # the places the check named
    stem = os.path.splitext(os.path.basename(rec["path"]))[0]
    tags = lambda n: n[len(stem) + 1:-4].lower().split(".")   # a sidecar's name gives its language and flags
    out = [f'{rec["result"][:80]} | {rec.get("label")} | {rec["path"]}']
    if rm.get("done") and rm.get("kept"):
        out.append(f'  original kept at {rm["kept"]}, {rm.get("kept_how") or "hard-linked"}')
    for p, r in [*(rec.get("subcheck") or {}).items(), *(rec.get("subtime") or {}).items()]:
        x, info = r.get("timing") or {}, tracks.get(p) or {}
        fix = x.get("fix")
        when = (f'{fix["offset"]:+.2f} s {fix["rate"]}' + (f', {x["kept"]} lines kept' if x.get("kept") else "")) if fix else "in time" if x.get("why") == "in time" else "-"
        if p in done:
            act = f'sidecar {done[p]["result"]}' + (f': {done[p]["left"]}' if done[p].get("left") else "") \
                + (f' ({done[p]["error"]})' if done[p].get("error") else "")   # see subtitles.sidecar_fix()
        elif p in (rm.get("remove") or []) or p in (rm.get("fixed") or []) or p in (rm.get("timed") or []):
            act = ("removed" if p in (rm.get("remove") or []) else "retimed" if p in (rm.get("fixed") or []) else "lines moved") if rm.get("done") else pending
        elif r["verdict"] == "mismatch":
            act = "flags off" if not r.get("held") else "none, held"
        elif (r.get("layout") or {}).get("verdict") == "mismatch":   # see subsync.LAYOUT_ACTION
            act = "alert only"
        elif r["verdict"] == "weak":
            act = "report only"
        else:
            act = "times stay" if judge.still_off((rec.get("subjudge") or {}).get(p) or {"state": "unknown"}) else "none"   # see judge.outcomes()
        why = ((x.get("why") if x and x.get("why") != "in time" else r.get("why")) or "") \
            + (f'; word check: {x["word_check"]}' if x.get("word_check") else "")   # see subtitles.sub_whole()
        verdict = r["verdict"] + (f' {r["score"]:.2f}' if r.get("score") is not None else "")
        method = ("words" + (f', a reference: {rec["references"][p]}' if p in (rec.get("references") or {}) else "")) if p not in (rec.get("subtime") or {}) \
            else f'reference {r["reference"]}' if r.get("reference") else "reference, none"
        if r.get("layout"):   # the speech layout judged it, as no reference fits it, see subtitles.sub_layout()
            lay = r["layout"]
            why, method = x["why"] if x and x.get("why") != "in time" else lay["why"], "speech layout"   # the times of layout_fix() give the why
            verdict = lay["verdict"] + (f' {lay["score"]:.2f}' if lay.get("score") is not None else "") \
                + (f', reference {r["reference"]} weak {r["score"]:.2f}' if r.get("reference") else "")
        lang, role = (info.get("lang"), info.get("role")) if info else (tags(p)[0], "sdh" if {"hi", "sdh", "cc"} & set(tags(p)) else "full")
        out.append(f'  {p} | {info.get("codec") or r.get("codec") or ("?" if info else "srt")} | {r.get("lang") or lang} | {r.get("role") or role}'
                   f' | {method} | {verdict} | {when} | {act} | {why}')
    for k, f in sorted((rec.get("flash") or {}).items()):
        act = "report only, WebVTT" if f.get("report_only") else f'sidecar {done[k]["result"]}' if k in done \
            else ("lengthened" if rm.get("done") else pending) if k in (rm.get("ended") or []) else "ends stay"
        out.append(f'  {k} | flash | median {f["median"]:.2f} s | {f["lengthened"]} of {f["cues"]} ends lengthened | {act} | first '
                   + ", ".join(f"{a:.3f} {o:.3f}->{n:.3f}" for a, o, n in f["first"]))
    for k, g in sorted((rec.get("garbled") or {}).items(), key=lambda x: int(x[0][1:])):
        act = ("repaired" if rm.get("done") else pending) if k in (rm.get("recoded") or []) else \
            (f'taken out, its bytes in {rm["stripped"][k]}' if rm.get("done") else pending) if k in (rm.get("stripped") or {}) else "none"
        out.append(f'  {k} | garbled | {repair_how(g)} | {g["lang"] or "-"} | {g["cut"]} of {g["cues"]} cues cut | {act} | {g["why"]}')
    for k, e in sorted((rec.get("whole") or {}).items()):   # the whole-file timing, see subtitles.sub_whole()
        planned = k in (rm.get("timed") or []) or k in done
        landed = (k in (rm.get("timed") or []) and rm.get("done")) or (done.get(k) or {}).get("result") == "retimed"
        verb = "moved" if landed else "would move" if planned and t == "planned" else "not moved"
        lag = f', lag {e["lag"]:+.2f} s' if e["lag"] is not None else ""
        scatter = f', scatter {e["scatter"]:.2f} s' + (" (live captions)" if e["live"] else "") if e["scatter"] is not None else ""
        out.append(f'  {k}: whole-file timing, {e["anchors"]} of {e["lines"]} lines anchored{lag}{scatter}, {judge.lines_moved(e)} lines {verb}'
                   + (f'; the hearing stopped: {"; ".join(e["stopped"])}' if e.get("stopped") else ""))
        out += [f'    {c["pass"]} segment, lines {c["first"]} to {c["last"]}, {c["anchors"]} anchors, rate {c["rate"]}, level {c["level"]:+.2f} s, '
                f'{c["far"]:.2f} s off: {"moves" if c["moves"] else "stays"}, {c["why"]}' for c in e["curve"] if c["far"] >= subsync.TIMING["move"]]
        out += [f'    still off: {x["last"] - x["first"] + 1} lines from {content.hms(x["at"])} to {content.hms(x["to"])} {x["late"]:+.2f} s'
                for x in (e["judge"]["off"] if landed or planned and t == "planned" else e["before"])]
    if rec.get("full_read"):
        f = rec["full_read"]
        out.append(f'  whole-file read of {", ".join(f["tracks"])}: {f["took"]} s, {f["cpu"]} CPU s' + (f'; {f["why"]}' if f.get("why") else ""))
    if rec.get("unindexed"):
        out.append(f'  not read: {", ".join(rec["unindexed"]["tracks"])}, {rec["unindexed"]["why"]}')
    if rec.get("speech"):   # the read of the speech layout check, see subtitles.sub_layout()
        f = rec["speech"]
        out.append(f'  speech read of audio track {f["audio"] + 1}: ' + (f["why"] if f.get("why") else "from the cache" if f.get("cached") else
                                                                       f'{f.get("cpu", 0)} CPU s, {f.get("took", 0)} s')
                   + (f'; speech onsets: {f["onsets"]["cpu"]} CPU s, {f["onsets"]["took"]} s' if f.get("onsets") else ""))
    for idx, f in sorted((rec.get("whole_facts") or {}).items()):   # the whole-file hearing, see subtitles.whole_heard()
        cost = "words from the cache" if not f["windows"] else f'{f["windows"]} new windows, {f["cpu"]} CPU s, {f["took"]} s'
        out.append(f'  whole-file hearing of audio track {idx + 1}: {cost}, {f["kept"]} windows from the cache' + "".join(f"; no words from {x}" for x in dict.fromkeys(f["failed"]))
                   + (f'; no speech spans: {f["speech"]["why"]}' if (f.get("speech") or {}).get("why") else "")
                   + "".join(f"; no speech onsets: {x}" for x in (f.get("onsets") or {}).get("onset_why") or []))
    out += [f"  ALERT {alert_line(f, t, track_langs(rec))}" for f in rec.get("findings") or []]
    return "\n".join(out)


def repair_how(g):
    """How a garbled track's text is read right, see subtitles.garbled_tracks()."""
    return "its own text" + (f', {g["filled"]} cut cue{"s" if g["filled"] > 1 else ""} from {g["sidecar"]}' if g.get("sidecar") else "")


def missed(rec):
    """Why a change that --sub-time --apply planned for the file of rec did not happen, or None: an error, a flag edit
    that failed or was not made, a header repair that failed, was skipped or was stopped, a stop before the writes of
    the run, a subtitle remux that failed or was skipped, or a sidecar left as it was."""
    rm, hr = rec.get("subremux") or {}, rec.get("header_repair") or {}
    if rec.get("outcome") in ("error", "edit_failed", "verify_failed", "hardlinked", "read_only"):
        return rec["result"][:200]
    if hr.get("code") in ("header_repair_failed", "header_repair_skipped") or hr.get("stopped"):
        return hr["result"][:200]
    if {"act", "after_edit"} & set(rec.get("not_run") or ()):   # a stop came before the writes of the run, see process.stop_line()
        return f'the run was stopped before {", ".join(rec["not_run"])}'[:200]
    if (rm.get("fixed") or rm.get("ended") or rm.get("timed") or rm.get("remove") or rm.get("recoded") or rm.get("stripped") or rm.get("covers")) \
            and not rm.get("done"):
        return rm.get("result", "the subtitle remux did not run")[:200]
    left = [e["name"] for e in rec.get("sidecars") or [] if e.get("result") == "left"]
    return f'the sidecar {", ".join(left)} stays as it was' if left else None
