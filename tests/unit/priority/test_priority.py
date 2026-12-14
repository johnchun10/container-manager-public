"""Unit tests for renicing a terminal's processes (no Docker, a fake /proc)."""

import os
import subprocess

import pytest

from rlhf_server.priority import container_init_pids, parse_nice, renice_namespaces


def fake_proc(tmp_path, namespaces):
    """A /proc with one entry per pid, each linking to its PID namespace."""
    for pid, ns in namespaces.items():
        (tmp_path / pid / "ns").mkdir(parents=True)
        os.symlink(ns, tmp_path / pid / "ns" / "pid")
    (tmp_path / "self").mkdir()  # not a pid: ignored
    return tmp_path


def test_every_process_in_the_containers_namespaces_is_reniced(tmp_path):
    proc = fake_proc(tmp_path, {
        "100": "pid:[1]", "101": "pid:[1]",  # container A: init and an exec'd shell
        "200": "pid:[2]",                    # container B
        "300": "pid:[9]",                    # a rollout's container: untouched
    })
    calls = []
    count = renice_namespaces(["100", "200"], 19, proc, lambda which, pid, nice: calls.append((pid, nice)))
    assert count == 3 and sorted(calls) == [(100, 19), (101, 19), (200, 19)]


def test_processes_we_may_not_renice_are_skipped(tmp_path):
    proc = fake_proc(tmp_path, {"100": "pid:[1]", "101": "pid:[1]"})

    def setpriority(which, pid, nice):
        if pid == 101:
            raise PermissionError("subordinate uid")

    assert renice_namespaces(["100"], 19, proc, setpriority) == 1


def test_a_gone_container_renices_nothing(tmp_path):
    assert renice_namespaces(["404"], 19, fake_proc(tmp_path, {}), lambda *a: pytest.fail("reniced")) == 0


def test_init_pids_come_from_podman_ps():
    def docker(*args):
        assert args[:3] == ("ps", "--filter", "label=com.docker.compose.project=task_rid_test_container")
        return subprocess.CompletedProcess(args, 0, "4242\n4343\n", "")

    assert container_init_pids("task_rid_test_container", docker) == ["4242", "4343"]


def test_init_pids_fall_back_to_inspect_where_ps_has_no_pid():
    def docker(*args):
        if args[0] == "ps" and "--format" in args:  # docker: no such field
            return subprocess.CompletedProcess(args, 1, "", "template: can't evaluate field Pid")
        if args[0] == "ps":
            return subprocess.CompletedProcess(args, 0, "c1\nc2\n", "")
        return subprocess.CompletedProcess(args, 0, {"c1": "4242\n", "c2": "0\n"}[args[-1]], "")

    assert container_init_pids("task_rid_test_container", docker) == ["4242"]  # c2 is not running


@pytest.mark.parametrize("data, nice", [({}, 0), ({"nice": 19}, 19), ({"nice": 0}, 0)])
def test_parse_nice(data, nice):
    assert parse_nice(data) == nice


@pytest.mark.parametrize("bad", [20, -1, "19", True, 1.5])
def test_parse_nice_rejects_values_outside_0_to_19(bad):
    with pytest.raises(ValueError):
        parse_nice({"nice": bad})
