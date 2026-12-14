from flask import Flask, request, jsonify
from terminal_bench.terminal import Terminal
from terminal_bench.handlers.trial_handler import TrialPaths, TaskPaths, Task
from pathlib import Path
import uuid
import subprocess
from typing import Dict, Set
from terminal_bench.terminal.tmux_session import TmuxSession
from terminal_bench.terminal.docker_compose_manager import DockerComposeManager
from terminal_bench.parsers.parser_factory import ParserFactory, ParserName
from terminal_bench.parsers.base_parser import UnitTestStatus
from terminal_bench.terminal.models import TerminalCommand
import yaml
import time
import random
import re
import string
import threading
import os
import re
from tmux import *
from rlhf_server.fork.fork_utils import *
from rlhf_server.fork.fork_pipeline import ForkPipeline
from rlhf_server.delete.deletion_pipeline import DeletionPipeline
from rlhf_server.networks.bridge_networks import BridgeNetworks
from rlhf_server.networks.network_utils import does_container_need_bridge_network
from rlhf_server.snapshot.snapshot_store import SnapshotNotFound, SnapshotStore, TerminalNotFound
from rlhf_server.priority import lower_priority, parse_nice

# Install and import terminal bench from this commit - 9f7cb4f4e1363db9c07e331ba81c99a02e5bafcd

app = Flask(__name__)

# Global dictionaries
terminals: Dict[str, Terminal] = {}
sessions: Dict[str, TmuxSession] = {}
trial_path: Dict[str, TrialPaths] = {}
task_paths: Dict[str, TaskPaths] = {}
ongoing_forks: Set[str] = set()

# path = "/home/bk478/susRL/tv-cache/data/appworld-train"
# path = "../env_bench/tasks"
rollout_env_id = {}
task_dir_env_id = {}
terminal_state_dict = {}
last_executed_command = {}
panelog_forked_terminal_dict = {}
terminal_to_network: Dict[str, str] = {}

# Single lock for all dictionaries
state_lock = threading.Lock()
fork_save_lock = threading.Lock()
hash_lock = threading.Lock()
fork_lock = threading.Lock()

# path = "/home/bk478/susRL/tv-cache/data/appworld-train"
# path = "../tasks"
TASKS_ROOT = os.getenv("TASKS_ROOT", "../tasks") 
FLASK_PORT = int(os.getenv("FLASK_PORT", "9901"))
path = TASKS_ROOT
enable_caching = os.getenv("ENABLE_CACHING", "0") == "1"
enable_hashing = False

start_semaphore = threading.Semaphore(20)
bridge_networks = BridgeNetworks(100)

fork_pipeline = ForkPipeline(
    terminals=terminals,
    state_lock=state_lock,
    sessions=sessions,
    last_executed_command=last_executed_command,
    panelog_forked_terminal_dict=panelog_forked_terminal_dict,
    task_paths=task_paths,
    rollout_env_id=rollout_env_id,
    task_dir_env_id=task_dir_env_id,
    trial_path=trial_path,
    terminal_to_network=terminal_to_network,
    bridge_networks=bridge_networks
)

deletion_pipeline = DeletionPipeline(
    terminals=terminals,
    state_lock=state_lock
)

snapshot_store = SnapshotStore(fork_pipeline)



@app.route('/start', methods=['POST'])
def start_terminal():
    start_time = time.perf_counter()
    data = request.json
    print("Received start request with data:", data)
    task_name = data['task_name']
    try:
        nice = parse_nice(data)  # optional: run this terminal at lower CPU priority
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if 'rollout_id' not in data:
        rollout_id = str(uuid.uuid4())
    else:
        rollout_id = data['rollout_id']
    
    terminal_id = f'term_{rollout_id}'
    
    docker_compose_path = Path(f"{path}/{task_name}/docker-compose.yaml")
    if not docker_compose_path.exists():
        print(f"Error: docker-compose.yaml not found for task {task_name} at {docker_compose_path}")
        return jsonify({"error": f"File {docker_compose_path} does not exist"}), 400
    
    client_image_name = f'{task_name}_{rollout_id}_test'
    client_container_name = f'{client_image_name}_container'
    docker_image_name_prefix = f'{client_image_name}_docker'
    
    trial_paths = TrialPaths(Path(f'../runs/{client_image_name}'), task_name, 'trial_{}'.format(rollout_id))
    trial_paths.mkdir()

    bridge_network_name = None
    network_required = does_container_need_bridge_network(docker_compose_path)

    if network_required:
        bridge_network_name = bridge_networks.get_network()
        print(f'Compose file at {docker_compose_path} needs bridge network, so using {bridge_network_name}')
        with state_lock:
            terminal_to_network[terminal_id] = bridge_network_name

    
    end_time = time.perf_counter()
    print(f"Initialized terminal in {(end_time - start_time):.2f} seconds")

    retries = 0
    last_error = 'failed after 5 retries'

    while retries < 5:
        try:
            start_semaphore.acquire()

            terminal = Terminal(
                client_container_name=client_container_name,
                client_image_name=client_image_name,
                docker_image_name_prefix=docker_image_name_prefix,
                docker_compose_path=docker_compose_path,
                sessions_logs_path=trial_paths.sessions_path,
                agent_logs_path=trial_paths.agent_logging_dir,
                commands_path=trial_paths.commands_path,
                no_rebuild=False,
                cleanup=True,
                livestream=False,
                disable_recording=True,
                bridge_network_name=bridge_network_name
            )

            st = time.perf_counter()
            terminal.start()
            et = time.perf_counter()
            print(f"Terminal started in {(et - st):.2f} seconds")
            st = time.perf_counter()
            session = terminal.create_session(session_name="agent", is_active_stream=False, as_configured_user=True)
            
            with state_lock:
                terminals[terminal_id] = terminal
                sessions[terminal_id] = session
                trial_path[terminal_id] = trial_paths
                task_paths[terminal_id] = TaskPaths(input_path=Path(f"{path}/{task_name}"))
                rollout_env_id[terminal_id] = rollout_id

            et = time.perf_counter()

            print(f"Session created in {(et - st):.2f} seconds")
            
            if enable_caching:
                setup_tmux_res_in_container(container_name=client_container_name)
                session.send_keys([f"source {container_resurrect_path}/scripts/startup.sh", 'Enter'], min_timeout_sec=0.1)
            if nice:
                print(f"Reniced {lower_priority(client_container_name, nice)} processes of {terminal_id} to {nice}")
            return jsonify({"id": terminal_id}), 200
        
        except Exception as e:
            print(f"Error starting terminal for task {task_name}: {e}, RETRYING: {retries} times")
            last_error = e  # `e` is unbound once the except block ends
            retries += 1
            time.sleep(2)
        
        finally:
            start_semaphore.release()

    return jsonify({"error": str(last_error)}), 500


@app.route('/done_forking', methods=['POST'])
def done_forking():
    data = request.json
    if "id" not in data:
        return jsonify({"error": "No terminal id provided to check done forking"}), 400
    
    new_terminal_id = data['id']

    done_terminal_id = fork_pipeline.check_fork_complete(new_terminal_id)

    done = done_terminal_id == new_terminal_id
    
    return jsonify({"done": done}), 200


@app.route('/fork_async', methods=['POST'])
def async_terminal():
    data = request.json
    if "id" not in data:
        return jsonify({"error": "No terminal id provided"}), 400
    
    terminal_id = data['id']
    
    async_commit_id = fork_pipeline.fork_async(terminal_id=terminal_id)
    # async_commit_id is also the new terminal Id

    return jsonify({"id": async_commit_id}), 200


@app.route('/fork', methods=['POST'])
def fork_terminal():

    data = request.json
    if "id" not in data:
        return jsonify({"error": "No terminal id provided"}), 400
    terminal_id = data['id']
    
    new_terminal_id = fork_pipeline.fork_priority(terminal_id=terminal_id)

    return jsonify({"id": new_terminal_id}), 200

"""
Save a terminal as a cold snapshot: commit its containers to images and keep
them, without starting anything. The terminal keeps running.
Arguments:
- id: terminal id (str)
Returns:
- snapshot_id: id to pass to /restore and /delete_snapshot (str)
"""
@app.route('/snapshot', methods=['POST'])
def snapshot_terminal():
    data = request.json
    if "id" not in data:
        return jsonify({"error": "No terminal id provided"}), 400
    try:
        snapshot_id = snapshot_store.snapshot(data['id'])
        return jsonify({"snapshot_id": snapshot_id,
                        "layer_bytes": snapshot_store.layer_bytes(snapshot_id)}), 200
    except TerminalNotFound:
        return jsonify({"error": "Terminal not found"}), 404
    except Exception as e:
        print(f"Error snapshotting terminal {data['id']}: {e}")
        return jsonify({"error": str(e)}), 500


"""
Start a new terminal from a snapshot. A snapshot can be restored any number
of times; each restore is independent of the others and of the snapshot.
Arguments:
- snapshot_id: id from /snapshot (str)
- nice: optional, 0-19: renice the terminal's processes (rlhf_server/priority.py);
  /start takes it too
Returns:
- id: the new terminal's id (str)
"""
@app.route('/restore', methods=['POST'])
def restore_snapshot():
    data = request.json
    if "snapshot_id" not in data:
        return jsonify({"error": "No snapshot id provided"}), 400
    try:
        nice = parse_nice(data)  # optional: run the restored terminal at lower CPU priority
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    try:
        terminal_id = snapshot_store.restore(data['snapshot_id'])
        if nice:
            with state_lock:
                terminal = terminals.get(terminal_id)
            if terminal is not None:
                project = terminal._client_container_name
                print(f"Reniced {lower_priority(project, nice)} processes of {terminal_id} to {nice}")
        return jsonify({"id": terminal_id}), 200
    except SnapshotNotFound:
        return jsonify({"error": "Snapshot not found"}), 404
    except Exception as e:
        print(f"Error restoring snapshot {data['snapshot_id']}: {e}")
        return jsonify({"error": str(e)}), 500


"""
Delete a snapshot's images and files. Terminals restored from it keep running.
Arguments:
- snapshot_id: id from /snapshot (str)
Returns:
- status: 'deleted' (str)
"""
@app.route('/delete_snapshot', methods=['POST'])
def delete_snapshot():
    data = request.json
    if "snapshot_id" not in data:
        return jsonify({"error": "No snapshot id provided"}), 400
    try:
        snapshot_store.delete(data['snapshot_id'])
        return jsonify({"status": "deleted"}), 200
    except SnapshotNotFound:
        return jsonify({"error": "Snapshot not found"}), 404
    except Exception as e:
        print(f"Error deleting snapshot {data['snapshot_id']}: {e}")
        return jsonify({"error": str(e)}), 500


"""
Write snapshots to a directory, to use them after this manager (or the node
holding its images) is gone: snapshots.json and images.tar.
Arguments:
- dir: directory to write to (str)
- snapshot_ids: the snapshots to save (list of str); all of them if omitted
Returns:
- snapshots, images: how many were saved (int)
- bytes: size of images.tar (int)
- unknown: listed ids this manager does not have (list of str)
"""
@app.route('/save_snapshots', methods=['POST'])
def save_snapshots():
    data = request.json
    if "dir" not in data:
        return jsonify({"error": "No directory provided"}), 400
    try:
        return jsonify(snapshot_store.save(Path(data['dir']), data.get('snapshot_ids'))), 200
    except Exception as e:
        print(f"Error saving snapshots to {data['dir']}: {e}")
        return jsonify({"error": str(e)}), 500


"""
Load the snapshots /save_snapshots wrote, so /restore works for them here.
Their task dir copies must be where they were when they were saved.
Arguments:
- dir: directory /save_snapshots wrote to (str)
- snapshot_ids: load only these and their images (list of str, optional; default all)
Returns:
- snapshots: how many can now be restored (int)
- missing: ids left out because their images or task dir are gone (list of str)
- unknown: listed snapshot_ids the save does not hold (list of str)
"""
@app.route('/load_snapshots', methods=['POST'])
def load_snapshots():
    data = request.json
    if "dir" not in data:
        return jsonify({"error": "No directory provided"}), 400
    try:
        return jsonify(snapshot_store.load(Path(data['dir']), data.get('snapshot_ids'))), 200
    except FileNotFoundError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        print(f"Error loading snapshots from {data['dir']}: {e}")
        return jsonify({"error": str(e)}), 500


"""
Stop a terminal session.
Arguments:
- id: unique id for the terminal session (str)
Returns:
- status: 'stopped' if successful (str)
"""
@app.route('/stop', methods=['POST'])
def stop_terminal():
    data = request.json
    terminal_id = data['id']

    # with state_lock:
    #     if terminal_id not in terminals:
    #         print("Received stop request, but terminal not found:", terminal_id)
    #         return jsonify({"error": "Terminal not found"}), 404
    #     terminal = terminals[terminal_id]
    
    try:
        # terminal.stop()
        deletion_pipeline.stop(terminal_id)
        
        with state_lock:
            del terminals[terminal_id]
            del sessions[terminal_id]
            if terminal_id in trial_path:
                del trial_path[terminal_id]
            if terminal_id in task_paths:
                del task_paths[terminal_id]
            if terminal_id in rollout_env_id:
                del rollout_env_id[terminal_id]
            if terminal_id in task_dir_env_id:
                forked_task_dir = Path(task_dir_env_id[terminal_id])
                if forked_task_dir.exists():
                    subprocess.run(['rm', '-r', str(forked_task_dir)])
                del task_dir_env_id[terminal_id]
            if terminal_id in terminal_to_network:
                bridge_networks.put_network(terminal_to_network[terminal_id])
                del terminal_to_network[terminal_id]

        return jsonify({"status": "stopped"}), 200
    
    except Exception as e:
        print(f" Error stopping terminal: {e} for terminal id {terminal_id}")
        return jsonify({"error": str(e)}), 500
    

def _expand_container_path(user: str, path: str) -> str:
    """
    Expand ~ inside a typical Linux/Docker container:
      - root -> /root
      - other -> /home/<user>
    """
    if not path.startswith('~'):
        return path

    if user == 'root':
        home = '/root'
    else:
        home = f'/home/{user}'

    if path == '~':
        return home
    else:
        # handle things like ~/foo/bar
        return home + path[1:]  # replace leading ~ with home


def get_curr_dir_from_tmux_session(session) -> str:
    PROMPT_RE = re.compile(
    r'(?P<user>[^\s@]+)@(?P<host>[^:\s]+):(?P<path>[^#\$\s]+)[#\$]'
    )
    try:
        pane_output = session.capture_pane(capture_entire=True)
        lines = [line.rstrip('\n') for line in pane_output.splitlines() if line.strip()]

        for line in reversed(lines):
            matches = list(PROMPT_RE.finditer(line))
            if matches:
                last = matches[-1]
                user = last.group('user')
                raw_path = last.group('path').strip()

                path = _expand_container_path(user, raw_path)

                if path.startswith('/'):
                    return path

            stripped = line.strip()
            if stripped.startswith('/'):
                return stripped

        print(f"Warning: Could not parse current directory from pane output, using /app for pane output: {pane_output}")
        return "/app"
    except Exception as e:
        print(f"Error getting current directory from tmux session: {e}")
        return "/app"


def save_session_in_thread(session: TmuxSession, terminal_id: str, curr_dir: str):
    """Save the tmux session and update terminal state in a background thread."""
    
    try:
        with hash_lock:
            with fork_save_lock:
                session.send_keys([f"{container_resurrect_path}/scripts/exit.sh", 'Enter'], min_timeout_sec=1)
            new_curr_dir = get_curr_dir_from_tmux_session(session)
            if curr_dir != new_curr_dir:
                with state_lock:
                    terminal_state_dict[terminal_id] = "stateful"
            else:
                with state_lock:
                    if terminal_id not in terminal_state_dict:
                        terminal_state_dict[terminal_id] = "stateless"
            print(f"Session saved successfully for terminal {terminal_id}")
    except Exception as e:
        print(f"Error saving session in thread for terminal {terminal_id}: {e}")

def start_save_thread(session: TmuxSession, terminal_id: str, curr_dir: str):
    """Start a background thread to save the session."""
    save_thread = threading.Thread(
        target=save_session_in_thread, 
        args=(session, terminal_id, curr_dir),
        daemon=True
    )
    save_thread.start()

"""
Execute a command in the terminal session.
Arguments:
- id: unique id for the terminal session (str)
- command: command to execute (str)
- blocking: whether to block until command completes (bool)
- timeout: maximum time to wait for command to complete (int)
Returns:
- status: 'executed' if successful (str)
"""

@app.route('/execute', methods=['POST'])
def execute_command():
    data = request.json
    print("Received execute request with data:", data)
    terminal_id = data['id']
    command = data['command']
    blocking = data['blocking']
    timeout = data['timeout']
    start_time = time.perf_counter()
    with state_lock:
        if terminal_id not in sessions:
            return jsonify({"error": "Session not found"}), 404
        session = sessions[terminal_id]
    
    # TODO: add if blocking
    try:
        # if enable_caching:
        #     session.send_keys([f"source {container_resurrect_path}/scripts/startup.sh", 'Enter'], min_timeout_sec=1)
        if enable_hashing:
            curr_dir = get_curr_dir_from_tmux_session(session)
        # with state_lock:
        #     last_executed_command[terminal_id] = command
        lines = [line.strip() for line in command.splitlines() if line.strip()]
        command = " && ".join(lines)
        session.send_keys([command, 'Enter'], block=blocking, max_timeout_sec=timeout)
        end_time = time.perf_counter()
        print(f"[TOOL-TIME] Executed command in {(end_time - start_time):.2f} seconds for terminal {terminal_id}")
        # if enable_caching:
        #     start_save_thread(session, terminal_id, curr_dir)
        
        return jsonify({"status": "executed"}), 200
    except TimeoutError as te:
        print(f'Timed out executing command: {command} in terminal {terminal_id}')
        return jsonify({"error": str(te)}), 504
    except Exception as e:
        print(f"Error executing command: {e} for command: {command} in terminal {terminal_id}")
        return jsonify({"error": str(e)}), 500
    
def trim_before_command(text: str, command: str) -> str:
    cmd = command.strip()
    lines = text.splitlines()
    
    for i, line in enumerate(lines):
        if cmd in line:
            # keep from this line onward
            return "\n".join(lines[i:])
    
    return text

def get_pane_logs_local(terminal_id: str):
    
    try:
        with state_lock:
            if terminal_id not in sessions:
                return jsonify({"error": "Session not found"}), 404
            if terminal_id not in panelog_forked_terminal_dict:
                print(f"No forked pane log found for terminal {terminal_id}")
                old_pane_log = ""
            else:
                print(f"Using forked pane log for terminal {terminal_id}")
                old_pane_log = panelog_forked_terminal_dict[terminal_id]
            session = sessions[terminal_id]
            last_executed_cmd = last_executed_command.get(terminal_id, "")
        pane_output = session.capture_pane(capture_entire=True)

        pane_output = [
            line for line in pane_output.splitlines()
            if "scripts/save.sh" not in line 
            and "scripts/restore.sh" not in line 
            and "scripts/ps.sh" not in line
            and "scripts/startup.sh" not in line
            and "scripts/exit.sh" not in line
            and "ps: command not found" not in line
        ]

        pane_output = [line for line in pane_output if line.strip() != '']
        pane_output = [re.sub(r'^root@[^:]+:', 'root@terminal:', line) for line in pane_output]
        pane_output = "\n".join(pane_output)
        # if enable_caching:
        #     if last_executed_cmd:
        #         pane_output = trim_before_command(pane_output, last_executed_cmd)
        # print("Filtered pane output:", pane_output)
        if old_pane_log and old_pane_log != "":
            pane_output = old_pane_log + "\n" + pane_output
        return pane_output
    except Exception as e:
        print(f"Error getting pane logs: {e} for terminal {terminal_id}")
        return ""


@app.route('/get_pane_logs', methods=['POST'])
def get_pane_logs():
    data = request.json
    terminal_id = data['id']
    
    try:
        with state_lock:
            if terminal_id not in sessions:
                return jsonify({"error": "Session not found"}), 404
            if enable_caching:
                if terminal_id not in panelog_forked_terminal_dict:
                    print(f"No forked pane log found for terminal {terminal_id}")
                    old_pane_log = ""
                else:
                    old_pane_log = panelog_forked_terminal_dict[terminal_id]
            session = sessions[terminal_id]
            last_executed_cmd = last_executed_command.get(terminal_id, "")
        pane_output = session.capture_pane(capture_entire=True)

        pane_output = [
            line for line in pane_output.splitlines()
            if "scripts/save.sh" not in line 
            and "scripts/restore.sh" not in line 
            and "scripts/ps.sh" not in line
            and "scripts/startup.sh" not in line
            and "scripts/exit.sh" not in line
            and "ps: command not found" not in line
        ]

        pane_output = [line for line in pane_output if line.strip() != '']
        pane_output = [re.sub(r'^root@[^:]+:', 'root@terminal:', line) for line in pane_output]
        pane_output = "\n".join(pane_output)
        # if enable_caching:
        #     if last_executed_cmd:
        #         pane_output = trim_before_command(pane_output, last_executed_cmd)
        # print("Filtered pane output:", pane_output)
        if enable_caching:
            if old_pane_log and old_pane_log != "":
                pane_output = old_pane_log + "\n" + pane_output
        return jsonify({"logs": pane_output}), 200
    except Exception as e:
        print(f"Error getting pane logs: {e} for terminal {terminal_id}")
        return jsonify({"error": str(e)}), 500


@app.route('/test', methods=['POST'])
def run_tests():
    data = request.json
    terminal_id = data['id']

    with state_lock:
        if terminal_id not in sessions:
            return jsonify({"error": "trying to test a non-existent session"}), 404
        session = sessions[terminal_id]
        task_path = task_paths[terminal_id]
        terminal = terminals[terminal_id]

    try:
        paths = [
            task_path.run_tests_path,
        ]

        if task_path.test_dir.exists():
            paths.append(task_path.test_dir)

        terminal.copy_to_container(
            paths=paths,
            container_dir=str(DockerComposeManager.CONTAINER_TEST_DIR),
        )

        session.send_keys(
                [
                    "bash ",
                    str(
                        DockerComposeManager.CONTAINER_TEST_DIR
                        / task_path.run_tests_path.name
                    ),
                    "Enter",
                ],
                block=True,
                max_timeout_sec=180, # TODO: Get this number from actual test times?
            )
        task = Task.from_yaml(task_path.task_config_path)
        parser = ParserFactory.get_parser(task.parser_name)

        post_test_pane = session.capture_pane(capture_entire=True)
        parsed_response = parser.parse(post_test_pane)

        test_result = all(
            result == UnitTestStatus.PASSED for result in parsed_response.values()
        )

        return jsonify({'passed': test_result})

    except Exception as e:
        import traceback
        print(f"Error while setting up environment for tests: {traceback.format_exc()}")
        return jsonify({'error': f"Error while setting up environment for tests: {e}"}), 404

@app.route('/solve', methods=['POST'])
def solve():
    data = request.json
    terminal_id = data['id']
    
    with state_lock:
        solution_path = task_paths[terminal_id].solution_path
        session = sessions[terminal_id]

    if solution_path.suffix == ".sh":
        solution = {
            "type": "sh",
            "path": solution_path
        }
    else:
        solution = {
            "type": "yaml",
            "commands": TerminalCommand.from_yaml_list(
                solution_path
            ),
        }

    try:
        if solution["type"] == "sh":
            session.copy_to_container(
                solution["path"],
                container_dir="/oracle",
                container_filename="solution.sh",
            )
            session.send_keys(
                ["bash /oracle/solution.sh", "Enter"],
                max_timeout_sec=float("inf"),
                block=True,
            )
        else:
            for command in solution["commands"]:
                session.send_command(command)

        return jsonify({'solved': True})
    
    except TimeoutError as error:
        print(f"Error solving terminal {terminal_id}: {error}")
        return jsonify({'solved': "Error, command timedout"}), 404
    
    except Exception as error:
        print(f"Error solving terminal {terminal_id}: {error}")
        return jsonify({'solved': "Error: {}".format(error)}), 500


@app.route('/hash', methods=['POST'])
def hash():
    return jsonify({'hash': "1111"})
    

if __name__ == '__main__':
    print(f"Starting RLHF server on port {FLASK_PORT} with tasks root {TASKS_ROOT} and caching set to {enable_caching}")
    try:
        app.run(debug=False, host='0.0.0.0', port=FLASK_PORT)
    finally:
        print("Shutting down server, cleaning up bridge networks...")
        bridge_networks.delete_networks()
        print("Cleanup complete.")
