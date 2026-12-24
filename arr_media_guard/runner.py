# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""The queue, the worker, the job processes and the file lock. hook() is the Custom Script entry."""
import collections, contextlib, dataclasses, datetime, fcntl, hashlib, http.client, json, os, re, select, shutil, signal, sqlite3, sys, tempfile, time, types, urllib.error, urllib.parse, urllib.request, uuid

from . import apps, checks, cli, config, content, convert, decide, ff, gate, judge, logs, plex, process, proof, regrab, remux, report, store, subsync, subtitles, vault


def gated(f, op, wait=config.DEADLINE):
    """flock f with op, after the gate (lock.gate). A taker holds the gate only while it waits for f. So an edit that
    waits holds the gate, no new scan file starts, and the edit waits only for the files in flight. Linux flock gives
    a waiting LOCK_EX no preference, so without the gate a stream of shared scan locks could keep an edit out. wait is
    the content.Deadline of both waits, the job's by default. The lock of f goes first, because a taker that waited at
    the gate with f locked would deadlock with an edit that holds the gate and waits for f."""
    fcntl.flock(f, fcntl.LOCK_UN)   # an unlock of a file with no lock does nothing
    with open(os.path.join(config.CFG.state_dir, "lock.gate"), "w") as gate:
        wait.lock(gate, fcntl.LOCK_EX)
        wait.lock(f, op)
    return f


def locked(shared=False, wait=config.DEADLINE):
    """The one lock every hook run and every backfill file takes, so two edits never touch a file at once. A scan takes
    it shared, so its workers read side by side, and an edit waits for them. wait is as in gated()."""
    # ponytail: one global lock, per-path locks if imports queue behind it
    return gated(open(os.path.join(config.CFG.state_dir, "lock"), "w"), fcntl.LOCK_SH if shared else fcntl.LOCK_EX, wait)


def file_key(st):
    """The inode, size and mtime of the stat st. Two stats with the same file_key describe one file with no change between them."""
    return st.st_ino, st.st_size, st.st_mtime_ns


def mark_key(st):
    """file_key() of the stat st as a list, the key of a file mark of the store: damaged(), muted() and vault.kept_of().
    A new file gets a new mtime, so a new file at the path has another key, also when the file system gives it the
    inode number of the old file and it has the same size. A chmod, a chown and a hard link keep the key, so a mark
    stays through a download client's unlink and a permissions job. A mark is stored by the path, so a rename or a move
    by the app drops it. Each write of AMG's own moves the marks, see carry_marks(). A new file with the same size, the
    reused inode number and the same mtime in ns keeps the marks, as when the app sets the file date of a same-size
    copy to the air date of the old one."""
    return list(file_key(st))


def keep_second(path, st, key=None):
    """Give the file at path, which a write of AMG's own made from the file of the stat st, a mtime in the whole second
    of st's mtime, with the sub-second part of its own mtime. Returns file_key() of the file now, or None when path
    holds another file. key is the file_key() of the file that a swap puts at path, see remux.Swap.check(). Without key
    the write was in place, so the file must still have the inode of st. Another file, as an import meanwhile, keeps
    its times.

    Sonarr and Radarr with Change File Date on set the mtime of a file to its air date on each rescan. AMG asks for a
    rescan after a remux, and the app rescans on its own refresh too. Sonarr changes a file whose whole second differs
    from the air date, and Radarr one whose day differs. The written file has the second of the original, so the app
    changes nothing, and the marks of the file stay. The sub-second part is new, so file_key() and every cache by path,
    size and mtime see the write. When the new mtime would be st's, as on a file system that keeps whole seconds only,
    the write's own mtime stays. A share that refuses the times of a file of another owner leaves it too."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return None
    try:
        now = os.fstat(fd)
        if (file_key(now) != tuple(key)) if key else now.st_ino != st.st_ino:
            return None
        want = st.st_mtime_ns // 10**9 * 10**9 + now.st_mtime_ns % 10**9
        if want not in (now.st_mtime_ns, st.st_mtime_ns):
            with contextlib.suppress(OSError):
                os.utime(fd, ns=(now.st_atime_ns, want))
                if os.fstat(fd).st_mtime_ns == st.st_mtime_ns:   # the file system cut the sub-second part
                    os.utime(fd, ns=(now.st_atime_ns, now.st_mtime_ns))
        return file_key(os.fstat(fd))
    finally:
        os.close(fd)


def carry_marks(path, before, proven=None, marks=None):
    """Move the file marks of path, see mark_key(), from before, its stat before a change of AMG's own, to its stat
    now, and return that stat. marks names the store's ns of the marks, all three by default. Only a mark that matched
    before moves. Another mark stays as it is, as one that a whole-file check put after the change. proven is the
    file_key() of the file that a swap put at path, see remux.Swap.check(). Without proven the change was in place, so
    the file must still have the inode of before. A file the app imported meanwhile gets no mark, and the call returns
    None. A store that does not read moves nothing.

    The queued and claimed jobs of path whose key names the inode of before take the key of now. A remux gives the file
    a new inode, so a job that ran before the change still runs after it, see deep_replaced()."""
    try:
        now = os.stat(path)
    except OSError:
        return None
    if (list(file_key(now)) != list(proven)) if proven else now.st_ino != before.st_ino:
        return None
    with contextlib.suppress(sqlite3.Error):
        for ns in marks or (DAMAGED, MUTED, vault.WROTE):
            if (m := store.get(ns, path)) and m.get("key") == mark_key(before):
                store.put(ns, path, dict(m, key=mark_key(now)))
        with store.tx():   # an import that queues a job of path meanwhile keeps its own key
            for name in (deep_name(path), whole_name(path), burn_name(path)):
                for raw, claimed in store.read("SELECT job, claimed FROM jobs WHERE name = ?", name):
                    if ((job := json.loads(raw)).get("key") or [None])[0] == before.st_ino:
                        put_job(name, dict(job, key=mark_key(now)), claimed)
    return now


def digest(x):
    """A short sha256 of x as JSON. A plan row holds what a write will write as one, see process.writes()."""
    return hashlib.sha256(json.dumps(x, sort_keys=True, default=str).encode()).hexdigest()[:16]


class Replan(Exception):
    """A job process found its file or its download changed after its checks. run_job() runs the job again with the
    file lock exclusive from the start, as HOOK_WORKERS 1 does."""


def same_file(path, st, step="the checks", during="since"):
    """Raise Replan when the file at path is gone since step, or is not the file the stat st describes any more."""
    try:
        now = os.stat(path)
    except FileNotFoundError:
        raise Replan(f"the file is gone since {step}") from None
    if file_key(now) != file_key(st):
        raise Replan(f"the file changed {during} {step}")


def exclusive(lock, path, st, name, job, unit):
    """Trade the shared file lock of a job process for the exclusive one, before an edit or a re-grab. flock cannot
    upgrade a lock in one step, so the shared lock goes first. It goes before wait_turn(), so an older job that waits
    for the exclusive lock can take it. wait_turn() first lets the older jobs of the same download finish. Then the
    file must still be the one st describes, the stat the checks started from, and the download's re-grab unit must
    still be unit, the one the job read before its checks. Raises Replan when either changed, so no edit or re-grab
    rests on a stale read. The wait has LOCK_WAIT of its own, and the job keeps the time it had left."""
    fcntl.flock(lock, fcntl.LOCK_UN)
    with config.DEADLINE.paused() as left:
        wait = content.Deadline(config.LOCK_WAIT, f"gave up after waiting {config.LOCK_WAIT} seconds for the exclusive lock")
        wait_turn(name, job)
        gated(lock, fcntl.LOCK_EX, wait)
    if left is None:   # a job has a limit after the wait, even when an OutOfTime ended its own and a handler took it
        config.DEADLINE.start(config.BUDGET)
    same_file(path, st)
    if download_unit(job) != unit:
        raise Replan("a re-grab of its download ran since the checks")


def reshared(lock, path, st):
    """Take the file lock shared again after a step that ran without it, the hearing in process(). A running time limit
    stops while it waits, as in exclusive(). Raises Replan when the file is not the one st describes any more, so the
    checks after the hearing never read a file an edit changed meanwhile."""
    with config.DEADLINE.paused() as left:   # a backfill has no limit, so its wait has none
        why = f"gave up after waiting {config.LOCK_WAIT} seconds for the lock after the hearing"
        gated(lock, fcntl.LOCK_SH, content.Deadline(config.LOCK_WAIT, why) if left else config.DEADLINE)
    same_file(path, st, "the hearing", "during")


def download_unit(job):
    """The re-grab unit of the job's download in the store, {} when there is none: {"time", "failed", "deleted": [file
    ids], "clean": [file ids], "kind"}. kind is audio, content, video or damage, the fault the unit was checked for. A
    unit from before kinds existed is audio. A unit keys on the instance too, because two instances can grab one torrent
    under one download id."""
    return store.get("unit", f"{job.get('app')}|{job.get('download_id') or ''}", {})


def wait_turn(name, job):
    """Wait while an older job of the same download is claimed, not settled, and its job process runs, see settle(). An
    unsettled job may still re-grab, so a younger job takes its exclusive step only after every re-grab of an older one.
    Its exclusive() then sees the unit changed and runs again, the way one worker would run it after the older job.
    Only older jobs are waited for, and a job settles before it waits, so no two jobs wait on each other. A job put back
    in the queue after a crash is not waited for. Neither is a claimed job whose process is gone, as when its requeue
    failed or its coordinator died. That one gets a warning line, once. After LOCK_WAIT it goes on."""
    if not job.get("download_id"):
        return
    end, gone = time.monotonic() + config.LOCK_WAIT, set()
    while time.monotonic() < end:
        older = False
        for n, raw in store.read("SELECT name, job FROM jobs WHERE claimed = 1 AND settled = 0 AND name < ? ORDER BY name", name):
            with contextlib.suppress(ValueError, AttributeError):
                if json.loads(raw).get("download_id") != job["download_id"]:
                    continue
                if job_alive(n):
                    older = True
                elif n not in gone:
                    gone.add(n)
                    logs.log(dict(source="hook", job=name, result="warning", note=f"the older job {n} of this download is claimed, but no job "
                             "process runs it, so this job goes on without waiting for it"))
        if not older:
            return
        select.select([], [], [], 0.5)   # a real wait. The tests fake time.sleep.
        ff.check_stop()


def job_alive(name):
    """Whether the job process of the claimed job name runs. The coordinator stores its pid right after the fork,
    before it claims the next job, so a younger job of the download always finds it."""
    # ponytail: a pid the kernel reused reads as alive, and the waiter then waits up to LOCK_WAIT as before
    rows = store.read("SELECT pid FROM jobs WHERE name = ? AND claimed = 1", name)
    return bool(rows) and convert.job_alive_pid(rows[0][0])


def settle(name, on=True):
    """Mark a claimed job settled: it re-grabs nothing more, so younger jobs of its download need not wait for it. A
    re-run unsettles it first, because the re-run may re-grab. The mark goes with the job."""
    with contextlib.suppress(sqlite3.Error):
        store.write("UPDATE jobs SET settled = ? WHERE name = ? AND claimed = 1", int(on), name)


STOP = ff.STOP   # the stop of this process, see ff.on_stop()


class Stopped(BaseException):
    """A write that refuse() stops before it starts. It is no Exception, so the handler of a failed step never takes it
    for a failure."""


def stop_asked():
    """Whether a stop was asked, see STOP. The caller then leaves its step out, so it marks the run as one that a stop
    cut, STOP["skipped"]. docker stop gives a job process 60 seconds before SIGKILL, and a remux or a check can take
    minutes. process.process() asks before each step, and regrab.regrab() before its second check."""
    if STOP["asked"] or STOP["skipped"]:
        STOP["skipped"] = True
        return True
    return False


def refuse():
    """Raise Stopped once a stop was asked, see stop_asked(). no_stop() and remux.Swap.start() call it, so no remux,
    conversion, mkvpropedit or re-grab starts after a stop. The file in flight still writes its decision line, and the
    run or the job ends soon after."""
    if stop_asked():
        raise Stopped("the run was stopped")


def pass_stop():
    """Hand the stop that a remux.Swap recorded to the handler that the process runs after the Swap, see
    remux.Swap.stop(). Returns True when that handler only asks. A job process that has written then ends its run with
    its decision line, and a backfill ends after the file, see cli.backfill_files(). A job process that has not
    written keeps the stop, and raise_term() raises it. So does a process with no handler of its own, as --check, which
    keeps Python's Ctrl+C handler and SIGTERM at its default."""
    sig = STOP["term"]
    handler = signal.getsignal(sig) if sig else None
    if callable(handler) and handler is not signal.default_int_handler:
        STOP["term"] = None
        handler(sig, None)
        return not STOP["term"]
    return False


def raise_term():
    """Raise a stop that cuts the step, see ff.on_stop(), before a write. A stop that a process with no handler of its
    own kept from its layout repair raises here too, see process.relayout()."""
    if STOP["kept"]:
        STOP["term"], STOP["kept"] = STOP["kept"], None
    ff.check_stop()


@contextlib.contextmanager
def no_stop():
    """SIGTERM and SIGINT wait while mkvpropedit runs or a re-grab changes the app. A child inherits the blocked
    signals, so a stop that signals every process never cuts mkvpropedit mid-write. Ctrl+C in a terminal signals the
    whole foreground process group. The one-file worker then stops once the block ends: CPython runs the SIGINT
    handler inside pthread_sigmask(), so a Ctrl+C raises right after the write. A job process ends the write first on
    SIGTERM, see ff.on_stop(). A stop that cut the step before the block raises here, before the write. A stop that
    only asked raises Stopped here, see refuse(), also one whose handler ran inside pthread_sigmask()."""
    raise_term()
    old = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
    try:
        refuse()
        STOP["held"] = True   # a SIGTERM in a job process now ends the write first, see ff.on_stop()
        raise_term()   # a stop that another thread of the job took before held
        yield
    finally:
        signal.pthread_sigmask(signal.SIG_SETMASK, old)


def flags(j, original=None):
    """The flags and roles of the tracks of j for the edit record. original is the item's original language, so a lyrics
    track keeps its role, see decide.classify()."""
    return [dict({k: t[k] for k in ("pos", "sel", "lang", "title", "default", "role", "original")}, forced=t["flagged"])
            for t in decide.classify(j, original=original)]


def queue_dir():
    """The folder of the job files that the hook writes when the store does not take a job, see queue_job()."""
    return os.path.join(config.CFG.state_dir, "queue")


def adopt():
    """Move the job files of queue_dir() into the queue of the store. A job that is there stays. A half-written one that
    a killed hook left goes after an hour."""
    with contextlib.suppress(FileNotFoundError):
        for n in sorted(os.listdir(queue_dir())):
            f = os.path.join(queue_dir(), n)
            with contextlib.suppress(FileNotFoundError, sqlite3.Error):   # another worker took it, or the store is busy and the next look takes it
                if not n.startswith("."):
                    with open(f) as fh:
                        store.write("INSERT OR IGNORE INTO jobs (name, at, job) VALUES (?, ?, ?)", n, os.path.getmtime(f), fh.read())
                    os.remove(f)
                elif time.time() - os.path.getmtime(f) > 3600:
                    os.remove(f)


def queued():
    """Import job names, oldest first. The name starts with the enqueue time in nanoseconds. A job put back for a later
    try waits until that time, see retry(), so it never holds up the jobs behind it, and no worker runs for it before
    then. The job files of queue_dir() join the queue first."""
    adopt()
    return [n for n, in store.read("SELECT name FROM jobs WHERE claimed = 0 AND due <= ? AND name NOT LIKE 'deep-analysis-%' ORDER BY name",
                                   time.time_ns())]


BACKFILL = """instr(job, '"backfill": ')"""   # SQL that is above 0 for a job a backfill queued, see deep_analysis_queued()
LATER = """instr(job, '"from": "deep-analysis-')"""   # SQL that is above 0 for a job that a backfill job queued, see queue_after()
RECHECK = """instr(job, '"recheck": ')"""   # SQL that is above 0 for a recheck, see queue_rechecks()


def deep_analysis_queued():
    """The names of the jobs of the background queue: the burn-in jobs, see burn_name(), then the deep analyses of
    imports, then the rechecks, see deep_name(), then the jobs a backfill queued with the whole-file checks those jobs
    queued, then the deep analyses those jobs queued. A burn-in job is short and may change what plays, and a deep
    analysis goes before the rechecks, so a new import's jobs wait behind no batch of rechecks or of a backfill. In each
    group the whole-file check jobs, see whole_name(), go first. So the whole-file check of a file of a backfill runs
    before the next file of the backfill, and the full reads spread over the batch. A subtitle remux of a deep analysis
    replaces the file, which drops the whole-file check, and mkvmerge leaves the zeros out. Then each kind runs the one queued longest ago
    first. json.dumps() writes a key as "recheck": with a space, and a value that holds the word escapes its quotes, so
    the test matches the key alone, on any SQLite. A deep analysis that a backfill job queued names that job, a job of
    this queue, in "from". A new import of the path replaces it with its own, which has none."""
    return [n for n, in store.read("SELECT name FROM jobs WHERE claimed = 0 AND name LIKE 'deep-analysis-%' "
                                   f"ORDER BY name NOT LIKE '{BURN_PREFIX}%', {LATER} > 0 AND name NOT LIKE '{WHOLE_PREFIX}%', "
                                   f"{BACKFILL} > 0 OR {LATER} > 0, {RECHECK} > 0, name NOT LIKE '{WHOLE_PREFIX}%', at, name")]


def backfill_jobs():
    """(the jobs of the background queue, how many of them are from a backfill, how many of them a backfill queued), the
    jobs that wait or run. A job from a backfill is a job a backfill queued, or a job that such a job queued in turn,
    see queue_after(). A recheck queues none. A job of an import names the import's job in "from", so it does not count."""
    return store.read(f"SELECT count(*), coalesce(sum({BACKFILL} > 0 OR {LATER} > 0), 0), coalesce(sum({BACKFILL} > 0), 0) "
                      "FROM jobs WHERE name LIKE 'deep-analysis-%'")[0]


def drop_backfill(app=None):
    """Drop the jobs that a backfill queued, of the instance app or of every instance. A job names its instance first,
    see queue_listed(). A job that runs goes on until it ends, and it does not come back. Its row stays, marked
    dropped, so it still counts in its slot, see lid.YIELD, and its end or its requeue() removes it. A job of the path
    that an import queued since stays, and so do the jobs that a backfill job queued, see queue_after(). Returns the
    count."""
    head, which = '{"app": %s, ' % json.dumps(app), f"{BACKFILL} > 0 AND (? OR instr(job, ?) = 1)"
    with store.tx():
        return store.write(f"UPDATE jobs SET dropped = 1 WHERE claimed = 1 AND dropped = 0 AND {which}", app is None, head).rowcount + \
            store.write(f"DELETE FROM jobs WHERE claimed = 0 AND {which}", app is None, head).rowcount


def job_of(name, claimed=False):
    """The job name of the queue, or of the claimed jobs."""
    row = store.read("SELECT job FROM jobs WHERE name = ? AND claimed = ?", name, int(claimed))
    if not row:
        raise FileNotFoundError(f"the job {name} is gone")
    return json.loads(row[0][0])


def claim(name):
    """Claim the queued job name for a job process, see coordinate(). One change of the store does it, so of two
    workers one alone gets the job. The claim clears a yielding mark that an older AMG left on the row. False when it is
    gone or claimed, or when it is a job of the background queue and the queue is paused. The claim reads the pause in
    the same change, so no job of the background queue starts after pause() ends, see cli.wait_background()."""
    return store.write("UPDATE OR IGNORE jobs SET claimed = 1, yielding = 0 WHERE name = ? AND claimed = 0 AND NOT (name LIKE 'deep-analysis-%' "
                       "AND EXISTS (SELECT 1 FROM kv WHERE ns = 'mark' AND key = ?))", name, PAUSED).rowcount == 1


PAUSED = "queue-paused"   # the key in the store's ns "mark" while --queue --pause holds the background queue


def paused():
    """Whether --queue --pause holds the background queue. A store with no such row, as one of an older AMG, is not
    paused."""
    return store.get("mark", PAUSED) is not None


def pause(on):
    """Hold the background queue, or with on False start it again. The row stays in the store, so the pause stays
    across a restart. A job that runs ends as it would, and the imports run. Returns whether the state changed."""
    with store.tx():
        if paused() == on:
            return False
        if on:
            store.put("mark", PAUSED, True)
        else:
            store.drop("mark", PAUSED)
    return True


def put_job(name, job, claimed=False):
    store.write("UPDATE jobs SET job = ? WHERE name = ? AND claimed = ?", json.dumps(job), name, int(claimed))


def drop_job(name, claimed=False):
    if claimed and STOP["skipped"]:   # a stop cut the job, so it stays claimed and goes back, see job_process()
        return
    store.write("DELETE FROM jobs WHERE name = ? AND claimed = ?", name, int(claimed))


def deep_wanted(rec):
    """Whether the import of the decision record rec queues the deep analysis of its file: SUBTITLES is deep, and the
    Matroska file holds a subtitle track or has an .srt beside it."""
    path = rec.get("path")
    return bool(config.CFG.subtitles == "deep" and path and path.lower().endswith(".mkv") and os.path.exists(path)
                and (any(t["i"].startswith("s") for t in rec.get("tracks") or []) or subtitles.side_stats(path)))


def queue_deep_analysis(job, rec, inputs, held=None, audited=None):
    """Queue the deep analysis of the file an import job checked (docs/design.md, "Subtitle match"), when
    deep_wanted(rec). The job carries inputs, the decision inputs of the import: its label, original language,
    runtime, Plex lookup, kids flag, metadata context and release name. So the deep analysis asks no app and decides as
    the import did. The job is named by the path, so a newer import of the path replaces a queued one. The job holds
    the file_key() of the file the import left, see deep_replaced(). It names the import's job in "from", and it keeps
    held, the alerts the import held for it, see process.alerts() and held_after(). audited is the plan its writes
    follow, see deep_analysis(). Returns its name, or None."""
    if not deep_wanted(rec):
        return None
    path, ids, name = rec["path"], rec.get("ids") or {}, deep_name(rec["path"])
    store.write("INSERT OR REPLACE INTO jobs (name, at, job) VALUES (?, ?, ?)", name, time.time(),
                json.dumps(dict(app=job.get("app"), path=path, ids=ids, inputs=inputs, time=time.time(), key=file_key(os.stat(path)),
                                **({"from": rec["job"]} if rec.get("job") else {}), **({"held": held} if held else {}),
                                **({"audited": audited} if audited is not None else {}))))
    return name


JUDGED = ("match", "fit", "mismatch")   # the verdicts that judge a subtitle, as subtitles.sub_found() reads them


def judged(rec, keys):
    """Whether the run of rec judged each subtitle of keys, see logs.alert_findings(): its words or where its lines show
    gave one of JUDGED. A failed hearing gives unknown, and a missing language model gives no verdict at all."""
    seen = lambda k: {**(rec.get("subcheck") or {}), **(rec.get("subtime") or {})}.get(k) or {}
    return bool(keys) and all({seen(k).get("verdict"), (seen(k).get("layout") or {}).get("verdict")} & set(JUDGED) for k in keys)


def times_judged(rec, k, spans=()):
    """Whether the run of rec judged the times of subtitle k again, for a held timing alert, see held_after(). The timing
    judge gave it an outcome other than unknown, see judge.outcomes(), and the run heard each place of spans again,
    [[from, to]] seconds that the import's outcome left off, see judge.heard_again(). That outcome posts itself when
    lines are still off. A subtitle that does not match the audio is judged by that, and its own alert says so. When
    the whole-file timing judged nothing, as when its hearing stopped part way, the outcome is unknown, and the held
    alert posts."""
    r = {**(rec.get("subcheck") or {}), **(rec.get("subtime") or {})}.get(k) or {}
    if r.get("verdict") == "mismatch":
        return True
    o = (rec.get("subjudge") or {}).get(k) or {}
    return o.get("state", "unknown") != "unknown" and all(judge.heard_again(rec, k, lo, hi) for lo, hi in spans or ())


def remuxed(rec):
    """The subtitles that a finished subtitle remux or a sidecar step of the run of rec retimed, moved to their speech
    or took out, by their place before that remux, see process.subtitle_checks() and process.after_edit(). The remux
    takes out a track that does not match and one stripped as garbled. The sidecar step moves away a sidecar that does
    not match and renames a garbled one. A stripped track and a renamed garbled sidecar post their unreadable notice.
    A removed track, a moved sidecar and a retime are fixes, so they post only as a change whose name
    NOTIFICATION_POSTS lists, see report.posts(). Longer ends and a repaired text fix no timing and no mismatch, so they leave a held alert to
    post. A sidecar whose only change was longer ends also gets the result "retimed", so a sidecar counts as retimed
    only with the action "retime"."""
    rm = rec.get("subremux") or {}
    done = [p for k in ("fixed", "timed", "removed", "stripped") for p in rm.get(k) or []] if rm.get("done") else []
    return set(done) | {e["name"] for e in rec.get("sidecars") or []
                        if e.get("result") in ("moved", "renamed") or e.get("result") == "retimed" and e.get("action") == "retime"}


def app_file(job):
    """Where the app lists the file of the deep analysis job now, asked by its file id, see moved(): (the new path, None,
    False) after a rename or a move, else (None, why, whether the app said it no longer has the file). Raises when the
    app cannot be asked, as for a job with no file id."""
    ids = job.get("ids") or {}
    if not ids.get("file_id"):
        raise LookupError("the job has no file id to ask the app about")
    return moved(job["app"], {"file_id": ids["file_id"], "owner": ids.get("app_id"), "episode_ids": ids.get("episode_ids"), "path": job["path"]})[:3]


def gone_for_good(job, rec):
    """Whether the file of the deep analysis job of the record rec is gone for good: the app replaced it at its path, or
    the app says it no longer has it, see moved(). A file the app moved, one it lists where this container does not see
    it, as at the same missing path while a mount is down, and an app that does not answer, are not."""
    if rec.get("outcome") == "file_replaced" or rec.get("app_said") == "gone":
        return True
    try:
        return rec.get("outcome") == "file_gone" and app_file(job)[2]
    except Exception:
        return False


def held_after(job, rec):
    """What became of the alerts the import held for the deep analysis job, see queue_deep_analysis(), as the decision
    record rec of the job ends, one entry each. A job whose file is gone for good drops them, see gone_for_good(), and
    so does a job that dropped itself because its file is damaged, see damaged(). A job
    that settled each subtitle a held alert names posts what it still found in its place. A subtitle is settled when the
    run judged it, see judged(), and for a held timing alert judged its times again too, see times_judged(). A subtitle
    that the remux or the sidecar step retimed or took out is settled for any outcome, see remuxed(), also before an
    error. Verdicts reach rec only when the run reached its alerts. A job that a stop cut goes back to the queue with its
    held alerts, so only its next run gets here. A dropped alert still posts the changes it keeps, see
    logs.held_changes(). A flag edit that a posted alert of the job says already posts nothing. An alert whose name
    NOTIFICATION_POSTS leaves out posts nothing, so it says nothing. Every other held alert
    posts now, because nothing settled one of its subtitles. That is an error before the remux, a failed hearing, a word
    check that timed nothing, SUBTITLES off, or a file the app moved during the run, or one the app lists where this
    container does not see it."""
    app, out = job["app"], []
    if rec.get("outcome") in ("file_gone", "file_replaced") and gone_for_good(job, rec):
        return logs.held_changes(app, job["held"], "dropped with the file")
    if rec.get("outcome") == "file_damaged":   # the Damaged file alert of the whole-file check said it, see whole_act()
        return logs.held_changes(app, job["held"], "dropped, the file is damaged")
    said = set().union(*(report.tells(f, report.track_langs(rec))["flags"] for f in rec.get("findings") or []
                         if report.posts(f, rec) and config.wanted(report.post_name(f))))
    fixed, error = remuxed(rec), rec.get("outcome") == "error"
    for h in job["held"]:
        timed = lambda k: h["kind"] != "subtiming" or times_judged(rec, k, (h.get("spans") or {}).get(k))   # the times judged too
        # only a run that reached its alerts holds verdicts, see process.STEPS
        if h.get("keys") and all(k in fixed or judged(rec, [k]) and timed(k) for k in h["keys"]):
            out += logs.held_changes(app, [h], "fixed before the error" if error else "checked again", said)
        else:
            out += logs.post_held(app, job["path"], [h])
    return out


BURN_PREFIX = "deep-analysis-burnin-"   # the name of a burn-in job starts with the background queue's, see burn_name()
GRAB_KEYS = ("owner", "file_id", "episode_ids", "download_id", "deleted", "recycled", "release", "check")   # the import job's fields a re-grab reads


def burn_name(path):
    """The name of the burn-in job of path, see burn_in(). It starts as the name of a deep analysis job does, so every
    rule of the background queue holds for it: it waits while an import waits, shares the BACKGROUND_WORKERS places
    with the deep analyses and rechecks, and yields to an import. A newer import of the path replaces a queued one."""
    return f"{BURN_PREFIX}{hashlib.sha1(path.encode()).hexdigest()[:16]}.json"


def queue_burn_in(job, rec, inputs, audited=None):
    """Queue the burn-in job of the file an import job checked, when the quick check of the import flagged it or could
    not tell, see process.quick_check(). As a deep analysis job, it carries inputs, the decision inputs of the import
    with its process.plan_inputs() in "plan", the file_key() of the file the import left, and the import's job in "from". It also carries the audio track the
    quick check read, and in "grab" the fields of the import job that a re-grab reads, see
    regrab.regrab(). audited is the plan its mute follows, see burn_act(). Returns its name, or None. A file that is gone
    raises OSError."""
    b, path = rec.get("burned_in") or {}, rec.get("path")
    if b.get("result") not in ("flagged", "unsure"):
        return None
    name = burn_name(path)
    store.write("INSERT OR REPLACE INTO jobs (name, at, job) VALUES (?, ?, ?)", name, time.time(), json.dumps(dict(
        app=job.get("app"), path=path, ids=rec.get("ids") or {}, inputs=inputs, time=time.time(), key=file_key(os.stat(path)), audio=b.get("audio"),
        quick=b["result"], grab={k: job.get(k) for k in GRAB_KEYS}, **({"from": rec["job"]} if rec.get("job") else {}),
        **({"audited": audited} if audited is not None else {}))))
    return name


WHOLE_PREFIX = "deep-analysis-whole-"   # the name of a whole-file check job, see whole_name()


def whole_name(path):
    """The name of the whole-file check job of path, see whole_job(). It starts as the name of a deep analysis job
    does, so every rule of the background queue holds for it, as for a burn-in job, see burn_name()."""
    return f"{WHOLE_PREFIX}{hashlib.sha1(path.encode()).hexdigest()[:16]}.json"


def whole_plan(rec):
    """The fields of the whole-file check of the file of the decision record rec of an import, see whole_act(), or None
    when the import's own video check was certain, or its re-grab deleted the file. A file at the path then is gone, or
    is an old file a restore put back. A conversion, a header repair or a subtitle remux of the import wrote the file
    again with mkvmerge or ffmpeg, which read past damage and leave its zeros out. remux names the first of them, and
    original is the file it kept, the file of the download. Only the first one's kept file holds what the download
    gave. gap is the place of the one blank gap that the import's video check found and its alert named."""
    v = rec.get("video") or {}
    deleted = any((f.get("action") or {}).get("code") in report.DELETED for f in rec.get("findings") or [])
    if v.get("certain") or deleted or not os.path.exists(rec["path"]):
        return None
    steps = (("conversion", "repacked" in (rec.get("reasons") or []), rec.get("repack")),
             ("header repair", (rec.get("header_repair") or {}).get("code") in config.REPAIRED, rec.get("header_repair")),
             ("subtitle remux", (rec.get("subremux") or {}).get("done"), rec.get("subremux")))
    what, info = next(((w, i or {}) for w, ran, i in steps if ran), (None, {}))
    hits = [] if (v.get("zeros") or {}).get("pcm") else (v.get("zeros") or {}).get("hits") or []   # with PCM audio no hit alerted
    return dict(path=rec["path"], **({"remux": what} if what else {}), **({"original": info["kept"]} if info.get("kept") else {}),
                **({"gap": hits[0]} if len(hits) == 1 else {}))


def queue_whole(job, rec, inputs):
    """Queue the whole-file check job of the file an import job checked, see whole_plan(). As a burn-in job, it carries
    inputs, the decision inputs of the import, the file_key() of the file the import left, the import's job in "from",
    and in "grab" the fields of the import job that a re-grab reads. A newer import of the path replaces a queued one.
    Returns its name, or None. A file that is gone raises OSError."""
    plan = whole_plan(rec)
    if not plan:
        return None
    name = whole_name(rec["path"])
    store.write("INSERT OR REPLACE INTO jobs (name, at, job) VALUES (?, ?, ?)", name, time.time(), json.dumps(dict(
        plan, app=job.get("app"), ids=rec.get("ids") or {}, inputs=inputs, time=time.time(), key=file_key(os.stat(rec["path"])),
        grab={k: job.get(k) for k in GRAB_KEYS}, **({"from": rec["job"]} if rec.get("job") else {}))))
    return name


def deep_name(path):
    """The name of the job of the background queue for path, a deep analysis or a recheck. The worker runs a job of
    this name only while no import waits, BACKGROUND_WORKERS at a time, see next_jobs()."""
    return f"deep-analysis-{hashlib.sha1(path.encode()).hexdigest()[:16]}.json"


def queue_listed(app, f, info, **extra):
    """Queue a job of the background queue for the file record f of App.library(), with its info: (label, original
    language, runtime, Plex lookup, kids, metadata context). The job carries them as its inputs, so it asks no app
    when it runs, as the deep analysis of an import. extra goes into the job, as recheck, see queue_rechecks(), or
    backfill, see cli.backfill_queue(). A job of the path that waits or runs stays, so a second pass queues no double.
    Returns 1 when it queued the job, else 0. A file that is gone raises OSError."""
    label, original, runtime, want, kids, item = info
    item = {k: v for k, v in (item or {}).items() if k != "episodes"}   # a series' episodes serve only the title check
    job = dict(app=app, path=f["path"], ids=cli.file_ids(f, want, item), time=time.time(), key=file_key(os.stat(f["path"])), **extra,
               inputs=dict(label=label, original=original, runtime=runtime, want=want, kids=kids, ctx=item, release=f.get("sceneName") or ""))
    name = deep_name(f["path"])
    return store.write("INSERT INTO jobs (name, at, job) SELECT ?, ?, ? WHERE NOT EXISTS (SELECT 1 FROM jobs WHERE name = ?)",
                       name, time.time(), json.dumps(job), name).rowcount


def queue_rechecks():
    """Queue a recheck job for each file whose saved subtitle result a newer check can fix, see subtitles.sub_stale(),
    once per version of the code. RECHECK_ON_UPDATE false or SUBTITLES off queues nothing. A recheck is a job of the
    background queue, as a deep analysis is, so imports and then deep analyses go first. The
    job takes the inputs of its item from the app now, as --sub-check does. A job of the path that waits or runs
    already stays. The mark of the version goes in only after every app answered. So after a stop or a failure part
    way, the next start or nightly audit queues the rest. One line on stdout and in the decision log gives the count,
    or the failure. With nothing queued and nothing failed it writes none. It raises only OutOfTime, the job's time
    limit. Returns the count, or None when nothing ran."""
    if not config.CFG.recheck_on_update or config.CFG.subtitles == "off":
        return None
    n, failed = 0, []
    try:
        if store.get("mark", "recheck") == config.VERSION:
            return None
        for app, paths in sorted(subtitles.sub_stale().items()):
            try:
                found = apps.ARR[app].library(apps.arr(app, apps.ARR[app].kind), paths=list(paths))[0]
            except Exception:
                failed.append(apps.ARR[app].name)
                continue
            for f, info in found:
                if f.get("path") not in paths:   # a Radarr movie whose movieFile names the path, while movieFileId names another file
                    continue
                with contextlib.suppress(OSError):
                    n += queue_listed(app, f, info, recheck=paths[f["path"]])
        text = (f"this version can improve the subtitle check of {n} file{'s' if n != 1 else ''} checked before. "
                f"{'They wait' if n != 1 else 'It waits'} in the background queue for a recheck.") if n else ""
        if failed:
            text += f" {report.and_list(failed)} did not answer, so the next start or nightly audit asks again."
        else:   # only once every app answered, so a stop or a failure part way queues the rest next time
            store.put("mark", "recheck", config.VERSION)
    except Exception as ex:
        failed, text = [True], config.mask(f"the recheck after an update did not run, so the next start or nightly audit tries again: "
                                           f"{type(ex).__name__}: {ex}")[:300]
    text = text.strip()
    if not text:   # nothing to recheck, and nothing failed
        return n
    print(f"arr-media-guard: recheck: {text}", flush=True)
    with contextlib.suppress(OSError):
        logs.log(dict(source="recheck", result="warning" if failed else "queued", queued=n, note=text))
    return n


def deep_replaced(job):
    """The outcome and result of a deep analysis job that drops itself, or None. It drops when the file at its path is
    gone, or has another inode than its key names, as after an upgrade, whose import queues a deep analysis of its own.
    An edit in place keeps the inode, and the job goes on, because no new import queues another one. A remux of AMG's
    own gives the stored jobs of the path the key of its file, see carry_marks(). A new file on the reused inode number
    of the old one passes, see docs/design.md, "How it runs". A job queued before jobs held a key checks only that the
    file is there."""
    try:
        now = os.stat(job["path"])
    except FileNotFoundError:
        return dict(outcome="file_gone", result="dropped, the file is gone")
    if job.get("key") and job["key"][0] != now.st_ino:
        return dict(outcome="file_replaced", result="dropped, another file replaced it since its import")
    return None


def follow(name, job, claimed, rec):
    """(the job, how it drops or None) of the job name of the background queue, see deep_replaced(). A rename or a move
    of the app queues no new import, so a job whose file is gone asks the app where it is, see app_file(). A moved file
    gives the job its new path and key, in the store too, so a yield keeps them, and a file_moved line. rec takes the
    new path. claimed is as in deep_analysis()."""
    drop = deep_replaced(job)
    if drop and drop["outcome"] == "file_gone":
        try:
            new, why, gone = app_file(job)
        except Exception as ex:
            new, why, gone = None, config.mask(f"the app was not asked where the file is: {type(ex).__name__}: {ex}")[:300], False
        if new:
            logs.log(dict(source=rec["source"], app=job["app"], job=name, result="file_moved", old_path=job["path"], path=new))
            job, drop = dict(job, path=new, key=file_key(os.stat(new))), None
            put_job(name, job, claimed)
            rec["path"] = new
        else:
            drop.update(note=why, **({"app_said": "gone"} if gone else {}))
    return job, drop


def background(name, pending, claimed=False):
    """Run the job name of the background queue: a burn-in job, see burn_in(), a whole-file check, see whole_job(),
    else a deep analysis, a recheck or a job a backfill queued, see deep_analysis()."""
    run = burn_in if name.startswith(BURN_PREFIX) else whole_job if name.startswith(WHOLE_PREFIX) else deep_analysis
    return run(name, pending, claimed)


def queue_after(name, job, rec, run, inputs, deep=True, audited=None):
    """Queue the jobs that an import queues after process() ran on its file with run, the process.Ctx: the deep
    analysis, unless deep is False, the burn-in job and the whole-file check. inputs are the decision inputs of the
    import. When no deep analysis queued, the alerts that run held for it post now, so none is lost. deep False says
    that a saved deep analysis of the file still holds, see subtitles.sub_cached(). It judged those subtitles, so the
    held alerts count as checked again. Only their change posts go out, see logs.held_changes().
    See run_job(). A job that a stop cut queues nothing, as it goes back to the queue, see drop_job(). Its next run
    queues them. audited holds the plans of a queued --check's row for the deep analysis and the burn-in job, see
    deep_analysis(). Each job keeps its plan in "audited", an empty one too, so a job the dry run planned none for
    writes nothing."""
    if STOP["skipped"]:
        return
    held, queued = run and run.held, None   # the alerts the import held for the deep analysis, see process.alerts()
    if "tracks" in rec:   # process() ran: the deep analysis of the file, docs/design.md, "Subtitle match", its burn-in job and its whole-file check
        with contextlib.suppress(OSError, sqlite3.Error):
            queued = deep and queue_deep_analysis(job, rec, inputs, held, **({"audited": audited["deep"]} if audited else {}))
        for what, put in (("the burned-in subtitle check", lambda: queue_burn_in(job, rec, dict(inputs, plan=process.plan_inputs(run)),
                                                                                  **({"audited": audited["burn_in"]} if audited else {}))),
                          ("the whole-file check", lambda: queue_whole(job, rec, inputs))):
            try:
                put()
            except (OSError, sqlite3.Error) as ex:   # a busy store, or the file went
                with contextlib.suppress(OSError):
                    logs.log(dict(source="hook", app=rec.get("app"), job=name, path=rec.get("path"), result="warning",
                                  note=config.mask(f"{what} of the file did not queue: {type(ex).__name__}: {ex}")[:300]))
    if held and not queued:   # a held alert is never lost
        with contextlib.suppress(OSError):
            said = logs.post_held(rec["app"], rec["path"], held) if deep else logs.held_changes(rec["app"], held, "checked again")
            logs.log(dict(source=rec.get("source", "hook"), app=rec.get("app"), job=name, path=rec.get("path"), held_result=said,
                          result="warning" if deep else "checked again",
                          note="the deep analysis of the file did not queue, so the alerts held for it " +
                          ("posted now" if deep else "count as checked again, because its saved result still holds")))


def burn_in(name, pending, claimed=False):
    """One burn-in job (docs/design.md, "Burned-in subtitles"): the full burned-in subtitle check of the file of an
    import whose quick check flagged it or could not tell, see queue_burn_in(), and what BURNED_IN does with the
    verdict, see burn_act(). It runs in the background queue, ahead of the deep analyses, see deep_analysis_queued().
    It follows a rename or a move of its file, and drops itself when the file is gone or replaced, as a deep analysis
    does, see follow(). It drops itself at BURNED_IN off, and when the check is not installed. Its reads take no file
    lock, so no import waits for them. It yields when an import waits in the queue, and goes back to its queue then, as
    a deep analysis does. Its decision line has source burn_in."""
    def act(job, rec):
        why = process.burn_ready()
        if config.CFG.burned_in == "off":   # turned off after the job was queued
            return dict(rec, outcome="burned_in_off", result="dropped, BURNED_IN is off")
        if why:
            return dict(rec, outcome="burned_in_skipped", result=f"dropped, {why}")
        with gate.armed(job["path"]) if "audited" in job else contextlib.nullcontext():   # a follow-up of a queued plan, see queue_after()
            return burn_act(name, job, rec, pending, claimed)
    follow_up(name, pending, claimed, "burn_in", act)


def follow_up(name, pending, claimed, source, act):
    """Run the job name of the background queue that an import queues beside its deep analysis, a burn-in job or a
    whole-file check, with source for its decision line. act(job, rec) runs its check and returns the line. The job
    follows a rename or a move of its file, and drops itself when the file is gone or replaced, see follow(). A
    yield puts it back in its queue. An error is its line, unless the app replaced or removed the file meanwhile. A
    file the job changed gets a Plex analyze."""
    started, rec, job = time.time(), dict(id=uuid.uuid4().hex[:12], source=source, job=name), {}
    try:
        job = job_of(name, claimed)
        got = job.get("inputs") or {}
        rec.update(app=job["app"], path=job["path"], apply=True, ids=job.get("ids") or {}, label=got.get("label") or os.path.basename(job["path"]))
        job, drop = follow(name, job, claimed, rec)
        rec = dict(rec, **drop) if drop else act(job, rec)
    except subtitles.Yielded as ex:
        logs.log(dict(rec, result="yielded", note=str(ex)))
        if claimed:   # back to the background queue, unless a newer import queued the path again meanwhile
            requeue(name)
        return
    except Exception as ex:   # record it and go on: a background job never stops the worker
        if isinstance(ex, subsync.Broken):   # only a run with AMG_INVARIANTS=1 raises one, and a test run must see it
            raise
        if job.get("path") and (drop := deep_replaced(job)):   # the app replaced or removed the file during the run
            rec.update(drop, note=config.mask(f"{type(ex).__name__}: {ex}")[:300])
        else:
            rec.update(outcome="error", result=config.mask(f"error: {type(ex).__name__}: {ex}")[:500], trace=logs.trace(ex))
    if job.get("from"):   # the import job that queued it, so a reader can match the two lines
        rec["from"] = job["from"]
    if job.get("time"):   # the time of its queue, as on a deep analysis line
        rec["queued"] = datetime.datetime.fromtimestamp(job["time"]).astimezone().isoformat(timespec="seconds")   # as logs.log() writes "time"
    rec = logs.decision(rec, started)
    want = (job.get("inputs") or {}).get("want")
    if want and os.path.exists(rec.get("path") or "") and process.changed(rec):
        pending.append(plex.plex_after(rec["app"], source, rec, want))
    drop_job(name, claimed)


def whole_job(name, pending, claimed=False):
    """One whole-file check job (docs/design.md, "Whole-file check"), see whole_act(), queued by queue_whole(). It
    runs in the background queue, after the burn-in jobs and before the deep analyses of its group, see
    deep_analysis_queued(). Its reads take no file lock, so no import waits for them. It yields when an import waits
    and starts both passes again on its next run. Its decision line has source whole_file."""
    follow_up(name, pending, claimed, "whole_file", lambda job, rec: whole_act(name, job, rec, pending))


def whole_act(name, job, rec, pending, post=True):
    """The whole-file check of the job name, see checks.whole_check(), and what REGRAB does with its verdict. It reads
    the kept original of the import's remux while it exists, see whole_plan(), else the file. rec["whole"] names the
    file it read in "file", and "remux" says the import remuxed it. A certain verdict re-grabs the job's file alone, as
    an import's re-grab would, with the cap, the kept copies and the restore of regrab.regrab(). Every other file of the
    download has a job of its own. The lock is exclusive for the re-grab, and the second check measures the runs that
    count again then, see regrab.whole_probe(). A doubt only alerts. The one blank gap that the import's alert named
    logs only. The audio doubt of decide.whole_verdict() and decide.audio_sampled() alerts as kind audio when no video
    doubt posts beside it, and logs only when it does not post. A file that changed during the scan gets no verdict,
    see same_file(). The zero runs of a file with PCM audio that the read pass did not confirm are logged in the note
    only, see decide.whole_verdict().

    --check runs it with no name and check in grab, see cli.whole_later(). It then never yields, and its re-grab
    only says what an import would do, so it takes no lock. A job a backfill queued gives check in grab too. post False
    keeps the alert off Discord.

    When the read pass found video errors, the video streams of the file it read get a second read, the read of the
    original that a subtitle remux runs, see proof.source_read(). rec["whole"]["reread"] holds its time. When that read
    fails with a DAMAGE message too, the file is damaged. A Damaged file alert then takes the place of the video doubt,
    and the file re-grabs as a damaged source, under REGRAB=damage, with a third read as the second check of regrab().
    That read runs before the lock, so no import waits for it. An apply that keeps the file marks it, see damage_mark(),
    so no later step retimes or rewrites its subtitles or sidecars, see process.after_edit(). When the second read
    passes, the video doubt stands. A file marked damaged before, as by the subtitle remux of its import,
    see process.write(), gets no second Damaged file alert and no second re-grab, and its line logs the damage."""
    app, grab, original = job["app"], dict(job.get("grab") or {}, app=job["app"], path=job["path"]), job.get("original")
    path = original if original and os.path.exists(original) else job["path"]
    st = os.stat(path)
    certain, zero, more, fields = checks.whole_check(path, deep_waits if name else lambda: None)
    fields = dict(fields, file=path, **({"remux": job["remux"]} if job.get("remux") else {}),
                  **({"original_gone": original} if original and path != original else {}))
    rec = dict(rec, whole=fields)
    try:   # a file that shrank or was replaced during the scan gives no verdict, so no stale doubt posts
        same_file(path, st, "the whole-file check", "during")
    except Replan as ex:
        return dict(rec, outcome="file_changed", result=f"dropped, {ex}")
    count, size = fields["zeros"]["count"], fields["size"]
    said = job.get("gap") is not None and len(count) == 1 and count[0][0] / size - decide.NEAR <= job["gap"] <= count[0][1] / size + decide.NEAR
    shown = more if said else zero + more   # the video doubts that post
    heard = fields["audio"]["doubts"] if fields.get("audio") else []   # the audio doubts, see decide.whole_verdict()
    posts = shown + (heard if heard and fields["audio"]["posts"] else [])
    rec["whole"].update(certain=certain, doubts=zero + more + heard)
    notes, left = [], len(fields["zeros"]["runs"]) - len(count)   # the runs of a file with PCM audio that the read pass did not confirm
    if left:
        notes.append(f"{left} zero run{'s' if left != 1 else ''} in a file with PCM audio, where the read pass found no error, logged only")
    ff = fields["ffmpeg"]
    if ff.get("tail") and (ff.get("tail_errors") or all(w == "end" for w in ff.get("when") or [None])) and not certain and not more:
        notes.append(f"the read pass errors after the last Cluster come from the {ff['tail']} bytes past the Segment end, which the header repair removes")
    if (fields["ffmpeg"].get("ran") is False or "skipped" in fields["ffmpeg"]) and not certain:
        notes.append("the read pass " + ("could not open the file" if "skipped" not in fields["ffmpeg"] else fields["ffmpeg"]["skipped"]) +
                     ", so only the zero scan judged it")
    if notes:
        rec["note"] = "; ".join(notes)
    damage, asked = None, {"read": "ffmpeg", "kind": "video"}
    if more and (ff.get("kinds") or {}).get("video"):   # video errors: read the video again, as a subtitle remux reads it
        t0 = time.monotonic()
        damage = proof.source_read(asked, path, None)
        rec["whole"]["reread"] = dict(took=round(time.monotonic() - t0, 1), **({"damage": damage} if damage else {}))
    f = None
    if certain:
        f = {"kind": "video", "certain": certain, "mark": "whole"}
        with contextlib.nullcontext() if grab.get("check") else locked():   # a re-grab deletes the file
            if drop := deep_replaced(job):
                return dict(rec, **drop)
            f["action"] = dict(regrab.regrab(app, grab, "zero-filled", regrab.whole_probe(path, count, rec["whole"]), "video", alone=True), kind="video")
        code = f["action"]["code"]
        rec = regrab.restore_log(dict(rec, outcome="corrupt_video", regrab=code, result=f"corrupt video: {certain}, re-grab {code}"), grab, pending, app)
    elif damage and (said := damaged(job["path"])):   # the Damaged file alert of an earlier run said it, see process.write()
        rec.update(outcome="damaged_source", result=f"damaged source: {damage['fault']}, marked damaged before: {said['fault']}")
    elif damage:
        f = {"kind": "damage", "fault": damage["fault"], "line": damage["line"], "doubts": more, "mark": "whole"}
        # The second check of regrab() reads the whole video of the file the check read, as whole_probe() does. It runs
        # here, before the lock, so no import waits for it, and deep_replaced() under the lock catches a file that
        # changed since. The read has no time limit, and the wait for the lock keeps the job's. After a stop regrab()
        # reads nothing, so neither does this.
        with config.DEADLINE.paused():
            again = None if stop_asked() else proof.damage_probe(asked, None)(path, None, True)
        probe = lambda p, x, fresh=False: (again if x is None else None) or proof.damage_probe(asked, None)(path, x, fresh)   # the read above is of the job's file
        with contextlib.nullcontext() if grab.get("check") else locked():   # a re-grab deletes the file
            if drop := deep_replaced(job):
                return dict(rec, **drop)
            f["action"] = dict(regrab.regrab(app, grab, damage["fault"], probe, "damage", alone=True), kind="damage")
        code = f["action"]["code"]
        rec = regrab.restore_log(dict(rec, outcome="damaged_source", regrab=code, result=f"damaged source: {damage['fault']}, re-grab {code}"),
                                 grab, pending, app)
        # The key of the file the reads judged, or of the file the import's remux made from that kept original. A job
        # with no key names no file for the mark.
        key = file_key(st) if path == job["path"] else job.get("key")
        if key and rec.get("apply") and code not in report.DELETED + ("unconfirmed",) and not f["action"].get("stopped"):
            damage_mark(job["path"], damage, key)
    elif zero + more + heard:
        kind = "video" if zero + more else "audio"
        anywhere = any(c in decide.ANYWHERE for c, _ in fields["ffmpeg"].get("audio") or [])   # lines with no place, see decide.whole_verdict()
        bound = f"at most {decide.AUDIO_BAD} " + ("audio errors" if anywhere else "errors at the start of each audio track")
        why = (["the import's alert named it"] if zero + more else []) + ([bound] if heard else [])
        rec.update(outcome=f"{kind}_doubt", result=f"{kind} may be broken: {'; '.join(zero + more + heard)}" + ("" if posts else f", logged only, {' and '.join(why)}"))
        f = posts and {"kind": "video" if shown else "audio", "doubts": posts, "mark": "whole"}
    else:
        rec.update(outcome="video_checked", result=report.FAULTS["video"][1])
    if f:
        rec.update(findings=[f], alert_kinds=[f["kind"]])
        if post:
            rec["alert_result"] = logs.alert_findings(rec, os.path.getsize(job["path"]) if os.path.exists(job["path"]) else 0)
    return rec


def burn_full(path, audio, duration, second=False, queue=None):
    """burnin.full() of path on audio, see process.burn_audio(), through process.burn_run(). second picks other frames
    than the first pass. It yields when an import waits in the queue of the store at queue, as the speech read of the
    deep analysis does, and raises Yielded then. A run ends after BURN_TIMEOUT seconds."""
    v = process.burn_run(path, audio["index"], duration, ["--full"] + ["--second"] * second, config.BURN_TIMEOUT, queue)
    if v.get("yielded"):
        raise subtitles.Yielded("an import waits, during the burned-in subtitle check")
    return v


def burn_words(v):
    """The burned-in subtitles of the verdict v of burnin.full() for a result: "full burned-in subtitles in English". A
    file with too little speech gets no verdict."""
    if v["label"] in ("none", "unsure"):
        return "no burned-in subtitles" if v["label"] == "none" else "no verdict on burned-in subtitles, too little speech"
    lang = f' in {decide.lang_name(v["text_lang"])}' if v.get("text_lang") else " in another language" if v.get("english") is False else ""
    return f'{v["label"]} burned-in subtitles{lang}'


BURNED = "subtitles in another language are burned in"   # the fault of a burn-in re-grab, see regrab.regrab()
BURN_ONCE = "burned_in_once"   # the store's ns of the items whose copy a burn-in in their own language re-grabbed once, see burn_plan()


DAMAGED = "damaged"   # the store's ns of the files whose damage a read confirmed, see damaged()


def damaged(path, st=None):
    """The damage of the file at path that the whole-file check, see whole_act(), or the subtitle remux of an import,
    see process.write(), confirmed, or None. The mark in
    DAMAGED holds the mark_key() of that file, st or its stat now, as muted() keys its mark. A new file at the path, as
    a re-grab or an upgrade puts there, clears it. A store that does not read gives None."""
    try:
        m = store.get(DAMAGED, path)
        if not m:
            return None
        st = st or os.stat(path)
        if m.get("key") == mark_key(st):
            return m["damage"]
        store.drop(DAMAGED, path)
    except (OSError, sqlite3.Error):
        pass
    return None


def damage_mark(path, damage, key):
    """Mark the file at path as damaged, see damaged(). key is the file_key() of the file the read judged. A new file
    at the path since that read has another key, so the mark never matches it."""
    with contextlib.suppress(sqlite3.Error):
        store.put(DAMAGED, path, {"key": list(key), "damage": damage})


MUTED = "burned_in_muted"   # the store's ns of the files whose English subtitles a burn-in job turned off, see muted()


def muted(path, st=None):
    """Whether a burn-in job turned off the English subtitles of the file at path, see burn_act(). The mark in MUTED
    holds the mark_key() of that file, st or its stat now. A new file at the path, as an import or an upgrade puts
    there, has another key, and clears the mark. A store that does not read gives False."""
    try:
        m = store.get(MUTED, path)
        if not m:
            return False
        st = st or os.stat(path)
        if m.get("key") == mark_key(st):
            return True
        store.drop(MUTED, path)
    except (OSError, sqlite3.Error):
        pass
    return False


def mute_mark(path, key):
    """Mark the file at path as muted, see muted(). key is the file_key() of the file the burned-in subtitle check read,
    as for damage_mark(). carry_marks() moves the mark across a change of AMG's own."""
    with contextlib.suppress(sqlite3.Error):
        store.put(MUTED, path, {"key": list(key)})


def burn_item(app, owner, episodes):
    """The key of an item in BURN_ONCE: the episodes of a Sonarr file, else the movie owner."""
    return f'{app}|episodes {",".join(map(str, sorted(episodes)))}' if episodes else f"{app}|movie {owner}"


def burn_own(v, audio, original):
    """Whether the text of the verdict v is in the language of the audio or the item's original language, as Chinese
    text on a Chinese film. Every copy of such a film may have it burned in."""
    return bool(decide.codes(v.get("text_lang")) & (decide.codes(audio) | decide.codes(original)))


def burn_plan(first, audio, second=None, original=None, item=None):
    """What the passes of burnin.full() found, see burn_passes(). audio is the language tag of the audio that plays
    first, and original the item's original language. log: a partial, no or unsure verdict, or English text on English
    audio. alert: text whose language the check cannot read, or English text on untagged audio. second: a full burn-in
    whose text is English over audio in another language, or in another language. A second pass on other frames must
    agree. mute: both read English text. regrab: both read text in another language. once: as regrab, but the text is
    in the language of the audio or of the item, and an earlier copy of item was re-grabbed for it, see BURN_ONCE.
    disagreed: the second pass read another verdict. unsure: it found too little speech."""
    if first["label"] != "full":
        return "log"
    if first["english"] is None or (first["english"] and not decide.codes(audio)):
        return "alert"
    if first["english"] and "eng" in decide.codes(audio):
        return "log"
    if second is None:
        return "second"
    if second["label"] == "unsure":
        return "unsure"
    if second["label"] != "full" or second["english"] is not first["english"]:
        return "disagreed"
    if first["english"]:
        return "mute"
    return "once" if item and burn_own(first, audio, original) and store.get(BURN_ONCE, item) else "regrab"


def burn_passes(path, audio, duration, original=None, item=None, first=None, queue=None, keep=None):
    """({"first", "second"}, plan): the passes of the full check of path on audio, see process.burn_audio(), and
    burn_plan(). A second pass runs only when the first asks for one. first is a first pass a yield kept, and keep(first)
    stores it before the second pass starts, see burn_act(). queue is as in burn_full()."""
    facts = {"first": first or burn_full(path, audio, duration, queue=queue)}
    plan = burn_plan(facts["first"], audio["lang"], original=original, item=item)
    if plan == "second":
        if keep:
            keep(facts["first"])
        facts["second"] = burn_full(path, audio, duration, second=True, queue=queue)
        plan = burn_plan(facts["first"], audio["lang"], facts["second"], original, item)
    return facts, plan


def burn_on(ts):
    """The English subtitle tracks of ts, decide.classify() of a file, that are on: default or forced."""
    return [t for t in ts if t["kind"] == "s" and "eng" in decide.codes(t["lang"]) and (t["default"] or t["forced_flag"])]


def burn_step(plan, mkv, on):
    """What the burn-in job does with plan at BURNED_IN and REGRAB, see burn_plan(): log, alert, mute, regrab or
    regrab_off. mute needs fix, an MKV file and on, an English subtitle track that is on. regrab needs fix, and
    regrab_off is a re-grab that REGRAB leaves out. Every other plan alerts, and so does a mute or a re-grab at check.
    --burn-in prints it, see cli.burn_file()."""
    fix = config.CFG.burned_in == "fix"
    if plan == "log":
        return "log"
    if plan == "mute" and fix and mkv and on:
        return "mute"
    if plan == "regrab" and fix:
        return "regrab" if "burned_in" in config.CFG.regrab else "regrab_off"
    return "alert"


# The class of a burn-in decision line per plan, see burn_act(). It names what the check found. The nightly audit lists
# the class of an edited line.
BURN_CLASSES = {"log": "burned-in subtitles, logged", "alert": "burned-in subtitles, alerted", "mute": "burned-in English subtitles over other audio",
                "regrab": "burned-in subtitles in another language", "once": "burned-in subtitles, kept after one re-grab",
                "disagreed": "burned-in subtitles, not confirmed", "unsure": "burned-in subtitles, not confirmed"}


def burn_act(name, job, rec, pending, claimed=False, post=True):
    """The full check of the burn-in job name, and what BURNED_IN does with its verdict, see burn_plan() and
    burn_step(). It reads the audio that plays first from the file as it is now. A partial or no burn-in, and English
    text on English audio, log only. Every full burn-in whose text it reads gets a second pass on other frames, at
    check too, so check alerts on what fix would act on. A first pass the job keeps across a yield is not run again.
    At fix, English text in both passes over audio in another language turns off the default and forced flags of each
    English subtitle track that is on, through the flag edit of an import, see process.edit(), and alerts once. A file
    that is not Matroska keeps its flags. Text in another language in both passes re-grabs the file as an import's
    would be, with the cap, the kept copies and the restore of regrab.regrab(). Text in the language of the audio or the
    item's original language re-grabs once per item, see BURN_ONCE. The next copy with it alerts and stays. A second
    pass that disagrees or cannot tell alerts and changes nothing. The passes read with no file lock. The lock is held
    shared to read the tracks, and exclusive only for the edit or the re-grab, after a check that the import's file is
    still there. The other files of the download are checked by their own jobs. pending takes the Plex analyze of a
    restored old file. Returns the decision record.

    --check runs it in the foreground with check in grab and no name, see cli.check(). It never yields and keeps no
    first pass in the queue. A job a backfill queued gives check in grab too, see deep_analysis(). A re-grab with check
    only says what an import would do, see regrab.regrab(), so it takes no lock.
    Its dry run, apply False in rec, plans the mute and changes nothing. "planned" in job holds the flag edits that the
    dry run's import pass plans, and the check runs on the file as those edits leave it. post False keeps the alert
    off Discord. A job with "audited", the mute edits of a dry --check, see cli.check(), mutes through the write gate,
    see gate.allow(). Any other mute refuses, with the outcome plan_refused, and posts nothing."""
    app, path, got, grab = job["app"], job["path"], job.get("inputs") or {}, dict(job.get("grab") or {}, app=job["app"], path=job["path"])
    check, apply = grab.get("check"), rec.get("apply", True)
    # A dry --check plans the check on the flags its import pass plans, see cli.burn_later(): the audio that plays then,
    # and the subtitles that are on then.
    probe = lambda: remux.planned_state(checks.mkvmerge(path), job["planned"])[0] if job.get("planned") else checks.mkvmerge(path)
    st = os.stat(path)   # the file the passes read, which the mark names, see mute_mark()
    if not job.get("key"):   # a job of --check holds none, and its mute or re-grab still acts only on the file the passes read
        job = dict(job, key=list(file_key(st)))
    ts, _, duration = process.burn_probe(path, probe())
    audio, mkv, fix = process.burn_audio(ts), path.lower().endswith(".mkv"), config.CFG.burned_in == "fix"
    if not audio:
        return dict(rec, outcome="burned_in_skipped", result="skipped, the file has no audio track")
    item = burn_item(app, grab.get("owner"), regrab.job_episodes(grab))
    facts, plan = burn_passes(path, audio, duration, got.get("original"), item, job.get("first"), name and store.path(),
                              name and (lambda first: put_job(name, dict(job, first=first), claimed)))
    facts = dict(facts, quick=job.get("quick"), audio=audio)
    first, words = facts["first"], burn_words(facts["first"])
    rec = dict(rec, outcome=f'burned_in_{first["label"]}', result=f"{words}, logged only", burned_in=dict(facts, plan=plan),
               original=got.get("original"), kids=bool(got.get("kids")), release=got.get("release") or "", **{"class": BURN_CLASSES[plan]})
    if plan == "log":
        return rec
    f = {"kind": "burned_in", "lang": first["text_lang"], "english": first["english"], "audio": audio["lang"],
         **({"check": True} if plan in ("mute", "regrab") and not fix else {})}
    rec["result"] = f"{words}, {'alerted' if post else 'not posted'}" + (", BURNED_IN is check" if f.get("check") else "")
    if plan == "mute":
        with locked(shared=not (fix and mkv and apply)):   # the tracks as they are now, and the edit
            if drop := deep_replaced(job):
                return dict(rec, **drop)
            j = probe()
            ts = decide.classify(j, original=got.get("original"))
            on = burn_on(ts)
            rec["tracks"], f["tracks"] = logs.track_log(ts), [t["pos"] for t in on]
            if on and fix and not mkv:
                f["not_mkv"] = True
            elif burn_step(plan, mkv, bool(on)) == "mute":
                edits = [[t["sel"], 0, 1] for t in on if t["default"]] + [[t["sel"], 0, 1, decide.FORCED_FLAG] for t in on if t["forced_flag"]]

                def mute():
                    same_file(path, st, "the burned-in subtitle check")   # a new file since the passes, as on a reused inode number
                    if apply:   # first, so the safety rule of the edit sees it, see process.mute_rule(). edit() carries it.
                        mute_mark(path, file_key(st))
                        same_file(path, st, "the burned-in subtitle check")   # a new file during the store write. edit() takes its stat next.
                    return process.edit(rec, j, edits, apply, replan=lambda after: kept_off(after, got), ts=ts)
                try:   # a job of a queued --check mutes only as its row plans, see queue_after()
                    done = gate.allow(types.SimpleNamespace(row=job.get("audited"), apply=apply, background=False), "burn-in mute", mute,
                                      edits=process.needed(j, edits))
                except gate.PlanRefused as ex:
                    return dict(rec, outcome="plan_refused", plan_diff=ex.args[0], result=f"{words}, refused, the plan differs from the dry run's in edits")
                except Replan as ex:   # from mute() or process.edit(): the file is not the one the passes read
                    return dict(rec, outcome="file_replaced", result=f"dropped, {ex}")
                rec = dict(done, outcome=rec["outcome"], edit_result=done["result"], result=f'{words}, {done["result"]}')
                f["edit"] = done["outcome"]
                if burn_changed(done, {t["sel"] for t in on}):   # mkvpropedit can fail and still write, see process.edit()
                    f.update(changed=True, unread=done.get("after_error"),
                             on=None if "after" not in done else [f'{t["pos"]} {t["lang"]}' for t in done["after"] if t["default"]])
                elif done["outcome"] != "edited" and apply:   # the subtitles stay on, so nothing keeps them off
                    try:
                        store.drop(MUTED, path)
                    except sqlite3.Error as ex:   # the alert still posts. A stale mark only stops later runs turning English subtitles on.
                        rec["note"] = config.mask(f"the mark was not dropped: {type(ex).__name__}: {ex}")[:300]
    elif plan == "regrab" and burn_step(plan, mkv, False) == "regrab_off":
        f["action"] = {"code": "would_regrab", "kind": "burned_in"}
        rec["result"] = f"{words}, re-grab would_regrab"
    elif plan == "regrab" and fix:
        with contextlib.nullcontext() if check else locked():   # a re-grab deletes the file
            if drop := deep_replaced(job):
                return dict(rec, **drop)
            # The second pass ran before the lock, and an edit in place never changes the picture, so it is the second check.
            f["action"] = dict(regrab.regrab(app, grab, BURNED, lambda p, other, fresh=False: (BURNED, {"burned_in": facts["second"]}), "burned_in"),
                               kind="burned_in")
        if f["action"]["code"] in ("regrabbed", "searched", "restored", "deleted") and burn_own(first, audio["lang"], got.get("original")):
            try:   # the next copy with it stays
                store.put(BURN_ONCE, item, {"path": path, "lang": first["text_lang"]})
            except sqlite3.Error as ex:   # the alert still posts. The next copy with it is re-grabbed once more.
                rec["note"] = config.mask(f"the re-grab of the item was not stored: {type(ex).__name__}: {ex}")[:300]
        rec = regrab.restore_log(dict(rec, regrab=f["action"]["code"], result=f'{words}, re-grab {f["action"]["code"]}'), grab, pending, app)
    elif plan in ("disagreed", "unsure", "once"):
        f["action"] = {"code": plan}
        rec["result"] = f'{words}, {"kept, an earlier copy was re-grabbed for it" if plan == "once" else "not confirmed by a second pass"}'
    rec.update(findings=[f], alert_kinds=["burned_in"])
    if post:
        rec["alert_result"] = logs.alert_findings(rec, os.path.getsize(path) if os.path.exists(path) else 0)
    return rec


def burn_changed(done, sels):
    """Whether a flag edit of a burn-in job that failed, done from process.edit(), changed a flag of the tracks of sels
    all the same, or left the file unread. The alert then says how the file was left, see report.burned()."""
    if done["outcome"] not in ("edit_failed", "verify_failed"):
        return False
    was, now = ({t["sel"]: (t["default"], t["forced"]) for t in done.get(k) or []} for k in ("before", "after"))
    return "after" not in done or any(was.get(s) != now.get(s) for s in sels)


def kept_off(after, got):
    """The plan of the file after the flag edit of a burn-in job, from the decision inputs of its import in got, see
    process.replan(), less the edits that turn English subtitles on again, see process.muted_plan(). The mark keeps
    them off, so the nightly audit counts no further edit for them, see process.edit() and cli.audit()."""
    return process.muted_plan(process.replan(after, got["plan"]))


def deep_waits():
    """Raise Yielded when an import job waits for the slot of this job, see import_waits(). The deep analysis asks
    between two steps, see deep_analysis()."""
    if import_waits():
        raise subtitles.Yielded("an import waits")
    return False


def import_waits():
    """Whether a job of the background queue yields to an import: an import job waits in the queue, and it waits for
    the slot of this job. The worker that runs each job itself has one slot, so it yields to every waiting import. A
    job of a job process, see coordinate(), yields by lid.YIELD: one change of the store marks it yielding while every
    slot is taken and the imports have a slot of theirs left. So of the jobs that ask at once one alone frees its slot,
    and the others go on. A job once marked yields at every later ask. lid.queued() asks the same in a lid.py or
    burnin.py process."""
    waits = bool(queued())
    if not config.JOB:
        return waits
    if not waits:
        return bool(store.read("SELECT 1 FROM jobs WHERE name = ? AND claimed = 1 AND yielding = 1", config.JOB))
    from . import lid
    return store.write(lid.YIELD, config.JOB, 0, time.time_ns(), config.slots(), config.CFG.hook_workers).rowcount == 1


def deep_analysis(name, pending, claimed=False):
    """One deep analysis job, queued or claimed (docs/design.md, "Subtitle match"): the check of
    --sub-time on the file of an import, with the proof, the kept originals, the subtitle alerts and the Plex analyze of
    an import. It decides with the import's inputs, which the job carries, and it asks the app only where its file is
    when the file is gone from its path, see app_file(). It follows a rename or a move there. It keeps every flag
    the import set, after a remux of its own too, and only a subtitle verdict changes a flag, see process(). It has no
    time limit, and it never drops by age. It drops itself when its file is gone or replaced since its import, see
    deep_replaced(). It checks that at its start, each time it takes the file lock, after its remux, see
    process.deep_drop(), and after an error. It drops itself when its file is marked damaged, see damaged(), at its
    start and at its remux, see process.write(), so the subtitles of that file get no retime, no rewrite and no alert.

    A recheck job, see queue_rechecks(), runs here too. Its "recheck" names the run of the saved result it repeats,
    import, sub_check, sub_time or deep, and it checks no deeper than that run, see process.Ctx. Its source is recheck.
    Its inputs come from the app at the time it was queued. At SUBTITLES off it drops itself before any read.

    It reads the whole file for the tracks the Cues do not index before it takes the file lock, since a film takes
    minutes. That read is kept by the file's size and mtime, so a file that changed is read again under the lock. It
    takes the lock shared, hears without it, and takes it exclusive before an edit, and it plans again when the file
    changed, as a backfill file does. When an import waits in the queue, it stops between two steps: after the
    whole-file read, between two groups of windows of its whole-file hearing, during its speech and onset reads, before
    each read and each fit of a track, and before a remux.
    The job goes back to the deep analysis queue, and its next run finds the words heard so far in the cache, and the
    whole-file read in the store. A track of that read that was cut short is a Cut again, see subtitles.Cut. A read
    kept by a version that did not mark such tracks is read again. A flag edit or a remux of its own before the stop
    gave the stored job the key of the new file, see carry_marks().

    A job a backfill queued, see cli.backfill_queue(), runs here too, with "backfill" in its job. It runs the checks and
    the decision of an import on its file, as --check --apply runs them, see cli.backfill_file(): under an import's time
    limit, with no download, and it never re-grabs. Its conversion keeps no original, as an import's does. It posts its
    alerts, and its source is backfill_job. It yields to an import only before a conversion and before a remux, see
    process.Ctx. A conversion stores the new path and file id in the job, so a run after a kill or a yield starts from
    the new file. Then it queues the burn-in job and the deep analysis an import queues, see queue_after(), unless an
    import of the path queued its own meanwhile. A file whose saved deep analysis still holds gets none.

    A job of --background holds the plan row of a dry run in "plan", see cli.planned_file(). It runs as --check
    --apply, or as the flag backfill with "flag_backfill", and only when a new dry run plans the same. A flag backfill
    job queues no job after it, as the flag backfill queues none. The deep analysis and the burn-in job that a job of
    --check queues follow the plans of the row, see queue_after(), unless the job converted the file itself, which
    "converted" in the job says. No dry run saw that file, so they then run as after an import. A deep analysis with
    "audited" makes each write through the write gate, as the apply of a queued plan does, see gate.allow(). A stop
    keeps the key of what the job's own writes left in "own", and the rescan it owes in "rescan", see
    process.stop_line()."""
    started, rec, want, job, ctx, check = time.time(), dict(id=uuid.uuid4().hex[:12], source="deep_analysis", apply=True, job=name), None, {}, None, None
    try:
        job = job_of(name, claimed)
        app, got = job["app"], job.get("inputs") or {}
        rec.update(app=app, path=job["path"], source="recheck" if job.get("recheck") else queued_source(job) if job.get("backfill") else rec["source"])
        job, drop = follow(name, job, claimed, rec)
        path = job["path"]
        if drop:
            rec.update(drop)
        elif job.get("recheck") and not subtitles.sub_on("recheck"):   # SUBTITLES went off after the job was queued
            rec.update(outcome="subtitles_off", result="dropped, SUBTITLES is off")
        elif not got:
            rec.update(outcome="job_stale", result="dropped, the job holds no decision inputs of its import")
        elif not job.get("backfill") and (hurt := damaged(path)):   # no subtitle work on a damaged file, see whole_act()
            rec.update(outcome="file_damaged", result=f"dropped, {report.DAMAGED_SKIP}: {hurt['fault']}")
        elif job.get("backfill"):
            want, ids = got.get("want"), job["ids"]
            f = {"path": path, "id": ids.get("file_id"), "movieId": ids.get("app_id"), "sceneName": got.get("release")}
            info = tuple(got.get(k) for k in ("label", "original", "runtime", "want", "kids", "ctx"))
            check = None if job.get("flag_backfill") else dict(   # a flag backfill runs as one, see cli.plan_queue()
                cli.check_job(f, info), backfill=True, **({"rescan": True} if job.get("rescan") else {}))   # the rescan a stop held

            def save(converted=None, own=None):   # after a conversion, see process.conversion(), and at a stop, see process.stop_line()
                p = check["path"] if check else job["path"]
                key = list(file_key(os.stat(p)))
                job.update(path=p, key=key, **({"ids": dict(ids, file_id=check["file_id"])} if check else {}),
                           **({"converted": key} if converted or job.get("converted") else {}),   # the key of the job's own last write, once it converted
                           **({"own": {"key": key, "codes": own}} if own else {}), **({"rescan": True} if (check or {}).get("rescan") else {}))
                put_job(name, job, claimed)
            a = types.SimpleNamespace(apply=True, **dict(cli.CHECK_ARGS, plan_from=check is None))   # plan_from: backfill_file() takes the file
            try:   # source: the error line of backfill_file() names check
                rec = dict((cli.planned_file(app, f, info, a, job["plan"], job=check, save=save, converted=job.get("converted"), own=job.get("own"))
                            if job.get("plan") else
                            cli.backfill_file(app, f, info, a, False, job=check, save=save))[1], job=name, source=rec["source"])
            finally:
                config.DEADLINE.stop()
                ctx = check.pop("run", None) if check else None
        else:
            st, read = os.stat(path), store.get("deep-read", name) or {}   # the whole-file read of a run that yielded
            key = [st.st_size, st.st_mtime_ns, config.VERSION]   # another version reads again, as its read can differ
            if read.get("key") == key and "cut" in read:   # JSON keeps no Cut, so "cut" names those tracks
                subtitles.FULL[(path, st.st_size, st.st_mtime_ns)] = dict(read["read"], cues={p: (subtitles.Cut if p in read["cut"] else list)(map(tuple, c))
                                                                                             for p, c in read["read"]["cues"].items()})
            if (path, st.st_size, st.st_mtime_ns) not in subtitles.FULL and job.get("recheck") != "import":   # outside the file lock, and kept for a yield
                whole = subtitles.full_read(path, checks.mkvmerge(path))
                store.put("deep-read", name, {"key": key, "read": whole,
                                              "cut": [p for p, c in whole["cues"].items() if isinstance(c, subtitles.Cut)]})
            deep_waits()
            want = got.get("want")

            def run(lock, shared):
                nonlocal ctx
                if drop := deep_replaced(job):   # the file went or was replaced while the job read it or waited for the lock
                    return dict(rec, **drop)
                ctx = process.Ctx(app, path, got.get("label") or os.path.basename(path), got.get("original"), got.get("runtime") or 0,
                                  mode={"import": "sub_check"}.get(job.get("recheck"), job.get("recheck") or "deep"), recheck=job.get("recheck"),
                                  kids=bool(got.get("kids")), release=got.get("release") or "", ids=job.get("ids"), item=got.get("ctx"),
                                  lock=lock, shared=shared, row=job.get("audited"), held=job.get("held"))
                with gate.armed(path) if "audited" in job else contextlib.nullcontext():   # a follow-up of a queued plan, see queue_after()
                    return process.process(ctx)
            try:
                with locked(shared=True) as lock:
                    rec = run(lock, types.SimpleNamespace(exclusive=lambda st: cli.upgrade(lock, path, st), settle=lambda: None, turn=lambda: None,
                                                          reshare=lambda st: reshared(lock, path, st)))
            except Replan:
                with locked() as lock:
                    rec = run(lock, False)
            rec["job"] = name
    except subtitles.Yielded as ex:
        logs.log(dict(rec, result="yielded", note=str(ex)))   # a change of its own gave the stored job its key, see carry_marks()
        if claimed:   # back to the deep analysis queue, unless a newer import queued the path again meanwhile
            requeue(name)
        return
    except Exception as ex:   # record it and go on: a deep analysis job never stops the worker
        if isinstance(ex, subsync.Broken):   # only a run with AMG_INVARIANTS=1 raises one, and a test run must see it
            raise
        held = dict(job, key=file_key(ctx.st)) if getattr(ctx, "st", None) else job   # ctx.st follows the run's own changes
        if job.get("path") and (drop := deep_replaced(held)):   # the app replaced or removed the file during the run
            rec.update(drop, note=config.mask(f"{type(ex).__name__}: {ex}")[:300])
        else:
            rec.update(outcome="error", result=config.mask(f"error: {type(ex).__name__}: {ex}")[:500])
            rec["trace"] = logs.trace(ex)
            if getattr(ctx, "rec", None):   # what the run changed before the error, see held_after()
                rec.update({k: ctx.rec[k] for k in ("subremux", "sidecars") if k in ctx.rec})
    if job.get("from"):   # the import job that queued it, so a reader can match the two lines
        rec["from"] = job["from"]
    if job.get("time"):   # the time of its queue, so two runs of one job name show two queues, see cli.log_queued()
        rec["queued"] = datetime.datetime.fromtimestamp(job["time"]).astimezone().isoformat(timespec="seconds")   # as logs.log() writes "time"
    if job.get("held") and not STOP["skipped"]:   # a job that a stop cut goes back with its held alerts, see drop_job()
        rec["held_result"] = held_after(job, rec)
    rec = logs.decision(rec, started)
    path = rec.get("path")
    if want and path and os.path.exists(path) and process.changed(rec):
        pending.append(plex.plex_after(rec["app"], rec.get("source", "deep_analysis"), rec, want))
    if not STOP["skipped"]:   # the next run of a job that a stop cut reads the subtitles from it again
        store.drop("deep-read", name)
    drop_job(name, claimed)   # first, because the deep analysis a backfill job queues takes its name
    if ctx and check and not any(still_queued(n(path)) for n in (deep_name, burn_name, whole_name)):   # an import of the path queued its own
        audited = {k: job["plan"].get(k) or {} for k in cli.LATER} if job.get("plan") and not job.get("converted") else None
        queue_after(name, dict(check, app=app), rec, ctx, got, deep=not subtitles.sub_cached(path, "deep"), audited=audited)


def queued_source(job):
    """The source of the decision line of a job that a backfill or --check --background queued, see deep_analysis().
    A job of --check that applies a plan is check_job, and every other one is backfill_job."""
    return "check_job" if job.get("plan") and not job.get("flag_backfill") else "backfill_job"


def try_lock(name):
    """A non-blocking flock under STATE_DIR. Returns the open file, or None when another process holds it."""
    f = open(os.path.join(config.CFG.state_dir, name), "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return f
    except BlockingIOError:
        f.close()
        return None


def queue_job(job):
    """Put one job into the queue. hook() and the Webhook listener in serve.py both call it, so the worker reads one
    format. Returns the job's name. A store that does not take the job within store.wait gets it as a file in
    queue_dir(), which the worker adopts, see adopt(). So a busy store never fails an import, and the hook waits
    HOOK_WAIT seconds at most."""
    name = f"{time.time_ns()}-{os.getpid()}.json"
    try:
        claim_kept(job)
        store.write("INSERT INTO jobs (name, at, job) VALUES (?, ?, ?)", name, time.time(), json.dumps(job))
        return name
    except (sqlite3.Error, OSError):
        pass
    os.makedirs(queue_dir(), exist_ok=True)
    with open(os.path.join(queue_dir(), "." + name), "w") as f:
        json.dump(job, f)
    os.replace(os.path.join(queue_dir(), "." + name), os.path.join(queue_dir(), name))   # a worker never sees half a job
    return name


def claim_kept(job):
    """The old files of an upgrade claim the hook's own copies of their grab, see vault.kept_replaced()."""
    for old in (job.get("deleted") or "").split("|") if config.CFG.keep_replaced else ():
        if old:
            vault.kept_replaced(old, job.get("download_id") or "", job.get("app"))


class Refused(Exception):
    """A Webhook request the listener refuses. code is the HTTP status of the answer."""
    def __init__(self, code, why):
        super().__init__(why)
        self.code = code


CONTROL = str.maketrans({c: f"\\x{c:02x}" for c in (*range(0x20), *range(0x7f, 0xa0))})   # a control character, escaped for a log
MAX_ID = 200   # characters a download id may hold
MAX_LABEL = 256   # characters of a label from a Webhook body, the cut logs.embed() makes to a title, see body_names()
ASK_AGAIN = 10   # seconds between two asks of an app that does not answer, see app_check()
TEST_TIMEOUT = 10   # seconds each API call of app_check() waits, so a hung app fails the Test fast


def plain(path):
    """Whether path is a plain absolute path: normalized, and with no control character, NUL included."""
    return isinstance(path, str) and os.path.isabs(path) and os.path.normpath(path) == path and path == path.translate(CONTROL)


def inside(path, folder):
    """Whether path is a plain absolute path under folder, with no '|'. The job joins the old files with '|'."""
    return plain(path) and "|" not in path and bool(folder) and path.startswith(folder.rstrip("/") + "/")


def positive(i):
    return type(i) is int and i > 0   # type(), because a JSON true is an int too


@dataclasses.dataclass
class Event:
    """One event of an app. hook() reads it from the Custom Script variables with from_env(), and the Webhook listener
    from the body with from_webhook(), so both give the same Event. event is Download, Grab, Test, or a trigger the
    connection was not meant to send. owner is the movie or series id. eps are the episode ids of a Sonarr grab. The
    other fields make the job file of a Download, see job()."""
    app: str
    event: object
    time: float
    path: str | None = None
    owner: str | None = None
    file_id: str | None = None
    episode_ids: str | None = None
    download_id: str | None = None
    release: str | None = None
    deleted: str | None = None   # the old files of an upgrade and their recycle bin copies, pipe-joined, see regrab.old_files()
    recycled: str | None = None
    nfo_title: str | None = None
    eps: list = dataclasses.field(default_factory=list)

    def job(self):
        return {k: v for k, v in dataclasses.asdict(self).items() if k != "eps"}

    @classmethod
    def from_env(cls, app):
        """The Event of the Custom Script variables of the instance app. Their names start with its program. Sonarr names
        the episodes of a grab by numbers only, so the API gives their ids. A Download reads the NFO title now, because a
        usenet download folder can be gone when the worker runs."""
        p = config.program(app)
        env, a, ev = os.environ.get, apps.ARR[app], cls(app, os.environ[f"{p}_eventtype"], time.time())
        file = f"{p}_{a.file_kind}"   # radarr_moviefile_path, sonarr_episodefile_path and so on
        if ev.event == "Grab":
            owner, eps = int(os.environ[f"{p}_{a.kind}_id"]), []
            if not a.film:
                absolute = env("sonarr_release_absoluteepisodenumbers", "").split(",")
                if env("sonarr_series_type", "").lower() == "anime" and all(n.strip().isdigit() for n in absolute):
                    # An anime batch can cross a season, and the season number names the first episode's only
                    nums = {int(n) for n in absolute}
                    eps = [e["id"] for e in apps.arr(app, f"episode?seriesId={owner}") if e.get("absoluteEpisodeNumber") in nums]
                else:
                    nums = {int(n) for n in env("sonarr_release_episodenumbers", "").split(",") if n.strip()}
                    season = int(os.environ["sonarr_release_seasonnumber"])
                    eps = [e["id"] for e in apps.arr(app, f"episode?seriesId={owner}&seasonNumber={season}") if e.get("episodeNumber") in nums]
            return dataclasses.replace(ev, owner=str(owner), download_id=env(f"{p}_download_id") or "", eps=sorted(set(eps)))
        if ev.event != "Download":
            return ev
        ev = dataclasses.replace(ev, path=env(f"{file}_path"), owner=env(f"{p}_{a.kind}_id"), file_id=env(f"{file}_id"),
                                 episode_ids=env("sonarr_episodefile_episodeids"), download_id=env(f"{p}_download_id"),
                                 release=env(f"{file}_scenename"), deleted=env(f"{p}_deletedpaths"), recycled=env(f"{p}_deletedrecyclebinpaths"))
        if not a.film:
            ev.nfo_title = process.release_nfo_title(env("sonarr_episodefile_sourcepath") or "", ev.release or "")
        return ev

    @classmethod
    def from_webhook(cls, app, body, ask=True):
        """The Event of a Webhook body. The listener is a trust boundary, so each id must be a positive int, the
        downloadId text of at most MAX_ID characters, and deletedFiles a list of files. A Download asks the app's API by
        the file id for the path, the scene name and the episode ids, and never uses the path in the body. The file
        record must belong to the item the body names. Sonarr's episodeFile.sourcePath, mapped like any app path, names
        the folder whose NFO gives the episode title. Raises Refused when a check fails, and the API's error when the API
        fails. ask=False checks the body only, for a job the worker completes, see run_job()."""
        a, ev = apps.ARR[app], cls(app, body.get("eventType"), time.time())
        if ev.event == "Grab":
            item, eps, down = body.get(a.kind), body.get("episodes") or [], body.get("downloadId") or ""
            owner = item.get("id") if isinstance(item, dict) else None
            ids = [] if a.film or not isinstance(eps, list) else [e.get("id") if isinstance(e, dict) else None for e in eps]
            if not (positive(owner) and all(positive(i) for i in ids) and isinstance(down, str) and len(down) <= MAX_ID):
                raise Refused(400, f"the Grab body has no {a.kind} id, episode ids or downloadId that arr-media-guard can read")
            return dataclasses.replace(ev, owner=str(owner), download_id=down, eps=sorted(set(ids)))
        if ev.event != "Download":
            return ev
        name, item, f = a.name, body.get(a.kind), body.get(a.body_file)
        if not a.film and not f and body.get("episodeFiles"):
            raise Refused(400, "an On Import Complete event names no single file. Turn it off, and turn on On File Import and On File Upgrade")
        ids = [(x or {}).get("id") if isinstance(x, dict) else None for x in (item, f)]
        if not all(positive(i) for i in ids):
            raise Refused(400, f"the body names no {a.kind} id and file id")
        (owner, fid), down, files = ids, body.get("downloadId") or "", body.get("deletedFiles")
        if not isinstance(down, str) or len(down) > MAX_ID:
            raise Refused(400, f"the downloadId is no text of at most {MAX_ID} characters")
        if files and not (isinstance(files, list) and all(isinstance(d, dict) for d in files)):
            raise Refused(400, "deletedFiles is no list of files")
        ev = dataclasses.replace(ev, owner=str(owner), file_id=str(fid), download_id=down)
        if not ask:
            return ev
        try:
            rec = apps.arr(app, f"{a.file_kind}/{fid}")
        except urllib.error.HTTPError as ex:
            if ex.code != 404:
                raise
            raise Refused(400, f"{name} has no file {fid}") from None
        if rec.get(a.owner_key) != owner:
            raise Refused(400, f"{name} file {fid} belongs to {a.kind} {rec.get(a.owner_key)}, and the body names {owner}")
        ev.path, ev.release = rec.get("path"), rec.get("sceneName") or ""
        if not plain(ev.path):
            raise Refused(400, f"{name} lists file {fid} at {ev.path!r}, which is no plain absolute path")
        if not a.film:
            ev.episode_ids = ",".join(str(i) for i in sorted(e["id"] for e in apps.arr(app, f"episode?episodeFileId={fid}")))
        ev.deleted, ev.recycled = body_old_files(app, files, owner)
        if not a.film:   # the NFO beside the file Sonarr imported from, read now, see release_nfo_title()
            source, pairs = apps.mapped(f.get("sourcePath"), app), config.CFG.map_of(app)
            mapped = not pairs or any(inside(source, local) or source == local for _, local in pairs)   # with a map, only its folders
            ev.nfo_title = process.release_nfo_title(source, ev.release) if plain(source) and mapped else None
        return ev


def body_path(app, body):
    """The path of the file that a Webhook Download body names, mapped like any app path. The checks never use it, see
    Event.from_webhook()."""
    return apps.mapped(body[apps.ARR[app].body_file].get("path"), app)


def body_names(app, body):
    """The label and the path of the file that a Webhook Download body names, for the line at the age limit of a job
    whose app never answered, see run_job(). The audit names the file with them, see cli.open_problem(). The body is
    untrusted, so a path must be plain. A title must be text with no control character, and a year, a season and an
    episode number must be ints. A field that fails gives no label, and the audit then names the file by its file name.
    An empty episode list gives the series title alone. The label is cut to MAX_LABEL characters."""
    a, out = apps.ARR[app], {}
    item, eps, path = body[a.kind], body.get("episodes"), body_path(app, body)
    title, num = item.get("title"), lambda v: type(v) is int   # type(), because a JSON true is an int too
    if plain(path):
        out["path"] = path
    if not (isinstance(title, str) and title and title == title.translate(CONTROL)):
        return out
    if a.film and num(item.get("year")):
        out["label"] = apps.movie_label(item)[:MAX_LABEL]
    elif not a.film and isinstance(eps, list) and all(isinstance(e, dict) and num(e.get("seasonNumber")) and num(e.get("episodeNumber")) for e in eps):
        out["label"] = apps.episode_label(item, eps)[:MAX_LABEL]
    return out


def body_old_files(app, files, owner):
    """The values of <app>_deletedpaths and <app>_deletedrecyclebinpaths for the old files of a Webhook upgrade,
    pipe-joined in one order, or (None, None) when the import replaced nothing. Each old path must sit in the item's
    folder, and each recycle bin path in the app's recycle bin, both as the API names them. An empty recycle bin path
    means the app kept no copy."""
    if not files:
        return None, None
    try:
        home = apps.arr(app, f"{apps.ARR[app].kind}/{owner}").get("path") or ""
    except urllib.error.HTTPError as ex:
        if ex.code != 404:
            raise
        raise Refused(400, f"{apps.ARR[app].name} has no {apps.ARR[app].kind} {owner}") from None
    rbin = apps.arr(app, "config/mediamanagement").get("recycleBin") or ""
    old, rb = [], []
    for d in files:
        o, r = apps.mapped(d.get("path"), app), apps.mapped(d.get("recycleBinPath") or "", app)
        if not inside(o, home):
            raise Refused(400, f"the old file {o!r} is not in the folder {home!r} of {apps.ARR[app].name}'s item {owner}")
        if r and not inside(r, rbin):
            raise Refused(400, f"the recycle bin copy {r!r} is not in {apps.ARR[app].name}'s recycle bin {rbin!r}")
        old.append(o)
        rb.append(r)
    return "|".join(old), "|".join(rb)


def app_check(app, until=0, policy=True, routed=False, fix=None):
    """(why the setup cannot work for app or None, the warnings: a name clash and those of regrab.bin_warnings()). It
    checks that the policy loaded, that the app's API answers with the key, that its Instance Name picks app, see
    name_clash(), and that this script sees each root folder. The Test event of the hook and of the listener, --selftest and the listener's start
    check run it. Each API call waits TEST_TIMEOUT seconds. An app that does not answer is asked again every ASK_AGAIN
    seconds until the monotonic time until. policy=False leaves the policy to a caller that checks it once for every
    app. routed is a Custom Script run, the hook's Test, where the Instance Name picks the instance. It checks the name
    of every instance of the program, because a run of a misnamed one reaches the Test of another, and a clash fails.
    --selftest on a host checks the name of app, and a clash only warns. Under the listener and in the image, the URL
    path of the Webhook picks the instance, so it checks no name. fix passes to regrab.keep_warnings(). Only the
    listener's start check sets it. An env file that does not read fails it first, see config.settings(). policy=False
    leaves that to the caller too."""
    if policy and config.CFG.env_error:
        return config.CFG.env_error, []
    if policy and decide.POLICY is None:
        return config.policy_help(), []
    short = apps.ARR_TIMEOUT.set(TEST_TIMEOUT)
    try:
        while True:
            try:
                roots = [r["path"] for r in apps.arr(app, "rootfolder")]
                break
            except Exception as ex:
                if time.monotonic() >= until:
                    return config.mask(f"the {apps.ARR[app].name} API did not answer: {type(ex).__name__}: {ex}")[:300], []
                time.sleep(min(ASK_AGAIN, max(0, until - time.monotonic())))
        peers = [a for a in config.CFG.apps if config.program(a) == config.program(app)] if routed else [] if config.SERVE or config.IMAGE else [app]
        clashes = [c for c in map(name_clash, peers) if c]
        if clashes and routed:
            return " ".join(clashes), []
        missing = [r for r in roots if not os.path.isdir(r)]
        if missing:
            return (f"this {config.here()} does not see the root folders {', '.join(missing)}. Mount the "
                    f"media at the app's paths, or {apps.map_fix(app)}"), clashes
        return None, clashes + regrab.bin_warnings(app, fix)
    finally:
        apps.ARR_TIMEOUT.reset(short)


def service_checks(until=0):
    """[(service, why its check failed or None)] for each service this setup uses besides the apps: plex with
    PLEX_URL, discord with DISCORD_WEBHOOK, tmdb always, and sabnzbd and newznab each with its subtitle hunter key. Each
    check is one GET that changes nothing. None posts to Discord or sends a search. The listener's start check and
    --selftest run them after the apps. A service that does not answer is asked again every ASK_AGAIN seconds until
    the monotonic time until. Two Radarr instances with the same result give one line. With BURNED_IN on, burned_in
    says whether the burned-in subtitle check can run, see process.burn_ready()."""
    c, out = config.CFG, []
    if c.burned_in != "off":
        why = process.burn_ready()
        out.append(("burned_in", why and f"BURNED_IN is {c.burned_in}, but {why}, so no import gets the burned-in subtitle check"))
    short = apps.ARR_TIMEOUT.set(TEST_TIMEOUT)   # the hunter's addresses come from Radarr
    try:
        if c.plex_url:
            out.append(("plex", plex_check(until)))
        if c.discord_webhook:
            out.append(("discord", discord_check(until)))
        out.append(("tmdb", tmdb_check(until)))
        if c.sabnzbd_api_key or c.newznab_api_key:
            out += hunter_checks(until)
    finally:
        apps.ARR_TIMEOUT.reset(short)
    return [(s, re.sub(r"(apikey=)[^&\s'\"]+", r"\1<key>", config.mask(why))[:300] if why else None) for s, why in dict.fromkeys(out)]


def service_answer(url, until, headers=None):
    """(HTTP status, answer) of one GET of a service check. The answer is JSON when it reads as JSON, else bytes, for an
    error status too. (None, the error) when the service did not answer. (0, the error) when urllib cannot send the
    request: an address with no http or https, one it cannot read, or a character a header cannot hold, as a curly
    apostrophe in a token. That
    error stays, so it is never asked again, and content._get() reads it as a refused key too. Each ask waits
    TEST_TIMEOUT seconds."""
    while True:
        try:
            if urllib.parse.urlsplit(url).scheme not in ("http", "https"):   # urllib's URLError for another scheme stays too
                return 0, "the address starts with no http:// or https://"
            req = urllib.request.Request(url, headers={"User-Agent": "arr-media-guard", **(headers or {})})
            with urllib.request.urlopen(req, timeout=TEST_TIMEOUT) as r:
                code, raw = r.status, r.read()
        except urllib.error.HTTPError as ex:
            code, raw = ex.code, b""
            with contextlib.suppress(Exception):
                raw = ex.read()
        except (ValueError, http.client.InvalidURL) as ex:   # UnicodeEncodeError is a ValueError
            return 0, error_text(ex)
        except Exception as ex:
            if time.monotonic() >= until:
                return None, error_text(ex)
            time.sleep(min(ASK_AGAIN, max(0, until - time.monotonic())))
            continue
        with contextlib.suppress(ValueError):
            return code, json.loads(raw)
        return code, raw


def error_text(ex):
    return f"{type(ex).__name__}: {ex}"


def plex_check(until):
    """Plex lists its libraries only with a token it accepts, and answers 401 to one it refuses. A Plex that lets this
    address in without a token accepts any token."""
    url, token = config.CFG.plex_url.rstrip("/"), config.CFG.plex_token
    code, got = service_answer(f"{url}/library/sections", until, {"X-Plex-Token": token, "Accept": "application/json"})
    if code is None:
        return f"Plex at {url} did not answer: {got}"
    if code == 0:   # a header holds Latin-1 only, so another character is the token's
        return f"Plex at {url} refused PLEX_TOKEN: {got}" if any(ord(c) > 255 for c in token) else f"PLEX_URL is no address amg can use: {got}"
    if code == 401:
        return f"Plex at {url} refused PLEX_TOKEN"
    return None if code == 200 and isinstance(got, dict) and "MediaContainer" in got else f"Plex at {url} gave an unexpected answer: HTTP {code}"


def discord_check(until):
    """Discord answers a GET of the webhook URL with the webhook's details, which proves the webhook and its token
    without a post. It answers 404 and code 10015 to a webhook it does not have, and 401 and code 50027 to a wrong
    token. The GET takes no query, so wait or thread_id stays off it. The line never shows the URL."""
    try:
        url = urllib.parse.urlsplit(config.CFG.discord_webhook)._replace(query="", fragment="").geturl()
    except ValueError as ex:   # as a '[' in the host
        return f"DISCORD_WEBHOOK is no address amg can use: {error_text(ex)}"
    code, got = service_answer(url, until)
    err = got.get("code") if isinstance(got, dict) else None
    if code is None:
        why = f"Discord did not answer: {got}"
    elif code == 0:
        why = f"DISCORD_WEBHOOK is no address amg can use: {got}"
    elif code == 200 and isinstance(got, dict) and got.get("id"):
        return None
    elif code == 404 or err == 10015:
        why = "Discord does not know the webhook in DISCORD_WEBHOOK"
    elif code == 401 or err == 50027:
        why = "Discord refused the token in DISCORD_WEBHOOK"
    else:
        why = f"Discord gave an unexpected answer: HTTP {code}"
    return why.replace(url, "<DISCORD_WEBHOOK>") if url else why


def tmdb_check(until):
    """TMDB's GET /authentication says whether the token amg would use is valid: TMDB_TOKEN, else Radarr's key, as for
    content.expected_languages(). TMDB answers 401 to a token it refuses."""
    token = config.CFG.tmdb_token or content.radarr_token() or content.RADARR_TOKEN
    code, got = service_answer(f"{content.TMDB}/authentication", until, {"Authorization": f"Bearer {token}"})
    if code is None:
        return f"TMDB did not answer: {got}"
    if code == 0:   # the address is fixed, so the token holds a character a header cannot hold
        return f"TMDB refused {content.key_name(config.CFG.tmdb_token)}: {got}"
    if code in (401, 403):
        return f"TMDB refused {content.key_name(config.CFG.tmdb_token)}"
    return None if code == 200 and isinstance(got, dict) and got.get("success") else f"TMDB gave an unexpected answer: HTTP {code}"


def hunter_checks(until):
    """[(service, why or None)] of SABnzbd and the Newznab indexer, each when its subtitle hunter key is set, at the
    addresses of apps.hunter_urls() for each Radarr instance whose API key reads. Without one the hunter does not run."""
    c, out = config.CFG, []
    for app in [a for a in c.apps if config.program(a) == "radarr"]:
        try:
            apps.api_key(app)
        except (OSError, AttributeError):   # an app this host does not run, as for the app checks
            continue
        name, wanted = apps.ARR[app].name, [s for s, key in (("sabnzbd", c.sabnzbd_api_key), ("newznab", c.newznab_api_key)) if key]
        try:
            urls = apps.hunter_urls(app)
        except Exception as ex:
            out += [(s, f"{name} did not answer, so the address of {'SABnzbd' if s == 'sabnzbd' else 'the Newznab indexer'} is not known: "
                        f"{error_text(ex)}") for s in wanted]
            continue
        (sab, sab_why), (hydra, hydra_why) = urls["sab"], urls["hydra"]
        if "sabnzbd" in wanted:
            out.append(("sabnzbd", sab_why or sab_check(sab, until)))
        if "newznab" in wanted:
            out.append(("newznab", hydra_why or newznab_check(hydra, until)))
    return out


def sab_check(url, until):
    """SABnzbd answers its queue, here one slot, only with the full API key (mode=queue). It refuses another key with
    403 or with status false, and says why, as "API Key Incorrect", or "Access denied" for an address it does not let
    in. With api_warnings off the body is empty. Only a reason that names the key blames SABNZBD_API_KEY. The key goes
    in the query, quoted, so a request urllib cannot send has an address it cannot read."""
    q = urllib.parse.urlencode({"mode": "queue", "limit": 1, "output": "json", "apikey": config.CFG.sabnzbd_api_key})
    code, got = service_answer(f"{url}?{q}", until)
    if code is None:
        return f"SABnzbd at {url} did not answer: {got}"
    if code == 0:
        return f"SABnzbd at {url} is no address amg can use: {got}"
    if code == 200 and isinstance(got, dict) and "queue" in got:
        return None
    said = str(got.get("error") or "") if isinstance(got, dict) else got.decode(errors="replace").strip()[:100] if isinstance(got, bytes) else ""
    if code in (401, 403) or isinstance(got, dict) and got.get("status") is False:
        return f"SABnzbd at {url} refused SABNZBD_API_KEY" if "key" in said.lower() else f"SABnzbd at {url} refused the request: {said or f'HTTP {code}'}"
    return f"SABnzbd at {url} gave an unexpected answer: HTTP {code}"


def newznab_check(url, until):
    """The indexer answers t=caps, its list of features, and sends no search to the indexers behind it. A search costs
    each indexer behind NZBHydra2 a hit of its daily limit. NZBHydra2 checks the key before caps and answers a wrong
    one with error code 100. The Newznab spec lets an indexer answer caps without a key, so on another indexer the
    check proves the address only. Codes 100 to 102 refuse the key."""
    code, got = service_answer(f"{url}?{urllib.parse.urlencode({'t': 'caps', 'apikey': config.CFG.newznab_api_key})}", until)
    if code is None:
        return f"the Newznab indexer at {url} did not answer: {got}"
    if code == 0:   # the key goes in the query, quoted
        return f"the Newznab indexer at {url} is no address amg can use: {got}"
    text = got if isinstance(got, bytes) else b""
    err = re.search(rb'<error\b[^>]*\bcode="(\d+)"', text)
    if code in (401, 403) or err and err.group(1) in (b"100", b"101", b"102"):
        return f"the Newznab indexer at {url} refused NEWZNAB_API_KEY"
    return None if code == 200 and b"<caps" in text and not err else f"the Newznab indexer at {url} gave an unexpected answer: HTTP {code}"


def waiting():
    """Whether work waits for a worker: a queued import or deep analysis job, a job a dead worker left claimed, the Plex
    analyzes a stopped worker kept, or a job file in queue_dir() that a busy store left there. A worker exits once no
    import waits, so a deep analysis job left by a stopped container waits for this check. A job of the background
    queue counts only while the queue is not paused, see pause()."""
    files = os.listdir(queue_dir()) if os.path.isdir(queue_dir()) else []   # read only, so the hook and the listener never wait here
    if any(not n.startswith(".") for n in files):
        return True
    try:
        background = "" if paused() else " OR name LIKE 'deep-analysis-%'"
        return bool(store.read(f"SELECT 1 FROM jobs WHERE claimed = 1 OR due <= ? AND name NOT LIKE 'deep-analysis-%'{background} LIMIT 1",
                               time.time_ns()) or store.get("plex", "pending"))
    except sqlite3.DatabaseError:   # a worker looks at a store that does not read, see check_store()
        return True


def ensure_worker(spawn=None):
    """Start a worker when work waits and no worker holds worker.lock, as after each job of hook() and the listener. The
    hook forks, and the worker keeps the lock. The listener passes spawn, which starts a new program that takes the lock
    itself, because a fork would copy the listener's threads and any lock one of them held. Returns spawn's Popen, or
    None."""
    if not waiting():
        return None
    lock = try_lock("worker.lock")
    if not lock:
        return None            # the running worker picks the job up
    if spawn:
        lock.close()
        return spawn("worker")
    # ponytail: the worker stays in the app's cgroup, so an app restart kills it. Its jobs stay queued for the next event.
    if store.fork():
        os._exit(0)            # the app gets its answer now, the child keeps the worker lock
    os.setsid()
    store.wait, store.until = store.WAIT, None   # the hook's run waits HOOK_WAIT in all
    null = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2): os.dup2(null, fd)   # close the app's pipes, or it waits for them to reach EOF
    return worker(lock)


def instance_named(program, said):
    """The instance of program that the Instance Name said picks, or None: the one whose name is said in lower case,
    with each run of characters other than letters and digits as one '-'. So "Sonarr 4K" picks sonarr-4k."""
    want = re.sub(r"[^a-z0-9]+", "-", said.lower()).strip("-")
    return next((app for app, a in config.CFG.apps.items() if a.program == program and app.lower() == want), None)


def peers(app):
    """The instances of the program of app, app among them."""
    return [a for a, s in config.CFG.apps.items() if s.program == config.program(app)]


def name_clash(app, said=None):
    """Why a Custom Script run of the instance app would go to another instance, or None. With one instance of its
    program, every run goes to it. With more, hook_app() picks by the Instance Name, which system/status gives as the
    Custom Script does (ConfigFileProvider.InstanceName, SystemController.cs line 63 of Sonarr v4.0.20 and line 62 of
    Radarr v6.4.4). A 4K Sonarr that keeps the name "Sonarr" would run as sonarr, against another API with its own
    ids. said is the name when the caller read it. A status that does not read gives None."""
    if len(peers(app)) < 2:
        return None
    try:
        said = (apps.arr(app, "system/status") or {}).get("instanceName") or "" if said is None else said
    except Exception:
        return None
    other = instance_named(config.program(app), said)
    if other == app:
        return None
    return (f"{apps.ARR[app].name} names its instance {said!r}, so its Custom Script runs go to "
            f"{f'the instance {other}' if other else 'no instance'}. Set its Instance Name in Settings, General to match {app}, "
            f"for example {' '.join(w.capitalize() for w in app.split('-'))!r}.")


NAMES = {}   # instance: its Instance Name from system/status, read once per worker, see job_refused()


def job_refused(job):
    """Why the worker refuses a job of the host hook, or None. With several instances of a program, hook_app() picked
    the job's instance by the Instance Name of the run, which the job keeps as instance_name. A connection saved before
    a rename never runs its Test again, so the worker checks the names here. It reads the Instance Name of each
    instance of the program once, and refuses the job while one of them picks another instance. Then two apps may
    share the run's name, as a 4K Sonarr that kept "Sonarr", and the job's ids may be another instance's. A job of the
    listener has no instance_name, because its URL path picked the instance, and it passes. So does a job of a
    program with one instance. An instance whose status does not read is left out of the check."""
    # ponytail: each job process of HOOK_WORKERS over 1 reads the names once per job, one status call per instance
    if job.get("instance_name") is None or len(peers(job["app"])) < 2:
        return None
    for app in peers(job["app"]):
        if app not in NAMES:
            with contextlib.suppress(Exception):
                NAMES[app] = (apps.arr(app, "system/status") or {}).get("instanceName") or ""
    clashes = [c for app in peers(job["app"]) if app in NAMES and (c := name_clash(app, NAMES[app]))]
    return f"the run named {job['instance_name']!r} may come from another instance, so the job was not checked. {' '.join(clashes)}" \
        if clashes else None


def hook_app(program):
    """(the instance a Custom Script run of program belongs to, None), or (None, why no instance fits). Sonarr and Radarr
    put their Instance Name, from Settings > General, in <program>_instancename at every event. The source is
    src/NzbDrone.Core/Notifications/CustomScript/CustomScript.cs: Sonarr v4.0.20 lines 65, 112 and 446 (Grab, Download,
    Test), Radarr v6.4.4 lines 65, 102 and 351. The app adds each variable to a StringDictionary, which lowers the case
    of its keys. The one instance of a program takes every run, so a host with one of each needs no setting. With more,
    the instance the Instance Name picks takes it, see instance_named(). name_clash() checks the name of each instance."""
    mine = [app for app, a in config.CFG.apps.items() if a.program == program]
    said = os.environ.get(f"{program}_instancename") or ""
    if len(mine) == 1:
        return mine[0], None
    app = instance_named(program, said)
    return app, None if app else (f"{program.capitalize()} names its instance {said!r}, and no {program} instance in APP_INSTANCES has that name. "
                                  f"Set the Instance Name in Settings, General to match one of {', '.join(mine)}, as "
                                  f"{', '.join(repr(apps.ARR[m].name) for m in mine)}. Case does not count, "
                                  "and a space counts as '-'.")


def hook():
    store.wait, store.until = store.HOOK_WAIT, time.perf_counter() + store.HOOK_WAIT   # the app waits for the hook, see queue_job()
    program = "radarr" if "radarr_eventtype" in os.environ else "sonarr" if "sonarr_eventtype" in os.environ else None
    if not program:
        print(cli.HELP); return
    event = os.environ[f"{program}_eventtype"]
    app, why = hook_app(program)
    if not app:   # the run belongs to no instance, so it asks no app and changes nothing
        with contextlib.suppress(OSError):
            logs.log(dict(source="hook", result="error", note=f"the {event} event was not taken: {why}"))
        sys.exit(f"arr-media-guard: {why}")
    if event == "Download":
        job = Event.from_env(app).job()
        if f"{program}_instancename" in os.environ:   # the worker checks it, see job_refused()
            job["instance_name"] = os.environ[f"{program}_instancename"]
        queue_job(job)
        print(f"arr-media-guard: queued {job['path']}", flush=True)
        return ensure_worker()
    if event == "Grab" and config.CFG.keep_replaced and config.CFG.keep_days:   # keep the files the grab may replace. An error logs, and the app gets its answer.
        try:
            ev = Event.from_env(app)
            vault.keep_grab(app, ev.owner, ev.download_id, ev.eps)
        except Exception as ex:
            with contextlib.suppress(OSError):
                logs.log(dict(source="hook", app=app, result="error", note=config.mask(f"the grab kept nothing: {type(ex).__name__}: {ex}")[:300]))
    if event == "Test":   # a failed check fails the app's Test on the exit code, as the listener's 500 does
        why, warnings = app_check(app, routed=True)
        for w in warnings:
            print(f"arr-media-guard: warning: {w}")
        if why:
            sys.exit(f"arr-media-guard: {why}")
    print(f"arr-media-guard: {event} ok")


def backlog(jobs, warned):
    """Log once per worker when the oldest queued job waited over an hour. Returns whether that line was written."""
    if jobs and not warned and time.time() - int(jobs[0].split("-")[0]) / 1e9 > 3600:
        logs.log(dict(source="hook", result="warning", note=f"the oldest queued job waited over an hour, {len(jobs)} jobs queued"))
        return True
    return warned


WORK_KINDS = ("resub", "trim", "damage", "convert")   # the work folders of work_dir()


def work_dir(kind):
    """A new folder under STATE_DIR for the work files of one step of kind WORK_KINDS, such as a remux. Never the system
    temp dir, which is often a small tmpfs. The step removes it. One that a SIGKILL left goes when a worker starts,
    see stale_work_dirs()."""
    return tempfile.mkdtemp(prefix=f".{kind}-", dir=config.CFG.state_dir)


def stale_work_dirs():
    """Remove the work folders of work_dir() that a killed step left: older than a day, so no running step uses one."""
    with contextlib.suppress(OSError):
        for n in os.listdir(config.CFG.state_dir):
            f = os.path.join(config.CFG.state_dir, n)
            with contextlib.suppress(OSError):
                if n.startswith(tuple(f".{k}-" for k in WORK_KINDS)) and os.path.isdir(f) and time.time() - os.path.getmtime(f) > 86400:
                    shutil.rmtree(f)


def prune_kept():
    """Remove the kept files older than keep_days in each folder of prune_roots(), once a day. At KEEP_ORIGINALS_DAYS 0 it
    leaves the kept originals, as the audit does. The worker runs it, off the app's call path, so a host with no
    nightly audit prunes too. The store holds the day of the last run, and an error never stops the worker."""
    today = time.strftime("%Y-%m-%d", time.localtime(time.time()))
    try:
        with store.tx():
            if store.get("mark", "kept-pruned") == today:
                return
            store.put("mark", "kept-pruned", today)
        for root in sorted(vault.prune_roots(config.CFG.keep_days > 0)):
            vault.prune_originals(root)
    except Exception as ex:
        with contextlib.suppress(OSError):
            logs.log(dict(source="hook", result="warning", note=config.mask(f"the kept files were not pruned: {type(ex).__name__}: {ex}")[:300]))


STORE_ALERT = "store-alert"   # the file in STATE_DIR whose mtime is the time of the last "State store moved" embed


def check_store():
    """Move a broken store aside, start a new one, and carry its jobs over, see store.recover(). A worker does it at its
    start, so the job files the hook wrote meanwhile go into the new store, see adopt(). One error decision line goes to
    the log and to syslog. One ops embed goes to Discord, at most one per KEY_ALERT_EVERY. A file keeps the time of the
    last embed, because the new store does not hold it."""
    got = store.recover()
    if not got:
        return
    moved, why, carried, lost, stopped = got
    name = os.path.basename(moved)
    jobs = f"{carried} queued jobs went to the new one, and {lost} did not read" + (". The read of its jobs stopped at a broken page" if stopped else "")
    logs.decision(dict(source="hook", outcome="store_corrupt", result=f"error: the state store {why}, so it moved to {name} and a new one "
                       f"started. {jobs}."), time.time())
    mark = os.path.join(config.CFG.state_dir, STORE_ALERT)
    if not config.wanted("store") or os.path.exists(mark) and time.time() - os.path.getmtime(mark) < content.KEY_ALERT_EVERY:
        return   # a left-out post writes no mark, so the next move posts once NOTIFICATION_POSTS lists store
    open(mark, "w").close()
    app = next(iter(config.CFG.apps))
    logs.post(app, "store", logs.embed(app, "State store moved", f"The state store {why}. It moved to {name}, and a new one started. {jobs}. "
                              "Its other records are not in the new one.", "amber", []))


def worker(lock):
    """Drain the queue, with the pending Plex lookups in between. Exits when both are empty. HOOK_WORKERS and
    BACKGROUND_WORKERS 1 run one job at a time in this process. A larger value of either hands the jobs to coordinate()."""
    check_store()
    stale_work_dirs()
    prune_kept()
    for n, in store.read("SELECT name FROM jobs WHERE claimed = 1 ORDER BY name"):   # jobs of job processes that died. A live one would still hold worker.lock.
        requeue(n)
    for app in config.CFG.apps:   # a conversion a kill stopped halfway: reported for a person, nothing moves
        with contextlib.suppress(Exception):
            convert.pending_recover(app, False)
    for why in config.CFG.errors + config.CFG.warnings:
        logs.log(dict(source="hook", result="warning", note=why[:300]))
    if config.CFG.from_env and not config.SERVE:   # a host hook reads the app's environment, where a stray key such as LOG wins
        logs.log(dict(source="hook", result="warning", note=f"keys from the environment win over the env file: {', '.join(config.CFG.from_env)}"))
    pending = plex.load_plex()   # plex_job() dicts, the analyze of each edited file, with those a stopped worker kept
    if config.slots() > 1:
        return coordinate(lock, pending)
    warned = False
    while True:
        jobs = queued()
        warned = backlog(jobs, warned)
        deep = [] if paused() else deep_analysis_queued()
        if jobs:
            run_job(jobs[0], pending)
        elif deep:   # a job of the background queue only when no import waits and the queue is not paused
            background(deep[0], pending)
        plex.plex_pass(pending)
        if jobs or deep:
            continue
        if pending:
            time.sleep(min(config.POLL, max(0, min(p["due"] for p in pending) - time.monotonic())))
            continue
        lock.close()           # release first, then look once more: a job queued meanwhile found the lock held
        if not queued():   # only a job of this worker queues a deep analysis job
            return
        lock = try_lock("worker.lock")
        if not lock:
            return             # a new event started its own worker


def coordinate(lock, pending):
    """The worker when HOOK_WORKERS or BACKGROUND_WORKERS is over 1. It claims queued jobs oldest first, each by one
    change in the store, so no two processes ever run one job. It forks a job process per job, at most config.slots()
    at a time. Import jobs take HOOK_WORKERS of them at most, and an import that would wait for jobs a backfill queued
    starts in one more process. The jobs of the background queue take BACKGROUND_WORKERS at most, and start only while
    no import waits, see next_jobs(). A job process runs
    run_job() with the file lock shared for its checks, see process(), and sends its Plex analyze back through a pipe.
    This process alone sends analyze requests, one at a time, so the section gate and the fresh read before each PUT
    hold as with one worker. The job processes inherit worker.lock, so no second worker starts while one of them runs.

    Jobs of one download run side by side. A re-grab and an edit take the file lock exclusive, so a re-grab waits for
    every job in flight, its siblings included, and no job reads or edits while it deletes. A sibling that read its
    file before the re-grab finds it changed or deleted at its exclusive step and runs again, see exclusive().

    Jobs of one download take their exclusive steps in arrival order, see wait_turn(). So a download ends as one
    worker leaves it: the same files deleted, the same files edited. A conversion's swap does not wait, see
    docs/design.md, "One download".

    A job process that died leaves its job claimed, and requeue() puts it back. A job whose processes crash CRASH_TRIES
    times in one run is not claimed again in that run, also when the store lost the count of requeue(). SIGTERM starts no new job and passes
    SIGTERM on. A job process that has not written stops at once and its job goes back to the queue. One that has
    edited or re-grabbed ends that write first and writes its line, see ff.on_stop(). This process then keeps the pending
    analyze requests for the next worker, see save_plex(), and exits."""
    stop, crashes = [], collections.Counter()   # crashes: job name -> the crashes of its job processes in this run
    signal.signal(signal.SIGTERM, lambda *_: stop.append(True))
    running, warned, told = {}, False, False   # running: the read end of a job's pipe -> [pid, job name, bytes read]
    live = lambda names: [x for x in names if crashes[x] < config.CRASH_TRIES]   # a store that lost the crash count never loops
    while True:
        jobs = live(queued())
        warned = backlog(jobs, warned)
        jobs = next_jobs(jobs, [x[1] for x in running.values()], live)
        while jobs and not stop:
            name = jobs.pop(0)
            if not claim(name):   # gone since the listing, or a job of the background queue that a pause holds
                continue
            old, pipe = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM}), ()   # blocked until the child has its own handler
            try:
                pipe = r, w = os.pipe()
                pid = store.fork()
            except OSError as ex:   # out of processes, memory or file descriptors. The job goes back, and the next pass tries again.
                signal.pthread_sigmask(signal.SIG_SETMASK, old)
                logs.log(dict(source="hook", job=name, result="warning", note=f"no job process: {type(ex).__name__}: {ex}"[:200]))
                for fd in pipe:
                    os.close(fd)
                requeue(name)
                time.sleep(config.POLL)
                break
            if not pid:
                for fd in [r, *running]:
                    os.close(fd)
                job_process(name, w, old)
            signal.pthread_sigmask(signal.SIG_SETMASK, old)
            os.close(w)   # so the pipe reads EOF once the child exits
            with contextlib.suppress(sqlite3.Error, OSError):   # before the next claim, see job_alive(). A job with no pid is not waited for.
                store.write("UPDATE jobs SET pid = ? WHERE name = ? AND claimed = 1", pid, name)
            running[r] = [pid, name, b""]
        plex.plex_pass(pending)
        if stop:
            if not told:
                told = True
                for pid, _, _ in running.values():   # a job process that refuses it runs its job to the end, and this loop waits for it
                    if not ff.kill(pid, signal.SIGTERM):
                        ff.refused(pid)
            if not running:
                kept = plex.save_plex(pending)
                logs.log(dict(source="hook", result="warning", note=f"stopped by SIGTERM, {len(kept)} Plex analyze requests kept for the next worker",
                         kept=[p["path"] for p in kept]))
                return
        elif not running and not pending:
            lock.close()           # release first, then look once more: a job queued meanwhile found the lock held
            if not live(queued()):   # a deep analysis job queued here was claimed at the top of this pass
                return
            lock = try_lock("worker.lock")
            if not lock:
                return             # a new event started its own worker
            continue
        wait = min([config.POLL] + [max(0, p["due"] - time.monotonic()) for p in pending])
        if not running:
            time.sleep(wait)
            continue
        for r in select.select(list(running), [], [], wait)[0]:
            data = os.read(r, 65536)
            if data:
                running[r][2] += data
                continue
            os.close(r)
            pid, name, out = running.pop(r)
            status = os.waitpid(pid, 0)[1]
            finished(name, status, out, pending)
            if os.waitstatus_to_exitcode(status) not in (0, 128 + signal.SIGTERM):   # a crash, see finished(). A yield exits 0.
                crashes[name] += 1
                if crashes[name] == config.CRASH_TRIES and still_queued(name):   # requeue() drops it, unless the store lost the count
                    logs.log(dict(source="hook", job=name, result="error", note=f"the job process crashed {config.CRASH_TRIES} times in this "
                                  "worker run, and the store still holds the job, so this worker does not run it again"))


def next_jobs(imports, names, live):
    """The jobs coordinate() claims next, in order, while names run: the import jobs of imports while fewer than
    HOOK_WORKERS imports run and a slot is free, see config.slots(). With no slot free and no running job that can free
    one, see frees_slot(), an import starts in one more job process. So an import never waits for a job a backfill
    queued, which yields only before a conversion and a remux. With no import waiting, the jobs of the background queue
    while fewer than BACKGROUND_WORKERS of them run and a slot is free, never two jobs of one file at once, see
    file_tag(). A burn-in mute or a remux of a file would make a whole-file check of it drop with no verdict. live drops
    the jobs that crashed too often. A paused queue starts no job of the background queue, see pause()."""
    background, free = [x for x in names if x.startswith("deep-analysis-")], config.slots() - len(names)
    if imports:
        room = config.CFG.hook_workers - (len(names) - len(background))   # the import places left
        return imports[:max(0, room if free < room and not frees_slot() else min(room, free))]
    if paused():
        return []
    busy, out = {file_tag(x) for x in background}, []
    for x in live(deep_analysis_queued()):
        if len(out) + len(background) >= config.CFG.background_workers or len(out) >= free:
            break
        if file_tag(x) not in busy:
            busy.add(file_tag(x))
            out.append(x)
    return out


def frees_slot():
    """Whether a running job of the background queue can free its slot for an import: it yields already, or it is no
    job a backfill queued. Such a job yields at its next step, see import_waits()."""
    return bool(store.read(f"SELECT 1 FROM jobs WHERE claimed = 1 AND name LIKE 'deep-analysis-%' AND (yielding = 1 OR {BACKFILL} = 0) LIMIT 1"))


def file_tag(name):
    """The hash of the path that ends the name of a job of the background queue, see deep_name(). The burn-in job, the
    whole-file check and the deep analysis of one path share it."""
    return name[-21:]


def still_queued(name):
    """Whether the store holds the job name. A store that does not read counts as holding it."""
    try:
        return bool(store.read("SELECT 1 FROM jobs WHERE name = ?", name))
    except sqlite3.Error:
        return True


def job_process(name, w, sigmask):
    """A job process of coordinate(): run_job() on one claimed job with its own time limit, then its Plex analyze and
    the TMDB pause as JSON to the pipe w. It never returns. SIGTERM before a write kills the job's children and raises
    SystemExit at the next check, see ff.on_stop(). So no ffmpeg or mkvmerge outlives the job.
    The stopped job stays claimed, and coordinate() puts it back in the queue. After a write the job ends the step in
    flight and writes its line. When the stop left a step out or cut a write, the job stays claimed too, see drop_job(),
    and the exit code is that of SIGTERM. The next run of the job reads the file as the stopped run left it and makes
    the rest."""
    code, started = 1, time.time()
    try:
        STOP.update(held=False, asked=False, term=None, skipped=False, cut=0, kept=None)   # a fresh job, whatever the parent process had done
        config.JOB = name
        signal.signal(signal.SIGTERM, ff.on_stop)
        signal.pthread_sigmask(signal.SIG_SETMASK, sigmask)
        pending = []
        run_job(name, pending, shared=True, claimed=True)
        os.write(w, json.dumps({"plex": pending, "down": content.DOWN}).encode())
        code = 128 + signal.SIGTERM if STOP["skipped"] else 0   # a stopped job, which finished() puts back in the queue
    except SystemExit as ex:
        code = ex.code if isinstance(ex.code, int) else 1
    except BaseException as ex:   # its stderr may be /dev/null, so the line is its only trace. requeue() counts the crash.
        if isinstance(ex, subsync.Broken):   # only a run with AMG_INVARIANTS=1 raises one: finished() raises it again
            with contextlib.suppress(OSError):
                os.write(w, json.dumps({"broken": str(ex)}).encode())
        with contextlib.suppress(Exception):
            logs.decision(dict(source="hook", job=name, outcome="error", result=config.mask(f"error: {type(ex).__name__}: {ex}")[:300],
                               trace=logs.trace(ex)), started)
    finally:
        os._exit(code)


def finished(name, status, out, pending):
    """Take the Plex analyze of a job process that exited, and TMDB's pause after a failure, so the next job processes
    skip TMDB the way one process would. A job still claimed goes back to the queue. An exit by SIGTERM is a stop, and
    anything else is a crash. A broken safety rule in the job process raises subsync.Broken here, after the requeue, so
    a test run sees it."""
    code = os.waitstatus_to_exitcode(status)
    try:
        res = json.loads(out) if out else {}
    except ValueError:
        res = {}
    pending.extend(res.get("plex") or [])
    down = res.get("down") or {}
    if down.get("until", 0) > content.DOWN["until"]:
        content.DOWN.update(down)
    if store.read("SELECT 1 FROM jobs WHERE name = ? AND claimed = 1", name):
        requeue(name, None if code == 128 + signal.SIGTERM else f"died by signal {-code}" if code < 0 else f"exited {code}")
    if res.get("broken"):   # after the requeue, so the job never stays claimed
        raise subsync.Broken(res["broken"])


def requeue(name, crash=None):
    """Put a claimed job back in the queue. crash says how its process ended, and a job stopped by SIGTERM or left by a
    dead worker has none. A crash counts in the job, and the CRASH_TRIES-th drops the job with an error line, so a file
    that kills its process never loops. A job that --drop-queued dropped while it ran goes, see drop_backfill()."""
    try:
        if store.write("DELETE FROM jobs WHERE name = ? AND claimed = 1 AND dropped = 1", name).rowcount:
            return
        if crash:
            job = job_of(name, True)
            job["crashes"] = job.get("crashes", 0) + 1
            if job["crashes"] >= config.CRASH_TRIES:
                logs.decision(dict(source="hook", job=name, app=job.get("app"), path=job.get("path"), outcome="error",
                              result=f"error: the job process {crash}, {config.CRASH_TRIES} times, so the job is dropped",
                              **({"from": job["from"]} if job.get("from") else {}),
                              **({"held_result": logs.post_held(job["app"], job["path"], job["held"])} if job.get("held") else {})), time.time())
                drop_job(name, True)
                return
            put_job(name, job, True)
            logs.log(dict(source="hook", job=name, app=job.get("app"), path=job.get("path"), result="warning",
                     note=f"the job process {crash}, so the job goes back to the queue, try {job['crashes'] + 1} of {config.CRASH_TRIES}"))
        with store.tx():   # a newer deep analysis job of the path stays, and this one goes
            store.write("DELETE FROM jobs WHERE name = ? AND claimed = 1 AND EXISTS (SELECT 1 FROM jobs WHERE name = ? AND claimed = 0)", name, name)
            store.write("UPDATE jobs SET claimed = 0, pid = NULL, settled = 0, yielding = 0 WHERE name = ? AND claimed = 1", name)
    except (sqlite3.Error, OSError, ValueError) as ex:
        logs.log(dict(source="hook", job=name, result="warning", note=config.mask(f"the job did not go back to the queue: {type(ex).__name__}: {ex}")[:200]))


def moved(app, job):
    """(the file's current path, None, False, the file record) when the app moved or renamed the job's file since the
    import, else (None, why the job is dropped, whether the app said it no longer has the file, the file record or {}).
    run_job() takes the item's file languages from the record, see checks.item_languages(). The app says so with a 404,
    another movie or series, or other episodes. A path the app lists that this container does not see says nothing of that. The app is
    asked by the job's file id. Its answer must name the job's movie, or the job's series
    and the same episodes, and its path must sit under one of the app's root folders. A 404 means the app no longer has the file. That is an upgrade or a delete, and a new import
    has its own job. A job marked unseen whose file the app still lists raises Unseen. Any other error raises, and the
    job goes back to the queue, see asked()."""
    a, name = apps.ARR[app], apps.ARR[app].name
    if not job.get("file_id"):
        return None, "the job has no file id to ask the app about", False, {}
    fid = int(job["file_id"])
    try:
        f = apps.arr(app, f"{a.file_kind}/{fid}")
    except urllib.error.HTTPError as ex:
        if ex.code != 404: raise
        return None, f"{name} no longer has file {fid}", True, {}
    owner = f.get(a.owner_key)
    if str(owner) != str(job.get("owner")):
        return None, f"{name} file {fid} belongs to {a.kind} {owner} now", True, f
    if not a.film and job.get("episode_ids"):
        eps = sorted(e["id"] for e in apps.arr(app, f"episode?episodeFileId={fid}"))
        if eps != regrab.job_episodes(job):
            return None, f"{name} file {fid} holds episodes {eps} now", True, f
    if not f.get("path") or f["path"] == job.get("path") or not os.path.exists(f["path"]):
        if job.get("unseen"):   # the listener's container never saw the file, see serve.download()
            raise Unseen(f"{name} lists file {fid} at {f.get('path')}, and this container does not see it there")
        return None, f"{name} lists file {fid} at {f.get('path')}, which is missing too", False, f
    if not any(f["path"].startswith(r["path"].rstrip("/") + "/") for r in apps.arr(app, "rootfolder")):
        return None, f"{name} lists file {fid} at {f['path']}, outside its root folders", False, f
    return f["path"], None, False, f


RETRY_WAIT = 60   # seconds before the next try of a job put back in the queue, see retry(). It doubles each try, up to an hour.


class Unchecked(Exception):
    """A job whose app's API did not answer before the job reached JOB_MAX_AGE, see too_old(), or whose file this
    container did not see by then, see run_job(). Also a job of the hook whose instance is in doubt, see
    job_refused()."""


class Unseen(Exception):
    """The app lists the file of a job marked unseen at a path this container does not see, see moved()."""


class Unanswered(Exception):
    """A lookup of the app that run_job() makes before process() failed, see asked(). Its cause is the failure."""


def asked(call, *args):
    """call(*args), a lookup of the app that run_job() makes before process(). Every failure but Unseen raises
    Unanswered, so the job goes back to the queue, see unanswered(). webhook_job() has the same rule."""
    try:
        return call(*args)
    except Unseen:
        raise
    except Exception as ex:
        raise Unanswered from ex


def retry(name, job, claimed, why, note, **line):
    """Put the job name, queued or claimed, back in the queue under a new name, with why as its error and the time of
    this try, for a later try, see queued(). Then log one warning line. Its note gives note and the wait, and line
    gives its other fields. The first wait is RETRY_WAIT seconds, and each next one doubles, up to an hour. One change
    moves the row, so no stop leaves the job twice. A log error after the move gives no error line, because the job
    still waits for its next try. A store error raises."""
    tries = job.get("tries", 0) + 1
    wait = min(RETRY_WAIT << (tries - 1), 3600)
    due = time.time_ns() + wait * 10**9
    store.write("UPDATE jobs SET name = ?, due = ?, claimed = 0, pid = NULL, settled = 0, job = ? WHERE name = ? AND claimed = ?",
                f"{due}-{os.getpid()}.json", due, json.dumps(dict(job, tries=tries, error=why, tried=time.time())), name, int(claimed))
    with contextlib.suppress(OSError):
        logs.log(dict(source="hook", app=job["app"], job=name, **line, result="warning",
                      note=f"{note}. The job goes back to the queue, and the next try runs in {wait} seconds"))


def unanswered(name, job, claimed, ex):
    """Put the job name, queued or claimed, back in the queue after its app's API failed with ex, and log one warning
    line, see retry(). The job gets the mark "unanswered", so its next try past JOB_MAX_AGE raises Unchecked, see
    too_old(), before the age check of run_job() drops it as job_stale, which the audit never shows."""
    why = config.mask(f"{type(ex).__name__}: {ex}")[:300]
    retry(name, dict(job, unanswered=True), claimed, why, f"the {apps.ARR[job['app']].name} API did not answer: {why}")


def too_old(job):
    """Raise Unchecked when the job is older than JOB_MAX_AGE, so its one decision line says that the import was never
    checked, with the time and the error of its last try, see retry(). A Webhook job that no worker tried yet names the
    try of the listener, at the job's time, see serve.download(). A job can wait in a backlog, and on a host install
    until the next import, see docs/design.md, "How it runs". So the text names only the last try."""
    if time.time() - job["time"] > config.JOB_MAX_AGE:
        at = datetime.datetime.fromtimestamp(job.get("tried", job["time"])).astimezone().isoformat(timespec="minutes")
        raise Unchecked(f"the import was never checked. Its last try, at {at}, failed: {job.get('error')}")


def webhook_job(name, job, claimed=False):
    """The job name, queued or claimed, that the listener queued while the app's API failed, completed by the
    listener's checks and lookups, see Event.from_webhook(), and written back to its row. When the API still fails, the
    job goes back to the queue for a later try, see unanswered(), and the answer is None. A job older than JOB_MAX_AGE
    raises Unchecked, see too_old(). A file this container does not see
    marks the job unseen, as serve.download() does. Refused passes up, as for an item the app no longer has. One
    row holds the job at every moment, and the row drops the body before the claim, so a stop never runs the job twice
    or claims the kept copies twice."""
    too_old(job)
    try:
        done = dict(Event.from_webhook(job["app"], job["webhook"]).job(), time=job["time"])
    except Refused:
        raise
    except Exception as ex:
        unanswered(name, job, claimed, ex)
        return None
    if not os.path.isfile(done["path"]):
        done["unseen"] = True
    put_job(name, done, claimed)
    claim_kept(done)
    return done


def run_job(name, pending, shared=False, claimed=False):
    """Run one job of the queue, or a claimed one. Lock, process, log, queue a Plex lookup after an edit, then delete
    the job. A file that is gone is asked for by its file id, see moved(). A file at its path is asked for too, under
    the lock before the checks, and the job drops as file_gone when the app no longer has it. A failure of those
    lookups or of the item's puts the job back in the queue, as for a Webhook job, see asked(). shared is a job process
    of coordinate(): the checks hold the file lock shared, see process(). A job that raises Replan runs again here with
    the lock exclusive from the start, after a log line that says why."""
    if name.startswith("deep-analysis-"):   # a job process of coordinate() runs a job of the background queue too
        return background(name, pending, claimed)
    rec, want, started, path, again, run = dict(id=uuid.uuid4().hex[:12], source="hook", job=name), None, time.time(), None, None, None
    job = {}   # restore_log() reads it after an error too
    try:
        job = job_of(name, claimed)
        app, path = job["app"], job["path"]
        rec.update(app=app, path=path)
        if job.get("webhook"):   # the listener queued it while the app's API failed, see webhook_job()
            job = webhook_job(name, job, claimed)
            if not job:   # back in the queue for a later try
                return None
            rec["path"] = path = job["path"]
        elif job.get("unanswered"):   # an app lookup of its last try failed, see unanswered()
            too_old(job)
        if why := job_refused(job):   # before any read of the app, which may be another instance's
            raise Unchecked(why)
        logs.status("policy", "failed" if decide.POLICY is None else "ok", config.POLICY_ERROR or "")
        unit = download_unit(job)
        fid, kind = int(job["file_id"]) if job.get("file_id") else None, unit.get("kind", "audio")
        handled = kind in ("audio", "video") and fid in unit.get("clean", [])   # that check ran on it with its download
        old, gone = job.get("moved_from") or path, None
        if fid not in unit.get("deleted", []) and not (path and os.path.exists(path)):
            try:
                new, gone = asked(moved, app, job)[:2]
            except Unseen as ex:   # the mount may be missing or slow, so the job waits for the file as for the API
                if time.time() - job["time"] > config.JOB_MAX_AGE:
                    raise Unchecked(f"{ex}. A day passed, so the import was never checked") from None
                job.pop("unanswered", None)   # the app answered, so the line at the age limit names the file, see too_old()
                retry(name, job, claimed, str(ex), str(ex), path=path)
                return None
            if new:   # the app renamed or moved it meanwhile. The checks, Plex and a re-grab all use the new path.
                logs.log(dict(source="hook", app=app, job=name, result="file_moved", old_path=path, path=new, ids={"file_id": fid}))
                job.update(path=new, moved_from=old)
                put_job(name, job, claimed)   # a re-run starts at the new path and logs no second file_moved line
            rec["path"] = path = new or path
        if fid in unit.get("deleted", []):
            rec.update(outcome="deleted_with_download", fault=kind, result=f"skipped, deleted with its download for {report.FAULTS[kind][0]}")
        elif gone:
            path = None
            rec.update(outcome="file_gone", result="dropped, the file is gone", note=gone)
        elif time.time() - job["time"] > config.JOB_MAX_AGE:
            rec.update(outcome="job_stale", result="dropped, the job is older than a day")
        elif decide.POLICY is None:   # alert once per distinct error, then skip. The file keeps its flags.
            rec.update(outcome="no_policy", result=f"skipped, no policy: {config.POLICY_ERROR}")
            policy = dict(app=app, source="hook", label="the policy file", path=config.CFG.policy_file, findings=[{
                "kind": "policy", "file": config.CFG.policy_file, "error": config.POLICY_ERROR, "action": {"code": "no_policy", "file": os.path.basename(path)}}])
            rec["alert_result"] = logs.alert_findings(policy, hashlib.sha1((config.POLICY_ERROR or "").encode()).hexdigest())
        else:
            with locked(shared, content.Deadline(config.LOCK_WAIT, f"gave up after waiting {config.LOCK_WAIT} seconds for the lock")) as lock:
                # A re-grab may have run while this job waited. It holds the lock exclusive, so what is read now stays true.
                now = download_unit(job)
                if shared and (now != unit or not os.path.exists(path)):
                    raise Replan("its download or its file changed while the job waited for the lock")
                unit, kind = now, now.get("kind", "audio")   # a re-run reads them here, under its exclusive lock
                handled = kind in ("audio", "video") and fid in unit.get("clean", [])
                if fid in unit.get("deleted", []):
                    rec.update(outcome="deleted_with_download", fault=kind, result=f"skipped, deleted with its download for {report.FAULTS[kind][0]}")
                elif not os.path.exists(path):
                    rec.update(outcome="file_gone", result="dropped, the file is gone", note="the file went while the job waited for the lock")
                elif (listed := asked(moved, app, dict(job, unseen=False)))[2]:   # the file is here, so moved() raises no Unseen
                    # A second import of one release can delete the job's file record and write its file to the same path.
                    # The newer import's own job checks that file. Each run of the job asks at its start, the re-run after
                    # Replan too. A conversion stores the new file id it gets, see process.conversion().
                    rec.update(outcome="file_gone", result="dropped, the file is gone", note=f"{listed[1]}. The app replaced the file at its path")
                else:
                    config.DEADLINE.start(config.BUDGET)
                    label, original, runtime, want, kids, ctx = asked(apps.ARR[app].item, int(job["owner"]), fid)
                    ctx = dict(ctx, languages=listed[3].get("languages") or [])   # the app's languages for the file, see checks.item_languages()
                    ids = {"app_id": job.get("owner"), "file_id": job.get("file_id"), "episode_ids": job.get("episode_ids"), "guids": want["guids"],
                           "slug": ctx.get("slug")}   # the slug links the alerts to the item, see apps.App.page()
                    run = process.Ctx(
                        app, path, label, original, runtime, job=job, audio=not (handled and kind == "audio"), video=not (handled and kind == "video"),
                        kids=kids, release=job.get("release") or "", ids=ids, item=ctx, lock=lock, save=lambda: put_job(name, job, claimed),
                        shared=shared and types.SimpleNamespace(exclusive=lambda st: exclusive(lock, path, st, name, job, unit), settle=lambda: settle(name),
                                                                turn=lambda: wait_turn(name, job), reshare=lambda st: reshared(lock, path, st)))
                    rec = process.process(run)
                    rec["job"] = name   # process() gives a new record, and the summary line names the job, see report.render()
                    if handled:
                        rec.setdefault("notes", []).append(f"{kind} already checked with its download")
                    if path != old:
                        rec.update(moved_from=old, reasons=["file_moved"] + rec.get("reasons", []))
    except Replan as ex:
        again = ex.args[0] if ex.args else str(ex)
    except Unchecked as ex:
        if job.get("webhook"):   # the age limit of a job whose app never answered, see webhook_job()
            rec.update(body_names(job["app"], job["webhook"]))
        rec.update(outcome="error", result=f"error: {ex}"[:500])
    except (Exception, content.OutOfTime) as ex:   # the time limit, a timeout, a bad probe: record it and go on with the next job
        if isinstance(ex, subsync.Broken):   # only a run with AMG_INVARIANTS=1 raises one, and a test run must see it
            raise
        if isinstance(ex, Unanswered):   # back in the queue for a later try
            try:
                unanswered(name, job, claimed, ex.__cause__)
                return None
            except Exception as err:   # a busy store ends the job with this error line, as in webhook_job()
                ex = err
        rec.update(outcome="error", result=f"error: {type(ex).__name__}: {ex}"[:500])
        rec["trace"] = logs.trace(ex)
        if getattr(run, "rec", None):   # what the run wrote before the error, so the line names it and Plex reads the file again
            rec.update({k: run.rec[k] for k in ("label", "path", "header_repair", "repack", "subremux", "sidecars") if k in run.rec})
            if wrote := [r for r in process.own_writes(run) if r != "edited"]:   # from the write fields, so they hold before decision_fields() too
                rec["reasons"] = wrote
            if "edited" in (run.rec.get("result"), run.rec.get("edit_result")):   # the flag edit, see process.changed()
                rec.update({k: run.rec[k] for k in ("edits", "before", "after", "undo") if k in run.rec}, edit_result="edited")
            elif run.rec.get("edit_wrote"):   # a flag edit that failed after it wrote the file, see process.edit_wrote()
                rec.update({k: run.rec[k] for k in ("edits", "before", "after", "undo", "edit_wrote") if k in run.rec})
    finally:
        config.DEADLINE.stop()
    if again:
        logs.log(dict(source="hook", app=rec.get("app"), job=name, path=path, result="warning", note=f"re-planned with the file lock exclusive: {again}"))
        settle(name, False)    # the re-run may re-grab, so younger jobs of the download wait for it again
        wait_turn(name, job)   # and it goes after the older jobs, as its exclusive step would
        return run_job(name, pending, claimed=claimed)
    rec = logs.decision(regrab.restore_log(rec, job, pending, rec.get("app")), started)
    path = path and rec.get("path")   # a conversion renames the file
    edited = process.changed(rec) and os.path.exists(path or "")   # a re-grab may have deleted it
    if edited and want:   # outside the file lock, so a slow Plex never holds up the next file
        pending.append(plex.plex_after(app, "hook", rec, want))
    inputs = dict(label=label, original=original, runtime=runtime, want=want, kids=kids, ctx=ctx, release=job.get("release") or "") if "tracks" in rec else None
    queue_after(name, job, rec, run, inputs)
    drop_job(name, claimed)
