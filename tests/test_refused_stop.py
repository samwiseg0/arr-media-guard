# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 samwiseg0
"""A stop that the system refuses (docs/design.md, "A refused stop"). The refusing fixture makes each SIGKILL and
SIGTERM to another process raise PermissionError, as a security module does. The job keeps its own event, the log gets
one line per child, the job never waits for the child, and a thread reaps the child after it ends."""
import io, json, os, shutil, signal, subprocess, sys, threading, time

import pytest

import amg

hook = amg.load("arr_media_guard_refused")
ff = hook.ff
NO_PID = (1 << 22) + 1   # above the kernel's PID_MAX_LIMIT, so no process has it
LINE = "The system refused AMG's stop of its own child process {} ({}). A security module refused the signal. The process runs to its end on its own."


@pytest.fixture
def refusing(monkeypatch):
    """Refuse SIGKILL and SIGTERM to every process but this one. Yields the lines of ff.refused()."""
    def refuse(f):
        def call(pid, sig):
            if sig in (signal.SIGKILL, signal.SIGTERM) and pid != os.getpid():
                raise PermissionError(13, "Permission denied")
            return f(pid, sig)
        return call
    monkeypatch.setattr(os, "kill", refuse(os.kill))
    monkeypatch.setattr(os, "killpg", refuse(os.killpg))
    monkeypatch.setattr(ff, "LEFT", set())
    said = []
    monkeypatch.setattr(ff, "SAY", said.append)
    yield said


def gone(pid, secs=5):
    """Whether pid is gone from /proc within secs, so no zombie of it stays."""
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if not os.path.exists(f"/proc/{pid}"):
            return True
        time.sleep(0.05)
    return False


def pid_of(line):
    return int(line.split("child process ")[1].split()[0])


def test_a_refused_stop_lets_the_child_end_and_a_thread_reaps_it(refusing):
    """A real child: stop() returns at once, the child runs to its end at nice 19, and the thread reaps it and runs
    then() once. A second stop() of it logs nothing new."""
    p, ended = subprocess.Popen(["sleep", "0.5"]), []
    t = time.monotonic()
    assert ff.stop(p, lambda: ended.append(1)) is False and ff.stop(p, lambda: ended.append(1)) is False
    assert time.monotonic() - t < 0.3 and p.returncode is None
    assert refusing == [LINE.format(p.pid, "sleep")]
    assert os.getpriority(os.PRIO_PROCESS, p.pid) == 19
    assert gone(p.pid)
    time.sleep(0.1)   # the thread stores the code and runs then() after it reaps
    assert p.returncode == 0 and ended == [1] and ff.LEFT == set()


def test_a_stop_that_goes_out_kills_and_reaps_the_child():
    p, ended = subprocess.Popen(["sleep", "30"]), []
    assert ff.stop(p, lambda: ended.append(1)) is True and ff.stop(p, lambda: ended.append(1)) is True
    assert p.returncode == -signal.SIGKILL and ended == [1]


def test_a_refused_stop_lowers_the_whole_group_of_a_leader(refusing):
    """A child of its own session leads a group, as the venv helpers do. Each process of the group gets nice 19."""
    p = subprocess.Popen(["sh", "-c", "sleep 0.6 & exec sleep 0.6"], start_new_session=True)
    for _ in range(50):
        if kids := open(f"/proc/{p.pid}/task/{p.pid}/children").read().split():
            break
        time.sleep(0.02)
    assert ff.stop(p) is False
    assert [os.getpriority(os.PRIO_PROCESS, int(k)) for k in (p.pid, *kids)] == [19, 19]
    assert gone(p.pid)


def test_each_refused_child_gets_one_line(refusing):
    """A scan stop kills the children every 0.2 s until its threads end. Each child that refuses gets one line."""
    p = subprocess.Popen(["sleep", "0.3"])
    try:
        for _ in range(3):
            for pid in ff.kill_children():
                ff.refused(pid)
        assert refusing == [LINE.format(p.pid, "sleep")]
    finally:
        p.wait()


def test_the_line_goes_in_the_decision_log(settings, tmp_path):
    settings(log=str(tmp_path / "log"))
    ff.SAY("a line")
    rec = json.loads((tmp_path / "log").read_text())
    assert (rec["source"], rec["result"], rec["note"]) == ("stop", "warning", "a line")


def test_a_pipe_gives_each_line_and_each_read_whole():
    """Each child writes twice, 0.1 s apart, so a line and a read span two reads of the pipe."""
    p, q = (subprocess.Popen(["sh", "-c", f"printf '{a}'; sleep 0.1; printf '{b}'"], stdout=subprocess.PIPE) for a, b in (("a\\nb", "cdef"), ("x\\ny", "z\\nw")))
    pipe = ff.Pipe(p, 5)
    assert pipe.read(5) == b"a\nbcd" and pipe.read(9) == b"ef" and pipe.read(1) == b""
    assert list(ff.Pipe(q, 5).lines()) == ["x", "yz", "w"]
    p.wait(), q.wait()


def test_a_refused_kill_in_the_signal_handler_raises_nothing(refusing):
    """ff.on_stop() runs in a signal handler. A refused kill there raises nothing, and the stop stays recorded."""
    p = subprocess.Popen(["sleep", "0.3"])
    try:
        ff.on_stop(signal.SIGTERM, None)
        assert ff.STOP["term"] == signal.SIGTERM and p.pid in ff.kill_children() and p.poll() is None
    finally:
        p.wait()


def test_a_refused_stop_keeps_the_yield_of_the_whole_file_check(refusing, monkeypatch, tmp_path):
    """The case of the report: the zero scan yields to an import while the read pass runs. The yield ends the check
    before the read pass ends, and the thread closes its pipe after it ends."""
    path = tmp_path / "a.mkv"
    path.write_bytes(os.urandom(4 << 20))
    started = []
    monkeypatch.setattr(ff, "popen", lambda use, argv, **kw: started.append(subprocess.Popen(["sleep", "30"], **kw)) or started[-1])
    monkeypatch.setattr(hook, "WHOLE_ASK", 0)

    def ask():
        raise hook.subtitles.Yielded("an import waits")
    with pytest.raises(hook.subtitles.Yielded):
        hook.whole_check(str(path), ask)
    p, = started
    assert p.returncode is None and os.path.exists(f"/proc/{p.pid}")   # the check ended first
    assert refusing == [LINE.format(p.pid, "sleep")]
    subprocess.run(["sh", "-c", f"kill {p.pid}"], check=True)   # the refusing fixture covers only this process
    assert gone(p.pid)
    for _ in range(100):
        if p.stderr.closed:
            break
        time.sleep(0.05)
    assert p.stderr.closed and p.returncode == -signal.SIGTERM   # the thread stores the code before it closes the pipe


@pytest.fixture
def slow_mkvmerge(tmp_path, monkeypatch):
    """An mkvmerge first on PATH that runs for the seconds of its first argument. Gives pid(), its pid."""
    (tmp_path / "mkvmerge").write_text('#!/bin/sh\necho $$ > "$0.pid"\nexec sleep "$1"\n')
    (tmp_path / "mkvmerge").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    return lambda: int((tmp_path / "mkvmerge.pid").read_text())


def test_a_refused_stop_keeps_the_timeout_of_a_run(refusing, slow_mkvmerge):
    """subprocess.run() kills at its timeout and then waits. ff.run() raises the timeout at once and leaves the reap to
    its thread."""
    t = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        ff.run(None, ["mkvmerge", "2"], timeout=0.3, capture_output=True, text=True)
    assert time.monotonic() - t < 1.6
    line, = refusing
    assert line == LINE.format(pid_of(line), "sleep") and gone(pid_of(line))


def test_a_refused_stop_of_a_write_in_a_swap_waits_for_the_writer(refusing, slow_mkvmerge, monkeypatch):
    """In a remux.Swap the caller removes the temp file after a stop. So a write waits for its writer, and then raises
    the stop."""
    monkeypatch.setitem(ff.STOP, "cut", 1)
    signal.signal(signal.SIGTERM, ff.on_stop)
    threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM)).start()
    t = time.monotonic()
    with pytest.raises(SystemExit):
        ff.run(None, ["mkvmerge", "0.8"], write=True)
    assert time.monotonic() - t >= 0.8 and not os.path.exists(f"/proc/{slow_mkvmerge()}")   # ended and reaped
    assert refusing == [LINE.format(slow_mkvmerge(), "sleep")]


def test_a_stand_in_clock_never_moves_the_timeout_of_a_child(slow_mkvmerge, monkeypatch):
    """A test's stand-in for time.monotonic moves the job's time limit and never the timeout of a child, as with
    subprocess.run() alone. A clock that leaps 1000 s at each read leaves a run of 0.6 s whole."""
    leap = iter(range(10 ** 12, 10 ** 13, 1000))
    monkeypatch.setattr(time, "monotonic", lambda: float(next(leap)))
    assert ff.run(None, ["mkvmerge", "0.6"], timeout=60).returncode == 0


def test_a_refused_stop_keeps_a_recorded_stop_of_a_run(refusing, slow_mkvmerge):
    """A SIGTERM lands while ff.run() waits. Its kill is refused, and the run raises the stop at the next TICK."""
    signal.signal(signal.SIGTERM, ff.on_stop)
    threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM)).start()
    t = time.monotonic()
    with pytest.raises(SystemExit) as got:
        ff.run(None, ["mkvmerge", "1.5"])
    assert got.value.code == 128 + signal.SIGTERM and time.monotonic() - t < 1.2
    line, = refusing
    assert gone(pid_of(line))


@pytest.fixture
def slow_ffprobe(tmp_path, monkeypatch):
    """An ffprobe first on PATH that prints one packet line and then runs on for a second."""
    (tmp_path / "ffprobe").write_text("#!/bin/sh\necho 0,0.000000,0.000000,0.040000,10,100\nexec sleep 1\n")
    (tmp_path / "ffprobe").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")


def test_a_refused_stop_keeps_the_timeout_of_a_pipe_read(refusing, slow_ffprobe, tmp_path):
    t = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        hook.packet_places("a.mkv", str(tmp_path), 0.3)
    assert time.monotonic() - t < 0.9
    line, = refusing
    assert line == LINE.format(pid_of(line), "sleep") and gone(pid_of(line))


def test_a_refused_stop_keeps_a_recorded_stop_of_a_pipe_read(refusing, slow_ffprobe):
    signal.signal(signal.SIGTERM, ff.on_stop)
    threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM)).start()
    t = time.monotonic()
    with pytest.raises(SystemExit):
        hook.ffprobe_packets("a.mkv", 60, lambda *a: None)
    assert time.monotonic() - t < 0.9
    line, = refusing
    assert gone(pid_of(line))


def test_ctrl_c_ends_a_run_and_stops_its_child(slow_mkvmerge, tmp_path):
    """Ctrl+C raises KeyboardInterrupt in the waiting thread. ff.run() stops the child and waits for its thread."""
    threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGINT)).start()
    t = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        ff.run(None, ["mkvmerge", "30"])
    assert time.monotonic() - t < 1.5 and not os.path.exists(f"/proc/{slow_mkvmerge()}")   # killed and reaped


def test_a_refused_stop_keeps_the_timeout_of_the_packet_read(refusing, tmp_path, monkeypatch):
    """packet_read() gives an error for a timeout, as for any read that fails, and never a verdict."""
    (tmp_path / "ffprobe").write_text("#!/bin/sh\ncase \"$*\" in *packet=*) exec sleep 1;; esac\n"
                                      """echo '{"format": {"format_name": "avi"}, "streams": [{"index": 0, "codec_type": "audio"}]}'\n""")
    (tmp_path / "ffprobe").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(hook, "read_time", lambda path, what: (0.3, None))
    (tmp_path / "a.avi").write_bytes(b"x")
    assert hook.packet_read(str(tmp_path / "a.avi"), 0) == {"error": "ffprobe stopped after 0 s"}
    line, = refusing
    assert gone(pid_of(line))


def test_a_pipe_read_closes_its_pipe_so_a_refused_child_that_writes_on_ends(refusing, tmp_path, monkeypatch):
    """A pipe read that ends early closes the pipe before the stop. A child that refused the stop and writes on then
    gets SIGPIPE and ends, and never blocks on a full pipe."""
    (tmp_path / "ffprobe").write_text("#!/bin/sh\necho 0,0.000000,0.040000\nsleep 0.2\nexec yes 0,0.000000,0.040000\n")
    (tmp_path / "ffprobe").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")

    def add(*a):
        raise ValueError("a bad packet")
    with pytest.raises(ValueError, match="a bad packet"):
        hook.ffprobe_packets("a.mkv", 60, add)
    line, = refusing
    assert gone(pid_of(line))


def test_a_refused_stop_keeps_the_error_of_a_pipe_read(refusing, slow_ffprobe):
    def add(*a):
        raise ValueError("a bad packet")
    t = time.monotonic()
    with pytest.raises(ValueError, match="a bad packet"):
        hook.ffprobe_packets("a.mkv", 60, add)
    assert time.monotonic() - t < 0.9
    line, = refusing
    assert gone(pid_of(line))


@pytest.fixture
def helper(tmp_path, settings):
    """lid_dir with a venv Python that runs the shell script it gets, for checks.lid_cli()."""
    lid_dir = tmp_path / "lid"
    (lid_dir / "venv" / "bin").mkdir(parents=True)
    (lid_dir / "ready").write_text("")
    settings(lid_dir=str(lid_dir), state_dir=str(tmp_path))

    def put(script):
        py = lid_dir / "venv" / "bin" / "python"
        py.write_text("#!/bin/sh\n" + script)
        py.chmod(0o755)
    return put


def test_a_refused_stop_keeps_the_timeout_of_a_helper(refusing, helper):
    helper("exec sleep 1\n")
    t = time.monotonic()
    assert hook.lid_cli("/m/x.mkv", 0, {}, ("und",), 0.3, False) == {"why": "no answer in 0 seconds"}
    assert time.monotonic() - t < 0.9
    line, = refusing
    assert line == LINE.format(pid_of(line), "sleep") and gone(pid_of(line))


def test_a_refused_stop_keeps_a_recorded_stop_of_a_helper(refusing, helper):
    """A stop lands while the helper runs, long before its timeout. The job raises the stop at the next TICK."""
    helper("exec sleep 1.5\n")
    signal.signal(signal.SIGTERM, ff.on_stop)
    threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM)).start()
    t = time.monotonic()
    with pytest.raises(SystemExit):
        hook.lid_cli("/m/x.mkv", 0, {}, ("und",), 60, False)
    assert time.monotonic() - t < 1.2
    line, = refusing
    assert gone(pid_of(line))


def test_a_window_that_refused_its_stop_counts_what_its_decoder_read(refusing, tmp_path, monkeypatch, settings):
    """The read cap stops the window. The decoder refuses the stop and runs on, so the job never reaps it, and the
    window counts the bytes the decoder read up to the stop."""
    settings(state_dir=str(tmp_path))
    (tmp_path / "ffmpeg").write_text('#!/bin/sh\nwhile [ "$1" != -i ]; do shift; done\ncat "$2" > /dev/null\nexec sleep 1\n')
    (tmp_path / "ffmpeg").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(hook.arr_decide, "VIDEO_MAX_READ", 1 << 20)
    (tmp_path / "a.mkv").write_bytes(bytes(2 << 20))
    t = time.monotonic()
    out = hook.window(str(tmp_path / "a.mkv"), 0, 10)
    assert time.monotonic() - t < 0.9 and out["stopped"] == "read over 1 MiB" and out["read"] >= 2 << 20, out
    line, = refusing
    assert gone(pid_of(line))


def test_the_lines_of_a_helper_reach_the_log(helper, monkeypatch):
    """A helper in the venv has no log, so its JSON answer carries its lines, and lid_cli() writes them."""
    said = []
    monkeypatch.setattr(ff, "SAY", said.append)
    helper(f"echo {json.dumps(json.dumps({'spans': [], 'refused': ['a line']}))}\n")
    assert hook.lid_cli("/m/x.mkv", 0, {}, (), 30, False, speech=True) == {"spans": []} and said == ["a line"]


def test_a_refused_sigterm_to_the_worker_is_logged_and_the_listener_still_waits(refusing, monkeypatch, settings):
    """The listener stops its worker with SIGTERM. A refused one gets the line, and the listener waits for the worker,
    which ends on its own."""
    serve = hook.arr_serve
    kids = []

    class Server:
        queued, timeout = True, None

        def __init__(self, *a):
            pass

        def handle_request(self):   # the second pass takes a SIGTERM, as a container stop sends it
            if kids:
                os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)

        def server_close(self):
            pass
    monkeypatch.setattr(serve, "Server", Server)
    monkeypatch.setattr(serve, "listen_config", lambda: (b"", ""))
    monkeypatch.setattr(serve, "start_check", lambda: None)
    monkeypatch.setattr(hook.runner, "ensure_worker", lambda spawn: None if kids else kids.append(subprocess.Popen(["sleep", "0.5"], start_new_session=True)) or kids[0])
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(hook, "SERVE", False)   # main() sets these for the life of the process
    monkeypatch.setattr(hook.store, "wait", hook.store.wait)
    monkeypatch.setattr(serve.Handler, "auth", None)
    sigint = signal.getsignal(signal.SIGINT)
    try:
        serve.main([])
    finally:
        signal.signal(signal.SIGINT, sigint)
    p, = kids
    assert refusing == [LINE.format(p.pid, "sleep")] and p.returncode == 0


def test_a_refused_stop_of_a_plain_write_in_a_swap_step_gets_its_line(refusing, tmp_path, monkeypatch):
    """remux.trim_inputs() runs mkvextract in a Swap step, as repack() runs mkvmerge. A SIGTERM lands and the system
    refuses the kill of ff.on_stop(). The write logs its line, waits for mkvextract, and raises the stop."""
    (tmp_path / "mkvextract").write_text('#!/bin/sh\necho $$ > "$0.pid"\nexec sleep 1.2\n')
    (tmp_path / "mkvextract").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setitem(ff.STOP, "cut", 1)
    signal.signal(signal.SIGTERM, ff.on_stop)
    threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM)).start()
    t = time.monotonic()
    with pytest.raises(SystemExit):
        hook.remux.trim_inputs("/m/a.mkv", {"tracks": [{"id": 1}]}, {"trim": [1]}, str(tmp_path))
    pid = int((tmp_path / "mkvextract.pid").read_text())
    assert time.monotonic() - t >= 1.2 and not os.path.exists(f"/proc/{pid}")   # ended and reaped
    assert refusing == [LINE.format(pid, "sleep")]


def test_a_refused_stop_of_a_read_in_a_swap_keeps_its_timeout(refusing, slow_mkvmerge, monkeypatch):
    """A read in a Swap step, as Swap.sync() reads mkvmerge -J of the temp file, writes no temp file. Its timeout ends
    the wait, as outside a Swap."""
    monkeypatch.setitem(ff.STOP, "cut", 1)
    t = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        hook.run_bounded(["mkvmerge", "2.5"], 0.3, capture_output=True, text=True)
    assert time.monotonic() - t < 1.6
    assert refusing == [LINE.format(slow_mkvmerge(), "sleep")] and gone(slow_mkvmerge())


@pytest.mark.parametrize("secs", [0.45, 0.6, 0.8])
def test_a_refused_kill_at_the_timeout_of_subprocess_run_keeps_the_timeout(refusing, slow_mkvmerge, secs):
    """subprocess.run() kills its child at its timeout. The refused kill raises PermissionError, and Popen waits for
    the child. A child that ends before aside() raises its own timeout ends the run with that PermissionError, and
    ff.run() raises the timeout it came from."""
    with pytest.raises(subprocess.TimeoutExpired):
        hook.run_bounded(["mkvmerge", str(secs)], 0.2, capture_output=True, text=True)
    assert gone(slow_mkvmerge())


def test_the_time_limit_of_a_job_survives_a_refused_kill_in_an_audio_sample(refusing, tmp_path, monkeypatch):
    """checks.sample() cuts its timeout to the job's time left, see run_bounded(). The time limit ends in the decode and
    the system refuses the kill. The job gets OutOfTime, its own event."""
    (tmp_path / "ffmpeg").write_text("#!/bin/sh\nexec sleep 0.6\n")
    (tmp_path / "ffmpeg").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    hook.config.DEADLINE.start(0.2)
    with pytest.raises(hook.content.OutOfTime):
        hook.sample("/m/a.mkv", 0, 0)


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg and ffprobe")
def test_a_whole_hevc_read_logs_no_refused_stop(refusing, tmp_path):
    """hevc_packets() reads every packet to the end of the pipe. ffmpeg then ends on its own, so no stop is due."""
    if " libx265 " not in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout:
        pytest.skip("needs libx265")
    path = str(tmp_path / "h.mkv")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x36:rate=24:duration=2", "-c:v", "libx265", "-preset",
                    "ultrafast", "-x265-params", "log-level=error", path], check=True)
    assert len(list(hook.proof.hevc_packets(path, 0, 60))) == 48
    time.sleep(0.5)
    assert refusing == []


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("mkvmerge")), reason="needs ffmpeg and mkvmerge")
def test_a_failed_proof_read_logs_the_refused_stop_of_each_read_in_flight(refusing, tmp_path, monkeypatch):
    """A proof read that fails ends the proof at once. The proof stops the child of each read in flight first, and a
    refused one gets its line before prove() raises."""
    src, tmp = tmp_path / "a.mkv", tmp_path / "b.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x36:rate=24:duration=1", "-c:v", "libx264", "-preset",
                    "ultrafast", str(src)], check=True)
    subprocess.run(["mkvmerge", "-q", "-o", str(tmp), str(src)], check=True)
    started, kids = threading.Event(), []

    def hashes(path, *a, **k):   # the read of tmp waits for its child, and the read of src fails
        if path == str(tmp):
            kids.append(subprocess.Popen(["sleep", "1.5"]))
            started.set()
            kids[0].wait()
            return {}, {}
        started.wait(10)
        raise RuntimeError("the read failed")
    monkeypatch.setattr(hook.proof, "packet_hashes", hashes)
    with pytest.raises(RuntimeError, match="the read failed"):
        hook.prove(str(src), str(tmp), [], str(tmp_path))
    p, = kids
    assert LINE.format(p.pid, "sleep") in refusing and gone(p.pid)


def test_kill_sends_nothing_to_pid_0_pid_1_or_a_negative_pid(monkeypatch):
    """Pid 0 names the group of the caller, pid 1 init, and a negative pid a group or every process. kill() sends them
    nothing and reports them gone. The test fakes os.kill and os.killpg, so no signal goes out."""
    sent = []
    monkeypatch.setattr(os, "kill", lambda *a: sent.append(a))
    monkeypatch.setattr(os, "killpg", lambda *a: sent.append(a))
    assert all(ff.kill(pid, sig) for pid in (0, 1, -1, -4242) for sig in (signal.SIGKILL, signal.SIGTERM))
    assert sent == []


def test_a_stop_gives_the_answer_of_the_child_when_a_member_of_its_group_takes_the_signal(monkeypatch):
    """killpg() succeeds when any member of the group takes the signal. The child that refused it runs on, so kill()
    gives the answer of the child. A refused killpg() refused every member, so kill() asks no second time."""
    sent = []

    def took(pid, sig):
        sent.append(("group", pid))

    def refuse(how):
        def call(pid, sig):
            sent.append((how, pid))
            raise PermissionError(13, "Permission denied")
        return call
    monkeypatch.setattr(os, "killpg", took)
    monkeypatch.setattr(os, "kill", refuse("child"))
    assert ff.kill(NO_PID) is False and sent == [("group", NO_PID), ("child", NO_PID)]
    sent.clear()
    monkeypatch.setattr(os, "killpg", refuse("group"))
    assert ff.kill(NO_PID) is False and sent == [("group", NO_PID)]

    def ended(pid, sig):   # a child that ended and was reaped between the listing of the children and the kill
        raise ProcessLookupError(3, "No such process")
    monkeypatch.setattr(os, "killpg", ended)
    monkeypatch.setattr(os, "kill", ended)
    assert ff.kill(NO_PID) is True


def test_a_new_process_with_the_pid_of_a_refused_one_gets_its_line_and_nice_19(monkeypatch):
    """LEFT keys each child that refused its stop by its pid and its start time. The kernel may give the pid of such a
    child, after it ended, to a new child, which then gets its own line and nice 19. Here a stand-in start time plays
    the new child, and a stand-in lower() keeps the nice value of the real one. The real child inherits the nice value
    of pytest, 19 under "nice -n 19", so a stand-in nice value of 0 plays a child that runs above nice 19."""
    said, lowered = [], []
    monkeypatch.setattr(ff, "SAY", said.append)
    monkeypatch.setattr(ff, "LEFT", set())
    monkeypatch.setattr(ff, "lower", lowered.append)
    p = subprocess.Popen(["sleep", "5"])
    priority = os.getpriority
    monkeypatch.setattr(os, "getpriority", lambda which, who: 0 if (which, who) == (os.PRIO_PROCESS, p.pid) else priority(which, who))
    try:
        start = ff.started(p.pid)
        assert start > ff.started(os.getpid()) > 0 and ff.started(NO_PID) is None
        starts = iter([start, start, start + 1])
        monkeypatch.setattr(ff, "started", lambda pid: next(starts))
        ff.refused(p.pid)
        ff.refused(p.pid)   # the same process gets one line
        ff.refused(p.pid)   # a new process with the same pid
        assert said == [LINE.format(p.pid, "sleep")] * 2 and lowered == [p.pid] * 2
    finally:
        assert p.pid > 1   # a child of this test, as kill() needs
        p.kill()
        p.wait()


def test_a_child_that_cannot_start_raises_its_own_permissionerror(tmp_path):
    """Only a PermissionError of the kill at the timeout turns back into that timeout. A program with no execute bit
    raises its PermissionError as it is."""
    (tmp_path / "mkvmerge").write_text("#!/bin/sh\n")
    with pytest.raises(PermissionError):
        ff.run(None, [str(tmp_path / "mkvmerge")], timeout=5)


@pytest.fixture
def attached(tmp_path):
    """A Matroska file with one attachment, id 1, and the path of the real mkvextract."""
    if not (shutil.which("ffmpeg") and shutil.which("mkvmerge") and shutil.which("mkvextract")):
        pytest.skip("needs ffmpeg and MKVToolNix")
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x36:rate=24:duration=1", "-c:v", "libx264", "-preset",
                    "ultrafast", str(tmp_path / "a.mkv")], check=True)
    (tmp_path / "cover.jpg").write_bytes(b"\xff\xd8\xff" + bytes(64))
    subprocess.run(["mkvmerge", "-q", "-o", str(tmp_path / "att.mkv"), "--attachment-mime-type", "image/jpeg", "--attach-file",
                    str(tmp_path / "cover.jpg"), str(tmp_path / "a.mkv")], check=True)
    return str(tmp_path / "att.mkv"), shutil.which("mkvextract")


@pytest.mark.parametrize("extract", [
    lambda path, folder: hook.remux.cover_files(path, [{"id": 1}], folder, "back", write=True),   # the cover read-back of resub()
    lambda path, folder: hook.remux.events_file(path, 1, "S_TEXT/ASS", folder)], ids=["cover read-back", "events file"])
def test_a_refused_stop_of_an_extract_in_a_swap_step_leaves_no_work_folder(refusing, attached, tmp_path, monkeypatch, extract):
    """Swap.close() removes the work folder after a stop, and mkvextract makes a missing output folder again. So an
    extract into the work folder waits for mkvextract, and the removed folder stays removed. The stand-in mkvextract
    extracts attachment 1 either way."""
    path, real = attached
    folder = tmp_path / "work"
    folder.mkdir()
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "mkvextract").write_text(f'#!/bin/sh\nsleep 0.8\nexec {real} "$1" attachments "$3"\n')
    (tmp_path / "bin" / "mkvextract").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setitem(ff.STOP, "cut", 1)
    signal.signal(signal.SIGTERM, ff.on_stop)
    sigterm = threading.Timer(0.2, os.kill, (os.getpid(), signal.SIGTERM))
    sigterm.start()
    try:
        with pytest.raises(SystemExit):
            extract(path, str(folder))
    finally:
        sigterm.join()   # the SIGTERM lands while ff.on_stop() takes it, also when the extract fails at once
    shutil.rmtree(folder)   # what Swap.close() does
    time.sleep(1.5)
    assert len(refusing) == 1 and not folder.exists()

