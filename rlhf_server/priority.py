"""Lower the CPU priority of a terminal's processes.

Rootless podman on Perlmutter gets no CPU cgroup controller (only memory and
pids are delegated), so --cpu-shares does nothing there. Niceness works for
our own processes on any host: a terminal started or restored with "nice"
(1-19) has every process in its containers reniced, so it yields the CPU to
terminals at normal priority. Processes the shell starts later inherit it.
Processes started by `exec` later (the /test run) do not.

Every process in a container's PID namespace is reniced, not only the
descendants of its init: tmux and the shell are started with `exec`, and
they live in that namespace too.
"""

import os
import subprocess
from pathlib import Path
from typing import Callable, Iterable, List, Set

from terminal_bench.terminal.container_cli import container_cli

PROJECT_LABEL = "com.docker.compose.project"


def _docker(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([*container_cli(), *args], capture_output=True, text=True)


def _pid_namespace(proc: Path, pid: str) -> str:
    """The PID namespace of a process, or "" if it is gone or not ours to read."""
    try:
        return os.readlink(proc / pid / "ns" / "pid")
    except OSError:
        return ""


def container_init_pids(project: str, docker: Callable[..., subprocess.CompletedProcess] = _docker) -> List[str]:
    """Host PIDs of the init process of each running container of a compose project.

    podman's `ps` reports them directly; podman-hpc's `inspect` fails on its
    squashed image store, so `ps` comes first. Docker's `ps` has no Pid, so
    there each container is inspected instead.
    """
    label = f"label={PROJECT_LABEL}={project}"
    listed = docker("ps", "--filter", label, "--format", "{{.Pid}}")
    pids = listed.stdout.split() if listed.returncode == 0 else []
    if pids and all(pid.isdigit() for pid in pids):
        return [pid for pid in pids if pid != "0"]
    listed = docker("ps", "-q", "--filter", label)
    pids = []
    for container in listed.stdout.split() if listed.returncode == 0 else []:
        inspected = docker("inspect", "--format", "{{.State.Pid}}", container)
        pid = inspected.stdout.strip() if inspected.returncode == 0 else ""
        if pid.isdigit() and pid != "0":
            pids.append(pid)
    return pids


def renice_namespaces(
    init_pids: Iterable[str],
    nice: int,
    proc: Path = Path("/proc"),
    setpriority: Callable[[int, int, int], None] = os.setpriority,
) -> int:
    """Renices every process in the PID namespaces of init_pids. Returns how many.

    A process that exits meanwhile, or belongs to a subordinate uid we may not
    renice, is skipped.
    """
    namespaces: Set[str] = {ns for ns in (_pid_namespace(proc, pid) for pid in init_pids) if ns}
    if not namespaces:
        return 0
    reniced = 0
    for entry in proc.iterdir():
        if entry.name.isdigit() and _pid_namespace(proc, entry.name) in namespaces:
            try:
                setpriority(os.PRIO_PROCESS, int(entry.name), nice)
                reniced += 1
            except OSError:
                pass
    return reniced


def lower_priority(project: str, nice: int, docker: Callable[..., subprocess.CompletedProcess] = _docker) -> int:
    """Renices a compose project's processes to nice; never raises. Returns how many."""
    try:
        return renice_namespaces(container_init_pids(project, docker), nice)
    except Exception as error:  # best effort: a sandbox at normal priority still works
        print(f"Could not renice {project}: {error}")
        return 0


def parse_nice(data: dict) -> int:
    """The request's "nice" (0 when absent). Raises ValueError outside 0-19."""
    nice = data.get("nice", 0)
    if not isinstance(nice, int) or isinstance(nice, bool) or not 0 <= nice <= 19:
        raise ValueError(f"nice must be an integer from 0 to 19, got {nice!r}")
    return nice
