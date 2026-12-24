# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""The decision log, its summary in syslog, and the Discord posts. report.py words them."""
import contextlib, datetime, hashlib, json, os, re, sqlite3, syslog, time, traceback, urllib.error, urllib.request

from . import apps, checks, config, decide, ff, health, report, runner, store


def trace(ex):
    """The trace of an error line: the four outermost frames, which reach the step of process.STEPS that raised, and the
    four nearest the line that raised. A line of dots stands for the frames between them."""
    tb, fmt = traceback.extract_tb(ex.__traceback__), traceback.format_list
    return "".join(fmt(tb) if len(tb) <= 8 else fmt(tb[:4]) + ["  ...\n"] + fmt(tb[-4:]))[:2400]


def log(rec):
    """One line in the decision log, in one O_APPEND write. The kernel appends each write whole, so the lines of the
    job processes, a backfill and a scan never interleave. Code never reads the log back, see log_facts(). Returns the
    time of the line."""
    now = datetime.datetime.now().astimezone()
    line = json.dumps(dict(time=now.isoformat(timespec="seconds"), instance=config.CFG.instance, **rec))
    fd = os.open(config.CFG.log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o666)
    try:
        os.write(fd, (config.mask(line) + "\n").encode())
    finally:
        os.close(fd)
    return log_facts(rec, now.replace(microsecond=0).timestamp())


def stop_line(line):
    """A plain line of ff.py in the decision log, as the one of ff.refused(). A log that does not write loses the line,
    and never the stop that wrote it."""
    with contextlib.suppress(OSError):
        log(dict(source="stop", result="warning", note=line, **({"job": config.JOB} if config.JOB else {})))


ff.SAY = stop_line


def log_facts(rec, at):
    """Keep in the store what the readers of the log need from its line rec of the time at: per path an editing line
    with no edited line after it, see checks.hook_edit_failed(), and per Plex section the time of the last analyze, see
    plex.after_analyze(). A store error loses the fact and never the caller, which expects an OSError at most. Returns
    at."""
    path = rec.get("path")
    with contextlib.suppress(sqlite3.Error):
        if path and rec.get("result") == "editing":
            store.put("editing", path, True, at)
        elif path and "edited" in (rec.get("result"), rec.get("edit_result")):
            store.drop("editing", path)
            store.drop(checks.EDIT_REFUSED, path)   # see checks.edit_unmade()
        if rec.get("plex_reason") in ("plex_analyze_sent", "plex_analyze_failed"):
            s = rec.get("section") or rec.get("plex_section")   # a line with no section counts for every section
            with store.tx():   # the latest time counts, as two processes may log out of order
                if at > store.get("plex-analyzed", "*" if s is None else str(s), 0.0):
                    store.put("plex-analyzed", "*" if s is None else str(s), at, at)
    return at


NO_STATUS = False   # True in a dry run of --check, which writes no status.json, see cli.check()


def status(key, code, detail="", touch=True):
    """Record one check for Zabbix in status.json, unless NO_STATUS. The time limit passes through. Any other failure
    logs a warning line and never stops the job, because the status file is a signal only."""
    if NO_STATUS:
        return
    try:
        _, note = health.record(config.CFG.state_dir, key, code, config.mask(detail or ""), touch=touch, flock=config.DEADLINE.lock)
    except TimeoutError:
        raise
    except Exception as ex:
        note = f"status.json: {type(ex).__name__}: {ex}"[:200]
    if note:
        try:
            log(dict(source="status", result="warning", note=config.mask(note)))
        except OSError:
            pass


def policy_hash():
    return hashlib.sha256(json.dumps(decide.POLICY, sort_keys=True).encode()).hexdigest()[:12] if decide.POLICY else None


def to_syslog(line):
    """One summary line to syslog. Under the listener it goes to stdout too, which is the container log."""
    syslog.openlog(config.CFG.name, 0, syslog.LOG_USER)
    syslog.syslog(syslog.LOG_INFO, line)
    if config.SERVE:
        print(line, flush=True)


# The fields of a decision line that the store keeps for the audit and for --force-convert, see store.decided()
KEPT_KEYS = ("app", "source", "apply", "outcome", "result", "edit_result", "label", "path", "class", "container", "abstain", "undecided",
             "invariants", "recheck", "heard", "original", "kids", "release", "ids", "tmdb", "edits", "edit_rules", "before", "repack",
             "header_repair", "alert_kinds", "alert_result", "deep", "rfc", "import_checks")


def decision(rec, started):
    """Write one decision line for a file the hook, a backfill or an audit looked at, then its one-line summary to syslog,
    see report.render(). The summary says tmdb=not_asked when the run asked TMDB nothing, as in a conversion backfill.
    The store keeps the KEPT_KEYS of the line, under no app for a file no app lists, see cli.check(), so no audit of an
    app counts it. A time read that ff.py refused since started, in this process or a child, makes the line an error
    that names it, as a caller may have caught the TimeRead (docs/design.md, "Time reads")."""
    if refused := ff.faults(started):
        # ponytail: a backfill with several worker threads errors each line written in the same span. A refusal is a
        # fault of a code path, so it shows on every file anyway. A per-job token through threads and children if not.
        rec = dict(rec, outcome="error", result=config.mask(f"error: TimeRead: {refused[0]}")[:300], ff_refused=refused[:5])
    rec = report.render(dict(rec, took=round(time.time() - started, 2)), "log")
    store.decided(log(rec), None if rec.get("outside") else rec.get("app"), rec.get("path"), config.mask(json.dumps({k: rec[k] for k in KEPT_KEYS if k in rec})))
    line = report.render(rec, "logfmt")
    to_syslog(line)
    return rec


def audio_summary(certain, doubts, samples):
    """The broken-audio verdict for the decision log, with the few numbers of each sample that decide it."""
    return {"certain": certain, "doubts": doubts, "samples": [{k: s.get(k) for k in ("at", "n", "max", "errors", "ran", "cut") + checks.AUDIO_MORE if k in s}
                                                            for s in samples]}


def track_log(ts):
    """The classification of every track, for the decision log. i is the track's position (a1, s3), and orig its Original
    language flag as the probe found it: 1, 0, or None when the file holds none."""
    return [{"i": t["pos"], "lang": t["lang"], "tag": t["tag"], "conf": t["conf"], "role": t["role"], "default": t["default"],
             "forced": t["forced_flag"], "sdh": t["sdh"], "ev": None if t["events"] is None else round(t["events"], 2), "ch": t["ch"],
             "codec": t["codec"], "name": t["title"], "heard": t.get("heard"), "orig": t.get("original")} for t in ts]


def app_name(app):
    return f'{apps.ARR[app].name} {config.CFG.instance}'


def page(rec):
    """The URL of the item of the decision line rec in its app, from the slug in its ids, or None, see apps.App.page()."""
    a = apps.ARR.get(rec.get("app"))
    return a.page((rec.get("ids") or {}).get("slug")) if a else None


EMBED_MAX = 5900   # Discord refuses an embed whose texts add up to more than 6000 characters


def embed(app, title, description, color, fields, footer=None):
    """A Discord embed: title, one or two sentences, the fields that have a value, a footer and a timestamp. A field is
    (name, value), or (name, value, True) for one that Discord shows beside the next. The description is in Discord
    markdown, with its bold spans and its lines, see report.markdown(). The field names and values have their markdown
    escaped too. The longest field values are cut until all texts fit under Discord's 6000-character limit. Each cut
    ends with "…", see report.clipped()."""
    e = {"title": title[:256], "description": report.clipped(report.markdown(description), 2000), "color": config.COLORS[color],
         "fields": [{"name": report.escaped(str(k))[:256], "value": report.clipped(report.escaped(str(v)), 1024), "inline": bool(i and i[0])}
                    for k, v, *i in fields if v],
         "footer": {"text": footer or f"{config.CFG.name} on {config.CFG.instance}, {app_name(app).split()[0]}"},
         "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    size = lambda: len(e["title"]) + len(e["description"]) + len(e["footer"]["text"]) + sum(len(f["name"]) + len(f["value"]) for f in e["fields"])
    while size() > EMBED_MAX:
        f = max(e["fields"], key=lambda f: len(f["value"]))
        f["value"] = report.clipped(f["value"], max(1, len(f["value"]) - (size() - EMBED_MAX)))
    return e


POST_TRIES = 4   # tries of one post while Discord answers 429. Several job processes may post at once, as for a season pack.
# Seconds of retry_after a post waits at most. Discord allows 5 posts per 2 seconds per webhook, so a longer wait comes
# from another limit, as after too many refused requests.
POST_WAIT = 10
QUIET_UNTIL = 0.0   # the time.monotonic() until which Discord asked this process for no posts, see post()
OFF_RESULT = "left out by NOTIFICATION_POSTS"   # what post() gives for a post whose name NOTIFICATION_POSTS leaves out


def post(app, name, emb):
    """One embed to DISCORD_WEBHOOK, as the app ("Radarr <INSTANCE>"). This is the one gate of NOTIFICATION_POSTS. A post
    whose name it leaves out sends nothing and gives OFF_RESULT, see config.wanted(). A 429 waits retry_after and tries
    again, up to POST_TRIES tries in all. A retry_after over POST_WAIT, or the last try, gives up. Every later post of
    this process then skips until the time Discord named, and its result says so. A wait ends at the job's time limit,
    which passes."""
    global QUIET_UNTIL
    if not config.wanted(name): return OFF_RESULT
    hook_url = config.CFG.discord_webhook
    if not hook_url: return "no webhook configured"
    if (left := QUIET_UNTIL - time.monotonic()) > 0:
        return f"skipped, Discord asked for no posts for {left:.0f} s more"
    body = json.loads(config.mask(json.dumps({"username": app_name(app), "embeds": [emb], "allowed_mentions": {"parse": []}})))
    try:
        for n in range(POST_TRIES):
            try:
                apps.http(hook_url, "POST", body)
                return "sent"
            except urllib.error.HTTPError as ex:   # Discord allows 5 posts per 2 seconds per webhook
                if ex.code != 429: raise
                wait = float(json.loads(ex.read() or b"{}").get("retry_after", 2))
                if wait > POST_WAIT or n == POST_TRIES - 1:
                    QUIET_UNTIL = time.monotonic() + wait
                    return f"failed: Discord asked for no posts for {wait:g} s"
                time.sleep(config.DEADLINE.bound(wait))
    except Exception as ex:
        return config.mask(f"failed: {type(ex).__name__}: {ex}")[:200]


DEEP_KINDS = ("submatch", "subtiming")   # the alert kinds the deep analysis checks again, see alert_findings()
HOLD_RESULT = "held for the deep analysis"   # what alert_findings() gives for an alert it holds
STOPPED_RESULT = "not posted, the run was stopped"   # what alert_findings() gives for a finding the stop caused
NO_MARKER = object()   # what alert() reads for a file, kind and size with no marker


def alert_findings(rec, size, held=None):
    """Post the findings of rec that report.posts() passes, one embed each, see report.alert_embed() and alert(). This is
    the one gate of the alerts. Returns what each finding gave, "log only" for one that stays in the decision log. A
    finding's "mark" keys its marker in place of its kind, so an alert of the whole-file check is not one the import
    sent for the same file, see alert().

    held is a list when the deep analysis of the file follows this import, see process.alerts(). A finding of
    DEEP_KINDS that would post then goes into held as its kind, size and embed, its reason as "why", see report.reason(),
    the subtitles it names as "keys", see report.named(), with the places its timing outcome left off as "spans", see
    report.named_spans(), and the places after the run of the tracks whose flags it says were turned off as "flags", see
    report.tells(). It gives HOLD_RESULT. The deep analysis posts what it still finds, or post_held() posts these when
    nothing judged those subtitles again, see runner.held_after(). An alert whose name NOTIFICATION_POSTS leaves out is
    never held, see report.post_name(). When NOTIFICATION_POSTS lists a name of config.CHANGES, a held finding keeps the
    change posts of what it says itself in "changes", see report.held_posts(): a removed track, a flag it says was
    turned off, and the conversion it names. The change posts of rec leave those out, see report.said(). held_changes()
    posts them when the held alert goes unposted, so each change posts once.

    A stop is the owner's own act. A finding that the stop caused gives STOPPED_RESULT, see stop_caused(). The decision
    line names it, and the next run of the file posts what it still finds. Every other finding posts as it would
    without the stop. A re-grab that acted before the stop is one, and no later run finds it again.

    When NOTIFICATION_POSTS lists a name of config.CHANGES, each change the run made to the file whose name it lists
    posts too, see report.render() "changes". They skip the marker of alert(), because a second run finds nothing left
    to change. rec["change_result"] says what each post gave. A change whose text fails posts nothing, and its line
    there says so. A failure must never cost the decision line. The job's time limit passes."""
    out = []
    for f, e in zip(rec["findings"], report.render(rec, "embed")):
        if not report.posts(f, rec):
            out.append("log only")
        elif runner.STOP["skipped"] and stop_caused(f, rec):
            out.append(STOPPED_RESULT)
        elif held is not None and f["kind"] in DEEP_KINDS and config.wanted(report.post_name(f)):
            changes = report.held_posts(rec, f, report.tense_of(rec)) if config.wanted(config.CHANGES) else []
            spans = report.named_spans(rec, f) if f["kind"] == "subtiming" else {}   # the places the deep analysis must hear again
            flags = sorted(report.tells(f, report.track_langs(rec, after=True))["flags"])   # the deep analysis says them again, see process.subtitle_checks()
            held.append({"kind": f["kind"], "size": size, "embed": e, "why": report.reason(f, rec), "keys": report.named(rec, f),
                         **({"changes": changes} if changes else {}), **({"spans": spans} if spans else {}), **({"flags": flags} if flags else {})})
            out.append(HOLD_RESULT)
        else:
            out.append(alert(rec["app"], report.post_name(f), marker(f, rec), rec["path"], size, e, report.reason(f, rec)))
    if config.wanted(config.CHANGES):
        try:
            rec["change_result"] = [post(rec["app"], name, e) if isinstance(e, dict) else e for name, e in report.render(rec, "changes")]
        except Exception as ex:
            rec["change_result"] = [config.mask(f"no text: {type(ex).__name__}: {ex}")[:200]]
    return out


def marker(f, rec):
    """The kind that keys the alert marker of finding f of rec, see alert(). A re-grab of report.REGRABS deleted its file,
    so the next copy of the item is a new download. That copy can land at the same path with the same size. So a re-grab
    keys on the app's file id too, or on the decision id when the record has no file id."""
    kind = f.get("mark", f["kind"])
    if (f.get("action") or {}).get("code") not in report.REGRABS:
        return kind
    return f'{kind}|regrab|{(rec.get("ids") or {}).get("file_id") or rec.get("id")}'


def stop_caused(f, rec):
    """Whether a stop caused finding f of rec, see runner.STOP["skipped"]: a re-grab or a restore that the stop kept
    from its step, see regrab.stop_action(), or a conversion whose remux the stop cut, see remux.Swap.stop()."""
    return bool((f.get("action") or {}).get("stopped") or (f["kind"] == "repack" and (rec.get("repack") or {}).get("stopped")))


def discord_test():
    """--test-discord: one short message to DISCORD_WEBHOOK. Returns (whether Discord took it, the line to print): its
    HTTP status, or the error. mask() hides the webhook in the error, and the path of any webhook goes too. A refusal
    names only the message and the code of Discord's JSON answer, because another server may echo the path, which holds
    the webhook's token."""
    hide = lambda text: re.sub(r"webhooks/[^\s'\"]+", "webhooks/<hidden>", config.mask(text))[:300]
    if not config.CFG.discord_webhook:
        return False, "DISCORD_WEBHOOK is not set, so no test message was sent."
    body = {"username": config.CFG.name, "content": f"Test message from {config.CFG.name} on {config.CFG.instance}.", "allowed_mentions": {"parse": []}}
    req = urllib.request.Request(config.CFG.discord_webhook, json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json", "User-Agent": "arr-media-guard"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return True, f"Discord took the test message: HTTP {r.status}."
    except urllib.error.HTTPError as ex:
        try:
            said = json.loads(ex.read()[:2000])
            said = f' {said["message"]} (code {said["code"]}).' if isinstance(said, dict) and {"message", "code"} <= set(said) else ""
        except ValueError:
            said = ""
        return False, hide(f"Discord refused the test message: HTTP {ex.code} {ex.reason}.{said}")
    except Exception as ex:
        return False, hide(f"The test message failed: {type(ex).__name__}: {ex}")


def alert(app, name, kind, path, size, emb, why=None):
    """Post the embed emb of the post name once per file, problem kind, size and reason. why is the reason, see
    report.reason(). A marker in the store remembers each one sent, with a hash of why. A rerun with the same reason gives
    "already sent". A new reason takes the place of the old one in the marker, and the embed posts. A marker of 2.23.1
    or older holds no reason. It counts as the same reason and takes this one, so an upgrade posts no old problem again.
    With no why, as for an alert that 2.23.1 held or a content alert of a run whose TMDB read failed, any marker
    counts. A failed post drops the marker only while it holds this reason. So a reason that another process put in
    stays, and the old reason may post once more. A post whose name NOTIFICATION_POSTS leaves out writes no marker, so
    the next one posts once the name is listed, see post()."""
    if not config.wanted(name): return OFF_RESULT
    mark, new = hashlib.sha1(f"{kind}|{path}|{size}".encode()).hexdigest(), None if why is None else hashlib.sha1(why.encode()).hexdigest()
    try:   # the marker is claimed before the post, so two job processes never send the same embed
        if not store.add("alert", mark, new):
            with store.tx():   # one lock over the read and the change of the reason
                old = store.get("alert", mark, NO_MARKER)
                if old is not NO_MARKER and (new is None or old in (None, new)):
                    if old is None and new:
                        store.put("alert", mark, new)
                    return "already sent"
                store.put("alert", mark, new)
    except (sqlite3.Error, OSError):   # a lost marker costs one repeated embed, never the decision line
        mark = None
    sent = None
    try:
        sent = post(app, name, emb)
    finally:
        if sent != "sent" and mark:   # a later run tries again, also after a stop during the post
            with ff.held_off(), contextlib.suppress(sqlite3.Error, OSError):   # the store's checks would raise the stop again
                store.drop("alert", mark, value=new)
    return sent


def post_held(app, path, held):
    """Post the alerts an import held for the deep analysis of path, see alert_findings(), each once per file, kind, size
    and reason, see alert(). A held alert is of DEEP_KINDS, so its kind is its post name. An alert that 2.23.1 held has
    no reason. Each embed takes the time of the post. Returns what each post gave."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    return [alert(app, h["kind"], h["kind"], path, h["size"], dict(h["embed"], timestamp=now), h.get("why")) for h in held]


def held_changes(app, held, why, flags=frozenset()):
    """Post the changes each held alert keeps, see alert_findings() and report.held_posts(), when the alert itself goes
    unposted. A flag edit whose tracks are all in flags posts nothing, because a posted alert of the deep analysis says
    those flags already. Returns one entry per held alert: why, and what each of its change posts gave. A change whose
    text failed posts nothing. A change that 2.20.1 held has no name, so it posts when NOTIFICATION_POSTS lists any name
    of config.CHANGES."""
    now = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    post_one = lambda c: "said by the deep analysis" if c.get("flags") and set(c["flags"]) <= set(flags) else \
        post(app, c.get("name", config.CHANGES), dict(c["post"], timestamp=now)) if isinstance(c["post"], dict) else c["post"]
    return [f'{why}, change {", ".join(post_one(c) for c in h["changes"])}' if h.get("changes") else why for h in held]


# The nightly audit's problems in plain words, per code of cli.audit()
UNDECIDED = {"untagged_may_be_original": "couldn't decide which audio should play first, because an untagged track may be the original language",
             "original_missing_bare_tag": "couldn't decide which audio should play first, because no track is in the original language",
             "sparse_full_title": "couldn't decide which subtitles should be on",
             "dense_forced_flag_english_only": "couldn't decide whether the forced English subtitles should be on"}
DROPPED = {"inv_audio_not_policy_target": "the wrong audio language would play first",
           "inv_audio_default_count": "the wrong number of audio tracks would play by default",
           "inv_extra_default": "a commentary or extra track would play by default",
           "inv_full_english_subtitle_on": "full English subtitles would stay on under English audio",
           "inv_only_english_subtitle_off": "the only English subtitles would be off"}
BROKEN = {"inv_audio_not_policy_target": "the wrong audio language plays first",
          "inv_audio_default_count": "the wrong number of audio tracks plays by default",
          "inv_extra_default": "a commentary or extra track plays by default",
          "inv_full_english_subtitle_on": "full English subtitles stay on under English audio",
          "inv_only_english_subtitle_off": "the only English subtitles are off"}
SKIPPED = {"header_repair_failed": "the file repair failed", "header_repair_skipped": "the file repair was skipped",
           "repack_failed": "the conversion to MKV failed", "repack_source_changed": "the app changed the file during the conversion to MKV",
           "repack_hardlinked": "the conversion to MKV was skipped, because the file has another hard link",
           "repack_no_keep": "the conversion to MKV was skipped, because the original couldn't be kept",
           "repack_score_refused": "the conversion to MKV was skipped, because the new name could lower its custom format score",
           "repack_too_big": "the conversion to MKV was skipped, because the file is over the size limit for a conversion",
           "repack_low_space": "the conversion to MKV was skipped, because the disk didn't have enough free space",
           "repack_name_taken": "the conversion to MKV was skipped, because another file already has the .mkv name",
           "repack_unreadable": "the conversion to MKV was skipped, because the file couldn't be read",
           "repack_app_refused": "the conversion to MKV was skipped, because the app doesn't list this file, or the file is outside the movie or series folder",
           "repack_parse_refused": "the conversion to MKV was skipped, because Sonarr couldn't match the new name, or a file beside it, to this episode",
           "repack_no_captions": "the conversion to MKV was skipped, because a closed caption track gave no text",
           "not_matroska": "the file isn't MKV, so its tracks weren't changed"}
AUDIT_CHARS = 1950   # the characters of the file list, under the 2000 that embed() keeps of a description


def audit_problem(what, r):
    """A problem that the nightly audit found in the decision line r, in plain words. what is its code, see cli.audit()."""
    code = what.partition(":")[2]
    if what == "undecided":
        return UNDECIDED.get(r.get("abstain"), "couldn't decide which tracks should play first")
    if what == "dropped":
        return "a planned track change wasn't made, because then " + report.and_list(DROPPED.get(c, c) for c in r.get("invariants") or [code])
    if what.startswith("broken:"):
        return f"after the change, {BROKEN.get(code, code)}"
    if what == "repair":
        return SKIPPED.get((r.get("header_repair") or {}).get("code"), "the file repair failed")
    if what == "convert":
        return SKIPPED.get(r.get("outcome"), "the conversion to MKV was skipped")
    if what == "error":   # the check as an alert names it, and the reason from the line's result
        check, why = report.CHECKS.get(r.get("source"), "check").lower(), (r.get("result") or "").removeprefix("error: ")
        return f"the {check} ran out of time" if why.startswith("OutOfTime:") else f"the {check} failed: {report.tool_error(why, r.get('path'), 200)}"
    return {"reprobe": "the file couldn't be read again for the check", "further": "a check after the change still finds tracks to change"}[what]


def audit_files(seen):
    """The files of the nightly audit's open problems, see cli.audit(). seen holds (the problem code, its decision line).
    Returns one (label, its problems in plain words, the URL of its item or None) per file, by label. The label is the
    first one that the file's lines in seen hold. A file whose lines hold none gives its file name, as the syslog line
    does, see report.render(). An import that failed before it read its item has none. A line without a path counts
    as the file of its label, keyed by ("label", label) as in cli.open_problem(). The URL comes from the slug a decision
    line of the file holds, see page()."""
    files = {}
    for what, r in seen:
        f = files.setdefault(r.get("path") or ("label", r.get("label")), {"label": None, "url": None, "problems": []})
        f["label"] = f["label"] or r.get("label")
        f["url"] = f["url"] or page(r)
        f["problems"].append(audit_problem(what, r))
    return sorted(((f["label"] or os.path.basename(p), report.and_list(dict.fromkeys(f["problems"])), f["url"]) for p, f in files.items()),
                  key=lambda x: x[:2])


def audit_embed(app, title, files, tmdb):
    """The nightly audit post, which cli.audit() sends only when a file has an open problem. One line per file of
    audit_files(), "<label>: <problems>". The label links to the item's page in the app when the URL is known. The lines
    past AUDIT_CHARS become "and N more". The footer names the host, and TMDB only when it had trouble that day, see
    content.tmdb_day_status()."""
    body = []
    for k, (label, text, url) in enumerate(files):
        label = report.glued(label)   # a plain label breaks no line at a full stop either, see markdown()
        shown = report.link(label, url, app)
        line = f"{report.bold(label) if shown == label else shown}: {report.glued(text)}"   # one line per file, see markdown()
        if sum(len(report.markdown(x)) + 1 for x in body + [line]) > AUDIT_CHARS:
            body.append(f"and {len(files) - k} more")
            break
        body.append(line)
    trouble = "TMDB rejected the key" if tmdb == "key broken" else f"TMDB didn't answer {tmdb.removeprefix('unavailable ')}" \
        if tmdb.startswith("unavailable") else None
    return embed(app, title, "\n".join(body), "amber", [], " · ".join(x for x in (trouble, f"{config.CFG.name} on {config.CFG.instance}") if x))
