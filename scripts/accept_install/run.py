"""Build and install a wheel in independent venvs, with attributable evidence."""

import argparse
import hashlib
import json
import os
import platform
import shutil
import signal
import stat
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def result_code(statuses):
    statuses = list(statuses)
    if "fail" in statuses:
        return 1
    return 0 if statuses and all(s == "pass" for s in statuses) else 2


def clean_env(output):
    # Allowlist avoids cloud keys, proxy settings, user Python config, and pip config.
    env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "TMPDIR", "LANG") if k in os.environ}
    env.update(
        PYTHONNOUSERSITE="1",
        PIP_CONFIG_FILE=os.devnull,
        PIP_DISABLE_PIP_VERSION_CHECK="1",
        PIP_NO_CACHE_DIR="1",
        XDG_CACHE_HOME=str(output / "cache"),
    )
    return env


def guarded_env(output, events):
    guard = output / "guard"
    guard.mkdir(exist_ok=True)
    shutil.copyfile(HERE / "network_guard.py", guard / "network_guard.py")
    (guard / "sitecustomize.py").write_text("from network_guard import install\ninstall()\n")
    env = clean_env(output)
    env.update(
        PYTHONPATH=str(guard),
        E03_NETWORK_EVENTS=str(events),
        STRATA_EMBEDDING_PROVIDER="local",
        STRATA_LOCAL_EMBED_BACKEND="hash",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
    )
    return env


def source_snapshot(root=ROOT):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=root)

    files = {}
    for entry in git("ls-files", "-s", "-z").split(b"\0"):
        if not entry:
            continue
        meta, name = entry.split(b"\t", 1)
        mode = meta.split()[0].decode()
        relative = Path(os.fsdecode(name))
        path = root / relative
        entry = {"mode": mode}
        try:
            # Inspect the current filesystem, not just the recorded index mode.
            # Never follow a replaced parent directory into an unrelated tree.
            linked_parent = next(
                (
                    parent
                    for parent in reversed(relative.parents)
                    if parent != Path(".") and stat.S_ISLNK((root / parent).lstat().st_mode)
                ),
                None,
            )
            if linked_parent is not None:
                entry.update(
                    kind="ancestor-symlink", parent=str(linked_parent), target=os.readlink(root / linked_parent)
                )
            else:
                actual_mode = path.lstat().st_mode
                if stat.S_ISLNK(actual_mode):
                    data = os.fsencode(os.readlink(path))
                    entry.update(kind="symlink", sha256=hashlib.sha256(data).hexdigest())
                elif stat.S_ISREG(actual_mode):
                    entry.update(kind="file", sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                else:
                    entry.update(kind="non-file", actual_mode=actual_mode)
        except FileNotFoundError:
            entry["kind"] = "missing"
        except OSError as exc:
            entry.update(kind="unreadable", error=type(exc).__name__)
        files[os.fsdecode(name)] = entry
    return {
        "sha": git("rev-parse", "HEAD").decode().strip(),
        "tree": git("rev-parse", "HEAD^{tree}").decode().strip(),
        "dirty": bool(git("status", "--porcelain")),
        "content_sha256": hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest(),
        "files": files,
    }


def command(argv, *, cwd, env, log, timeout=180, input_text=None):
    start = datetime.now(timezone.utc)
    clock = time.monotonic()
    timed_out = False
    with log.open("w") as stream:
        try:
            proc = subprocess.Popen(
                [str(a) for a in argv],
                cwd=cwd,
                env=env,
                stdin=subprocess.PIPE,
                stdout=stream,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            try:
                proc.communicate(input_text, timeout=timeout)
                code = proc.returncode
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.communicate()
                stream.write("\nE03_TIMEOUT\n")
                timed_out = True
                code = 124
        except OSError as exc:
            stream.write("E03_COMMAND_START_FAILED: " + type(exc).__name__ + "\n")
            code = 127
    end = datetime.now(timezone.utc)
    executable = Path(argv[0]).resolve()
    return {
        "argv": [str(a) for a in argv],
        "cwd": str(cwd),
        "exit_code": code,
        "log": log.name,
        "status": "pass" if code == 0 else "fail",
        "timed_out": timed_out,
        "started_at_utc": start.isoformat(),
        "finished_at_utc": end.isoformat(),
        "started_at_shanghai": start.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
        "finished_at_shanghai": end.astimezone(ZoneInfo("Asia/Shanghai")).isoformat(),
        "duration_seconds": time.monotonic() - clock,
        "log_sha256": hashlib.sha256(log.read_bytes()).hexdigest(),
        "executable_sha256": hashlib.sha256(executable.read_bytes()).hexdigest() if executable.is_file() else None,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--wheelhouse", type=Path)
    args = parser.parse_args(argv)
    out = args.output.absolute()
    try:
        out.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        parser.error("OUTPUT_EXISTS: choose a new directory")
    env = clean_env(out)
    before = source_snapshot()
    report = dict(
        schema_version=1,
        source_sha=before["sha"],
        source_before=before,
        dirty=before["dirty"],
        started_at=datetime.now(timezone.utc).isoformat(),
        os=platform.platform(),
        arch=platform.machine(),
        commands=[],
        checks={},
        inputs={
            str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(HERE.glob("*.py"))
        },
    )

    def run(name, argv, **kwargs):
        row = command(argv, cwd=out, env=kwargs.pop("env", env), log=out / (name + ".log"), **kwargs)
        report["commands"].append(row)
        return row["exit_code"] == 0

    index = ["--no-index", "--find-links", str(args.wheelhouse.absolute())] if args.wheelhouse else []
    try:
        if not run("python", [args.python, "-c", "import sys;print(sys.version);assert sys.version_info >= (3,11)"]):
            report["checks"]["python"] = "fail"
        else:
            report["python"] = (out / "python.log").read_text().strip()
            build = out / "build-env/bin/python"
            built = (
                run("build-venv", [args.python, "-m", "venv", out / "build-env"])
                and run("build-deps", [build, "-m", "pip", "install", *index, "setuptools>=68", "wheel"])
                and run(
                    "wheel",
                    [
                        build,
                        "-m",
                        "pip",
                        "wheel",
                        "--no-deps",
                        "--no-build-isolation",
                        "--wheel-dir",
                        out / "wheels",
                        ROOT,
                    ],
                )
            )
            report["checks"]["build"] = "pass" if built else "fail"
            if built:
                run("build-freeze", [build, "-m", "pip", "freeze", "--all"])
                (wheel,) = (out / "wheels").glob("strata_memory_mcp-*.whl")
                report["wheel"] = {"file": wheel.name, "sha256": hashlib.sha256(wheel.read_bytes()).hexdigest()}
                for profile in ("base", "remote"):
                    py = out / f"{profile}-env/bin/python"
                    installed = (
                        run(profile + "-venv", [args.python, "-m", "venv", py.parents[1]])
                        and run(
                            profile + "-install",
                            [
                                py,
                                "-m",
                                "pip",
                                "install",
                                *index,
                                str(wheel) + ("[remote]" if profile == "remote" else ""),
                            ],
                        )
                        and run(profile + "-check", [py, "-m", "pip", "check"])
                    )
                    report["checks"][profile + "-install"] = "pass" if installed else "fail"
                    if not installed:
                        continue
                    run(profile + "-freeze", [py, "-m", "pip", "freeze", "--all"])
                    events = out / (profile + "-events.jsonl")
                    probe_env = guarded_env(out, events)
                    # Separate negative self-test evidence from workload event count.
                    self_env = dict(probe_env, E03_NETWORK_EVENTS=str(out / (profile + "-selftest.jsonl")))
                    check = run(
                        profile + "-guard-selftest",
                        [py, "-c", "import socket; socket.create_connection(('example.invalid',443))"],
                        env=self_env,
                    )
                    self_log = out / (profile + "-selftest.jsonl")
                    guard_ok = (
                        not check
                        and self_log.exists()
                        and "E03_NETWORK_BLOCKED" in (out / (profile + "-guard-selftest.log")).read_text()
                    )
                    report["commands"][-1]["expected_exit_code"] = 1
                    report["commands"][-1]["status"] = "pass" if guard_ok else "fail"
                    ok = run(
                        profile + "-probe",
                        [
                            py,
                            HERE / "probe.py",
                            "--output",
                            out / (profile + "-probe.json"),
                            "--palace",
                            out / (profile + "-palace"),
                            "--profile",
                            profile,
                        ],
                        env=probe_env,
                    )
                    no_events = not events.exists() or not events.read_text().strip()
                    report["checks"][profile + "-probe"] = "pass" if ok and guard_ok and no_events else "fail"
                    report["checks"][profile + "-network"] = "pass" if guard_ok and no_events and ok else "fail"
    except Exception as exc:
        report["checks"]["runner"] = "fail"
        report["error"] = type(exc).__name__ + ": " + str(exc)
    after = source_snapshot()
    report["source_after"] = after
    report["checks"]["source-unchanged"] = "pass" if before == after and not before["dirty"] else "fail"
    report["checks"]["semantic-local-no-egress"] = "blocked"
    report["limitations"] = [
        "No semantic weights or native-network isolation supplied; hashing is not semantic acceptance.",
        "No real HTTP/Gateway test; no historical release binary tested.",
    ]
    report["finished_at"] = datetime.now(timezone.utc).isoformat()
    report["started_at_shanghai"] = (
        datetime.fromisoformat(report["started_at"]).astimezone(ZoneInfo("Asia/Shanghai")).isoformat()
    )
    report["finished_at_shanghai"] = (
        datetime.fromisoformat(report["finished_at"]).astimezone(ZoneInfo("Asia/Shanghai")).isoformat()
    )
    code = result_code([*report["checks"].values(), *(r["status"] for r in report["commands"])])
    report["exit_code"] = code
    (out / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps({"report": str(out / "report.json"), "exit_code": code}))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
